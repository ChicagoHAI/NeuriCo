# AutoResearch

AutoResearch is one of NeuriCo's three research modes. It turns an initial
scored experiment into an iterative improvement loop. Each iteration proposes
one change, runs it, scores it against a sealed evaluation protocol, and keeps
the change only when it improves the current best result.

Fresh, continue, and bootstrap are entry paths within AutoResearch, not separate
user-facing research modes.

## Start AutoResearch

The following example creates a scored baseline and runs three improvement
iterations:

| Docker | Local `uv` |
| --- | --- |
| `./neurico run <idea_id> --provider claude --no-github --full-permissions --autoresearch --autoresearch-iterations 3` | `uv run python src/core/runner.py <idea_id> --provider claude --no-github --full-permissions --autoresearch --autoresearch-iterations 3` |

Omit `--no-github` when the idea has a configured GitHub repository. Replace
`claude` with `codex` or `agy` after authenticating that provider.

## Continue AutoResearch

Continue from a workspace that already contains a scored best result:

| Docker | Local `uv` |
| --- | --- |
| `./neurico run <idea_id> --provider claude --no-github --full-permissions --continue-autoresearch --autoresearch-iterations 3` | `uv run python src/core/runner.py <idea_id> --provider claude --no-github --full-permissions --continue-autoresearch --autoresearch-iterations 3` |

The existing workspace must have complete scoring files, a valid Git `HEAD`,
and no uncommitted changes. If an interrupted AutoResearch attempt left the
workspace dirty, add `--continue-recover`. This restores the current best
checkpoint, discards the incomplete attempt, and continues:

| Docker | Local `uv` |
| --- | --- |
| `./neurico run <idea_id> --provider claude --no-github --full-permissions --continue-autoresearch --continue-recover --autoresearch-iterations 3` | `uv run python src/core/runner.py <idea_id> --provider claude --no-github --full-permissions --continue-autoresearch --continue-recover --autoresearch-iterations 3` |

### Long runs on the DSI cluster

When NeuriCo runs on the DSI cluster itself, use `--compute-backend
dsi-slurm-native`. The agent submits each experiment as its own `sbatch` job
from the workspace (on the shared filesystem), so no single job has to cover
the whole AutoResearch run. Keep the controller alive on the session node (for
example in `tmux`), and if it is interrupted, resume with:

```bash
uv run python src/core/runner.py <idea_id> --compute-backend dsi-slurm-native \
  --continue-autoresearch --continue-recover --autoresearch-iterations N
```

