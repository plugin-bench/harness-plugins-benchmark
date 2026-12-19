# Contributing

Contributions are welcome: tasks, sources, fixes, docs.

## Set up

```bash
git clone https://github.com/plugin-bench/harness-plugins-benchmark.git && cd harness-plugins-benchmark
docker build -f Dockerfile.base -t benchmark-base:latest .
python -m py_compile harness/*.py     # quick sanity check
```

The harness is plain Python, standard library only.

## Ways to help

<div class="grid cards" markdown>

-   **Add a task**

    Tasks live in their own repo or dataset, not here. [How](adding-a-task.md).

-   **Add a source**

    A module shaped like `harness/swe.py` (`LANGUAGE`, ids, `sample`, `materialize`), registered in `SOURCES` in `harness/bench.py`.

-   **Calibrate a model**

    Run `./bench calibrate --model <id>` and send the `calibration/<source>.<model>.json`. One file per model.

-   **Pick from the roadmap**

    The [roadmap](roadmap.md) says what is wanted, in priority order.

</div>

## Ground rules

- Respect the [design principles](../concepts/principles.md): no composite score, no excluded runs, public tasks only.
- Keep it simple: standard library first, no new dependency for what a few lines do.
- Do not commit reports or `cache/`.
- Changing a task changes its hash and starts a new baseline pool: that is expected.
