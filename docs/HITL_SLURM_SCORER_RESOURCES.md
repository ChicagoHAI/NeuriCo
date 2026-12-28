# User-configured Slurm resources for managed scoring

Implementation design for [PR #223](https://github.com/ChicagoHAI/NeuriCo/pull/223), based on [8b07bca5](https://github.com/ChicagoHAI/NeuriCo/tree/8b07bca5). See the [user guide](HITL_AUTORESEARCH.md#scoring-resources) for setup and migration.

## Decision

The user chooses scorer resources in the browser or terminal `/run`. Users can accept visible defaults or edit the previous selection when continuing. The runtime fixes the validated selection for the lifetime of the launch and uses it for every new private scoring job.

```text
Browser or /run → HitlRunController.launch → version 9 request
    → hitl_run_worker → ResearchRunner → managed_compute → NativeSlurm
                                                           ↓
                    approved scoring → private worktree → sbatch → eval.py
```

Apply the same code to Auto and Full HITL, including focused mode, for initial and iterative AutoResearch and managed baseline construction. Ordinary research skips scorer setup. The Rule Maker still defines the evaluator. Experiment workers still choose their own `#SBATCH` directives. Keep scorer settings out of agent tools, evaluator files, idea YAML, approval fingerprints and score cache keys.

## Starting point at 8b07bca5

| Boundary | Current behavior and implication |
| --- | --- |
| User interfaces | The [browser run panel](../src/interactive/static/hitl/hitl.js) and [terminal channel](../src/core/hitl_manager_host.py) already send `compute_backend` to [HitlRunController.launch](../src/cli/hitl_launcher.py). The browser has a separate early return for baseline construction. |
| Handoff | Native launches write a version 8 JSON request. A [detached worker](../src/cli/hitl_run_worker.py) claims it, validates it and builds `run_args`. Both the local subprocess and [Docker watcher](../docker/run.sh) use that file. Environment settings can differ between the interface and worker. |
| Runtime | [ResearchRunner](../src/core/runner.py) enters `managed_compute` under the workspace lease before HITL recovery. The [Slurm service](../src/core/native_slurm.py) survives worker replacements. Its `_score` currently reads `NEURICO_DSI_SCORER_ARGS` on each submission. Managed paths commonly pass `scorer_timeout=None`, which currently produces a ten-minute Slurm request when no time is configured. |
| Scoring | [Initial and baseline scoring](../src/core/pipeline_orchestrator.py) and [candidate scoring](../src/core/hitl_autoresearch.py) call [run_isolated_scorer](../src/core/hitl_scoring_workspace.py). Its scoring scope connects the private worktree to the public workspace's service. [run_scorer](../src/core/scorer.py) dispatches the resolved Python command through that service. This is the single place to apply the settings. |

## Launch contract

Use a typed [ScorerResources](../src/core/slurm_resources.py) value with one Python implementation of defaults, validation, JSON serialization and conversion to Slurm arguments. Keep an immutable instance on the service. Both user interfaces send the full object for AutoResearch and baseline construction on `dsi-slurm-native`. Ordinary research and other backends omit the field entirely.

```json
{
  "compute_backend": "dsi-slurm-native",
  "scorer_resources": {
    "partition": "general",
    "gpu_count": 1,
    "gpu_type": null,
    "cpus": 8,
    "memory": "32G",
    "time": "01:00:00",
    "account": null,
    "qos": null,
    "constraint": null,
    "exclude": null
  }
}
```

The example gives the first interactive launch defaults. **One hour replaces the earlier implicit ten minutes for these launches.** It is a per-job limit. The AutoResearch budget still includes queue time and can stop a job earlier. No additional local timeout should start while the job is queued.

| Input | Validation and rendering |
| --- | --- |
| Partition | Require a nonempty site partition name. Emit `--partition=general` for the example. |
| GPU count and type | Require an integer count ≥ 0. Zero omits `--gres` and requires a null type. A positive count with null type emits `--gres=gpu:1` for one GPU. Count 2 with type `a100` emits `--gres=gpu:a100:2`. “Any” is a UI label for null. Accept a site-defined type token and preserve its case. |
| CPUs | Require an integer ≥ 1. Emit `--cpus-per-task=8`. Reject booleans, fractions and numeric strings in the JSON contract for both count fields. |
| Memory | Require a positive whole number and a unit K, M, G or T. Normalize the unit to uppercase. Emit `--mem=32G` for host memory per node. |
| Time | Support positive `HH:MM:SS` and `D-HH:MM:SS`. Validate minute and second ranges, and hours within a day for the day form. Emit exactly one `--time=…`. |
| Account, QoS, constraint, exclude | Optional. Map to `--account`, `--qos`, `--constraint` and `--exclude`. Omit nulls. Preserve site spelling, feature expressions and bracketed node ranges as single argument values. |

Use a closed set of keys. Require all core fields. Normalize blank optional text to null. Allow letters, digits, underscores, dots and hyphens in simple names, with no leading hyphen. Reject embedded whitespace, control characters and extra option text. GPU types cannot contain colons or commas. Limit constraint and exclude to their respective expression characters, retaining operators such as `&`, `|` for features and commas and brackets for node ranges. Use separate argv entries, never a user-supplied command string. Keep working directory, output, error, job name, hold and release under runtime control. No raw option text box.

These are NeuriCo input rules. The [Slurm sbatch reference](https://slurm.schedmd.com/sbatch.html) documents the broader option syntax, including special zero memory and time values. [Slurm GRES](https://slurm.schedmd.com/gres.html) defines typed GPU requests. The site determines available names, quotas and valid combinations. Never silently remove a requested GPU type or retry on a different partition.

## User interaction

**Browser.** In [hitl.js](../src/interactive/static/hitl/hitl.js) and [hitl.css](../src/interactive/static/hitl/hitl.css), show a “Scoring resources” fieldset directly below Compute only for Native Slurm AutoResearch and baseline construction. Label the time input “Time per scoring job” and memory “Host memory”. Put the four optional scheduling fields under Advanced. Show a short explanation that experiment scripts choose their own resources.

- Make the compute selector rerender on change. Store the draft and Advanced state with `transientFor()` keyed by workspace. The panel is rebuilt during refresh. Preserve partial input, focus, panel scroll and edits when changing workflow, operation or policy. Avoid sharing the draft through the global `runDraft`.
- Disable and clear GPU type at zero. Keep the draft when temporarily switching to Local, omit it from local submissions, and clear the submitted draft after acceptance. Show field errors in the panel and keep edits on rejection.
- Build and validate the compute portion once before the baseline early return in `start()`. Include it in both payloads. The [portal routes](../src/interactive/hitl_web_portal_server.py) and [single-workspace server](../src/interactive/hitl_web_server.py) already forward JSON. Reuse them.

**Terminal.** In `HitlTerminalChannel._launch_run_interactively`, call a shared resource prompt immediately after Compute for native AutoResearch and baseline construction. Use the same field order and saved values. Enter keeps the displayed value. Skip GPU type at zero. Let users type `-` to clear an optional value because `_read_setting` substitutes the default on blank input. Show saved advanced values before asking whether to edit them. Retry the invalid field, support `/cancel` throughout, and include the object in the common launch payload.

Both interfaces should show a concise summary of the requested resources during a scored native run, using the existing compute status areas in the browser and [terminal renderer](../src/interactive/hitl_terminal_ui.py).

## Implementation sequence

### 1. Save the last successful selection per workspace

Add a path helper in [hitl_paths.py](../src/core/hitl_paths.py) for `.neurico/hitl/control/scorer_resources.json`. Store a versioned object with `version: 1` and the normalized `scorer_resources`. This small companion file has a different lifetime from `compute.json`. Every job update replaces that live summary, recovery can publish while cancelling old jobs, and switching to Local currently writes only the backend. A separate file avoids changing those paths. The [private Git restore](../src/core/hitl_git_state.py) already preserves the control directory.

- Have [HitlWorkspaceView._live_status](../src/core/hitl_workspace_view.py) provide `scorer_resources` for setup, including when Local is selected. Use the saved object or shared defaults. Include the new path in the `interface_projection` revision tuple. The terminal controller snapshot and the active browser workspace already consume this view.
- Keep a malformed or unsupported saved file from breaking Local or hiding Stop. Report a setup warning, require explicit correction for native scoring and never silently substitute defaults on unattended continuation. Allow a complete valid replacement to repair it.
- Under the runner lease, let `managed_compute` reconcile old jobs, enforce pending-work backend restrictions and verify scheduler access. Only after these checks succeed, atomically save the validated selection before starting research. No preference writes from UI edits, rejected launches, a losing lease contender, local runs or the job polling loop. A write failure aborts startup. The preference describes the last accepted native setup even if a later experiment fails.
- For active status use the current owner's submitted selection when available, and show the saved selection for idle setup. Pass a JSON copy in the detached worker's [lease owner](../src/core/hitl_lock.py) and the direct runner's owner when supplied. The nested runner reuses the detached worker's original lease record. Keep the control file as the sole saved preference. Never show defaults as the active request on a legacy launch with unknown settings.

### 2. Carry one explicit selection to the process that scores

1. In `HitlRunController.launch`, validate after resolving the backend and before selecting a provider, preparing a handoff or writing launch files. Require the structured object for native AutoResearch and baseline construction. Reject it for Ordinary research and other backends. Surface a field-specific error, including a refresh instruction for an outdated browser that omits the object.
2. Emit **request version 9** for configured native launches so an older worker rejects a request it would otherwise execute with different resources. Preserve local version selection and read versions 1–8. In `hitl_run_worker._load_request`, extend all version checks for workflow, operation, proposal mode, collaborative counts, optional collaborative planning and backend. Native Ordinary uses v8 without resources. Ignore unused settings in previously queued v9 Ordinary requests. Require native plus validated resources for scored v9 requests. Reject a resources field on older versions. Retain request identity and workspace checks. The Docker watcher forwards the file unchanged.
3. Add `scorer_resources` to the worker's common `run_args` and append an optional keyword to `ResearchRunner.run_research`. In `_with_hitl_workspace_run_ownership`, validate direct calls too and forward the immutable value to `managed_compute`. Cover `hitl_research`, `hitl_autoresearch`, `hitl_continue_autoresearch` and `hitl_construct_baseline`. No additional per-stage arguments are necessary.
4. **Optional scripted entry point.** The interactive CLI is `/run`. For direct [runner.py](../src/core/runner.py) invocations, a separate `--scorer-resources FILE` loads the inner JSON object once. Accept it only for managed native AutoResearch, including an inherited native backend. Standalone modes, including the separate bootstrap command, keep their existing behavior.

**Compatibility.** For a new interactive launch, the values the user sees and submits win. Never merge in hidden environment overrides. Update the guide to explain this change for users of `NEURICO_DSI_SCORER_ARGS`. For a direct managed scoring call without a supplied object, prefer saved settings. For scored version 8 requests and direct scoring callers without supplied or saved resources, preserve the old managed argument parser and timeout behavior as a compatibility path. Resolve those options once per launch. Do not convert an arbitrary legacy argument string into saved preferences. A new v9 request must never fall through to this path. The standalone `srun` settings, including `NEURICO_DSI_SCORER_SRUN_ARGS`, remain independent.

### 3. Apply resources only to new scorer submissions

In [native_slurm.py](../src/core/native_slurm.py), bind the selection to the workspace's `NativeSlurm` instance. In `_score`, replace the per-job environment lookup with the selected argument tuple and pass it to the existing `submit("scorer", ..., resources=...)`. Structured `time` takes precedence over the generic scorer timeout. Record the effective resource arguments in the private scorer's `job.json` metadata at submission for diagnosis. Keep experiment submissions and both worker listing modes unchanged.

For example, choosing two GPUs of type `a100` with the other example defaults should add exactly these arguments to the runtime's existing held submission.

```text
--partition=general --gres=gpu:a100:2 --cpus-per-task=8 --mem=32G --time=01:00:00
```

| Event | Expected behavior |
| --- | --- |
| Worker replacement or another iteration | Same service and resources. An admitted scoring job continues. |
| Stop, budget expiry or controller restart | Existing cleanup confirms prior jobs stopped. Never change a queued allocation in place. |
| Relaunch with changed resources | Apply the new selection only to future submissions. Keep the existing backend-switch guard. A same-backend resource edit does not change the scientific request. |
| Prepared scoring needs execution | Use the new launch's resources in the same private worktree flow. |
| Already scored or cached | Reuse existing evidence. Editing resources alone never triggers a rescore. |
| Submission rejected or scheduler unavailable | Preserve the scheduler error and recovery state. No local execution or silent resource fallback. |

Keep the current approval, isolated checkpoint, artifact, scoring and frontier logic. See [scoring errors and results](HITL_NATIVE_SLURM_DESIGN.md#scoring-errors-and-results) for how the runtime reports exit status, signals and timeouts. Editing settings does not retry a previously finalized failure.

## Acceptance tests and rollout

| Layer | Required evidence |
| --- | --- |
| Resource model | Table-driven validation for CPU only, any GPU, typed multi-GPU, optional fields, clearing values, time and memory formats, malformed types and unexpected options. Assert exact argv and a single time argument. |
| Browser and terminal | Exercise the real form and prompt. Verify default acceptance, edits, invalid input, cancellation, advanced clearing, zero GPUs, switching ideas, refresh, baseline and local omission. Compare resulting native JSON. Run [test_hitl_scorer_setup.py](../tests/test_hitl_scorer_setup.py) with Python Playwright and Chrome or Chromium installed. The browser tests use the portal server and stop at the request file. |
| Handoff | Extend `test_managed_launch` and `test_terminal_baseline_compute`. Round-trip v8 Ordinary and v9 scored requests through the claimed file to runner arguments for both policies, focus settings, fresh and continued runs. Include collaborative planning and proposals. Test v8 fallback, malformed v9, non-native rejection and direct CLI validation. |
| Persistence | Verify no change after cancelled setup, lease conflict or preflight failure. Verify saved settings through queue updates, rollback, restart, native → local → native and cross-interface continuation. Test corrupt preferences and independent workspaces. |
| Execution and recovery | Extend `test_real_isolated_scoring_dispatch` with an argv-capturing fake scheduler. Assert the configured allocation on the scorer only, even under conflicting environment values. Check hidden scorer records, unchanged experiment arguments, worker replacement, Stop, changed resources on prepared replay, and zero submissions on cached replay in [test_hitl_timeout_recovery.py](../tests/test_hitl_timeout_recovery.py). |
| Regression and deployment | Run the full suite including [legacy native tests](../tests/test_dsi_slurm_native.py). On an available cluster, verify CPU-only and site-valid typed GPU scoring with accounting, job logs, shared paths and cancellation. Confirm a rejected request surfaces clearly. |

Update [HITL_AUTORESEARCH.md](HITL_AUTORESEARCH.md#native-slurm) with browser, terminal and JSON examples, migration guidance and per-job versus run limits. Update the [native integration design](HITL_NATIVE_SLURM_DESIGN.md) request version and link the managed guide from the [README](../README.md). Retain the standalone deployment instructions.
