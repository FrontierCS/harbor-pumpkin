# Tutorial: run Pumpkin workflows with Harbor

This tutorial runs [FrontierCS-2](https://github.com/FrontierCS/FrontierCS-2) tasks through
[Harbor](https://github.com/harbor-framework/harbor) with harbor-pumpkin. Harbor handles the job
side: datasets, concurrency, retries, `result.json`, job summaries and `harbor view`. Pumpkin runs
each trial exactly as `pumpkin run` would.

You need neither a Harbor fork nor a Harbor plugin. harbor-pumpkin works with the Harbor on PyPI
through Harbor's import paths:

| What | Import path |
| --- | --- |
| environment (`-e`) | `harbor_pumpkin.environment:PumpkinEnvironment` |
| agent (`-a`) | `harbor_pumpkin.agent:PumpkinAgent` |

Use the two together: the agent runs only in this environment, and this environment runs only
this agent.

## 1. Install

```bash
uv venv && source .venv/bin/activate
uv pip install harbor harbor-pumpkin
```

The only dependency of harbor-pumpkin is `harbor>=0.27.0`. To install both as one command-line
tool instead, run `uv tool install harbor --with harbor-pumpkin`.

## 2. Set up Pumpkin

Pumpkin reads its own configuration, `~/.config/pumpkin/pumpkin.toml`. That file holds the
providers (Docker, Modal, EC2), the controller and the model keys. Harbor never sees those keys,
so it needs no API keys and no `--skip-credential-checks`. See `pumpkin help config` for the
format, or pass another file with `--ek config=<path>`.

harbor-pumpkin picks the `pumpkin` binary in this order:

1. `--ek binary=<path>`
2. `$PUMPKIN_BIN`
3. the workflow repository's own `./pumpkin` launcher (FrontierCS-2 has one, which pins its
   Pumpkin)
4. the Pumpkin release that harbor-pumpkin pins, downloaded on first use (Linux x86-64 only)

## 3. Turn the workflows into a Harbor dataset

A Harbor dataset is a directory of tasks. `harbor-pumpkin-tasks` writes one Harbor task for each
`tasks/<name>/task.star` of a workflow repository:

```bash
git clone -b pumpkin https://github.com/FrontierCS/FrontierCS-2
harbor-pumpkin-tasks FrontierCS-2 ./fcs-tasks --arg deadline_seconds=3600
```

To write only some tasks, list their names after the output directory, for example
`... ./fcs-tasks binary_fuse_filter polygon`. Each task looks like this:

```text
fcs-tasks/binary_fuse_filter/
├── task.toml               # name, description, Harbor's timeouts
├── instruction.md          # shown in harbor view
├── environment/pumpkin.toml
└── tests/test.sh           # placeholder; the environment answers it
```

```toml
# environment/pumpkin.toml
workflow = "/abs/path/FrontierCS-2/tasks/binary_fuse_filter/task.star"

[args]
deadline_seconds = 3600
```

`harbor-pumpkin-tasks` takes these options:

| Option | Meaning |
| --- | --- |
| `--arg k=v` | a default workflow arg for every task (repeatable) |
| `--reward k` | use only this value of the final call as a reward (repeatable; default: every number) |
| `--agent-timeout-sec` | Harbor's agent timeout (default: `deadline_seconds` + 300 s, or 24 h) |
| `--verifier-timeout-sec` | Harbor's verifier timeout (default: 6 h) |

The workflow path is absolute, so keep the FrontierCS-2 clone where it is.

## 4. Run one task

First try the reference solution. It needs no model:

```bash
harbor run -p ./fcs-tasks/binary_fuse_filter -o jobs --job-name first \
  -e harbor_pumpkin.environment:PumpkinEnvironment \
  -a harbor_pumpkin.agent:PumpkinAgent --ak agent=reference
```

`--ak agent=` sets the workflow's `agent` arg, here `reference`; `oracle` is an alias for
`reference`. Harbor prints the reward when the trial ends. A FrontierCS-2 task scores about 50
with its reference solution: `binary_fuse_filter` scored 49.9–50.0 in our runs.

## 5. Run an agent on many tasks

```bash
harbor run -p ./fcs-tasks -n 8 -o jobs --job-name sonnet \
  -e harbor_pumpkin.environment:PumpkinEnvironment \
  -a harbor_pumpkin.agent:PumpkinAgent \
  --ak agent=claude-code -m anthropic/claude-sonnet-5-5
```

- `-n 8` runs 8 trials at once. Each trial is one `pumpkin run`.
- `-m provider/model` sets the workflow's `model` arg to the model without its provider, here
  `claude-sonnet-5-5`.
- `--effort high`, or `--ak effort=high`, sets the workflow's `effort` arg.
- `--ak args=k=v,k2=v2` sets any other workflow arg, such as
  `--ak args=deadline_seconds=1800`.

The args are merged in this order, and later sources win: the `.star` defaults, then
`environment/pumpkin.toml` `[args]`, then `-m`, then `--ak args`, then `--ak agent/model/effort`.

## 6. Compare agents in one job

Put the job in a config file, and list one agent entry per workflow agent:

```yaml
# job.yaml
job_name: compare
jobs_dir: jobs
n_concurrent_trials: 8
datasets:
  - path: fcs-tasks
environment:
  import_path: harbor_pumpkin.environment:PumpkinEnvironment
agents:
  - import_path: harbor_pumpkin.agent:PumpkinAgent
    kwargs: {agent: claude-code}
    model_name: anthropic/claude-sonnet-5-5
  - import_path: harbor_pumpkin.agent:PumpkinAgent
    kwargs: {agent: codex}
    model_name: openai/gpt-5.5
```

```bash
harbor run -c job.yaml
```

Harbor knows each of these agents as `pumpkin:<agent>`, so the job summary keeps them apart:
`pumpkin:claude-code__claude-sonnet-5-5__fcs-tasks` and `pumpkin:codex__gpt-5.5__fcs-tasks`.
Put the environment's options under `kwargs:` too, for example `config:` or `binary:`.

## 7. Read the results

```text
jobs/sonnet/
├── result.json                     # the job: trial counts, mean rewards per agent
└── binary_fuse_filter__AbC123/
    ├── result.json                 # the trial: rewards, timing, exception
    ├── trial.log                   # Pumpkin's progress
    ├── verifier/reward.json        # the rewards: {"score": 49.98, "beats_reference": 0}
    ├── verifier/result.json        # everything the final call returned (summary, metrics)
    ├── verifier/test-stdout.txt    # why there is no reward, if there is none
    ├── agent/                      # the agents' log/ and out/
    ├── artifacts/                  # the submission
    └── pumpkin/<run id>/           # Pumpkin's own record of the run
```

- `harbor view jobs` browses jobs and trials.
- `pumpkin view --runs jobs/sonnet/binary_fuse_filter__AbC123/pumpkin` opens the Pumpkin record.
- `pumpkin ls --runs <trial>/pumpkin` lists the run.

## 8. Timeouts

Pumpkin limits the agents' work with the run's deadline, and the final call with its own
timeout. Harbor's timeouts are only a safety net behind them:

- When a task sets `deadline_seconds`, harbor-pumpkin sets the workflow's deadline from Harbor's
  agent timeout: Harbor's timeout minus 300 s for startup. So Harbor's usual flags shorten or
  lengthen the agents' work. For example, with `--arg deadline_seconds=3600` and
  `--agent-timeout-multiplier 0.25`, the agents get 675 s. `--ak args=deadline_seconds=<s>`
  still wins.
- The verifier timeout defaults to 6 hours. FrontierCS-2's slowest final call takes 4 hours.
- When a run starts, the trial log warns if Harbor would stop the trial before the run itself
  would.

## 9. When a trial has no reward

| What `result.json` shows | What happened |
| --- | --- |
| `AgentTimeoutError`, with a reward | the agents used up their deadline; the submission was still graded |
| `NonZeroAgentExitCodeError`, with a reward | an agent exited with an error; its submission was still graded |
| `RewardFileNotFoundError` | there was no submission; `verifier/test-stdout.txt` says why |
| `VerifierTimeoutError` | the final call timed out |
| `PumpkinRunError` | the run failed or was interrupted; see `trial.log` |

Ctrl-C, a Harbor timeout and `--disable-verification` all cancel the trial's Pumpkin run
(`pumpkin cancel`), so no sandbox is left running. If the local provider has no room, the trial
waits and retries for up to `--ek capacity_wait_sec` (default 3600).

## Options

| Option | Default | Meaning |
| --- | --- | --- |
| `--ek config=` | `~/.config/pumpkin/pumpkin.toml` | Pumpkin's configuration |
| `--ek binary=` | see [step 2](#2-set-up-pumpkin) | the `pumpkin` to run |
| `--ek capacity_wait_sec=` | `3600` | how long to retry while the local provider has no room |
| `--ak agent=` | the task's `[args]` | the workflow's `agent` arg |
| `-m p/model`, `--ak model=` | | the workflow's `model` arg |
| `--effort`, `--ak effort=` | | the workflow's `effort` arg |
| `--ak args=` | | other workflow args: `k=v,k2=v2` or a JSON object |
