#!/usr/bin/env python3
"""Aggregate reports/*.json into a Markdown summary: one task, or one table across tasks.

Usage:
    python harness/report.py --task rename-class
    python harness/report.py --task a,b,c --plugin ponytail     # across tasks, with 95% intervals
    python harness/report.py --all --plugin ponytail            # every task with treatment runs
    python harness/report.py --task rename-class > reports/rename-class-summary.md
"""
import argparse
import json
import os
import random
import re
import statistics
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def mean_or_none(values: list) -> float | None:
    values = [v for v in values if v is not None]
    return statistics.mean(values) if values else None


def fmt(value, digits=0, prefix="", suffix=""):
    if value is None:
        return "n/a"
    return f"{prefix}{value:.{digits}f}{suffix}"


def delta(t, b, pts=False):
    if t is None or b is None:
        return "n/a"
    if pts:
        return f"{(t - b) * 100:+.0f} pts"
    return f"{(t - b) / b * 100:+.0f}%" if b else "n/a"


def plugin_label(run: dict) -> str:
    p = run.get("plugin")
    if not p:
        return "unknown plugin"  # runs made before the plugin was recorded
    label = f"{p['name']}@{p['version']}" if p.get("version") else p["name"]
    mode = p.get("invocation", "auto")  # runs made before this field relied on automatic triggering
    return {"manual": f"{label} (manual /{p.get('skill')})", "auto": f"{label} (no guidance)"}.get(mode, label)


def ran_on(run: dict, model: str) -> bool:
    """Older runs have no "model" field: use the ids Claude Code reported, without their date suffix.
    With neither (the agent died before its result line) keep the run: failures count."""
    if run.get("model"):
        return run["model"] == model
    used = (run.get("agent") or {}).get("modelUsage") or {}
    return not used or model in used or model in {re.sub(r"-\d{8}$", "", m) for m in used}


def task_tools(task: str) -> dict:
    """Optional expected_tools / forbidden_tools (name prefixes) from the task's task.json. Detection only."""
    for root in (REPO_ROOT / "tasks", REPO_ROOT / "cache" / "tasks"):
        for f in root.glob(f"**/{task}/task.json"):
            return json.loads(f.read_text())
    return {}


def used(runs: list[dict], prefixes: list[str]) -> float | None:
    if not prefixes or not runs:
        return None
    return sum(1 for r in runs if any(t.startswith(tuple(prefixes)) for t in r.get("tool_calls", []))) / len(runs)


def summarize(runs: list[dict], tools: dict | None = None) -> dict:
    tools = tools or {}
    n = len(runs)
    passed = sum(1 for r in runs if r.get("score", {}).get("passed"))
    durations = [r.get("duration_s") for r in runs]
    costs = [r.get("agent", {}).get("total_cost_usd") for r in runs]
    tokens_in = [r.get("agent", {}).get("usage", {}).get("input_tokens") for r in runs]
    tokens_out = [r.get("agent", {}).get("usage", {}).get("output_tokens") for r in runs]
    cache_read = [r.get("agent", {}).get("usage", {}).get("cache_read_input_tokens") for r in runs]
    cache_write = [r.get("agent", {}).get("usage", {}).get("cache_creation_input_tokens") for r in runs]
    turns = [r.get("agent", {}).get("num_turns") for r in runs]
    skill_used = sum(1 for r in runs if "Skill" in r.get("tool_calls", []))
    mcp_used = sum(1 for r in runs if any(t.startswith("mcp__") for t in r.get("tool_calls", [])))
    return {
        "n": n,
        "pass_rate": passed / n if n else None,
        # failed runs that stopped to ask the user something (harness/asked.py); runs never judged count as not asked
        "asked_rate": sum(1 for r in runs if r.get("score", {}).get("asked")) / n if n else None,
        "duration_s": mean_or_none(durations),
        "cost_usd": mean_or_none(costs),
        "tokens_in": mean_or_none(tokens_in),
        "tokens_out": mean_or_none(tokens_out),
        "cache_read": mean_or_none(cache_read),
        "cache_write": mean_or_none(cache_write),
        "turns": mean_or_none(turns),
        "skill_rate": skill_used / n if n else None,
        "mcp_rate": mcp_used / n if n else None,
        "expected_rate": used(runs, tools.get("expected_tools")),
        "forbidden_rate": used(runs, tools.get("forbidden_tools")),
    }


