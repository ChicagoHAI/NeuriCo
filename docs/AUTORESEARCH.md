<a id="autoresearch"></a>

# Legacy AutoResearch

> [!IMPORTANT]
> For new runs, use [managed AutoResearch](HITL_AUTORESEARCH.md).
> Open `hitl-web` or `hitl-cli`, choose **AutoResearch**, and set **Auto**
> to **Yes** for autonomous research or **No** for Full HITL.
> This page covers existing standalone workspaces and scripts that use
> `--autoresearch` or `--continue-autoresearch`.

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

Continuation requires the original workspace and its Git history. With GitHub
enabled, continuation looks up the recorded repository name. It uses the idea
ID only when no repository name was recorded. If the workspace is missing,
the runner stops without creating a GitHub repository or changing the recorded
repository. Restore or remount the workspace and retry.

The workspace must have a valid Git `HEAD` and no uncommitted changes.
Even with `--autoresearch-iterations 0`, continuation checks for
`scoring/eval.py`, `scoring/targets.json`, `scoring/interface.md` and
`scoring/results.json`. It checks that the saved score can be compared without
running the evaluator again. The legacy continuation CLI exits with code 1
on failure. Normal experiment rejections still count as completed iterations.

After an interruption, add `--continue-recover`
even when Git reports a clean workspace. An unfinished attempt can change
ignored model weights without changing Git status. While an attempt is
unfinished, standalone ordinary research, comment mode, and fresh
`--autoresearch` runs are blocked in that workspace.
Use `--continue-autoresearch --continue-recover` to resume. The runner cancels
stale Slurm jobs and recovers the saved checkpoint before creating directories
or staging resources. Both ordinary continuation and recovery skip the automatic
Git pull so remote changes cannot overwrite local weights before backup.
Recovery reuses the restored functions and leaves the scored workspace contract
intact.
If an evaluation function differs from the recovered copy, restore the
original function or start a new run with the changed evaluation criteria.
The runner checks the workspace again before starting the next experiment.

Each attempt records which backup to use
in `.neurico/autoresearch_current_attempt.json`. Clearing training logs leaves
this recovery state intact. Older runs can still recover using the marker in
`logs/experiment-autoresearch/.current_attempt`. Only this older location
accepts a plain-text attempt ID. If the marker in `.neurico/` is empty or
invalid, recovery stops and preserves the backup. Restore a valid copy of the
marker before retrying. `--acknowledge-legacy-outputs` cannot bypass this check.

If the attempt outcome was already saved before the interruption, recovery keeps
that result and finalizes the acceptance in experiment history. Otherwise it
restores the saved best, including ignored outputs, and marks any pending
acceptance as interrupted. Recovery also reactivates tips cleared or pruned
by a rolled-back attempt and keeps newly added tips. The runner publishes to
GitHub and uploads datasets only if continuation succeeds and no unfinished
attempt marker remains. If validation fails after recovery, the runner skips
both publication steps.

If sealing or restoring the evaluator fails, AutoResearch stops immediately,
keeps the attempt marker and available backups, and skips publication.
Fix the reported problem and run `--continue-recover`.

If the worker stopped with the evaluator sealed, recovery verifies the sealed
files before restoring them. If recovery itself stops partway through,
retry the same command. It verifies files already restored to the workspace
and resumes moving the remaining files. If both copies of a file exist,
resolve the reported conflict manually and retry. Once all files are verified,
recovery moves the sealed directory and its manifest together into temporary
storage. If deletion fails, the next seal or evaluator recovery retries cleanup.
Recovery also removes
temporary state writes that it can identify as belonging to the interrupted
attempt.

| Docker | Local `uv` |
| --- | --- |
| `./neurico run <idea_id> --provider claude --no-github --full-permissions --continue-autoresearch --continue-recover --autoresearch-iterations 3` | `uv run python src/core/runner.py <idea_id> --provider claude --no-github --full-permissions --continue-autoresearch --continue-recover --autoresearch-iterations 3` |

For an interruption that predates backups, recovery restores Git and stops
with a warning if it cannot verify the ignored outputs. Verify or regenerate
the weights and confirm that the recorded score still matches them. Then
rerun the recovery command with `--acknowledge-legacy-outputs`. This flag
cannot bypass a missing or corrupt backup required by a newer attempt.

### Choosing the history directory

For a fresh or bootstrapped legacy baseline, use the default
`logs/experiment-autoresearch/` or pass `--autoresearch-history-dir PATH`
with a directory outside the workspace. Other in-workspace paths can enter
Git checkpoints and are rejected, even when Git ignores them.

Continuation reuses the saved directory. Omit the flag or provide a path
that resolves to the same location. If the directory is missing, restore it
at its saved location before continuing.

### Backups of ignored outputs

Before an attempt, legacy AutoResearch backs up Git-ignored experiment outputs
such as model checkpoints. Shared directories such as top-level `models/`,
`datasets/`, `data/`, environments, caches and logs are excluded. Keep scored
checkpoints under an output directory such as `results/`. The backup
preserves symlinks themselves. A link target
needs its own backup if it falls outside the captured files.

Backups live in `.neurico_ignored_outputs/` beside the workspace, grouped by
workspace name and path hash. Each session starts with a fresh backup. Every
accepted result gets a unique snapshot even if the Git commit stays the same.
Consecutive rejected attempts reuse the current baseline. Keep the same
workspace location and backup settings through recovery. If you change weights
between sessions, verify the score before continuing. A fresh backup preserves
your files but does not rerun the evaluator.

| Environment variable | Behavior |
| --- | --- |
| `NEURICO_IGNORED_OUTPUT_SNAPSHOT_DIR` | Overrides the backup base directory. Use persistent storage outside the workspace. |
| `NEURICO_IGNORED_OUTPUT_SNAPSHOT_MAX_GB` | Limits each new snapshot to 20 GiB by default. Increase it and retry if capture exceeds the limit. |
| `NEURICO_IGNORED_OUTPUT_REJECTED_KEEP` | Retains the last three sets of new files from rejected attempts per snapshot by default. They expire when the associated snapshot is pruned. |

Leave space for the saved best, the current parent, and rejected outputs.
Rollback stages a temporary copy outside the workspace on the same filesystem
and verifies SHA-256 checksums before replacing files. Recovery cleans up
abandoned backup and restoration directories marked as belonging to this
workspace. Rollback records ignored paths before resetting Git so it can
archive new outputs even if the experiment changed `.gitignore`. Files that
were already untracked and visible to Git before the attempt are protected.

If a non-empty directory or symlink blocks restoration of a regular file,
rollback stops and preserves the backup. Move the conflicting entry **outside
the research workspace** before retrying with `--continue-recover`. Renaming
it inside the workspace can leave it at a Git-ignored path. Rollback may
archive those files as rejected outputs and later delete them. An empty
directory can be replaced automatically.

If the initial backup fails, the agent does not start and no attempt number
is used. Retrying keeps the proposal history intact. If saving an accepted
result or restoring the parent fails, keep the backup and attempt marker,
correct the storage or backup problem, then retry with `--continue-recover`.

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
5. Compare the candidate against the current best only if evaluation succeeds.
6. Accept an improvement or restore the previous best before the next iteration.
   A failed evaluation always rejects the candidate, even if it wrote a higher score.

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
  `logs/experiment-autoresearch/<parent_sha>/attempt_<n>/` by default.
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
