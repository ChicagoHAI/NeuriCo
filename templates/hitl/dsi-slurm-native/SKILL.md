---
name: dsi-slurm-native
description: Run authorized managed research jobs through the NeuriCo Slurm helper.
---

# Managed Slurm jobs

Use the shared workspace on the cluster. Inspect files and edit code on the controller.
Only run experiments, smoke tests, heavy preprocessing and authorized preflight
in scheduled jobs. Planning, read-only review and proposal work cannot launch jobs.
Never run the sealed scorer yourself.

1. Resume any held request first. During authorized execution run
   `hitl-slurm list` to see all active experiments. Managed jobs can outlive
   a worker. The handoff snapshot can be stale. After a handoff, use
   `hitl-slurm list --all` before submitting work to see every active
   and inactive experiment in this run, including jobs that finished while
   the worker was being replaced. Inspect logs and outputs, and continue
   monitoring existing jobs before submitting more work.
   Inspect available resources and the approved plan. Write a bash script in
   the workspace. Put resource directives such as #SBATCH --time=00:05:00
   after the shebang. Use explicit paths to the shared research environment.
   Replace deprecated `#SLURM` directives with `#SBATCH`. Omit `--wait`
   and `-W`, including combinations like `-QW`. NeuriCo holds the job until it
   records the submission. Wait with `hitl-slurm wait ID` after submission.
   Leave job names, working directory and logging to NeuriCo. Never submit
   another job from the script.
2. Run hitl-slurm submit train.sh and retain the returned job ID. If the
   response is lost, retry the same command with the printed --key.
   A `SUBMISSION_FAILED` result means no job remains active for that attempt.
   Check `reason` and any outputs, fix the problem and resubmit without --key if needed.
   Reusing the failed key will only report the same failed attempt.
3. Use hitl-slurm status ID or hitl-slurm wait ID. Check `reason` for scheduling
   delays. Compare `submitted_at` with `observed_at` for job age. The scheduler's
   `elapsed_seconds` measures execution time. Wait prints progress to stderr,
   returns final JSON on stdout and exits nonzero on failure. Progress may be
   buffered. Use status for detailed failure `outcomes` and exit codes.
   For a cancelled array, check `outcomes` for tasks that completed before
   cancellation and verify their outputs before deciding what to rerun.
   If a listed job has an `error`, its state is the last known
   state. Monitor other jobs independently and retry verification of that
   job before finishing. Do not resubmit just because monitoring failed.
   If Slurm preempts a job, keep monitoring the same ID while it is active.
   Slurm may run it again. Only consider retrying after a terminal failure,
   and inspect existing outputs first.
   Inspect `stdout` and `stderr` or use `stdout_pattern` and `stderr_pattern`
   inside the returned `logs` directory for array tasks. Files may only
   appear once execution begins. Keep scientific
   outputs in their approved workspace locations.
4. Use hitl-slurm cancel ID for unneeded work. Finish all jobs and verify
   their outputs before requesting phase review.

If the helper is unavailable, stop and report the issue. Do not fall back to
local computation, direct scheduler submission, SSH or another backend.
