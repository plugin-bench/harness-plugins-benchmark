#!/usr/bin/env python3
"""Run a benchmark task N times, with and without a plugin, and score it.

Usage:
    python harness/run.py --task path/to/task --plugin <path-to-plugin> --runs 5
    python harness/run.py --task path/to/task --runs 5   # baseline only
    python harness/run.py --task path/to/task --plugin <path> --runs 5 --parallel 5
    python harness/run.py --task path/to/task --plugin <path> --runs 5 --baseline-pool-min 10
"""
import argparse
import atexit
import fcntl
import signal
import time
import concurrent.futures
import datetime
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path

import asked
import swe

REPO_ROOT = Path(__file__).resolve().parent.parent
BASE_IMAGE = "benchmark-base:latest"
CREDENTIALS_PATH = Path.home() / ".claude" / ".credentials.json"
DEFAULT_MODEL = "claude-haiku-5-5"  # pinned id, not the `haiku` alias, so runs stay comparable over time
NET, PROXY = "benchmark-internal", "benchmark-proxy"
SUBNET, GATEWAY = "172.29.0.0/24", "172.29.0.1"
# dedicated docker daemon (data on /srv, capped at 100G); see README. Override with DOCKER_HOST.
BENCH_HOST = "unix:///run/docker-bench.sock"
os.environ.setdefault("DOCKER_HOST", BENCH_HOST)
BENCH_DIR = os.environ.get("BENCH_DOCKER_DIR", "/srv/bench-docker")  # where `bench docker up` mounts the capped volume
REPORTS_DIR = Path(os.environ.get("BENCH_REPORTS_DIR", REPO_ROOT / "reports"))  # point at another repo to keep reports out of this one


def task_meta(task_dir: Path) -> dict:
    """task.json is written by harness/swe.py for tasks whose repo lives in the image (/testbed)."""
    f = task_dir / "task.json"
    return json.loads(f.read_text()) if f.exists() else {}


def ensure_proxy(allowed_hosts: list[str]) -> None:
    """Agent containers sit on an --internal docker network. The only way out is the
    allowlist proxy below (host-networked, bound to the network's gateway IP only), so
    the agent can reach the Anthropic API and nothing else. The bench daemon runs with
    iptables off (see README), so there is no NAT either. Recreated every invocation so
    the allowlist always matches the flags."""
    # Bench processes can run side by side and share the proxy. The first one (exclusive lock) cleans up and
    # starts the proxy, then every one holds a shared lock; only the last one out sweeps, since sweep() removes
    # every bench container. ponytail: a later process trusts the first one's allowlist, and a non-last process
    # killed by a signal leaves its own containers to finish; if all stop at once none sweeps, the next first one does.
    lock = open("/tmp/benchmark.lock", "a")
    ensure_proxy.lock = lock  # held until exit
    def last_out(remove_proxy=True):
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return  # another bench is still running
        sweep(remove_proxy)
    def _term(*_):  # sys.exit would only unwind the main thread, which waits on workers: clean up and leave hard
        last_out()
        os._exit(143)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fcntl.flock(lock, fcntl.LOCK_SH)  # waits until the first process has the proxy up
        print("[proxy] sharing the proxy of a bench already running", flush=True)
        atexit.register(last_out)
        signal.signal(signal.SIGTERM, _term)
        signal.signal(signal.SIGINT, _term)
        preflight(allowed_hosts)
        return
    sweep()  # leftovers of a crashed earlier run
    atexit.register(last_out)
    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)
    subprocess.run(["docker", "network", "create", "--internal", "--subnet", SUBNET,
                    "--gateway", GATEWAY, NET], capture_output=True)
    # the proxy is host-networked, so containers could also reach every host service listening
    # on 0.0.0.0 through the gateway IP: allow only the proxy port from the bench subnet
    # published ports of the host's main docker (DNAT) arrive through FORWARD, not INPUT
    if subprocess.run(["sudo", "-n", "iptables", "-C", "FORWARD", "-s", SUBNET, "-j", "DROP"], capture_output=True).returncode:
        subprocess.run(["sudo", "-n", "iptables", "-I", "FORWARD", "-s", SUBNET, "-j", "DROP"], check=True, capture_output=True)
    for rule in (["DROP"], ["ACCEPT", "-p", "tcp", "--dport", "3128"]):  # inserted in this order: ACCEPT ends up first
        chk = ["sudo", "-n", "iptables", "-C", "INPUT", "-s", SUBNET, "-d", GATEWAY, *rule[1:], "-j", rule[0]]
        if subprocess.run(chk, capture_output=True).returncode:
            add = chk.copy(); add[3] = "-I"  # insert on top: earlier accepts must not shadow the drop
            subprocess.run(add, check=True, capture_output=True)
    subprocess.run(["docker", "rm", "-f", PROXY], capture_output=True)
    subprocess.run(
        ["docker", "run", "-d", "--name", PROXY, "--network", "host",
         "-e", f"ALLOWED_HOSTS={','.join(allowed_hosts)}", "-e", f"BIND={GATEWAY}",
         "-v", f"{REPO_ROOT / 'harness' / 'proxy.py'}:/proxy.py:ro",
         "python:3.12-slim", "python", "/proxy.py"],
        check=True, capture_output=True,
    )
    preflight(allowed_hosts)
    fcntl.flock(lock, fcntl.LOCK_SH)  # proxy is up: let other benches in


