#!/usr/bin/env python3
"""Sample N random tasks from a source and run them (baseline vs plugin), clear and vague prompt.

    python harness/bench.py --n 20 --seed 1 --plugin ../place-du-marche/plugins/dev-python --runs 3 \
        --tasks-parallel 3 --cleanup-images

Adding a source = a module shaped like swe.py (LANGUAGE, ids, sample, materialize) registered in SOURCES.
`--calibrated` restricts the draw to tasks kept by harness/calibrate.py.
"""
from pathlib import Path
import concurrent.futures
import datetime
import json
import shutil
import subprocess
import sys
import threading
import time

import run
import swe

SOURCES = {"swe-rebench": swe}  # each declares LANGUAGE: tasks in another language are never sampled
_pull_lock = threading.Semaphore(3)  # at most 3 concurrent pulls/builds, each checked against free disk of the dedicated 100G store
CALIBRATION = run.REPO_ROOT / "calibration"  # committed: which tasks are worth running (see calibrate.py)


def _next(hhmm: str) -> datetime.datetime:
    h, m = map(int, hhmm.split(":"))
    t = datetime.datetime.now().replace(hour=h, minute=m, second=0, microsecond=0)
    return t if t > datetime.datetime.now() else t + datetime.timedelta(days=1)


def wait_for_disk(min_free_gb: int, stop_at=None) -> None:
    """Task images are ~3.5 GB; don't start another pull when the bench volume is nearly full.
    Dangling layers and build cache are pruned while waiting (they otherwise fill the store); gives up at stop_at."""
    while shutil.disk_usage(run.BENCH_DIR).free < min_free_gb * 2**30:
        if stop_at and datetime.datetime.now() >= stop_at:
            raise RuntimeError("stop-at reached while waiting for disk")
        for cmd in ("image", "builder"):  # not sweep(): a freshly built image has no container yet
            subprocess.run(["docker", cmd, "prune", "-f"], capture_output=True)
        if shutil.disk_usage(run.BENCH_DIR).free >= min_free_gb * 2**30:
            return
        print(f"[disk] < {min_free_gb} GB free, waiting for a running task to release its image", flush=True)
        time.sleep(60)


def calibration_file(source: str, model: str) -> Path:
    """One file per model: a calibration only holds for the model it was measured with."""
    return CALIBRATION / f"{source}.{model}.json"


def calibrated_ids(source: str, model: str) -> list[str]:
    f = calibration_file(source, model)
    if not f.exists():
        sys.exit(f"{f} not found: run `bench calibrate --model {model}` first (a calibration is per model), or drop --calibrated")
    d = json.loads(f.read_text())
    # only "sometimes" tasks (0 < passes < runs): never-pass fillers can't show a plugin effect
    return [t for t in d["keep"] if 0 < int(d["stats"][t].split("/")[0]) < int(d["stats"][t].split("/")[1])]


_base_users: dict[str, int] = {}  # base image -> running tasks using it (tasks run in parallel)
_base_lock = threading.Lock()


def run_instance(args, name, row, allowed) -> list:
    """Both prompt variants of one task, then free its (large) image."""
    if (args.stop_at and datetime.datetime.now() >= args.stop_at) or run.LIMIT_HIT.is_set():
        return []
    failed, dirs, bases = [], [], []  # bases: one entry per acquired use, released at the end
    for variant in args.prompt.split(","):
        try:
            dirs.append(SOURCES[name].materialize(row, variant))
            base = run.task_meta(dirs[-1]).get("base_image")
            if base:
                with _base_lock:
                    _base_users[base] = _base_users.get(base, 0) + 1
                bases.append(base)
            with _pull_lock:  # first variant pulls the base image; the second build is a cache hit
                wait_for_disk(args.min_free_gb, args.stop_at)
                image = run.build_task_image(dirs[-1])
            check = getattr(SOURCES[name], "gold_ok", None)
            if check and not check(row, dirs[-1], image):
                print(f"[skip] {row['instance_id']}: reference patch fails in our scoring container", file=sys.stderr, flush=True)
                break  # dir stays in `dirs` so its image still gets cleaned up
            failed += run.run_task(args, dirs[-1], allowed)
        except Exception as exc:  # e.g. image not on the registry: skip the task, keep going
            print(f"[skip] {row['instance_id']} ({variant}): {exc}", file=sys.stderr, flush=True)
    with _base_lock:  # a base image goes only when no other running task still needs it
        for base in bases:
            _base_users[base] -= 1
        idle = {b for b in bases if _base_users[b] == 0}
    if args.cleanup_images:  # after both variants, so the base image is pulled once per task
        run.cleanup_images(dirs, idle)
    return failed


def add_bench_args(ap):
    ap.add_argument("--source", action="append", choices=SOURCES, help="repeatable; default: every source matching --language")
    ap.add_argument("--language", default="python", help="only sample sources in this language (default: python)")
    ap.add_argument("--n", type=int, default=5, help="tasks sampled per source (default: 5)")
    ap.add_argument("--seed", type=int, default=0, help="same seed -> same tasks (as long as the calibration is unchanged)")
    ap.add_argument("--ids", default=None, help="comma list of task ids to run instead of a draw, e.g. to rerun an earlier "
                                                "benchmark's tasks after the calibration changed (--n still caps the count)")
    ap.add_argument("--kind", choices=["any", "feature"], default="any", help="'feature': issues that look like feature requests")
    ap.add_argument("--prompt", default="clear,vague", help="comma list of prompt variants: clear, vague")
    ap.add_argument("--calibrated", action="store_true", help="draw only from the tasks kept by calibrate.py")
    ap.add_argument("--tasks-parallel", type=int, default=4,
                    help="tasks processed at once (default 4; each runs its own --parallel jobs). Disk is the cap: ~3.5 GB per task in flight")
    ap.add_argument("--min-free-gb", type=int, default=25, help="don't start a pull below this free space (default: 25: 3 concurrent pulls of ~8 GB)")
    ap.add_argument("--stop-at", type=lambda v: _next(v), default=None, help="HH:MM: don't start new tasks after this time (running ones finish)")


def pick_sources(ap, args) -> list[str]:
    sources = [s for s in (args.source or SOURCES) if SOURCES[s].LANGUAGE == args.language]
    if not sources:
        ap.error(f"no source for language {args.language!r}; available: { {k: v.LANGUAGE for k, v in SOURCES.items()} }")
    return sources


def main():
    ap = run.build_parser()
    add_bench_args(ap)
    args = ap.parse_args()
    if args.skip_baseline and args.plugin is None:
        ap.error("--skip-baseline has nothing to run without --plugin")
    if err := run.check_skill(args):
        ap.error(err)
    sources = pick_sources(ap, args)

    allowed = None
    if args.network == "isolated":
        allowed = ["api.anthropic.com", *args.allow_host]
        run.ensure_proxy(allowed)

    jobs = []
    for name in sources:
        if args.ids:  # report names are lower case, source ids are not
            wanted = {i.strip().lower() for i in args.ids.split(",")}
            pool = [i for i in SOURCES[name].ids() if i.lower() in wanted]
        else:
            pool = calibrated_ids(name, args.model) if args.calibrated else None
        jobs += [(name, row) for row in SOURCES[name].sample(args.n, args.seed, args.kind, pool)]
    failed = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.tasks_parallel)) as ex:
        for fut in concurrent.futures.as_completed([ex.submit(run_instance, args, n, r, allowed) for n, r in jobs]):
            failed += fut.result()
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
