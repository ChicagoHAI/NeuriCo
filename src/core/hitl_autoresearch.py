"""Experimental HITL AutoResearch workflow.

This module owns the manager-mediated AutoResearch lifecycle.  Ordinary
AutoResearch remains in :mod:`core.autoresearch`; this module imports only its
neutral checkpoint, history, and iteration-result primitives.
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import hashlib
import inspect
import json
import os
import re
import shutil
import threading

from core.autoresearch import (
    AGENT_LOCAL_PATTERNS,
    AttemptHistoryManager,
    AutoResearchIterationResult,
    AutoResearchRunResult,
    Checkpoint,
    CheckpointManager,
    InitialAutoResearchNodeResult,
    ProposalGeneratorHook,
    ScoreSummary,
    ScorerHook,
    autoresearch_result_payload,
    resolve_autoresearch_history_root,
)
from core.autoresearch_common import (
    attempt_id_for,
    clear_stale_results_json,
    ensure_results_json,
    idea_with_comments,
    invoke_proposal_generator,
    revert_whiteboard_attempt,
)
from core.hitl import (
    HitlIdeaLog,
    HitlProposalDiscussionCapacityError,
    HitlRuntime,
    _load_hitl_template,
    _runtime_provenance,
    log_frontier_decision_record,
    validate_required_artifact_contract,
)
from core.hitl_frontier import (
    HitlFrontierStore,
    encode_hitl_history_root,
    resolve_hitl_history_root,
)
from core.hitl_artifact_snapshots import (
    capture_hitl_artifact_snapshot,
    discard_hitl_artifact_snapshot,
    restore_hitl_checkpoint_with_artifacts,
    restore_hitl_frontier_node,
    validate_hitl_artifact_snapshot,
)
from core.hitl_git import delete_git_ref
from core.hitl_git_state import HitlGitStateError, HitlGitStateStore
from core.hitl_manager_inbox import HitlManagerInbox
from core.hitl_paths import (
    hitl_artifact_contract_path,
    hitl_run_budget_path,
    hitl_state_dir,
    hitl_stop_request_path,
)
from core.hitl_mode import HitlMode, normalize_hitl_mode
from core.hitl_planning_mode import (
    COLLABORATIVE_PLANNING_MODE,
    PENDING_PLANNING_POLICY_FIELD,
    PlanningModeConfig,
    normalize_planning_mode_config,
    normalize_pending_planning_policy,
)
from core.hitl_proposal_round import (
    COLLABORATIVE_PROPOSAL_MODE,
    INDEPENDENT_RANKED_PROPOSAL_MODE,
    KemenyYoungResult,
    ProposalModeConfig,
    normalize_proposal_mode_config,
)
from core.hitl_run_control import HitlRunStopRequested
from core.hitl_runtime_state import (
    HitlRuntimeState,
    HitlRuntimeStateError,
    worker_command_requires_resume,
)
from core.native_slurm import check_scoring_interruption, service_for
from core.hitl_scoring_workspace import (
    discard_isolated_scoring_workspace,
    prepare_isolated_scoring_artifacts,
    run_isolated_scorer,
    scoring_source_workspace_fingerprint,
    scoring_source_workspace_scope,
)
from core.hitl_stage_runtime import HitlStageRollback, run_worker_with_replacements
from core.hitl_util import atomic_write_json, utc_now
from core.hitl_whiteboard import (
    HitlAutoResearchWhiteboard,
    clear_hitl_current_attempt_marker,
    read_hitl_current_attempt_marker,
    write_hitl_current_attempt_marker,
)
from core.scoring_seal import (
    remove_public_sealed_paths,
    seal_scoring_files,
    sealed_dir_for,
    verify_sealed_scoring_manifest,
)

HitlCommentModeHook = Callable[..., Dict[str, Any]]
AdditionalAgentHook = Callable[..., Dict[str, Any]]
ProposalPromptTemplateHook = Callable[..., str]
MAX_ACTIVE_HITL_FRONTIER_NODES = 10


def managed_baseline_construction_eligibility(
    work_dir: Path,
    *,
    pipeline_state: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Report whether a completed Ordinary workspace can become a frontier root."""
    work_dir = Path(work_dir)
    if pipeline_state is None:
        state_path = work_dir / ".neurico" / "pipeline_state.json"
        try:
            pipeline_state = json.loads(state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {
                "available": False,
                "reason": "Baseline construction requires a completed Ordinary research workspace.",
            }
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError("The workspace pipeline state is unreadable.") from exc
    if not isinstance(pipeline_state, dict):
        raise RuntimeError("The workspace pipeline state is invalid.")
    if str(pipeline_state.get("workflow", "")).strip().lower() != "ordinary":
        return {
            "available": False,
            "reason": "Baseline construction is available only for Ordinary research workspaces.",
        }
    if not bool(pipeline_state.get("completed")):
        return {
            "available": False,
            "reason": "Baseline construction requires a successfully completed Ordinary run.",
        }
    if HitlFrontierStore(work_dir).exists():
        return {
            "available": False,
            "reason": "This workspace already has an AutoResearch frontier.",
        }
    return {"available": True, "reason": ""}


def _adopt_run_hitl_mode(work_dir: Path, hitl_mode: HitlMode | str) -> HitlMode:
    """Adopt a run policy without rewriting completed decisions."""

    selected = normalize_hitl_mode(hitl_mode)
    adoption = HitlRuntimeState(work_dir).adopt_hitl_mode(selected.value)
    request_key = str(adoption.get("discard_resolution_reply_for", "")).strip()
    if request_key:
        HitlManagerInbox(work_dir).discard_resolution_reply(request_key)
    return selected


class HitlFrontierPublicationPendingError(RuntimeError):
    """A durable frontier publication must resume instead of being rolled back."""


class HitlTerminalRuntimeError(RuntimeError):
    """A runtime dependency failed in a way that must stop this HITL run."""


class _ProposalPreparationRestart(RuntimeError):
    """A clean additional-agent rollback may resume its recorded decision."""


def _raise_if_hitl_worker_stopped(result: Dict[str, Any]) -> None:
    """Honor run cancellation before worker exit can request a replacement."""
    from core.hitl_run_control import raise_if_hitl_run_stop_requested

    if result.get("stopped"):
        raise HitlRunStopRequested("HITL run stop requested by the user.")
    raise_if_hitl_run_stop_requested()


@dataclass(frozen=True)
class HitlRecoveryResult:
    """Summary of an interrupted HITL attempt recovery."""

    marker: str
    restored_checkpoint_sha: str
    removed_attempt_dir: Path
    attempt_dir_removed: bool = True
    recovery_classification: str = "complete"
    pending_worker_request: Optional[Dict[str, Any]] = None
    frontier_transition: Optional[Dict[str, Any]] = None
    preparation_action: Optional[Dict[str, Any]] = None


@dataclass(frozen=True)
class BudgetExhaustionFinalizationResult:
    """Outcome of the budget-only selected-result finalization policy."""

    outcome: str
    restored_checkpoint_sha: Optional[str] = None


def _scorer_result_from_objective_score(objective_score: Any) -> Dict[str, Any]:
    """Read both normalized and legacy HITL objective-score records."""
    if not isinstance(objective_score, dict):
        return {}
    legacy = objective_score.get("scorer_result")
    if not isinstance(legacy, dict):
        return dict(objective_score)
    scorer_result = dict(legacy)
    if not isinstance(scorer_result.get("results"), dict) and isinstance(
        objective_score.get("results"), dict
    ):
        scorer_result["results"] = objective_score["results"]
    return scorer_result


def _pending_scoring_artifact_snapshot_id(work_dir: Path) -> str:
    pending = HitlRuntimeState(work_dir).pending_worker_command() or {}
    isolated = pending.get("isolated_scoring")
    if not isinstance(isolated, dict):
        return ""
    return str(isolated.get("artifact_snapshot_id", "")).strip()


def _initial_publication_pipeline_result(
    work_dir: Path,
    transition: Dict[str, Any],
) -> Dict[str, Any]:
    """Load the completed pipeline summary without making it a recovery gate."""
    path = Path(work_dir) / ".neurico" / "pipeline_results.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        payload = None
    if isinstance(payload, dict):
        return payload
    scorer_result = _scorer_result_from_objective_score(
        transition.get("objective_score")
    )
    return {
        "success": True,
        "stages": {
            "experiment_runner": {"success": True},
            "scorer": scorer_result,
        },
    }


def _commit_initial_root_publication(
    work_dir: Path,
    transition: Dict[str, Any],
) -> Dict[str, Any]:
    """Publish the approved initial score through replay-safe durable steps."""
    work_dir = Path(work_dir)
    runtime_state = HitlRuntimeState(work_dir)
    frontier = HitlFrontierStore(work_dir)
    status = str(transition.get("status", "prepared")).strip()

    if status == "prepared":
        checkpoint = CheckpointManager(work_dir).create_checkpoint(
            "HITL AutoResearch initial public scored state"
        )
        transition = runtime_state.advance_initial_root_publication_transition(
            status="checkpoint_created",
            node_sha=checkpoint.sha,
        )
        status = "checkpoint_created"

    node_sha = str(transition.get("node_sha", "")).strip()
    objective_score = transition.get("objective_score")
    if not node_sha or not isinstance(objective_score, dict):
        raise RuntimeError("Persisted initial-root publication is incomplete.")

    if status == "checkpoint_created":
        frontier.initialize_root(
            node_sha=node_sha,
            plan_text=str(transition.get("plan_text", "")),
            objective_score=objective_score,
            reason_for_acceptance=str(
                transition.get("reason_for_acceptance", "")
            ),
            artifact_snapshot_id=str(
                transition.get("artifact_snapshot_id", "")
            ).strip() or None,
        )
        transition = runtime_state.advance_initial_root_publication_transition(
            status="root_initialized",
        )
        status = "root_initialized"

    if status == "root_initialized":
        history_root = resolve_hitl_history_root(
            work_dir,
            str(transition.get("history_root", "")),
            require_existing=False,
        )
        frontier.configure_autoresearch_run(
            history_root=history_root,
            lineage_source_sha=node_sha,
            last_iteration=0,
        )
        transition = runtime_state.advance_initial_root_publication_transition(
            status="run_configured",
        )
        status = "run_configured"

    if status == "run_configured":
        history_root = resolve_hitl_history_root(
            work_dir,
            str(transition.get("history_root", "")),
            require_existing=False,
        )
        frontier.mirror_nodes_to(history_root / "nodes")
        transition = runtime_state.advance_initial_root_publication_transition(
            status="mirrored",
        )
        status = "mirrored"

    if status == "mirrored":
        scoring_ref = str(transition.get("scoring_ref", "")).strip()
        if scoring_ref:
            _delete_runtime_git_ref(work_dir, scoring_ref, strict=True)
        transition = runtime_state.advance_initial_root_publication_transition(
            status="completed",
        )
        status = "completed"

    if status != "completed":
        raise RuntimeError(
            f"Unsupported initial-root publication status: {status or '<empty>'}"
        )
    return transition


def _initial_node_result_from_publication(
    work_dir: Path,
    transition: Dict[str, Any],
    pipeline_result: Dict[str, Any],
) -> InitialAutoResearchNodeResult:
    node_sha = str(transition.get("node_sha", "")).strip()
    if not node_sha:
        raise RuntimeError("Completed initial-root publication has no root checkpoint.")
    return InitialAutoResearchNodeResult(
        success=True,
        mode="fresh_initial_node",
        work_dir=str(work_dir),
        initial_sha=node_sha,
        current_best_sha=node_sha,
        reason="Fresh HITL scored pipeline succeeded and initialized the frontier.",
        pipeline_result=pipeline_result,
    )


def initial_publication_requires_resume(work_dir: Path) -> bool:
    """A partially published initial node is not yet an iteration frontier."""
    transition = HitlRuntimeState(work_dir).initial_root_publication_transition()
    return isinstance(transition, dict) and transition.get("status") != "completed"


def prepare_initial_hitl_resume(
    work_dir: Path,
    *,
    focused_autoresearch: Optional[bool] = None,
) -> bool:
    """Restore initial state before a manager or new worker can act on it."""
    from core.pipeline_orchestrator import PipelineState, ResearchPipelineOrchestrator

    if initial_publication_requires_resume(work_dir):
        if focused_autoresearch is not None and (
            PipelineState.read_focused_autoresearch(work_dir)
            != focused_autoresearch
        ):
            raise RuntimeError(
                "This workspace already has a different focused AutoResearch setting."
            )
        return True
    return ResearchPipelineOrchestrator(
        work_dir=work_dir,
        hitl_autoresearch=True,
        focused_autoresearch=focused_autoresearch,
    ).prepare_initial_resume()


def run_fresh_hitl_autoresearch_initial_node(
    *,
    idea: Dict[str, Any],
    work_dir: Path,
    templates_dir: Path,
    provider: str,
    pause_after_resources: bool,
    skip_resource_finder: bool,
    resource_finder_timeout: Optional[int],
    experiment_runner_timeout: Optional[int],
    full_permissions: bool,
    use_scribe: bool,
    rule_maker_timeout: Optional[int],
    scorer_timeout: Optional[int],
    manifest_trimmer_timeout: int,
    autoresearch_history_dir: Optional[Path],
    manager: Optional[Any] = None,
    channel: Optional[Any] = None,
    manager_config: Optional[Dict[str, Any]] = None,
    hitl_mode: HitlMode | str = HitlMode.FULL,
    planning_mode_config: Optional[PlanningModeConfig] = None,
    focused_autoresearch: Optional[bool] = None,
) -> InitialAutoResearchNodeResult:
    """Run the initial scored experiment through the HITL pipeline."""
    from core.pipeline_orchestrator import PipelineState, ResearchPipelineOrchestrator

    work_dir = Path(work_dir)
    if (
        (work_dir / ".neurico" / "pipeline_state.json").is_file()
        and focused_autoresearch is not None
        and PipelineState.read_focused_autoresearch(work_dir)
        != focused_autoresearch
    ):
        raise RuntimeError(
            "This workspace already has a different focused AutoResearch setting."
        )
    selected_hitl_mode = _adopt_run_hitl_mode(work_dir, hitl_mode)
    existing_publication = (
        HitlRuntimeState(work_dir).initial_root_publication_transition()
    )
    if isinstance(existing_publication, dict):
        pipeline_result = _initial_publication_pipeline_result(
            work_dir,
            existing_publication,
        )
        completed_publication = _commit_initial_root_publication(
            work_dir,
            existing_publication,
        )
        return _initial_node_result_from_publication(
            work_dir,
            completed_publication,
            pipeline_result,
        )

    pipeline_result = ResearchPipelineOrchestrator(
        work_dir=work_dir,
        templates_dir=templates_dir,
        hitl_manager=manager,
        hitl_channel=channel,
        hitl_manager_config=manager_config,
        hitl_autoresearch=True,
        hitl_mode=selected_hitl_mode,
        planning_mode_config=planning_mode_config,
        focused_autoresearch=focused_autoresearch,
    ).run_pipeline(
        idea=idea,
        provider=provider,
        pause_after_resources=pause_after_resources,
        skip_resource_finder=skip_resource_finder,
        resource_finder_timeout=resource_finder_timeout,
        experiment_runner_timeout=experiment_runner_timeout,
        full_permissions=full_permissions,
        use_scribe=use_scribe,
        scoring_enabled=True,
        rule_maker_timeout=rule_maker_timeout,
        scorer_timeout=scorer_timeout,
        bootstrap_mode=False,
        manifest_trimmer_timeout=manifest_trimmer_timeout,
        hitl_enabled=True,
    )
    stages = pipeline_result.get("stages", {})
    scorer_result = stages.get("scorer", {}) if isinstance(stages, dict) else {}
    experiment_result = stages.get("experiment_runner", {}) if isinstance(stages, dict) else {}
    score_evidence_available = isinstance(scorer_result, dict) and isinstance(
        scorer_result.get("results"), dict
    )
    execution_completed = isinstance(experiment_result, dict) and bool(
        experiment_result.get("success")
    )
    if not pipeline_result.get("success", False) and not (
        execution_completed and score_evidence_available
    ):
        return InitialAutoResearchNodeResult(
            success=False,
            mode="fresh_initial_node",
            work_dir=str(work_dir),
            reason="Fresh HITL scored pipeline failed.",
            pipeline_result=pipeline_result,
        )

    plan_path = work_dir / "plans" / "experiment_runner_plan.md"
    if not plan_path.is_file():
        raise RuntimeError(
            "HITL initial experiment completed without its required living plan: "
            "plans/experiment_runner_plan.md"
        )
    if not score_evidence_available:
        raise RuntimeError("HITL initial experiment completed without a trusted runtime scorer result.")
    results = scorer_result.get("results")
    if not isinstance(results, dict):
        raise RuntimeError("HITL initial scorer result did not include structured objective results.")
    history_root, _ = resolve_autoresearch_history_root(work_dir, autoresearch_history_dir)
    artifact_snapshot_id = _pending_scoring_artifact_snapshot_id(work_dir)
    if not artifact_snapshot_id and hitl_artifact_contract_path(work_dir).is_file():
        raise RuntimeError(
            "HITL initial experiment completed without its artifact snapshot."
        )
    publication = HitlRuntimeState(
        work_dir
    ).begin_initial_root_publication_transition(
        {
            "plan_text": plan_path.read_text(encoding="utf-8"),
            "objective_score": {
                "scorer_result": scorer_result if isinstance(scorer_result, dict) else {},
                "results": results,
            },
            "reason_for_acceptance": _initial_frontier_acceptance_reason(work_dir),
            "history_root": encode_hitl_history_root(work_dir, history_root),
            "scoring_ref": str(scorer_result.get("scoring_ref", "")).strip(),
            **(
                {"artifact_snapshot_id": artifact_snapshot_id}
                if artifact_snapshot_id
                else {}
            ),
        }
    )
    completed_publication = _commit_initial_root_publication(
        work_dir,
        publication,
    )
    return _initial_node_result_from_publication(
        work_dir,
        completed_publication,
        pipeline_result,
    )


# Provider-local directories that workspace preparation rewrites. Git
# checkpoints exclude them (AGENT_LOCAL_PATTERNS), so a git restore cannot undo a
# partial copy; the bootstrap snapshots and restores them alongside the public
# checkpoint.
_BOOTSTRAP_AGENT_LOCAL_DIRS = tuple(pattern.rstrip("/") for pattern in AGENT_LOCAL_PATTERNS)


def _snapshot_bootstrap_agent_local(work_dir: Path, backup_root: Path) -> List[str]:
    """Copy the provider-local dirs preparation mutates into a backup.

    Returns the names that existed, so restore can recreate exactly the prior
    state (a dir absent before preparation is removed on restore).
    """
    existed: List[str] = []
    for name in _BOOTSTRAP_AGENT_LOCAL_DIRS:
        source = Path(work_dir) / name
        if source.exists():
            shutil.copytree(source, Path(backup_root) / name, symlinks=True)
            existed.append(name)
    return existed


def _restore_bootstrap_agent_local(
    work_dir: Path, backup_root: Path, existed: List[str]
) -> None:
    """Restore the provider-local dirs from the pre-preparation snapshot.

    Removal failures are not suppressed: a provider dir that cannot be replaced
    must surface as an incomplete rollback rather than leave partial state
    behind while returning successfully.
    """
    for name in _BOOTSTRAP_AGENT_LOCAL_DIRS:
        target = Path(work_dir) / name
        if target.is_symlink() or target.is_file():
            target.unlink()
        elif target.is_dir():
            shutil.rmtree(target)
        if name in existed:
            shutil.copytree(Path(backup_root) / name, target, symlinks=True)


def _bootstrap_agent_local_backup_dir(work_dir: Path) -> Path:
    """The one canonical location of the provider-local bootstrap snapshot.

    Derived from the workspace, never read from the runtime record, so a damaged
    or tampered record can never redirect a restore-from or delete to some other
    directory. The record stores this same path only for auditing.
    """
    return hitl_state_dir(work_dir) / "bootstrap_agent_local_backup"


def _retire_prepublication_boundary(
    work_dir: Path, runtime_state: "HitlRuntimeState"
) -> None:
    """Clear the boundary record and delete its backup as one retirement.

    The backup is deleted only here, tied to clearing the record, so a backup is
    never removed while its boundary is still pending.
    """
    runtime_state.clear_bootstrap_prepublication_boundary()
    shutil.rmtree(_bootstrap_agent_local_backup_dir(work_dir), ignore_errors=True)


def _rollback_bootstrap_prepublication_boundary(
    work_dir: Path,
    runtime_state: "HitlRuntimeState",
    boundary: Dict[str, Any],
) -> None:
    """Roll back an interrupted pre-publication bootstrap on a later invocation.

    Restores the public workspace to the recorded source checkpoint and the
    provider-local dirs from the durable snapshot, then retires the boundary so
    the workspace is the original again and a fresh attempt can proceed. Runs
    before any new checkpoint is created, so a killed bootstrap is never adopted
    as a new baseline.

    Mirrors ``_recover_experiment_runner_from_runtime_checkpoint``: the durable
    record's fields are validated and a corrupt record fails loudly rather than
    acting on it; the public workspace is restored first, then the private
    provider-local state; a failed restore leaves the boundary and its backup
    intact and propagates, so recovery is retried rather than lost; only a clean
    restore retires the record and discards its snapshot.
    """
    source_sha = str(boundary.get("source_sha", "")).strip()
    if not source_sha:
        raise HitlRuntimeStateError(
            "Bootstrap pre-publication boundary is missing its source checkpoint."
        )
    backup_root = _bootstrap_agent_local_backup_dir(work_dir)
    # The snapshot location is derived from the workspace and never taken from
    # the record as a filesystem target. A record whose stored location does not
    # match the canonical one is treated as corrupt, so a damaged record can
    # never redirect a restore-from or delete to another directory.
    recorded_backup = str(boundary.get("agent_local_backup", "")).strip()
    if recorded_backup and Path(recorded_backup) != backup_root:
        raise HitlRuntimeStateError(
            "Bootstrap pre-publication boundary references an unexpected snapshot "
            "location; refusing to act on a corrupt recovery record."
        )
    existed = list(boundary.get("agent_local_existed") or [])
    CheckpointManager(work_dir).restore_checkpoint(
        source_sha, clean_untracked_public=True, remove_hidden_scoring=True
    )
    # A missing snapshot is an incomplete recovery, not a successful one, when
    # the record says provider-local state must be restored. Mirroring the
    # missing-private-snapshot handling in the experiment-runner recovery, raise
    # and keep the boundary rather than clearing it over partial state. (An empty
    # `existed` means the original workspace had no provider-local dirs, so
    # restoring is only a removal and needs no snapshot.)
    if existed and not backup_root.is_dir():
        raise HitlRuntimeStateError(
            "Bootstrap pre-publication boundary is missing its provider-local "
            "snapshot; treating recovery as incomplete and keeping the boundary."
        )
    try:
        _restore_bootstrap_agent_local(work_dir, backup_root, existed)
    except OSError as exc:
        # Keep the record and backup so the next run retries, rather than
        # clearing recovery with partial provider-local state in place.
        raise HitlRuntimeStateError(
            "Could not restore the bootstrap provider-local recovery boundary."
        ) from exc
    _retire_prepublication_boundary(work_dir, runtime_state)


def construct_bootstrap_hitl_baseline(
    *,
    idea: Dict[str, Any],
    idea_id: str,
    work_dir: Path,
    templates_dir: Path,
    provider: str,
    full_permissions: bool,
    rule_maker_timeout: int,
    scorer_timeout: int,
    manifest_trimmer_timeout: int,
    autoresearch_history_dir: Optional[Path],
    hitl_mode: HitlMode | str = HitlMode.AUTO,
    prepare_workspace: Optional[Callable[[Path], None]] = None,
) -> InitialAutoResearchNodeResult:
    """Seed the AutoResearch frontier root from an existing unscored workspace.

    Runs the shared, mechanical bootstrap scoring pipeline (workspace manifest +
    trimmer + bootstrap rule-maker + scorer) against a workspace a Standard run
    already produced, then publishes the scored result as the frontier root. No
    manager decision is needed for the baseline itself; the manager drives later
    ``--continue-autoresearch`` iterations under the selected mode. On failure
    the original workspace is restored.
    """
    from core.pipeline_orchestrator import ResearchPipelineOrchestrator

    print()
    print("=" * 80)
    print("🔁 BOOTSTRAP HITL AUTORESEARCH BASELINE")
    print("=" * 80)
    print()

    work_dir = Path(work_dir)
    _adopt_run_hitl_mode(work_dir, hitl_mode)
    runtime_state = HitlRuntimeState(work_dir)

    # Resume an interrupted (or already-finished) root publication before
    # treating an existing frontier as complete. The frontier file is written
    # midway through publication, at root initialization, so its presence alone
    # does not mean the continuation metadata (history root, lineage source,
    # last iteration), history mirroring, and cleanup have been written.
    # Committing the pending transition is replay-safe and idempotent: it
    # finishes a partial publication, or returns an already-completed one
    # unchanged.
    existing_publication = runtime_state.initial_root_publication_transition()
    if isinstance(existing_publication, dict):
        pipeline_result = _initial_publication_pipeline_result(work_dir, existing_publication)
        completed = _commit_initial_root_publication(work_dir, existing_publication)
        # A publication transition exists, so the pre-publication window is over.
        # If a crash between recording the publication and retiring the boundary
        # left both records active, the boundary is now obsolete: publication
        # owns recovery, so retire the stale boundary and its backup here rather
        # than leave a record that says the published root should be rolled back.
        _retire_prepublication_boundary(work_dir, runtime_state)
        return _initial_node_result_from_publication(work_dir, completed, pipeline_result)

    # Roll back an interrupted pre-publication bootstrap before doing anything
    # else. If a previous run was killed during preparation or scoring, no
    # publication transition exists yet, and without this the workspace is
    # partially prepared or scored. Restoring the recorded source checkpoint and
    # provider-local snapshot returns it to the original state so a fresh attempt
    # starts clean and the partial workspace is never adopted as a new baseline.
    pending_boundary = runtime_state.bootstrap_prepublication_boundary()
    if isinstance(pending_boundary, dict):
        print("↩️  Rolling back an interrupted pre-publication bootstrap before retrying.")
        _rollback_bootstrap_prepublication_boundary(work_dir, runtime_state, pending_boundary)

    # Idempotent: a frontier with no pending publication is already initialized.
    if HitlFrontierStore(work_dir).exists():
        return InitialAutoResearchNodeResult(
            success=True,
            mode="bootstrap_initial_node",
            work_dir=str(work_dir),
            reason="AutoResearch frontier already initialized.",
        )

    checkpoints = CheckpointManager(work_dir)
    source = checkpoints.create_checkpoint(
        "HITL bootstrap: original unscored workspace"
    )

    # Capture the provider-local dirs preparation rewrites before it runs. Git
    # checkpoints exclude them, so restoring the checkpoint alone would leave a
    # partial _copy_workspace_resources behind. The snapshot lives under the
    # runtime-owned HITL state dir, which git rollback preserves, so it survives
    # both restore_checkpoint and process death and is available to a later run.
    agent_local_backup = _bootstrap_agent_local_backup_dir(work_dir)
    if agent_local_backup.exists():
        shutil.rmtree(agent_local_backup, ignore_errors=True)
    agent_local_backup.mkdir(parents=True, exist_ok=True)
    agent_local_existed = _snapshot_bootstrap_agent_local(work_dir, agent_local_backup)

    # Record the pre-publication recovery boundary durably, before preparation
    # mutates anything. From here until the publication transition exists, a
    # later invocation resumes and rolls this back rather than adopting the
    # partial workspace.
    runtime_state.begin_bootstrap_prepublication_boundary(
        {
            "source_sha": source.sha,
            "agent_local_backup": str(agent_local_backup),
            "agent_local_existed": agent_local_existed,
        }
    )

    def restore_source() -> None:
        checkpoints.restore_checkpoint(
            source.sha, clean_untracked_public=True, remove_hidden_scoring=True
        )
        # The public checkpoint does not cover the excluded provider-local dirs,
        # so restore them from the pre-preparation snapshot to reach the complete
        # original state.
        _restore_bootstrap_agent_local(work_dir, agent_local_backup, agent_local_existed)

    def fail_and_restore() -> None:
        # restore_source() may raise (an incomplete provider-local restore);
        # then the boundary and backup are kept for the next run to retry,
        # because retirement only runs after a clean restore.
        restore_source()
        _retire_prepublication_boundary(work_dir, runtime_state)

    # The original checkpoint stays the recovery boundary until the publication
    # transition is durably recorded. Everything that mutates or scores the
    # workspace, and the transition record itself, runs inside this boundary so a
    # failure anywhere restores the original workspace rather than stranding a
    # scored-but-unpublished one that a later run could adopt as its start.
    try:
        # Preparation mutates provider skill directories and .gitignore.
        if prepare_workspace is not None:
            prepare_workspace(work_dir)
        pipeline_result = ResearchPipelineOrchestrator(
            work_dir=work_dir,
            templates_dir=templates_dir,
        ).run_pipeline(
            idea=idea,
            provider=provider,
            full_permissions=full_permissions,
            scoring_enabled=True,
            bootstrap_mode=True,
            rule_maker_timeout=rule_maker_timeout,
            scorer_timeout=scorer_timeout,
            manifest_trimmer_timeout=manifest_trimmer_timeout,
        )

        stages = pipeline_result.get("stages", {})
        scorer_result = stages.get("scorer", {}) if isinstance(stages, dict) else {}
        results = scorer_result.get("results") if isinstance(scorer_result, dict) else None
        if not pipeline_result.get("success", False) or not isinstance(results, dict):
            fail_and_restore()
            return InitialAutoResearchNodeResult(
                success=False,
                mode="bootstrap_initial_node",
                work_dir=str(work_dir),
                reason="Bootstrap scoring pipeline failed.",
                pipeline_result=pipeline_result,
            )

        # A bootstrapped workspace has no living plan; use the experiment plan
        # if one exists, otherwise a neutral placeholder for the root.
        plan_path = work_dir / "plans" / "experiment_runner_plan.md"
        plan_text = (
            plan_path.read_text(encoding="utf-8")
            if plan_path.is_file()
            else (
                "Bootstrapped baseline from an existing scored workspace. No living "
                "plan was recorded for the original experiment; later proposals may "
                "establish one."
            )
        )
        history_root, _ = resolve_autoresearch_history_root(
            work_dir, autoresearch_history_dir
        )
        publication = runtime_state.begin_initial_root_publication_transition(
            {
                "plan_text": plan_text,
                "objective_score": {
                    "scorer_result": scorer_result if isinstance(scorer_result, dict) else {},
                    "results": results,
                },
                "reason_for_acceptance": (
                    "Bootstrapped AutoResearch baseline from an existing scored workspace."
                ),
                "history_root": encode_hitl_history_root(work_dir, history_root),
                "scoring_ref": str(scorer_result.get("scoring_ref", "")).strip(),
            }
        )
    except Exception:
        fail_and_restore()
        raise

    # The publication transition is durably recorded and owns recovery from here:
    # it is replay-forward and idempotent, resumed by the pending-publication path
    # on any later run. Retire the pre-publication boundary and its backup
    # together now so the two recovery records never both claim the run. The
    # backup is deleted only alongside clearing the record, never in an
    # unconditional cleanup, so a backup is never removed while its boundary is
    # still pending.
    _retire_prepublication_boundary(work_dir, runtime_state)
    completed = _commit_initial_root_publication(work_dir, publication)
    return _initial_node_result_from_publication(work_dir, completed, pipeline_result)


def construct_managed_baseline(
    *,
    idea: Dict[str, Any],
    idea_id: str,
    work_dir: Path,
    templates_dir: Path,
    provider: str,
    full_permissions: bool,
    rule_maker_timeout: Optional[int],
    scorer_timeout: Optional[int],
    manifest_trimmer_timeout: int,
    autoresearch_history_dir: Optional[Path],
    hitl_mode: HitlMode | str = HitlMode.AUTO,
    prepare_workspace: Optional[Callable[[Path], None]] = None,
    manager: Optional[Any] = None,
    channel: Optional[Any] = None,
    manager_config: Optional[Dict[str, Any]] = None,
) -> InitialAutoResearchNodeResult:
    """Construct a manager-reviewed AutoResearch baseline from Ordinary work."""
    from core.pipeline_orchestrator import PipelineState, ResearchPipelineOrchestrator

    work_dir = Path(work_dir)
    if str(idea_id).strip() and work_dir.name != str(idea_id).strip():
        raise RuntimeError(
            "Baseline construction idea id does not match its workspace directory."
        )
    selected_mode = _adopt_run_hitl_mode(work_dir, hitl_mode)
    runtime_state = HitlRuntimeState(work_dir)

    task_context = runtime_state.bind_task_context(idea)

    def restore_active_rule_maker_boundary() -> None:
        """Restore the inner managed-stage boundary before the outer workspace."""
        ResearchPipelineOrchestrator(
            work_dir=work_dir,
            templates_dir=templates_dir,
            managed_initial_run=True,
            baseline_construction=True,
            hitl_mode=selected_mode,
        ).restore_stopped_initial_run()
        runtime_state.bind_task_context(task_context)

    existing_publication = runtime_state.initial_root_publication_transition()
    if isinstance(existing_publication, dict):
        PipelineState(work_dir).convert_completed_ordinary_to_autoresearch()
        pipeline_result = _initial_publication_pipeline_result(
            work_dir, existing_publication
        )
        completed = _commit_initial_root_publication(work_dir, existing_publication)
        _retire_prepublication_boundary(work_dir, runtime_state)
        return replace(
            _initial_node_result_from_publication(
                work_dir, completed, pipeline_result
            ),
            mode="construct_baseline",
            reason="Manager-approved baseline construction initialized AutoResearch.",
        )

    pending_boundary = runtime_state.bootstrap_prepublication_boundary()
    if isinstance(pending_boundary, dict):
        restore_active_rule_maker_boundary()
        _rollback_bootstrap_prepublication_boundary(
            work_dir, HitlRuntimeState(work_dir), pending_boundary
        )

    if HitlFrontierStore(work_dir).exists():
        return InitialAutoResearchNodeResult(
            success=True,
            mode="construct_baseline",
            work_dir=str(work_dir),
            reason="AutoResearch frontier already initialized.",
        )

    PipelineState.require_compatible_workflow(work_dir, "ordinary")
    ordinary_state = PipelineState(work_dir, workflow="ordinary")
    if not bool(ordinary_state.state.get("completed")):
        raise RuntimeError(
            "Baseline construction requires a successfully completed Ordinary run."
        )

    checkpoints = CheckpointManager(work_dir)
    source = checkpoints.create_checkpoint(
        "Managed baseline: original completed Ordinary workspace"
    )
    agent_local_backup = _bootstrap_agent_local_backup_dir(work_dir)
    if agent_local_backup.exists():
        shutil.rmtree(agent_local_backup, ignore_errors=True)
    agent_local_backup.mkdir(parents=True, exist_ok=True)
    agent_local_existed = _snapshot_bootstrap_agent_local(
        work_dir, agent_local_backup
    )
    runtime_state.begin_bootstrap_prepublication_boundary(
        {
            "source_sha": source.sha,
            "agent_local_backup": str(agent_local_backup),
            "agent_local_existed": agent_local_existed,
        }
    )

    def restore_source() -> None:
        checkpoints.restore_checkpoint(
            source.sha,
            clean_untracked_public=True,
            remove_hidden_scoring=True,
        )
        _restore_bootstrap_agent_local(
            work_dir, agent_local_backup, agent_local_existed
        )

    recovery_started = False

    def fail_and_restore() -> None:
        nonlocal recovery_started
        if recovery_started:
            return
        recovery_started = True
        restore_active_rule_maker_boundary()
        restore_source()
        _retire_prepublication_boundary(work_dir, HitlRuntimeState(work_dir))

    try:
        if prepare_workspace is not None:
            prepare_workspace(work_dir)
        orchestrator = ResearchPipelineOrchestrator(
            work_dir=work_dir,
            templates_dir=templates_dir,
            hitl_manager=manager,
            hitl_channel=channel,
            hitl_manager_config=manager_config,
            managed_initial_run=True,
            baseline_construction=True,
            hitl_mode=selected_mode,
        )
        pipeline_result = orchestrator.run_managed_baseline_construction(
            idea=idea,
            provider=provider,
            full_permissions=full_permissions,
            manifest_trimmer_timeout=manifest_trimmer_timeout,
            rule_maker_timeout=rule_maker_timeout,
            scorer_timeout=scorer_timeout,
        )
        scorer_result = dict(
            (pipeline_result.get("stages") or {}).get("scorer") or {}
        )
        score = scorer_result.get("results")
        if not pipeline_result.get("success") or not isinstance(score, dict):
            fail_and_restore()
            return InitialAutoResearchNodeResult(
                success=False,
                mode="construct_baseline",
                work_dir=str(work_dir),
                reason="Managed baseline construction failed.",
                pipeline_result=pipeline_result,
            )

        atomic_write_json(
            work_dir / ".neurico" / "pipeline_results.json",
            pipeline_result,
        )

        plan_path = work_dir / "plans" / "experiment_runner_plan.md"
        plan_text = (
            plan_path.read_text(encoding="utf-8")
            if plan_path.is_file()
            else "Baseline constructed from a completed Ordinary research workspace."
        )
        history_root, _ = resolve_autoresearch_history_root(
            work_dir, autoresearch_history_dir
        )
        artifact_snapshot_id = _pending_scoring_artifact_snapshot_id(work_dir)
        if not artifact_snapshot_id and hitl_artifact_contract_path(work_dir).is_file():
            raise RuntimeError(
                "Managed baseline completed without its artifact snapshot."
            )
        publication = runtime_state.begin_initial_root_publication_transition(
            {
                "plan_text": plan_text,
                "objective_score": {
                    "scorer_result": scorer_result,
                    "results": score,
                },
                "reason_for_acceptance": (
                    "Manager approved the constructed evaluator and scored baseline."
                ),
                "history_root": encode_hitl_history_root(work_dir, history_root),
                "scoring_ref": str(scorer_result.get("scoring_ref", "")).strip(),
                **(
                    {"artifact_snapshot_id": artifact_snapshot_id}
                    if artifact_snapshot_id
                    else {}
                ),
            }
        )
        orchestrator.state.convert_completed_ordinary_to_autoresearch()
    except Exception:
        if runtime_state.initial_root_publication_transition() is None:
            fail_and_restore()
        raise

    _retire_prepublication_boundary(work_dir, runtime_state)
    completed = _commit_initial_root_publication(work_dir, publication)
    return replace(
        _initial_node_result_from_publication(
            work_dir, completed, pipeline_result
        ),
        mode="construct_baseline",
        reason="Manager-approved baseline construction initialized AutoResearch.",
    )


def _initial_frontier_acceptance_reason(work_dir: Path) -> str:
    """Use the manager's finalized initial-score decision as root rationale."""
    for record in reversed(HitlIdeaLog(work_dir).records()):
        if (
            record.get("pipeline_stage") == "experiment_runner"
            and record.get("idea_type") == "decision"
            and record.get("level") == "B"
            and record.get("actor") == "manager"
            and record.get("decision_needed")
            == "Is the scored initial experiment ready to become the AutoResearch root node?"
            and record.get("decision") == "O1"
        ):
            return str(
                record.get("manager_feedback")
                or record.get("context")
                or "Initial experiment stage approved."
            )
    return "Initial experiment stage completed and scoring returned without error."


def _delete_runtime_git_ref(work_dir: Path, ref_name: str, *, strict: bool) -> None:
    """Delete one runtime-owned retention ref without touching public history."""
    try:
        delete_git_ref(work_dir, ref_name, strict=strict)
    except RuntimeError as exc:
        raise RuntimeError(
            f"Runtime could not retire temporary HITL scoring ref {ref_name}: {exc}"
        ) from exc


def _archive_failed_hitl_attempt(
    *,
    history_root: Path,
    parent_sha: str,
    attempt_id: str,
    phase: str,
    reason: str,
    attempt_directory_removed: bool = True,
    source_attempt_dir: Optional[Path] = None,
) -> Path:
    """Preserve a small, noncanonical runtime incident record before cleanup.

    Failed attempts never enter the frontier or ordinary attempt history.  This
    archive intentionally contains runtime diagnostics only, rather than a
    partial research workspace that could be mistaken for a real attempt.
    """
    parent_component = re.sub(r"[^A-Za-z0-9_.-]", "_", parent_sha) or "unknown-parent"
    attempt_component = re.sub(r"[^A-Za-z0-9_.-]", "_", attempt_id) or "unknown-attempt"
    archive_dir = (
        Path(history_root)
        / "failed_attempts"
        / parent_component
        / attempt_component
    )
    archive_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "kind": "hitl_runtime_failure",
        "timestamp": utc_now(timespec="seconds"),
        "parent_node_sha": parent_sha,
        "attempt_id": attempt_id,
        "phase": phase,
        "reason": reason,
        "attempt_directory_removed": attempt_directory_removed,
    }
    incident_path = archive_dir / "runtime_incident.json"
    atomic_write_json(incident_path, payload, ensure_ascii=True, indent=2)
    if source_attempt_dir is not None:
        logs_archive = archive_dir / "additional_agents"
        for source in sorted(Path(source_attempt_dir).glob("additional_agent_*_*")):
            if source.is_dir() and not source.is_symlink():
                logs_archive.mkdir(parents=True, exist_ok=True)
                shutil.copytree(
                    source,
                    logs_archive / source.name,
                    dirs_exist_ok=True,
                    symlinks=True,
                )
        discussion = Path(source_attempt_dir) / "proposal_discussion"
        if discussion.is_dir() and not discussion.is_symlink():
            shutil.copytree(
                discussion,
                archive_dir / "proposal_discussion",
                dirs_exist_ok=True,
                symlinks=True,
            )
        planning_discussion = Path(source_attempt_dir) / "planning_discussion"
        if planning_discussion.is_dir() and not planning_discussion.is_symlink():
            shutil.copytree(
                planning_discussion,
                archive_dir / "planning_discussion",
                dirs_exist_ok=True,
                symlinks=True,
            )
    return archive_dir


