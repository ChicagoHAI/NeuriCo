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
   `hitl-slurm list` to see active jobs and recent outcomes. Managed jobs can
   outlive a worker. Inspect their logs and outputs before submitting more
   work. Continue monitoring existing jobs instead of duplicating them.
   Inspect available resources and the approved plan. Write a bash script in
   the workspace. Put resource directives such as #SBATCH --time=00:05:00
   after the shebang. Use explicit paths to the shared research environment.
   Leave job names, working directory and logging to NeuriCo. Never submit
   another job from the script.
2. Run hitl-slurm submit train.sh and retain the returned job ID. If the
   response is lost, retry the same command with the printed --key.
3. Use hitl-slurm status ID or hitl-slurm wait ID. Wait returns nonzero on
   failure. Inspect your job's logs at the returned path. Keep scientific
   outputs in their approved workspace locations.
4. Use hitl-slurm cancel ID for unneeded work. Finish all jobs and verify
   their outputs before requesting phase review.

If the helper is unavailable, stop and report the issue. Do not fall back to
local computation, direct scheduler submission, SSH or another backend.
