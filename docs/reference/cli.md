# CLI

`./bench <command> [options]`. Every option after the command goes to the underlying script, so
`./bench calibrate --help` shows the real options.

| Command | Runs | Presets |
|---|---|---|
| `calibrate` | `harness/calibrate.py` | |
| `baseline` | `harness/bench.py` | `--calibrated --pool-tag fresh --cleanup-images --baseline-pool-min 15 --n 100000` (all "sometimes" tasks) |
| `run` | `harness/bench.py` | `--calibrated --pool-tag fresh --cleanup-images` |
| `report` | `harness/report.py` | |

`python harness/asked.py` judges the failed runs recorded before the `asked` column existed (new runs are judged as
they finish).
| `docker up\|down` | `harness/docker-bench.sh` | needs `sudo` |

## `calibrate`

```bash
./bench calibrate --n 40 --kind feature --runs 10 --target 20 [options]
```

Options are described in [Calibration](../guide/calibration.md).

## `baseline`

```bash
./bench baseline [--n 10] [--baseline-pool-min 15]
```

Runs fresh baselines on the calibrated "sometimes" tasks. Without `--n` it covers all of them: 42 tasks x 15 runs
x 2 prompt versions (clear and vague) is over 1,200 runs, so use `--n` to start smaller.

## `run`

```bash
./bench run --plugin <dir> --n 20 --runs 15 [--model M] [--tasks-parallel T] [--parallel P]
            [--invoke-skill PLUGIN:SKILL | --no-guidance]
```

How the agent reaches the plugin:

| Option | What the agent gets | Use it to test |
|---|---|---|
| *(default)* | One line added to the system prompt: "The X plugin is installed. Use it for the task when it is appropriate." | The whole plugin, as someone who installed it on purpose would use it. |
| `--invoke-skill PLUGIN:SKILL` | The task starts with `/PLUGIN:SKILL`, as if typed by hand. | One skill, especially one meant to be called by hand. |
| `--no-guidance` | Nothing: the plugin must trigger on its own. | Whether the plugin's hooks and skill descriptions trigger on their own. |

Several `run` processes can go at once (for example one per invocation mode): they share the network proxy.
If a run stops on your account's usage limit, the bench discards it (it would count as a failure) and starts no new
run; the runs already going finish. After the reset, run again with `--ids` set to the tasks left unfinished (treatment
runs are not topped up: a task given twice gets twice the runs; baselines are, through the pool).

## `report`

```bash
./bench report --task <task-id> [--model M] [--plugin NAME[@VERSION]]
./bench report --task <id>,<id>,... [--model M] [--plugin NAME[@VERSION]]
./bench report --all [--model M] [--plugin NAME[@VERSION]]
```

One row per plugin version and option (`no guidance` and `manual /skill` runs get their own rows). `--plugin` keeps only one plugin, `--model` (default Haiku 5.5) only one model.

With several tasks (a comma list, or `--all` for every task with treatment runs), the report prints one table per treatment: a row per task (passes and cost change), then the mean over tasks for all prompts, the clear prompt and the vague prompt, each with a 95% bootstrap interval. Each task weighs the same; the clear and vague prompts of a task are resampled together.

A warning goes to stderr when a row has fewer than 5 runs.

## Environment

| Variable | Effect |
|---|---|
| `BENCH_REPORTS_DIR` | Where reports are written and read (default `reports/`). Point it at another repo. |
| `BENCH_DOCKER_DIR`, `BENCH_DOCKER_IMG`, `BENCH_DOCKER_SIZE` | The dedicated daemon, see [Docker and disk](../guide/docker.md). |
| `DOCKER_HOST` | Docker socket used (default: the dedicated daemon). |
| `ANTHROPIC_API_KEY` | API key, instead of an OAuth login. |
