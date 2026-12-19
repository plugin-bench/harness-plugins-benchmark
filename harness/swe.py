"""SWE-rebench source: sample tasks, materialize them as task dirs, score them.

A materialized task is a normal task dir (see README) with two differences, flagged by
`task.json` ("mode": "image"): the repo lives in the image at /testbed, and scoring is
`tests/run.sh` (agent's diff + hidden test_patch applied in a pristine container).

Only stdlib: rows are fetched one at a time from the HF datasets-server.
"""
import hashlib
import http.client
import json
import os
import threading
import random
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "cache" / "tasks"  # gitignored, rebuilt on demand
PROMPTS = ROOT / "prompts"        # committed: vague prompts are paid for once
HF = "https://datasets-server.huggingface.co"
DATASET, SPLIT = "nebius/SWE-rebench", "filtered"
VAGUE_MODEL = "claude-haiku-5-5"
VAGUE_VERSION = 1  # bump when VAGUE_INSTRUCTIONS changes: cached prompts of an older version are regenerated
LANGUAGE = "python"  # SWE-rebench is Python-only; each source declares its language so --language can filter

VAGUE_INSTRUCTIONS = """Below is a GitHub issue. Rewrite it as the short, unpolished request a busy developer \
would type to a coding assistant: 1 to 3 plain sentences. It must still say what outcome is expected, but leave out \
file paths, code snippets, tracebacks, reproduction steps, version numbers, function or class names unless the \
request is meaningless without them, and any hint about how to fix it. Output only the request.

<issue>
{statement}
</issue>"""

TASK_PREFIX = "Implement the change needed in this repository:\n\n"

DOCKERFILE = """FROM benchmark-base:latest AS agent
FROM {image}
COPY --from=agent /usr/local/lib/node_modules/@anthropic-ai /opt/claude/@anthropic-ai
# - /issue.md is the detailed statement: delete it so a vague prompt can't be un-vagued
# - drop every ref but HEAD and prune, so the fix can't be read from future history
RUN ln -s /opt/claude/@anthropic-ai/claude-code/bin/claude.exe /usr/local/bin/claude \\
 && useradd -m -u 1000 -s /bin/bash node \\
 && mkdir -p /home/node/.claude && chown -R node:node /home/node /testbed \\
 && rm -f /issue.md \\
 && git config --system --add safe.directory /testbed \\
 && cd /testbed && git checkout -q --detach \\
 && (git remote remove origin || true) \\
 && git for-each-ref --format='%(refname)' | xargs -r -n1 git update-ref -d \\
 && git reflog expire --expire=now --all && git gc -q --prune=now
ENV PATH=/opt/conda/envs/testbed/bin:$PATH
WORKDIR /testbed
"""

# Runs as root in a pristine container: --network none, /tests and /out (agent.diff) read-only.
# Test files the hidden patch touches are reset first, so an agent that edited them can't conflict.
RUN_SH = r"""#!/bin/bash
cd /testbed
if [ -s /out/agent.diff ]; then
  git apply --whitespace=nowarn /out/agent.diff || { echo AGENT_PATCH_FAILED; exit 0; }
fi
FILES=$(grep '^diff --git' /tests/test_patch.diff | sed 's|.* b/||')
for f in $FILES; do git checkout -q HEAD -- "$f" 2>/dev/null || rm -f "$f"; done
git apply --whitespace=nowarn /tests/test_patch.diff || { echo TEST_PATCH_FAILED; exit 0; }
timeout 1500 {test_cmd} $(for f in $FILES; do [ -e "$f" ] && echo "$f"; done)
"""


def _get(path: str, **params) -> dict:
    url = f"{HF}/{path}?{urllib.parse.urlencode(params)}"
    headers = {"Authorization": f"Bearer {os.environ['HF_TOKEN']}"} if os.environ.get("HF_TOKEN") else {}
    for attempt in range(8):  # the datasets-server rate-limits with 429/503
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503) or attempt == 7:
                raise
            time.sleep(min(60, 4 * 2 ** attempt))
        except (OSError, http.client.HTTPException):  # dropped connection, stalled read, truncated body
            if attempt == 7:
                raise
            time.sleep(min(60, 4 * 2 ** attempt))


def _eligible(row: dict, truncated: list) -> dict | None:
    """The row with install_config parsed, or None if we can't score it reliably."""
    if truncated:  # a cut-off test_patch would silently score wrong
        return None
    cfg = row["install_config"]
    cfg = json.loads(cfg) if isinstance(cfg, str) else cfg
    if cfg.get("log_parser") != "parse_log_pytest" or "pytest" not in (cfg.get("test_cmd") or ""):
        return None
    if not row["FAIL_TO_PASS"] or not row["docker_image"]:
        return None
    row["install_config"] = cfg
    return row