def _best_effort_archive_failed_hitl_attempt(**kwargs: Any) -> None:
    """Keep diagnostic archival from interrupting an already-restored attempt."""
    try:
        _archive_failed_hitl_attempt(**kwargs)
    except Exception as exc:
        print(f"⚠️  Could not archive HITL runtime failure diagnostics: {exc}")


def _retire_temporary_scoring_ref(
    work_dir: Path,
    scorer_result: Dict[str, Any],
    *,
    strict: bool,
) -> None:
    """Drop a private scored-checkpoint ref; replay treats an absent ref as done."""
    scoring_ref = str(scorer_result.get("scoring_ref", "")).strip()
    try:
        delete_git_ref(work_dir, scoring_ref, strict=strict)
    except RuntimeError as exc:
        raise RuntimeError(f"Runtime could not retire its temporary scoring ref: {exc}") from exc


def _retire_runtime_scoring_refs(
    work_dir: Path,
    runtime_state: HitlRuntimeState,
    *,
    strict: bool,
) -> None:
    """Retire transient scorer state without deleting frontier-owned artifacts."""
    discard_isolated_scoring_workspace(work_dir)
    records: list[Dict[str, Any]] = []
    artifact_snapshot_ids: set[str] = set()
    pending = runtime_state.pending_worker_command()
    if isinstance(pending, dict):
        isolated = pending.get("isolated_scoring")
        if isinstance(isolated, dict):
            records.append(dict(isolated.get("scorer_result") or {}))
            snapshot_id = str(isolated.get("artifact_snapshot_id", "")).strip()
            if snapshot_id:
                artifact_snapshot_ids.add(snapshot_id)
    transition = runtime_state.frontier_decision_transition()
    if isinstance(transition, dict):
        records.append(dict(transition.get("scorer_result") or {}))
        snapshot_id = str(transition.get("artifact_snapshot_id", "")).strip()
        if snapshot_id:
            artifact_snapshot_ids.add(snapshot_id)
    seen: set[str] = set()
    for scorer_result in records:
        scoring_ref = str(scorer_result.get("scoring_ref", "")).strip()
        if not scoring_ref or scoring_ref in seen:
            continue
        seen.add(scoring_ref)
        _retire_temporary_scoring_ref(work_dir, scorer_result, strict=strict)
    retained_snapshot_ids = HitlFrontierStore(work_dir).retained_artifact_snapshot_ids()
    for snapshot_id in artifact_snapshot_ids - retained_snapshot_ids:
        discard_hitl_artifact_snapshot(work_dir, snapshot_id)


def _reclaim_inactive_frontier_artifact_snapshots(work_dir: Path) -> None:
    """Best-effort cleanup of snapshots whose nodes cannot be selected again."""
    frontier = HitlFrontierStore(work_dir)
    for snapshot_id in sorted(frontier.inactive_artifact_snapshot_ids()):
        try:
            discard_hitl_artifact_snapshot(work_dir, snapshot_id)
        except OSError as exc:
            print(
                "⚠️  Could not reclaim inactive HITL artifact snapshot "
                f"{snapshot_id}: {exc}"
            )


def _restore_selected_checkpoint(work_dir: Path, selected_sha: str) -> str:
    """Restore and verify one already-selected public frontier checkpoint."""
    return restore_hitl_frontier_node(work_dir, selected_sha)


def _restore_prepared_checkpoint(
    work_dir: Path,
    *,
    parent_sha: str,
    prepared_sha: str,
) -> str:
    """Restore the exact public and private proposal-preparation boundary."""
    action = HitlRuntimeState(work_dir).snapshot().get("next_autoresearch_action")
    matches_preparation = bool(
        isinstance(action, dict)
        and action.get("kind") == "prepare_proposal"
        and str(action.get("parent_node_sha", "")).strip() == parent_sha
    )
    artifact_snapshot_id = str(
        action.get("proposal_artifact_snapshot_id", "")
        if matches_preparation
        else ""
    ).strip()
    if prepared_sha == parent_sha and not artifact_snapshot_id:
        return _restore_selected_checkpoint(work_dir, parent_sha)
    if not matches_preparation:
        raise RuntimeError("Prepared workspace has no matching proposal-preparation state.")
    assert isinstance(action, dict)
    action_sha = str(action.get("proposal_base_sha", "")).strip()
    result = action.get("result")
    result_sha = str(
        result.get("proposal_base_sha", "") if isinstance(result, dict) else ""
    ).strip()
    if action_sha != prepared_sha or (result_sha and result_sha != prepared_sha):
        raise RuntimeError("Prepared workspace checkpoint changed in runtime state.")
    if hitl_artifact_contract_path(work_dir).is_file() and not artifact_snapshot_id:
        raise RuntimeError("Prepared workspace has no evaluator-artifact snapshot.")
    return restore_hitl_checkpoint_with_artifacts(
        work_dir,
        checkpoint_sha=prepared_sha,
        artifact_snapshot_id=artifact_snapshot_id or None,
        artifact_source_checkpoint_sha=(
            prepared_sha if artifact_snapshot_id else None
        ),
    )


def _rollback_interrupted_attempt_to_selected_node(
    *,
    work_dir: Path,
    marker: str,
    attempt_dir: Path,
    history_root: Path,
    selected_sha: str,
    phase: str,
    reason: str,
    restore_sha: Optional[str] = None,
) -> HitlRecoveryResult:
    """Apply the existing complete rollback sequence to one unfinished attempt."""
    classification, missing_paths = _classify_hitl_attempt_recovery(work_dir, attempt_dir)
    if classification != "complete":
        missing = ", ".join(str(path) for path in missing_paths)
        raise RuntimeError(
            "Cannot recover interrupted HITL attempt safely: "
            f"{classification}. Missing recovery artifact(s): {missing}. "
            "The current-attempt marker was left in place so the workspace is not "
            "silently advanced with an unverifiable HITL trace."
        )
    runtime_state = HitlRuntimeState(work_dir)
    _retire_runtime_scoring_refs(work_dir, runtime_state, strict=True)
    target_sha = str(restore_sha or selected_sha).strip()
    _restore_prepared_checkpoint(
        work_dir,
        parent_sha=selected_sha,
        prepared_sha=target_sha,
    )
    _restore_hitl_state_snapshot(work_dir, attempt_dir)
    _rollback_failed_hitl_whiteboard_attempt(work_dir, marker)
    _remove_hitl_state_snapshot(work_dir, attempt_dir)
    clear_hitl_current_attempt_marker(work_dir)
    _best_effort_archive_failed_hitl_attempt(
        history_root=history_root,
        parent_sha=selected_sha,
        attempt_id=marker,
        phase=phase,
        attempt_directory_removed=False,
        reason=reason,
    )
    return HitlRecoveryResult(
        marker=marker,
        restored_checkpoint_sha=target_sha,
        removed_attempt_dir=attempt_dir,
        attempt_dir_removed=False,
        recovery_classification=classification,
    )


def _commit_persisted_frontier_decision(
    work_dir: Path,
    transition: Dict[str, Any],
) -> Dict[str, Any]:
    """Replay one recorded manager decision without a manager, worker, or scorer."""
    state = HitlRuntimeState(work_dir)
    frontier = HitlFrontierStore(work_dir)
    parent = str(transition.get("parent_node_sha", "")).strip()
    attempt = str(transition.get("attempt_id", "")).strip()
    candidate = str(transition.get("candidate_node_sha", "")).strip()
    proposal_id = str(transition.get("proposal_idea_id", "")).strip()
    kind = str(transition.get("proposal_type", "")).strip()
    score = transition.get("objective_score")
    artifact_snapshot_id = str(transition.get("artifact_snapshot_id", "")).strip()
    review_reason = str(transition.get("reason", "")).strip()
    if not all([parent, attempt, candidate, proposal_id, review_reason]) or not isinstance(score, dict):
        raise RuntimeError("Persisted frontier decision transition is incomplete.")
    if candidate == parent:
        raise RuntimeError(
            "HITL frontier cannot finalize a no-op candidate with the same SHA as its parent."
        )

    status = str(transition.get("status", "prepared")).strip()
    if status == "prepared":
        record = log_frontier_decision_record(
            work_dir,
            proposal_idea_id=proposal_id,
            accepted=bool(transition.get("accepted")),
            reason=review_reason,
            provenance={
                "parent_node_id": parent,
                "attempt_id": attempt,
                "frontier_candidate_node_sha": candidate,
            },
        )
        transition = state.advance_frontier_decision_transition(
            attempt_id=attempt,
            candidate_node_sha=candidate,
            status="idea_logged",
            frontier_decision_idea_id=record["idea_id"],
        )
        status = "idea_logged"

    if status == "idea_logged":
        frontier.finalize_attempt(
            parent_node_sha=parent,
            candidate_node_sha=candidate,
            attempt_id=attempt,
            proposal_idea_id=proposal_id,
            proposal_type=kind,
            objective_score=score,
            accepted=bool(transition.get("accepted")),
            reason=review_reason,
            plan_text=str(transition.get("plan_text", "")),
            artifact_snapshot_id=artifact_snapshot_id or None,
        )
        transition = state.advance_frontier_decision_transition(
            attempt_id=attempt,
            candidate_node_sha=candidate,
            status="frontier_finalized",
        )
        status = "frontier_finalized"

    if status == "frontier_finalized":
        history_root = Path(frontier.autoresearch_run()["history_root"])
        frontier.mirror_nodes_to(history_root / "nodes")
        transition = state.advance_frontier_decision_transition(
            attempt_id=attempt,
            candidate_node_sha=candidate,
            status="mirrored",
        )
        status = "mirrored"

    if status not in {"mirrored", "completed"}:
        raise RuntimeError(f"Unsupported frontier decision status: {status or '<empty>'}")
    _retire_temporary_scoring_ref(
        work_dir,
        dict(transition.get("scorer_result") or {}),
        strict=True,
    )
    if not bool(transition.get("accepted")) and artifact_snapshot_id:
        discard_hitl_artifact_snapshot(work_dir, artifact_snapshot_id)
    scored_candidate = {
        "node_sha": candidate,
        "objective_score": score,
        "scorer_result": dict(transition.get("scorer_result") or {}),
        "candidate_summary": dict(transition.get("candidate_summary") or {}),
        "accepted": bool(transition.get("accepted")),
        "reason": review_reason,
    }
    return {
        "status": "approved",
        "context": "Runtime completed scoring and the manager finalized the frontier decision.",
        "manager_feedback": "",
        "final": True,
        "scored_candidate": scored_candidate,
    }


def _finish_persisted_frontier_decision(
    work_dir: Path,
    transition: Dict[str, Any],
    *,
    marker: str,
    attempt_dir: Path,
) -> str:
    """Finish a recorded decision and its existing workspace cleanup transaction."""
    response = _commit_persisted_frontier_decision(work_dir, transition)
    state = HitlRuntimeState(work_dir)
    request_key = str(transition.get("request_key", "")).strip()
    pending = state.pending_worker_command()
    if (
        request_key
        and isinstance(pending, dict)
        and pending.get("request_key") == request_key
    ):
        state.complete_worker_command(request_key, response)

    parent = str(transition.get("parent_node_sha", "")).strip()
    candidate = str(transition.get("candidate_node_sha", "")).strip()
    accepted = bool(transition.get("accepted"))
    if accepted:
        restore_hitl_checkpoint_with_artifacts(
            work_dir,
            checkpoint_sha=candidate,
            artifact_snapshot_id=str(
                transition.get("artifact_snapshot_id", "")
            ).strip() or None,
        )
    else:
        state.begin_rejected_whiteboard_cleanup(marker)
        restore_hitl_frontier_node(work_dir, parent)
        remove_public_sealed_paths(work_dir)
        whiteboard = HitlAutoResearchWhiteboard(work_dir).load()
        if revert_whiteboard_attempt(whiteboard, marker):
            whiteboard.save()
        state.complete_rejected_whiteboard_cleanup(marker)
    _remove_hitl_state_snapshot(work_dir, attempt_dir)
    clear_hitl_current_attempt_marker(work_dir)
    state.advance_frontier_decision_transition(
        attempt_id=attempt_dir.name,
        candidate_node_sha=candidate,
        status="completed",
    )
    selected = HitlFrontierStore(work_dir).state()["selected_frontier_node_sha"]
    restored = restore_hitl_frontier_node(work_dir, selected)
    _reclaim_inactive_frontier_artifact_snapshots(work_dir)
    return restored


_BUDGET_PREPARATION_CLEANUP_KEY = "autoresearch_preparation_cleanup"
_BUDGET_PREPARATION_CLEANUP_STATUSES = {"prepared", "restored", "completed"}


def _read_budget_exhausted_stop(work_dir: Path, request_id: str) -> Dict[str, Any]:
    normalized = str(request_id).strip()
    if not normalized or not re.fullmatch(r"[A-Za-z0-9_.-]+", normalized):
        raise ValueError("Budget finalization requires a valid request ID.")
    path = hitl_stop_request_path(work_dir, normalized)
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError("Budget finalization requires its persisted stop request.") from exc
    if (
        not isinstance(record, dict)
        or record.get("version") != 1
        or record.get("action") != "stop"
        or record.get("request_id") != normalized
        or record.get("requested_by") != "budget_exhausted"
    ):
        raise RuntimeError("Budget finalization is available only for budget_exhausted.")
    return record


def _require_budget_exhausted_stop(work_dir: Path, request_id: str) -> None:
    """Refuse to apply benchmark finalization without its exact persisted cause."""
    _read_budget_exhausted_stop(work_dir, request_id)


def _validate_budget_preparation_cleanup(value: Any) -> Dict[str, Any]:
    if not isinstance(value, dict) or value.get("version") != 1:
        raise RuntimeError("Budget preparation cleanup state is invalid.")
    status = str(value.get("status", "")).strip()
    parent = str(value.get("parent_node_sha", "")).strip()
    action_status = str(value.get("action_status", "")).strip()
    recovery = value.get("recovery")
    task_context = value.get("task_context")
    prepared_artifacts = value.get("proposal_artifact_snapshot_id")
    if (
        status not in _BUDGET_PREPARATION_CLEANUP_STATUSES
        or not parent
        or action_status not in {"pending", "decision_recorded", "resolved", "cancelled"}
        or (recovery is not None and not isinstance(recovery, dict))
        or (task_context is not None and not isinstance(task_context, (str, dict)))
        or (
            prepared_artifacts is not None
            and (
                not isinstance(prepared_artifacts, str)
                or not prepared_artifacts.strip()
            )
        )
    ):
        raise RuntimeError("Budget preparation cleanup state is malformed.")
    return dict(value)


def _begin_budget_preparation_cleanup(
    work_dir: Path,
    *,
    request_id: str,
) -> Optional[Dict[str, Any]]:
    """Move active preparation rollback ownership into the durable stop request."""
    path = hitl_stop_request_path(work_dir, request_id)
    stop = _read_budget_exhausted_stop(work_dir, request_id)
    existing = stop.get(_BUDGET_PREPARATION_CLEANUP_KEY)
    if existing is not None:
        cleanup = _validate_budget_preparation_cleanup(existing)
        # Upgrade an older pending cleanup before its restore can erase the task.
        task_context = HitlRuntimeState(work_dir).snapshot().get("task_context")
        if (
            cleanup["status"] == "prepared"
            and "task_context" not in cleanup
            and task_context is not None
        ):
            cleanup["task_context"] = task_context
            stop[_BUDGET_PREPARATION_CLEANUP_KEY] = cleanup
            atomic_write_json(path, stop, ensure_ascii=True, indent=2)
        return cleanup

    action = HitlRuntimeState(work_dir).snapshot().get("next_autoresearch_action")
    if not isinstance(action, dict) or action.get("kind") != "prepare_proposal":
        return None
    parent = str(action.get("parent_node_sha", "")).strip()
    status = str(action.get("status", "")).strip()
    if not parent or status not in {
        "pending",
        "decision_recorded",
        "resolved",
        "cancelled",
    }:
        raise RuntimeError("Active proposal preparation is invalid.")
    recovery = action.get("recovery")
    if recovery is not None:
        if not isinstance(recovery, dict):
            raise RuntimeError("Proposal preparation has invalid recovery state.")
        HitlStageRollback.from_descriptor(work_dir, recovery)

    task_context = HitlRuntimeState(work_dir).snapshot().get("task_context")
    cleanup = {
        "version": 1,
        "status": "prepared",
        "parent_node_sha": parent,
        "action_status": status,
        **(
            {
                "proposal_artifact_snapshot_id": str(
                    action.get("proposal_artifact_snapshot_id", "")
                ).strip()
            }
            if str(action.get("proposal_artifact_snapshot_id", "")).strip()
            else {}
        ),
        **({"recovery": dict(recovery)} if isinstance(recovery, dict) else {}),
        **({"task_context": task_context} if task_context is not None else {}),
    }
    stop[_BUDGET_PREPARATION_CLEANUP_KEY] = cleanup
    atomic_write_json(path, stop, ensure_ascii=True, indent=2)
    return cleanup


def _advance_budget_preparation_cleanup(
    work_dir: Path,
    *,
    request_id: str,
    expected_status: str,
    status: str,
) -> Dict[str, Any]:
    stop = _read_budget_exhausted_stop(work_dir, request_id)
    cleanup = _validate_budget_preparation_cleanup(
        stop.get(_BUDGET_PREPARATION_CLEANUP_KEY)
    )
    current = str(cleanup.get("status", "")).strip()
    if current == status:
        return cleanup
    if current != expected_status:
        raise RuntimeError("Budget preparation cleanup changed during finalization.")
    cleanup["status"] = status
    stop[_BUDGET_PREPARATION_CLEANUP_KEY] = cleanup
    atomic_write_json(
        hitl_stop_request_path(work_dir, request_id),
        stop,
        ensure_ascii=True,
        indent=2,
    )
    return cleanup


def _finalize_budget_exhausted_preparation(
    work_dir: Path,
    *,
    request_id: str,
    selected_sha: str,
) -> None:
    """Reconcile pre-proposal work before acknowledging budget exhaustion."""
    cleanup = _begin_budget_preparation_cleanup(work_dir, request_id=request_id)
    if cleanup is None:
        _restore_selected_checkpoint(work_dir, selected_sha)
        return

    status = str(cleanup["status"])
    recovery = cleanup.get("recovery")
    if status == "prepared":
        if cleanup["action_status"] != "resolved" and isinstance(recovery, dict):
            rollback = HitlStageRollback.from_descriptor(work_dir, recovery)
            CheckpointManager(work_dir).restore_checkpoint(
                rollback.checkpoint_sha,
                clean_untracked_public=True,
            )
            rollback.state_store.restore(rollback.hitl_snapshot)

        # The durable cleanup retains the task even if interrupted after restore.
        if cleanup.get("task_context") is not None:
            HitlRuntimeState(work_dir).bind_task_context(
                HitlRuntimeState.decode_task_context(cleanup["task_context"])
            )

        request_key = HitlRuntimeState(
            work_dir
        ).retire_proposal_preparation_for_budget(
            parent_node_sha=str(cleanup["parent_node_sha"]),
        )
        if request_key:
            HitlManagerInbox(work_dir).discard_resolution_reply(request_key)
        cleanup = _advance_budget_preparation_cleanup(
            work_dir,
            request_id=request_id,
            expected_status="prepared",
            status="restored",
        )
        status = "restored"

    if status == "restored":
        _restore_selected_checkpoint(work_dir, selected_sha)
        prepared_artifacts = str(
            cleanup.get("proposal_artifact_snapshot_id", "")
        ).strip()
        if prepared_artifacts:
            discard_hitl_artifact_snapshot(work_dir, prepared_artifacts)
        if isinstance(recovery, dict):
            ref = str(recovery.get("hitl_snapshot_ref", "")).strip()
            if not ref.startswith("refs/neurico/hitl-rollback/"):
                raise RuntimeError("Budget preparation cleanup has an invalid snapshot ref.")
            HitlGitStateStore(work_dir).discard(ref)
        _advance_budget_preparation_cleanup(
            work_dir,
            request_id=request_id,
            expected_status="restored",
            status="completed",
        )
        return

    if status == "completed":
        _restore_selected_checkpoint(work_dir, selected_sha)
        return
    raise RuntimeError("Budget preparation cleanup has an unknown status.")


def finalize_budget_exhausted_autoresearch(
    work_dir: Path,
    *,
    request_id: str,
) -> BudgetExhaustionFinalizationResult:
    """Leave a budget-ended run at its selected accepted frontier node."""
    work_dir = Path(work_dir).resolve()
    from core.hitl_lock import active_hitl_workspace_run

    owner = active_hitl_workspace_run(work_dir)
    if not owner or owner.get("pid") != os.getpid():
        raise RuntimeError("Budget finalization requires the active workspace lease.")
    _require_budget_exhausted_stop(work_dir, request_id)

    state = HitlRuntimeState(work_dir)
    root_transition = state.initial_root_publication_transition()
    if isinstance(root_transition, dict) and root_transition.get("status") != "completed":
        _commit_initial_root_publication(work_dir, root_transition)

    frontier = HitlFrontierStore(work_dir)
    if not frontier.exists():
        return BudgetExhaustionFinalizationResult(outcome="no_selected_node")

    marker = read_hitl_current_attempt_marker(work_dir)
    if marker:
        history_root = Path(frontier.autoresearch_run()["history_root"]).resolve()
        attempt_dir = _resolve_marked_attempt_dir(history_root, marker)
        transition = state.frontier_decision_transition()
        if (
            isinstance(transition, dict)
            and str(transition.get("attempt_id", "")).strip() == attempt_dir.name
            and str(transition.get("parent_node_sha", "")).strip()
            == attempt_dir.parent.name
        ):
            selected = _finish_persisted_frontier_decision(
                work_dir,
                transition,
                marker=marker,
                attempt_dir=attempt_dir,
            )
        else:
            selected = frontier.state(allow_unselected=True)["selected_frontier_node_sha"]
            if selected is None:
                return BudgetExhaustionFinalizationResult(outcome="no_selected_node")
            rejected_cleanup = state.pending_rejected_whiteboard_cleanup()
            if (
                isinstance(rejected_cleanup, dict)
                and rejected_cleanup.get("status") == "pending"
                and rejected_cleanup.get("attempt_id") == marker
            ):
                _restore_selected_checkpoint(work_dir, selected)
                _recover_rejected_whiteboard_cleanup(
                    work_dir=work_dir,
                    attempt_dir=attempt_dir,
                    attempt_marker=marker,
                    runtime_state=state,
                )
            else:
                _rollback_interrupted_attempt_to_selected_node(
                    work_dir=work_dir,
                    marker=marker,
                    attempt_dir=attempt_dir,
                    history_root=history_root,
                    selected_sha=selected,
                    phase="budget_exhausted",
                    reason=(
                        "The launch exhausted its time budget before this attempt reached "
                        "a recorded frontier decision."
                    ),
                )
    else:
        selected = frontier.state(allow_unselected=True)["selected_frontier_node_sha"]
        if selected is None:
            return BudgetExhaustionFinalizationResult(outcome="no_selected_node")

    _finalize_budget_exhausted_preparation(
        work_dir,
        request_id=request_id,
        selected_sha=selected,
    )

    return BudgetExhaustionFinalizationResult(
        outcome="selected_node_restored",
        restored_checkpoint_sha=selected,
    )


