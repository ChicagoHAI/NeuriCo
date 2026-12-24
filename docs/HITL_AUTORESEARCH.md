<a id="hitl-autoresearch-design-and-workflow"></a>

# Managed AutoResearch

Use managed AutoResearch for new iterative research projects. The manager
coordinates workers, evaluates proposals, and tracks scored checkpoints.
Choose **Auto → Yes** (default) for autonomous research or **Auto → No** for
human review at key decisions (Full HITL). Both use the same workflow and
recovery. Enable **Focused mode** at workspace creation to keep experiments
within the selected research direction.

## Start HITL AutoResearch

HITL AutoResearch has two interfaces backed by the same manager conversation,
human requests, frontier, and workspace run state.

| Interface | Docker | Local `uv` |
| --- | --- | --- |
| Web | `./neurico hitl-web <idea_id>` | `uv run python src/cli/hitl_web.py <idea_id>` |
| Terminal | `./neurico hitl-cli <idea_id>` | `uv run python src/cli/hitl_cli.py <idea_id>` |

Open **Start research** in the browser or enter `/run` in the terminal.
Select **AutoResearch** under **Research**, choose the **Auto** setting,
and review the remaining options before starting. To continue, reopen the
same idea and follow the same steps. NeuriCo detects the saved research
frontier automatically.

Proposal generation defaults to **Single**. For a broader proposal search,
choose **Independent ranked** and set 2–5 proposers and 2–9 reviewers. Panel
counts appear only for that mode. Choose **Collaborative** for a team discussion. The interface reports progress from the
persisted proposal round, so the same stage and completed-task count remain
visible after an interruption.

The Docker commands run both the manager and research workers in the container.
The local commands run both through the local `uv` environment.

## Native Slurm