def collect(task: str, model: str, plugin: str | None, reports_dir: Path) -> dict[str, list[dict]]:
    """"baseline", then one "treatment: <plugin>" per plugin version and invocation mode."""
    runs_by_condition: dict[str, list[dict]] = {}

    def add(path: Path) -> None:
        run = json.loads(path.read_text())
        if not ran_on(run, model):
            return
        condition = run["condition"]
        if condition == "treatment":
            label = plugin_label(run)
            base = label.split(" ")[0]  # drops " (manual /…)": --plugin a@1 keeps every invocation mode
            if plugin and plugin not in (base, base.split("@")[0]):
                return
            condition = f"treatment: {label}"
        runs_by_condition.setdefault(condition, []).append(run)

    # the condition is part of the pattern: "{task}-*" would also match "{task}--vague-treatment-..."
    for path in sorted(p for c in ("baseline", "treatment") for p in reports_dir.glob(f"{task}-{c}-*.json")):
        add(path)
    # baseline-pool/<task>/<hash>/ holds baselines reused across treatment
    # iterations (see --baseline-pool-min in run.py) -- fold every hash's
    # baselines in too, alongside any ad-hoc reports/<task>-baseline-*.json.
    pool_root = reports_dir / "baseline-pool" / model / task
    if pool_root.exists():
        dirs = [d for d in pool_root.iterdir() if d.is_dir()]
        # runs made after calibration ("fresh") are the unbiased baseline: when they exist, ignore the selection runs
        dirs = [d for d in dirs if d.name.endswith(".fresh")] or dirs
        for path in sorted(p for d in dirs for p in d.glob(f"{task}-baseline-*.json")):
            add(path)
    return runs_by_condition


MIN_RUNS = 5


def passed(runs: list[dict]) -> float:
    return sum(1 for r in runs if r.get("score", {}).get("passed")) / len(runs)


def cost_ratio(b: list[dict], t: list[dict]) -> float | None:
    cb, ct = (mean_or_none([r.get("agent", {}).get("total_cost_usd") for r in rs]) for rs in (b, t))
    return ct / cb - 1 if cb and ct is not None else None


def ratio(key):
    """Relative change of the mean of key(run) between arms; runs where key is None (older reports) are left out."""
    def stat(b: list[dict], t: list[dict]) -> float | None:
        mb, mt = (mean_or_none([key(r) for r in rs]) for rs in (b, t))
        return mt / mb - 1 if mb and mt is not None else None
    return stat


def code_lines(r: dict) -> int | None:
    d = r.get("diff")
    return None if d is None else d["added"] + d["removed"]


# (column, stat, unit): pass is in points, the rest in % of the baseline
STATS = [
    ("pass delta", lambda b, t: passed(t) - passed(b), " pts"),
    ("cost delta", lambda b, t: cost_ratio(b, t), "%"),
    ("time delta", ratio(lambda r: r.get("duration_s")), "%"),
    ("output tokens delta", ratio(lambda r: (r.get("agent") or {}).get("usage", {}).get("output_tokens")), "%"),
    ("code lines delta", ratio(code_lines), "%"),
    ("test lines delta", ratio(lambda r: None if r.get("diff") is None else r["diff"]["test_added"] + r["diff"]["test_removed"]), "%"),
]


def effect(pairs: list[tuple[str, list, list]], stat) -> float | None:
    """Mean over tasks of stat(baseline runs, treatment runs): every task weighs the same."""
    return mean_or_none([stat(b, t) for _, b, t in pairs])


