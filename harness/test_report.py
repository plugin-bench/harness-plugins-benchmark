"""python harness/test_report.py: runs of different prompts, plugins or models must not mix in a report."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import run

MODEL = "claude-haiku-5-5"


def write(d, task, cond, idx, passed, **extra):  # the run records its task, as run.py does
    folder = Path(d, "baseline-pool", MODEL, task, "h.fresh") if cond == "baseline" else Path(d)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{task}-{cond}-{idx}-abcd1234.json").write_text(json.dumps(
        {"task": task, "condition": cond, "score": {"passed": passed}, "task_hash": "h", **extra}))


def report(d, task, *args):
    return subprocess.run([sys.executable, str(Path(__file__).with_name("report.py")), *(["--task", task] if task else []), *args],
                          env={**os.environ, "BENCH_REPORTS_DIR": d}, capture_output=True, text=True, check=True).stdout


def test_variants_do_not_mix():
    with tempfile.TemporaryDirectory() as d:
        for task, passed in (("org__repo-1", True), ("org__repo-1--vague", False)):
            write(d, task, "baseline", 0, passed)
            write(d, task, "treatment", 0, passed)
        for task, rate in (("org__repo-1", "100%"), ("org__repo-1--vague", "0%")):
            out = report(d, task)
            assert f"| baseline | 1 | {rate} |" in out, out
            assert f"| treatment: unknown plugin | 1 | {rate} |" in out, out


def test_cross_task():
    with tempfile.TemporaryDirectory() as d:
        p = {"name": "a", "version": "1", "invocation": "hint"}
        for task, (kb, kt) in {"x__y-1": (1, 3), "x__y-1--vague": (0, 1), "z__w-2": (2, 2)}.items():
            for i in range(3):
                diff = lambda n: {"files": 1, "added": n, "removed": 0, "test_added": 0, "test_removed": 0}
                write(d, task, "baseline", i, i < kb, model=MODEL, agent={"total_cost_usd": 1.0}, duration_s=100, diff=diff(10))
                write(d, task, "treatment", i, i < kt, model=MODEL, plugin=p, agent={"total_cost_usd": 1.5}, duration_s=50, diff=diff(5))
            write(d, task, "baseline", 3, i < kb, model=MODEL, agent={"total_cost_usd": 1.0}, duration_s=100)  # older run, no diff: left out of the lines
        for out in (report(d, "x__y-1,x__y-1--vague,z__w-2"), report(d, None, "--all")):
            assert "| x__y-1 | 1/4 | 3/3 | +75 pts | +50% | -50% | n/a | -50% | n/a |" in out, out
            assert "| **mean, all prompts** (3) | 3/12 | 6/9 | +41.7 pts [" in out, out
            assert "| **mean, clear prompt** (2) | 3/8 | 5/6 | +45.8 pts" in out, out


def test_plugins_and_models_do_not_mix():
    a1, a2, b = ({"name": n, "version": v} for n, v in (("a", "1"), ("a", "2"), ("b", None)))
    with tempfile.TemporaryDirectory() as d:
        write(d, "t", "baseline", 0, False, model=MODEL)
        write(d, "t", "treatment", 0, True, model=MODEL, plugin={**a1, "invocation": "hint"})
        write(d, "t", "treatment", 1, False, model=MODEL, plugin=a2)
        write(d, "t", "treatment", 2, True, model=MODEL, plugin=b)
        write(d, "t", "treatment", 6, False, model=MODEL, plugin={**a1, "invocation": "manual", "skill": "a:s"})
        write(d, "t", "treatment", 3, False, model="other", plugin=b)
        write(d, "t", "treatment", 4, False, agent={"modelUsage": {"claude-haiku-4-5-20251001": {}}})  # older run
        write(d, "t", "treatment", 5, False)  # older run, agent died: still counts
        out = report(d, "t")
        for row in ("treatment: a@1 | 1 | 100%", "treatment: a@2 (no guidance) | 1 | 0%", "treatment: b (no guidance) | 1 | 100%",
                    "treatment: unknown plugin | 1 | 0%",
                    "treatment: a@1 (manual /a:s) | 1 | 0%", "**delta vs baseline: a@1** | | +100 pts"):
            assert row in out, out
        out = report(d, "t", "--plugin", "a")
        assert "a@1" in out and "a@2" in out and "treatment: b" not in out and "unknown" not in out, out
        out = report(d, "t", "--plugin", "a@1")
        assert "a@2" not in out and "manual" in out and "**delta vs baseline: a@1** | | +100 pts" in out, out
        out = report(d, "t", "--model", "claude-haiku-4-5")
        assert "treatment: unknown plugin | 2 | 0%" in out and "a@1" not in out, out


def test_asked_column():
    with tempfile.TemporaryDirectory() as d:
        write(d, "t", "baseline", 0, False)
        write(d, "t", "treatment", 0, False, plugin={"name": "a", "invocation": "hint"})
        Path(d, "t-treatment-0-abcd1234.json").write_text(json.dumps(
            {"condition": "treatment", "score": {"passed": False, "asked": True}, "task_hash": "h",
             "plugin": {"name": "a", "invocation": "hint"}}))
        out = report(d, "t")
        assert "| baseline | 1 | 0% | 0% |" in out and "| treatment: a | 1 | 0% | 100% |" in out, out
        assert "| **delta vs baseline** | | +0 pts | +100 pts |" in out, out


def test_plugin_info():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d, "my-plugin")
        (p / ".claude-plugin").mkdir(parents=True)
        assert run.plugin_info(p) == {"name": "my-plugin", "version": None}
        (p / ".claude-plugin" / "plugin.json").write_text('{"name": "x", "version": "1.0"}')
        assert run.plugin_info(p) == {"name": "x", "version": "1.0"}
        check = lambda plugin, skill, ng=False: run.check_skill(type("A", (), {"plugin": plugin, "invoke_skill": skill, "no_guidance": ng}))
        (p / "skills" / "s").mkdir(parents=True)
        (p / "skills" / "s" / "SKILL.md").write_text("x")
        assert check(p, "x:s") is None and check(None, None) is None
        assert check(p, "x:nope") and check(p, "y:s") and check(None, "x:s") and check(p, "x:s", True)


def test_hit_limit():  # a run stopped by the account limit is discarded, not scored as a failure
    assert run.hit_limit({"agent": {"is_error": True, "result": "You've hit your 5-hour limit · resets 9:10pm (UTC)"}})
    assert not run.hit_limit({"agent": {"result": "Fixed the rate limit bug"}})


if __name__ == "__main__":
    test_variants_do_not_mix()
    test_cross_task()
    test_plugins_and_models_do_not_mix()
    test_asked_column()
    test_plugin_info()
    test_hit_limit()
    print("ok")