# No bug/feature label in the dataset: guess from the issue title (first line); the calibration
# pass then drops what's too easy. "Add"/"Support"/"Allow"... start most feature requests.
FEATURE_RE = re.compile(r"^\W*(\[?(feat(ure)?|enhancement|request|proposal)\b|add\b|support\b|allow\b|implement\b|"
                        r"provide\b|introduce\b|expose\b|make .* (configurable|optional)|(please )?(can|could) we (add|support))", re.I)


def _index() -> list[dict]:
    """[{offset, id, feature}] for every scorable row. Built once (~65 requests, resumable), cached on disk."""
    path = CACHE.parent / "swe-rebench-index.json"
    part = path.with_suffix(".partial.json")
    if path.exists():
        return json.loads(path.read_text())
    state = json.loads(part.read_text()) if part.exists() else {"next": 0, "idx": []}
    path.parent.mkdir(parents=True, exist_ok=True)
    total = _total()
    while state["next"] < total:
        page = _get("rows", dataset=DATASET, config="default", split=SPLIT, offset=state["next"], length=100)["rows"]
        for e in page:
            if row := _eligible(e["row"], e.get("truncated_cells")):
                title = row["problem_statement"].strip().splitlines()[0] if row["problem_statement"].strip() else ""
                state["idx"].append({"offset": e["row_idx"], "id": row["instance_id"], "feature": bool(FEATURE_RE.match(title))})
        state["next"] += 100
        part.write_text(json.dumps(state))  # a 429 later resumes from here instead of restarting
        time.sleep(3)
    path.write_text(json.dumps(state["idx"]))
    part.unlink()
    return state["idx"]


def _total() -> int:
    splits = _get("size", dataset=DATASET)["size"]["splits"]
    return next(s["num_rows"] for s in splits if s["split"] == SPLIT)


def ids(kind: str = "any") -> list[str]:
    return [e["id"] for e in _index() if kind == "any" or e["feature"]]


def row_by_id(instance_id: str) -> dict:
    offset = next(e["offset"] for e in _index() if e["id"] == instance_id)
    entry = _get("rows", dataset=DATASET, config="default", split=SPLIT, offset=offset, length=1)["rows"][0]
    return _eligible(entry["row"], entry.get("truncated_cells"))


def sample(n: int, seed: int, kind: str = "any", pool: list[str] | None = None) -> list[dict]:
    """n random scorable rows (reproducible for a seed); `pool` restricts to given instance ids."""
    candidates = sorted(set(pool) & set(ids(kind)) if pool is not None else ids(kind))
    if len(candidates) < n:
        print(f"[sample] only {len(candidates)} eligible tasks for kind={kind}, asked {n}")
    chosen = random.Random(seed).sample(candidates, min(n, len(candidates)))
    rows = []
    for k, i in enumerate(chosen, 1):
        t0 = time.time()
        try:
            rows.append(row_by_id(i))
        except Exception as exc:  # one slow or broken row must not stop the whole sample
            print(f"[sample] {k}/{len(chosen)} {i} skipped ({type(exc).__name__})", flush=True)
            continue
        print(f"[sample] {k}/{len(chosen)} {i} ({time.time() - t0:.1f}s)", flush=True)
    return rows


def _listish(v) -> list:
    return json.loads(v) if isinstance(v, str) and v.startswith("[") else list(v)


def vague_prompt(statement: str, instance_id: str) -> str:
    """Cached in prompts/swe-rebench.jsonl (committed): generated once per (task, prompt version)."""
    path = PROMPTS / "swe-rebench.jsonl"
    sha = hashlib.sha256(statement.encode()).hexdigest()[:12]
    if path.exists():
        for line in reversed(path.read_text().splitlines()):
            e = json.loads(line)
            if e["instance_id"] == instance_id and e["version"] == VAGUE_VERSION and e["statement_sha"] == sha:
                return e["vague"]
    with tempfile.TemporaryDirectory() as cwd:  # no tools, no user settings: a plain text rewrite
        proc = subprocess.run(
            ["claude", "-p", VAGUE_INSTRUCTIONS.format(statement=statement[:8000]), "--model", VAGUE_MODEL,
             "--tools", "", "--no-session-persistence", "--setting-sources", "project,local"],
            capture_output=True, text=True, cwd=cwd, check=True,
        )
    vague = proc.stdout.strip()
    if not vague:
        raise RuntimeError(f"empty vague prompt for {instance_id}")
    PROMPTS.mkdir(exist_ok=True)
    with path.open("a") as f:
        f.write(json.dumps({"instance_id": instance_id, "version": VAGUE_VERSION, "statement_sha": sha,
                            "model": VAGUE_MODEL, "vague": vague}, ensure_ascii=False) + "\n")
    return vague