def bootstrap(pairs: list[tuple[str, list, list]], stat, reps: int = 2000, seed: int = 0) -> tuple[float, float] | None:
    """95% interval of effect(): resample tasks (a task's clear and vague prompts go together), then runs in each arm."""
    rnd = random.Random(seed)
    groups: dict[str, list] = {}
    for pair in pairs:
        groups.setdefault(pair[0].removesuffix("--vague"), []).append(pair)
    keys = sorted(groups)
    values = []
    for _ in range(reps):
        sample = [(task, rnd.choices(b, k=len(b)), rnd.choices(t, k=len(t)))
                  for k in rnd.choices(keys, k=len(keys)) for task, b, t in groups[k]]
        if (v := effect(sample, stat)) is not None:
            values.append(v)
    if len(values) < reps / 2:
        return None
    values.sort()
    return values[int(len(values) * 0.025)], values[int(len(values) * 0.975) - 1]


def cross_task(tasks: list[str], model: str, plugin: str | None, reports_dir: Path) -> None:
    """One table per treatment: a row per task, then the mean effect over tasks with its 95% interval."""
    by_task = {task: collect(task, model, plugin, reports_dir) for task in tasks}
    treatments = sorted({c for conds in by_task.values() for c in conds if c != "baseline"})
    print(f"# Benchmark report: {len(tasks)} task prompts, {model}\n")
    print("Each task weighs the same. Intervals: 95% bootstrap over tasks (clear and vague prompts of a task together), then runs.\n")
    if not treatments:
        print("No treatment runs found.")
    few = set()
    for c in treatments:
        pairs = [(task, conds["baseline"], conds[c]) for task, conds in sorted(by_task.items()) if conds.get("baseline") and conds.get(c)]
        missing = [task for task, conds in by_task.items() if conds.get(c) and not conds.get("baseline")]
        print(f"## {c}\n")
        print("| task | baseline passed | treatment passed | " + " | ".join(n for n, _, _ in STATS) + " |")
        print("|---|---|---|" + "---|" * len(STATS))
        for task, b, t in pairs:
            few |= {task} if min(len(b), len(t)) < MIN_RUNS else set()
            kb, kt = round(passed(b) * len(b)), round(passed(t) * len(t))
            cells = ["n/a" if (v := stat(b, t)) is None else f"{v * 100:+.0f}{unit}" for _, stat, unit in STATS]
            print(f"| {task} | {kb}/{len(b)} | {kt}/{len(t)} | " + " | ".join(cells) + " |")
        subsets = [("all prompts", pairs)]
        clear, vague = [p for p in pairs if not p[0].endswith("--vague")], [p for p in pairs if p[0].endswith("--vague")]
        if clear and vague:
            subsets += [("clear prompt", clear), ("vague prompt", vague)]
        for name, sub in subsets if pairs else []:
            nb, nt = sum(len(b) for _, b, _ in sub), sum(len(t) for _, _, t in sub)
            kb = sum(round(passed(b) * len(b)) for _, b, _ in sub)
            kt = sum(round(passed(t) * len(t)) for _, _, t in sub)
            cells = []
            for _, stat, unit in STATS:
                e, ci = effect(sub, stat), bootstrap(sub, stat)
                cells.append("n/a" if e is None else f"{e * 100:+.1f}{unit}" + (f" [{ci[0] * 100:+.1f}, {ci[1] * 100:+.1f}]" if ci else ""))
            print(f"| **mean, {name}** ({len(sub)}) | {kb}/{nb} | {kt}/{nt} | " + " | ".join(cells) + " |")
        if missing:
            print(f"\nNo baseline for: {', '.join(missing)}")
        print()
    if few:
        print(f"WARNING: fewer than {MIN_RUNS} runs in an arm for {', '.join(sorted(few))}: their rates are mostly noise.", file=sys.stderr)


def treated_tasks(model: str, plugin: str | None, reports_dir: Path) -> list[str]:
    """Every task with treatment runs for this model (and plugin)."""
    tasks = set()
    for path in reports_dir.glob("*-treatment-*.json"):
        run = json.loads(path.read_text())
        base = plugin_label(run).split(" ")[0]
        if ran_on(run, model) and (not plugin or plugin in (base, base.split("@")[0])):
            tasks.add(run["task"])
    return sorted(tasks)


