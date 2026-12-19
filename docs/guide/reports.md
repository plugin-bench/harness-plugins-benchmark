# Reading a report

```bash
./bench report --task <task-id>
```

The report has one row without the plugin (**baseline**), one row with it (**treatment**), and the difference
(**delta vs baseline**). Values are averages over all the runs found for the task.

## Start with these columns

| condition | runs | pass rate | avg duration | avg cost |
|---|---|---|---|---|
| baseline | 15 | 40% | 127.1s | $0.215 |
| treatment: my-plugin@1.0.0 | 15 | 60% | 113.0s | $0.180 |
| **delta vs baseline** | | +20 pts | -11% | -16% |

*Illustrative numbers.* Read it in this order:

1. **Pass rate:** does the code work more often? Here, 9 runs out of 15 instead of 6.
2. **Cost and duration:** what does it cost to get there? Here, both go down.
3. **Runs:** is there enough data? With 3 runs, a single success moves the pass rate by 33 points. Even with 15, look
   for the same trend on several tasks before you conclude.

## Across tasks

One task proves little. Once a benchmark is done, read every task at once:

```bash
./bench report --all --plugin my-plugin
```

| task | baseline passed | treatment passed | pass delta | cost delta | time delta | output tokens delta | code lines delta | test lines delta |
|---|---|---|---|---|---|---|---|---|
| org__repo-1 | 8/15 | 13/15 | +33 pts | +1% | -12% | -20% | -45% | +10% |
| org__repo-1--vague | 4/15 | 4/15 | +0 pts | -19% | -8% | -25% | -30% | n/a |
| ... | | | | | | | | |
| **mean, all prompts** (20) | 166/300 | 161/300 | -1.7 pts [-8.0, +5.7] | -3.6% [-8.8, +4.4] | ... | ... | ... | ... |

*Illustrative numbers.* Every delta but the pass rate compares the mean per run, in % of the baseline. **Code lines**
counts the lines the agent added or removed outside test files, **test lines** those in test files (a path containing
"test"). Runs made before line counting was added have none and are left out of these two columns; `n/a` means no
run, or a baseline that changed nothing. The bracket is the 95% interval: if it contains 0, the benchmark cannot tell the plugin from no
plugin. Each task weighs the same, so one easy task cannot hide a loss elsewhere. Rows for the clear and the vague
prompt alone follow the mean.

## Then the details

The command prints these columns in the same table:

| Column | Meaning |
|---|---|
| asked | Share of runs that failed because the agent stopped to ask a question (a clarification, a choice between options). In `claude -p` nobody answers, so these runs count as failures in the pass rate; a Haiku judge reads the agent's last message to tell them apart. |
| tokens in, tokens out | Text read (outside the cache) and written by the model. |
| cache read, cache write | Text reused from, or saved to, the prompt cache. |
| avg turns | Number of back-and-forth steps the agent took. |
| skill used | Share of runs where the agent called a skill. |
| mcp used | Share of runs where the agent called an MCP tool. |

## Several plugins

Each plugin version gets its own **treatment** row and its own delta, never mixed. The same goes for the way the
agent reached the plugin ([`run` options](../reference/cli.md#run)): `my-plugin@1.0.0` (one-line hint, the default),
`my-plugin@1.0.0 (no guidance)` and `my-plugin@1.0.0 (manual /my-plugin:skill)` are three separate rows. Runs made
before this was recorded show as `no guidance`. To see only one plugin:

```bash
./bench report --task <task-id> --plugin my-plugin          # every version
./bench report --task <task-id> --plugin my-plugin@1.0.0    # this version
```

## Which columns to read for which claim

!!! tip "Always read the whole row"
    A plugin claim is only credible if the other columns do not degrade.

| The plugin claims | Look at | Also check it did not hurt |
|---|---|---|
| fewer tokens | tokens in/out, cost | pass rate, avg turns, duration |
| better quality | pass rate | cost, duration, tokens |
| better cache use | cache read, cache write | cost, tokens in |
| lower latency | avg duration, avg turns | pass rate, cost |

## Reading the usage columns

A low usage rate with a large pass-rate delta usually means a hook, not the skill or MCP path, is doing the work.
A low usage rate with no delta means the plugin mostly went unused on that task. Both are valid results:
**no run is ever excluded.**

## Expected and forbidden tools

A task can declare `expected_tools` and `forbidden_tools` (name prefixes) in its `task.json`. The report then adds two
columns with the share of runs that called them. This is detection only.

## Stale reports

`report` reads every matching file made with `--model`. Runs of the same plugin version are averaged together, so bump
the version in `plugin.json` when the plugin changes, or delete the old files. Runs made before the plugin was recorded
appear as **unknown plugin**.
