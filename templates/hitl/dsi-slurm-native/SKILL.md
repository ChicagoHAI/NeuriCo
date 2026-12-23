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
   a worker. After a handoff, use `hitl-slurm list --all` to see every active
   and inactive experiment in this run, including jobs that finished while
   the worker was being replaced. Inspect logs and outputs, and continue
   monitoring existing jobs before submitting more work.
   Inspect available resources and the approved plan. Write a bash script in
   the workspace. Put resource directives such as #SBATCH --time=00:05:00
   after the shebang. Use explicit paths to the shared research environment.
   Leave job names, working directory and logging to NeuriCo. Never submit
   another job from the script.
2. Run hitl-slurm submit train.sh and retain the returned job ID. If the
   response is lost, retry the same command with the printed --key.
   If the runtime confirms cleanup and asks for a fresh key, check
   `hitl-slurm list --all` and resubmit without --key if still needed.
3. Use hitl-slurm status ID or hitl-slurm wait ID. Wait returns nonzero on
   failure. If a listed job has an `error`, its state is the last known
   state. Monitor other jobs independently and retry verification of that
   job before finishing. Do not resubmit just because monitoring failed.
   Inspect your job's logs at the returned path. Keep scientific
   outputs in their approved workspace locations.
4. Use hitl-slurm cancel ID for unneeded work. Finish all jobs and verify
   their outputs before requesting phase review.

If the helper is unavailable, stop and report the issue. Do not fall back to
local computation, direct scheduler submission, SSH or another backend.