def finalize_previous_budget_exhaustion_if_needed(
    work_dir: Path,
    *,
    current_request_id: str,
) -> Optional[BudgetExhaustionFinalizationResult]:
    """Finish a crashed prior budget finalization before replacing its budget."""
    work_dir = Path(work_dir).resolve()
    try:
        budget = json.loads(hitl_run_budget_path(work_dir).read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return None
    if not isinstance(budget, dict) or budget.get("version") != 2:
        return None
    previous_request_id = str(budget.get("request_id", "")).strip()
    if not previous_request_id or previous_request_id == str(current_request_id).strip():
        return None
    stop_path = hitl_stop_request_path(work_dir, previous_request_id)
    try:
        stop = json.loads(stop_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return None
    if not isinstance(stop, dict) or stop.get("requested_by") != "budget_exhausted":
        return None
    result = finalize_budget_exhausted_autoresearch(
        work_dir,
        request_id=previous_request_id,
    )
    stop_path.unlink(missing_ok=True)
    return result


def _pending_request_provenance_for_recovery(
    pending_request: Any,
    continuation: Any,
    preparation_action: Any,
) -> Dict[str, Any]:
    """Read command provenance, with a bounded fallback for legacy raised ideas."""
    if not isinstance(pending_request, dict):
        return {}
    if "provenance" in pending_request:
        return dict(pending_request.get("provenance") or {})
    if pending_request.get("kind") != "raised_idea":
        return {}
    raised_idea = pending_request.get("raised_idea")
    if not isinstance(raised_idea, dict):
        return {}

    provenance: Dict[str, Any] = _runtime_provenance(raised_idea)
    continuation_provenance = (
        dict(continuation.get("provenance") or {})
        if isinstance(continuation, dict)
        else {}
    )
    proposal_idea_id = str(
        continuation_provenance.get("proposal_idea_id", "")
    ).strip()
    premises = {
        str(value).strip()
        for value in raised_idea.get("premises") or []
        if str(value).strip()
    }
    if proposal_idea_id and proposal_idea_id in premises:
        provenance["proposal_idea_id"] = proposal_idea_id

    if pending_request.get("pipeline_stage") == "resource_finder":
        decision = (
            preparation_action.get("decision")
            if isinstance(preparation_action, dict)
            else None
        )
        continuation_ordinal = str(
            continuation_provenance.get("additional_agent_ordinal", "")
        ).strip()
        action_ordinal = str(
            preparation_action.get("additional_agent_ordinal", "")
            if isinstance(preparation_action, dict)
            else ""
        ).strip()
        if (
            isinstance(decision, dict)
            and decision.get("choice") == "call_additional_agent"
            and decision.get("agent") == "resource_finder"
            and continuation_ordinal
            and continuation_ordinal == action_ordinal
        ):
            provenance["additional_agent_ordinal"] = continuation_ordinal
    return provenance


def recover_interrupted_hitl_attempt_if_needed(work_dir: Path) -> Optional[HitlRecoveryResult]:
    """Recover a leftover HITL AutoResearch attempt before clean-workspace validation."""
    work_dir = Path(work_dir)
    marker = read_hitl_current_attempt_marker(work_dir)
    if not marker:
        return None

    frontier = HitlFrontierStore(work_dir)
    if not frontier.exists():
        raise RuntimeError("Cannot recover HITL AutoResearch without frontier state.")
    run_state = frontier.autoresearch_run()
    runtime_state = HitlRuntimeState(work_dir)
    current_best_sha = frontier.state()["selected_frontier_node_sha"]
    history_root = Path(run_state["history_root"]).resolve()
    attempt_dir = _resolve_marked_attempt_dir(history_root, marker)
    runtime_state = HitlRuntimeState(work_dir)
    rejected_cleanup = runtime_state.pending_rejected_whiteboard_cleanup()
    if (
        isinstance(rejected_cleanup, dict)
        and rejected_cleanup.get("status") == "pending"
        and rejected_cleanup.get("attempt_id") == marker
    ):
        restore_hitl_frontier_node(work_dir, current_best_sha)
        _recover_rejected_whiteboard_cleanup(
            work_dir=work_dir,
            attempt_dir=attempt_dir,
            attempt_marker=marker,
            runtime_state=runtime_state,
        )
        return HitlRecoveryResult(
            marker=marker,
            restored_checkpoint_sha=current_best_sha,
            removed_attempt_dir=attempt_dir,
            attempt_dir_removed=False,
            recovery_classification="rejected_whiteboard_cleanup",
        )
    pending_request = runtime_state.pending_worker_command()
    frontier_transition = runtime_state.frontier_decision_transition()
    if (
        isinstance(frontier_transition, dict)
        and frontier_transition.get("status") != "completed"
        and str(frontier_transition.get("attempt_id", "")).strip() == attempt_dir.name
    ):
        return HitlRecoveryResult(
            marker=marker,
            restored_checkpoint_sha=current_best_sha,
            removed_attempt_dir=attempt_dir,
            attempt_dir_removed=False,
            recovery_classification="frontier_decision_transition",
            frontier_transition=frontier_transition,
        )
    preparation_action = runtime_state.snapshot().get("next_autoresearch_action")
    ranked_round_present = bool(
        isinstance(preparation_action, dict)
        and "proposal_round" in preparation_action
    )
    ranked_round_is_exact = False
    ranked_round_stage: Optional[str] = None
    if ranked_round_present and isinstance(preparation_action, dict):
        raw_round = preparation_action.get("proposal_round")
        if isinstance(raw_round, dict):
            try:
                round_ordinal = int(raw_round.get("round_ordinal"))
                durable_round = runtime_state.proposal_round_snapshot(
                    parent_node_sha=str(
                        preparation_action.get("parent_node_sha", "")
                    ).strip(),
                    preparation_attempt_id=str(
                        preparation_action.get("attempt_id", "")
                    ).strip(),
                    candidate_attempt_id=attempt_dir.name,
                    round_ordinal=round_ordinal,
                )
                whiteboard_is_frozen = HitlGitStateStore(
                    work_dir
                ).hitl_autoresearch_whiteboard_matches_attempt_boundary(marker)
            except (
                HitlRuntimeStateError,
                HitlGitStateError,
                OSError,
                TypeError,
                ValueError,
            ):
                pass
            else:
                prepared_sha = _resolved_proposal_base(preparation_action)
                ranked_round_stage = str(durable_round.get("stage", "")).strip()
                ranked_round_is_exact = bool(
                    preparation_action.get("status") == "resolved"
                    and str(preparation_action.get("parent_node_sha", "")).strip()
                    == current_best_sha
                    and attempt_dir.parent.name == current_best_sha
                    and durable_round == raw_round
                    and whiteboard_is_frozen
                    and prepared_sha
                    and CheckpointManager(work_dir).checkpoint_exists(prepared_sha)
                )
    discussion_present = bool(
        isinstance(preparation_action, dict)
        and "proposal_discussion" in preparation_action
    )
    discussion_is_exact = False
    discussion_phase: Optional[str] = None
    if discussion_present and isinstance(preparation_action, dict):
        raw_session = preparation_action.get("proposal_discussion")
        if isinstance(raw_session, dict) and not ranked_round_present:
            try:
                from core.hitl_proposal_discussion import (
                    ProposalDiscussionRecordStore,
                    permitted_proposal_discussion_record_ids,
                )

                durable_session = runtime_state.proposal_discussion_snapshot(
                    parent_node_sha=str(
                        preparation_action.get("parent_node_sha", "")
                    ).strip(),
                    preparation_attempt_id=str(
                        preparation_action.get("attempt_id", "")
                    ).strip(),
                    candidate_attempt_id=attempt_dir.name,
                )
                discussion_phase = str(durable_session.get("phase", "")).strip()
                record_store = ProposalDiscussionRecordStore(attempt_dir)
                records = record_store.records()
                records_by_id = {
                    str(record.get("record_id", "")).strip(): record
                    for record in records
                }
                record_store.ordered_records(
                    permitted_proposal_discussion_record_ids(durable_session)
                )
                for task_id, task in durable_session["tasks"].items():
                    record = records_by_id.get(task_id)
                    result_record_id = str(
                        task.get("result_record_id") or ""
                    ).strip()
                    pending = task.get("pending_finalization")
                    if result_record_id:
                        if record is None or result_record_id != task_id:
                            raise RuntimeError(
                                "Proposal discussion task result record is missing."
                            )
                        if (
                            record["kind"] == "decision"
                            and record["result"].get("choice")
                            != task.get("choice")
                        ):
                            raise RuntimeError(
                                "Proposal discussion decision does not match durable "
                                "scheduling state."
                            )
                    elif pending is not None:
                        if record is not None and record.get("result") != pending:
                            raise RuntimeError(
                                "Proposal discussion task record conflicts with durable intent."
                            )
                    elif record is not None:
                        raise RuntimeError(
                            "Proposal discussion contains an unreferenced task record."
                        )

                git_state = HitlGitStateStore(work_dir)
                if discussion_phase in {"initial", "opening", "response", "decision"}:
                    whiteboard_sha = str(
                        durable_session.get("whiteboard_boundary_sha", "")
                    ).strip()
                    whiteboard_is_exact = bool(
                        git_state.hitl_autoresearch_whiteboard_history_contains(
                            whiteboard_sha
                        )
                        and git_state.hitl_autoresearch_whiteboard_matches_commit(
                            whiteboard_sha
                        )
                    )
                elif discussion_phase == "final_writing":
                    whiteboard_is_exact = True
                elif discussion_phase == "reopen_pending":
                    handoff = durable_session.get("reopen_handoff")
                    if not isinstance(handoff, dict):
                        raise RuntimeError(
                            "Proposal discussion reopen handoff is missing."
                        )
                    reopen_record = records_by_id.get(
                        str(handoff.get("reopen_record_id", "")).strip()
                    )
                    pending = handoff.get("pending_finalization")
                    if pending is not None:
                        if (
                            reopen_record is not None
                            and reopen_record.get("result") != pending
                        ):
                            raise RuntimeError(
                                "Proposal discussion reopen record conflicts with durable intent."
                            )
                    elif (
                        not isinstance(reopen_record, dict)
                        or reopen_record.get("result", {}).get("proposal_idea_id")
                        != handoff.get("proposal_idea_id")
                        or reopen_record.get("result", {}).get("feedback_ref")
                        != handoff.get("feedback_ref")
                    ):
                        raise RuntimeError(
                            "Proposal discussion reopen record does not match its handoff."
                        )
                    current_whiteboard_sha = (
                        git_state.hitl_autoresearch_whiteboard_history_sha()
                    )
                    whiteboard_is_exact = (
                        git_state.hitl_autoresearch_whiteboard_matches_commit(
                            current_whiteboard_sha
                        )
                    )
                else:
                    whiteboard_is_exact = False
            except (
                HitlRuntimeStateError,
                HitlGitStateError,
                OSError,
                RuntimeError,
                TypeError,
                ValueError,
            ):
                pass
            else:
                prepared_sha = _resolved_proposal_base(preparation_action)
                discussion_is_exact = bool(
                    preparation_action.get("status") == "resolved"
                    and str(preparation_action.get("parent_node_sha", "")).strip()
                    == current_best_sha
                    and attempt_dir.parent.name == current_best_sha
                    and durable_session == raw_session
                    and whiteboard_is_exact
                    and prepared_sha
                    and CheckpointManager(work_dir).checkpoint_exists(prepared_sha)
                )
    from core.hitl_workspace_guard import HitlWorkspaceWriteGuard

    planning_discussion_present = bool(
        isinstance(preparation_action, dict)
        and "planning_discussion" in preparation_action
    )
    planning_discussion_is_exact = False
    planning_read_only_workspace_is_exact = False
    planning_reopen_workspace_is_exact = False
    planning_discussion_phase: Optional[str] = None
    planning_admitted_proposal_id = ""
    if planning_discussion_present and isinstance(preparation_action, dict):
        raw_planning = preparation_action.get("planning_discussion")
        if isinstance(raw_planning, dict):
            try:
                from core.hitl_planning_discussion import (
                    PlanningDiscussionRecordStore,
                    permitted_planning_discussion_record_ids,
                )

                durable_planning = runtime_state.planning_discussion_snapshot(
                    parent_node_sha=str(
                        preparation_action.get("parent_node_sha", "")
                    ).strip(),
                    preparation_attempt_id=str(
                        preparation_action.get("attempt_id", "")
                    ).strip(),
                    candidate_attempt_id=attempt_dir.name,
                )
                planning_discussion_phase = str(
                    durable_planning.get("phase", "")
                ).strip()
                planning_admitted_proposal_id = str(
                    durable_planning.get("admitted_proposal_idea_id", "")
                ).strip()
                planning_store = PlanningDiscussionRecordStore(attempt_dir)
                planning_records = planning_store.records()
                planning_by_id = {
                    str(record.get("record_id", "")).strip(): record
                    for record in planning_records
                }
                planning_store.ordered_records(
                    permitted_planning_discussion_record_ids(durable_planning)
                )
                for task_id, task in durable_planning["tasks"].items():
                    record = planning_by_id.get(task_id)
                    result_record_id = str(
                        task.get("result_record_id") or ""
                    ).strip()
                    pending = task.get("pending_finalization")
                    if result_record_id:
                        if record is None or result_record_id != task_id:
                            raise RuntimeError(
                                "Planning discussion task result record is missing."
                            )
                        if (
                            record["kind"] == "decision"
                            and record["result"].get("choice")
                            != task.get("choice")
                        ):
                            raise RuntimeError(
                                "Planning discussion decision does not match durable "
                                "scheduling state."
                            )
                    elif pending is not None:
                        if record is not None and record.get("result") != pending:
                            raise RuntimeError(
                                "Planning discussion task record conflicts with durable intent."
                            )
                    elif record is not None:
                        raise RuntimeError(
                            "Planning discussion contains an unreferenced task record."
                        )
                git_state = HitlGitStateStore(work_dir)
                if planning_discussion_phase in {
                    "initial",
                    "opening",
                    "response",
                    "decision",
                }:
                    whiteboard_sha = str(
                        durable_planning.get("whiteboard_boundary_sha", "")
                    ).strip()
                    planning_whiteboard_is_exact = bool(
                        git_state.hitl_autoresearch_whiteboard_history_contains(
                            whiteboard_sha
                        )
                        and git_state.hitl_autoresearch_whiteboard_matches_commit(
                            whiteboard_sha
                        )
                    )
                    planning_read_only_workspace_is_exact = bool(
                        str(
                            durable_planning.get("workspace_fingerprint", "")
                        ).strip()
                        == HitlWorkspaceWriteGuard.public_fingerprint(
                            work_dir,
                            scope=durable_planning.get(
                                "workspace_fingerprint_scope"
                            ),
                        )
                    )
                elif planning_discussion_phase == "final_writing":
                    planning_whiteboard_is_exact = True
                elif planning_discussion_phase == "reopen_pending":
                    handoff = durable_planning.get("reopen_handoff")
                    if not isinstance(handoff, dict):
                        raise RuntimeError(
                            "Planning discussion reopen handoff is missing."
                        )
                    reopen_record = planning_by_id.get(
                        str(handoff.get("reopen_record_id", "")).strip()
                    )
                    pending = handoff.get("pending_finalization")
                    if pending is not None:
                        if (
                            reopen_record is not None
                            and reopen_record.get("result") != pending
                        ):
                            raise RuntimeError(
                                "Planning discussion reopen record conflicts with durable intent."
                            )
                    elif (
                        not isinstance(reopen_record, dict)
                        or reopen_record.get("result", {}).get("feedback_ref")
                        != handoff.get("feedback_ref")
                    ):
                        raise RuntimeError(
                            "Planning discussion reopen record does not match its handoff."
                        )
                    reopen_boundary = (
                        runtime_state.planning_discussion_reopen_recovery_snapshot(
                            parent_node_sha=str(
                                preparation_action.get("parent_node_sha", "")
                            ).strip(),
                            preparation_attempt_id=str(
                                preparation_action.get("attempt_id", "")
                            ).strip(),
                            candidate_attempt_id=attempt_dir.name,
                        )
                    )
                    if reopen_boundary.get("handoff") != handoff:
                        raise RuntimeError(
                            "Planning discussion reopen handoff changed during recovery."
                        )
                    planning_reopen_workspace_is_exact = (
                        HitlWorkspaceWriteGuard.public_fingerprint(
                            work_dir,
                            scope=handoff.get("workspace_fingerprint_scope"),
                        )
                        == handoff["workspace_fingerprint"]
                    )
                    feedback_record = reopen_boundary.get("feedback_record")
                    feedback_ref = str(handoff.get("feedback_ref", "")).strip()
                    logged_feedback = [
                        record
                        for record in HitlIdeaLog(work_dir).records()
                        if record.get("idea_id") == feedback_ref
                    ]
                    if len(logged_feedback) != 1 or HitlIdeaLog.logical_payload(
                        logged_feedback[0]
                    ) != HitlIdeaLog.logical_payload(feedback_record):
                        raise RuntimeError(
                            "Planning discussion reopen feedback idea is missing or "
                            "inconsistent."
                        )
                    current_whiteboard_sha = (
                        git_state.hitl_autoresearch_whiteboard_history_sha()
                    )
                    planning_whiteboard_is_exact = (
                        git_state.hitl_autoresearch_whiteboard_matches_commit(
                            current_whiteboard_sha
                        )
                    )
                else:
                    planning_whiteboard_is_exact = False
            except (
                HitlRuntimeStateError,
                HitlGitStateError,
                OSError,
                RuntimeError,
                TypeError,
                ValueError,
            ):
                pass
            else:
                prepared_sha = _resolved_proposal_base(preparation_action)
                planning_discussion_is_exact = bool(
                    preparation_action.get("status") == "resolved"
                    and str(preparation_action.get("parent_node_sha", "")).strip()
                    == current_best_sha
                    and attempt_dir.parent.name == current_best_sha
                    and durable_planning == raw_planning
                    and planning_whiteboard_is_exact
                    and prepared_sha
                    and CheckpointManager(work_dir).checkpoint_exists(prepared_sha)
                )
    stage_planning_attachment = runtime_state.stage_planning_discussion_attachment()
    stage_planning_present = stage_planning_attachment is not None
    stage_planning_is_exact = False
    stage_planning_phase: Optional[str] = None
    stage_planning_approved_plan_handoff = False
    if stage_planning_present and isinstance(preparation_action, dict):
        try:
            if (
                ranked_round_present
                or discussion_present
                or planning_discussion_present
            ):
                raise RuntimeError(
                    "Stage and candidate coordination cannot own one attempt together."
                )
            recovery = preparation_action.get("recovery")
            if (
                not isinstance(recovery, dict)
                or recovery.get("stage") != "additional_agent"
            ):
                raise RuntimeError(
                    "Stage planning meeting has no additional-agent recovery boundary."
                )
            HitlStageRollback.from_descriptor(work_dir, recovery)
            expected_provenance = {
                "parent_node_id": str(
                    preparation_action.get("parent_node_sha", "")
                ).strip(),
                "attempt_id": str(preparation_action.get("attempt_id", "")).strip(),
                "additional_agent_ordinal": str(
                    preparation_action.get("additional_agent_ordinal", "")
                ).strip(),
            }
            expected_owner = {
                "kind": "additional_agent",
                "pipeline_stage": "resource_finder",
                "rollback_ref": str(recovery.get("hitl_snapshot_ref", "")).strip(),
                "parent_node_id": expected_provenance["parent_node_id"],
                "attempt_id": expected_provenance["attempt_id"],
                "additional_agent_ordinal": int(
                    preparation_action.get("additional_agent_ordinal", 0)
                ),
            }
            if stage_planning_attachment.get("owner") != expected_owner:
                raise RuntimeError(
                    "Stage planning meeting belongs to another additional-agent invocation."
                )
            decision = preparation_action.get("decision")
            if (
                preparation_action.get("kind") != "prepare_proposal"
                or not isinstance(decision, dict)
                or decision.get("choice") != "call_additional_agent"
                or decision.get("agent") != "resource_finder"
            ):
                raise RuntimeError(
                    "Stage planning meeting has no owning resource-finder decision."
                )
            session = runtime_state.stage_planning_discussion_snapshot(
                owner=expected_owner
            )
            stage_planning_phase = str(session.get("phase", "")).strip()
            continuation = runtime_state.worker_continuation()
            continuation_provenance = (
                dict(continuation.get("provenance") or {})
                if isinstance(continuation, dict)
                else {}
            )
            request_provenance = (
                dict(pending_request.get("provenance") or {})
                if isinstance(pending_request, dict)
                else {}
            )

            def terminal_request_precedes(boundary_started_at: Any) -> bool:
                if pending_request is None:
                    return True
                if (
                    not isinstance(pending_request, dict)
                    or worker_command_requires_resume(pending_request)
                ):
                    return False
                created_at = str(pending_request.get("created_at", "")).strip()
                started_at = str(boundary_started_at or "").strip()
                return bool(
                    pending_request.get("status") in {"resolved", "cancelled"}
                    and created_at
                    and started_at
                    and created_at < started_at
                )

            matching_plan_continuation = bool(
                isinstance(continuation, dict)
                and continuation.get("pipeline_stage") == "resource_finder"
                and continuation.get("hitl_stage") == "plan"
                and continuation.get("actor") == "resource_finder"
                and continuation_provenance == expected_provenance
                and str(continuation.get("prompt_block", "")).strip()
            )
            matching_pending_request = bool(
                isinstance(pending_request, dict)
                and pending_request.get("pipeline_stage") == "resource_finder"
                and pending_request.get("kind") in {"phase_finish", "raised_idea"}
                and request_provenance == expected_provenance
                and worker_command_requires_resume(pending_request)
            )
            matching_post_plan_continuation = bool(
                isinstance(continuation, dict)
                and continuation.get("pipeline_stage") == "resource_finder"
                and continuation.get("hitl_stage") in {"execution", "review"}
                and continuation.get("actor") == "resource_finder"
                and continuation_provenance == expected_provenance
                and str(continuation.get("prompt_block", "")).strip()
            )
            matching_post_plan_pending_request = bool(
                matching_post_plan_continuation
                and isinstance(pending_request, dict)
                and pending_request.get("pipeline_stage") == "resource_finder"
                and pending_request.get("kind") in {"phase_finish", "raised_idea"}
                and request_provenance == expected_provenance
                and str(pending_request.get("request_key", "")).strip()
                and worker_command_requires_resume(pending_request)
                and (
                    pending_request.get("status") == "resolved"
                    or pending_request.get("hitl_stage")
                    == continuation.get("hitl_stage")
                )
            )
            response = (
                pending_request.get("response")
                if isinstance(pending_request, dict)
                else None
            )
            matching_approved_post_plan_request = bool(
                isinstance(pending_request, dict)
                and pending_request.get("pipeline_stage") == "resource_finder"
                and pending_request.get("kind") == "phase_finish"
                and pending_request.get("hitl_stage") in {"execution", "review"}
                and pending_request.get("status") == "resolved"
                and request_provenance == expected_provenance
                and isinstance(response, dict)
                and response.get("status") == "approved"
                and str(pending_request.get("workspace_fingerprint", "")).strip()
                == HitlWorkspaceWriteGuard.public_fingerprint(
                    work_dir,
                    scope=pending_request.get("workspace_fingerprint_scope"),
                )
            )
            stage_planning_approved_plan_handoff = bool(
                isinstance(pending_request, dict)
                and pending_request.get("pipeline_stage") == "resource_finder"
                and pending_request.get("kind") == "phase_finish"
                and pending_request.get("hitl_stage") == "plan"
                and pending_request.get("status") == "resolved"
                and isinstance(response, dict)
                and response.get("status") == "approved"
                and not bool(response.get("final"))
                and isinstance(continuation, dict)
                and continuation.get("pipeline_stage") == "resource_finder"
                and continuation.get("hitl_stage") == "execution"
                and continuation.get("actor") == "resource_finder"
                and request_provenance == expected_provenance
                and continuation_provenance == expected_provenance
                and str(continuation.get("prompt_block", "")).strip()
            )
            if stage_planning_phase in {
                "initial",
                "opening",
                "response",
                "decision",
            }:
                stage_planning_is_exact = bool(
                    terminal_request_precedes(
                        preparation_action.get("created_at")
                    )
                    and str(session.get("workspace_fingerprint", "")).strip()
                    == HitlWorkspaceWriteGuard.public_fingerprint(
                        work_dir,
                        scope=session.get("workspace_fingerprint_scope"),
                    )
                )
            elif stage_planning_phase == "reopen_pending":
                reopen = runtime_state.bind_stage_planning_discussion(
                    owner=expected_owner
                ).reopen_recovery_snapshot()
                handoff = reopen.get("handoff")
                stage_planning_is_exact = bool(
                    isinstance(handoff, dict)
                    and str(handoff.get("workspace_fingerprint", "")).strip()
                    == HitlWorkspaceWriteGuard.public_fingerprint(
                        work_dir,
                        scope=handoff.get("workspace_fingerprint_scope"),
                    )
                )
            elif stage_planning_phase == "final_writing":
                if stage_planning_approved_plan_handoff:
                    stage_planning_is_exact = True
                elif matching_plan_continuation:
                    stage_planning_is_exact = bool(
                        pending_request is None
                        or matching_pending_request
                        or terminal_request_precedes(
                            continuation.get("started_at")
                        )
                    )
                elif matching_post_plan_pending_request:
                    stage_planning_is_exact = True
                elif matching_approved_post_plan_request:
                    stage_planning_is_exact = True
                elif continuation is None:
                    stage_planning_is_exact = bool(
                        terminal_request_precedes(
                            preparation_action.get("created_at")
                        )
                        and str(session.get("workspace_fingerprint", "")).strip()
                        == HitlWorkspaceWriteGuard.public_fingerprint(
                            work_dir,
                            scope=session.get("workspace_fingerprint_scope"),
                        )
                    )
        except (
            HitlRuntimeStateError,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
        ):
            stage_planning_is_exact = False
    coordination_present = bool(
        ranked_round_present or discussion_present or planning_discussion_present
    )
    approved_single_proposal_handoff_is_exact = False
    if (
        not coordination_present
        and isinstance(preparation_action, dict)
        and preparation_action.get("kind") == "prepare_proposal"
        and preparation_action.get("status") == "resolved"
        and preparation_action.get(PENDING_PLANNING_POLICY_FIELD) is not None
        and isinstance(pending_request, dict)
        and pending_request.get("kind") == "proposal"
        and pending_request.get("status") == "resolved"
        and isinstance(pending_request.get("response"), dict)
        and pending_request["response"].get("status") == "approved"
    ):
        proposal_id = str(pending_request.get("proposal_idea_id", "")).strip()
        try:
            runtime_state.approved_proposal_handoff_for_planning_snapshot(
                parent_node_sha=current_best_sha,
                preparation_attempt_id=str(preparation_action.get("attempt_id", "")).strip(),
                candidate_attempt_id=attempt_dir.name,
                admitted_proposal_idea_id=proposal_id,
            )
            proposals = [
                record for record in HitlIdeaLog(work_dir).records()
                if record.get("idea_id") == proposal_id
            ]
            prepared_sha = _resolved_proposal_base(preparation_action)
            approved_single_proposal_handoff_is_exact = bool(
                len(proposals) == 1
                and proposals[0].get("idea_type") == "proposal"
                and proposals[0].get("parent_node_id") == current_best_sha
                and proposals[0].get("attempt_id") == attempt_dir.name
                and str(proposals[0].get("proposal", "")).strip()
                and prepared_sha
                and CheckpointManager(work_dir).checkpoint_exists(prepared_sha)
            )
        except (HitlRuntimeStateError, OSError, RuntimeError, ValueError):
            pass
    ordinary_worker_recovery_allowed = bool(
        (not ranked_round_present or (ranked_round_is_exact and ranked_round_stage == "selected"))
        and (
            not discussion_present
            or (discussion_is_exact and discussion_phase == "final_writing")
        )
        and (
            not planning_discussion_present
            or (
                planning_discussion_is_exact
                and planning_discussion_phase == "final_writing"
            )
        )
        and (
            not stage_planning_present
            or (
                stage_planning_is_exact
                and stage_planning_phase == "final_writing"
            )
        )
    )
    preparation_metadata_is_exact = (
        isinstance(preparation_action, dict)
        and preparation_action.get("kind") == "prepare_proposal"
        and preparation_action.get("status")
        in {"pending", "decision_recorded", "resolved", "cancelled"}
        and str(preparation_action.get("parent_node_sha", "")).strip()
        == current_best_sha
        and (
            (not ranked_round_present or ranked_round_is_exact)
            and (not discussion_present or discussion_is_exact)
            and (
                not planning_discussion_present or planning_discussion_is_exact
            )
            and (
                coordination_present
                or str(preparation_action.get("attempt_id", "")).strip()
                == attempt_dir.name
                or approved_single_proposal_handoff_is_exact
            )
        )
        and isinstance(preparation_action.get("additional_agent_ordinal"), int)
        and int(preparation_action["additional_agent_ordinal"]) >= 1
        and bool(str(preparation_action.get("workspace_fingerprint", "")).strip())
        and HitlGitStateStore(work_dir).has_autoresearch_hitl_attempt_boundary(marker)
        and HitlGitStateStore(
            work_dir
        ).has_hitl_autoresearch_whiteboard_attempt_boundary(marker)
    )
    continuation = runtime_state.worker_continuation()
    continuation_provenance = (
        dict(continuation.get("provenance") or {})
        if isinstance(continuation, dict)
        else {}
    )
    pending_provenance = _pending_request_provenance_for_recovery(
        pending_request,
        continuation,
        preparation_action,
    )
    dynamic_agent_request = (
        isinstance(pending_request, dict)
        and pending_request.get("pipeline_stage") == "resource_finder"
        and (stage_planning_present or not coordination_present)
    )
    dynamic_agent_matches_attempt = (
        dynamic_agent_request
        and str(pending_provenance.get("attempt_id", "")).strip() == attempt_dir.name
        and str(pending_provenance.get("parent_node_id", "")).strip()
        == current_best_sha
        and str(pending_provenance.get("additional_agent_ordinal", "")).strip()
        == str(
            preparation_action.get("additional_agent_ordinal", "")
            if isinstance(preparation_action, dict)
            else ""
        ).strip()
    )
    preparation_decision = (
        preparation_action.get("decision")
        if isinstance(preparation_action, dict)
        else None
    )
    preparation_calls_resource_finder = bool(
        preparation_metadata_is_exact
        and preparation_action.get("status") in {"decision_recorded", "resolved"}
        and isinstance(preparation_decision, dict)
        and preparation_decision.get("choice") == "call_additional_agent"
        and preparation_decision.get("agent") == "resource_finder"
    )
    preparation_recovery = (
        preparation_action.get("recovery")
        if isinstance(preparation_action, dict)
        else None
    )
    preparation_recovery_is_exact = False
    if (
        preparation_metadata_is_exact
        and isinstance(preparation_recovery, dict)
        and preparation_recovery.get("stage") == "proposal_preparation"
    ):
        try:
            HitlStageRollback.from_descriptor(work_dir, preparation_recovery)
        except (RuntimeError, ValueError):
            pass
        else:
            preparation_recovery_is_exact = True
    observed_preparation_fingerprint = ""
    if preparation_metadata_is_exact:
        try:
            observed_preparation_fingerprint = HitlWorkspaceWriteGuard.public_fingerprint(
                work_dir,
                scope=preparation_action.get("workspace_fingerprint_scope"),
            )
        except (RuntimeError, ValueError):
            if not preparation_recovery_is_exact:
                raise
    preparation_workspace_is_exact = bool(
        preparation_metadata_is_exact
        and str(preparation_action.get("workspace_fingerprint", "")).strip()
        == observed_preparation_fingerprint
    )
    resumable_agent_request = bool(
        preparation_calls_resource_finder
        and dynamic_agent_matches_attempt
        and worker_command_requires_resume(pending_request)
        and isinstance(continuation, dict)
        and pending_provenance == continuation_provenance
        and (not stage_planning_present or stage_planning_is_exact)
    )
    pending_response = (
        pending_request.get("response") if isinstance(pending_request, dict) else None
    )
    planning_approved_plan_handoff = bool(
        planning_discussion_is_exact
        and planning_discussion_phase == "final_writing"
        and isinstance(pending_request, dict)
        and pending_request.get("kind") == "phase_finish"
        and pending_request.get("pipeline_stage") == "experiment_runner"
        and pending_request.get("hitl_stage") == "plan"
        and pending_request.get("status") == "resolved"
        and isinstance(pending_response, dict)
        and pending_response.get("status") == "approved"
        and isinstance(continuation, dict)
        and continuation.get("pipeline_stage") == "experiment_runner"
        and continuation.get("hitl_stage") == "execution"
        and continuation.get("actor") == "comment_handler"
        and continuation_provenance == pending_provenance
        and str(continuation_provenance.get("proposal_idea_id", "")).strip()
        == planning_admitted_proposal_id
        and str(continuation.get("prompt_block", "")).strip()
    )
    planning_worker_recovery_is_exact = bool(
        not planning_discussion_present
        or (
            isinstance(pending_request, dict)
            and pending_request.get("pipeline_stage") == "experiment_runner"
            and pending_request.get("kind") in {"phase_finish", "raised_idea"}
            and isinstance(continuation, dict)
            and continuation.get("pipeline_stage") == "experiment_runner"
            and continuation.get("actor") == "comment_handler"
            and str(continuation_provenance.get("proposal_idea_id", "")).strip()
            == planning_admitted_proposal_id
        )
    )
    approved_agent_workspace_is_exact = bool(
        preparation_calls_resource_finder
        and preparation_action.get("status") in {"decision_recorded", "resolved"}
        and (
            preparation_action.get("status") == "decision_recorded"
            or dict(preparation_action.get("result") or {}).get("choice")
            == "call_additional_agent"
        )
        and dynamic_agent_matches_attempt
        and pending_request.get("kind") == "phase_finish"
        and pending_request.get("hitl_stage") in {"execution", "review"}
        and pending_request.get("status") == "resolved"
        and isinstance(pending_response, dict)
        and pending_response.get("status") == "approved"
        and str(pending_request.get("workspace_fingerprint", "")).strip()
        == HitlWorkspaceWriteGuard.public_fingerprint(
            work_dir,
            scope=pending_request.get("workspace_fingerprint_scope"),
        )
    )
    if stage_planning_present:
        preparation_is_exact = bool(
            preparation_metadata_is_exact and stage_planning_is_exact
        )
    elif planning_discussion_present and planning_discussion_phase in {
        "final_writing", "reopen_pending"
    }:
        # Preparation's rollback descriptor is retired before planning starts.
        # Recover only through the boundary owned by the current planning phase.
        planning_transition_is_exact = False
        if preparation_metadata_is_exact:
            if planning_discussion_phase == "reopen_pending":
                planning_transition_is_exact = planning_reopen_workspace_is_exact
            else:
                upstream_approval_is_exact = bool(
                    isinstance(pending_request, dict)
                    and pending_request.get("kind") == "proposal"
                    and pending_request.get("pipeline_stage") == "experiment_runner"
                    and pending_request.get("status") == "resolved"
                    and pending_request.get("proposal_idea_id")
                    == planning_admitted_proposal_id
                    and isinstance(pending_response, dict)
                    and pending_response.get("status") == "approved"
                    and str(pending_request.get("candidate_attempt_id", "")).strip()
                    in {"", attempt_dir.name}
                    and (
                        not ranked_round_present
                        or pending_request.get("manager_selection_decision_idea_id")
                        == durable_round["selection"].get("decision_idea_id")
                    )
                )
                # A failed held-request recovery must never fall through to a
                # fresh plan owner, even if the workspace happens to match.
                if pending_request is None or upstream_approval_is_exact:
                    if continuation is None:
                        planning_transition_is_exact = (
                            HitlWorkspaceWriteGuard.public_fingerprint(
                                work_dir,
                                scope=durable_planning.get("workspace_fingerprint_scope"),
                            )
                            == durable_planning["workspace_fingerprint"]
                        )
                    else:
                        planning_transition_is_exact = bool(
                            continuation.get("pipeline_stage") == "experiment_runner"
                            and continuation.get("hitl_stage") == "plan"
                            and continuation.get("actor") == "comment_handler"
                            and continuation_provenance.get("parent_node_id")
                            == current_best_sha
                            and continuation_provenance.get("attempt_id") == attempt_dir.name
                            and continuation_provenance.get("proposal_idea_id")
                            == planning_admitted_proposal_id
                        )
        preparation_is_exact = bool(
            preparation_metadata_is_exact and planning_transition_is_exact
        )
    elif approved_single_proposal_handoff_is_exact:
        preparation_is_exact = bool(
            preparation_metadata_is_exact and preparation_workspace_is_exact
        )
    elif coordination_present:
        preparation_is_exact = bool(
            preparation_metadata_is_exact
            and (
                preparation_workspace_is_exact
                or (
                    planning_discussion_is_exact
                    and planning_discussion_phase
                    in {"initial", "opening", "response", "decision"}
                    and planning_read_only_workspace_is_exact
                )
            )
        )
    else:
        preparation_is_exact = bool(
            preparation_metadata_is_exact
            and (
                preparation_workspace_is_exact
                or preparation_recovery_is_exact
                or (
                    preparation_action.get("status") in {"decision_recorded", "resolved"}
                    and (resumable_agent_request or approved_agent_workspace_is_exact)
                )
            )
        )
    if (
        ordinary_worker_recovery_allowed
        and (
            worker_command_requires_resume(pending_request)
            or planning_approved_plan_handoff
            or stage_planning_approved_plan_handoff
        )
        and isinstance(continuation, dict)
        and planning_worker_recovery_is_exact
        and continuation_provenance == pending_provenance
        and str(continuation_provenance.get("attempt_id", "")).strip() == attempt_dir.name
        and str(continuation_provenance.get("parent_node_id", "")).strip()
        == current_best_sha
        and (
            not dynamic_agent_request
            or resumable_agent_request
            or stage_planning_approved_plan_handoff
        )
        and (
            not (discussion_present or planning_discussion_present)
            or str(continuation.get("hitl_stage", "")).strip()
            in {"plan", "execution", "review"}
            or preparation_workspace_is_exact
        )
    ):
        return HitlRecoveryResult(
            marker=marker,
            restored_checkpoint_sha=current_best_sha,
            removed_attempt_dir=attempt_dir,
            attempt_dir_removed=False,
            recovery_classification="pending_worker_request",
            pending_worker_request=pending_request,
        )
    if preparation_is_exact and (
        not dynamic_agent_request or approved_agent_workspace_is_exact
    ):
        return HitlRecoveryResult(
            marker=marker,
            restored_checkpoint_sha=current_best_sha,
            removed_attempt_dir=attempt_dir,
            attempt_dir_removed=False,
            recovery_classification="proposal_preparation_transition",
            preparation_action=preparation_action,
        )
    prepared_restore_sha = _resolved_proposal_base(preparation_action)
    if prepared_restore_sha and not CheckpointManager(work_dir).checkpoint_exists(
        prepared_restore_sha
    ):
        raise RuntimeError(
            "Interrupted candidate references a missing prepared workspace checkpoint."
        )
    return _rollback_interrupted_attempt_to_selected_node(
        work_dir=work_dir,
        marker=marker,
        attempt_dir=attempt_dir,
        history_root=history_root,
        selected_sha=current_best_sha,
        phase="interrupted_recovery",
        reason=(
            "Runtime recovered an interrupted HITL attempt before it reached a "
            "frontier decision."
        ),
        restore_sha=prepared_restore_sha or None,
    )


def recover_interrupted_hitl_autoresearch_attempt(
    work_dir: Path,
) -> Optional[HitlRecoveryResult]:
    """Public HITL entry point for interrupted-attempt recovery."""
    return recover_interrupted_hitl_attempt_if_needed(work_dir)


def _classify_hitl_attempt_recovery(
    work_dir: Path,
    attempt_dir: Path,
) -> Tuple[str, List[Path]]:
    """Classify whether an interrupted HITL attempt has enough snapshots to recover."""
    attempt_dir = Path(attempt_dir)
    missing: List[Path] = []
    if not attempt_dir.is_dir():
        return "missing_attempt_dir", [attempt_dir]

    marker = read_hitl_current_attempt_marker(work_dir)
    state_store = HitlGitStateStore(work_dir)
    if not state_store.has_autoresearch_hitl_attempt_boundary(marker):
        return "missing_git_rollback_boundary", [
            Path(f"refs/neurico/autoresearch-hitl-rollback/{marker}")
        ]
    if not state_store.has_hitl_autoresearch_whiteboard_attempt_boundary(marker):
        return "missing_whiteboard_rollback_boundary", [
            Path("refs/neurico/hitl-autoresearch-whiteboard")
        ]
    return "complete", missing


def _resolve_marked_attempt_dir(history_root: Path, marker: str) -> Path:
    marker = marker.strip()
    parts = marker.split("/")
    if len(parts) != 2:
        raise RuntimeError(
            "Invalid AutoResearch current-attempt marker; expected <parent>/attempt_N."
        )
    parent_component, attempt_component = parts
    if (
        not parent_component
        or parent_component in {".", ".."}
        or not re.fullmatch(r"[A-Za-z0-9_.-]+", parent_component)
        or not re.fullmatch(r"attempt_\d+", attempt_component)
    ):
        raise RuntimeError("Invalid AutoResearch current-attempt marker; unsafe path component.")
    attempt_dir = (Path(history_root) / parent_component / attempt_component).resolve()
    try:
        attempt_dir.relative_to(Path(history_root).resolve())
    except ValueError as exc:
        raise RuntimeError(
            "Invalid AutoResearch current-attempt marker; resolved path escapes history root."
        ) from exc
    if not attempt_dir.is_dir():
        raise RuntimeError(f"Marked AutoResearch attempt directory is missing: {attempt_dir}")
    return attempt_dir


def _snapshot_hitl_state_before(work_dir: Path, attempt_dir: Path) -> None:
    HitlGitStateStore(work_dir).begin_autoresearch_hitl_attempt(
        _attempt_marker_for_dir(attempt_dir)
    )


def _begin_hitl_autoresearch_attempt_state(work_dir: Path, attempt_dir: Path) -> str:
    """Create both rollback boundaries before marking an attempt active."""
    marker = _attempt_marker_for_dir(attempt_dir)
    snapshot_created = False
    try:
        _snapshot_hitl_state_before(work_dir, attempt_dir)
        snapshot_created = True
        write_hitl_current_attempt_marker(work_dir, marker)
        return marker
    except Exception:
        if snapshot_created:
            _remove_hitl_state_snapshot(work_dir, attempt_dir)
        raise


def _restore_hitl_state_snapshot(work_dir: Path, attempt_dir: Path) -> None:
    HitlGitStateStore(work_dir).restore_autoresearch_hitl_attempt(
        _attempt_marker_for_dir(attempt_dir)
    )


def _remove_hitl_state_snapshot(work_dir: Path, attempt_dir: Path) -> None:
    HitlGitStateStore(work_dir).discard_autoresearch_hitl_attempt(
        _attempt_marker_for_dir(attempt_dir)
    )


def _rollback_failed_hitl_whiteboard_attempt(work_dir: Path, attempt_id: str) -> None:
    """Remove whiteboard mutations from a failed, never-valid attempt.

    A manager-rejected scored candidate is valid research work and keeps its
    whiteboard learning. Only failed or interrupted HITL attempts use this
    transaction rollback.
    """
    HitlGitStateStore(work_dir).rollback_hitl_autoresearch_whiteboard_attempt(attempt_id)


def _recover_rejected_whiteboard_cleanup(
    *,
    work_dir: Path,
    attempt_dir: Path,
    attempt_marker: str,
    runtime_state: Any,
) -> None:
    """Finish only the whiteboard reconciliation for a rejected candidate."""
    whiteboard = HitlAutoResearchWhiteboard(work_dir).load()
    reverted = whiteboard.revert_attempt(attempt_marker)
    if reverted:
        whiteboard.save()
    _remove_hitl_state_snapshot(work_dir, attempt_dir)
    runtime_state.complete_rejected_whiteboard_cleanup(attempt_marker)
    clear_hitl_current_attempt_marker(work_dir)


def _attempt_marker_for_dir(attempt_dir: Path) -> str:
    attempt_dir = Path(attempt_dir)
    return f"{attempt_dir.parent.name}/{attempt_dir.name}"


def _active_proposal_preparation(
    action: Any,
    *,
    parent_sha: Optional[str],
) -> bool:
    """Return whether runtime owns a preparation transition for this parent."""
    if (
        not isinstance(action, dict)
        or action.get("kind") != "prepare_proposal"
        or action.get("status")
        not in {"pending", "decision_recorded", "resolved", "cancelled"}
    ):
        return False
    action_parent = str(action.get("parent_node_sha", "")).strip()
    if parent_sha is not None and action_parent != str(parent_sha).strip():
        raise RuntimeError(
            "Persisted proposal preparation belongs to another frontier node."
        )
    return bool(action_parent)


def _resolved_proposal_base(action: Any) -> str:
    """Read a completed preparation's public workspace checkpoint, if any."""
    if not isinstance(action, dict) or action.get("status") != "resolved":
        return ""
    result = action.get("result")
    if not isinstance(result, dict) or result.get("choice") != "proceed":
        return ""
    return str(result.get("proposal_base_sha", "")).strip()


def continue_hitl_autoresearch(
    *,
    idea: Dict[str, Any],
    idea_id: str,
    work_dir: Path,
    templates_dir: Path,
    provider: str,
    full_permissions: bool,
    scorer_timeout: Optional[int],
    iterations: int,
    autoresearch_history_dir: Optional[Path],
    proposer_timeout: Optional[int],
    comment_timeout: Optional[int],
    resource_finder_timeout: Optional[int] = None,
    manager: Optional[Any] = None,
    channel: Optional[Any] = None,
    manager_config: Optional[Dict[str, Any]] = None,
    recovered_attempt: Optional[HitlRecoveryResult] = None,
    hitl_mode: HitlMode | str = HitlMode.FULL,
    proposal_mode_config: Optional[ProposalModeConfig] = None,
    planning_mode_config: Optional[PlanningModeConfig] = None,
) -> Dict[str, Any]:
    """Continue only from the runtime-selected HITL frontier node."""
    print()
    print("=" * 80)
    print("🔁 CONTINUE HITL AUTORESEARCH")
    print("=" * 80)
    print()

    work_dir = Path(work_dir)
    from core.hitl_runtime_state import HitlRuntimeState

    runtime_state = HitlRuntimeState(work_dir)
    task_context = runtime_state.task_context() or idea
    recovery = recovered_attempt or recover_interrupted_hitl_attempt_if_needed(work_dir)
    task_context = runtime_state.bind_task_context(task_context)
    selected_hitl_mode = _adopt_run_hitl_mode(work_dir, hitl_mode)
    selected_proposal_mode = normalize_proposal_mode_config(proposal_mode_config)
    selected_planning_mode = normalize_planning_mode_config(planning_mode_config)
    pending_worker_request = bool(
        recovery and recovery.recovery_classification == "pending_worker_request"
    )
    pending_frontier_transition = bool(
        recovery and recovery.recovery_classification == "frontier_decision_transition"
    )
    pending_proposal_preparation = bool(
        recovery
        and recovery.recovery_classification == "proposal_preparation_transition"
    )
    frontier = HitlFrontierStore(work_dir)
    if not frontier.exists():
        raise RuntimeError("Cannot continue HITL AutoResearch without initialized frontier state.")
    selected_sha = frontier.state(allow_unselected=True)["selected_frontier_node_sha"]
    checkpoints = CheckpointManager(work_dir)
    if selected_sha and not checkpoints.checkpoint_exists(selected_sha):
        raise RuntimeError("The selected HITL frontier node is not a workspace checkpoint.")

    run_state = frontier.autoresearch_run()
    history_root = Path(run_state["history_root"])
    history_source = "hitl frontier state"
    lineage_source_sha = run_state["lineage_source_sha"]
    previous_last_iteration = run_state["last_iteration"]
    next_action = runtime_state.snapshot().get("next_autoresearch_action")
    preparation_active = _active_proposal_preparation(
        next_action,
        parent_sha=selected_sha,
    )
    frontier_boundary_pending = (
        isinstance(next_action, dict)
        and next_action.get("kind") in {"prune_frontier", "select_frontier"}
        and next_action.get("status") in {"pending", "decision_recorded", "cancelled"}
    )
    if selected_sha is None and not frontier_boundary_pending:
        raise RuntimeError("HITL frontier has no selected node outside a frontier boundary.")
    if (
        not pending_worker_request
        and not pending_frontier_transition
        and not pending_proposal_preparation
        and selected_sha
    ):
        prepared_sha = _resolved_proposal_base(next_action) if preparation_active else ""
        if prepared_sha:
            if not checkpoints.checkpoint_exists(prepared_sha):
                raise RuntimeError(
                    "Resolved proposal preparation references a missing workspace checkpoint."
                )
            if checkpoints.current_sha() != prepared_sha:
                _restore_prepared_checkpoint(
                    work_dir,
                    parent_sha=selected_sha,
                    prepared_sha=prepared_sha,
                )
        elif not preparation_active and checkpoints.current_sha() != selected_sha:
            _restore_selected_checkpoint(work_dir, selected_sha)
        current_sha = selected_sha
    else:
        current_sha = selected_sha or checkpoints.current_sha()

    runtime_state.bind_task_context(task_context)
    if iterations == 0 and (
        pending_worker_request
        or pending_frontier_transition
        or pending_proposal_preparation
        or preparation_active
    ):
        raise RuntimeError(
            "Cannot finish HITL AutoResearch with iterations=0 while runtime recovery is pending. "
            "Resume recovery first or explicitly roll back the interrupted attempt."
        )
    if iterations == 0:
        return {
            "success": True,
            "mode": "continue_hitl_autoresearch",
            "work_dir": str(work_dir),
            "autoresearch": {
                "success": True,
                "initial_sha": lineage_source_sha,
                "current_best_sha": current_sha,
                "iterations": [],
            },
        }

    history = AttemptHistoryManager(history_root, idea_id)
    existing_attempts = history.list_attempts(current_sha)
    print(f"   Work dir: {work_dir}")
    print(f"   Selected frontier node: {selected_sha}")
    print(f"   History root: {history_root}")
    print(f"   History source: {history_source}")
    print(f"   Existing attempts for this node: {len(existing_attempts)}")
    print(f"   Iterations: {iterations}")
    print()

    result = run_hitl_autoresearch_loop(
        idea=idea,
        idea_id=idea_id,
        work_dir=work_dir,
        history_root=history_root,
        iterations=iterations,
        provider=provider,
        templates_dir=templates_dir,
        full_permissions=full_permissions,
        proposal_timeout=proposer_timeout,
        comment_timeout=comment_timeout,
        scorer_timeout=scorer_timeout,
        resource_finder_timeout=resource_finder_timeout,
        hitl_manager=manager,
        hitl_channel=channel,
        hitl_manager_config=manager_config,
        pending_hitl_recovery=recovery
        if pending_worker_request
        or pending_frontier_transition
        or pending_proposal_preparation
        else None,
        hitl_mode=selected_hitl_mode,
        proposal_mode_config=selected_proposal_mode,
        planning_mode_config=selected_planning_mode,
    )
    payload = autoresearch_result_payload(result)
    payload["initial_sha"] = lineage_source_sha
    frontier.configure_autoresearch_run(
        history_root=history_root,
        lineage_source_sha=lineage_source_sha,
        last_iteration=previous_last_iteration + len(payload.get("iterations", [])),
    )
    return {
        "success": payload["success"],
        "mode": "continue_hitl_autoresearch",
        "work_dir": str(work_dir),
        "autoresearch": payload,
    }


class HitlAutoResearchController:
    """
    Runs the experiment-stage AutoResearch loop.

    The controller is intentionally thin: proposal generation, comment-mode
    modification, and scoring are injected callables. Phase 5 wires those
    callables to NeuriCo's existing agents; Phase 4 tests use fakes.
    """

    def __init__(
        self,
        idea: Dict[str, Any],
        idea_id: str,
        work_dir: Path,
        history_root: Path,
        proposal_generator: ProposalGeneratorHook,
        scorer: ScorerHook,
        checkpoint_manager: Optional[CheckpointManager] = None,
        history_manager: Optional[AttemptHistoryManager] = None,
        hitl_runtime: Optional[HitlRuntime] = None,
        hitl_comment_mode: Optional[HitlCommentModeHook] = None,
        pending_hitl_recovery: Optional[HitlRecoveryResult] = None,
        hitl_mode: HitlMode | str = HitlMode.FULL,
        proposal_mode_config: Optional[ProposalModeConfig] = None,
        planning_mode_config: Optional[PlanningModeConfig] = None,
        additional_agent_runner: Optional[AdditionalAgentHook] = None,
        proposal_assessment_runner: Optional[Callable[..., Dict[str, Any]]] = None,
        proposal_prompt_template_renderer: Optional[ProposalPromptTemplateHook] = None,
        planning_discussion_prompt_template_renderer: Optional[
            Callable[..., tuple[str, Dict[str, Any]]]
        ] = None,
    ):
        self.idea = idea
        self.idea_id = idea_id
        self.work_dir = Path(work_dir)
        self._task_context = HitlRuntimeState(self.work_dir).bind_task_context(idea)
        self.checkpoints = checkpoint_manager or CheckpointManager(self.work_dir)
        self.history = history_manager or AttemptHistoryManager(history_root, idea_id)
        self.proposal_generator = proposal_generator
        self.scorer = scorer
        self.hitl_runtime = hitl_runtime
        if self.hitl_runtime is not None:
            self.hitl_runtime._restore_task_context = self._restore_task_context
        # Rollback replaces attempt-local runtime wrappers, not the run-owned
        # manager and channel that were injected by the launcher.
        self._hitl_run_binding = (
            (hitl_runtime.manager, hitl_runtime.channel)
            if hitl_runtime is not None
            else None
        )
        self.hitl_comment_mode = hitl_comment_mode
        self.hitl_frontier = HitlFrontierStore(self.work_dir)
        self.pending_hitl_recovery = pending_hitl_recovery
        self.hitl_mode = normalize_hitl_mode(hitl_mode)
        self.proposal_mode_config = normalize_proposal_mode_config(
            proposal_mode_config
        )
        self.planning_mode_config = normalize_planning_mode_config(
            planning_mode_config
        )
        self.additional_agent_runner = additional_agent_runner
        self.proposal_assessment_runner = proposal_assessment_runner
        self.proposal_prompt_template_renderer = proposal_prompt_template_renderer
        self.planning_discussion_prompt_template_renderer = (
            planning_discussion_prompt_template_renderer
        )

    def run(self, iterations: int) -> AutoResearchRunResult:
        """
        Execute AutoResearch iterations from the current scored workspace state.

        The initial checkpoint is created from the already-scored public state.
        Each candidate checkpoint is created only after the scorer writes that
        candidate's own scoring/results.json.
        """
        if iterations < 0:
            raise ValueError("iterations must be non-negative")
        from core.hitl_run_control import raise_if_hitl_run_stop_requested

        raise_if_hitl_run_stop_requested()

        resumed_results: list[AutoResearchIterationResult] = []
        resumed_frontier_selection_required = False
        resumed_terminal_failure = False
        if self.pending_hitl_recovery is not None:
            if self.pending_hitl_recovery.recovery_classification == "frontier_decision_transition":
                resumed = self._resume_frontier_decision_transition(self.pending_hitl_recovery)
            else:
                resumed = self._resume_pending_hitl_attempt(self.pending_hitl_recovery)
            if self._is_normal_scored_iteration(resumed):
                resumed_results.append(replace(resumed, iteration=1))
                resumed_frontier_selection_required = True
            elif bool(getattr(resumed, "terminal_failure", False)):
                resumed_results.append(replace(resumed, iteration=1))
                resumed_terminal_failure = True
            self.pending_hitl_recovery = None

        self._ensure_results_json("initial")
        if self.hitl_frontier.exists():
            frontier_state = self.hitl_frontier.state(allow_unselected=True)
            current_best_sha = frontier_state["selected_frontier_node_sha"]
            if current_best_sha:
                action = HitlRuntimeState(self.work_dir).snapshot().get(
                    "next_autoresearch_action"
                )
                preparation_active = _active_proposal_preparation(
                    action,
                    parent_sha=current_best_sha,
                )
                prepared_sha = (
                    _resolved_proposal_base(action) if preparation_active else ""
                )
                if prepared_sha:
                    if not self.checkpoints.checkpoint_exists(prepared_sha):
                        raise RuntimeError(
                            "Resolved proposal preparation references a missing workspace checkpoint."
                        )
                    _restore_prepared_checkpoint(
                        self.work_dir,
                        parent_sha=current_best_sha,
                        prepared_sha=prepared_sha,
                    )
                elif not preparation_active:
                    _restore_selected_checkpoint(self.work_dir, current_best_sha)
                initial = Checkpoint(current_best_sha, "Existing HITL AutoResearch frontier root")
            else:
                current_best_sha = self.checkpoints.current_sha()
                initial = Checkpoint(current_best_sha, "HITL frontier selection is pending")
        else:
            initial = self.checkpoints.create_checkpoint("AutoResearch initial public scored state")
            current_best_sha = initial.sha
            self.hitl_frontier.initialize_root(
                node_sha=initial.sha,
                plan_text=self._read_experiment_plan(),
                objective_score=self._complete_objective_score(),
                reason_for_acceptance=self._initial_frontier_acceptance_reason(),
            )
            self.hitl_frontier.configure_autoresearch_run(
                history_root=self.history.history_root,
                lineage_source_sha=initial.sha,
                last_iteration=0,
            )
        iteration_results = resumed_results
        if resumed_terminal_failure:
            return AutoResearchRunResult(
                success=False,
                initial_sha=initial.sha,
                current_best_sha=current_best_sha,
                iterations=iteration_results,
            )

        needs_another_proposal = len(resumed_results) < iterations
        if resumed_frontier_selection_required:
            current_best_sha = self._maintain_frontier_after_scored_iteration()
        elif needs_another_proposal:
            resumed_selection = self._resume_frontier_boundary_if_needed()
            if resumed_selection is not None:
                current_best_sha = resumed_selection
        if needs_another_proposal:
            _reclaim_inactive_frontier_artifact_snapshots(self.work_dir)

        first_iteration = len(resumed_results) + 1
        for iteration in range(first_iteration, iterations + 1):
            raise_if_hitl_run_stop_requested()
            result = self._run_iteration_until_scored(iteration, current_best_sha)
            iteration_results.append(result)
            if bool(getattr(result, "terminal_failure", False)):
                return AutoResearchRunResult(
                    success=False,
                    initial_sha=initial.sha,
                    current_best_sha=current_best_sha,
                    iterations=iteration_results,
                )
            current_best_sha = self._maintain_frontier_after_scored_iteration()

        return AutoResearchRunResult(
            success=True,
            initial_sha=initial.sha,
            current_best_sha=current_best_sha,
            iterations=iteration_results,
        )

    def _run_iteration_until_scored(
        self,
        iteration: int,
        parent_sha: str,
    ) -> AutoResearchIterationResult:
        """Prepare once, then relaunch candidates from the approved workspace."""
        from core.hitl_run_control import raise_if_hitl_run_stop_requested

        while True:
            attempt_dir = self._proposal_preparation_attempt_dir(parent_sha)
            proposal_base_sha = self._prepare_next_proposal(
                parent_sha=parent_sha,
                attempt_dir=attempt_dir,
                attempt_id=attempt_dir.name,
            )
            result = self.run_iteration(
                iteration,
                parent_sha,
                proposal_base_sha=proposal_base_sha,
                new_attempt_dir=attempt_dir,
            )
            if bool(getattr(result, "terminal_failure", False)) or self._is_normal_scored_iteration(
                result
            ):
                return result
            raise_if_hitl_run_stop_requested()
            print(
                "↻ HITL AutoResearch attempt rollback completed; "
                "relaunching from the prepared proposal workspace."
            )

    def _proposal_preparation_attempt_dir(self, parent_sha: str) -> Path:
        """Reuse the log directory owned by an active preparation transition."""
        action = HitlRuntimeState(self.work_dir).snapshot().get("next_autoresearch_action")
        if not isinstance(action, dict) or action.get("kind") != "prepare_proposal":
            return self.history.next_attempt_dir(parent_sha)
        if str(action.get("parent_node_sha", "")).strip() != parent_sha:
            raise RuntimeError(
                "Persisted proposal preparation belongs to another frontier node."
            )
        attempt_id = str(action.get("attempt_id", "")).strip()
        if not re.fullmatch(r"attempt_\d+", attempt_id):
            raise RuntimeError("Persisted proposal preparation has an invalid attempt id.")
        attempt_dir = self.history.parent_dir(parent_sha) / attempt_id
        if attempt_dir.is_dir():
            return attempt_dir
        if action.get("status") == "resolved" and dict(action.get("result") or {}).get(
            "choice"
        ) == "proceed":
            return self.history.next_attempt_dir(parent_sha)
        raise RuntimeError(
            "Active proposal preparation has lost its runtime-owned log directory."
        )

    def _select_frontier_before_next_proposal(self) -> str:
        """Require a manager-selected active node before launching a proposer."""
        runtime = self._proposal_hitl_runtime()
        premise_idea_id = self._latest_frontier_manager_decision_id(runtime)

        def persist_selection(result: Dict[str, Any]) -> Dict[str, Any]:
            selected = str(result.get("selected_frontier_node_sha", "")).strip()
            record = runtime.log_frontier_maintenance_decision(
                action="select",
                node_sha=selected,
                active_node_shas=list(result.get("available_node_shas") or []),
                reason=str(result.get("reason", "")).strip(),
                premise_idea_id=premise_idea_id,
            )
            return {"idea_id": record["idea_id"]}

        selected_result = runtime.manager.select_frontier_for_next_proposal(
            on_select=persist_selection,
        )
        selected = str(selected_result.get("selected_frontier_node_sha", "")).strip()
        state = self.hitl_frontier.state()
        if not selected or selected != state["selected_frontier_node_sha"]:
            raise RuntimeError("HITL manager did not finalize a valid frontier selection.")
        _reclaim_inactive_frontier_artifact_snapshots(self.work_dir)
        return selected

    def _maintain_frontier_after_scored_iteration(self) -> str:
        """Close one scored iteration with pruning and an explicit selection."""
        self._prune_frontier_before_next_proposal()
        return self._select_frontier_before_next_proposal()

    def _prune_frontier_before_next_proposal(self) -> None:
        """Restore the active portfolio limit after a completed iteration."""
        while len(self.hitl_frontier.state()["active_frontier_node_shas"]) > MAX_ACTIVE_HITL_FRONTIER_NODES:
            self._run_frontier_pruning_boundary()

    def _run_frontier_pruning_boundary(self) -> None:
        """Resolve one pruning action, including a persisted recovery action."""
        runtime = self._proposal_hitl_runtime()
        premise_idea_id = self._latest_frontier_manager_decision_id(runtime)

        def persist_prune(result: Dict[str, Any]) -> Dict[str, Any]:
            pruned = str(result.get("pruned_frontier_node_sha", "")).strip()
            record = runtime.log_frontier_maintenance_decision(
                action="prune",
                node_sha=pruned,
                active_node_shas=list(result.get("available_node_shas") or []),
                reason=str(result.get("reason", "")).strip(),
                premise_idea_id=premise_idea_id,
            )
            return {"idea_id": record["idea_id"]}

        runtime.manager.prune_frontier_before_next_proposal(
            max_active_nodes=MAX_ACTIVE_HITL_FRONTIER_NODES,
            on_prune=persist_prune,
        )

    @staticmethod
    def _latest_frontier_manager_decision_id(runtime: HitlRuntime) -> str:
        for record in reversed(runtime.log.records()):
            if (
                record.get("pipeline_stage") == "experiment_runner"
                and record.get("idea_type") == "decision"
                and record.get("level") == "B"
                and record.get("actor") == "manager"
            ):
                idea_id = str(record.get("idea_id", "")).strip()
                if idea_id:
                    return idea_id
        raise RuntimeError("Frontier maintenance requires a preceding manager decision idea.")

    @staticmethod
    def _next_additional_agent_ordinal(attempt_dir: Path) -> int:
        ordinals = []
        for path in Path(attempt_dir).glob("additional_agent_*_*"):
            match = re.fullmatch(r"additional_agent_(\d+)_.*", path.name)
            if match:
                ordinals.append(int(match.group(1)))
        return max(ordinals, default=0) + 1

    def _prepare_next_proposal(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
        attempt_id: str,
    ) -> str:
        """Advance approved preparation stages and return the candidate base."""
        runtime = self._proposal_hitl_runtime()

        while True:
            runtime_state = HitlRuntimeState(self.work_dir)
            existing = runtime_state.snapshot().get("next_autoresearch_action")
            if isinstance(existing, dict) and existing.get("kind") == "prepare_proposal":
                if str(existing.get("parent_node_sha", "")).strip() != parent_sha:
                    raise RuntimeError(
                        "Persisted proposal preparation belongs to another frontier node."
                    )
                preparation_attempt_id = str(existing.get("attempt_id", "")).strip()
                ordinal = int(existing.get("additional_agent_ordinal", 0))
                workspace_fingerprint = str(existing.get("workspace_fingerprint", "")).strip()
                workspace_fingerprint_scope = existing.get("workspace_fingerprint_scope")
                proposal_base_sha = str(
                    existing.get("proposal_base_sha")
                    or dict(existing.get("result") or {}).get("proposal_base_sha")
                    or parent_sha
                ).strip()
                try:
                    planning_policy = (
                        normalize_pending_planning_policy(
                            existing.get(PENDING_PLANNING_POLICY_FIELD)
                        )
                        if PENDING_PLANNING_POLICY_FIELD in existing
                        else None
                    )
                except ValueError as exc:
                    raise RuntimeError(str(exc)) from exc
            else:
                preparation_attempt_id = attempt_id
                ordinal = self._next_additional_agent_ordinal(attempt_dir)
                workspace_fingerprint_scope = runtime_state.workspace_guard_scope()
                workspace_fingerprint = ""
                proposal_base_sha = parent_sha
                planning_policy = None
                planning_config = getattr(
                    self,
                    "planning_mode_config",
                    PlanningModeConfig(mode="single"),
                )
                if planning_config.mode == COLLABORATIVE_PLANNING_MODE:
                    planning_policy = normalize_pending_planning_policy(
                        {
                            "participant_count": planning_config.participant_count,
                            "discussion_rounds": planning_config.discussion_rounds,
                        }
                    )
            preparation_dir = (
                Path(attempt_dir)
                if Path(attempt_dir).name == preparation_attempt_id
                else self.history.parent_dir(parent_sha) / preparation_attempt_id
            )
            if not preparation_dir.is_dir() and not (
                isinstance(existing, dict)
                and existing.get("status") == "resolved"
                and dict(existing.get("result") or {}).get("choice") == "proceed"
            ):
                raise RuntimeError(
                    "Active proposal preparation has lost its runtime-owned log directory."
                )
            provenance = {
                "parent_node_id": parent_sha,
                "attempt_id": preparation_attempt_id,
            }
            if ordinal < 1:
                raise RuntimeError("Proposal preparation has an invalid agent-run ordinal.")
            if not proposal_base_sha or not self.checkpoints.checkpoint_exists(proposal_base_sha):
                raise RuntimeError(
                    "Proposal preparation has no valid prepared workspace checkpoint."
                )

            existing_status = (
                str(existing.get("status", "")).strip() if isinstance(existing, dict) else ""
            )
            existing_decision = (
                dict(existing.get("decision") or {}) if isinstance(existing, dict) else {}
            )
            existing_recovery = existing.get("recovery") if isinstance(existing, dict) else None
            preparation_rollback = None
            if existing_status == "resolved" and (existing_decision.get("choice") == "proceed"):
                _restore_prepared_checkpoint(
                    self.work_dir,
                    parent_sha=parent_sha,
                    prepared_sha=proposal_base_sha,
                )
                preparation_dir.mkdir(parents=True, exist_ok=True)
                if isinstance(existing_recovery, dict):
                    if existing_recovery.get("stage") != "proposal_preparation":
                        raise RuntimeError(
                            "Completed proposal preparation owns an unexpected recovery boundary."
                        )
                    released = runtime_state.release_next_autoresearch_action_recovery(
                        "prepare_proposal",
                        expected=existing_recovery,
                    )
                    HitlStageRollback.from_descriptor(self.work_dir, released).discard(
                        cleanup_label="completed"
                    )
                return proposal_base_sha
            if (
                existing_status == "cancelled"
                and isinstance(existing_recovery, dict)
                and existing_recovery.get("stage") == "proposal_preparation"
            ):
                HitlStageRollback.from_descriptor(self.work_dir, existing_recovery).restore(
                    runtime,
                    "Proposal preparation changed outside its approved workspace; "
                    "runtime is restoring the controller-owned boundary.",
                    cleanup_label="restored",
                )
                preparation_dir.mkdir(parents=True, exist_ok=True)
                print("↻ Proposal-preparation workspace restored; restarting the boundary.")
                continue
            if existing_status in {"", "pending", "cancelled"}:
                from core.hitl_workspace_guard import HitlWorkspaceWriteGuard

                if isinstance(existing_recovery, dict):
                    if existing_recovery.get("stage") != "proposal_preparation":
                        raise RuntimeError(
                            "Pending proposal preparation owns an unexpected recovery boundary."
                        )
                    preparation_rollback = HitlStageRollback.from_descriptor(
                        self.work_dir, existing_recovery
                    )
                else:
                    _restore_prepared_checkpoint(
                        self.work_dir,
                        parent_sha=parent_sha,
                        prepared_sha=proposal_base_sha,
                    )
                    preparation_dir.mkdir(parents=True, exist_ok=True)
                    if planning_policy is not None and not isinstance(existing, dict):
                        workspace_fingerprint = (
                            HitlWorkspaceWriteGuard.public_fingerprint(
                                self.work_dir,
                                scope=workspace_fingerprint_scope,
                            )
                        )
                        action = {
                            "kind": "prepare_proposal",
                            "parent_node_sha": parent_sha,
                            "attempt_id": preparation_attempt_id,
                            "additional_agent_ordinal": ordinal,
                            "workspace_fingerprint": workspace_fingerprint,
                            "proposal_base_sha": proposal_base_sha,
                        }
                        if workspace_fingerprint_scope is not None:
                            action["workspace_fingerprint_scope"] = (
                                workspace_fingerprint_scope
                            )
                        action[PENDING_PLANNING_POLICY_FIELD] = planning_policy
                        existing = runtime_state.begin_next_autoresearch_action(action)
                    preparation_rollback = HitlStageRollback.capture(
                        self.work_dir,
                        "HITL AutoResearch proposal-preparation boundary",
                    )
                    workspace_fingerprint = (
                        HitlWorkspaceWriteGuard.public_fingerprint(
                            self.work_dir,
                            scope=workspace_fingerprint_scope,
                        )
                    )
                    recovery = {
                        **preparation_rollback.descriptor(),
                        "stage": "proposal_preparation",
                    }
                    try:
                        if isinstance(existing, dict):
                            existing = runtime_state.record_proposal_preparation_recovery(
                                workspace_fingerprint=workspace_fingerprint,
                                workspace_fingerprint_scope=workspace_fingerprint_scope,
                                proposal_base_sha=proposal_base_sha,
                                recovery=recovery,
                            )
                        else:
                            action = {
                                "kind": "prepare_proposal",
                                "parent_node_sha": parent_sha,
                                "attempt_id": preparation_attempt_id,
                                "additional_agent_ordinal": ordinal,
                                "workspace_fingerprint": workspace_fingerprint,
                                "proposal_base_sha": proposal_base_sha,
                                "recovery": recovery,
                            }
                            if workspace_fingerprint_scope is not None:
                                action["workspace_fingerprint_scope"] = (
                                    workspace_fingerprint_scope
                                )
                            existing = runtime_state.begin_next_autoresearch_action(action)
                    except Exception:
                        preparation_rollback.discard(cleanup_label="abandoned")
                        raise
            if not workspace_fingerprint:
                raise RuntimeError("Proposal preparation has no approved workspace fingerprint.")

            def apply_decision(decision: Dict[str, Any]) -> Dict[str, Any]:
                choice = str(decision.get("choice", "")).strip()
                record = runtime.log_proposal_preparation_decision(
                    choice=choice,
                    reason=str(decision.get("reason", "")),
                    premise_idea_id=str(decision.get("premise_idea_id", "")),
                    provenance=provenance,
                    agent=str(decision.get("agent", "")),
                    objective=str(decision.get("objective", "")),
                )
                if choice == "proceed":
                    return {
                        "choice": choice,
                        "decision_idea_id": record["idea_id"],
                        "proposal_base_sha": proposal_base_sha,
                    }
                if choice != "call_additional_agent":
                    raise HitlRuntimeStateError("Unknown proposal-preparation manager choice")
                if self.additional_agent_runner is None:
                    raise RuntimeError("No additional-agent runner is configured.")
                current = HitlRuntimeState(self.work_dir).snapshot().get("next_autoresearch_action")
                recovery = current.get("recovery") if isinstance(current, dict) else None
                if isinstance(recovery, dict):
                    recovery_stage = str(recovery.get("stage") or "additional_agent").strip()
                    if recovery_stage == "proposal_preparation":
                        manager_rollback = HitlStageRollback.from_descriptor(
                            self.work_dir, recovery
                        )
                        _restore_prepared_checkpoint(
                            self.work_dir,
                            parent_sha=parent_sha,
                            prepared_sha=proposal_base_sha,
                        )
                        preparation_dir.mkdir(parents=True, exist_ok=True)
                        HitlRuntimeState(
                            self.work_dir
                        ).release_next_autoresearch_action_recovery(
                            "prepare_proposal",
                            expected=recovery,
                        )
                        manager_rollback.discard(cleanup_label="superseded")
                        recovery = None
                    elif recovery_stage != "additional_agent":
                        raise RuntimeError(
                            "Proposal preparation owns an unknown recovery boundary."
                        )
                if isinstance(recovery, dict):
                    rollback = HitlStageRollback.from_descriptor(self.work_dir, recovery)
                else:
                    _restore_prepared_checkpoint(
                        self.work_dir,
                        parent_sha=parent_sha,
                        prepared_sha=proposal_base_sha,
                    )
                    preparation_dir.mkdir(parents=True, exist_ok=True)
                    rollback = HitlStageRollback.capture(
                        self.work_dir,
                        "HITL AutoResearch additional-agent preparation boundary",
                    )
                    worker_recovery = {
                        **rollback.descriptor(),
                        "stage": "additional_agent",
                    }
                    try:
                        HitlRuntimeState(self.work_dir).record_next_autoresearch_action_recovery(
                            "prepare_proposal", worker_recovery
                        )
                    except Exception:
                        rollback.discard(cleanup_label="abandoned")
                        raise

                def restore_agent_boundary(reason: str) -> None:
                    rollback.restore(
                        runtime,
                        reason,
                        cleanup_label="restored",
                    )

                try:
                    result = self.additional_agent_runner(
                        agent=str(decision.get("agent", "")),
                        objective=str(decision.get("objective", "")),
                        attempt_dir=preparation_dir,
                        ordinal=ordinal,
                        provenance={
                            **provenance,
                            "additional_agent_ordinal": str(ordinal),
                        },
                    )
                except HitlRunStopRequested:
                    raise
                except Exception as exc:
                    try:
                        restore_agent_boundary(
                            "The manager-requested additional agent failed; runtime is "
                            "restoring the preceding approved preparation boundary."
                        )
                    except Exception as restore_error:
                        raise RuntimeError(
                            "Additional-agent preparation failed and its rollback could not "
                            f"complete: {restore_error}"
                        ) from exc
                    raise _ProposalPreparationRestart(str(exc)) from exc
                if not result.get("success"):
                    try:
                        restore_agent_boundary(
                            "The manager-requested additional agent failed; runtime is "
                            "restoring the preceding approved preparation boundary."
                        )
                    except Exception as restore_error:
                        raise RuntimeError(
                            "Additional-agent preparation failed and its rollback could not "
                            f"complete: {restore_error}"
                        )
                    raise _ProposalPreparationRestart(
                        str(
                            result.get("error")
                            or "Manager-requested agent run failed after a clean rollback."
                        )
                    )
                return {
                    "choice": choice,
                    "decision_idea_id": record["idea_id"],
                    "agent": str(decision.get("agent", "")),
                    "logs_dir": str(result.get("logs_dir", "")),
                }

            try:
                result = runtime.manager.begin_proposal_preparation(
                    (
                        _load_hitl_template("manager_prepare_proposal.txt").rstrip()
                        + "\n\n"
                        + "Runtime-owned additional-agent ledger for this proposal "
                        "preparation session:\n"
                        + f"- Completed runs: {ordinal - 1}\n"
                        + f"- Next run ordinal: {ordinal}\n"
                        + "Use this ledger, not claims in plans, workspace files, or "
                        "research-state prose, when deciding whether an additional "
                        "agent already ran in this preparation session."
                    ),
                    parent_sha=parent_sha,
                    attempt_id=preparation_attempt_id,
                    additional_agent_ordinal=ordinal,
                    workspace_fingerprint=workspace_fingerprint,
                    on_decision=apply_decision,
                    workspace_fingerprint_scope=workspace_fingerprint_scope,
                    proposal_base_sha=proposal_base_sha,
                )
            except _ProposalPreparationRestart as exc:
                print(f"↻ {exc}")
                continue
            except HitlRunStopRequested:
                raise
            except RuntimeError:
                cancelled = (
                    HitlRuntimeState(self.work_dir).snapshot().get("next_autoresearch_action")
                )
                if (
                    isinstance(cancelled, dict)
                    and cancelled.get("kind") == "prepare_proposal"
                    and cancelled.get("status") == "cancelled"
                ):
                    recovery = cancelled.get("recovery")
                    if (
                        not isinstance(recovery, dict)
                        or recovery.get("stage") != "proposal_preparation"
                    ):
                        raise RuntimeError(
                            "Cancelled proposal preparation has no controller-owned "
                            "rollback boundary."
                        )
                    HitlStageRollback.from_descriptor(self.work_dir, recovery).restore(
                        runtime,
                        "Proposal preparation changed outside its approved workspace; "
                        "runtime is restoring the controller-owned boundary.",
                        cleanup_label="restored",
                    )
                    preparation_dir.mkdir(parents=True, exist_ok=True)
                    print("↻ Proposal-preparation workspace restored; restarting the boundary.")
                    continue
                raise
            if result.get("choice") == "proceed":
                prepared_sha = str(result.get("proposal_base_sha", "")).strip()
                if not prepared_sha or not self.checkpoints.checkpoint_exists(prepared_sha):
                    raise RuntimeError(
                        "Proposal preparation did not produce a valid workspace checkpoint."
                    )
                _restore_prepared_checkpoint(
                    self.work_dir,
                    parent_sha=parent_sha,
                    prepared_sha=prepared_sha,
                )
                preparation_dir.mkdir(parents=True, exist_ok=True)
                completed_action = HitlRuntimeState(self.work_dir).snapshot().get(
                    "next_autoresearch_action"
                )
                recovery = (
                    completed_action.get("recovery")
                    if isinstance(completed_action, dict)
                    else None
                )
                if isinstance(recovery, dict):
                    if recovery.get("stage") != "proposal_preparation":
                        raise RuntimeError(
                            "Completed proposal preparation owns an unexpected recovery boundary."
                        )
                    released = HitlRuntimeState(
                        self.work_dir
                    ).release_next_autoresearch_action_recovery(
                        "prepare_proposal",
                        expected=recovery,
                    )
                    HitlStageRollback.from_descriptor(self.work_dir, released).discard(
                        cleanup_label="completed"
                    )
                return prepared_sha
            if result.get("choice") != "call_additional_agent":
                raise RuntimeError("Proposal preparation completed without a valid choice.")
            from core.hitl_workspace_guard import HitlWorkspaceWriteGuard

            approved_request = runtime_state.pending_worker_command() or {}
            approved_scope = approved_request.get("workspace_fingerprint_scope")
            approved_fingerprint = HitlWorkspaceWriteGuard.public_fingerprint(
                self.work_dir,
                scope=approved_scope,
            )
            completed_agent = str(result.get("agent", "")).strip()
            if not completed_agent:
                raise RuntimeError("Completed proposal preparation has no agent identity.")
            from core.manager_additional_agents import additional_agent_spec

            completed_stage = additional_agent_spec(completed_agent).pipeline_stage
            action = HitlRuntimeState(self.work_dir).snapshot().get(
                "next_autoresearch_action"
            )
            recovery = action.get("recovery") if isinstance(action, dict) else None
            rollback = (
                HitlStageRollback.from_descriptor(self.work_dir, recovery)
                if isinstance(recovery, dict)
                else None
            )
            prepared_checkpoint = self.checkpoints.create_checkpoint(
                "HITL AutoResearch resources prepared for proposal"
            )
            previous_artifact_snapshot_id = str(
                action.get("proposal_artifact_snapshot_id", "")
                if isinstance(action, dict)
                else ""
            ).strip()
            prepared_artifact_snapshot_id = ""
            if hitl_artifact_contract_path(self.work_dir).is_file():
                snapshot_identity = "\0".join(
                    (
                        parent_sha,
                        preparation_attempt_id,
                        str(ordinal),
                        prepared_checkpoint.sha,
                    )
                )
                prepared_artifact_snapshot_id = "proposal-" + hashlib.sha256(
                    snapshot_identity.encode("utf-8")
                ).hexdigest()
                capture_hitl_artifact_snapshot(
                    self.work_dir,
                    snapshot_id=prepared_artifact_snapshot_id,
                    source_checkpoint_sha=prepared_checkpoint.sha,
                )
            try:
                HitlRuntimeState(
                    self.work_dir
                ).advance_proposal_preparation_after_agent(
                    parent_node_sha=parent_sha,
                    attempt_id=preparation_attempt_id,
                    completed_ordinal=ordinal,
                    workspace_fingerprint=approved_fingerprint,
                    workspace_fingerprint_scope=approved_scope,
                    provenance={
                        **provenance,
                        "additional_agent_ordinal": str(ordinal),
                    },
                    agent=completed_agent,
                    pipeline_stage=completed_stage,
                    proposal_base_sha=prepared_checkpoint.sha,
                    proposal_artifact_snapshot_id=(
                        prepared_artifact_snapshot_id or None
                    ),
                )
            except Exception:
                # A failed state write can have an uncertain outcome after its
                # atomic rename. Keep a snapshot if the durable action names it;
                # otherwise it is safe to discard and retry the capture.
                try:
                    current_action = HitlRuntimeState(self.work_dir).snapshot().get(
                        "next_autoresearch_action"
                    )
                except Exception:
                    current_action = None
                current_artifact_snapshot_id = str(
                    current_action.get("proposal_artifact_snapshot_id", "")
                    if isinstance(current_action, dict)
                    else ""
                ).strip()
                if (
                    prepared_artifact_snapshot_id
                    and prepared_artifact_snapshot_id
                    != previous_artifact_snapshot_id
                    and current_artifact_snapshot_id
                    != prepared_artifact_snapshot_id
                ):
                    try:
                        discard_hitl_artifact_snapshot(
                            self.work_dir,
                            prepared_artifact_snapshot_id,
                        )
                    except OSError:
                        pass
                raise
            if (
                previous_artifact_snapshot_id
                and previous_artifact_snapshot_id != prepared_artifact_snapshot_id
            ):
                try:
                    discard_hitl_artifact_snapshot(
                        self.work_dir,
                        previous_artifact_snapshot_id,
                    )
                except OSError as exc:
                    print(
                        "⚠️  Could not clean superseded proposal artifact snapshot "
                        f"{previous_artifact_snapshot_id}: {exc}"
                    )
            if rollback is not None:
                rollback.discard(cleanup_label="completed")

    def _proposal_base_sha(self, parent_sha: str) -> str:
        """Return the approved workspace base without changing frontier lineage."""
        action = HitlRuntimeState(self.work_dir).snapshot().get("next_autoresearch_action")
        if not isinstance(action, dict) or action.get("kind") != "prepare_proposal":
            return parent_sha
        if str(action.get("parent_node_sha", "")).strip() != parent_sha:
            raise RuntimeError(
                "Persisted proposal preparation belongs to another frontier node."
            )
        result = action.get("result")
        prepared_sha = str(
            (result.get("proposal_base_sha") if isinstance(result, dict) else None)
            or action.get("proposal_base_sha")
            or parent_sha
        ).strip()
        if not prepared_sha or not self.checkpoints.checkpoint_exists(prepared_sha):
            raise RuntimeError(
                "Persisted proposal preparation references a missing workspace checkpoint."
            )
        return prepared_sha

    def _clear_completed_proposal_preparation(self, parent_sha: str) -> None:
        """Retire the preparation session only after the scored attempt is durable."""
        state = HitlRuntimeState(self.work_dir)
        action = state.snapshot().get("next_autoresearch_action")
        if (
            isinstance(action, dict)
            and action.get("kind") == "prepare_proposal"
            and action.get("status") == "resolved"
            and str(action.get("parent_node_sha", "")).strip() == parent_sha
            and dict(action.get("result") or {}).get("choice") == "proceed"
        ):
            artifact_snapshot_id = str(
                action.get("proposal_artifact_snapshot_id", "")
            ).strip()
            state.clear_completed_next_autoresearch_action("prepare_proposal")
            if artifact_snapshot_id:
                try:
                    discard_hitl_artifact_snapshot(
                        self.work_dir,
                        artifact_snapshot_id,
                    )
                except OSError as exc:
                    print(
                        "⚠️  Could not clean completed proposal artifact snapshot "
                        f"{artifact_snapshot_id}: {exc}"
                    )

    def _resume_frontier_boundary_if_needed(self) -> Optional[str]:
        """Resume a persisted pruning or selection boundary after recovery."""
        runtime = self._proposal_hitl_runtime()
        action = runtime.manager.runtime_state.snapshot().get("next_autoresearch_action")
        if not isinstance(action, dict):
            return None
        if action.get("kind") == "prepare_proposal":
            # Preparation now precedes the candidate-attempt marker. Let the
            # ordinary iteration loop re-enter that durable boundary directly.
            return None
        if action.get("kind") == "prune_frontier":
            self._run_frontier_pruning_boundary()
            return self._select_frontier_before_next_proposal()
        if action.get("kind") != "select_frontier":
            raise RuntimeError(
                "A persisted AutoResearch runtime action exists outside frontier maintenance."
            )
        return self._select_frontier_before_next_proposal()

    @staticmethod
    def _is_normal_scored_iteration(result: AutoResearchIterationResult) -> bool:
        return bool(result.child_sha)

    def _resume_pending_hitl_attempt(
        self,
        recovery: HitlRecoveryResult,
    ) -> AutoResearchIterationResult:
        """Resume the one runtime-held worker request for this attempt."""
        if recovery.recovery_classification == "proposal_preparation_transition":
            action = recovery.preparation_action or {}
            parent_sha = str(action.get("parent_node_sha", "")).strip()
            if not parent_sha:
                raise RuntimeError("Recovered proposal preparation has no frontier parent.")
            return self.run_iteration(
                0,
                parent_sha,
                resume_attempt_dir=recovery.removed_attempt_dir,
            )
        if recovery.recovery_classification != "pending_worker_request":
            raise RuntimeError("Unexpected HITL recovery classification.")
        pending = recovery.pending_worker_request or {}
        if pending.get("pipeline_stage") == "resource_finder":
            continuation = HitlRuntimeState(self.work_dir).worker_continuation() or {}
            provenance = dict(continuation.get("provenance") or {})
            parent_sha = str(provenance.get("parent_node_id", "")).strip()
            if not parent_sha:
                raise RuntimeError("Recovered additional-agent request has no frontier parent.")
            return self.run_iteration(
                0,
                parent_sha,
                resume_attempt_dir=recovery.removed_attempt_dir,
            )
        return self._resume_react_worker_request(recovery)

    def _resume_frontier_decision_transition(
        self,
        recovery: HitlRecoveryResult,
    ) -> AutoResearchIterationResult:
        """Resume an already-recorded manager frontier decision."""
        from core.hitl_runtime_state import HitlRuntimeState

        transition = recovery.frontier_transition or HitlRuntimeState(
            self.work_dir
        ).frontier_decision_transition()
        if not isinstance(transition, dict):
            raise RuntimeError("Recovered frontier decision has no durable transition record.")
        if (
            str(transition.get("attempt_id", "")).strip()
            != recovery.removed_attempt_dir.name
        ):
            raise RuntimeError("Recovered frontier decision does not match the active attempt.")
        candidate_summary_data = transition.get("candidate_summary")
        if not isinstance(candidate_summary_data, dict):
            raise RuntimeError("Recovered frontier decision has no candidate score summary.")
        candidate_summary = ScoreSummary(**candidate_summary_data)
        runtime = self._proposal_hitl_runtime()
        response = self._commit_frontier_decision(runtime=runtime, transition=transition)
        request_key = str(transition.get("request_key", "")).strip()
        if request_key:
            pending = HitlRuntimeState(self.work_dir).pending_worker_command()
            if isinstance(pending, dict) and pending.get("request_key") == request_key:
                HitlRuntimeState(self.work_dir).complete_worker_command(request_key, response)
        return self._complete_scored_hitl_attempt(
            iteration=0,
            parent_sha=str(transition["parent_node_sha"]),
            child_sha=str(transition["candidate_node_sha"]),
            attempt_dir=recovery.removed_attempt_dir,
            proposal=self._proposal_text_for(str(transition["proposal_idea_id"])),
            comment_result=response,
            scorer_result=dict(transition.get("scorer_result") or {}),
            parent_summary=self._frontier_parent_summary(str(transition["parent_node_sha"])),
            candidate_summary=candidate_summary,
            accepted=bool(transition.get("accepted")),
            reason=str(transition.get("reason", "")),
        )

    def _resume_react_worker_request(
        self,
        recovery: HitlRecoveryResult,
    ) -> AutoResearchIterationResult:
        """Relaunch one worker against the runtime-held request after a restart."""
        from core.hitl_runtime_state import HitlRuntimeState

        pending = HitlRuntimeState(self.work_dir).pending_worker_command()
        continuation = HitlRuntimeState(self.work_dir).worker_continuation()
        if not isinstance(pending, dict) or not isinstance(continuation, dict):
            raise RuntimeError("Recovered HITL worker request has no durable runtime state.")
        provenance = continuation.get("provenance")
        if not isinstance(provenance, dict):
            raise RuntimeError("Recovered HITL worker continuation has no provenance.")
        parent_sha = str(provenance.get("parent_node_id", "")).strip()
        attempt_id = str(provenance.get("attempt_id", "")).strip()
        proposal_idea_id = str(provenance.get("proposal_idea_id", "")).strip()
        if not parent_sha or attempt_id != recovery.removed_attempt_dir.name:
            raise RuntimeError(
                "Recovered HITL worker request does not match the current attempt marker."
            )
        parent_summary = self._frontier_parent_summary(parent_sha)
        runtime = self._proposal_hitl_runtime()
        request_kind = str(pending.get("kind", "")).strip()
        pending_response = pending.get("response")
        resume_approved_plan = bool(
            request_kind == "phase_finish"
            and pending.get("pipeline_stage") == "experiment_runner"
            and pending.get("hitl_stage") == "plan"
            and pending.get("status") == "resolved"
            and isinstance(pending_response, dict)
            and pending_response.get("status") == "approved"
            and continuation.get("pipeline_stage") == "experiment_runner"
            and continuation.get("hitl_stage") == "execution"
            and continuation.get("actor") == "comment_handler"
            and dict(pending.get("provenance") or {}) == provenance
        )

        # Recovery must reconnect to the original evaluator before relaunching
        # a worker; never reconstruct its authority from public candidate files.
        sealed_path = sealed_dir_for(self.work_dir)
        verify_sealed_scoring_manifest(sealed_path)

        if request_kind == "proposal":
            self._prepare_proposal_owner_tool_context(
                runtime,
                parent_sha=parent_sha,
                attempt_dir=recovery.removed_attempt_dir,
                proposal_review_path=recovery.removed_attempt_dir / "proposal_review.json",
            )
            reopen_transfer: Optional[Dict[str, str]] = None
            try:
                proposal_result = self._call_proposal_generator(
                    parent_sha=parent_sha,
                    attempt_dir=recovery.removed_attempt_dir,
                    attempt_history=self._attempt_history_for(parent_sha),
                    prompt_suffix=_load_hitl_template("worker_resume_pending_request.txt"),
                    env_extra=runtime.idea_tool_env(),
                )
                _raise_if_hitl_worker_stopped(proposal_result)
                submission = runtime.proposal_submit_result_after_worker_exit(
                    proposal_result,
                    worker_name="Recovered AutoResearch proposal generator",
                )
                _raise_if_hitl_worker_stopped(proposal_result)
                if submission.get("reopen_discussion"):
                    reopen_transfer = runtime.prepare_proposal_discussion_reopen_transfer(
                        str(submission.get("reopen_record_id", ""))
                    )
            finally:
                runtime.clear_idea_tool_context()
            if reopen_transfer is not None:
                action = HitlRuntimeState(self.work_dir).snapshot().get(
                    "next_autoresearch_action"
                )
                if not isinstance(action, dict):
                    raise RuntimeError(
                        "Recovered discussion reopening lost proposal preparation state."
                    )
                HitlRuntimeState(self.work_dir).apply_proposal_discussion_reopen(
                    parent_node_sha=parent_sha,
                    preparation_attempt_id=str(action.get("attempt_id", "")).strip(),
                    candidate_attempt_id=recovery.removed_attempt_dir.name,
                    reopen_record_id=reopen_transfer["reopen_record_id"],
                    whiteboard_boundary_sha=reopen_transfer[
                        "whiteboard_boundary_sha"
                    ],
                )
                proposal, proposal_idea_id = (
                    self._run_collaborative_proposal_admission_loop(
                        parent_sha=parent_sha,
                        attempt_dir=recovery.removed_attempt_dir,
                        attempt_history=self._attempt_history_for(parent_sha),
                    )
                )
            elif submission.get("status") != "approved":
                return self._discard_unscored_hitl_attempt(
                    parent_sha=parent_sha,
                    attempt_dir=recovery.removed_attempt_dir,
                    proposal="",
                    comment_result=submission,
                    scorer_result={},
                    parent_summary=parent_summary,
                    candidate_summary=ScoreSummary(
                        valid=False,
                        source="candidate",
                        error=str(submission.get("error", "Recovered proposal was not admitted.")),
                    ),
                    terminal_failure=bool(submission.get("hitl_terminal_failure")),
                )
            else:
                proposal = str(submission.get("proposal", "")).strip()
                proposal_idea_id = str(submission.get("proposal_idea_id", "")).strip()
        else:
            proposal = self._proposal_text_for(proposal_idea_id)

        if not proposal or not proposal_idea_id:
            raise RuntimeError("Recovered HITL attempt has no admitted proposal.")
        if request_kind == "proposal":
            self._run_collaborative_planning_if_configured(
                parent_sha=parent_sha,
                attempt_dir=recovery.removed_attempt_dir,
                admitted_proposal_idea_id=proposal_idea_id,
            )
        comment_result = self._run_candidate_with_planning_reopens(
            proposal=proposal,
            proposal_idea_id=proposal_idea_id,
            parent_node_id=parent_sha,
            attempt_id=attempt_id,
            attempt_dir=recovery.removed_attempt_dir,
            sealed_scoring={"path": sealed_path},
            resume_pending=(request_kind != "proposal" and not resume_approved_plan),
            resume_approved_plan=resume_approved_plan,
        )
        scored_candidate = comment_result.get("scored_candidate")
        if not isinstance(scored_candidate, dict):
            return self._discard_unscored_hitl_attempt(
                parent_sha=parent_sha,
                attempt_dir=recovery.removed_attempt_dir,
                proposal=proposal,
                comment_result=comment_result,
                scorer_result={},
                parent_summary=parent_summary,
                candidate_summary=ScoreSummary(
                    valid=False,
                    source="candidate",
                    error=str(
                        comment_result.get(
                            "error", "Recovered worker did not finalize a scored candidate."
                        )
                    ),
                ),
                terminal_failure=bool(comment_result.get("hitl_terminal_failure")),
            )
        scorer_result = dict(scored_candidate.get("scorer_result") or {})
        trusted_results = scorer_result.get("results") if isinstance(scorer_result, dict) else None
        candidate_summary = self._runtime_score_summary(trusted_results, source="candidate")
        child_sha = str(scored_candidate.get("node_sha", "")).strip()
        reason = str(scored_candidate.get("reason", "")).strip()
        if not child_sha or not reason:
            return self._discard_unscored_hitl_attempt(
                parent_sha=parent_sha,
                attempt_dir=recovery.removed_attempt_dir,
                proposal=proposal,
                comment_result=comment_result,
                scorer_result=scorer_result,
                parent_summary=parent_summary,
                candidate_summary=candidate_summary,
            )
        return self._complete_scored_hitl_attempt(
            iteration=0,
            parent_sha=parent_sha,
            child_sha=child_sha,
            attempt_dir=recovery.removed_attempt_dir,
            proposal=proposal,
            comment_result=comment_result,
            scorer_result=scorer_result,
            parent_summary=parent_summary,
            candidate_summary=candidate_summary,
            accepted=bool(scored_candidate.get("accepted")),
            reason=reason,
        )

    def _frontier_parent_summary(self, parent_sha: str) -> ScoreSummary:
        objective_score = self.hitl_frontier.node(parent_sha).get("objective_score")
        results = objective_score.get("results") if isinstance(objective_score, dict) else None
        return self._runtime_score_summary(results, source="parent")

    @staticmethod
    def _runtime_score_summary(results: Any, *, source: str) -> ScoreSummary:
        """Keep the legacy result shape without interpreting scorer metrics.

        Runtime owns scorer transport and checkpoint integrity. The manager owns
        the research decision, so HITL only requires an object-shaped scorer
        result before forwarding the complete payload for frontier review.
        """
        if isinstance(results, dict):
            return ScoreSummary(valid=True, source=source)
        return ScoreSummary(
            valid=False,
            source=source,
            error="Runtime scorer returned no structured results.",
        )

    def _attempt_history_for(self, parent_sha: str) -> list[Dict[str, Any]]:
        """Return the frontier-owned attempt history for this research direction."""
        return self.hitl_frontier.node(parent_sha)["attempt_history"]

    def _proposal_text_for(self, proposal_idea_id: str) -> str:
        runtime = self._proposal_hitl_runtime()
        for record in reversed(runtime.log.records()):
            if record.get("idea_id") == proposal_idea_id:
                proposal = str(record.get("proposal", "")).strip()
                if proposal:
                    return proposal
                break
        raise RuntimeError(f"HITL proposal idea has no proposal content: {proposal_idea_id}")

    def _discard_unscored_hitl_attempt(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
        proposal: str,
        comment_result: Dict[str, Any],
        scorer_result: Dict[str, Any],
        parent_summary: ScoreSummary,
        candidate_summary: ScoreSummary,
        failure_phase: str = "scoring_recovery",
        failure_reason: Optional[str] = None,
        terminal_failure: bool = False,
    ) -> AutoResearchIterationResult:
        """Restore the prepared base after scoring recovery exhausts its retries."""
        self._abandon_pending_worker_request_for_rollback(
            "The AutoResearch candidate could not be scored and runtime is restoring "
            "its prepared proposal workspace."
        )
        self._retire_temporary_scoring_ref(scorer_result, strict=True)
        self._retire_pending_scoring_ref(strict=True)
        _restore_prepared_checkpoint(
            self.work_dir,
            parent_sha=parent_sha,
            prepared_sha=self._proposal_base_sha(parent_sha),
        )
        remove_public_sealed_paths(self.work_dir)
        _restore_hitl_state_snapshot(self.work_dir, attempt_dir)
        self._reload_manager_after_hitl_restore()
        _rollback_failed_hitl_whiteboard_attempt(
            self.work_dir,
            self._attempt_id(attempt_dir),
        )
        self.hitl_runtime = None
        _remove_hitl_state_snapshot(self.work_dir, attempt_dir)
        clear_hitl_current_attempt_marker(self.work_dir)
        _best_effort_archive_failed_hitl_attempt(
            history_root=self.history.history_root,
            parent_sha=parent_sha,
            attempt_id=self._attempt_id(attempt_dir),
            phase=failure_phase,
            reason=(
                failure_reason
                or candidate_summary.error
                or "Runtime could not obtain a valid objective score."
            ),
            source_attempt_dir=attempt_dir,
        )
        shutil.rmtree(attempt_dir, ignore_errors=True)
        return AutoResearchIterationResult(
            iteration=0,
            parent_sha=parent_sha,
            child_sha=None,
            attempt_dir=attempt_dir,
            accepted=False,
            reason=(
                failure_reason
                or candidate_summary.error
                or "Recovered HITL candidate remained unscorable."
            ),
            proposal=proposal,
            comment_result=comment_result,
            scorer_result=scorer_result,
            parent_summary=parent_summary,
            candidate_summary=candidate_summary,
            attempt_dir_removed=True,
            terminal_failure=terminal_failure,
        )

    def _complete_scored_hitl_attempt(
        self,
        *,
        iteration: int,
        parent_sha: str,
        child_sha: str,
        attempt_dir: Path,
        proposal: str,
        comment_result: Dict[str, Any],
        scorer_result: Dict[str, Any],
        parent_summary: ScoreSummary,
        candidate_summary: ScoreSummary,
        accepted: bool,
        reason: str,
    ) -> AutoResearchIterationResult:
        """Persist a manager-finalized candidate and return the workspace to its owner node."""
        if accepted:
            # The manager decision and objective score apply to this immutable
            # public checkpoint, not to any provider-side writes made after the
            # held finish command was released.
            restore_hitl_frontier_node(self.work_dir, child_sha)
        else:
            self._restore_rejected_candidate_workspace(
                parent_sha=parent_sha,
                attempt_id=self._attempt_id(attempt_dir),
                clean_untracked_public=True,
            )
        self._clear_completed_proposal_preparation(parent_sha)
        _remove_hitl_state_snapshot(self.work_dir, attempt_dir)
        clear_hitl_current_attempt_marker(self.work_dir)
        from core.hitl_runtime_state import HitlRuntimeState

        transition = HitlRuntimeState(self.work_dir).frontier_decision_transition()
        if (
            isinstance(transition, dict)
            and str(transition.get("attempt_id", "")).strip() == attempt_dir.name
            and str(transition.get("candidate_node_sha", "")).strip() == child_sha
        ):
            HitlRuntimeState(self.work_dir).advance_frontier_decision_transition(
                attempt_id=attempt_dir.name,
                candidate_node_sha=child_sha,
                status="completed",
            )
        return AutoResearchIterationResult(
            iteration=iteration,
            parent_sha=parent_sha,
            child_sha=child_sha,
            attempt_dir=attempt_dir,
            accepted=accepted,
            reason=reason,
            proposal=proposal,
            comment_result=comment_result,
            scorer_result=scorer_result,
            parent_summary=parent_summary,
            candidate_summary=candidate_summary,
        )

    def _commit_frontier_decision(
        self,
        *,
        runtime: HitlRuntime,
        parent_node_sha: Optional[str] = None,
        attempt_id: Optional[str] = None,
        candidate_node_sha: Optional[str] = None,
        proposal_idea_id: Optional[str] = None,
        proposal_type: Optional[str] = None,
        objective_score: Optional[Dict[str, Any]] = None,
        scorer_result: Optional[Dict[str, Any]] = None,
        candidate_summary: Optional[ScoreSummary] = None,
        accepted: Optional[bool] = None,
        reason: Optional[str] = None,
        transition: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Commit one manager frontier decision through a durable step record."""
        if transition is None:
            transition = self._prepare_frontier_decision(
                parent_node_sha=parent_node_sha,
                attempt_id=attempt_id,
                candidate_node_sha=candidate_node_sha,
                proposal_idea_id=proposal_idea_id,
                proposal_type=proposal_type,
                objective_score=objective_score,
                scorer_result=scorer_result,
                candidate_summary=candidate_summary,
                accepted=accepted,
                reason=reason,
            )
        response = _commit_persisted_frontier_decision(self.work_dir, transition)
        scored_candidate = response["scored_candidate"]
        runtime.set_scored_candidate(scored_candidate)
        return response

    def _retire_temporary_scoring_ref(
        self,
        scorer_result: Dict[str, Any],
        *,
        strict: bool,
    ) -> None:
        _retire_temporary_scoring_ref(self.work_dir, scorer_result, strict=strict)

    def _retire_pending_scoring_ref(self, *, strict: bool) -> None:
        """Retire all private scorer refs named by the active runtime state."""
        state = HitlRuntimeState(self.work_dir)
        _retire_runtime_scoring_refs(self.work_dir, state, strict=strict)

    def _prepare_frontier_decision(
        self,
        *,
        parent_node_sha: Optional[str],
        attempt_id: Optional[str],
        candidate_node_sha: Optional[str],
        proposal_idea_id: Optional[str],
        proposal_type: Optional[str],
        objective_score: Optional[Dict[str, Any]],
        scorer_result: Optional[Dict[str, Any]],
        candidate_summary: Optional[ScoreSummary],
        accepted: Optional[bool],
        reason: Optional[str],
    ) -> Dict[str, Any]:
        """Persist a manager decision before its idempotent frontier commit."""
        if not all(
            [
                parent_node_sha,
                attempt_id,
                candidate_node_sha,
                proposal_idea_id,
                proposal_type,
                isinstance(objective_score, dict),
                isinstance(scorer_result, dict),
                candidate_summary is not None,
                accepted is not None,
                reason,
            ]
        ):
            raise RuntimeError("Frontier decision is missing runtime-owned candidate data.")
        state = HitlRuntimeState(self.work_dir)
        pending = state.pending_worker_command() or {}
        isolated = pending.get("isolated_scoring")
        artifact_snapshot_id = (
            str(isolated.get("artifact_snapshot_id", "")).strip()
            if isinstance(isolated, dict)
            else ""
        )
        if not artifact_snapshot_id and hitl_artifact_contract_path(
            self.work_dir
        ).is_file():
            raise RuntimeError(
                "Frontier decision is missing the candidate artifact snapshot."
            )
        return state.begin_frontier_decision_transition(
            {
                "request_key": str(pending.get("request_key", "")).strip(),
                "parent_node_sha": str(parent_node_sha),
                "attempt_id": str(attempt_id),
                "candidate_node_sha": str(candidate_node_sha),
                "proposal_idea_id": str(proposal_idea_id),
                "proposal_type": str(proposal_type),
                "objective_score": objective_score,
                "scorer_result": scorer_result,
                "candidate_summary": candidate_summary.as_dict(),
                **(
                    {"artifact_snapshot_id": artifact_snapshot_id}
                    if artifact_snapshot_id
                    else {}
                ),
                "accepted": bool(accepted),
                "reason": str(reason),
                "plan_text": self._read_experiment_plan(),
            }
        )

    def run_iteration(
        self,
        iteration: int,
        parent_sha: str,
        *,
        resume_attempt_dir: Optional[Path] = None,
        proposal_base_sha: Optional[str] = None,
        new_attempt_dir: Optional[Path] = None,
    ) -> AutoResearchIterationResult:
        """Run one proposal/comment/scorer/checkpoint/compare attempt."""
        proposal_base_sha = proposal_base_sha or self._proposal_base_sha(parent_sha)
        if not self.checkpoints.checkpoint_exists(proposal_base_sha):
            raise RuntimeError("Proposal workspace checkpoint does not exist.")
        if resume_attempt_dir is None and self.checkpoints.current_sha() != proposal_base_sha:
            _restore_prepared_checkpoint(
                self.work_dir,
                parent_sha=parent_sha,
                prepared_sha=proposal_base_sha,
            )
        parent_summary = self._frontier_parent_summary(parent_sha)

        attempt_history = self._attempt_history_for(parent_sha)
        attempt_dir = (
            Path(resume_attempt_dir)
            if resume_attempt_dir is not None
            else (
                Path(new_attempt_dir)
                if new_attempt_dir is not None
                else self.history.next_attempt_dir(parent_sha)
            )
        )
        attempt_marker = self._attempt_id(attempt_dir)
        attempt_id = attempt_dir.name
        if resume_attempt_dir is None:
            attempt_marker = _begin_hitl_autoresearch_attempt_state(self.work_dir, attempt_dir)
        else:
            expected_marker = _attempt_marker_for_dir(attempt_dir)
            if read_hitl_current_attempt_marker(self.work_dir) != expected_marker:
                raise RuntimeError("Recovered proposal preparation is not the active attempt.")
            if not HitlGitStateStore(self.work_dir).has_autoresearch_hitl_attempt_boundary(
                expected_marker
            ):
                raise RuntimeError("Recovered proposal preparation has no rollback boundary.")
            if not HitlGitStateStore(
                self.work_dir
            ).has_hitl_autoresearch_whiteboard_attempt_boundary(expected_marker):
                raise RuntimeError(
                    "Recovered proposal preparation has no whiteboard rollback boundary."
                )
            if parent_sha != self.hitl_frontier.state()["selected_frontier_node_sha"]:
                raise RuntimeError("Recovered proposal preparation no longer matches the frontier.")
            attempt_marker = expected_marker

        sealed_scoring: Dict[str, Optional[Path]] = {"path": None}
        proposal = ""
        proposal_idea_id = ""
        comment_result: Dict[str, Any] = {}
        pre_scoring_error: Optional[str] = None
        terminal_failure = False
        try:
            # Rule maker establishes the evaluator authority. Every later HITL
            # attempt must reuse that sealed payload, never replace it with
            # files a worker happened to create in the public workspace. Keep
            # this inside the physical-attempt transaction so a violation is
            # archived and cleaned like every other invalid attempt.
            sealed_path = seal_scoring_files(self.work_dir, immutable=True)
            if sealed_path is None:
                existing_sealed_path = sealed_dir_for(self.work_dir)
                sealed_path = existing_sealed_path if existing_sealed_path.is_dir() else None
            sealed_scoring["path"] = sealed_path
            proposal_mode = self._proposal_mode_config_for_attempt(
                parent_sha=parent_sha,
                attempt_dir=attempt_dir,
            )
            recovered_proposal = (
                self._recover_admitted_proposal_for_planning(
                    parent_sha=parent_sha,
                    attempt_dir=attempt_dir,
                )
                if resume_attempt_dir is not None
                else None
            )
            if recovered_proposal is not None:
                proposal, proposal_idea_id = recovered_proposal
            elif proposal_mode.mode == INDEPENDENT_RANKED_PROPOSAL_MODE:
                proposal, proposal_idea_id = self._run_ranked_proposal_admission_loop(
                    parent_sha=parent_sha,
                    attempt_dir=attempt_dir,
                    attempt_history=attempt_history,
                )
            elif proposal_mode.mode == COLLABORATIVE_PROPOSAL_MODE:
                proposal, proposal_idea_id = (
                    self._run_collaborative_proposal_admission_loop(
                        parent_sha=parent_sha,
                        attempt_dir=attempt_dir,
                        attempt_history=attempt_history,
                    )
                )
            else:
                proposal, proposal_idea_id = self._run_proposal_admission_loop(
                    parent_sha=parent_sha,
                    attempt_dir=attempt_dir,
                    attempt_history=attempt_history,
                )
            self._run_collaborative_planning_if_configured(
                parent_sha=parent_sha,
                attempt_dir=attempt_dir,
                admitted_proposal_idea_id=proposal_idea_id,
            )
            comment_result = self._run_candidate_with_planning_reopens(
                proposal=proposal,
                proposal_idea_id=proposal_idea_id,
                parent_node_id=parent_sha,
                attempt_id=attempt_id,
                attempt_dir=attempt_dir,
                sealed_scoring=sealed_scoring,
            )
            if not comment_result.get("success"):
                error_type = (
                    HitlTerminalRuntimeError
                    if comment_result.get("hitl_terminal_failure")
                    else RuntimeError
                )
                raise error_type(
                    comment_result.get("error")
                    or "AutoResearch HITL candidate experiment failed before scoring."
                )
        except HitlRunStopRequested:
            raise
        except Exception as e:
            terminal_failure = isinstance(e, HitlTerminalRuntimeError)
            transition = HitlRuntimeState(self.work_dir).frontier_decision_transition()
            if (
                isinstance(transition, dict)
                and str(transition.get("attempt_id", "")).strip() == attempt_id
                and str(transition.get("status", "prepared"))
                in {"idea_logged", "frontier_finalized", "mirrored"}
            ):
                raise HitlFrontierPublicationPendingError(
                    "HITL frontier publication stopped after a durable side effect. "
                    "The transition was preserved; rerun HITL continuation to resume it."
                ) from e
            pre_scoring_error = str(e)
            comment_result = {
                "success": False,
                "error": f"AutoResearch proposal/comment stage failed: {e}",
            }
        if pre_scoring_error is not None:
            candidate_summary = ScoreSummary(
                valid=False,
                source="candidate",
                error=f"AutoResearch proposal/comment stage failed: {pre_scoring_error}",
            )
            self._abandon_pending_worker_request_for_rollback(
                "The AutoResearch attempt failed before scoring and runtime is restoring "
                "its prepared proposal workspace."
            )
            self._retire_pending_scoring_ref(strict=True)
            _restore_prepared_checkpoint(
                self.work_dir,
                parent_sha=parent_sha,
                prepared_sha=proposal_base_sha,
            )
            remove_public_sealed_paths(self.work_dir)
            _restore_hitl_state_snapshot(self.work_dir, attempt_dir)
            self._reload_manager_after_hitl_restore()
            _rollback_failed_hitl_whiteboard_attempt(self.work_dir, attempt_marker)
            self.hitl_runtime = None
            _remove_hitl_state_snapshot(self.work_dir, attempt_dir)
            clear_hitl_current_attempt_marker(self.work_dir)
            _best_effort_archive_failed_hitl_attempt(
                history_root=self.history.history_root,
                parent_sha=parent_sha,
                attempt_id=attempt_marker,
                phase="proposal_or_execution",
                reason=candidate_summary.error or "HITL attempt failed before scoring.",
                source_attempt_dir=attempt_dir,
            )
            shutil.rmtree(attempt_dir, ignore_errors=True)
            return AutoResearchIterationResult(
                iteration=iteration,
                parent_sha=parent_sha,
                child_sha=None,
                attempt_dir=attempt_dir,
                accepted=False,
                reason=candidate_summary.error or "AutoResearch HITL attempt failed.",
                proposal=proposal,
                comment_result=comment_result,
                scorer_result={},
                parent_summary=parent_summary,
                candidate_summary=candidate_summary,
                attempt_dir_removed=True,
                terminal_failure=terminal_failure,
            )

        scored_candidate = comment_result.get("scored_candidate")
        if not isinstance(scored_candidate, dict):
            candidate_summary = ScoreSummary(
                valid=False,
                source="candidate",
                error="HITL worker finished without a runtime-scored candidate decision.",
            )
            scorer_result = {}
            child_sha = None
            accepted = False
            reason = candidate_summary.error
        else:
            child_sha = str(scored_candidate.get("node_sha", "")).strip() or None
            scorer_result = dict(scored_candidate.get("scorer_result") or {})
            candidate_summary_data = scored_candidate.get("candidate_summary")
            candidate_summary = (
                ScoreSummary(**candidate_summary_data)
                if isinstance(candidate_summary_data, dict)
                else ScoreSummary(
                    valid=False,
                    source="candidate",
                    error="Runtime candidate scoring summary was missing.",
                )
            )
            accepted = bool(scored_candidate.get("accepted"))
            reason = str(scored_candidate.get("reason", "")).strip()
            if child_sha is None or not reason:
                accepted = False
                reason = reason or "Runtime candidate scoring/finalization was incomplete."

        if child_sha is None:
            self._abandon_pending_worker_request_for_rollback(
                "The AutoResearch candidate did not finalize and runtime is restoring "
                "its prepared proposal workspace."
            )
            self._retire_temporary_scoring_ref(scorer_result, strict=True)
            self._retire_pending_scoring_ref(strict=True)
            _restore_prepared_checkpoint(
                self.work_dir,
                parent_sha=parent_sha,
                prepared_sha=proposal_base_sha,
            )
            remove_public_sealed_paths(self.work_dir)
            _restore_hitl_state_snapshot(self.work_dir, attempt_dir)
            self._reload_manager_after_hitl_restore()
            _rollback_failed_hitl_whiteboard_attempt(
                self.work_dir,
                attempt_marker,
            )
            self.hitl_runtime = None
            _remove_hitl_state_snapshot(self.work_dir, attempt_dir)
            clear_hitl_current_attempt_marker(self.work_dir)
            _best_effort_archive_failed_hitl_attempt(
                history_root=self.history.history_root,
                parent_sha=parent_sha,
                attempt_id=attempt_marker,
                phase="frontier_publication",
                reason=reason or "Runtime could not publish a scored HITL candidate.",
                source_attempt_dir=attempt_dir,
            )
            shutil.rmtree(attempt_dir, ignore_errors=True)
            return AutoResearchIterationResult(
                iteration=iteration,
                parent_sha=parent_sha,
                child_sha=None,
                attempt_dir=attempt_dir,
                accepted=False,
                reason=reason,
                proposal=proposal,
                comment_result=comment_result,
                scorer_result=scorer_result,
                parent_summary=parent_summary,
                candidate_summary=candidate_summary,
                attempt_dir_removed=True,
            )

        return self._complete_scored_hitl_attempt(
            iteration=iteration,
            parent_sha=parent_sha,
            child_sha=child_sha,
            attempt_dir=attempt_dir,
            proposal=proposal,
            comment_result=comment_result,
            scorer_result=scorer_result,
            parent_summary=parent_summary,
            candidate_summary=candidate_summary,
            accepted=accepted,
            reason=reason,
        )

    def _run_proposal_admission_loop(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
        attempt_history: list[Dict[str, Any]],
        allow_discussion_reopen: bool = False,
    ) -> tuple[str, str] | Dict[str, str]:
        runtime = self._proposal_hitl_runtime()
        self._prepare_proposal_owner_tool_context(
            runtime,
            parent_sha=parent_sha,
            attempt_dir=attempt_dir,
            proposal_review_path=attempt_dir / "proposal_review.json",
        )
        try:
            runtime.register_worker_prompt(
                "Generate one proposal and submit it through hitl-submit-proposal."
            )
            proposal_result = self._call_proposal_generator(
                parent_sha=parent_sha,
                attempt_dir=attempt_dir,
                attempt_history=attempt_history,
                env_extra=runtime.idea_tool_env(),
            )
            _raise_if_hitl_worker_stopped(proposal_result)
            submission = runtime.proposal_submit_result_after_worker_exit(
                proposal_result,
                worker_name="AutoResearch proposal generator",
            )
            _raise_if_hitl_worker_stopped(proposal_result)
            while submission.get("replacement"):
                _raise_if_hitl_worker_stopped(proposal_result)
                proposal_result = self._call_proposal_generator(
                    parent_sha=parent_sha,
                    attempt_dir=attempt_dir,
                    attempt_history=attempt_history,
                    prompt_suffix=str(submission["prompt_block"]),
                    env_extra=runtime.idea_tool_env(),
                )
                _raise_if_hitl_worker_stopped(proposal_result)
                submission = runtime.proposal_submit_result_after_worker_exit(
                    proposal_result,
                    worker_name="AutoResearch proposal generator",
                )
                _raise_if_hitl_worker_stopped(proposal_result)
            if submission.get("reopen_discussion"):
                if not allow_discussion_reopen:
                    raise RuntimeError(
                        "Proposal discussion reopening is unavailable in this proposal mode."
                    )
                return runtime.prepare_proposal_discussion_reopen_transfer(
                    str(submission.get("reopen_record_id", ""))
                )
        finally:
            runtime.clear_idea_tool_context()
        if submission.get("status") != "approved":
            error_type = (
                HitlTerminalRuntimeError
                if submission.get("hitl_terminal_failure")
                else RuntimeError
            )
            raise error_type(str(submission.get("error", "HITL proposal admission failed.")))
        proposal = str(submission.get("proposal", "")).strip()
        proposal_idea_id = str(submission.get("proposal_idea_id", "")).strip()
        if not proposal or not proposal_idea_id:
            raise RuntimeError("HITL proposal admission did not return an approved proposal.")
        return proposal, proposal_idea_id

    def _capture_ranked_proposal_boundary(
        self,
        *,
        parent_sha: str,
        preparation_attempt_id: str,
    ) -> Callable[[], Dict[str, Any]]:
        """Capture the one read-only boundary shared by a ranked proposal round."""

        from core.hitl_paths import HITL_WHITEBOARD_RELATIVE_PATH
        from core.hitl_workspace_guard import HitlWorkspaceWriteGuard

        action = HitlRuntimeState(self.work_dir).snapshot().get("next_autoresearch_action")
        if (
            not isinstance(action, dict)
            or action.get("kind") != "prepare_proposal"
            or action.get("status") != "resolved"
            or str(action.get("parent_node_sha", "")).strip() != parent_sha
            or str(action.get("attempt_id", "")).strip() != preparation_attempt_id
        ):
            raise RuntimeError(
                "Independent-ranked proposal generation requires its resolved preparation."
            )
        scope = action.get("workspace_fingerprint_scope")
        expected_fingerprint = str(action.get("workspace_fingerprint", "")).strip()
        current_fingerprint = HitlWorkspaceWriteGuard.public_fingerprint(
            self.work_dir,
            scope=scope,
        )
        if not expected_fingerprint or current_fingerprint != expected_fingerprint:
            raise RuntimeError(
                "Prepared proposal workspace no longer matches its approved boundary."
            )
        public_guard = HitlWorkspaceWriteGuard.capture_public(
            self.work_dir,
            scope=scope,
        )
        whiteboard_guard = HitlWorkspaceWriteGuard.capture_paths(
            self.work_dir,
            [HITL_WHITEBOARD_RELATIVE_PATH.as_posix()],
        )

        def require_unchanged() -> Dict[str, Any]:
            issues = []
            for validation in (
                public_guard.require_unchanged(),
                whiteboard_guard.require_unchanged(),
            ):
                if not bool(validation.get("valid")):
                    raw_issues = validation.get("issues", [])
                    issues.extend(
                        str(issue)
                        for issue in (
                            raw_issues if isinstance(raw_issues, list) else [raw_issues]
                        )
                        if str(issue).strip()
                    )
            return {"valid": not issues, "issues": issues}

        return require_unchanged

    def _proposal_mode_config_for_attempt(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
    ) -> ProposalModeConfig:
        """Resolve proposal policy from durable state before launch policy."""

        state = HitlRuntimeState(self.work_dir)
        action = state.snapshot().get("next_autoresearch_action")
        if not isinstance(action, dict):
            return getattr(
                self,
                "proposal_mode_config",
                ProposalModeConfig(mode="single"),
            )

        existing_discussion = action.get("proposal_discussion")
        existing_round = action.get("proposal_round")
        if existing_discussion is not None and existing_round is not None:
            raise RuntimeError(
                "Proposal preparation cannot own ranked and collaborative state together."
            )
        if existing_discussion is not None:
            session = state.proposal_discussion_snapshot(
                parent_node_sha=parent_sha,
                preparation_attempt_id=str(action.get("attempt_id", "")).strip(),
                candidate_attempt_id=Path(attempt_dir).name,
            )
            return normalize_proposal_mode_config(
                COLLABORATIVE_PROPOSAL_MODE,
                participant_count=session.get("participant_count"),
                discussion_rounds=session.get("max_response_rounds"),
            )
        if existing_round is None:
            return getattr(
                self,
                "proposal_mode_config",
                ProposalModeConfig(mode="single"),
            )

        if not isinstance(existing_round, dict):
            raise RuntimeError("Ranked proposal round state is invalid.")
        round_ordinal = existing_round.get("round_ordinal")
        if isinstance(round_ordinal, bool) or not isinstance(round_ordinal, int):
            raise RuntimeError("Ranked proposal round state is invalid.")
        round_state = state.proposal_round_snapshot(
            parent_node_sha=parent_sha,
            preparation_attempt_id=str(action.get("attempt_id", "")).strip(),
            candidate_attempt_id=Path(attempt_dir).name,
            round_ordinal=round_ordinal,
        )
        return normalize_proposal_mode_config(
            INDEPENDENT_RANKED_PROPOSAL_MODE,
            proposer_count=round_state.get("proposer_count"),
            reviewer_count=round_state.get("reviewer_count"),
        )

    def _begin_or_resume_ranked_proposal_round(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
    ) -> Dict[str, Any]:
        """Open round one on the current live workspace, or resume its durable round."""

        from core.hitl_workspace_guard import HitlWorkspaceWriteGuard

        owner = self._proposal_hitl_runtime()
        state = HitlRuntimeState(self.work_dir)
        action = state.snapshot().get("next_autoresearch_action")
        if not isinstance(action, dict):
            raise RuntimeError("Ranked proposer stage has no proposal preparation state.")
        preparation_attempt_id = str(action.get("attempt_id", "")).strip()
        existing_round = action.get("proposal_round")
        if existing_round is not None:
            if not isinstance(existing_round, dict):
                raise RuntimeError("Ranked proposal round state is invalid.")
            round_ordinal = existing_round.get("round_ordinal")
            if isinstance(round_ordinal, bool) or not isinstance(round_ordinal, int):
                raise RuntimeError("Ranked proposal round state is invalid.")
            return state.proposal_round_snapshot(
                parent_node_sha=parent_sha,
                preparation_attempt_id=preparation_attempt_id,
                candidate_attempt_id=attempt_dir.name,
                round_ordinal=round_ordinal,
            )

        config = self.proposal_mode_config
        if config.mode != INDEPENDENT_RANKED_PROPOSAL_MODE:
            raise RuntimeError("Ranked proposer stage requires independent-ranked mode.")
        if config.proposer_count is None or config.reviewer_count is None:
            raise RuntimeError("Ranked proposer stage requires proposer and reviewer counts.")

        idea_numbers = [
            int(idea_id[1:])
            for record in owner.log.records()
            if (idea_id := str(record.get("idea_id", "")).strip()).startswith("I")
            and idea_id[1:].isdigit()
        ]
        workspace_fingerprint = HitlWorkspaceWriteGuard.public_fingerprint(
            self.work_dir,
            scope=action.get("workspace_fingerprint_scope"),
        )
        return state.begin_proposal_round(
            parent_node_sha=parent_sha,
            preparation_attempt_id=preparation_attempt_id,
            candidate_attempt_id=attempt_dir.name,
            workspace_fingerprint=workspace_fingerprint,
            base_idea_number=max(idea_numbers, default=0),
            proposer_count=config.proposer_count,
            reviewer_count=config.reviewer_count,
        )

    def _new_ranked_task_runtime(self, task_id: str) -> HitlRuntime:
        """Create one isolated tool runtime for one ranked proposal task."""

        owner = self._proposal_hitl_runtime()
        return HitlRuntime(
            self.work_dir,
            "experiment_runner",
            channel=owner.channel,
            manager=owner.manager,
            use_hitl_autoresearch_whiteboard=True,
            hitl_mode=self.hitl_mode,
            tool_scope=task_id,
        )

    def _begin_or_resume_proposal_discussion(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
    ) -> Dict[str, Any]:
        """Open one discussion on the restored prepared workspace, or resume it."""

        from core.hitl_workspace_guard import HitlWorkspaceWriteGuard

        owner = self._proposal_hitl_runtime()
        state = HitlRuntimeState(self.work_dir)
        action = state.snapshot().get("next_autoresearch_action")
        if (
            not isinstance(action, dict)
            or action.get("kind") != "prepare_proposal"
            or action.get("status") != "resolved"
            or str(action.get("parent_node_sha", "")).strip() != parent_sha
        ):
            raise RuntimeError(
                "Collaborative proposal generation requires its resolved preparation."
            )
        preparation_attempt_id = str(action.get("attempt_id", "")).strip()
        existing = action.get("proposal_discussion")
        if existing is not None:
            return state.proposal_discussion_snapshot(
                parent_node_sha=parent_sha,
                preparation_attempt_id=preparation_attempt_id,
                candidate_attempt_id=attempt_dir.name,
            )
        if action.get("proposal_round") is not None:
            raise RuntimeError(
                "Proposal preparation cannot own ranked and collaborative state together."
            )
        config = self.proposal_mode_config
        if (
            config.mode != COLLABORATIVE_PROPOSAL_MODE
            or config.participant_count is None
            or config.discussion_rounds is None
        ):
            raise RuntimeError("Collaborative proposer stage requires its configured bounds.")
        scope = action.get("workspace_fingerprint_scope")
        current_fingerprint = HitlWorkspaceWriteGuard.public_fingerprint(
            self.work_dir,
            scope=scope,
        )

        attempt_marker = self._attempt_id(attempt_dir)
        git_state = HitlGitStateStore(self.work_dir)
        whiteboard_boundary_sha = (
            git_state.hitl_autoresearch_whiteboard_attempt_boundary_sha(
                attempt_marker
            )
        )
        if not git_state.hitl_autoresearch_whiteboard_matches_commit(
            whiteboard_boundary_sha
        ):
            raise RuntimeError(
                "Collaborative proposal discussion does not match its whiteboard boundary."
            )
        idea_numbers = [
            int(idea_id[1:])
            for record in owner.log.records()
            if (idea_id := str(record.get("idea_id", "")).strip()).startswith("I")
            and idea_id[1:].isdigit()
        ]
        return state.begin_proposal_discussion(
            parent_node_sha=parent_sha,
            preparation_attempt_id=preparation_attempt_id,
            candidate_attempt_id=attempt_dir.name,
            workspace_fingerprint=current_fingerprint,
            base_idea_number=max(idea_numbers, default=0),
            whiteboard_boundary_sha=whiteboard_boundary_sha,
            participant_count=int(config.participant_count),
            max_response_rounds=int(config.discussion_rounds),
        )

    def _run_collaborative_planning_if_configured(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
        admitted_proposal_idea_id: str,
    ) -> None:
        """Enter the durable planning session after one proposal admission."""

        action = HitlRuntimeState(self.work_dir).snapshot().get(
            "next_autoresearch_action"
        )
        if not isinstance(action, dict) or (
            action.get("planning_discussion") is None
            and action.get(PENDING_PLANNING_POLICY_FIELD) is None
        ):
            return
        self._run_collaborative_planning_discussion(
            parent_sha=parent_sha,
            attempt_dir=attempt_dir,
            admitted_proposal_idea_id=admitted_proposal_idea_id,
        )

    def _recover_admitted_proposal_for_planning(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
    ) -> Optional[Tuple[str, str]]:
        """Resume the durable proposal-to-planning handoff after interruption."""

        from core.hitl_workspace_guard import HitlWorkspaceWriteGuard

        state = HitlRuntimeState(self.work_dir)
        action = state.snapshot().get("next_autoresearch_action")
        if not isinstance(action, dict) or (
            action.get("planning_discussion") is None
            and action.get(PENDING_PLANNING_POLICY_FIELD) is None
        ):
            return None
        preparation_attempt_id = str(action.get("attempt_id", "")).strip()
        if (
            action.get("kind") != "prepare_proposal"
            or action.get("status") != "resolved"
            or str(action.get("parent_node_sha", "")).strip() != parent_sha
            or not preparation_attempt_id
        ):
            raise RuntimeError(
                "Collaborative planning recovery does not match its proposal preparation."
            )

        session = None
        if action.get("planning_discussion") is not None:
            session = state.planning_discussion_snapshot(
                parent_node_sha=parent_sha,
                preparation_attempt_id=preparation_attempt_id,
                candidate_attempt_id=attempt_dir.name,
            )
            proposal_id = str(session.get("admitted_proposal_idea_id", "")).strip()
        else:
            command = state.pending_worker_command()
            response = command.get("response") if isinstance(command, dict) else None
            if (
                not isinstance(command, dict)
                or command.get("kind") != "proposal"
                or command.get("pipeline_stage") != "experiment_runner"
                or command.get("status") != "resolved"
                or not isinstance(response, dict)
                or response.get("status") != "approved"
            ):
                return None
            proposal_id = str(command.get("proposal_idea_id", "")).strip()

        proposal_records = [
            record
            for record in self._proposal_hitl_runtime().log.records()
            if record.get("idea_id") == proposal_id
        ]
        if len(proposal_records) != 1:
            raise RuntimeError(
                "Collaborative planning recovery requires one admitted proposal record."
            )
        proposal_record = proposal_records[0]
        proposal = str(proposal_record.get("proposal", "")).strip()
        if (
            proposal_record.get("idea_type") != "proposal"
            or proposal_record.get("parent_node_id") != parent_sha
            or proposal_record.get("attempt_id") != attempt_dir.name
            or not proposal
        ):
            raise RuntimeError(
                "Collaborative planning recovery found a stale admitted proposal record."
            )

        if session is None:
            scope = action.get("workspace_fingerprint_scope")
            expected_fingerprint = str(action.get("workspace_fingerprint", "")).strip()
            observed_fingerprint = HitlWorkspaceWriteGuard.public_fingerprint(
                self.work_dir,
                scope=scope,
            )
            if not expected_fingerprint or observed_fingerprint != expected_fingerprint:
                raise RuntimeError(
                    "Collaborative planning recovery no longer matches its approved workspace."
                )
            state.settle_approved_proposal_handoff_for_planning(
                parent_node_sha=parent_sha,
                preparation_attempt_id=preparation_attempt_id,
                candidate_attempt_id=attempt_dir.name,
                admitted_proposal_idea_id=proposal_id,
            )
        return proposal, proposal_id

    def _begin_or_resume_planning_discussion(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
        admitted_proposal_idea_id: str,
    ) -> Dict[str, Any]:
        """Commit the post-admission planning boundary, or resume that session."""

        from core.hitl_workspace_guard import HitlWorkspaceWriteGuard

        state = HitlRuntimeState(self.work_dir)
        action = state.snapshot().get("next_autoresearch_action")
        if (
            not isinstance(action, dict)
            or action.get("kind") != "prepare_proposal"
            or action.get("status") != "resolved"
            or str(action.get("parent_node_sha", "")).strip() != parent_sha
        ):
            raise RuntimeError(
                "Collaborative planning requires its resolved proposal preparation."
            )
        preparation_attempt_id = str(action.get("attempt_id", "")).strip()
        existing = action.get("planning_discussion")
        if existing is not None:
            return state.planning_discussion_snapshot(
                parent_node_sha=parent_sha,
                preparation_attempt_id=preparation_attempt_id,
                candidate_attempt_id=attempt_dir.name,
            )

        owner = self._proposal_hitl_runtime()
        owner.require_scoped_task_session_boundary()
        proposal_id = str(admitted_proposal_idea_id).strip()
        proposal_record = next(
            (
                record
                for record in owner.log.records()
                if record.get("idea_id") == proposal_id
            ),
            None,
        )
        if (
            not isinstance(proposal_record, dict)
            or proposal_record.get("idea_type") != "proposal"
            or proposal_record.get("parent_node_id") != parent_sha
            or proposal_record.get("attempt_id") != attempt_dir.name
        ):
            raise RuntimeError(
                "Collaborative planning requires the admitted proposal record for this attempt."
            )

        scope = action.get("workspace_fingerprint_scope")
        workspace_fingerprint = HitlWorkspaceWriteGuard.public_fingerprint(
            self.work_dir,
            scope=scope,
        )
        git_state = HitlGitStateStore(self.work_dir)
        whiteboard_boundary_sha = git_state.hitl_autoresearch_whiteboard_history_sha()
        if not git_state.hitl_autoresearch_whiteboard_matches_commit(
            whiteboard_boundary_sha
        ):
            raise RuntimeError(
                "Collaborative planning does not match its current whiteboard boundary."
            )
        idea_numbers = [
            int(idea_id[1:])
            for record in owner.log.records()
            if (idea_id := str(record.get("idea_id", "")).strip()).startswith("I")
            and idea_id[1:].isdigit()
        ]
        return state.begin_planning_discussion(
            parent_node_sha=parent_sha,
            preparation_attempt_id=preparation_attempt_id,
            candidate_attempt_id=attempt_dir.name,
            admitted_proposal_idea_id=proposal_id,
            workspace_fingerprint=workspace_fingerprint,
            workspace_fingerprint_scope=scope,
            whiteboard_boundary_sha=whiteboard_boundary_sha,
            base_idea_number=max(idea_numbers, default=0),
        )

    def _capture_proposal_discussion_boundary(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
        session: Dict[str, Any],
    ) -> Callable[[], Dict[str, Any]]:
        """Capture the public workspace and exact retained whiteboard boundary."""

        from core.hitl_workspace_guard import HitlWorkspaceWriteGuard

        action = HitlRuntimeState(self.work_dir).snapshot().get(
            "next_autoresearch_action"
        )
        if (
            not isinstance(action, dict)
            or action.get("kind") != "prepare_proposal"
            or action.get("status") != "resolved"
            or str(action.get("parent_node_sha", "")).strip() != parent_sha
            or str(action.get("attempt_id", "")).strip() == ""
        ):
            raise RuntimeError(
                "Collaborative proposal discussion requires its resolved preparation."
            )
        state = HitlRuntimeState(self.work_dir)
        durable = state.proposal_discussion_snapshot(
            parent_node_sha=parent_sha,
            preparation_attempt_id=str(action["attempt_id"]),
            candidate_attempt_id=attempt_dir.name,
        )
        if durable != session:
            raise RuntimeError("Collaborative proposal discussion state changed unexpectedly.")
        scope = action.get("workspace_fingerprint_scope")
        expected_fingerprint = str(action.get("workspace_fingerprint", "")).strip()
        current_fingerprint = HitlWorkspaceWriteGuard.public_fingerprint(
            self.work_dir,
            scope=scope,
        )
        if not expected_fingerprint or current_fingerprint != expected_fingerprint:
            raise RuntimeError(
                "Prepared proposal workspace no longer matches its approved boundary."
            )
        public_guard = HitlWorkspaceWriteGuard.capture_public(
            self.work_dir,
            scope=scope,
        )
        whiteboard_sha = str(session.get("whiteboard_boundary_sha", "")).strip()

        def require_unchanged() -> Dict[str, Any]:
            issues: list[str] = []
            public_validation = public_guard.require_unchanged()
            if not bool(public_validation.get("valid")):
                raw = public_validation.get("issues", [])
                issues.extend(
                    str(item)
                    for item in (raw if isinstance(raw, list) else [raw])
                    if str(item).strip()
                )
            git_state = HitlGitStateStore(self.work_dir)
            if not git_state.hitl_autoresearch_whiteboard_history_contains(
                whiteboard_sha
            ):
                issues.append(
                    "The discussion whiteboard boundary is no longer in canonical history."
                )
            elif not git_state.hitl_autoresearch_whiteboard_matches_commit(
                whiteboard_sha
            ):
                issues.append(
                    "The live whiteboard no longer matches the discussion boundary."
                )
            return {"valid": not issues, "issues": issues}

        initial = require_unchanged()
        if not bool(initial.get("valid")):
            raise RuntimeError(
                "Collaborative proposal discussion boundary is invalid: "
                + "; ".join(str(item) for item in initial.get("issues", []))
            )
        return require_unchanged

    def _capture_planning_discussion_boundary(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
        session: Dict[str, Any],
    ) -> Callable[[], Dict[str, Any]]:
        """Capture the session-owned read-only planning boundary."""

        from core.hitl_workspace_guard import HitlWorkspaceWriteGuard

        action = HitlRuntimeState(self.work_dir).snapshot().get(
            "next_autoresearch_action"
        )
        if (
            not isinstance(action, dict)
            or action.get("kind") != "prepare_proposal"
            or action.get("status") != "resolved"
            or str(action.get("parent_node_sha", "")).strip() != parent_sha
            or not str(action.get("attempt_id", "")).strip()
        ):
            raise RuntimeError(
                "Collaborative planning requires its resolved proposal preparation."
            )
        durable = HitlRuntimeState(self.work_dir).planning_discussion_snapshot(
            parent_node_sha=parent_sha,
            preparation_attempt_id=str(action["attempt_id"]),
            candidate_attempt_id=attempt_dir.name,
        )
        if durable != session:
            raise RuntimeError(
                "Collaborative planning discussion state changed unexpectedly."
            )
        scope = session.get("workspace_fingerprint_scope")
        expected_fingerprint = str(session.get("workspace_fingerprint", "")).strip()
        current_fingerprint = HitlWorkspaceWriteGuard.public_fingerprint(
            self.work_dir,
            scope=scope,
        )
        if not expected_fingerprint or current_fingerprint != expected_fingerprint:
            raise RuntimeError(
                "Planning workspace no longer matches its admitted proposal boundary."
            )
        public_guard = HitlWorkspaceWriteGuard.capture_public(
            self.work_dir,
            scope=scope,
        )
        whiteboard_sha = str(session.get("whiteboard_boundary_sha", "")).strip()

        def require_unchanged() -> Dict[str, Any]:
            issues: list[str] = []
            public_validation = public_guard.require_unchanged()
            if not bool(public_validation.get("valid")):
                raw = public_validation.get("issues", [])
                issues.extend(
                    str(item)
                    for item in (raw if isinstance(raw, list) else [raw])
                    if str(item).strip()
                )
            git_state = HitlGitStateStore(self.work_dir)
            if not git_state.hitl_autoresearch_whiteboard_history_contains(
                whiteboard_sha
            ):
                issues.append(
                    "The planning whiteboard boundary is no longer in canonical history."
                )
            elif not git_state.hitl_autoresearch_whiteboard_matches_commit(
                whiteboard_sha
            ):
                issues.append(
                    "The live whiteboard no longer matches the planning boundary."
                )
            return {"valid": not issues, "issues": issues}

        initial = require_unchanged()
        if not bool(initial.get("valid")):
            raise RuntimeError(
                "Collaborative planning boundary is invalid: "
                + "; ".join(str(item) for item in initial.get("issues", []))
            )
        return require_unchanged

    @staticmethod
    def _require_proposal_discussion_boundary(
        boundary_validator: Callable[[], Dict[str, Any]],
        label: str,
    ) -> None:
        validation = boundary_validator()
        if bool(validation.get("valid")):
            return
        raw = validation.get("issues", [])
        issues = raw if isinstance(raw, list) else [raw]
        detail = "; ".join(str(item) for item in issues if str(item).strip())
        raise RuntimeError(
            f"{label} crossed the collaborative proposal boundary"
            + (f": {detail}" if detail else ".")
        )

    def _run_collaborative_proposal_admission_loop(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
        attempt_history: list[Dict[str, Any]],
    ) -> tuple[str, str]:
        """Alternate bounded discussion segments with ordinary final writing."""

        while True:
            session = self._begin_or_resume_proposal_discussion(
                parent_sha=parent_sha,
                attempt_dir=attempt_dir,
            )
            if session.get("phase") == "reopen_pending":
                self._recover_collaborative_proposal_reopen(
                    parent_sha=parent_sha,
                    attempt_dir=attempt_dir,
                )
            self._run_collaborative_proposal_discussion_segment(
                parent_sha=parent_sha,
                attempt_dir=attempt_dir,
                attempt_history=attempt_history,
            )
            outcome = self._run_proposal_admission_loop(
                parent_sha=parent_sha,
                attempt_dir=attempt_dir,
                attempt_history=attempt_history,
                allow_discussion_reopen=True,
            )
            if isinstance(outcome, tuple):
                return outcome
            state = HitlRuntimeState(self.work_dir)
            action = state.snapshot().get("next_autoresearch_action")
            if not isinstance(action, dict):
                raise RuntimeError(
                    "Collaborative discussion reopening lost proposal preparation state."
                )
            state.apply_proposal_discussion_reopen(
                parent_node_sha=parent_sha,
                preparation_attempt_id=str(action.get("attempt_id", "")).strip(),
                candidate_attempt_id=attempt_dir.name,
                reopen_record_id=outcome["reopen_record_id"],
                whiteboard_boundary_sha=outcome["whiteboard_boundary_sha"],
            )

    def _recover_collaborative_proposal_reopen(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
    ) -> None:
        """Replay an accepted reopen handoff before any proposer is relaunched."""

        state = HitlRuntimeState(self.work_dir)
        action = state.snapshot().get("next_autoresearch_action")
        if not isinstance(action, dict):
            raise RuntimeError(
                "Collaborative discussion reopening lost proposal preparation state."
            )
        preparation_attempt_id = str(action.get("attempt_id", "")).strip()
        runtime = self._proposal_hitl_runtime()
        runtime.prepare_idea_tool_context(
            hitl_stage="proposal",
            actor="autoresearch_proposer",
            provenance={
                "parent_node_id": parent_sha,
                "attempt_id": attempt_dir.name,
            },
            proposal_review_path=attempt_dir / "proposal_review.json",
            proposal_preparation_attempt_id=preparation_attempt_id,
            proposal_discussion_attempt_dir=attempt_dir,
            proposal_discussion_final_owner=True,
        )
        try:
            reconciled = runtime.reconcile_proposal_discussion_reopen()
            transfer = runtime.prepare_proposal_discussion_reopen_transfer(
                reconciled["reopen_record_id"]
            )
        finally:
            runtime.clear_idea_tool_context()
        state.apply_proposal_discussion_reopen(
            parent_node_sha=parent_sha,
            preparation_attempt_id=preparation_attempt_id,
            candidate_attempt_id=attempt_dir.name,
            reopen_record_id=transfer["reopen_record_id"],
            whiteboard_boundary_sha=transfer["whiteboard_boundary_sha"],
        )

    def _validate_automatic_final_writing_capacity(
        self,
        *,
        session: Dict[str, Any],
        attempt_dir: Path,
        final_prompt_template: str,
    ) -> None:
        """Validate the exact formal prompt before a capped meeting advances."""

        from agents.autoresearch_proposer import (
            MAX_AUTORESEARCH_PROPOSER_PROMPT_CHARS,
            collect_public_proposal_context,
        )
        from core.hitl_proposal_discussion import (
            ProposalDiscussionRecordStore,
            project_proposal_discussion_final_writing,
        )

        if (
            session.get("phase") != "response"
            or session.get("round_ordinal") != session.get("max_response_rounds")
        ):
            raise RuntimeError(
                "Automatic final-writing validation requires the completed last round."
            )
        projected, additional = project_proposal_discussion_final_writing(session)
        public_background = collect_public_proposal_context(
            self.work_dir,
            include_attempt_history=False,
            hitl_autoresearch_whiteboard=True,
        )
        try:
            self._proposal_hitl_runtime()._require_proposal_discussion_capacity(
                projected_session=projected,
                prompt_templates=(final_prompt_template,),
                public_background=public_background,
                reserve_contributions=0,
                additional_records=additional,
                maximum_prompt_chars=MAX_AUTORESEARCH_PROPOSER_PROMPT_CHARS,
                record_store=ProposalDiscussionRecordStore(attempt_dir),
            )
        except ValueError as exc:
            raise HitlTerminalRuntimeError(
                "Formal proposal writing exceeds the verified context budget after "
                "the final discussion round."
            ) from exc

    def _run_collaborative_proposal_discussion_segment(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
        attempt_history: Optional[list[Dict[str, Any]]] = None,
    ) -> None:
        """Run the active bounded discussion segment to final writing."""

        from core.hitl_proposal_discussion import (
            ProposalDiscussionRecordStore,
            proposal_discussion_reopen_source_idea_ids,
            proposal_discussion_task_id,
        )
        from core.hitl_proposal_round import (
            MAX_COLLABORATIVE_PARTICIPANT_COUNT,
            run_parallel_proposal_stage,
        )
        from core.hitl_run_control import raise_if_hitl_run_stop_requested

        owner = self._proposal_hitl_runtime()
        state = HitlRuntimeState(self.work_dir)
        session = self._begin_or_resume_proposal_discussion(
            parent_sha=parent_sha,
            attempt_dir=attempt_dir,
        )
        if session.get("phase") == "final_writing":
            return
        if session.get("phase") == "reopen_pending":
            raise RuntimeError(
                "Collaborative discussion reopening must transfer ownership before "
                "discussion tasks resume."
            )
        owner.require_scoped_task_session_boundary()
        renderer = getattr(self, "proposal_prompt_template_renderer", None)
        if renderer is None:
            raise RuntimeError(
                "Collaborative proposal generation requires its formal prompt renderer."
            )
        final_prompt_template = renderer(
            parent_sha=parent_sha,
            attempt_dir=attempt_dir,
            attempt_history=attempt_history or [],
        )
        action = state.snapshot().get("next_autoresearch_action")
        if not isinstance(action, dict):
            raise RuntimeError("Collaborative proposal discussion has no preparation state.")
        preparation_attempt_id = str(action.get("attempt_id", "")).strip()
        identity = {
            "parent_node_sha": parent_sha,
            "preparation_attempt_id": preparation_attempt_id,
            "candidate_attempt_id": attempt_dir.name,
        }
        boundary_validator = self._capture_proposal_discussion_boundary(
            parent_sha=parent_sha,
            attempt_dir=attempt_dir,
            session=session,
        )

        def refresh() -> Dict[str, Any]:
            return state.proposal_discussion_snapshot(**identity)

        def run_task(
            task_id: str,
            *,
            seed_idea_ids: Sequence[str] = (),
            cancel_event: Optional[threading.Event] = None,
        ) -> None:
            raise_if_hitl_run_stop_requested()
            owner.require_scoped_task_session_boundary()
            current = refresh()
            self._require_proposal_discussion_boundary(
                boundary_validator,
                f"Proposal discussion task {task_id}",
            )
            self._run_proposal_discussion_task(
                task_id=task_id,
                session=current,
                parent_sha=parent_sha,
                preparation_attempt_id=preparation_attempt_id,
                attempt_dir=attempt_dir,
                boundary_validator=boundary_validator,
                seed_idea_ids=seed_idea_ids,
                cancel_event=cancel_event,
                final_prompt_template=final_prompt_template,
            )
            self._require_proposal_discussion_boundary(
                boundary_validator,
                f"Proposal discussion task {task_id}",
            )

        while True:
            raise_if_hitl_run_stop_requested()
            session = refresh()
            phase = str(session["phase"])
            participant_count = int(session["participant_count"])
            round_ordinal = int(session["round_ordinal"])
            seed_idea_ids: Sequence[str] = ()
            if phase in {"response", "decision"}:
                records = ProposalDiscussionRecordStore(attempt_dir).records()
                seed_idea_ids = proposal_discussion_reopen_source_idea_ids(
                    session,
                    records,
                )
            if phase == "final_writing":
                break
            if phase == "initial":
                initial_task_ids = [
                    proposal_discussion_task_id(
                        "initial",
                        participant_ordinal=ordinal,
                    )
                    for ordinal in range(1, participant_count + 1)
                ]

                def run_initial_task(
                    task_id: str,
                    cancel_event: threading.Event,
                ) -> None:
                    run_task(task_id, cancel_event=cancel_event)

                run_parallel_proposal_stage(
                    initial_task_ids,
                    run_initial_task,
                    maximum_tasks=MAX_COLLABORATIVE_PARTICIPANT_COUNT,
                )
                self._require_proposal_discussion_boundary(
                    boundary_validator,
                    "Proposal discussion initial stage",
                )
                state.advance_proposal_discussion(
                    **identity,
                    expected_phase="initial",
                    round_ordinal=0,
                )
                continue
            if phase == "opening":
                run_task(
                    proposal_discussion_task_id(
                        "opening",
                        participant_ordinal=1,
                    )
                )
                self._require_proposal_discussion_boundary(
                    boundary_validator,
                    "Proposal discussion opening",
                )
                state.advance_proposal_discussion(
                    **identity,
                    expected_phase="opening",
                    round_ordinal=0,
                )
                continue
            if phase == "response":
                for ordinal in range(2, participant_count + 1):
                    run_task(
                        proposal_discussion_task_id(
                            "response",
                            participant_ordinal=ordinal,
                            round_ordinal=round_ordinal,
                        ),
                        seed_idea_ids=seed_idea_ids,
                    )
                if round_ordinal == int(session["max_response_rounds"]):
                    self._validate_automatic_final_writing_capacity(
                        session=refresh(),
                        attempt_dir=attempt_dir,
                        final_prompt_template=final_prompt_template,
                    )
                self._require_proposal_discussion_boundary(
                    boundary_validator,
                    f"Proposal discussion round {round_ordinal}",
                )
                state.advance_proposal_discussion(
                    **identity,
                    expected_phase="response",
                    round_ordinal=round_ordinal,
                )
                continue
            if phase == "decision":
                decision_id = proposal_discussion_task_id(
                    "decision",
                    participant_ordinal=1,
                    round_ordinal=round_ordinal,
                )
                run_task(decision_id, seed_idea_ids=seed_idea_ids)
                decision = refresh()["tasks"][decision_id]
                state.apply_proposal_discussion_decision(
                    **identity,
                    round_ordinal=round_ordinal,
                    choice=str(decision.get("choice", "")),
                )
                continue
            raise RuntimeError(
                f"Collaborative proposal discussion cannot run from phase {phase}."
            )

        return None

    def _new_discussion_task_runtime(self, task_id: str) -> HitlRuntime:
        """Create one isolated tool runtime for one finite discussion task."""

        owner = self._proposal_hitl_runtime()
        return HitlRuntime(
            self.work_dir,
            "experiment_runner",
            channel=owner.channel,
            manager=owner.manager,
            use_hitl_autoresearch_whiteboard=True,
            hitl_mode=self.hitl_mode,
            tool_scope=task_id,
        )

    def _prepare_discussion_task_runtime(
        self,
        *,
        task_id: str,
        session: Dict[str, Any],
        parent_sha: str,
        preparation_attempt_id: str,
        attempt_dir: Path,
        boundary_validator: Callable[[], Dict[str, Any]],
        seed_idea_ids: Sequence[str] = (),
        cancel_event: Optional[threading.Event] = None,
    ) -> HitlRuntime:
        """Bind one finite participant runtime to authoritative meeting state."""

        from core.hitl_proposal_discussion import parse_proposal_discussion_task_id

        identity = parse_proposal_discussion_task_id(task_id)
        profile = (
            "proposal_discussion_decision"
            if identity.phase == "decision"
            else "proposal_discussion_turn"
        )
        task = session.get("tasks", {}).get(task_id)
        if not isinstance(task, dict):
            raise RuntimeError("Proposal discussion task set is invalid.")
        task_runtime = self._new_discussion_task_runtime(task_id)
        try:
            task_runtime.prepare_idea_tool_context(
                hitl_stage="proposal",
                command_profile=profile,
                actor="autoresearch_proposer",
                proposal_preparation_attempt_id=preparation_attempt_id,
                proposal_discussion_attempt_dir=attempt_dir,
                provenance={
                    "parent_node_id": parent_sha,
                    "attempt_id": attempt_dir.name,
                    "discussion_turn_id": task_id,
                },
                idea_visibility={
                    "base_idea_number": session["base_idea_number"],
                    "whiteboard_boundary_sha": session["whiteboard_boundary_sha"],
                    "seed_idea_ids": list(seed_idea_ids),
                },
                phase_finish_validator=boundary_validator,
                scoped_task_cancel_event=cancel_event,
            )
        except BaseException:
            task_runtime.clear_idea_tool_context()
            raise
        return task_runtime

    def _run_proposal_discussion_task(
        self,
        *,
        task_id: str,
        session: Dict[str, Any],
        parent_sha: str,
        preparation_attempt_id: str,
        attempt_dir: Path,
        boundary_validator: Callable[[], Dict[str, Any]],
        seed_idea_ids: Sequence[str] = (),
        cancel_event: Optional[threading.Event] = None,
        final_prompt_template: str = "",
    ) -> Dict[str, Any]:
        """Run one logical discussion task through finite replacements."""

        if self.proposal_assessment_runner is None:
            raise RuntimeError("Proposal discussion requires its configured agent runner.")
        from agents.proposal_discussion import proposal_discussion_task_prompt_suffix
        from core.hitl_proposal_discussion import parse_proposal_discussion_task_id
        from core.hitl_run_control import raise_if_hitl_run_stop_requested

        task_identity = parse_proposal_discussion_task_id(task_id)
        task_runtime = self._prepare_discussion_task_runtime(
            task_id=task_id,
            session=session,
            parent_sha=parent_sha,
            preparation_attempt_id=preparation_attempt_id,
            attempt_dir=attempt_dir,
            boundary_validator=boundary_validator,
            seed_idea_ids=seed_idea_ids,
            cancel_event=cancel_event,
        )
        task_prompt = proposal_discussion_task_prompt_suffix(task_id)
        try:
            reconciled = task_runtime.reconcile_proposal_discussion_task()
            if reconciled.get("complete") or reconciled.get("cancelled"):
                return reconciled

            def launch_worker(
                prompt: str,
                _log_prefix: str,
                *,
                record_continuation: bool,
            ) -> Dict[str, Any]:
                if record_continuation:
                    raise RuntimeError(
                        "Proposal discussion tasks must not record global worker continuation."
                    )
                raise_if_hitl_run_stop_requested()
                if cancel_event is not None and cancel_event.is_set():
                    return {
                        "success": False,
                        "return_code": None,
                        "timed_out": False,
                        "stopped": False,
                        "cancelled": True,
                        "background_processes_terminated": False,
                        "provider_process_failed": False,
                    }
                try:
                    return self.proposal_assessment_runner(
                        role="discussion",
                        idea=self.idea,
                        discussion_task_id=task_id,
                        discussion_records=(),
                        prompt_builder=(
                            lambda prompt_template, public_background, capacity_templates: (
                                task_runtime.prepare_proposal_discussion_prompt(
                                    prompt_template=prompt_template,
                                    public_background=public_background,
                                    capacity_prompt_templates=capacity_templates,
                                    final_prompt_template=final_prompt_template,
                                )
                            )
                        ),
                        task_dir=attempt_dir / "proposal_discussion" / "tasks" / task_id,
                        prompt_suffix=prompt,
                        env_extra=task_runtime.idea_tool_env(),
                        cancel_event=cancel_event,
                        output_prefix=task_id,
                    )
                except HitlProposalDiscussionCapacityError as exc:
                    raise HitlTerminalRuntimeError(str(exc)) from exc

            _result, finish = run_worker_with_replacements(
                runtime=task_runtime,
                launch_worker=launch_worker,
                prompt=task_prompt,
                log_prefix=task_id.replace("/", "_"),
                phase="proposal",
                worker_name=task_identity.display_label,
                record_continuation=False,
                result_after_exit=lambda result: (
                    task_runtime.proposal_discussion_task_result_after_worker_exit(
                        result,
                        replacement_prompt=task_prompt,
                        worker_name=task_identity.display_label,
                    )
                ),
            )
        finally:
            task_runtime.clear_idea_tool_context()
        if finish.get("cancelled"):
            return finish
        if not finish.get("complete") or not str(finish.get("record_id", "")).strip():
            raise RuntimeError("Proposal discussion task ended without a recorded result.")
        return finish

    def _prepare_planning_discussion_task_runtime(
        self,
        *,
        task_id: str,
        session: Dict[str, Any],
        parent_sha: str,
        preparation_attempt_id: str,
        attempt_dir: Path,
        boundary_validator: Callable[[], Dict[str, Any]],
        seed_idea_ids: Sequence[str] = (),
        cancel_event: Optional[threading.Event] = None,
    ) -> HitlRuntime:
        """Bind one planning participant to the admitted proposal and session."""

        from core.hitl_discussion import parse_discussion_task_id

        identity = parse_discussion_task_id(task_id)
        profile = (
            "planning_discussion_decision"
            if identity.phase == "decision"
            else "planning_discussion_turn"
        )
        task = session.get("tasks", {}).get(task_id)
        if not isinstance(task, dict):
            raise RuntimeError("Planning discussion task set is invalid.")
        task_runtime = self._new_discussion_task_runtime(task_id)
        try:
            task_runtime.prepare_idea_tool_context(
                hitl_stage="plan",
                command_profile=profile,
                actor="comment_handler",
                proposal_preparation_attempt_id=preparation_attempt_id,
                planning_discussion_attempt_dir=attempt_dir,
                provenance={
                    "parent_node_id": parent_sha,
                    "attempt_id": attempt_dir.name,
                    "proposal_idea_id": session["admitted_proposal_idea_id"],
                    "discussion_turn_id": task_id,
                },
                idea_visibility={
                    "base_idea_number": session["base_idea_number"],
                    "whiteboard_boundary_sha": session["whiteboard_boundary_sha"],
                    "seed_idea_ids": list(seed_idea_ids),
                },
                phase_finish_validator=boundary_validator,
                scoped_task_cancel_event=cancel_event,
            )
        except BaseException:
            task_runtime.clear_idea_tool_context()
            raise
        return task_runtime

    def _run_planning_discussion_task(
        self,
        *,
        task_id: str,
        session: Dict[str, Any],
        parent_sha: str,
        preparation_attempt_id: str,
        attempt_dir: Path,
        boundary_validator: Callable[[], Dict[str, Any]],
        seed_idea_ids: Sequence[str] = (),
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        """Run one planning task through the established finite replacement loop."""

        if self.proposal_assessment_runner is None:
            raise RuntimeError("Planning discussion requires its configured agent runner.")
        from agents.planning_discussion import (
            planning_discussion_task_prompt_suffix,
            planning_final_owner_prompt_template,
        )
        from core.agent_cli import append_prompt_block
        from core.hitl_discussion import parse_discussion_task_id
        from core.hitl_planning_discussion import planning_discussion_task_id
        from core.hitl_run_control import raise_if_hitl_run_stop_requested

        task_identity = parse_discussion_task_id(task_id)
        proposal_id = str(session.get("admitted_proposal_idea_id", "")).strip()
        proposal_record = next(
            (
                record
                for record in self._proposal_hitl_runtime().log.records()
                if record.get("idea_id") == proposal_id
                and record.get("idea_type") == "proposal"
            ),
            None,
        )
        if not isinstance(proposal_record, dict):
            raise RuntimeError(
                "Planning discussion lost its admitted proposal record."
            )
        candidate_prompt_context = {
            "assigned_candidate_sha": parent_sha,
            "autoresearch_attempt": bool(
                parent_sha and attempt_dir.name and proposal_id
            ),
        }
        task_runtime = self._prepare_planning_discussion_task_runtime(
            task_id=task_id,
            session=session,
            parent_sha=parent_sha,
            preparation_attempt_id=preparation_attempt_id,
            attempt_dir=attempt_dir,
            boundary_validator=boundary_validator,
            seed_idea_ids=seed_idea_ids,
            cancel_event=cancel_event,
        )
        try:
            task_prompt = planning_discussion_task_prompt_suffix(task_id)
            next_prompt_template = ""
            final_prompt_template = ""
            if task_identity.phase != "initial":
                renderer = self.planning_discussion_prompt_template_renderer
                if not callable(renderer):
                    raise RuntimeError(
                        "Collaborative planning requires its prompt-template renderer."
                    )
                participant_count = int(session["participant_count"])
                round_ordinal = int(session["round_ordinal"])
                next_task_id = ""
                if task_identity.phase == "opening":
                    next_task_id = planning_discussion_task_id(
                        "response", participant_ordinal=2, round_ordinal=1
                    )
                elif task_identity.phase == "response":
                    if task_identity.participant_ordinal < participant_count:
                        next_task_id = planning_discussion_task_id(
                            "response",
                            participant_ordinal=task_identity.participant_ordinal + 1,
                            round_ordinal=round_ordinal,
                        )
                    elif round_ordinal < int(session["max_response_rounds"]):
                        next_task_id = planning_discussion_task_id(
                            "decision",
                            participant_ordinal=1,
                            round_ordinal=round_ordinal,
                        )
                elif task_identity.phase == "decision":
                    next_task_id = planning_discussion_task_id(
                        "response",
                        participant_ordinal=2,
                        round_ordinal=round_ordinal + 1,
                    )
                if next_task_id:
                    next_template, _background = renderer(
                        approved_proposal=str(proposal_record["proposal"]),
                        discussion_task_id=next_task_id,
                        **candidate_prompt_context,
                    )
                    next_prompt_template = append_prompt_block(
                        next_template,
                        planning_discussion_task_prompt_suffix(next_task_id),
                    )
                revision_feedback = self._planning_discussion_revision_feedback(
                    session=session,
                    attempt_dir=attempt_dir,
                )
                owner_prompt = (
                    task_runtime.compose_worker_prompt(
                        hitl_stage="plan",
                        phase_prompt=task_runtime.plan_revision_prompt_block(
                            revision_feedback
                        ),
                    )
                    if revision_feedback
                    else task_runtime.plan_prompt_block(
                        approved_proposal=str(proposal_record["proposal"]),
                        requires_human_approval=True,
                    )
                )
                final_prompt_template = planning_final_owner_prompt_template(
                    owner_prompt
                )
        except BaseException:
            task_runtime.clear_idea_tool_context()
            raise

        def require_boundary() -> None:
            validation = boundary_validator()
            if bool(validation.get("valid")):
                return
            raw = validation.get("issues", [])
            issues = raw if isinstance(raw, list) else [raw]
            detail = "; ".join(str(item) for item in issues if str(item).strip())
            raise RuntimeError(
                "Planning discussion task crossed its read-only boundary"
                + (f": {detail}" if detail else ".")
            )

        try:
            require_boundary()
            reconciled = task_runtime.reconcile_proposal_discussion_task()
            if reconciled.get("complete") or reconciled.get("cancelled"):
                return reconciled

            def launch_worker(
                prompt: str,
                _log_prefix: str,
                *,
                record_continuation: bool,
            ) -> Dict[str, Any]:
                if record_continuation:
                    raise RuntimeError(
                        "Planning discussion tasks must not record global worker "
                        "continuation."
                    )
                raise_if_hitl_run_stop_requested()
                require_boundary()
                if cancel_event is not None and cancel_event.is_set():
                    return {
                        "success": False,
                        "return_code": None,
                        "timed_out": False,
                        "stopped": False,
                        "cancelled": True,
                        "background_processes_terminated": False,
                        "provider_process_failed": False,
                    }
                return self.proposal_assessment_runner(
                    role="planning_discussion",
                    idea=self.idea,
                    approved_proposal=str(proposal_record["proposal"]),
                    discussion_task_id=task_id,
                    discussion_records=(),
                    prompt_builder=lambda template, background: (
                        task_runtime.prepare_planning_discussion_prompt(
                            prompt_template=template,
                            public_background=background,
                            next_prompt_template=next_prompt_template,
                            final_prompt_template=final_prompt_template,
                        )
                    ),
                    task_dir=attempt_dir / "planning_discussion" / "tasks" / task_id,
                    prompt_suffix=prompt,
                    env_extra=task_runtime.idea_tool_env(),
                    cancel_event=cancel_event,
                    output_prefix=task_id,
                    **candidate_prompt_context,
                )

            _result, finish = run_worker_with_replacements(
                runtime=task_runtime,
                launch_worker=launch_worker,
                prompt=task_prompt,
                log_prefix=task_id.replace("/", "_"),
                phase="plan",
                worker_name=task_identity.display_label,
                record_continuation=False,
                result_after_exit=lambda result: (
                    task_runtime.proposal_discussion_task_result_after_worker_exit(
                        result,
                        replacement_prompt=task_prompt,
                        worker_name=task_identity.display_label,
                    )
                ),
            )
            require_boundary()
        finally:
            task_runtime.clear_idea_tool_context()
        if finish.get("cancelled"):
            return finish
        if not finish.get("complete") or not str(finish.get("record_id", "")).strip():
            raise RuntimeError("Planning discussion task ended without a recorded result.")
        return finish

    def _require_initial_planning_discussion_capacity(
        self,
        *,
        parent_sha: str,
        session: Dict[str, Any],
        attempt_dir: Path,
        approved_proposal: str,
    ) -> None:
        """Reserve the complete mandatory first segment before any participant runs."""

        from agents.planning_discussion import (
            planning_discussion_task_prompt_suffix,
            planning_final_owner_prompt_template,
        )
        from core.agent_cli import append_prompt_block
        from core.hitl_planning_discussion import (
            PlanningDiscussionRecordStore,
            planning_discussion_task_id,
            require_initial_planning_discussion_capacity,
        )

        renderer = self.planning_discussion_prompt_template_renderer
        if not callable(renderer):
            raise RuntimeError(
                "Collaborative planning requires its prompt-template renderer."
            )
        participant_count = int(session["participant_count"])
        candidate_prompt_context = {
            "assigned_candidate_sha": parent_sha,
            "autoresearch_attempt": bool(
                parent_sha
                and attempt_dir.name
                and str(session.get("admitted_proposal_idea_id", "")).strip()
            ),
        }

        def render(task_id: str) -> tuple[str, Dict[str, Any]]:
            template, background = renderer(
                approved_proposal=approved_proposal,
                discussion_task_id=task_id,
                **candidate_prompt_context,
            )
            return (
                append_prompt_block(
                    template,
                    planning_discussion_task_prompt_suffix(task_id),
                ),
                background,
            )

        initial_id = planning_discussion_task_id(
            "initial", participant_ordinal=participant_count
        )
        opening_id = planning_discussion_task_id("opening", participant_ordinal=1)
        response_id = planning_discussion_task_id(
            "response",
            participant_ordinal=participant_count,
            round_ordinal=1,
        )
        initial_template, background = render(initial_id)
        opening_template, _ = render(opening_id)
        response_template, _ = render(response_id)
        owner_prompt = planning_final_owner_prompt_template(
            self._proposal_hitl_runtime().plan_prompt_block(
                approved_proposal=approved_proposal,
                requires_human_approval=True,
                provenance={
                    "parent_node_id": parent_sha,
                    "attempt_id": attempt_dir.name,
                    "proposal_idea_id": session["admitted_proposal_idea_id"],
                },
            )
        )
        store = PlanningDiscussionRecordStore(attempt_dir)
        runtime = self._proposal_hitl_runtime()
        try:
            require_initial_planning_discussion_capacity(
                runtime=runtime,
                session=session,
                record_store=store,
                initial_prompt_template=initial_template,
                opening_prompt_template=opening_template,
                response_prompt_template=response_template,
                final_owner_prompt_template=owner_prompt,
                public_background=background,
            )
        except ValueError as exc:
            raise HitlTerminalRuntimeError(
                "Collaborative planning cannot fit its mandatory first segment in "
                "the verified worker context."
            ) from exc

    def _run_collaborative_planning_initial_phase(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
        admitted_proposal_idea_id: str,
    ) -> Dict[str, Any]:
        """Run unfinished private inputs, then reveal them in scheduler order."""

        session = self._begin_or_resume_planning_discussion(
            parent_sha=parent_sha,
            attempt_dir=attempt_dir,
            admitted_proposal_idea_id=admitted_proposal_idea_id,
        )
        if session.get("phase") in {
            "opening",
            "response",
            "decision",
            "final_writing",
        }:
            return session
        if session.get("phase") != "initial":
            raise RuntimeError(
                "Collaborative planning initial coordinator found an invalid phase."
            )
        action = HitlRuntimeState(self.work_dir).snapshot().get(
            "next_autoresearch_action"
        )
        preparation_attempt_id = str((action or {}).get("attempt_id", "")).strip()
        if not preparation_attempt_id:
            raise RuntimeError(
                "Collaborative planning lost its proposal preparation identity."
            )
        boundary_validator = self._capture_planning_discussion_boundary(
            parent_sha=parent_sha,
            attempt_dir=attempt_dir,
            session=session,
        )
        coordinator = self._planning_discussion_coordinator(
            parent_sha=parent_sha,
            preparation_attempt_id=preparation_attempt_id,
            attempt_dir=attempt_dir,
            boundary_validator=boundary_validator,
            admitted_proposal_idea_id=admitted_proposal_idea_id,
        )
        return coordinator.run_initial(session)

    def _planning_discussion_coordinator(
        self,
        *,
        parent_sha: str,
        preparation_attempt_id: str,
        attempt_dir: Path,
        boundary_validator: Callable[[], Dict[str, Any]],
        admitted_proposal_idea_id: str,
    ):
        """Bind the shared planning protocol to candidate-planning services."""

        from core.hitl_planning_discussion import (
            PlanningDiscussionRecordStore,
            planning_discussion_reopen_source_idea_ids,
            prepare_collaborative_planning_meeting,
        )
        from core.hitl_run_control import raise_if_hitl_run_stop_requested

        state = HitlRuntimeState(self.work_dir)
        state_binding = state.bind_candidate_planning_discussion(
            parent_node_sha=parent_sha,
            preparation_attempt_id=preparation_attempt_id,
            candidate_attempt_id=attempt_dir.name,
        )

        def run_task(
            task_id: str,
            current: Dict[str, Any],
            seed_idea_ids: Sequence[str],
            cancel_event: Optional[threading.Event],
        ) -> None:
            task = current["tasks"].get(task_id)
            if isinstance(task, dict) and task.get("result_record_id") == task_id:
                return
            self._run_planning_discussion_task(
                task_id=task_id,
                session=current,
                parent_sha=parent_sha,
                preparation_attempt_id=preparation_attempt_id,
                attempt_dir=attempt_dir,
                boundary_validator=boundary_validator,
                seed_idea_ids=seed_idea_ids,
                cancel_event=cancel_event,
            )

        def prepare_initial(current: Dict[str, Any]) -> None:
            self._require_initial_planning_discussion_capacity(
                parent_sha=parent_sha,
                session=current,
                attempt_dir=attempt_dir,
                approved_proposal=self._proposal_text_for(
                    admitted_proposal_idea_id
                ),
            )

        def check_boundary(label: str) -> None:
            self._require_proposal_discussion_boundary(boundary_validator, label)

        def reopen_source_idea_ids(current: Dict[str, Any]) -> Sequence[str]:
            return planning_discussion_reopen_source_idea_ids(
                current,
                PlanningDiscussionRecordStore(attempt_dir).records(),
            )

        return prepare_collaborative_planning_meeting(
            state_binding=state_binding,
            run_task=run_task,
            prepare_initial=prepare_initial,
            check_boundary=check_boundary,
            reopen_source_idea_ids=reopen_source_idea_ids,
            check_stop=raise_if_hitl_run_stop_requested,
        )

    def _run_collaborative_planning_discussion(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
        admitted_proposal_idea_id: str,
    ) -> Dict[str, Any]:
        """Run the fixed planning protocol to its final-owner boundary."""

        action = HitlRuntimeState(self.work_dir).snapshot().get(
            "next_autoresearch_action"
        )
        existing = (
            action.get("planning_discussion")
            if isinstance(action, dict)
            else None
        )
        if isinstance(existing, dict) and existing.get("phase") == "reopen_pending":
            self._recover_collaborative_planning_reopen(
                parent_sha=parent_sha,
                attempt_dir=attempt_dir,
            )

        session = self._run_collaborative_planning_initial_phase(
            parent_sha=parent_sha,
            attempt_dir=attempt_dir,
            admitted_proposal_idea_id=admitted_proposal_idea_id,
        )
        if session.get("phase") == "final_writing":
            return session
        state = HitlRuntimeState(self.work_dir)
        action = state.snapshot().get("next_autoresearch_action")
        preparation_attempt_id = str((action or {}).get("attempt_id", "")).strip()
        if not preparation_attempt_id:
            raise RuntimeError(
                "Collaborative planning lost its proposal preparation identity."
            )
        boundary_validator = self._capture_planning_discussion_boundary(
            parent_sha=parent_sha,
            attempt_dir=attempt_dir,
            session=session,
        )
        coordinator = self._planning_discussion_coordinator(
            parent_sha=parent_sha,
            preparation_attempt_id=preparation_attempt_id,
            attempt_dir=attempt_dir,
            boundary_validator=boundary_validator,
            admitted_proposal_idea_id=admitted_proposal_idea_id,
        )
        return coordinator.run(session)

    def _recover_collaborative_planning_reopen(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
    ) -> None:
        """Reconcile and apply an accepted plan-owner handoff after interruption."""

        state = HitlRuntimeState(self.work_dir)
        action = state.snapshot().get("next_autoresearch_action")
        if not isinstance(action, dict):
            raise RuntimeError(
                "Collaborative planning reopening lost proposal preparation state."
            )
        preparation_attempt_id = str(action.get("attempt_id", "")).strip()
        session = state.planning_discussion_snapshot(
            parent_node_sha=parent_sha,
            preparation_attempt_id=preparation_attempt_id,
            candidate_attempt_id=attempt_dir.name,
        )
        if session.get("phase") != "reopen_pending":
            return
        runtime = self._proposal_hitl_runtime()
        runtime.prepare_idea_tool_context(
            hitl_stage="plan",
            actor="comment_handler",
            provenance={
                "parent_node_id": parent_sha,
                "attempt_id": attempt_dir.name,
                "proposal_idea_id": session["admitted_proposal_idea_id"],
            },
            requires_human_approval=True,
            proposal_preparation_attempt_id=preparation_attempt_id,
            planning_discussion_attempt_dir=attempt_dir,
            planning_discussion_final_owner=True,
        )
        try:
            reconciled = runtime.reconcile_planning_discussion_reopen()
            transfer = runtime.prepare_planning_discussion_reopen_transfer(
                reconciled["reopen_record_id"]
            )
        finally:
            runtime.clear_idea_tool_context()
        state.apply_planning_discussion_reopen(
            parent_node_sha=parent_sha,
            preparation_attempt_id=preparation_attempt_id,
            candidate_attempt_id=attempt_dir.name,
            reopen_record_id=transfer["reopen_record_id"],
            whiteboard_boundary_sha=transfer["whiteboard_boundary_sha"],
        )

    def _collaborative_planning_final_session(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
    ) -> Optional[tuple[Dict[str, Any], Dict[str, Any]]]:
        """Return the terminal planning session for this physical attempt, if any."""

        state = HitlRuntimeState(self.work_dir)
        action = state.snapshot().get("next_autoresearch_action")
        if not isinstance(action, dict) or action.get("kind") != "prepare_proposal":
            return None
        discussion = action.get("planning_discussion")
        if discussion is None:
            return None
        preparation_attempt_id = str(action.get("attempt_id", "")).strip()
        if (
            action.get("status") != "resolved"
            or str(action.get("parent_node_sha", "")).strip() != parent_sha
            or not preparation_attempt_id
        ):
            raise RuntimeError(
                "Collaborative plan writing does not match its proposal preparation."
            )
        session = state.planning_discussion_snapshot(
            parent_node_sha=parent_sha,
            preparation_attempt_id=preparation_attempt_id,
            candidate_attempt_id=Path(attempt_dir).name,
        )
        if session.get("phase") != "final_writing":
            raise RuntimeError(
                "Ordinary plan writing cannot start before collaborative planning finishes."
            )
        return action, session

    def _collaborative_planning_owner_prompt_builder(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
    ) -> Optional[Callable[..., str]]:
        """Compose canonical planning records with the ordinary plan prompt."""

        final = self._collaborative_planning_final_session(
            parent_sha=parent_sha,
            attempt_dir=attempt_dir,
        )
        if final is None:
            return None
        action, _session = final
        identity = {
            "parent_node_sha": parent_sha,
            "preparation_attempt_id": str(action["attempt_id"]),
            "candidate_attempt_id": Path(attempt_dir).name,
        }
        from agents.autoresearch_proposer import collect_public_proposal_context
        from core.hitl_planning_discussion import (
            PlanningDiscussionRecordStore,
            planning_final_owner_prompt_composer,
        )
        from core.hitl_run_control import raise_if_hitl_run_stop_requested

        runtime = self._proposal_hitl_runtime()
        return planning_final_owner_prompt_composer(
            runtime=runtime,
            state_binding=HitlRuntimeState(
                self.work_dir
            ).bind_candidate_planning_discussion(**identity),
            record_store=PlanningDiscussionRecordStore(attempt_dir),
            public_background=lambda: collect_public_proposal_context(
                self.work_dir,
                include_attempt_history=False,
                hitl_autoresearch_whiteboard=True,
            ),
            check_stop=raise_if_hitl_run_stop_requested,
        )

    def _collaborative_planning_reopen_capacity_validator(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
    ) -> Optional[Callable[[Dict[str, Any]], None]]:
        """Build the exact pre-mutation capacity check for one planning reopen."""

        final = self._collaborative_planning_final_session(
            parent_sha=parent_sha,
            attempt_dir=attempt_dir,
        )
        if final is None:
            return None
        action, _session = final
        identity = {
            "parent_node_sha": parent_sha,
            "preparation_attempt_id": str(action["attempt_id"]),
            "candidate_attempt_id": Path(attempt_dir).name,
        }
        from core.hitl_planning_discussion import (
            PlanningDiscussionRecordStore,
            planning_discussion_reopen_capacity_validator,
        )

        binding = HitlRuntimeState(self.work_dir).bind_candidate_planning_discussion(
            **identity
        )
        owner = self._proposal_hitl_runtime()

        def render_participant_prompt(
            task_id: str,
        ) -> tuple[str, Dict[str, Any]]:
            renderer = self.planning_discussion_prompt_template_renderer
            if not callable(renderer):
                raise ValueError("Planning reopen has no prompt renderer.")
            current = binding.snapshot()
            return renderer(
                approved_proposal=self._proposal_text_for(
                    str(current["admitted_proposal_idea_id"])
                ),
                discussion_task_id=task_id,
                assigned_candidate_sha=parent_sha,
                autoresearch_attempt=bool(
                    parent_sha
                    and attempt_dir.name
                    and str(current["admitted_proposal_idea_id"]).strip()
                ),
            )

        return planning_discussion_reopen_capacity_validator(
            runtime=owner,
            state_binding=binding,
            record_store=PlanningDiscussionRecordStore(attempt_dir),
            render_participant_prompt=render_participant_prompt,
            render_owner_revision_prompt=lambda feedback: owner.compose_worker_prompt(
                hitl_stage="plan",
                phase_prompt=owner.plan_revision_prompt_block(feedback),
            ),
        )

    def _planning_discussion_revision_feedback(
        self,
        *,
        session: Dict[str, Any],
        attempt_dir: Path,
    ) -> str:
        """Return the feedback attached to the latest applied planning reopen."""

        from core.hitl_planning_discussion import (
            PlanningDiscussionRecordStore,
            planning_discussion_revision_feedback,
        )

        return planning_discussion_revision_feedback(
            session=session,
            record_store=PlanningDiscussionRecordStore(attempt_dir),
            idea_records=self._proposal_hitl_runtime().log.records(),
        )

    def _collaborative_planning_revision_feedback(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
    ) -> str:
        """Return feedback for the latest applied planning reopen, if any."""

        final = self._collaborative_planning_final_session(
            parent_sha=parent_sha,
            attempt_dir=attempt_dir,
        )
        if final is None:
            return ""
        _action, session = final
        return self._planning_discussion_revision_feedback(
            session=session,
            attempt_dir=attempt_dir,
        )

    def _prepare_ranked_task_runtime(
        self,
        *,
        task_id: str,
        role: str,
        round_state: Dict[str, Any],
        parent_sha: str,
        preparation_attempt_id: str,
        candidate_attempt_id: str,
        boundary_validator: Callable[[], Dict[str, Any]],
        cancel_event: Optional[threading.Event] = None,
    ) -> tuple[HitlRuntime, list[tuple[str, str]]]:
        """Build the one canonical authenticated context for a ranked task."""

        from core.hitl_proposal_round import (
            proposal_round_results,
            reviewer_presentation_order,
        )

        task = round_state.get("tasks", {}).get(task_id)
        if not isinstance(task, dict) or task.get("role") != role:
            raise RuntimeError("Ranked proposal task set is invalid.")
        profile = {
            "proposer": ("proposal", "proposal_candidate", "autoresearch_proposer"),
            "verifier": ("review", "proposal_verifier", "proposal_verifier"),
            "reviewer": ("review", "proposal_reviewer", "proposal_reviewer"),
        }.get(role)
        if profile is None:
            raise RuntimeError("Ranked proposal task role is invalid.")

        presentation_pairs: list[tuple[str, str]] = []
        if role == "proposer":
            seed_idea_ids: list[str] = []
        elif role == "verifier":
            assigned_id = str(task.get("assigned_proposal_idea_id") or "").strip()
            if not assigned_id:
                raise RuntimeError("Ranked verifier task has no assigned proposal.")
            seed_idea_ids = [assigned_id]
        else:
            dependencies = proposal_round_results(round_state)
            verification_by_candidate = dict(
                zip(
                    dependencies["candidate_ids"],
                    dependencies["verification_ids"],
                    strict=True,
                )
            )
            presentation = reviewer_presentation_order(
                parent_node_id=parent_sha,
                candidate_attempt_id=candidate_attempt_id,
                reviewer_task_id=task_id,
                canonical_candidate_ids=dependencies["candidate_ids"],
            )
            presentation_pairs = [
                (candidate_id, verification_by_candidate[candidate_id])
                for candidate_id in presentation
            ]
            seed_idea_ids = [
                *dependencies["candidate_ids"],
                *dependencies["verification_ids"],
            ]

        hitl_stage, command_profile, actor = profile
        task_runtime = self._new_ranked_task_runtime(task_id)
        try:
            task_runtime.prepare_idea_tool_context(
                hitl_stage=hitl_stage,
                command_profile=command_profile,
                actor=actor,
                proposal_preparation_attempt_id=preparation_attempt_id,
                provenance={
                    "parent_node_id": parent_sha,
                    "attempt_id": candidate_attempt_id,
                    "proposal_task_id": task_id,
                },
                idea_visibility={
                    "base_idea_number": round_state["base_idea_number"],
                    "seed_idea_ids": seed_idea_ids,
                    **(
                        {"proposal_verification_pairs": presentation_pairs}
                        if role == "reviewer"
                        else {}
                    ),
                },
                proposal_submission_validator=(
                    boundary_validator if role == "proposer" else None
                ),
                phase_finish_validator=(
                    boundary_validator if role != "proposer" else None
                ),
                scoped_task_cancel_event=cancel_event,
            )
        except BaseException:
            task_runtime.clear_idea_tool_context()
            raise
        return task_runtime, presentation_pairs

    def _apply_ranked_proposal_selection(
        self,
        *,
        identity: Dict[str, Any],
        aggregate: KemenyYoungResult,
        selection: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Record and apply one durable manager choice without a second proposal."""

        from core.hitl_proposal_round import (
            aggregate_proposal_round_reviews,
            proposal_selection_decision_record,
        )

        state = HitlRuntimeState(self.work_dir)
        round_state = state.proposal_round_snapshot(**identity)
        reproduced = aggregate_proposal_round_reviews(
            round_state,
            self._proposal_hitl_runtime().log.records(),
        )
        if reproduced != aggregate:
            raise RuntimeError(
                "Proposal review aggregation changed before manager selection was applied."
            )
        if round_state.get("selection") != selection:
            raise RuntimeError("Recorded manager choice changed before it could be applied.")
        decision_payload = proposal_selection_decision_record(
            round_state=round_state,
            aggregate=reproduced,
            parent_node_id=identity["parent_node_sha"],
        )
        decision = self._proposal_hitl_runtime().log.append(
            decision_payload,
            idempotent=True,
        )
        recorded_decision_id = str(selection.get("decision_idea_id") or "").strip()
        if recorded_decision_id and recorded_decision_id != decision["idea_id"]:
            raise RuntimeError(
                "Recorded proposal choice references a different manager decision idea."
            )
        recorded_selection = state.record_proposal_selection_decision(
            **identity,
            choice=str(selection["choice"]),
            proposal_idea_id=selection.get("proposal_idea_id"),
            decision_idea_id=decision["idea_id"],
        )
        if recorded_selection["choice"] == "select":
            next_state = state.complete_proposal_selection(**identity)
        else:
            idea_numbers = [
                int(idea_id[1:])
                for record in self._proposal_hitl_runtime().log.records()
                if (idea_id := str(record.get("idea_id", "")).strip()).startswith("I")
                and idea_id[1:].isdigit()
            ]
            next_state = state.begin_next_proposal_round(
                **identity,
                base_idea_number=max(idea_numbers, default=0),
            )
        return {
            "selection": recorded_selection,
            "decision_idea_id": decision["idea_id"],
            "proposal_round": next_state,
        }

    def _run_independent_ranked_proposal_round(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
        attempt_history: list[Dict[str, Any]],
        boundary_validator: Optional[Callable[[], Dict[str, Any]]] = None,
    ) -> tuple[Dict[str, Any], KemenyYoungResult]:
        """Run or resume the durable stage-local tasks of one ranked proposal round."""

        from core.agent_runner import next_attempt_number
        from core.hitl_proposal_round import (
            aggregate_proposal_round_reviews,
            parse_proposal_task_id,
            proposal_round_results,
            proposal_selection_decision_record,
            proposal_task_id,
            run_parallel_proposal_stage,
        )
        from core.hitl_run_control import raise_if_hitl_run_stop_requested

        config = self._proposal_mode_config_for_attempt(
            parent_sha=parent_sha,
            attempt_dir=attempt_dir,
        )
        if config.mode != INDEPENDENT_RANKED_PROPOSAL_MODE:
            raise RuntimeError("Ranked proposer stage requires independent-ranked mode.")
        if config.proposer_count is None or config.reviewer_count is None:
            raise RuntimeError("Ranked proposer stage requires proposer and reviewer counts.")

        owner = self._proposal_hitl_runtime()
        owner.require_scoped_task_session_boundary()
        state = HitlRuntimeState(self.work_dir)
        action = state.snapshot().get("next_autoresearch_action")
        if not isinstance(action, dict):
            raise RuntimeError("Ranked proposer stage has no proposal preparation state.")
        preparation_attempt_id = str(action.get("attempt_id", "")).strip()
        round_state = self._begin_or_resume_ranked_proposal_round(
            parent_sha=parent_sha,
            attempt_dir=attempt_dir,
        )
        config = normalize_proposal_mode_config(
            INDEPENDENT_RANKED_PROPOSAL_MODE,
            proposer_count=round_state.get("proposer_count"),
            reviewer_count=round_state.get("reviewer_count"),
        )
        if boundary_validator is None:
            boundary_validator = self._capture_ranked_proposal_boundary(
                parent_sha=parent_sha,
                preparation_attempt_id=preparation_attempt_id,
            )
        identity = {
            "parent_node_sha": parent_sha,
            "preparation_attempt_id": preparation_attempt_id,
            "candidate_attempt_id": attempt_dir.name,
            "round_ordinal": int(round_state["round_ordinal"]),
        }
        if round_state.get("stage") not in {
            "proposing",
            "verifying",
            "reviewing",
            "manager_selection",
            "selected",
        }:
            raise RuntimeError("Ranked proposal round has an invalid stage.")

        round_dir = (
            Path(attempt_dir)
            / "proposal_round"
            / f"r{round_state['round_ordinal']}"
        )
        def require_boundary(label: str) -> None:
            raise_if_hitl_run_stop_requested()
            boundary = boundary_validator()
            if not bool(boundary.get("valid")):
                raise RuntimeError(
                    f"{label} changed its shared read-only boundary: "
                    + "; ".join(str(issue) for issue in boundary.get("issues", []))
                )

        stage_order = {
            "proposing": 0,
            "verifying": 1,
            "reviewing": 2,
            "manager_selection": 3,
            "selected": 4,
        }

        def task_runtime_for(
            role: str,
            task_id: str,
            cancel_event: Optional[threading.Event] = None,
        ) -> tuple[HitlRuntime, list[tuple[str, str]], Dict[str, Any]]:
            current_round = state.proposal_round_snapshot(**identity)
            task_runtime, presentation_pairs = self._prepare_ranked_task_runtime(
                task_id=task_id,
                role=role,
                round_state=current_round,
                parent_sha=parent_sha,
                preparation_attempt_id=preparation_attempt_id,
                candidate_attempt_id=attempt_dir.name,
                boundary_validator=boundary_validator,
                cancel_event=cancel_event,
            )
            return task_runtime, presentation_pairs, current_round

        def cancelled_launch_result() -> Dict[str, Any]:
            return {
                "success": False,
                "return_code": None,
                "timed_out": False,
                "stopped": False,
                "cancelled": True,
                "background_processes_terminated": False,
                "provider_process_failed": False,
            }

        def validate_completed_role(role: str, count: int) -> None:
            for ordinal in range(1, count + 1):
                task_id = proposal_task_id(
                    int(identity["round_ordinal"]),
                    role,
                    ordinal,
                )
                task_runtime, _pairs, _current = task_runtime_for(role, task_id)
                try:
                    result = task_runtime.reconcile_ranked_proposal_task()
                finally:
                    task_runtime.clear_idea_tool_context()
                if not result.get("complete"):
                    raise RuntimeError(
                        f"Completed ranked {role} stage contains an incomplete task."
                    )

        verifier_prompt = (
            "Complete the scientific assessment of the assigned proposal and finish "
            "through hitl-finish-proposal-verification."
        )

        def run_verifier_task(
            task_id: str,
            cancel_event: threading.Event,
        ) -> Dict[str, Any]:
            if self.proposal_assessment_runner is None:
                raise RuntimeError("No ranked proposal assessment runner is configured.")
            raise_if_hitl_run_stop_requested()
            task_runtime, _pairs, current_round = task_runtime_for(
                "verifier",
                task_id,
                cancel_event,
            )
            task = current_round["tasks"][task_id]
            assigned_proposal_id = str(
                task.get("assigned_proposal_idea_id") or ""
            ).strip()
            try:
                reconciled = task_runtime.reconcile_ranked_proposal_task()
                if reconciled.get("complete") or reconciled.get("cancelled"):
                    return reconciled

                def launch_verifier(
                    prompt: str,
                    _log_prefix: str,
                    *,
                    record_continuation: bool,
                ) -> Dict[str, Any]:
                    if record_continuation:
                        raise RuntimeError(
                            "Ranked proposal tasks must not record global worker continuation."
                        )
                    raise_if_hitl_run_stop_requested()
                    if cancel_event.is_set():
                        return cancelled_launch_result()
                    return self.proposal_assessment_runner(
                        role="verifier",
                        assigned_proposal_idea_id=assigned_proposal_id,
                        task_dir=round_dir / task_id,
                        prompt_suffix=prompt,
                        env_extra=task_runtime.idea_tool_env(),
                        cancel_event=cancel_event,
                        output_prefix=task_id,
                    )

                _result, finish = run_worker_with_replacements(
                    runtime=task_runtime,
                    launch_worker=launch_verifier,
                    prompt=verifier_prompt,
                    log_prefix=task_id,
                    phase="review",
                    worker_name=f"Proposal verifier {task_id}",
                    record_continuation=False,
                    result_after_exit=lambda result: (
                        task_runtime.ranked_task_result_after_worker_exit(
                            result,
                            replacement_prompt=verifier_prompt,
                            worker_name=f"Proposal verifier {task_id}",
                        )
                    ),
                )
            finally:
                task_runtime.clear_idea_tool_context()
            if finish.get("cancelled"):
                return finish
            if not finish.get("complete") or not str(finish.get("idea_id", "")).strip():
                raise RuntimeError(
                    "Ranked verifier task ended without a recorded assessment."
                )
            return finish

        if round_state.get("stage") == "proposing":
            task_prompt = (
                "Generate one independent proposal candidate and submit it through "
                "hitl-submit-proposal. Stop after runtime records the candidate."
            )
            proposer_task_ids = [
                proposal_task_id(int(identity["round_ordinal"]), "proposer", ordinal)
                for ordinal in range(1, config.proposer_count + 1)
            ]

            def run_proposer_task(
                task_id: str,
                cancel_event: threading.Event,
            ) -> Dict[str, Any]:
                raise_if_hitl_run_stop_requested()
                task_runtime, _pairs, _current = task_runtime_for(
                    "proposer",
                    task_id,
                    cancel_event,
                )
                try:
                    reconciled = task_runtime.reconcile_ranked_proposal_task()
                    if reconciled.get("cancelled"):
                        return reconciled
                    if reconciled.get("complete"):
                        finish = reconciled
                    else:
                        task_dir = round_dir / task_id

                        def launch_worker(
                            prompt: str,
                            _log_prefix: str,
                            *,
                            record_continuation: bool,
                        ) -> Dict[str, Any]:
                            if record_continuation:
                                raise RuntimeError(
                                    "Ranked proposal tasks must not record global worker continuation."
                                )
                            raise_if_hitl_run_stop_requested()
                            if cancel_event.is_set():
                                return cancelled_launch_result()
                            launch_number = next_attempt_number(
                                task_dir,
                                lambda attempt: f"launch_{attempt}",
                            )
                            launch_dir = task_dir / f"launch_{launch_number}"
                            launch_dir.mkdir(parents=True)
                            return self._call_proposal_generator(
                                parent_sha=parent_sha,
                                attempt_dir=attempt_dir,
                                attempt_history=attempt_history,
                                prompt_suffix=prompt,
                                env_extra=task_runtime.idea_tool_env(),
                                launch_dir=launch_dir,
                                candidate_recording=True,
                                cancel_event=cancel_event,
                                output_prefix=task_id,
                            )

                        _result, finish = run_worker_with_replacements(
                            runtime=task_runtime,
                            launch_worker=launch_worker,
                            prompt=task_prompt,
                            log_prefix=task_id,
                            phase="proposal",
                            worker_name=f"Independent proposal generator {task_id}",
                            record_continuation=False,
                            result_after_exit=lambda result: (
                                task_runtime.ranked_task_result_after_worker_exit(
                                    result,
                                    replacement_prompt=task_prompt,
                                    worker_name=f"Independent proposal generator {task_id}",
                                )
                            ),
                        )
                finally:
                    task_runtime.clear_idea_tool_context()
                if finish.get("cancelled"):
                    return finish
                if not finish.get("complete") or not str(finish.get("idea_id", "")).strip():
                    raise RuntimeError(
                        "Ranked proposal task ended without a recorded candidate."
                    )
                state.ensure_proposal_verifier_task(
                    **identity,
                    proposer_task_id=task_id,
                )
                proposer_identity = parse_proposal_task_id(task_id)
                verifier_task_id = proposal_task_id(
                    proposer_identity.round_ordinal,
                    "verifier",
                    proposer_identity.ordinal,
                )
                return run_verifier_task(verifier_task_id, cancel_event)

            run_parallel_proposal_stage(proposer_task_ids, run_proposer_task)
            require_boundary("Ranked proposal stage")
            round_state = state.advance_proposal_round(
                **identity,
                expected_stage="proposing",
            )
        else:
            validate_completed_role("proposer", int(config.proposer_count))
            require_boundary("Ranked proposal recovery")
            round_state = state.proposal_round_snapshot(**identity)

        if round_state.get("stage") == "verifying":
            if self.proposal_assessment_runner is None:
                raise RuntimeError("No ranked proposal assessment runner is configured.")
            verifier_task_ids = [
                proposal_task_id(int(identity["round_ordinal"]), "verifier", ordinal)
                for ordinal in range(1, config.proposer_count + 1)
            ]

            run_parallel_proposal_stage(verifier_task_ids, run_verifier_task)
            require_boundary("Ranked verifier stage")
            round_state = state.advance_proposal_round(
                **identity,
                expected_stage="verifying",
            )
        elif stage_order[str(round_state.get("stage"))] > stage_order["verifying"]:
            validate_completed_role("verifier", int(config.proposer_count))
            require_boundary("Ranked verifier recovery")
            round_state = state.proposal_round_snapshot(**identity)

        if round_state.get("stage") == "reviewing":
            if self.proposal_assessment_runner is None:
                raise RuntimeError("No ranked proposal assessment runner is configured.")
            task_prompt = (
                "Complete the independent comparative review and finish through "
                "hitl-finish-proposal-review with one complete ranking."
            )
            reviewer_task_ids = [
                proposal_task_id(int(identity["round_ordinal"]), "reviewer", ordinal)
                for ordinal in range(1, config.reviewer_count + 1)
            ]

            def run_reviewer_task(
                task_id: str,
                cancel_event: threading.Event,
            ) -> Dict[str, Any]:
                raise_if_hitl_run_stop_requested()
                task_runtime, presentation_pairs, _current = task_runtime_for(
                    "reviewer",
                    task_id,
                    cancel_event,
                )
                try:
                    reconciled = task_runtime.reconcile_ranked_proposal_task()
                    if reconciled.get("complete") or reconciled.get("cancelled"):
                        return reconciled

                    def launch_reviewer(
                        prompt: str,
                        _log_prefix: str,
                        *,
                        record_continuation: bool,
                    ) -> Dict[str, Any]:
                        if record_continuation:
                            raise RuntimeError(
                                "Ranked proposal tasks must not record global worker continuation."
                            )
                        raise_if_hitl_run_stop_requested()
                        if cancel_event.is_set():
                            return cancelled_launch_result()
                        return self.proposal_assessment_runner(
                            role="reviewer",
                            candidate_verification_pairs=presentation_pairs,
                            task_dir=round_dir / task_id,
                            prompt_suffix=prompt,
                            env_extra=task_runtime.idea_tool_env(),
                            cancel_event=cancel_event,
                            output_prefix=task_id,
                        )

                    _result, finish = run_worker_with_replacements(
                        runtime=task_runtime,
                        launch_worker=launch_reviewer,
                        prompt=task_prompt,
                        log_prefix=task_id,
                        phase="review",
                        worker_name=f"Proposal reviewer {task_id}",
                        record_continuation=False,
                        result_after_exit=lambda result: (
                            task_runtime.ranked_task_result_after_worker_exit(
                                result,
                                replacement_prompt=task_prompt,
                                worker_name=f"Proposal reviewer {task_id}",
                            )
                        ),
                    )
                finally:
                    task_runtime.clear_idea_tool_context()
                if finish.get("cancelled"):
                    return finish
                if not finish.get("complete") or not str(finish.get("idea_id", "")).strip():
                    raise RuntimeError(
                        "Ranked reviewer task ended without a recorded review."
                    )
                return finish

            run_parallel_proposal_stage(reviewer_task_ids, run_reviewer_task)
            require_boundary("Ranked reviewer stage")
            round_state = state.advance_proposal_round(
                **identity,
                expected_stage="reviewing",
            )
        elif stage_order[str(round_state.get("stage"))] > stage_order["reviewing"]:
            validate_completed_role("reviewer", int(config.reviewer_count))
            require_boundary("Ranked reviewer recovery")
            round_state = state.proposal_round_snapshot(**identity)

        dependencies = proposal_round_results(round_state)
        aggregate = aggregate_proposal_round_reviews(
            round_state,
            owner.log.records(),
        )
        if round_state.get("stage") == "selected":
            selection = round_state.get("selection")
            if not isinstance(selection, dict):
                raise RuntimeError("Selected proposal round has no durable manager choice.")
            decision_round = dict(round_state)
            decision_round["stage"] = "manager_selection"
            expected_decision = proposal_selection_decision_record(
                round_state=decision_round,
                aggregate=aggregate,
                parent_node_id=parent_sha,
            )
            decision_id = str(selection.get("decision_idea_id") or "").strip()
            matches = [
                record
                for record in owner.log.records()
                if str(record.get("idea_id", "")).strip() == decision_id
            ]
            if len(matches) != 1 or HitlIdeaLog.logical_payload(
                matches[0]
            ) != HitlIdeaLog.logical_payload(expected_decision):
                raise RuntimeError(
                    "Selected proposal references an invalid manager decision idea."
                )
            return round_state, aggregate

        manager = owner.manager
        begin_selection = getattr(manager, "begin_proposal_selection", None)
        if not callable(begin_selection):
            raise RuntimeError("No HITL manager proposal-selection boundary is configured.")
        candidate_verification_pairs = list(
            zip(
                dependencies["candidate_ids"],
                dependencies["verification_ids"],
                strict=True,
            )
        )
        prompt = _load_hitl_template(
            "manager_select_proposal.txt",
            parent_node_id=parent_sha,
            candidate_verification_pairs=candidate_verification_pairs,
            review_idea_ids=list(aggregate.source_review_idea_ids),
            aggregation_algorithm=aggregate.algorithm,
            optimal_rankings=[list(ranking) for ranking in aggregate.optimal_rankings],
        )
        selection_result = begin_selection(
            prompt,
            **identity,
            boundary_validator=boundary_validator,
            on_decision=lambda selection: self._apply_ranked_proposal_selection(
                identity=identity,
                aggregate=aggregate,
                selection=selection,
            ),
        )
        selected_round = selection_result.get("proposal_round")
        if not isinstance(selected_round, dict):
            raise RuntimeError("Manager proposal selection did not return proposal round state.")
        return selected_round, aggregate

    def _run_ranked_proposal_admission_loop(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
        attempt_history: list[Dict[str, Any]],
    ) -> tuple[str, str]:
        """Run ranked rounds until one selected proposal passes existing admission."""

        from core.hitl_run_control import raise_if_hitl_run_stop_requested

        runtime = self._proposal_hitl_runtime()
        state = HitlRuntimeState(self.work_dir)
        action = state.snapshot().get("next_autoresearch_action")
        preparation_attempt_id = (
            str(action.get("attempt_id", "")).strip()
            if isinstance(action, dict)
            else ""
        )
        self._begin_or_resume_ranked_proposal_round(
            parent_sha=parent_sha,
            attempt_dir=attempt_dir,
        )
        boundary_validator = self._capture_ranked_proposal_boundary(
            parent_sha=parent_sha,
            preparation_attempt_id=preparation_attempt_id,
        )
        while True:
            raise_if_hitl_run_stop_requested()
            round_state, _aggregate = self._run_independent_ranked_proposal_round(
                parent_sha=parent_sha,
                attempt_dir=attempt_dir,
                attempt_history=attempt_history,
                boundary_validator=boundary_validator,
            )
            if round_state.get("stage") == "proposing":
                continue
            selection = round_state.get("selection")
            if (
                round_state.get("stage") != "selected"
                or not isinstance(selection, dict)
                or selection.get("choice") != "select"
            ):
                raise RuntimeError("Ranked proposal selection did not produce a selected proposal.")
            proposal_idea_id = str(selection.get("proposal_idea_id", "")).strip()
            selection_decision_id = str(selection.get("decision_idea_id", "")).strip()
            if not proposal_idea_id or not selection_decision_id:
                raise RuntimeError("Selected proposal is missing its durable manager decision.")

            boundary = boundary_validator()
            if not bool(boundary.get("valid")):
                raise RuntimeError(
                    "Selected proposal admission started from an invalid shared boundary."
                )
            admission = runtime.review_selected_ranked_proposal(
                proposal_idea_id=proposal_idea_id,
                manager_selection_decision_idea_id=selection_decision_id,
                proposal_review_path=attempt_dir / "proposal_review.json",
            )
            if admission.get("status") == "approved":
                proposal = str(admission.get("proposal", "")).strip()
                if not proposal:
                    raise RuntimeError("Approved selected proposal is missing its text.")
                return proposal, proposal_idea_id
            if admission.get("status") != "feedback":
                raise RuntimeError("Selected proposal admission returned an invalid status.")

            idea_numbers = [
                int(idea_id[1:])
                for record in runtime.log.records()
                if (idea_id := str(record.get("idea_id", "")).strip()).startswith("I")
                and idea_id[1:].isdigit()
            ]
            state.begin_next_proposal_round(
                parent_node_sha=parent_sha,
                preparation_attempt_id=preparation_attempt_id,
                candidate_attempt_id=str(round_state["candidate_attempt_id"]),
                round_ordinal=int(round_state["round_ordinal"]),
                base_idea_number=max(idea_numbers, default=0),
                non_admitted_proposal_idea_id=proposal_idea_id,
            )

    def _run_candidate_with_planning_reopens(
        self,
        *,
        proposal: str,
        proposal_idea_id: str,
        parent_node_id: str,
        attempt_id: str,
        attempt_dir: Path,
        sealed_scoring: Dict[str, Optional[Path]],
        resume_pending: bool = False,
        resume_approved_plan: bool = False,
    ) -> Dict[str, Any]:
        """Run the candidate worker through any accepted planning reopenings."""

        while True:
            result = self._run_candidate_experiment_hitl(
                proposal=proposal,
                proposal_idea_id=proposal_idea_id,
                parent_node_id=parent_node_id,
                attempt_id=attempt_id,
                attempt_dir=attempt_dir,
                sealed_scoring=sealed_scoring,
                resume_pending=resume_pending,
                resume_approved_plan=resume_approved_plan,
            )
            if not result.get("reopen_discussion"):
                return result
            action = HitlRuntimeState(self.work_dir).snapshot().get(
                "next_autoresearch_action"
            )
            if not isinstance(action, dict):
                raise RuntimeError(
                    "Collaborative planning reopening lost proposal preparation state."
                )
            HitlRuntimeState(self.work_dir).apply_planning_discussion_reopen(
                parent_node_sha=parent_node_id,
                preparation_attempt_id=str(action.get("attempt_id", "")).strip(),
                candidate_attempt_id=attempt_dir.name,
                reopen_record_id=str(result.get("reopen_record_id", "")).strip(),
                whiteboard_boundary_sha=str(
                    result.get("whiteboard_boundary_sha", "")
                ).strip(),
            )
            self._run_collaborative_planning_discussion(
                parent_sha=parent_node_id,
                attempt_dir=attempt_dir,
                admitted_proposal_idea_id=proposal_idea_id,
            )
            resume_pending = False
            resume_approved_plan = False

    def _run_candidate_experiment_hitl(
        self,
        *,
        proposal: str,
        proposal_idea_id: str,
        parent_node_id: str,
        attempt_id: str,
        attempt_dir: Path,
        sealed_scoring: Dict[str, Optional[Path]],
        resume_pending: bool = False,
        resume_approved_plan: bool = False,
    ) -> Dict[str, Any]:
        if self.hitl_comment_mode is None:
            raise RuntimeError("HITL AutoResearch requires a HITL comment-handler runner.")
        runtime = self._proposal_hitl_runtime()
        attempt_provenance = {
            "parent_node_id": parent_node_id,
            "attempt_id": attempt_id,
            "proposal_idea_id": proposal_idea_id,
        }

        def clear_repairable_scoring_handoff() -> None:
            """Discard an obsolete score before the worker revises the workspace."""
            state = HitlRuntimeState(self.work_dir)
            pending = state.pending_worker_command() or {}
            request_key = str(pending.get("request_key", "")).strip()
            if not request_key:
                raise RuntimeError("HITL candidate repair has no held runtime request.")
            isolated = pending.get("isolated_scoring")
            scorer_result = (
                dict(isolated.get("scorer_result") or {})
                if isinstance(isolated, dict)
                else {}
            )
            self._retire_temporary_scoring_ref(scorer_result, strict=True)
            delete_git_ref(
                self.work_dir,
                f"refs/neurico/hitl/scoring/{request_key}",
                strict=True,
            )
            snapshot_id = (
                str(isolated.get("artifact_snapshot_id", "")).strip()
                if isinstance(isolated, dict)
                else ""
            )
            if snapshot_id:
                discard_hitl_artifact_snapshot(self.work_dir, snapshot_id)
            state.update_pending_worker_command(
                request_key,
                isolated_scoring=None,
            )

        def score_in_background(approval: Dict[str, Any]) -> None:
            """Score and decide the candidate while its finish command is held."""
            runtime = self._proposal_hitl_runtime()
            scoring_review_idea_id = str(approval.get("scoring_review_idea_id", "")).strip()
            runtime_state = HitlRuntimeState(self.work_dir)
            pending = runtime_state.pending_worker_command() or {}
            request_key = str(pending.get("request_key", "")).strip()
            if not request_key:
                raise RuntimeError("HITL candidate scoring has no held runtime request.")
            isolated = pending.get("isolated_scoring")
            cached_score = isolated if isinstance(isolated, dict) else None
            if cached_score and cached_score.get("status") == "scored":
                scorer_result = dict(cached_score.get("scorer_result") or {})
                candidate_sha = str(cached_score.get("scored_checkpoint_sha", "")).strip()
                source_sha = str(cached_score.get("source_checkpoint_sha", "")).strip()
                if not scorer_result or not source_sha:
                    raise RuntimeError("Persisted isolated scoring handoff is incomplete.")
                artifact_snapshot_id = str(
                    cached_score.get("artifact_snapshot_id") or ""
                ).strip()
                if (
                    not artifact_snapshot_id
                    and hitl_artifact_contract_path(self.work_dir).is_file()
                ):
                    raise RuntimeError(
                        "Persisted isolated scoring handoff predates ignored-artifact "
                        "snapshots and cannot safely retain this candidate."
                    )
                if artifact_snapshot_id:
                    validate_hitl_artifact_snapshot(
                        self.work_dir,
                        artifact_snapshot_id,
                        source_checkpoint_sha=source_sha,
                    )
            else:
                reviewed_fingerprint = scoring_source_workspace_fingerprint(
                    pending,
                    cached_score,
                )
                reviewed_scope = scoring_source_workspace_scope(
                    pending,
                    cached_score,
                )
                from core.hitl_workspace_guard import HitlWorkspaceWriteGuard

                if not reviewed_fingerprint:
                    raise RuntimeError(
                        "HITL candidate scoring is missing its reviewed workspace fingerprint."
                    )
                current_fingerprint = HitlWorkspaceWriteGuard.public_fingerprint(
                    self.work_dir,
                    scope=reviewed_scope,
                )
                if current_fingerprint != reviewed_fingerprint:
                    raise RuntimeError(
                        "The public workspace changed after the worker submitted its reviewed finish "
                        "boundary. Runtime will not score or retain an unreviewed candidate."
                    )
                source_sha = str((cached_score or {}).get("source_checkpoint_sha", "")).strip()
                if source_sha:
                    if not self.checkpoints.checkpoint_exists(source_sha):
                        raise RuntimeError(
                            "Persisted isolated scoring source checkpoint no longer exists."
                        )
                else:
                    self._clear_stale_results_json()
                    source_workspace_fingerprint = HitlWorkspaceWriteGuard.public_fingerprint(
                        self.work_dir,
                        scope=reviewed_scope,
                    )
                    source_sha = self.checkpoints.create_checkpoint(
                        "HITL AutoResearch candidate before isolated scoring"
                    ).sha
                    reviewed_fingerprint = source_workspace_fingerprint
                artifact_snapshot_id, _ = prepare_isolated_scoring_artifacts(
                    work_dir=self.work_dir,
                    runtime_state=runtime_state,
                    request_key=request_key,
                    source_checkpoint_sha=source_sha,
                    source_workspace_fingerprint=reviewed_fingerprint,
                    source_workspace_fingerprint_scope=reviewed_scope,
                    cached_score=cached_score,
                )
                try:
                    scorer_result = self._score_candidate_in_private_workspace(
                        source_sha=source_sha,
                        sealed_scoring=sealed_scoring,
                        temporary_ref=f"refs/neurico/hitl/scoring/{request_key}",
                        artifact_snapshot_id=artifact_snapshot_id,
                    )
                except Exception as exc:
                    check_scoring_interruption(self.work_dir)
                    scorer_result = {
                        "success": False,
                        "error": f"AutoResearch isolated scorer raised an exception: {exc}",
                    }
                self._ensure_results_json(stage="candidate", scorer_result=scorer_result)
                candidate_sha = str(scorer_result.get("scored_checkpoint_sha", "")).strip()
                runtime_state.update_pending_worker_command(
                    request_key,
                    isolated_scoring={
                        "status": "scored",
                        "source_checkpoint_sha": source_sha,
                        "scored_checkpoint_sha": candidate_sha,
                        "scorer_result": scorer_result,
                        **(
                            {"artifact_snapshot_id": artifact_snapshot_id}
                            if artifact_snapshot_id
                            else {}
                        ),
                    },
                )

            # Runtime preserves score evidence and checkpoint provenance. The
            # manager alone decides what that evidence means for the candidate.
            trusted_results = scorer_result.get("results")
            candidate_summary = self._runtime_score_summary(trusted_results, source="candidate")
            objective_score = self._complete_objective_score(scorer_result)
            proposal_type = self._proposal_type_for(proposal_idea_id)
            candidate_checkpoint_sha = candidate_sha or source_sha
            if not candidate_checkpoint_sha:
                raise RuntimeError("HITL scored candidate has no durable source checkpoint.")

            def finalize_frontier(decision: Dict[str, Any]) -> Dict[str, Any]:
                if decision["action"] == "repair":
                    record = runtime.log_scoring_recovery_decision(
                        scoring_review_idea_id=scoring_review_idea_id,
                        context="Manager requested a revision after reviewing runtime score evidence.",
                        manager_feedback=decision["reason"],
                        provenance=attempt_provenance,
                    )
                    clear_repairable_scoring_handoff()
                    return runtime.scoring_repair_response(
                        context="Manager requested a revision after reviewing runtime score evidence.",
                        manager_feedback=decision["reason"],
                        record=record,
                    )
                self._prepare_frontier_decision(
                    parent_node_sha=parent_node_id,
                    attempt_id=attempt_id,
                    candidate_node_sha=candidate_checkpoint_sha,
                    proposal_idea_id=proposal_idea_id,
                    proposal_type=proposal_type,
                    objective_score=objective_score,
                    scorer_result=scorer_result,
                    candidate_summary=candidate_summary,
                    accepted=decision["action"] == "accept",
                    reason=decision["reason"],
                )
                return {
                    "status": "approved",
                    "context": (
                        "Runtime recorded the manager frontier decision for durable publication."
                    ),
                    "manager_feedback": "",
                    "final": True,
                }

            runtime.manager.review_frontier_candidate(
                parent_node_sha=parent_node_id,
                candidate_node_sha=candidate_checkpoint_sha,
                proposal_idea_id=proposal_idea_id,
                proposal_type=proposal_type,
                objective_score=objective_score,
                on_finalize=finalize_frontier,
            )

        def phase_idea(comments: str) -> Dict[str, Any]:
            return self._idea_with_comments(comments)

        def run_worker(
            comments: str,
            prompt: str,
            log_prefix: str,
            env_extra: Optional[Dict[str, str]] = None,
        ) -> Dict[str, Any]:
            signature = inspect.signature(self.hitl_comment_mode)
            accepts_kwargs = any(
                param.kind == inspect.Parameter.VAR_KEYWORD
                for param in signature.parameters.values()
            )
            if env_extra and ("env_extra" in signature.parameters or accepts_kwargs):
                return self.hitl_comment_mode(
                    phase_idea(comments),
                    self.work_dir,
                    prompt,
                    log_prefix,
                    env_extra=env_extra,
                    logs_dir=attempt_dir,
                )
            if env_extra:
                raise TypeError(
                    "HITL idea reporting requires hitl_comment_mode to accept env_extra."
                )
            return self.hitl_comment_mode(
                phase_idea(comments),
                self.work_dir,
                prompt,
                log_prefix,
                logs_dir=attempt_dir,
            )

        continuation = (
            runtime.worker_continuation()
            if resume_pending or resume_approved_plan
            else None
        )
        resumed_stage = str((continuation or {}).get("hitl_stage", "")).strip()
        if (resume_pending or resume_approved_plan) and resumed_stage not in {
            "plan",
            "execution",
            "review",
        }:
            raise RuntimeError("Recovered HITL experiment has no valid worker stage.")
        if resume_approved_plan and resumed_stage != "execution":
            raise RuntimeError(
                "Recovered approved plan does not own an execution continuation."
            )
        initial_stage = (
            resumed_stage if resume_pending or resume_approved_plan else "plan"
        )
        planning_final = (
            self._collaborative_planning_final_session(
                parent_sha=parent_node_id,
                attempt_dir=attempt_dir,
            )
            if initial_stage == "plan"
            else None
        )
        planning_owner_context: Dict[str, Any] = {}
        planning_prompt_builder: Optional[Callable[..., str]] = None
        if planning_final is not None:
            planning_action, planning_session = planning_final
            if (
                str(planning_session.get("admitted_proposal_idea_id", "")).strip()
                != proposal_idea_id
            ):
                raise RuntimeError(
                    "Collaborative planning final writing does not match the admitted proposal."
                )
            planning_prompt_builder = self._collaborative_planning_owner_prompt_builder(
                parent_sha=parent_node_id,
                attempt_dir=attempt_dir,
            )
            reopen_capacity_validator = (
                self._collaborative_planning_reopen_capacity_validator(
                    parent_sha=parent_node_id,
                    attempt_dir=attempt_dir,
                )
            )
            if planning_prompt_builder is None or reopen_capacity_validator is None:
                raise RuntimeError(
                    "Collaborative planning final owner has no bounded context adapters."
                )
            planning_owner_context = {
                "proposal_preparation_attempt_id": str(planning_action["attempt_id"]),
                "planning_discussion_attempt_dir": attempt_dir,
                "planning_discussion_final_owner": True,
                "planning_discussion_prompt_composer": planning_prompt_builder,
                "planning_discussion_reopen_capacity_validator": (
                    reopen_capacity_validator
                ),
            }
        runtime.prepare_idea_tool_context(
            hitl_stage=initial_stage,
            actor="comment_handler",
            provenance=attempt_provenance,
            requires_human_approval=(initial_stage == "plan"),
            allow_scoring_approval=True,
            phase_finish_validator=lambda: validate_required_artifact_contract(self.work_dir),
            scoring_handler=score_in_background,
            scoring_repair_cleanup=clear_repairable_scoring_handoff,
            **planning_owner_context,
        )
        planning_reopen_transfer: Optional[Dict[str, str]] = None
        try:
            if resume_pending:
                prompt = _load_hitl_template("worker_resume_pending_request.txt")
            elif resume_approved_plan:
                prompt = str((continuation or {}).get("prompt_block", "")).strip()
                if not prompt:
                    raise RuntimeError(
                        "Recovered approved plan has no saved execution prompt."
                    )
            else:
                revision_feedback = (
                    self._collaborative_planning_revision_feedback(
                        parent_sha=parent_node_id,
                        attempt_dir=attempt_dir,
                    )
                    if planning_prompt_builder is not None
                    else ""
                )
                prompt = (
                    runtime.compose_worker_prompt(
                        hitl_stage="plan",
                        phase_prompt=runtime.plan_revision_prompt_block(
                            revision_feedback
                        ),
                    )
                    if revision_feedback
                    else runtime.plan_prompt_block(
                        approved_proposal=proposal,
                        requires_human_approval=True,
                    )
                )
                if planning_prompt_builder is not None:
                    try:
                        prompt = planning_prompt_builder(prompt)
                    except ValueError as exc:
                        raise HitlTerminalRuntimeError(
                            "Formal collaborative plan writing exceeds the verified "
                            "worker context budget."
                        ) from exc
            initial_context = (
                "Reconnect to the runtime-held HITL request before doing any new work."
                if resume_pending
                else "Use the runtime-supplied approved proposal to write or update the living control plan. "
                "After the plan is approved through "
                "hitl-finish-phase, continue execution in this same worker session "
                "using the runtime-provided execution instructions."
            )

            def launch_worker(
                worker_prompt: str,
                worker_log_prefix: str,
                *,
                record_continuation: bool,
            ) -> Dict[str, Any]:
                if record_continuation and not resume_pending:
                    runtime.register_worker_prompt(worker_prompt)
                return run_worker(
                    (
                        initial_context
                        if record_continuation
                        else "Continue the interrupted HITL experiment from the current "
                        "workspace state using the runtime instructions below."
                    ),
                    worker_prompt,
                    worker_log_prefix,
                    env_extra=runtime.idea_tool_env(),
                )

            result, finish = run_worker_with_replacements(
                runtime=runtime,
                launch_worker=launch_worker,
                prompt=prompt,
                log_prefix=(
                    "autoresearch_hitl_experiment_resume"
                    if resume_pending or resume_approved_plan
                    else "autoresearch_hitl_experiment_plan"
                ),
                phase="stage",
                worker_name="AutoResearch candidate experiment",
                record_continuation=not resume_approved_plan,
            )
            if finish.get("reopen_discussion"):
                planning_reopen_transfer = (
                    runtime.prepare_planning_discussion_reopen_transfer(
                        str(finish.get("reopen_record_id", ""))
                    )
                )
        finally:
            runtime.clear_idea_tool_context()
        if planning_reopen_transfer is not None:
            return {
                "success": False,
                "reopen_discussion": True,
                **planning_reopen_transfer,
            }
        if not finish or not finish.get("approved"):
            return finish or result

        # A provider exit is only a liveness event. The candidate is complete
        # only after the manager decision is durably recorded and committed.
        transition = HitlRuntimeState(self.work_dir).frontier_decision_transition()
        if not isinstance(transition, dict):
            return {
                "success": False,
                "hitl": True,
                "phase": "frontier_decision",
                "error": "Runtime finalized the worker request without a durable frontier decision.",
            }
        if (
            str(transition.get("attempt_id", "")).strip() != attempt_id
            or str(transition.get("parent_node_sha", "")).strip() != parent_node_id
            or str(transition.get("proposal_idea_id", "")).strip() != proposal_idea_id
        ):
            return {
                "success": False,
                "hitl": True,
                "phase": "frontier_decision",
                "error": "Runtime found a frontier decision for a different candidate attempt.",
            }
        candidate_sha = str(transition.get("candidate_node_sha", "")).strip()
        if not candidate_sha:
            return {
                "success": False,
                "hitl": True,
                "phase": "frontier_decision",
                "error": "Prepared frontier decision has no candidate checkpoint.",
            }
        restore_hitl_checkpoint_with_artifacts(
            self.work_dir,
            checkpoint_sha=candidate_sha,
            artifact_snapshot_id=str(
                transition.get("artifact_snapshot_id", "")
            ).strip() or None,
        )
        phase_result = self._commit_frontier_decision(
            runtime=runtime,
            transition=transition,
        )
        if not isinstance(phase_result.get("scored_candidate"), dict):
            return {
                "success": False,
                "hitl": True,
                "phase": "frontier_decision",
                "error": "Frontier decision commit did not produce a scored candidate.",
            }

        return {
            **result,
            "success": True,
            "hitl": True,
            "phase": "complete",
            "scored_candidate": phase_result["scored_candidate"],
        }

    def _score_candidate_in_private_workspace(
        self,
        *,
        source_sha: str,
        sealed_scoring: Optional[Dict[str, Optional[Path]]],
        temporary_ref: Optional[str] = None,
        artifact_snapshot_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run the scorer without restoring evaluator inputs to the worker workspace."""
        return run_isolated_scorer(
            work_dir=self.work_dir,
            source_sha=source_sha,
            sealed_dir=(sealed_scoring or {}).get("path"),
            scorer=self.scorer,
            temporary_ref=temporary_ref,
            artifact_snapshot_id=artifact_snapshot_id,
        )

    def _call_proposal_generator(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
        attempt_history: list[Dict[str, Any]],
        prompt_suffix: str = "",
        env_extra: Optional[Dict[str, str]] = None,
        launch_dir: Optional[Path] = None,
        candidate_recording: bool = False,
        cancel_event: Optional[threading.Event] = None,
        output_prefix: str = "",
    ) -> Any:
        prompt_builder = self._collaborative_final_prompt_builder(
            parent_sha=parent_sha,
            attempt_dir=attempt_dir,
        )
        return invoke_proposal_generator(
            self.proposal_generator,
            idea=self.idea,
            work_dir=self.work_dir,
            parent_sha=parent_sha,
            attempt_dir=attempt_dir,
            attempt_history=attempt_history,
            prompt_suffix=prompt_suffix,
            env_extra=env_extra,
            launch_dir=launch_dir,
            candidate_recording=candidate_recording,
            cancel_event=cancel_event,
            output_prefix=output_prefix,
            prompt_builder=prompt_builder,
        )

    def _collaborative_final_writing_session(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
    ) -> Optional[tuple[Dict[str, Any], Dict[str, Any]]]:
        """Return the exact final-writing session, when this attempt owns one."""

        state = HitlRuntimeState(self.work_dir)
        action = state.snapshot().get("next_autoresearch_action")
        if not isinstance(action, dict) or action.get("proposal_discussion") is None:
            return None
        preparation_attempt_id = str(action.get("attempt_id", "")).strip()
        if (
            action.get("kind") != "prepare_proposal"
            or action.get("status") != "resolved"
            or str(action.get("parent_node_sha", "")).strip() != parent_sha
            or not preparation_attempt_id
        ):
            raise RuntimeError(
                "Collaborative final writing does not match its proposal preparation."
            )
        session = state.proposal_discussion_snapshot(
            parent_node_sha=parent_sha,
            preparation_attempt_id=preparation_attempt_id,
            candidate_attempt_id=Path(attempt_dir).name,
        )
        if session.get("phase") != "final_writing":
            raise RuntimeError(
                "Ordinary proposal generation cannot start before discussion final writing."
            )
        return action, session

    def _prepare_proposal_owner_tool_context(
        self,
        runtime: HitlRuntime,
        *,
        parent_sha: str,
        attempt_dir: Path,
        proposal_review_path: Path,
    ) -> None:
        """Prepare the ordinary proposer, adding only final-owner discussion reads."""

        final_writing = self._collaborative_final_writing_session(
            parent_sha=parent_sha,
            attempt_dir=attempt_dir,
        )
        extra: Dict[str, Any] = {}
        if final_writing is not None:
            action, _session = final_writing
            extra = {
                "proposal_preparation_attempt_id": str(action["attempt_id"]),
                "proposal_discussion_attempt_dir": attempt_dir,
                "proposal_discussion_final_owner": True,
            }
        runtime.prepare_idea_tool_context(
            hitl_stage="proposal",
            actor="autoresearch_proposer",
            provenance={
                "parent_node_id": parent_sha,
                "attempt_id": attempt_dir.name,
            },
            proposal_review_path=proposal_review_path,
            **extra,
        )

    def _collaborative_final_prompt_builder(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
    ) -> Optional[Callable[[str], str]]:
        """Attach bounded meeting history to every matching proposer launch."""

        final_writing = self._collaborative_final_writing_session(
            parent_sha=parent_sha,
            attempt_dir=attempt_dir,
        )
        if final_writing is None:
            return None
        action, _session = final_writing
        preparation_attempt_id = str(action["attempt_id"])
        identity = {
            "parent_node_sha": parent_sha,
            "preparation_attempt_id": preparation_attempt_id,
            "candidate_attempt_id": Path(attempt_dir).name,
        }
        manager = self._proposal_hitl_runtime().manager
        summarize_method = getattr(manager, "summarize_proposal_discussion", None)

        def build(prompt_template: str) -> str:
            from agents.autoresearch_proposer import (
                MAX_AUTORESEARCH_PROPOSER_PROMPT_CHARS,
                collect_public_proposal_context,
            )
            from core.hitl_proposal_discussion import (
                ProposalDiscussionRecordStore,
                prepare_proposal_discussion_prompt,
                proposal_discussion_reopen_source_idea_ids,
            )
            from core.hitl_run_control import (
                current_hitl_run_budget_prompt,
                raise_if_hitl_run_stop_requested,
            )

            raise_if_hitl_run_stop_requested()
            self._proposal_hitl_runtime().register_proposal_discussion_prompt_template(
                prompt_template
            )
            current = HitlRuntimeState(self.work_dir).proposal_discussion_snapshot(
                **identity
            )
            if current.get("phase") != "final_writing":
                raise RuntimeError(
                    "Collaborative final-writing context no longer owns this proposer."
                )
            public_background = collect_public_proposal_context(
                self.work_dir,
                include_attempt_history=False,
                hitl_autoresearch_whiteboard=True,
            )
            store = ProposalDiscussionRecordStore(attempt_dir)
            source_ids = proposal_discussion_reopen_source_idea_ids(
                current,
                store.records(),
            )
            ideas_by_id = {
                str(record.get("idea_id", "")): record
                for record in self._proposal_hitl_runtime().log.records()
            }
            if any(idea_id not in ideas_by_id for idea_id in source_ids):
                raise RuntimeError(
                    "Proposal discussion reopening references an unavailable finalized idea."
                )

            def summarize(
                background: Dict[str, Any],
                prior_summary: str,
                records: List[Dict[str, Any]],
            ) -> str:
                if not callable(summarize_method):
                    raise ValueError(
                        "Proposal discussion compaction requires the configured HITL manager."
                    )
                return str(
                    summarize_method(
                        public_background=background,
                        prior_summary=prior_summary,
                        records=records,
                    )
                )

            def current_session() -> Dict[str, Any]:
                raise_if_hitl_run_stop_requested()
                value = HitlRuntimeState(self.work_dir).proposal_discussion_snapshot(
                    **identity
                )
                if value.get("phase") != "final_writing":
                    raise RuntimeError(
                        "Collaborative final-writing context became stale."
                    )
                return value

            return prepare_proposal_discussion_prompt(
                store=store,
                session=current,
                prompt_template=prompt_template,
                public_background=public_background,
                runtime_budget_prompt=current_hitl_run_budget_prompt(self.work_dir),
                summarize=summarize if callable(summarize_method) else None,
                current_session=current_session,
                allow_reopen=True,
                reopen_source_ideas=[ideas_by_id[idea_id] for idea_id in source_ids],
                maximum_prompt_chars=MAX_AUTORESEARCH_PROPOSER_PROMPT_CHARS,
            )

        return build

    def _proposal_hitl_runtime(self) -> HitlRuntime:
        self._restore_task_context()
        if self.hitl_runtime is None:
            binding = getattr(self, "_hitl_run_binding", None)
            self.hitl_runtime = HitlRuntime(
                self.work_dir,
                "experiment_runner",
                manager=binding[0] if binding is not None else None,
                channel=binding[1] if binding is not None else None,
                use_hitl_autoresearch_whiteboard=True,
                hitl_mode=self.hitl_mode,
                restore_task_context=self._restore_task_context,
            )
        return self.hitl_runtime

    def _restore_task_context(self) -> None:
        self._task_context = HitlRuntimeState(self.work_dir).bind_task_context(
            self._task_context
        )

    def _reload_manager_after_hitl_restore(self) -> None:
        """Remove failed-attempt context from a surviving manager instance."""
        self._restore_task_context()
        if self.hitl_runtime is not None:
            reloader = getattr(self.hitl_runtime, "reload_manager_after_state_restore", None)
            if callable(reloader):
                reloader()

    def _abandon_pending_worker_request_for_rollback(self, reason: str) -> None:
        """Cancel only a live runtime command before reverting an attempt."""
        if self.hitl_runtime is None:
            return
        canceller = getattr(self.hitl_runtime, "abandon_pending_worker_request_for_rollback", None)
        if callable(canceller):
            canceller(reason)

    def _ensure_results_json(
        self,
        stage: str,
        scorer_result: Optional[Dict[str, Any]] = None,
    ) -> Path:
        """
        Ensure a public scoring/results.json exists for node traceability.

        If the scorer fails before producing results.json, write a small public
        failure payload so the candidate state can still be checkpointed.
        """
        return ensure_results_json(
            self.work_dir,
            stage,
            scorer_result,
            created_at=utc_now(),
        )

    def _idea_with_comments(self, proposal: str) -> Dict[str, Any]:
        return idea_with_comments(self.idea, proposal)

    def _clear_stale_results_json(self) -> None:
        clear_stale_results_json(self.work_dir)

    def _read_experiment_plan(self) -> str:
        path = self.work_dir / "plans" / "experiment_runner_plan.md"
        if not path.is_file():
            raise RuntimeError("HITL frontier state requires plans/experiment_runner_plan.md")
        return path.read_text(encoding="utf-8")

    def _complete_objective_score(
        self,
        scorer_result: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Keep the complete runtime-derived scoring payload for HITL frontier review."""
        if scorer_result is None:
            scorer_result = {}
            pipeline_results_path = self.work_dir / ".neurico" / "pipeline_results.json"
            try:
                pipeline_results = json.loads(pipeline_results_path.read_text(encoding="utf-8"))
                stages = pipeline_results.get("stages", {})
                stage_result = stages.get("scorer", {}) if isinstance(stages, dict) else {}
                if isinstance(stage_result, dict):
                    scorer_result = stage_result
            except (OSError, json.JSONDecodeError):
                pass
            # Initial frontier creation follows the completed pipeline scorer,
            # before a worker can resume against this AutoResearch workspace.
            # Its runtime result is represented by the pipeline artifact.
            results_path = self.work_dir / "scoring" / "results.json"
            try:
                initial_results: Any = json.loads(results_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                initial_results = {"error": "scoring/results.json could not be read"}
            complete = dict(scorer_result)
            complete["results"] = initial_results
            return complete
        complete = dict(scorer_result) if isinstance(scorer_result, dict) else {}
        trusted_results = complete.get("results")
        if not isinstance(trusted_results, dict):
            trusted_results = {
                "error": str(complete.get("error", ""))
                or "Runtime scorer produced no structured result payload."
            }
        complete["results"] = trusted_results
        return complete

    def _initial_frontier_acceptance_reason(self) -> str:
        return _initial_frontier_acceptance_reason(self.work_dir)

    def _proposal_type_for(self, proposal_idea_id: str) -> str:
        runtime = self._proposal_hitl_runtime()
        for record in reversed(runtime.log.records()):
            if record.get("idea_id") == proposal_idea_id:
                value = str(record.get("proposal_type", "")).strip()
                if value in {"exploitation", "exploration"}:
                    return value
                break
        raise RuntimeError(
            f"HITL proposal idea is missing a valid proposal_type: {proposal_idea_id}"
        )

    def _attempt_id(self, attempt_dir: Path) -> str:
        """Stable id for the attempt used to attribute whiteboard mutations.

        Format matches the on-disk layout: <safe_parent_sha>/<attempt_N>.
        Recorded on tips by clear_tip / prune_tip so a rejection can be
        rolled back with `revert_attempt`.
        """
        return attempt_id_for(self.history.history_root, attempt_dir)

    def _revert_whiteboard_for(self, attempt_id: str) -> None:
        """Undo any clear/prune the comment_handler or proposer made this attempt.

        The rejected code change is being rolled back by `restore_checkpoint`,
        so tips the handler claimed as incorporated no longer are, and tips
        the proposer pruned as wrong were pruned based on a plan that will
        not survive. Adds are left alone: their content is the learning we
        want to keep across rejection.
        """
        if not attempt_id:
            return
        wb = HitlAutoResearchWhiteboard(self.work_dir).load()
        reverted = revert_whiteboard_attempt(wb, attempt_id)
        if reverted:
            wb.save()

    def _restore_rejected_candidate_workspace(
        self,
        *,
        parent_sha: str,
        attempt_id: str,
        clean_untracked_public: bool = True,
    ) -> None:
        """Restore a rejected candidate while preserving its useful whiteboard adds."""
        runtime_state = HitlRuntimeState(self.work_dir)
        runtime_state.begin_rejected_whiteboard_cleanup(attempt_id)
        restore_hitl_frontier_node(self.work_dir, parent_sha)
        remove_public_sealed_paths(self.work_dir)
        self._revert_whiteboard_for(attempt_id)
        runtime_state.complete_rejected_whiteboard_cleanup(attempt_id)

def run_hitl_autoresearch_loop(
    idea: Dict[str, Any],
    idea_id: str,
    work_dir: Path,
    history_root: Path,
    iterations: int,
    provider: str = "claude",
    templates_dir: Optional[Path] = None,
    full_permissions: bool = True,
    proposal_timeout: Optional[int] = 900,
    comment_timeout: Optional[int] = 1800,
    scorer_timeout: Optional[int] = 600,
    resource_finder_timeout: Optional[int] = None,
    hitl_manager: Optional[Any] = None,
    hitl_channel: Optional[Any] = None,
    hitl_manager_config: Optional[Dict[str, Any]] = None,
    pending_hitl_recovery: Optional[HitlRecoveryResult] = None,
    hitl_mode: HitlMode | str = HitlMode.FULL,
    proposal_mode_config: Optional[ProposalModeConfig] = None,
    planning_mode_config: Optional[PlanningModeConfig] = None,
) -> AutoResearchRunResult:
    """
    Run AutoResearch with NeuriCo's real proposer, comment handler, and scorer.

    This is the production integration point used by runner.py in Phase 6.
    """
    from agents.autoresearch_proposer import (
        compose_autoresearch_proposer_prompt_template,
        generate_autoresearch_proposal_prompt,
        run_autoresearch_proposer,
    )
    from agents.proposal_discussion import run_proposal_discussion_task
    from agents.planning_discussion import run_planning_discussion_task
    from agents.proposal_assessment import run_proposal_reviewer, run_proposal_verifier
    from agents.comment_handler import build_comment_handler_launch
    from core.agent_cli import managed_experiment_prompt
    from core.agent_runner import run_prebuilt_cli_agent
    from core.scorer import run_scorer

    work_dir = Path(work_dir)
    selected_proposal_mode = normalize_proposal_mode_config(proposal_mode_config)
    selected_planning_mode = normalize_planning_mode_config(planning_mode_config)
    if templates_dir is None:
        templates_dir = Path(__file__).parent.parent.parent / "templates"

    def proposal_generator(
        idea_payload: Dict[str, Any],
        proposal_work_dir: Path,
        parent_sha: str,
        attempt_dir: Path,
        attempt_history: list[Dict[str, Any]],
        prompt_suffix: str = "",
        env_extra: Optional[Dict[str, str]] = None,
        launch_dir: Optional[Path] = None,
        candidate_recording: bool = False,
        cancel_event: Optional[threading.Event] = None,
        output_prefix: Optional[str] = None,
        prompt_builder: Optional[Callable[[str], str]] = None,
    ) -> Dict[str, Any]:
        return run_autoresearch_proposer(
            idea=idea_payload,
            work_dir=proposal_work_dir,
            parent_sha=parent_sha,
            attempt_dir=attempt_dir,
            provider=provider,
            templates_dir=templates_dir,
            timeout=proposal_timeout,
            full_permissions=full_permissions,
            attempt_history=attempt_history,
            prompt_suffix=prompt_suffix,
            env_extra=env_extra,
            launch_dir=launch_dir,
            candidate_recording=candidate_recording,
            cancel_event=cancel_event,
            output_prefix=output_prefix,
            prompt_builder=prompt_builder,
        )

    def proposal_prompt_template_renderer(
        *,
        parent_sha: str,
        attempt_dir: Path,
        attempt_history: list[Dict[str, Any]],
    ) -> str:
        prompt = generate_autoresearch_proposal_prompt(
            idea=idea,
            work_dir=work_dir,
            parent_sha=parent_sha,
            attempt_dir=attempt_dir,
            templates_dir=Path(templates_dir),
            provider=provider,
            attempt_history=attempt_history,
            hitl_idea_reporting=True,
            hitl_submission=True,
            hitl_autoresearch_whiteboard=True,
            hitl_mode=normalize_hitl_mode(hitl_mode).value,
            candidate_recording=False,
        )
        return compose_autoresearch_proposer_prompt_template(
            prompt,
            "",
            include_discussion_context=True,
        )

    def hitl_comment_mode(
        comment_idea: Dict[str, Any],
        comment_work_dir: Path,
        prompt_override: str,
        log_prefix: str,
        env_extra: Optional[Dict[str, str]] = None,
        logs_dir: Optional[Path] = None,
    ) -> Dict[str, Any]:
        if logs_dir is None:
            raise RuntimeError(
                "HITL comment-handler logs require a runtime-owned attempt directory."
            )
        from core.dsi_slurm_artifacts import (
            DSI_SLURM_ARTIFACTS_DIR,
            move_dsi_slurm_artifacts,
        )
        from core.dsi_slurm_remote import dsi_slurm_remote_workspace

        # Managed native jobs keep private logs across worker replacements.
        # Skip legacy workspace setup and its per-attempt artifact archive.
        workspace = (
            nullcontext(None)
            if service_for(comment_work_dir) is not None
            else dsi_slurm_remote_workspace(idea, comment_work_dir)
        )
        with workspace as dsi_remote_info:
            if dsi_remote_info is not None:
                print(f"DSI remote workspace: {dsi_remote_info['remote_root']}")
            launch = build_comment_handler_launch(
                idea=comment_idea,
                work_dir=comment_work_dir,
                provider=provider,
                templates_dir=templates_dir,
                full_permissions=full_permissions,
                dsi_remote_info=dsi_remote_info,
                prompt_override=managed_experiment_prompt(
                    prompt_override, provider=provider, full_permissions=full_permissions
                ),
                prompt_override_only=True,
                logs_dir=Path(logs_dir),
                log_prefix=log_prefix,
                env_extra=env_extra,
            )
            result = run_prebuilt_cli_agent(
                command_argv=launch["command_argv"],
                prompt=launch["prompt"],
                work_dir=launch["work_dir"],
                log_file=launch["log_file"],
                transcript_file=launch["transcript_file"],
                env=launch["env"],
                timeout=comment_timeout,
                provider=provider,
                defer_provider_failure_to_runtime=True,
            )
            if result.get("timed_out"):
                result["error"] = (
                    f"AutoResearch HITL comment handler timed out after {comment_timeout}s"
                )
            # Archive transient cluster artifacts into the runtime-owned attempt
            # directory before the workspace is checkpointed. No-op when none exist.
            if dsi_remote_info is not None:
                move_dsi_slurm_artifacts(
                    comment_work_dir,
                    Path(logs_dir) / DSI_SLURM_ARTIFACTS_DIR,
                )
        return result

    def proposal_assessment_runner(**request: Any) -> Dict[str, Any]:
        role = str(request.pop("role", "")).strip()
        runners = {
            "discussion": run_proposal_discussion_task,
            "planning_discussion": run_planning_discussion_task,
            "verifier": run_proposal_verifier,
            "reviewer": run_proposal_reviewer,
        }
        if role not in runners:
            raise RuntimeError(f"Unsupported proposal assessment role: {role}")
        return runners[role](
            work_dir=work_dir,
            provider=provider,
            templates_dir=templates_dir,
            timeout=(
                comment_timeout
                if role == "planning_discussion"
                else proposal_timeout
            ),
            full_permissions=full_permissions,
            hitl_mode=normalize_hitl_mode(hitl_mode).value,
            **request,
        )

    def planning_discussion_prompt_template_renderer(
        *,
        approved_proposal: str,
        discussion_task_id: str,
        assigned_candidate_sha: str,
        autoresearch_attempt: bool,
    ) -> tuple[str, Dict[str, Any]]:
        from agents.planning_discussion import planning_discussion_prompt_template

        prompt, prompt_inputs = planning_discussion_prompt_template(
            idea=idea,
            work_dir=work_dir,
            approved_proposal=approved_proposal,
            discussion_task_id=discussion_task_id,
            assigned_candidate_sha=assigned_candidate_sha,
            autoresearch_attempt=autoresearch_attempt,
            templates_dir=Path(templates_dir),
            hitl_mode=normalize_hitl_mode(hitl_mode).value,
            provider=provider,
        )
        public_background = dict(prompt_inputs["public_context"])
        public_background["whiteboard_active_tips_md"] = prompt_inputs[
            "whiteboard_active_tips_md"
        ]
        return prompt, public_background

    def scorer(score_work_dir: Path) -> Dict[str, Any]:
        return run_scorer(
            work_dir=score_work_dir,
            timeout=scorer_timeout,
            idea=idea,
        )

    HitlRuntimeState(work_dir).bind_task_context(idea)
    experiment_runtime = HitlRuntime(
        work_dir,
        "experiment_runner",
        manager=hitl_manager,
        channel=hitl_channel,
        config=hitl_manager_config,
        use_hitl_autoresearch_whiteboard=True,
        hitl_mode=hitl_mode,
    )

    def additional_agent_runner(**request: Any) -> Dict[str, Any]:
        from core.manager_additional_agents import run_additional_agent

        return run_additional_agent(
            str(request.pop("agent", "")),
            idea=idea,
            work_dir=work_dir,
            templates_dir=templates_dir,
            provider=provider,
            timeout=resource_finder_timeout,
            full_permissions=full_permissions,
            manager=experiment_runtime.manager,
            channel=experiment_runtime.channel,
            manager_config=hitl_manager_config,
            hitl_mode=hitl_mode,
            **request,
        )

    controller = HitlAutoResearchController(
        idea=idea,
        idea_id=idea_id,
        work_dir=work_dir,
        history_root=history_root,
        proposal_generator=proposal_generator,
        scorer=scorer,
        hitl_runtime=experiment_runtime,
        hitl_comment_mode=hitl_comment_mode,
        pending_hitl_recovery=pending_hitl_recovery,
        hitl_mode=hitl_mode,
        proposal_mode_config=selected_proposal_mode,
        planning_mode_config=selected_planning_mode,
        additional_agent_runner=additional_agent_runner,
        proposal_assessment_runner=proposal_assessment_runner,
        proposal_prompt_template_renderer=proposal_prompt_template_renderer,
        planning_discussion_prompt_template_renderer=(
            planning_discussion_prompt_template_renderer
        ),
    )
    return controller.run(iterations=iterations)
