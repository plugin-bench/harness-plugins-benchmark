# Harness Plugins Benchmark

Measures how much a plugin for a coding-agent harness (hooks, skills, MCP tools, …)
actually improves performance versus the same harness without it. Today it supports
**Claude Code**; supporting other harnesses is the long-term goal.

A task is a prompt run against a throwaway copy of a target project. The
agent never sees the test suite that scores it — only the prompt does.

The agentic scoring approach (a real agent doing real work, scored on the
diff it leaves behind against a hidden test suite) is inspired by the
benchmark in [DietrichGebert/ponytail](https://github.com/DietrichGebert/ponytail).

## Documentation

Full docs: **https://plugin-bench.github.io/harness-plugins-benchmark/**

- [Install](docs/getting-started/install.md) and [quickstart](docs/getting-started/quickstart.md)
- [The workflow](docs/guide/workflow.md), [calibration](docs/guide/calibration.md), [reading a report](docs/guide/reports.md)
- [CLI reference](docs/reference/cli.md)
- [Contributing](docs/contributing/index.md) and [roadmap](docs/contributing/roadmap.md)
