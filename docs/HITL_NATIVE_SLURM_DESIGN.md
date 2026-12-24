# Native Slurm for managed NeuriCo research

Design study for [PR #223](https://github.com/ChicagoHAI/NeuriCo/pull/223) · 22 December 2026

Reviewed [main at 7e8d3bbe](https://github.com/ChicagoHAI/NeuriCo/tree/7e8d3bbe) and [the original managed integration at 7557026d](https://github.com/ChicagoHAI/NeuriCo/tree/7557026d). This document describes the design, acceptance tests and remaining cluster checks.

## Decision

Implement two features in the shared managed runtime. Authorized workers submit experiments through native Slurm, and the runtime submits the sealed scorer. The runtime tracks and cleans up both kinds of jobs.

**Worker replacement within a live run preserves managed Slurm jobs.** Confirm that the previous worker's local processes are gone. Let the existing HITL recovery logic reconnect a held request or launch a replacement from its saved continuation. Cleaning up local children alone must never disqualify a worker from replacement. The replacement must inspect partial outputs and pass the usual review before scoring.

**A controller restart cancels outstanding jobs before recovery.** Cancel verified active jobs from earlier launches of this workspace and confirm termination before invoking existing HITL recovery, even when switching back to local compute. Reattaching to an earlier controller's allocations remains out of scope.

**Auto and Full are approval policies.** Both use the same execution tools, scoring handoff and recovery code within a workflow. Ordinary research and AutoResearch have different recovery owners. A single Slurm implementation can serve both by checking that jobs have stopped before returning control to the appropriate owner.

| Managed workflow | Auto | Full | Existing decision to preserve |
| --- | --- | --- | --- |
| Ordinary, including focused runs | Manager resolves reviews | Human involvement where enabled | Publish the reviewed result or resume the pending stage |
| AutoResearch, including focused runs | Manager resolves reviews | Human involvement where enabled | Finalize the scored attempt, retain active nodes and select the next parent |
| Construct a baseline from Ordinary | Manager resolves reviews | Human involvement where enabled | Withhold completed outputs until approved scoring, then publish the initial node |

The local process cleanup rule applies to managed HITL workers with or without Slurm. Keep legacy AutoResearch, its recovery and its Slurm skills unchanged. Native selection is independent of provider, workspace dependency layout, focus, planning and proposal modes. A Docker worker without functioning Slurm client access and matching shared paths must report that limitation before starting work.

## Implementation plan

1. **Carry compute selection through the shared launch path.** The web form and terminal `/run` both use `HitlRunController.launch`. Send a version 9 request containing [scorer resources](HITL_AUTORESEARCH.md#scoring-resources) for native AutoResearch and baseline construction so an older worker rejects it. Native Ordinary research uses version 8 without scoring resources. Keep reading versions 1–8. Normalize the choice in the worker and the direct runner. Persist it in `.neurico/hitl/control/compute.json` outside rollback. Inherit the saved backend when omitted. Require pending work to finish on the same backend.
2. **Own jobs for the lifetime of the workspace lease.** Enter `managed_compute` in `_with_hitl_workspace_run_ownership` before previous budget finalization, initial resume or interrupted attempt recovery. Recover jobs from all launch IDs, including on a switch back to local. Check client availability, cluster identity and queue access. Reuse the service from worker HTTP requests and background scoring threads.
3. **Use one registry and the existing worker tool server.** Add `hitl-slurm list` alongside submit, status, wait and cancel. Check the current worker, stage, command profile, approval and stop state. Retain the existing permissions for Resource Finder, Rule Maker and Experiment Runner execution and revisions, including additional resource finding and iterative candidate execution. Planning, proposal work and read-only tasks cannot submit jobs.
4. **Separate worker exit from stage completion.** Verify local cleanup, revoke the old invocation and let HITL decide whether work continues. Check every outstanding experiment before admitting a fresh finish. Scoring can begin asynchronously while the worker waits.
5. **Dispatch the sealed scorer privately.** `run_isolated_scorer` binds the public workspace service to the existing isolated callback. The batch job uses the resolved research interpreter and the isolated worktree. Follow the [scoring rules](#scoring-errors-and-results) for completed jobs. Preserve the existing scoring handoff on scheduler interruption. Do not change evaluator sealing, artifact snapshots, score caching, manager decisions or frontier selection.
6. **Confirm cleanup on abandonment.** Cover rollback, retry from a checkpoint, scorer worktree disposal, publication, Stop, budget expiry and lease exit. If ownership or termination cannot be verified, preserve records and block destructive recovery.

## Worker replacement and local cleanup

1. In [agent_runner.py](../src/core/agent_runner.py), distinguish an already empty process group, a group confirmed empty after cleanup, and unconfirmed cleanup. Reap the provider, check its isolated process group, send SIGTERM if necessary, wait, escalate to SIGKILL and check again with a bounded deadline. A successful signal alone is insufficient. Treat a missing group as confirmation, and permission errors, unresolved checks and a surviving group as unconfirmed. Use the platform's equivalent verification where available. A process-group check covers only processes still in that group.
2. Propagate the outcome through the resource finder, rule maker, experiment runner, proposer and candidate launch adapters. Keep the cleanup notice separate from the provider's exit status. A nonzero provider exit still counts toward the existing three-consecutive-failure limit when local children were cleaned up. Preserve Stop, cancellation, timeout and already-finalized result handling.
3. In [hitl.py](../src/core/hitl.py), remove the refusal based on `background_processes_terminated` in both `handle_worker_exit_after_finish` and `proposal_submit_result_after_worker_exit`. Once cleanup is confirmed, apply the usual decision even when there was no earlier phase response. Retain a finalized result, reconnect a held request, or use the saved continuation. An absent continuation still follows existing failure handling. Replacement grants no approval and never bypasses validation.
4. If local cleanup is unconfirmed, stop before dispatching any replacement, including a pending-request replacement. Preserve durable decisions and the cleanup error. Do not convert this into an ordinary stage failure that automatically restores files or retries while a writer may be live. Surface the reason and require verified cleanup before resuming.
5. Update [the cleanup notice](../templates/hitl/worker_previous_background_jobs_terminated.txt) and [worker instructions](../templates/hitl/worker_background_job_contract.txt). State which local work was stopped, require inspection of partial outputs, and direct authorized workers to the live registry. A local `hitl-slurm wait` client follows the same cleanup rule as other local children. Its exit does not cancel the allocation. No helper-specific process detection is required.

## One run-wide Slurm registry

Reuse [NativeSlurm.jobs](../src/core/native_slurm.py) under the workspace lease. It stores active and inactive records keyed by submission UUID. Keep `job.json` as the durable record and `compute.json` as the derived live summary. Do not create a registry per phase or transfer records on replacement.

On restart, validate each job record independently. Leave unreadable or invalid
records untouched. If multiple outstanding records share a submission key,
skip all of them. Cancel the remaining verified jobs, then report record paths
and cleanup failures together. Unresolved errors block HITL recovery.

| Data | How the runtime uses it |
| --- | --- |
| Submission key, launch, Slurm ID, cluster, user, job tag and working directory | Identify the allocation, deduplicate retries and verify ownership before cancellation. |
| `kind` (`experiment` or `scorer`), state, terminal evidence and outcomes | Determine visibility, allowed actions and whether phase completion must wait. Only the runtime can manage scorers. Read existing records with `owner == "scorer"` as scorer records and other valid version 1 records as experiments. |
| Stage, actor, submitting invocation, iteration, parent, attempt and proposal when available | Diagnostic metadata from runtime context. Keep the live authorization token out of this metadata. These fields never restrict a replacement's access to the run's experiments. |

Use one experiment selector for list, status, wait, cancel and phase completion. Retain completed, failed and cancelled records for inspection. A verified terminal failure alone does not block finish. Pending, running, suspended, completing, requeued, held and unresolved jobs block it, including jobs awaiting accounting. Missing scheduler evidence must never appear as an empty list.

In [hitl_slurm.py](../src/core/hitl_slurm.py), `hitl-slurm list` shows all active experiments. `hitl-slurm list --all` adds every inactive experiment from the current launch across all stages and workers. Both views include IDs or unresolved keys, states, scripts and log locations. Exclude scorers from every worker operation, including direct ID lookups. The [managed skill](../templates/hitl/dsi-slurm-native/SKILL.md) instructs a replacement to resume any held command first, then use `--all` to check for jobs that finished during handoff before submitting more work.

## Ordering and concurrency

Only one research worker is authorized to submit experiments at a time. Concurrent planning and proposal participants cannot submit. This makes the global check sufficient as long as every successful **and abandoned** stage leaves zero active experiments. A worker replacement continues the same work.

1. In [run_worker_with_replacements](../src/core/hitl_stage_runtime.py), give each invocation fresh authorization. Revoke it under the Slurm lock on exit. Remove unconditional job cancellation from `end_slurm_worker`. Wait for an admitted worker request through the existing HITL handler outside the Slurm lock. Keep allocations when HITL selects replacement. Handle exceptional exits with no replacement decision before any rollback or retry. Avoid global cancellation in generic tool-context teardown, which also runs for read-only workers.
2. Carry the invocation identity through [the tool client](../src/core/hitl_tool_client.py) for external Slurm, finish and resume requests. Validate at admission. Reject missing, expired or mismatched invocations even during the gap between workers. Keep this identity out of durable request keys and fingerprints.
3. For a fresh finish, acquire the worker request lock as for submission, then the Slurm lock. Check authorization, refresh **all experiments** and check for untracked workspace writers. If any job remains active or unverified, return its ID or key and state before fingerprinting. Do not cancel jobs on a normal finish request. Release the Slurm lock before manager review and scoring. Retain existing worker request serialization so submission cannot race the check.
4. Preserve the runtime's internal replay of an already admitted request. If replay needs a new fingerprint, apply the same job check. An approved scoring handoff continues through the existing scoring handler. Never rerun scoring solely because a worker disconnected.

## Submission records and ownership

Before registering an experiment, reject deprecated `#SLURM` directives
and blocking `#SBATCH` options such as `--wait`, `-W` and `-QW`. Workers
wait through `hitl-slurm wait ID` after release.
Allocate a submission UUID before [held submission](https://slurm.schedmd.com/sbatch.html).
The runtime writes an intent under `.neurico/runs/<launch-id>/slurm/<submission-id>/job.json`,
persists the numeric ID returned by Slurm, then releases the held job. The
submission UUID is also part of the scheduler job name. A worker can retry a
lost or truncated HTTP reply using the original `--key` printed by the helper. A replacement can monitor the same
allocation while the controller remains alive. After controller restart,
reconcile and cancel previous allocations before continuing.

An interrupted `SUBMITTING` record can have no ID if the controller exited
before calling `sbatch` or lost its response. A signal-terminated `sbatch`
client also leaves the intent open with the signal recorded in `reason`.
NeuriCo cannot have released
that job because release follows the durable ID write. Cleanup checks the
queue three times, three seconds apart. If the submission is absent throughout,
it records `ABANDONED` and allows recovery. A unique match is cancelled and
checked for termination. An outage or conflicting identity blocks recovery.
The same cleanup applies if a live worker lists jobs after a lost response.
After confirmed submission failure, submit again without `--key` if needed.
If the reply is lost, retry with the printed key to avoid duplicate work.

Keep scheduler and recovery states in the registry. Workers see `SUBMITTING`,
`PENDING` (including pending final results), `RUNNING`, `COMPLETED`, `FAILED`,
`CANCELLED` or `SUBMISSION_FAILED`. The worker summary includes failure reasons
and available accounting outcomes. Only `done` determines inactivity. A live
Slurm `STOPPED` job still blocks phase completion. A failed release marks the
experiment as an interrupted submission before cleanup. If the release reply
was lost, complete accounting can still prove that the job executed. Preserve
the verified outcome and clear the interruption flag in one registry write.
The original call and same-key retries then return the same execution result.
For arrays, require all expected tasks and apply the usual aggregation rules.
Cancellation alone cannot prove that release succeeded. In that case report
`SUBMISSION_FAILED` only after verifying inactivity.

### Worker feedback and handoff

Use one optional `reason` for scheduling, execution and submission diagnostics.
The runtime sanitizes and bounds scheduler rejection messages before saving
them. A transient `error` on a list entry indicates an unsuccessful refresh.
Treat that entry as the last known observation until the next successful check.

The existing queue query supplies scheduling reasons and elapsed time. Keep
`observed_at`, live `reason` and `elapsed_seconds` in memory. Save terminal
reasons and available accounting times (`elapsed_seconds`, `finished_at`)
with the outcome. For arrays, report the longest reported task duration and
latest reported end, without changing the completion decision. List views
omit per-task outcomes. Detailed responses for failed jobs and cancelled
arrays include the recorded task IDs, states and exit codes.

If an experiment finishes before or during cancellation, preserve its verified
Slurm outcome, timing and diagnostics. A successful `scancel` request alone
does not establish cancellation. Only a confirmed cancellation after a runtime
request counts toward the restart notice for a released experiment.
For mixed arrays, failures take precedence over cancellations, then successes.
Break ties by task ID and preserve the original accounting rows. A confirmed
task cancellation still counts toward the restart notice even when a failure
determines the overall result.

The job directory remains private to the runtime. The helper exposes experiment
log locations relative to the workspace. For non-array scripts, `stdout` and
`stderr` use Slurm's non-array index 4294967294. Array or unknown layouts
receive filename patterns. The optional `array` flag captures the scheduler's layout
at submission so later edits cannot change historical log paths.

### Array membership and completion

Keep one registry entry per submission. For every managed experiment, query
[squeue --array](https://slurm.schedmd.com/squeue.html) after saving the held
job ID and before release. Verify the job ID, name, working directory and
pending state on every row. Slurm determines the layout even when the script
uses abbreviated or combined options.

Exactly one row with `%K` equal to `N/A` means an ordinary job. Save `array=false`
without task IDs. For distinct numeric indices, save `array=true` and the sorted
indices in `array_task_ids`, even for a single task at index zero. A concurrency
limit does not reduce the expected task set. Leave the layout unknown until
verified. Retry empty, mixed, duplicate or invalid responses up to three total
attempts. If discovery or storage fails, cancel the held job through failed
submission cleanup. Private scorer submissions skip this query.

After the array leaves the queue, use [sacct --array](https://slurm.schedmd.com/sacct.html)
for both monitoring and cleanup. Require terminal evidence for every saved
index. Use a single accounting snapshot with the controller cancellation
check below for missing or requeued tasks. Ignore identical duplicate rows
and report conflicting duplicates or unexpected indices as verification
errors. Any unresolved task blocks phase completion. Apply the existing
accounting, preemption and cleanup deadlines.
Old records without membership retain their previous accounting behavior.
Never infer their original task IDs from a script that may have changed.

For a same-key retry, verify the launch, job kind and resolved script path
against the registration. Reconcile any interrupted submission using that
record. Only new submissions require reading and validating the script.

### Worker feedback and artifacts

Before restart cleanup sends `scancel` for an experiment, persist
`recovery_notice_pending` in its `job.json`. On verification keep the flag
only if at least one task was cancelled. Scan completed records for pending
warnings without including prior jobs in the current launch's list.
The next managed worker receives the warning even after an allowed switch
to local compute. Local workers receive no Slurm tools or permissions.
A successful worker return acknowledges each warning independently. If a
record cannot be updated, log the failure and retry that warning later.
Worker replacement and live experiments continue. A failed launch or another
controller interruption leaves the warning available for the next worker.

Wait polls every 15 seconds. It writes progress to stderr on the first active
observation, changes of state or reason, and after five minutes of silence.
Stdout contains one final JSON response. A replacement receives a snapshot
of up to 20 outstanding experiments without querying Slurm. After resuming any
pending request, the authorized replacement checks `list --all` for current
states and results. Phase completion always requires a fresh scheduler check.

Keep stdout, stderr and job metadata under that private directory. Preserve
scientific outputs in their existing workspace paths so HITL fingerprints and
reviews them. The legacy top-level `dsi-slurm-artifacts/` directory would change
the managed public fingerprint. Legacy runs retain their own artifact handling.

Use [squeue](https://slurm.schedmd.com/squeue.html) for all states of the
current user on the local cluster. Match the recorded cluster, UID, job name,
working directory and job ID. Resolve an interrupted submission with no saved ID
only if its tag and working directory identify one job. Check array tasks and
treat suspended, completing and requeued jobs as live. For completed work, use
[sacct](https://slurm.schedmd.com/sacct.html) for terminal evidence. For
cleanup, request [cancellation](https://slurm.schedmd.com/scancel.html) by ID
and name and confirm inactivity with a fresh queue query and terminal
accounting for each registered job ID. Never use the existence of a
numeric directory as authorization to cancel a managed job.

### Preemption and requeue

While a job appears in the queue as `PREEMPTED`, it still blocks phase
completion. Slurm can [transition it to another state](https://slurm.schedmd.com/job_state_codes.html).
After it leaves the queue, require two matching accounting observations of
preemption at least one polling interval (15 seconds) apart, then check the
queue again. A reappearing allocation, conflicting identity, missing evidence
or failed verification invalidates the pending confirmation. While checking,
show the worker `PENDING` with a requeue explanation. Once confirmed, record
the terminal outcome and show `FAILED` with reason `PREEMPTED` for a preempted
allocation. This is a conservative observation rule, not a guarantee against
a later manual requeue.

For arrays, the preempted task must disappear from the queue. Other finished
tasks can remain visible in `squeue --states=all` if their exact task IDs and
terminal states match `sacct`. Any conflicting row or returning task resets
confirmation, including during unrelated queue polls and the final check.
These checks use in-memory task data and keep one registry record per array.

Experiments and private scoring use the same checks. Confirmation survives a
worker handoff in memory. A controller restart still cleans up unfinished
records before recovery. NeuriCo never requests a requeue or resubmits the job.

Worker cancellation, phase abandonment, Stop, scorer teardown and restart
cleanup use the same preemption checks. Each cleanup pass requests cancellation
of visible jobs before checking accounting for jobs missing from the queue.
If a job reappears after a gap or transitions through preemption to a new
execution, verify its identity and cancel it again. During requeue, DSI can
retain `REQUEUED` in `sacct` for an earlier execution even after cancellation.
DSI can also omit cancelled pending tasks from array accounting entirely.
In either case, accept cancellation only when both queue snapshots surrounding
the accounting read explicitly show `CANCELLED` for the same verified job or
exact task index. Parent and compressed rows cannot confirm individual tasks.
Require matching states for visible siblings. Keep verified outcomes and
leave the exit code empty for controller-confirmed cancellations without
final accounting. Discard the previous execution's timing and restart count.
Never accept a score from that execution. Missing or conflicting controller
evidence leaves the affected task unresolved, including after history expires.

Otherwise missing or nonterminal accounting keeps the job outstanding within the shared 60-second cleanup
window. A verification error or timeout leaves the record open for retry
and blocks recovery. The separate rule for interrupted submissions without
a registered ID still applies.

## Lifecycle

Monitoring checks for Stop and budget expiry between scheduler calls and
before returning a phase-finish observation. A call already in progress can
run until its timeout. Once Stop is observed, monitoring releases the service
lock so cleanup can run. Cancellation and recovery still verify termination,
including when monitoring was already reconciling an interrupted submission.

| Event | Required ordering |
| --- | --- |
| Normal phase finish | Block new submissions while checking all experiments. Require zero active or unresolved experiments before fingerprinting and review. |
| Worker replacement during a live run | Revoke the old invocation and confirm local cleanup. Preserve managed jobs. The replacement can inspect, wait for or cancel existing experiments. A disconnect alone does not end a runtime-owned scoring request. |
| Local cleanup unconfirmed | Still cancel independently verified Slurm jobs during restart and workspace cleanup. Report both failures if necessary. Preserve unresolved records and block replacement, rollback and publication until both checks pass. |
| Failed run, abandoned attempt or provider failure limit | Cancel and confirm outstanding managed work in the abandoned scope, including any abandoned scorer, before rollback or retry. Prevent untracked workspace writers from being overwritten. |
| Human approval, rejection or repair | Preserve the held command. No submission while a review is pending. On rejection or repair, finish cleanup before restoring or reopening execution. |
| User Stop or deadline | Reject new submissions, wake waiters, cancel live jobs, verify termination, join scorer threads and then run the existing stop or budget finalizer. Keep the stop pending if confirmation fails. |
| Controller interruption | At the next launch, verify and cancel outstanding managed jobs before calling any HITL recovery routine. Never release a prior held job or adopt a running allocation. |
| Scoring interrupted | Confirm the old allocation has stopped before deleting or recreating its worktree. Use valid cached evidence under existing HITL checks. If scoring is still approved and uncached, submit a new isolated scorer job. Never rerun the experiment solely because scoring stopped. |
| Publication or successful exit | Confirm the run is clear before publishing, marking success or releasing ownership. Retain records for diagnosis even if archiving fails. |

## Scoring errors and results

Slurm can restart a batch script in the same private worktree. Each execution
removes `scoring/results.json` before starting the evaluator. After cleanup,
the script writes its [SLURM_RESTART_COUNT](https://slurm.schedmd.com/sbatch.html)
(zero on the first execution) to a private marker next to the batch script.
Managed scoring requires [sacct](https://slurm.schedmd.com/sacct.html) to
report `Restarts`. If that count is unavailable or differs from the marker,
the controller skips the result file. This protects against a restart which
fails before cleanup. The check also applies when the evaluator exits nonzero.

If Slurm reports success but the final execution cannot be verified, the
runtime signals `slurm_failure` and keeps the approved checkpoint prepared
for scoring on restart. A failed execution retains its original failure
diagnostic and any unverified output stays excluded from review.

Auto and Full HITL, including focused runs, use the same scoring path. [NativeSlurm._score](../src/core/native_slurm.py) reads the single matching row from the scorer job's existing accounting record. It converts the [Slurm exit and signal pair](https://slurm.schedmd.com/job_exit_code.html) to a [Python subprocess return code](https://docs.python.org/3/library/subprocess.html#subprocess.CompletedProcess.returncode) when available.

| Verified outcome | Return code | Diagnostic |
| --- | --- | --- |
| `COMPLETED` with `0:0` | 0 | None |
| `FAILED` with `7:0` | 7 | Job ID, state and exit code |
| `OUT_OF_MEMORY` with `0:9` | −9 | Job ID, state and terminating signal |
| `TIMEOUT` with `0:15` | −15 | Set `timed_out=True`. Include the configured Slurm limit when available. |
| Failed state without a reliable process exit, including `NODE_FAIL` with `0:0` | `None` | Keep the job ID and failure state. Never infer success or invent exit code 1. |

[run_scorer](../src/core/scorer.py) reads `scoring/results.json` after a verified terminal outcome, using the same JSON validation as local scoring. Success requires exit zero, a JSON object and no execution error. If the evaluator writes `{"score": 0.75}` and exits 7, the runtime retains the checkpoint and review copy with `success=False` and `return_code=7`.

A scheduler exception, ambiguous accounting or a run Stop skips the file entirely. A verified external `CANCELLED` outcome counts as a failed attempt unless the runtime has requested Stop. The existing interruption and recovery rules still apply.

Direct managed runs use the same stop control as launcher-managed runs when
native Slurm is selected explicitly or restored from the workspace. A scheduler
failure signals `slurm_failure` to the waiting worker and manager and preserves
the approved scoring handoff for restart. A verified evaluator failure without
usable results still goes to the manager for repair.

When no usable object exists after a verified attempt, [run_isolated_scorer](../src/core/hitl_scoring_workspace.py) appends the native diagnostic and a short file validation reason to the missing-results exception. This internal `failure_detail` excludes private paths and raw log text. The local message remains `Runtime scorer returned no structured results.`

[test_scorer.py](../tests/test_scorer.py) pins the local result fields and messages. [test_hitl_native_slurm.py](../tests/test_hitl_native_slurm.py) checks each outcome above with and without output, exercises invalid files and verifies checkpoint and review copy publication.

## Verification and remaining deployment checks

### Replacement acceptance tests

Run the following under Auto and Full, including focused AutoResearch. Exercise both a worker that moves from an approved plan to execution and one that starts execution with only a saved continuation.

- Extend `tests/test_hitl_provider_failure_propagation.py` with no local children, confirmed SIGTERM cleanup, confirmed SIGKILL cleanup and unconfirmed termination. Verify the same replacement decision after confirmed cleanup with or without an earlier plan response. Cover proposer continuation, pending requests, final results and repeated provider failures. Verify an unconfirmed group cannot trigger rollback or a replacement.
- In `tests/test_hitl_native_slurm.py`, split the provider-loss test into recoverable return and unrecoverable launch exception. Start a real local `hitl-slurm wait` against a simulated scheduler, exit the provider, verify the local group is gone and launch a replacement. Require exactly one submission and no cancellation during handoff. Verify discovery, waiting, explicit cancellation, completion during handoff and hidden scorer jobs.
- Race a delayed finish against revocation and replacement. Verify the old worker cannot submit, finish, resume or cancel. Verify the replacement cannot reach fingerprinting while a predecessor's job is active or status is unknown. After terminal evidence, require ordinary review and exactly one scoring handoff.
- Cover Resource Finder (including optional additional work), Rule Maker, initial and iterative experiments, revision, abandoned attempts and retries within one iteration. Check that Stop, deadline, rollback and controller restart wait for confirmed cancellation. Exercise a held Full approval and an approved scorer across provider loss. Keep the existing local and legacy regression suites.

### Broader integration and cluster checks

Automated tests in `tests/test_hitl_native_slurm.py` use a simulated scheduler,
the real launcher and worker request reader, the worker HTTP command, the
runner lease and a Git-backed private scoring worktree. Test both policies,
both interfaces, fresh and continued runs, baseline entry, delayed cancellation,
lost submission responses, ID reuse, suspended array tasks, stale workers,
nonzero exits, controller outages and backend changes. The existing HITL
scoring recovery test now exercises both approval policies with and without
cached scores. Retain the legacy tests in `tests/test_dsi_slurm_native.py`.

Before claiming cluster validation, use the [managed setup guide](HITL_AUTORESEARCH.md#native-slurm).
Run short CPU and GPU jobs and a mixed array. Check compute-node visibility of
the workspace, scorer parent, research interpreter, logs and output paths.
Verify resource defaults, queue accounting delay and shared filesystem locks.
Exit a provider during a managed wait and confirm the replacement monitors the
same allocation. Separately interrupt the controller during a running experiment
and a queued scorer. Confirm the old jobs stop before recovery and an unrelated
allocation stays alive. Repeat with
a pending Full approval, a budget expiry and a scheduler outage.

The helper tracks jobs submitted through its interface. A provider with shell
access can bypass it. The runtime reports untracked active jobs it can see in
the workspace at startup, phase finish, restore and shutdown. Enforcing exclusive submission across
arbitrary shell commands requires deployment controls.