def pct(v):
    return None if v is None else v * 100


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", help="task id, e.g. rename-class; a comma list gives one table across tasks")
    ap.add_argument("--all", action="store_true", help="one table across every task with treatment runs (for --model and --plugin)")
    ap.add_argument("--model", default="claude-haiku-5-5", help="only runs made with this model (default: claude-haiku-5-5)")
    ap.add_argument("--plugin", help="only this plugin: name or name@version (default: one row per plugin and version)")
    args = ap.parse_args()
    if bool(args.task) == args.all:
        ap.error("give --task or --all")

    reports_dir = Path(os.environ.get("BENCH_REPORTS_DIR", REPO_ROOT / "reports"))
    tasks = treated_tasks(args.model, args.plugin, reports_dir) if args.all else [t.strip() for t in args.task.split(",")]
    if len(tasks) != 1 or args.all:
        return cross_task(tasks, args.model, args.plugin, reports_dir)
    args.task = tasks[0]
    runs_by_condition = collect(args.task, args.model, args.plugin, reports_dir)

    baseline_hashes = {r.get("task_hash") for r in runs_by_condition.get("baseline", []) if r.get("task_hash")}
    treatment_hashes = {r.get("task_hash") for c, runs in runs_by_condition.items() if c != "baseline" for r in runs if r.get("task_hash")}
    if baseline_hashes and treatment_hashes and baseline_hashes != treatment_hashes:
        print(
            f"WARNING: baseline task_hash(es) {baseline_hashes} differ from "
            f"treatment task_hash(es) {treatment_hashes} -- the task content "
            "changed between when these were run, comparison may not be valid.",
            file=sys.stderr,
        )

    print(f"# Benchmark report: {args.task}\n")
    # every run counts: a plugin the agent ignores is a real result. skill/mcp columns show how often it was used.
    rows = dict(sorted(runs_by_condition.items()))
    tools = task_tools(args.task)
    extra = [k for k in ("expected_rate", "forbidden_rate") if tools.get(k.split("_")[0] + "_tools")]
    names = {"expected_rate": "expected tools used", "forbidden_rate": "forbidden tools used"}
    print("| condition | runs | pass rate | asked | avg duration | avg cost | tokens in | tokens out | cache read | cache write | avg turns | skill used | mcp used |" + "".join(f" {names[k]} |" for k in extra))
    print("|---|---|---|---|---|---|---|---|---|---|---|---|---|" + "---|" * len(extra))
    sums = {}
    for condition, runs in rows.items():
        s = sums[condition] = summarize(runs, tools)
        print(
            f"| {condition} | {s['n']} | {fmt(pct(s['pass_rate']), 0, suffix='%')} | {fmt(pct(s['asked_rate']), 0, suffix='%')} "
            f"| {fmt(s['duration_s'], 1, suffix='s')} | {fmt(s['cost_usd'], 3, prefix='$')} "
            f"| {fmt(s['tokens_in'], 0)} | {fmt(s['tokens_out'], 0)} | {fmt(s['cache_read'], 0)} | {fmt(s['cache_write'], 0)} "
            f"| {fmt(s['turns'], 1)} | {fmt(pct(s['skill_rate']), 0, suffix='%')} | {fmt(pct(s['mcp_rate']), 0, suffix='%')} |"
            + "".join(f" {fmt(pct(s[k]), 0, suffix='%')} |" for k in extra)
        )
    b = sums.get("baseline")
    treatments = [c for c in sums if c != "baseline"]
    for c in treatments if b else []:
        t = sums[c]
        name = "delta vs baseline" + (f": {c.removeprefix('treatment: ')}" if len(treatments) > 1 else "")
        d = lambda k: delta(t[k], b[k])
        print(
            f"| **{name}** | | {delta(t['pass_rate'], b['pass_rate'], pts=True)} | {delta(t['asked_rate'], b['asked_rate'], pts=True)} | {d('duration_s')} | {d('cost_usd')} "
            f"| {d('tokens_in')} | {d('tokens_out')} | {d('cache_read')} | {d('cache_write')} | {d('turns')} | | |" + " |" * len(extra)
        )


    if any(s["n"] < MIN_RUNS for s in sums.values()):
        print(f"WARNING: fewer than {MIN_RUNS} runs in a row: its rates are mostly noise.", file=sys.stderr)


if __name__ == "__main__":
    main()