Run the local `uv` interface on a host that can submit Slurm jobs. At DSI, follow
the [session node guidance](https://cluster-policy.ds.uchicago.edu/using-the-cluster/login-nodes/).
Keep NeuriCo, the workspace, its parent directory and the research Python
environment on shared storage visible at the same paths on compute nodes.
Check your account, partition, file permissions, locking and Python environment
with a small batch job before running a long experiment.

If compute nodes cannot access your home directory, put the caches and
Python installation on shared storage. Replace `/net/<path>` with your
shared directory before running `uv sync`.

```bash
export UV_CACHE_DIR="/net/<path>/uv/cache"
export UV_PYTHON_INSTALL_DIR="/net/<path>/uv/python"
export HF_HOME="/net/<path>/hf_cache"
```

Select **Compute → Native Slurm** in the web interface or enter
`dsi-slurm-native` at the terminal `/run` compute prompt. Local is the initial
default. The workspace remembers native selection on restart. Resolve pending
work before switching backends. Both Auto and Full use the same mechanism for
Ordinary research, AutoResearch and baseline construction.

NeuriCo requires `sbatch`, `scontrol`, `squeue`, `sacct` and `scancel` on the
controller. Jobs must support held submission, release and accounting. There
is no SSH transfer or local fallback. Worker scripts select resources with
`#SBATCH`. Managed scoring runs in its own batch job from the private scorer
worktree.

### Scoring resources

AutoResearch and baseline construction use a private scorer in Auto and Full
HITL, including focused mode. Ordinary research skips scorer setup in both
interfaces and leaves saved settings unchanged.

In the browser, selecting **Native Slurm** opens **Scoring resources**.
In terminal `/run`, select `dsi-slurm-native` and press Enter at each prompt
to keep the displayed value. Use `-` to clear an optional terminal setting
or `/cancel` to leave setup. These choices apply to the sealed scorer only.

| Setting | First interactive launch | How to choose |
| --- | --- | --- |
| Partition | `general` | Enter a partition available to your account. |
| GPU count | 1 | Enter 0 for CPU-only scoring. |
| GPU type | Any | Leave blank for any GPU, or enter a site type such as `a100`. Two of that type request `--gres=gpu:a100:2`. |
| CPUs | 8 | CPUs per task. |
| Host memory | `32G` | Positive whole number with K, M, G or T. |
| Time per job | `01:00:00` | Use HH:MM:SS or D-HH:MM:SS. Queue time counts toward the overall AutoResearch budget. |
| Advanced options | Empty | Account, QoS, constraint and excluded nodes are optional. |

The runtime saves the accepted settings in `.neurico/hitl/control/scorer_resources.json`
after checking access to Slurm. Continuing a workspace shows its previous
values, including after a switch to local compute. Changing settings affects
new scoring submissions. Cached scores remain valid and workers cannot change
the active selection through their tools.

For scripted managed AutoResearch launches, pass `--scorer-resources FILE` with a JSON
object. For example, save the following CPU-only configuration as `cpu.json`.

```json
{"partition":"general","gpu_count":0,"cpus":4,"memory":"8G","time":"00:20:00"}
```

```bash
uv run python src/core/runner.py IDEA_ID --hitl-autoresearch cli --auto \
  --compute-backend dsi-slurm-native --scorer-resources cpu.json
```

Optional JSON keys are `gpu_type`, `account`, `qos`, `constraint` and `exclude`.
An explicit selection overrides saved settings. Direct scored launches without either
use the earlier `NEURICO_DSI_SCORER_ARGS` fallback and its ten-minute limit
when no other timeout is set. Users migrating from that variable should enter
their settings in the interface once. The runtime passes a limited environment
to jobs. Configure dependencies explicitly in the shared environment.

### Experiment jobs

During authorized execution, `hitl-slurm list` returns all active experiments
in the `active` array. `hitl-slurm list --all` also returns every inactive
experiment from this run in `inactive`, newest submissions first. After a
worker replacement, use `--all` to check for jobs that finished during the
handoff. Both views exclude private scoring jobs and earlier launches.
Workers use `hitl-slurm submit SCRIPT`, then
`hitl-slurm status ID`, `hitl-slurm wait ID` or `hitl-slurm cancel ID`.
Replace deprecated `#SLURM` directives with `#SBATCH`. Omit `--wait` and
`-W`, including combinations such as `-QW`. These options
would prevent the submission client from returning before the runtime can
release the held job. The helper rejects them before submission.
If a submit reply is lost or truncated, retry the same script with the
printed `--key` so the runtime can find the original submission. A replacement
worker can reuse that key during the same run. Use the original script path.
Once registered, a retry retrieves the original submission even if the file
has changed or been deleted. A fresh submission always validates the file.
If the scheduler client was interrupted, the runtime checks for a held job
before reporting a failed submission. If the release reply was lost but
accounting confirms execution, the helper returns the verified job outcome.

When some array tasks fail and others are cancelled, the job reports a
failure. Use status or wait to inspect the individual outcomes.
For cancelled arrays, `cancel`, `status` and `wait` include per-task
`outcomes` so a replacement worker can identify completed tasks.
When the controller confirms cancellation but accounting omits the task
or still describes a previous execution, the cancelled task's exit code
is empty. Verify any existing outputs before reuse.
Status and wait check only the requested experiment. If verification fails
for one job, both list views include an `error` on that entry alongside its
last known state. Other jobs still update. A failed shared queue query
returns a command error. Phase completion requires a fresh check of all
experiments and remains blocked by any active or unverifiable job.
The helper returns a private log directory. Each submission has a `job.json`
and separate output and error files under `.neurico/runs/<launch>/slurm/<submission>/`.
Keep scientific outputs in the normal workspace locations.

When a provider exits on a POSIX host, NeuriCo checks that its local process
group is empty. This check cannot detect a process that detached from the group.
The same cleanup runs if tracking, prompt delivery or logging fails after launch.
If a managed worker closes its input before receiving the full prompt, the
runtime treats that as a provider failure after confirming cleanup. The usual
replacement rules and three-consecutive-failure limit apply.

A replacement in the same run can monitor or cancel existing allocations,
even if the previous worker exited during a local `hitl-slurm wait`. The
runtime blocks phase finish while any experiment is active or unverified.
Abandoning an attempt, Stop and budget expiry cancel managed jobs.
If cleanup fails for one job, NeuriCo still cancels and verifies the other
jobs it can identify. It reports unresolved jobs together and blocks recovery
until cleanup succeeds. If the queue is unavailable, NeuriCo cannot verify
ownership or termination and leaves outstanding records pending.

If NeuriCo cannot confirm local cleanup, it blocks replacement and records
the host and process group in `.neurico/hitl/control/local-cleanup-<pgid>.json`.
Check the reported group on that host and retry there after it exits. NeuriCo
checks the group again before recovery and never signals a group from a saved
record.

After a controller interruption, launch the same workspace again. NeuriCo
cancels verified outstanding jobs before existing HITL recovery. A warning
about cancelled experiments survives repeated restarts until a managed worker
receives it and exits successfully, including after an allowed switch to local
compute. Check partial outputs before reuse.
NeuriCo does not adopt prior allocations. When submission was interrupted before a job ID
was saved, NeuriCo checks the queue up to three times, three seconds apart.
If all three checks succeed and find no matching job, the registry marks
the submission `ABANDONED`. A matching held job is cancelled.
If cleanup cannot be confirmed, check the
reported job ID or `neurico-<submission>` tag with the same cluster account,
restore scheduler access and retry. NeuriCo never cancels untracked jobs by
directory alone. Direct shell submissions bypass tracking.

See the [implementation plan and cluster checks](HITL_NATIVE_SLURM_DESIGN.md).

## Design Goals

The HITL path is organized around five invariants:

1. **One authoritative workflow state.** Runtime-held requests and durable
   transitions, rather than worker processes or browser state, determine where
   the workflow is.
2. **Judgment is separate from mechanism.** The manager and human make research
   decisions; runtime validates and applies those decisions without replacing
   them with score-based policy.
3. **A worker cannot advance its own phase.** Workers submit evidence, raised
   ideas, proposals, and phase-finish requests through a narrow runtime command
   surface.
4. **Human involvement is manager-mediated.** The manager decides when human
   intent is required, asks through the durable conversation, and translates
   the response into a precise worker instruction.
5. **Every consequential boundary is recoverable.** Checkpoints, private HITL
   snapshots, held requests, and replayable transitions preserve the ordering
   of the workflow across failures and restarts.

## Workflow Overview

```text
idea
  -> resource finding
  -> scoring-rule construction
  -> initial experiment
  -> isolated scoring
  -> automatic root frontier node
  -> proposal
  -> human admission
  -> candidate experiment
  -> isolated scoring
  -> manager accept / reject / repair
  -> frontier maintenance
  -> next proposal
```

Each research stage has a living plan and an execution phase. A worker requests
review through the runtime instead of declaring itself complete. The runtime
keeps that command open while the manager inspects the work, asks the human when
required, and returns either approval or actionable feedback.

## Actors and Authority

HITL depends on a strict separation between judgment and mechanism.

| Actor | Owns | Does not own |
| --- | --- | --- |
| Human | Research intent, preferences, scope, risk tolerance, access, and explicit plan or proposal approval | Runtime state, scoring transport, or frontier mutation |
| Manager | Semantic review, worker-facing feedback, scientific interpretation, candidate accept/reject/repair decisions, frontier pruning and selection | Direct workspace mutation or unchecked workflow transitions |
| Worker | Research, implementation, experiments, public artifacts, and living stage plans | Official HITL records, scoring authority, or phase completion |
| Runtime | Command validation, allowed tools, phase state, provenance, checkpoints, scoring isolation, durable transitions, and recovery | Scientific merit, interpretation of a score, or research strategy |

This boundary is intentional. Runtime may reject an invalid command, a missing
required artifact, a protected-path write, or a changed workspace fingerprint.
It must not reject research because a score is low or decide that a candidate is
scientifically uninteresting. Those judgments belong to the manager, informed
by the human where the workflow requires human intent.

## Stage Lifecycle

### Planning

The stage worker writes or updates a living plan under `plans/`. The plan must
describe the current scope, execution steps, artifacts, decision boundaries,
risks, and stop conditions. It remains a public workspace artifact and is
updated rather than replaced by a parallel planning record.

Before execution, the worker calls `hitl-finish-phase`. The runtime validates
the plan boundary and gives the manager the plan and related artifacts. When
human approval is required, the manager uses `ask_human` and translates the
human's response into precise worker-facing feedback.

### Execution

After plan approval, the same worker session receives execution instructions.
The worker performs the work, records material ideas as they arise, and calls
`hitl-finish-phase` once when the phase is ready for review.

`hitl-finish-phase` is intentionally blocking. It may remain open through
manager review and scoring. A worker must not launch duplicate, background, or
timed retries while the original command is still waiting.

Runtime validation at this boundary is mechanical:

- the phase was completed through the required runtime command;
- required public artifacts exist at their prescribed paths;
- structured artifacts are readable and valid where a schema exists;
- protected paths and phase write boundaries were respected;
- the reviewed workspace can be checkpointed safely.

The manager decides whether the completed work is semantically adequate. If it
is not, the manager returns targeted feedback and the worker revises the living
plan or artifacts in the same workflow.

## Initial Research and Root Creation

A fresh HITL run performs the multi-agent research pipeline before beginning
iterative AutoResearch:

1. **Resource finder** discovers and verifies relevant papers, datasets,
   repositories, baselines, licenses, and constraints.
2. **Rule maker** defines the public scoring interface and creates the sealed
   evaluator contract.
3. **Experiment runner** plans and executes the first complete experiment.
4. **Runtime** scores the exact manager-approved experiment checkpoint in an
   isolated scoring workspace.
5. **Manager** reviews the complete scorer result. It either approves an
   error-free scored workspace or sends repair instructions to a replacement
   experiment worker.
6. **Runtime** automatically publishes an approved initial score as the root
   frontier node.

The rule maker declares experiment-runner artifacts in the strict
`scoring/interface.md` files table. Each row contains one workspace-relative
path. Use `yes`, `no`, or `recommended` for an individual path. When at least
one of several alternative artifacts is required, list every path separately
and give each row the same `any-of:<group-name>` requirement. Runtime accepts
the group when one or more members are valid and returns it for repair when no
member is valid.

There is no accept/reject frontier decision for the initial experiment. The
manager's initial scoring review answers whether the result is valid or needs
repair; an approved result becomes the root automatically.

Root publication is a durable transaction. Checkpoint creation, frontier
initialization, continuation metadata, public mirroring, and temporary scoring
reference cleanup are recorded as replayable steps so a restart can complete
publication without repeating scientific judgment.

## AutoResearch Iterations

After the root exists, every iteration follows the selected frontier node.

### 1. Proposal generation

In the default single mode, the proposal worker receives the current idea,
selected direction, accepted experiment plan, and relevant attempt history. It
submits one complete proposal through `hitl-submit-proposal` and labels it as:

- **exploitation**: improve an existing retained direction;
- **exploration**: test a structurally different direction or assumption.

The proposal must make one concrete experiment-stage change while preserving
the research question and scoring protocol.

Independent-ranked mode changes only how that proposal is chosen:

1. Independent proposers receive the same round-start history and submit one
   candidate each. They do not see one another's current-round work.
2. As soon as a candidate is finalized, its ordinal-matched verifier may assess
   scientific soundness, attribution, feasibility, and consistency with the
   research contract while other proposers continue.
3. Independent reviewers see the same verified candidate set and each submit a
   complete ranking after every candidate has been verified. They do not see
   one another's reviews.
4. Runtime validates the structured results and aggregates the rankings with
   exact Kemeny–Young. The manager selects a candidate or requests another
   proposal round.

The selected proposal then enters the existing admission workflow below. The
ranked mode does not add a second execution path, scorer, frontier policy, or
proposal copy.

### 2. Proposal admission

The manager first checks only whether the proposal is legal under the scoring
and experiment boundaries. It does not rewrite the method or treat legality as
a recommendation.

- An illegal proposal is rejected with a precise boundary correction. The
  proposer creates a new proposal; the rejected proposal is not revised in
  place.
- A legal proposal is presented to the human for approval or concrete
  feedback.

### 3. Candidate execution and scoring

The experiment worker plans and executes the admitted proposal. After manager
approval of the completed execution, runtime checkpoints the exact reviewed
workspace and runs the sealed scorer against that checkpoint.

The manager receives the complete objective result and decides one action:

- **accept**: retain the candidate in the frontier;
- **reject**: restore the parent direction without retaining the candidate as
  active;
- **repair**: preserve the work and return targeted instructions to a
  replacement worker.

Runtime records and applies the manager's decision; it does not reinterpret the
score.

### 4. Frontier maintenance

Accepting an exploitation candidate replaces its parent in that active
direction. Accepting an exploration candidate retains both the parent and child
as active directions. Rejected attempts remain in the audit history but are not
active frontier nodes.

The active frontier may contain at most 10 nodes. After a scored iteration,
runtime opens a manager-only pruning boundary when the limit is exceeded, then
opens a separate selection boundary. The selected active node becomes the
workspace basis for the next proposal and is also the final selected result
when the requested run ends.

## Runtime Commands

Workers interact with HITL through a small stage-specific command surface.
Runtime exposes only commands legal for the current worker invocation and
validates them again when called.

| Command | Purpose | Blocking |
| --- | --- | --- |
| `hitl-report-idea` | Record material autonomous evidence or a decision | No |
| `hitl-raise-idea` | Request manager or human resolution before continuing | Yes |
| `hitl-finish-phase` | Submit a completed plan, execution, or review phase | Yes |
| `hitl-slurm` | List, submit, inspect, wait for or cancel experiments during authorized native execution | Only wait polls until completion |
| `hitl-submit-proposal` | Submit one AutoResearch proposal for admission | Yes |
| `hitl-view-ideas` | Read finalized HITL ideas and their premises | No |
| `view_current_frontier` | Read the selected frontier context during proposal generation | No |

A provider process ending is not a completion signal. If a worker exits before
the active command is resolved, runtime either reconnects a replacement worker
to that durable request or rolls back the failed attempt. The overall stage
advances only after the required response and durable transition exist.

## Ideas and Decision Levels

The append-only HITL idea log records consequential evidence, decisions, and
AutoResearch proposals. Each record has a runtime-assigned ID such as `I17` and
may cite earlier finalized records as premises. Premises always point backward,
so the idea graph remains acyclic.

| Level | Final actor | Meaning |
| --- | --- | --- |
| C | Worker | Autonomous evidence or a decision the worker can record and continue from |
| B | Manager | A manager resolution or strategic decision based on the plan and available evidence |
| A | Human | A decision that depends on human intent, preference, access, scope, or risk tolerance |

Evidence may begin a new lineage without a premise. Decisions require at least
one finalized premise. Runtime validates identifiers, actor/level alignment,
option structure, provenance, and artifact paths before appending a record.

The idea log is the authority for the idea graph. The web page and manager world
model are projections that can be rebuilt from it.

## Manager and Human Conversation

The HITL manager is long-running and workspace-specific. It maintains:

- one chronological conversation for human messages, manager replies, tool
  calls, and tool results;
- a compact active context for the next provider turn;
- a complete raw archive and bounded full-text recall index;
- a structured research projection built from authoritative HITL sources.

Ordinary manager replies are direct assistant text. They do not require a tool
and do not release a runtime-held worker request.

When a worker request requires human input, the manager calls `ask_human` with a
question and options. The request is rendered once as a manager conversation
item. Runtime records the explicit human reply, returns it to the manager, and
requires the manager to preserve that raw reply while translating it into
worker-facing instructions.

Only the finalizer authorized for the current boundary can release a held
request. For example, initial scoring uses `finalize_worker_request`, while a
candidate frontier decision uses `finalize_frontier_decision`.

### Manager tool isolation

Codex, Claude and Antigravity use the same manager tool contract. Runtime
derives the allowed tools for each turn, exposes that subset through a local
authenticated MCP bridge, and validates each call before execution. The manager
never receives unrestricted access to runtime state.

You can switch providers between runs. An active run locks the selected
provider for that workspace.

### Antigravity

1. [Sign in locally](../README.md#cli-authentication) and confirm that
   `agy login --status` succeeds in the shell that starts NeuriCo.
2. Open `uv run python src/cli/hitl_web.py <idea_id>`. In run setup, select
   **Antigravity** under **Model** and choose ordinary research or AutoResearch.
   In the terminal client, use `/run` and choose `agy`.
3. Choose the desired level of human involvement. Use auto mode for
   unattended decisions. For a local run, leave GitHub publication off.
4. Reopen the same idea and workflow to continue an interrupted run. NeuriCo
   keeps manager history, resolved requests and pipeline checkpoints in the
   workspace. Each CLI invocation starts a fresh turn with `--no-server`.
   NeuriCo supplies the saved context and never selects the account's latest
   conversation. Use separate workspaces for concurrent runs.

The manager uses the CLI default unless you set `manager.agy_model` in
`config/manager.yaml` or specify the higher-priority `manager.hitl_manager_llm_model`.
Set `NEURICO_AGENT_MODEL` for worker model selection. Run only trusted tasks
in a suitable environment. Unattended workers normally use
`--dangerously-skip-permissions` and can run shell commands. The manager runs
in a private temporary directory with scoped MCP permissions and direct
shell, file and URL access denied by its session settings.

If startup fails, verify that the environment permits loopback listeners and
that the CLI discovers the manager MCP tools. A zero exit code alone cannot
confirm discovery or resolve a request. NeuriCo requires a successful terminal
event and validates the actual tool call before releasing a waiting worker.
Keep logs and runtime files private.

If a run stops with `provider_unavailable` after a quota error, check `agy usage`
in the signed-in environment. Once capacity returns, start the same workflow
from the same idea. NeuriCo can resume a pending manager review even before
the first AutoResearch checkpoint is published.

To test a signed-in installation from the repository root, run the checks
below separately. They consume provider quota. The first tests a manager
decision, restart and worker continuation. The second launches ordinary
research and one AutoResearch iteration through the managed web launch
controller, with publication disabled. It prints and retains the temporary
workspace paths for inspection.

```bash
NEURICO_TEST_LIVE_AGY=1 uv run python -m unittest discover -s tests -p test_agy_manager.py -k test_native
NEURICO_TEST_AGY_RESEARCH=1 uv run python -m unittest discover -s tests -p test_agy_manager.py -k test_native_workflows
```

## User Interfaces

### Web interface

The web interface opens on port `7890` by default. Use the printed bootstrap URL,
which includes the session token.

| Docker | Local `uv` |
| --- | --- |
| `./neurico hitl-web <idea_id>` | `uv run python src/cli/hitl_web.py <idea_id>` |

To choose another port:

| Docker | Local `uv` |
| --- | --- |
| `./neurico hitl-web <idea_id> --port 8123` | `uv run python src/cli/hitl_web.py <idea_id> --port 8123` |

Docker publishes the selected port only to `127.0.0.1` on the host. The manager
binds inside the container and the browser uses the printed
`http://localhost:<port>` URL.

### Terminal interface

The terminal client is a conversation-focused alternative to the HITL web
page.

| Docker | Local `uv` |
| --- | --- |
| `./neurico hitl-cli <idea_id>` | `uv run python src/cli/hitl_cli.py <idea_id>` |

Both clients read and update the same durable manager conversation, human
requests, and workspace run state. The terminal renders only human-visible
manager replies, requests, user messages, and concise system status. Raw worker
and provider output is kept out of the conversation and written to
`logs/hitl_cli_runtime.log` for diagnosis.

| Command | Purpose |
| --- | --- |
| `/run` | Configure and start a run. The client detects whether the workspace needs a fresh or continuing HITL AutoResearch run. |
| `/status` | Show the current research stage, phase, timer, and next step. |
| `/activity` | Show recent durable phase transitions, ideas, and resolved reviews. |
| `/idea <ID>` | Show the complete record for a specific idea, such as `I7`. |
| `/reply <number>` | Select one of the options shown with the active human request. |
| `/reply <feedback>` | Resolve the active request with concrete free-form feedback. |
| `/help` | Show the terminal commands. |
| `/quit` | Close the terminal client. This is not a manager decision or a reply to a pending request. |

Any other input is recorded as an ordinary human message to NeuriCo. Run setup
prompts for the provider shared by the manager and workers, iteration count,
paper-writing options and GitHub publication preference.

## Scoring and Integrity Boundary

The rule maker establishes the evaluator authority once. Runtime seals:

- `scoring/eval.py`;
- `scoring/targets.json`;
- `scoring/rule_maker_log.md`, when present;
- declared private evaluator inputs under `data/.test/`.

The sealed payload receives an integrity manifest. Experiment workers cannot
replace it with candidate-authored scoring files.

For each scoring attempt, runtime:

1. verifies the reviewed public-workspace fingerprint;
2. creates an immutable source checkpoint;
3. creates a private detached Git worktree;
4. restores only the sealed evaluator payload and the workspace's public
   datasets;
5. uses the candidate workspace's configured `.venv` so task dependencies are
   available;
6. runs the scorer and commits `scoring/results.json` in the private worktree;
7. publishes an integrity-checked review copy to the public workspace;
8. gives the manager the complete scorer result and checkpoint provenance.

The public `scoring/results.json` is a review artifact, not the scoring
authority. Runtime owns evaluator transport and integrity; the manager owns the
meaning of the result.

### Scoring-contract conformance report

When the idea declares metrics, a results format, or a required evaluation
function, manager review of the rule-maker checkpoint receives an automated
conformance report. Trusted runtime code reads only `scoring/eval.py`,
`scoring/targets.json`, `scoring/interface.md`, optional
`scoring/rule_maker_log.md` when present, and the specifically declared staged
function files. It rejects symlinks, path
traversal, non-UTF-8 input, and evidence above the per-file or total byte caps,
then submits that bundle and the user's declared evaluation contract to the
configured OpenRouter or OpenAI API.

Each verifier invocation makes one request with provider SDK retries disabled.
An outer asynchronous deadline covers the complete request and cancels the
in-flight HTTP operation when the configured verifier timeout expires; the
HTTP transport's per-phase inactivity timeouts remain a secondary bound.

Verifier access uses the configured OpenRouter or OpenAI API credential.
OpenRouter calls additionally require a zero-data-retention endpoint and deny
provider data collection on each request. If those
constraints cannot be met, the call fails as `API NOT AVAILABLE` rather than
routing the scorer source through a less restrictive endpoint.

This verifier is a tool-less model request, not a coding-agent process. The
request declares no shell, filesystem, network, MCP, function, or write tools.
The remote response is strictly parsed by runtime and reduced immediately to
fixed check categories. HITL writes no prompt, raw response, verifier verdict,
or verifier audit file into the workspace; the
durable manager handoff contains only `PASS`, `CONCERNS`,
`VERIFICATION INCONCLUSIVE`, or `API NOT AVAILABLE`, fixed runtime-owned
descriptions, and names from the
user's own declarations. Model-generated detail is not passed to the manager
or to a later coding-agent prompt.

This boundary prevents the verifier model from mutating local state; it is not
an operating-system sandbox against another hostile local process racing the
runtime while files are read. It also has a data-governance consequence: the
allowlisted scorer and required-function source is disclosed to the configured
external API provider. Operators should configure a provider whose data policy
is acceptable for that source.

The report is advisory in HITL mode. If the API key is absent or the provider is
unreachable, the manager sees `API NOT AVAILABLE` and continues the normal
public-design review. That status is never represented as a pass. A provider
response that arrives but cannot be validated produces `VERIFICATION
INCONCLUSIVE`: it did not establish conformance, but it is not evidence of a
scoring-design defect. Local evidence failures are different: missing, unsafe,
non-UTF-8, or oversized rule-maker artifacts produce a fixed `CONCERNS` report
so a worker cannot manufacture an apparent provider outage. Final rule-
maker approval also rechecks the public workspace fingerprint captured for the
review, preventing changed artifacts from being sealed under a stale report.

## Durable State and Recovery

HITL control state lives under `.neurico/hitl/` and is separate from ordinary
AutoResearch state.

| Path | Purpose |
| --- | --- |
| `.neurico/hitl/runtime.json` | Current worker request, continuation, manager boundary, and replayable transitions |
| `.neurico/hitl/idea/idea.jsonl` | Append-only finalized idea audit log |
| `.neurico/hitl/autoresearch_state.json` | Selected node, active frontier, and continuation metadata |
| `.neurico/hitl/nodes/` | Accepted nodes, saved plans, and immutable attempt records |
| `.neurico/hitl/manager/context.jsonl` | Active chronological manager context |
| `.neurico/hitl/manager/history.sqlite` | Complete manager archive and recall index |
| `.neurico/hitl/manager/inbox.json` | Durable queued human conversation input |
| `.neurico/hitl/whiteboard/whiteboard.json` | Cross-attempt research lessons |
| `.neurico/research_state.json` | Rebuildable manager research projection and synthesis |

Public workspace checkpoints intentionally represent research artifacts, not
all hidden control state. Runtime therefore stores matching `.neurico/hitl`
snapshots in private Git refs. A failed attempt can restore both the public
workspace and the corresponding manager/runtime state; an intentionally
rejected candidate restores the parent workspace while preserving the new audit
record.

Recovery distinguishes several cases:

- an unresolved worker command is resumed by a replacement worker;
- finalized feedback is replayed until the worker consumes it;
- an interrupted scoring handoff resumes from its saved fingerprint and
  checkpoint;
- an initial-root or frontier publication resumes its recorded transaction;
- a failed pre-scoring attempt restores the selected parent and its matching
  HITL snapshot.

Private refs are local durability mechanisms. They are not ordinary research
branches and are not pushed as part of normal GitHub publication.

## Web Interface and Security

The dedicated HITL web page is an artifact-driven projection of durable
workspace state. Reloading the page does not create a new conversation or
request. Server-sent events provide refresh hints; the browser then reads a
complete snapshot.

The local server uses:

- a random token in the printed bootstrap URL;
- an HTTP-only, same-site session cookie after bootstrap;
- same-origin validation for state-changing requests;
- a content security policy;
- bounded request bodies and bounded manager inbox entries;
- a cross-process workspace run lock.

The server binds to loopback by default. Container mode may bind to `0.0.0.0`
only when explicitly configured behind a loopback Docker publish.

## Failure Behavior

HITL is designed to fail closed at workflow boundaries:

- invalid worker commands return a correction and keep the current phase open;
- manager prose cannot substitute for a required finalizer;
- a scorer exception becomes manager-visible score evidence or a repair request,
  rather than an automatic scientific rejection;
- a disconnected HTTP client does not invalidate an already persisted command;
- manager backend retries are bounded; exhausted provider failures cancel the
  held request and roll back the affected attempt instead of relaunching workers
  forever;
- recoverable HITL attempt relaunches remain unbounded so a worker failure does
  not impose an arbitrary research-attempt limit.

HITL commands and file guards are application-level controls. Running workers
with full local permissions is not an operating-system sandbox.

## Relationship to Other NeuriCo Modes

| Mode | Control model | Scored iteration model |
| --- | --- | --- |
| Standard research | Multi-agent pipeline with ordinary stage completion | No iterative frontier |
| AutoResearch | Automated proposal, execution, scoring, and current-best comparison | Single current-best lineage |
| HITL AutoResearch | Runtime-mediated workers, durable manager/human conversation, isolated scoring, and manager-owned frontier decisions | Multi-node active frontier |

HITL keeps a separate control path so its durability and authority rules do not
change ordinary NeuriCo behavior.

## Implementation Map

The main implementation entry points are:

| Area | Module |
| --- | --- |
| Web and terminal entries | `src/cli/hitl_web.py`, `src/cli/hitl_cli.py` |
| Shared interface run launcher and automatic fresh/continue detection | `src/cli/hitl_launcher.py` |
| Shared runner integration | `src/core/runner.py` |
| Worker command runtime and idea log | `src/core/hitl.py` |
| Initial root and iterative frontier workflow | `src/core/hitl_autoresearch.py` |
| Long-running manager and MCP tool policy | `src/core/hitl_manager_react.py` |
| Durable worker requests and transitions | `src/core/hitl_runtime_state.py` |
| Frontier nodes, attempts, pruning, and selection | `src/core/hitl_frontier.py` |
| Private HITL Git snapshots | `src/core/hitl_git_state.py` |
| Isolated scorer worktrees | `src/core/hitl_scoring_workspace.py` |
| Workspace validation and inspection | `src/core/hitl_workspace_guard.py`, `src/core/hitl_workspace_inspection.py` |
| Manager conversation, history, and inbox | `src/core/hitl_manager_context.py`, `src/core/hitl_manager_history.py`, `src/core/hitl_manager_inbox.py` |
| Dedicated web server and workspace projection | `src/interactive/hitl_web_server.py`, `src/core/hitl_workspace_view.py` |

The behavioral contracts supplied to workers and the manager live under
`templates/hitl/`. Those templates define how agents use the runtime protocol;
the Python runtime remains authoritative for validation and state transitions.


## Decision scope

Workers can annotate a reported decision, a raised decision, or a submitted
proposal with `--scope low|medium|high|unknown`. Low covers a local choice,
medium covers a cluster of dependent choices, and high covers choices that
govern or reopen several major research commitments. Use unknown when the
available evidence is too limited. Scope applies at any stage and independently
of A/B/C decision authority.

Use `--depends-on-decision I<N>` once per prior finalized decision or proposal
whose revision would reopen the current choice. The idea log stores these IDs
as `depends_on_decisions`, separate from supporting premises. The estimated
scope and links on raised decisions are preserved when the decision is
finalized. Existing commands and idea records may omit both fields.