def _write(path: Path, text: str) -> None:
    """Rewrite only on change: benches running side by side read these files (and hash them) while others write them."""
    if not path.exists() or path.read_text() != text:
        path.write_text(text)


def materialize(row: dict, variant: str) -> Path:
    """Write tasks dir for one (instance, variant in {clear, vague}); idempotent."""
    iid = row["instance_id"].lower()
    d = CACHE / "swe-rebench" / (iid if variant == "clear" else f"{iid}--vague")
    (d / "tests").mkdir(parents=True, exist_ok=True)
    statement = row["problem_statement"]
    text = statement if variant == "clear" else vague_prompt(statement, row["instance_id"])
    _write((d / "task.md"), TASK_PREFIX + text)
    _write((d / "task.json"), json.dumps(
        {"mode": "image", "source": "swe-rebench", "language": LANGUAGE, "variant": variant,
         "instance_id": row["instance_id"], "base_image": row["docker_image"]}, indent=2))
    _write((d / "Dockerfile"), DOCKERFILE.format(image=row["docker_image"]))
    _write((d / "tests" / "test_patch.diff"), row["test_patch"])
    _write((d / "tests" / "spec.json"), json.dumps(
        {"fail_to_pass": _listish(row["FAIL_TO_PASS"]), "pass_to_pass": _listish(row["PASS_TO_PASS"])}))
    (d / "tests" / "run.sh").write_text(RUN_SH.replace("{test_cmd}", row["install_config"]["test_cmd"]))
    return d


_gold_lock = threading.Lock()


def gold_ok(row: dict, task_dir: Path, image: str) -> bool:
    """A task is only usable if the reference patch passes its hidden tests in OUR scoring container
    (some images lack the package or need data the offline run can't get). Cached in calibration/."""
    f = ROOT / "calibration" / "swe-rebench-gold.json"
    iid = row["instance_id"]
    with _gold_lock:
        cache = json.loads(f.read_text()) if f.exists() else {}
    if iid in cache:
        return cache[iid]["ok"]
    with tempfile.TemporaryDirectory() as out:
        Path(out).chmod(0o777)
        (Path(out) / "agent.diff").write_text(row["patch"])
        r = score(image, task_dir / "tests", Path(out))
    with _gold_lock:
        cache = json.loads(f.read_text()) if f.exists() else {}
        cache[iid] = {"ok": r["passed"], "fail_to_pass": r["fail_to_pass"], "pass_to_pass_broken": r["pass_to_pass_broken"]}
        f.parent.mkdir(exist_ok=True)
        f.write_text(json.dumps(cache, indent=1, sort_keys=True))
    return r["passed"]


def parse_pytest(log: str) -> dict[str, str]:
    """`pytest -rA` summary lines -> {test id: status}; same rule as swebench's parse_log_pytest."""
    return {m[2]: m[1] for m in re.finditer(r"^(PASSED|FAILED|ERROR|SKIPPED|XFAIL) (\S+)", log, re.M)}


def score(image: str, tests_dir: Path, out: Path) -> dict:
    proc = subprocess.run(
        ["docker", "run", "--rm", "--network", "none",
         "-v", f"{tests_dir}:/tests:ro", "-v", f"{out}:/out:ro",
         "--entrypoint", "bash", image, "/tests/run.sh"],
        capture_output=True, text=True,
    )
    log = proc.stdout + proc.stderr
    spec = json.loads((tests_dir / "spec.json").read_text())
    status = parse_pytest(log)
    f2p_ok = sum(status.get(t) == "PASSED" for t in spec["fail_to_pass"])
    p2p_bad = sum(status.get(t) != "PASSED" for t in spec["pass_to_pass"])
    patch_failed = "AGENT_PATCH_FAILED" in log or "TEST_PATCH_FAILED" in log
    return {
        "scored": True,
        "passed": not patch_failed and f2p_ok == len(spec["fail_to_pass"]) and p2p_bad == 0,
        "fail_to_pass": f"{f2p_ok}/{len(spec['fail_to_pass'])}",
        "pass_to_pass_broken": p2p_bad,
        "patch_failed": patch_failed,
        "output_tail": log[-3000:],
    }