def preflight(allowed_hosts: list[str]) -> None:
    """Fail now, not hours in: the allowlisted host answers through the proxy, anything else does not."""
    def fetch(url):
        r = subprocess.run(
            ["docker", "run", "--rm", "--network", NET, "-e", f"HTTPS_PROXY=http://{GATEWAY}:3128", "--entrypoint", "curl",
             "benchmark-base:latest", "-s", "-o", "/dev/null", "-w", "%{http_code}", "-m", "15", url],
            capture_output=True, text=True)
        return r.stdout.strip()
    time.sleep(2)  # proxy startup
    ok, bad = fetch(f"https://{allowed_hosts[0]}/"), fetch("https://example.com/")
    if ok in ("", "000") or bad not in ("", "000"):
        sys.exit(f"preflight failed: {allowed_hosts[0]} -> {ok!r} (want an HTTP code), example.com -> {bad!r} (want blocked)")
    print(f"[preflight] proxy ok ({allowed_hosts[0]} {ok}, example.com blocked)", flush=True)


def net_args(allowed_hosts: list[str] | None) -> list[str]:
    if allowed_hosts is None:  # --network open
        return []
    proxy = f"http://{GATEWAY}:3128"
    return ["--network", NET, "-e", f"HTTPS_PROXY={proxy}", "-e", f"HTTP_PROXY={proxy}",
            "-e", "NO_PROXY=localhost,127.0.0.1,::1",  # tests that start a local server must not go through the proxy
            "-e", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1", "-e", "DISABLE_AUTOUPDATER=1"]


def hash_task_dir(task_dir: Path) -> str:
    """Short hash over every file's relative path + content under the task dir
    (task.md, project/, tests/, solution/, Dockerfile, ...). Changes whenever
    anything about the task changes, so a baseline pool keyed by this hash is
    never silently reused against a task that has since been edited.
    """
    digest = hashlib.sha256()
    for path in sorted(p for p in task_dir.rglob("*") if p.is_file()):
        digest.update(str(path.relative_to(task_dir)).encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


def build_task_image(task_dir: Path) -> str:
    tag = f"benchmark-task-{task_dir.name}:latest"
    subprocess.run(
        ["docker", "build", "--network", "host", "-t", tag, "-f", str(task_dir / "Dockerfile"), str(task_dir)],
        check=True,
    )
    return tag


_refresh_lock = threading.Lock()


def refresh_oauth_if_needed(margin_s: int = 1800) -> None:
    """Containers get a read-only copy of the OAuth file and can't refresh it (the proxy blocks the
    token endpoint). Let the host CLI do it: any call refreshes an expiring token and rewrites the
    file, and each `docker run` then mounts the fresh copy. Matters for overnight runs (token ~8 h)."""
    with _refresh_lock:
        try:
            expires = json.loads(CREDENTIALS_PATH.read_text())["claudeAiOauth"]["expiresAt"] / 1000
        except (OSError, KeyError, ValueError):
            return
        if expires - datetime.datetime.now().timestamp() < margin_s:
            subprocess.run(["claude", "-p", "ok", "--model", DEFAULT_MODEL, "--tools", "", "--no-session-persistence",
                            "--setting-sources", "project,local"], capture_output=True, cwd=tempfile.gettempdir(), timeout=120)


def auth_docker_args() -> list[str]:
    """Pick API-key/env auth if configured, else fall back to mounted OAuth credentials."""
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        args = []
        for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
            if os.environ.get(var):
                args += ["-e", f"{var}={os.environ[var]}"]
        return args
    if CREDENTIALS_PATH.exists():
        refresh_oauth_if_needed()
        return ["-v", f"{CREDENTIALS_PATH}:/home/node/.claude/.credentials.json:ro"]
    raise RuntimeError(
        "No auth available: set ANTHROPIC_API_KEY/ANTHROPIC_AUTH_TOKEN, "
        f"or run `claude login` on the host to populate {CREDENTIALS_PATH}"
    )


def extract_tool_calls(stream_lines: list[str]) -> list[str]:
    """Tool names (in call order) the agent actually invoked, parsed from
    --output-format stream-json. Lets a report distinguish "the plugin's tool
    was available" from "the agent actually called it" -- e.g. whether the
    agent invoked the Skill tool at all, and separately whether it went on to
    call the plugin's MCP tools (mcp__<server>__<tool>), instead of just
    trusting the agent's own prose summary of what it did.
    """
    names = []
    for line in stream_lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("type") != "assistant":
            continue
        for block in obj.get("message", {}).get("content", []):
            if block.get("type") == "tool_use" and block.get("name"):
                names.append(block["name"])
    return names


def loaded(stream_lines: list[str]) -> dict | None:
    """Non-builtin plugins and plugin skills from the init event: proof the plugin was there."""
    for line in stream_lines[:20]:
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("subtype") == "init":
            return {"plugins": [p["name"] for p in obj.get("plugins", []) if p.get("path") != "builtin"],
                    "skills": [s for s in obj.get("skills", []) if ":" in s]}
    return None


def run_agent(image: str, task_dir: Path, plugin: Path | None, workdir: Path, out: Path, model: str, allowed_hosts: list[str] | None, timeout: int, invocation: dict | None = None) -> dict:
    prompt = (task_dir / "task.md").read_text()
    mode = (invocation or {}).get("invocation")
    if mode == "manual":  # as a user typing /plugin:skill before the task
        prompt = f"/{invocation['skill']} {prompt}"
    in_image = task_meta(task_dir).get("mode") == "image"
    # in_image: the repo is /testbed inside the image; we only mount /out to get the agent's diff back.
    mounts = ["-v", f"{out}:/out"] if in_image else ["-v", f"{workdir}:/project"]
    extra_args = []
    if plugin is not None:
        mounts += ["-v", f"{plugin.resolve()}:/plugin:ro"]
        extra_args += ["--plugin-dir", "/plugin"]
    if mode == "hint":  # names the plugin, no guidelines: the plugin's own skills decide how
        extra_args += ["--append-system-prompt", HINT.format(name=plugin_info(plugin)["name"])]

    claude = [
        "claude", "-p", prompt,
        "--model", model,
        "--output-format", "stream-json",
        "--verbose",
        "--permission-mode", "bypassPermissions",
        # Isolation: exclude the user's globally-enabled plugins/settings so only the
        # explicitly mounted --plugin-dir (if any) affects this run. Without this a
        # baseline run can be silently contaminated by a plugin's SessionStart hook.
        "--setting-sources", "project,local",
        *extra_args,
    ]
    if in_image:
        # export what the agent changed as a patch; the hidden tests are applied to a pristine container later
        claude = ["bash", "-c", 'claude "$@"; rc=$?; cd /testbed && git add -A && git diff --cached --binary HEAD > /out/agent.diff; exit $rc', "_", *claude[1:]]
    name = f"bench-{uuid.uuid4().hex[:10]}"
    cmd = [
        "docker", "run", "--rm", "--name", name,
        "--user", "1000:1000",
        *net_args(allowed_hosts),
        *mounts,
        *auth_docker_args(),
        image,
        *claude,
    ]

    started = datetime.datetime.now(datetime.timezone.utc)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:  # an agent stuck in a loop must not hold a slot all night
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        stdout = (exc.stdout or b"")
        proc = subprocess.CompletedProcess(cmd, 124, stdout.decode() if isinstance(stdout, bytes) else stdout, f"timed out after {timeout}s")
    finished = datetime.datetime.now(datetime.timezone.utc)

    stream_lines = proc.stdout.splitlines()
    result = {
        "started_at": started.isoformat(),
        "duration_s": (finished - started).total_seconds(),
        "returncode": proc.returncode,
        "timed_out": proc.returncode == 124,
        "stderr_tail": proc.stderr[-2000:],
        "tool_calls": extract_tool_calls(stream_lines),
        "loaded": loaded(stream_lines),
    }
    # stream-json emits one JSON object per line; the final "result" line has
    # the same summary fields (usage, cost, num_turns, result text...) the
    # old single-shot "json" format returned as its only output.
    for line in reversed(stream_lines):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("type") == "result":
            result["agent"] = obj
            break
    else:
        result["agent_raw_stdout"] = proc.stdout[-2000:]
    return result


def diff_stats(diff: str) -> dict:
    """Lines the agent added and removed, test files apart (a path with "test" in it)."""
    stats = {"files": 0, "added": 0, "removed": 0, "test_added": 0, "test_removed": 0}
    is_test = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            stats["files"] += 1
            is_test = "test" in line.rsplit(" b/", 1)[-1].lower()
        elif line.startswith(("+++", "---")):
            continue
        elif line[:1] in "+-" and line:
            stats[("test_" if is_test else "") + ("added" if line[0] == "+" else "removed")] += 1
    return stats


def score(image: str, task_dir: Path, workdir: Path, out: Path) -> dict:
    tests_dir = task_dir / "tests"
    if not tests_dir.exists():
        return {"scored": False, "reason": "no tests/ dir"}
    if task_meta(task_dir).get("mode") == "image":
        return swe.score(image, tests_dir, out)
    # rename-class-style tasks are a pure library under src/, scored read-only with
    # PYTHONPATH=/project/src. Tasks whose scorer needs to run the whole app (e.g. an
    # E2E test that boots a throwaway postgres via pg_ctl, or imports app.main) need the
    # full project writable and PYTHONPATH=/project instead — signal this per task with
    # an empty marker file `tests/.needs_full_project`.
    needs_full = (tests_dir / ".needs_full_project").exists()
    if needs_full:
        mount_args = ["-v", f"{workdir}:/project"]
        pythonpath = "/project"
        # postgres/initdb (started by conftest.py for E2E scoring) refuses to run as
        # root, and needs a writable $HOME to place its temp cluster.
        user_args = ["--user", "1000:1000", "-e", "HOME=/tmp"]
    else:
        mount_args = ["-v", f"{workdir}/src:/project/src:ro"]
        pythonpath = "/project/src"
        user_args = []
    proc = subprocess.run(
        [
            "docker", "run", "--rm", "--network", "none",
            *mount_args,
            *user_args,
            "-v", f"{tests_dir}:/tests:ro",
            "-e", f"PYTHONPATH={pythonpath}",
            "--entrypoint", "python3",
            image,
            "-m", "pytest", "/tests", "-v", "-p", "no:cacheprovider",
        ],
        capture_output=True,
        text=True,
    )
    return {
        "scored": True,
        "passed": proc.returncode == 0,
        "returncode": proc.returncode,
        "timed_out": proc.returncode == 124,
        "output_tail": (proc.stdout + proc.stderr)[-3000:],
    }


def plugin_info(plugin: Path) -> dict:
    """Name and version, written in each report so runs of different plugins are never averaged together."""
    try:
        manifest = json.loads((plugin / ".claude-plugin" / "plugin.json").read_text())
    except FileNotFoundError:  # the manifest is optional
        manifest = {}
    return {"name": manifest.get("name") or plugin.resolve().name, "version": manifest.get("version")}


HINT = "The {name} plugin is installed. Use it for the task when it is appropriate."


def invocation(args) -> dict:
    """How the treatment reaches the plugin: manual /skill, a one-line hint (default), or nothing at all."""
    if args.invoke_skill:
        return {"invocation": "manual", "skill": args.invoke_skill}
    return {"invocation": "auto" if args.no_guidance else "hint"}


def check_skill(args) -> str | None:
    """Error message if --invoke-skill is not one of --plugin's skills or commands."""
    plugin, skill = args.plugin, args.invoke_skill
    if not skill:
        return None
    if args.no_guidance:
        return "--invoke-skill and --no-guidance are exclusive"
    if plugin is None:
        return "--invoke-skill needs --plugin"
    name, _, short = skill.partition(":")
    if name != plugin_info(plugin)["name"] or not (
        (plugin / "skills" / short / "SKILL.md").exists() or (plugin / "commands" / f"{short}.md").exists()
    ):
        return f"--invoke-skill {skill}: not a skill of this plugin (expected {plugin_info(plugin)['name']}:<skill>)"
    return None


LIMIT_HIT = threading.Event()  # set once a run hits the account limit: every later run would fail too


def hit_limit(agent_result: dict) -> bool:
    """The agent stopped on the account's usage limit, not on the task: such a run must not count as a failure."""
    a = agent_result.get("agent") or {}
    text = f"{a.get('result', '')} {agent_result.get('stderr_tail', '')} {agent_result.get('agent_raw_stdout', '')}".lower()
    return "hit your" in text and "limit" in text


def run_once(
    task_dir: Path,
    image: str,
    plugin: Path | None,
    condition: str,
    run_idx: int,
    model: str,
    task_hash: str,
    out_dir: Path,
    allowed_hosts: list[str] | None,
    timeout: int,
    invocation: dict | None = None,
) -> dict:
    if LIMIT_HIT.is_set():
        raise RuntimeError("skipped: account usage limit reached")
    with tempfile.TemporaryDirectory(prefix=f"benchmark-{task_dir.name}-") as tmp:
        workdir = Path(tmp) / "project"
        out = Path(tmp) / "out"
        out.mkdir()
        out.chmod(0o777)
        if (task_dir / "project").exists():
            shutil.copytree(task_dir / "project", workdir)

        agent_result = run_agent(image, task_dir, plugin, workdir, out, model, allowed_hosts, timeout, invocation)
        if hit_limit(agent_result):
            LIMIT_HIT.set()
            raise RuntimeError("account usage limit reached: run discarded, no new runs start")
        score_result = score(image, task_dir, workdir, out)
        if (out / "agent.diff").exists():
            agent_result["diff"] = diff_stats((out / "agent.diff").read_text(errors="replace"))

        report = {
            "run_id": str(uuid.uuid4()),
            "task": task_dir.name,
            "condition": condition,
            "model": model,
            # invocation: "hint" (told the plugin exists), "auto" (no guidance) or "manual" (prompt starts with /skill)
            "plugin": {**plugin_info(plugin), **(invocation or {})} if plugin is not None else None,
            "run_index": run_idx,
            "task_hash": task_hash,
            **agent_result,
            "score": score_result,
        }
        asked.judge_report(report)  # failed runs only: did it stop to ask the user?

        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"{task_dir.name}-{condition}-{run_idx}-{report['run_id'][:8]}.json"
        out_path.write_text(json.dumps(report, indent=2))

        usage = agent_result.get("agent", {}).get("usage", {}) or {}
        tokens_in = usage.get("input_tokens")
        tokens_out = usage.get("output_tokens")
        cache_read = usage.get("cache_read_input_tokens")
        cost = agent_result.get("agent", {}).get("total_cost_usd")
        cost_str = f"${cost:.3f}" if isinstance(cost, (int, float)) else "cost=n/a"
        tool_calls = agent_result.get("tool_calls", [])
        got = agent_result.get("loaded") or {}
        if plugin is not None and report["plugin"]["name"] not in got.get("plugins", []):
            print(f"[{condition} #{run_idx}] WARNING plugin {report['plugin']['name']} not loaded: {got}", file=sys.stderr)
        skill = (invocation or {}).get("skill")
        if skill and skill not in got.get("skills", []):
            print(f"[{condition} #{run_idx}] WARNING skill {skill} not available: {got}", file=sys.stderr)
        skill_used = "Skill" in tool_calls
        mcp_calls = [t for t in tool_calls if t.startswith("mcp__")]
        print(
            f"[{condition} #{run_idx}] passed={score_result.get('passed')} "
            f"tokens_in={tokens_in} tokens_out={tokens_out} cache_read={cache_read} {cost_str} "
            f"skill_used={skill_used} mcp_calls={mcp_calls} "
            f"-> {out_path}"
        )
        return report


def build_parser():
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", type=Path, help="path to tasks/<task-id> (run.py only; bench.py samples its own)")
    ap.add_argument("--plugin", type=Path, default=None, help="path to plugin dir; omit for baseline-only")
    ap.add_argument("--invoke-skill", metavar="PLUGIN:SKILL", default=None,
                    help="start every treatment prompt with /PLUGIN:SKILL, for skills meant to be called by hand. "
                         "Reports label these runs 'manual'. Default without it: a one-line system prompt hint "
                         "names the plugin and says to use it when appropriate.")
    ap.add_argument("--no-guidance", action="store_true",
                    help="don't mention the plugin at all: measures whether it triggers on its own. "
                         "Reports label these runs 'no guidance'.")
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--model", default=DEFAULT_MODEL, help=f"claude CLI --model value (default: {DEFAULT_MODEL})")
    ap.add_argument(
        "--parallel", type=int, default=1,
        help="how many runs (baseline+treatment combined) to execute concurrently "
             "(default: 1, i.e. sequential, same as before this flag existed). Each "
             "run is an independent docker container; a too-high value can saturate "
             "the machine or hit the Anthropic API rate limit.",
    )
    ap.add_argument(
        "--skip-baseline", action="store_true",
        help="don't run the baseline condition at all, and don't touch the baseline "
             "pool. For when you deliberately want treatment-only, no hash check. "
             "Prefer --baseline-pool-min for the normal 'reuse baseline across "
             "plugin iterations' workflow.",
    )
    ap.add_argument(
        "--baseline-pool-min", type=int, default=None,
        help="maintain a reusable pool of at least N baseline runs for this exact "
             "task content (hashed) under reports/baseline-pool/<model>/<task>/<hash>/, and "
             "only run the missing delta instead of --runs fresh baselines every "
             "time. Re-running with the same task content and a pool already >= N "
             "launches zero baseline runs. Editing task.md/project/tests/etc. "
             "changes the hash and starts a fresh pool (old one kept on disk, just "
             "unused). Default: same as --runs when --baseline-pool-min is omitted "
             "but a plugin is given; ignored with --skip-baseline.",
    )
    ap.add_argument(
        "--allow-host", action="append", default=[],
        help="extra HTTPS host the agent may reach (repeatable). By default the agent can "
             "only reach api.anthropic.com, through harness/proxy.py.",
    )
    ap.add_argument("--run-timeout", type=int, default=900,
                    help="seconds before an agent run is killed and scored as it stands (default: 900)")
    ap.add_argument("--network", choices=["isolated", "open"], default="isolated",
                    help="'open' disables the allowlist proxy (e.g. a plugin MCP that downloads at startup)")
    ap.add_argument("--pool-tag", default="",
                    help="keep baselines in a separate pool <hash>.<tag>. `bench baseline` uses 'fresh': runs made after "
                         "the calibration picked the tasks, so they carry no selection bias. report.py then reads only those.")
    ap.add_argument("--cleanup-images", action="store_true",
                    help="remove the task image (and its base image) once the task is done, "
                         "SWE-rebench images are ~3.5 GB each")
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)

    if args.skip_baseline and args.plugin is None:
        ap.error("--skip-baseline has nothing to run without --plugin")
    if err := check_skill(args):
        ap.error(err)
    if args.skip_baseline and args.baseline_pool_min is not None:
        ap.error("--skip-baseline and --baseline-pool-min are mutually exclusive")

    if not args.task:
        ap.error("--task is required")
    allowed_hosts = None
    if args.network == "isolated":
        allowed_hosts = ["api.anthropic.com", *args.allow_host]
        ensure_proxy(allowed_hosts)
    task_dir = args.task.resolve()
    failures = run_task(args, task_dir, allowed_hosts)
    if args.cleanup_images:
        cleanup_images([task_dir])
    if failures:
        sys.exit(1)


def run_task(args, task_dir: Path, allowed_hosts: list[str] | None) -> list:
    """Run one task's jobs; returns the (condition, run_idx, exc) harness failures."""
    image = build_task_image(task_dir)
    task_hash = hash_task_dir(task_dir)
    reports_dir = REPORTS_DIR

    jobs = []  # list of (condition, run_idx, plugin, out_dir)

    if args.skip_baseline:
        pass
    elif args.baseline_pool_min is not None or args.plugin is not None:
        pool_min = args.baseline_pool_min if args.baseline_pool_min is not None else args.runs
        pool_dir = reports_dir / "baseline-pool" / args.model / task_dir.name / (task_hash + (f".{args.pool_tag}" if args.pool_tag else ""))
        existing = len(list(pool_dir.glob(f"{task_dir.name}-baseline-*.json"))) if pool_dir.exists() else 0
        missing = max(0, pool_min - existing)
        if missing == 0:
            print(f"[baseline-pool] {existing}/{pool_min} already present for hash {task_hash}, reusing, launching 0 new baseline runs")
        else:
            print(f"[baseline-pool] {existing}/{pool_min} present for hash {task_hash}, launching {missing} more")
        for i in range(missing):
            jobs.append(("baseline", existing + i, None, pool_dir))
    else:
        for run_idx in range(args.runs):
            jobs.append(("baseline", run_idx, None, reports_dir))

    if args.plugin is not None:
        for run_idx in range(args.runs):
            jobs.append(("treatment", run_idx, args.plugin, reports_dir))

    failures = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.parallel)) as executor:
        futures = {
            executor.submit(run_once, task_dir, image, plugin, condition, run_idx, args.model, task_hash, out_dir, allowed_hosts, args.run_timeout,
                            invocation(args) if plugin is not None else None): (condition, run_idx)
            for condition, run_idx, plugin, out_dir in jobs
        }
        for future in concurrent.futures.as_completed(futures):
            condition, run_idx = futures[future]
            try:
                future.result()
            except Exception as exc:
                print(f"[{condition} #{run_idx}] FAILED with exception: {exc}", file=sys.stderr)
                failures.append((condition, run_idx, exc))

    if failures:
        print(f"\n{len(failures)} run(s) failed to complete (harness error, not a scoring failure):", file=sys.stderr)
        for condition, run_idx, exc in failures:
            print(f"  - {condition} #{run_idx}: {exc}", file=sys.stderr)
    return failures