With `dsi-slurm` or `dsi-slurm-native`, `--continue-recover` first cancels the
Slurm jobs recorded under the workspace's un-archived `dsi-slurm-artifacts/`
(the interrupted attempt's jobs). A bundle moves to `logs/interrupted/` only
after `squeue --states=all` confirms its job is gone or in a terminal state
(it waits up to a minute). Plain `squeue` hides suspended, stopped and
requeue-held jobs, which could still resume and write into the workspace, so
these count as still active. If a job is still active or `squeue` fails, its
bundle stays in `dsi-slurm-artifacts/` and recovery stops with the job IDs, so
you can check or `scancel` them and rerun `--continue-recover`. Recovery then
restores the best checkpoint, including tracked files such as
`scoring/results.json` that the interrupted scorer had cleared. The
interrupted attempt's jobs are not resubmitted; the next iteration starts a
new attempt.

With `dsi-slurm-native`, the sealed scorer (`scoring/eval.py`) also runs in a
Slurm job (`srun`, default `--partition=general --gres=gpu:1 --cpus-per-task=8
--mem=32G`) rather than on the session node. Override the resources with
`NEURICO_DSI_SCORER_SRUN_ARGS`. `--scorer-timeout` becomes the job's `--time`
limit, and NeuriCo waits up to an extra `NEURICO_DSI_SCORER_QUEUE_WAIT`
seconds (default 7200) for the job to be scheduled.

## Bootstrap an existing workspace

Bootstrap is for a workspace where Standard research already produced useful
outputs but no scored AutoResearch baseline exists. The baseline command curates
the existing workspace manifest, constructs the scoring contract, scores the
current implementation, creates the best checkpoint, and writes AutoResearch
continuation state. It does not run improvement iterations.

```bash
# Docker: create the continuation-ready baseline
./neurico run <idea_id> --provider claude --no-github \
  --bootstrap-autoresearch-baseline

# Docker: then run improvements
./neurico run <idea_id> --provider claude --no-github \
  --continue-autoresearch --autoresearch-iterations 3
```

```bash
# Local uv: create the continuation-ready baseline
uv run python src/core/runner.py <idea_id> --provider claude --no-github \
  --bootstrap-autoresearch-baseline

# Local uv: then run improvements
uv run python src/core/runner.py <idea_id> --provider claude --no-github \
  --continue-autoresearch --autoresearch-iterations 3
```

The lower-level `--bootstrap-rule-maker` flag retrofits a scoring protocol and
runs the scorer, but it is not the preferred entrypoint when the goal is a
continuation-ready AutoResearch baseline.

## How the loop works

```mermaid
flowchart TD
    A[Submitted idea] --> RF[Resource finder]
    RF --> RM[Rule maker creates sealed scoring protocol]
    RM --> ER[Initial experiment]
    ER --> SC[Score baseline]
    SC --> BEST[(Current best checkpoint)]
    BEST --> P[Propose one change]
    P --> RUN[Run candidate experiment]
    RUN --> SCORE[Score candidate]
    SCORE --> CMP{Improves current best?}
    CMP -->|yes| ACCEPT[Accept new best]
    CMP -->|no| REJECT[Restore previous best]
    ACCEPT --> P
    REJECT --> P
```

One iteration performs these steps:

1. Restore the current best checkpoint.
2. Write one proposed change to the attempt's `proposal.md`.
3. Apply the proposal and run the candidate experiment.
4. Execute the sealed evaluator and write candidate results.
5. Compare the candidate against the current best.
6. Accept the candidate as the new best or restore the previous best.

The workspace Git `HEAD` always represents the current best accepted result.
Rejected attempts remain available in the history directory for review.

## Main flags

| Flag | Type / default | Description |
| --- | --- | --- |
| `--autoresearch` | switch | Create the scored baseline, then enter the AutoResearch loop |
| `--continue-autoresearch` | switch | Resume from an existing scored best workspace |
| `--bootstrap-autoresearch-baseline` | switch | Convert an existing unscored workspace into a continuation-ready baseline |
| `--continue-recover` | switch | Restore the best checkpoint before continuing an interrupted run |
| `--autoresearch-iterations N` | integer, default `1` | Number of improvement iterations |
| `--autoresearch-history-dir PATH` | path, default `logs/experiment-autoresearch` | Attempt-history location |
| `--proposer-timeout SECONDS` | integer, default `900` | Timeout for proposal generation |
| `--rule-maker-timeout SECONDS` | integer, default `1800` | Timeout for scoring-contract construction |
| `--scorer-timeout SECONDS` | integer, default `600` | Timeout for scoring |
| `--manifest-trimmer-timeout SECONDS` | integer, default `300` | Timeout per manifest-trimmer call during bootstrap |
| `--bootstrap-rule-maker` | switch | Lower-level scoring-only retrofit for an existing workspace |

`--autoresearch`, `--continue-autoresearch`, and
`--bootstrap-autoresearch-baseline` are mutually exclusive entry paths.

## Outputs

- Current best score: `scoring/results.json`.
- Current best implementation: the workspace Git `HEAD`.
- Attempt history:
  `logs/experiment-autoresearch/<parent_sha>/attempt-<n>/`.
- Per-attempt artifacts: proposal, results, and accept/reject decision.
- Optional paper: `paper_draft/` when `--write-paper` is enabled.

### Publishing papers to GitHub

AutoResearch leaves `paper/` and `paper_draft/` out of experiment checkpoints.
They can appear as untracked files in `git status`. GitHub publication includes
them using normal Git ignore rules and leaves the local experiment at its
scored checkpoint so continuation can reuse the same attempt history.

Older workspaces may already exclude these directories in `.git/info/exclude`.
NeuriCo preserves those rules. Use `git check-ignore -v paper_draft/main.tex`
to see which rule is keeping a draft out of publication.

For human-guided iterative research, use HITL AutoResearch instead. See
[`HITL_AUTORESEARCH.md`](HITL_AUTORESEARCH.md).
