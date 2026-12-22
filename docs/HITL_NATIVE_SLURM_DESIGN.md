# Native Slurm for managed NeuriCo research

Design study for [PR #223](https://github.com/ChicagoHAI/NeuriCo/pull/223) · 22 December 2026

Reviewed [main at 7e8d3bbe](https://github.com/ChicagoHAI/NeuriCo/tree/7e8d3bbe) and [PR head b8adccfb](https://github.com/ChicagoHAI/NeuriCo/tree/b8adccfb). This document records the implementation plan and acceptance criteria.

## Decision

Implement two features in the shared managed runtime. Authorized workers submit experiments through native Slurm, and the runtime submits the sealed scorer. The runtime tracks and cleans up both kinds of jobs.

**PR #223 will cancel outstanding jobs before recovery in both Auto and Full HITL.** After a controller interruption, cancel every verified active job from previous launches of this workspace and confirm termination before invoking existing HITL recovery. Apply this even when HITL could preserve the current workspace. Defer reattaching to a running allocation, continuing its execution and importing its partial results to a future PR.

**Auto and Full are approval policies.** Both use the same execution tools, scoring handoff and recovery code within a workflow. Ordinary research and AutoResearch have different recovery owners. A single Slurm implementation can serve both by checking that jobs have stopped before returning control to the appropriate owner.

| Managed workflow | Auto | Full | Existing decision to preserve |
| --- | --- | --- | --- |
| Ordinary, including focused runs | Manager resolves reviews | Human involvement where enabled | Publish the reviewed result or resume the pending stage |
| AutoResearch, including focused runs | Manager resolves reviews | Human involvement where enabled | Finalize the scored attempt, retain active nodes and select the next parent |
| Construct a baseline from Ordinary | Manager resolves reviews | Human involvement where enabled | Withhold completed outputs until approved scoring, then publish the initial node |

Keep PR #223’s legacy AutoResearch loop, JSON state, interruption recovery, Slurm cleanup and tests. Add managed execution alongside that implementation. Legacy runs keep their existing skill and scorer instructions. Managed runs use the tracked helper below. Preserve local, Modal and SSH Slurm behavior. Native selection is independent of provider, workspace dependency layout, focus, planning and proposal modes. First support native NeuriCo processes on the cluster. A Docker worker without functioning Slurm client access and matching shared paths must report that limitation before starting work.

## Implementation plan

1. **Carry compute selection through the shared launch path.** The web form and terminal `/run` both use `HitlRunController.launch`. Send a version 8 request for native execution so an older worker rejects it. Keep reading versions 1–7. Normalize the choice in the worker and the direct runner. Persist it in `.neurico/hitl/control/compute.json` outside rollback. Inherit the saved backend when omitted. Require pending work to finish on the same backend.
2. **Own jobs for the lifetime of the workspace lease.** Enter `managed_compute` in `_with_hitl_workspace_run_ownership` before previous budget finalization, initial resume or interrupted attempt recovery. Recover jobs from all launch IDs, including on a switch back to local. Check client availability, cluster identity and queue access. Reuse the service from worker HTTP requests and background scoring threads.
3. **Submit through the existing worker tool server.** The `hitl-slurm` client sends one submit, status or cancel operation per request. Waiting polls from the client. Runtime checks the current worker identity, stage, profile, approval and stop state. Expose submission to resource preparation, rule-maker preflight and experiments during execution and revisions. Withhold it during planning, proposal work, scoped reviews, baseline construction and reporting. Apply the managed skill and instructions to new and replacement workers.
4. **Protect phase finish.** `HitlRuntime.finish_tool_phase` and job submission share the worker request lock. Check jobs before fingerprinting and before the manager can authorize scoring. Scoring can begin asynchronously while the worker waits. Checking only at worker exit would allow an active job to change a reviewed candidate.
5. **Dispatch the sealed scorer privately.** `run_isolated_scorer` binds the public workspace service to the existing isolated callback. The batch job uses the resolved research interpreter and the isolated worktree. Require completion and a successful exit before parsing results. Preserve the existing scoring handoff on scheduler interruption. Do not change evaluator sealing, artifact snapshots, score caching, manager decisions or frontier selection.
6. **Confirm cleanup before recovery.** Check worker replacement, scorer worktree disposal, rollback, publication, Stop, budget expiry and lease exit. If a scheduler query or ownership check fails, preserve records and stop before destructive recovery. Retry cleanup on the next launch.

## Submission records and ownership

Allocate a submission UUID before [held submission](https://slurm.schedmd.com/sbatch.html).
The runtime writes an intent under `.neurico/runs/<launch-id>/slurm/<submission-id>/job.json`,
persists the numeric ID returned by Slurm, then releases the held job. The
submission UUID is also part of the scheduler job name. A worker can retry a
lost HTTP response using the same key. A replacement never adopts an old allocation.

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
and name and confirm inactivity in a fresh query. Never use the existence of a
numeric directory as authorization to cancel a managed job.

## Lifecycle

| Event | Required ordering |
| --- | --- |
| Normal phase finish | Close experiment submissions under a stage lock before fingerprinting. If jobs are active, block finish, return their IDs and let the worker wait or cancel. No automatic cancellation on normal finish. Once clear, validate and use the normal review path. |
| Worker replacement during a live run | Revoke the old worker's submission rights. Cancel and confirm its outstanding jobs before replacement. A waiting worker disconnect alone does not end a valid runtime-owned scoring request. |
| Failed run or abandoned attempt | Cancel and confirm every outstanding job in the affected scope, including the scorer, before recovery, rollback or retry. |
| Human approval, rejection or repair | Preserve the held command. No submission while a review is pending. On rejection or repair, finish cleanup before restoring or reopening execution. |
| User Stop or deadline | Reject new submissions, wake waiters, cancel live jobs, verify termination, join scorer threads and then run the existing stop or budget finalizer. Keep the stop pending if confirmation fails. |
| Scheduler termination or controller crash | At the next launch, run the cancellation sequence below before calling any HITL recovery routine. Never release a prior held job or adopt a running allocation. |
| Scoring interrupted | Confirm the old allocation has stopped before deleting or recreating its worktree. Use valid cached evidence under existing HITL checks. If scoring is still approved and uncached, submit a new isolated scorer job. Never rerun the experiment solely because scoring stopped. |
| Publication or successful exit | Confirm the run is clear before publishing, marking success or releasing ownership. Retain records for diagnosis even if archiving fails. |

## Verification and remaining deployment checks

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
Interrupt a running experiment and a queued scorer separately. Confirm the old
jobs stop before recovery and an unrelated allocation stays alive. Repeat with
a pending Full approval, a budget expiry and a scheduler outage.

The helper tracks jobs submitted through its interface. A provider with shell
access can bypass it. The runtime reports untracked active jobs it can see in
the workspace at startup and phase finish. Enforcing exclusive submission across
arbitrary shell commands requires deployment controls.