def sweep(remove_proxy: bool = False) -> None:
    """Leave the bench daemon clean: stray run containers, task images nothing uses any more,
    dangling layers, build cache. Only ever on the dedicated daemon, never on the host's main one."""
    if os.environ.get("DOCKER_HOST") != BENCH_HOST:
        return
    def docker(*a):
        return subprocess.run(["docker", *a], capture_output=True, text=True).stdout.split()
    stray = docker("ps", "-aq", "--filter", "name=bench-")
    if stray:
        docker("rm", "-f", *stray)
    if remove_proxy:
        docker("rm", "-f", PROXY)
    for img in docker("images", "--format", "{{.Repository}}:{{.Tag}}", "--filter", "reference=benchmark-task-*"):
        docker("rmi", img)  # no -f: an image still used by a running container stays
    docker("image", "prune", "-f")
    docker("builder", "prune", "-af")


def cleanup_images(task_dirs: list[Path], bases: set | None = None) -> None:
    """Free the disk: the task images and the ~3.5 GB base images. `bases` = the base images to remove
    (callers running tasks in parallel pass only the ones no running task still uses); default: the tasks' own."""
    for d in task_dirs:
        subprocess.run(["docker", "rmi", "-f", f"benchmark-task-{d.name}:latest"], capture_output=True)
    if bases is None:
        bases = {task_meta(d).get("base_image") for d in task_dirs} - {None}
    for base in bases:
        subprocess.run(["docker", "rmi", "-f", base], capture_output=True)


if __name__ == "__main__":
    main()
