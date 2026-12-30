"""
Research Pipeline Orchestrator

This module orchestrates the multi-agent research pipeline:
1. Resource Finder Agent (CLI-based): Literature review, dataset/code gathering
2. (Optional) Human review checkpoint
3. Experiment Runner Agent (CLI-based by default, Scribe optional): Implementation, experimentation, analysis

When scoring_enabled=True is passed to run_pipeline(), two extra stages are
woven into the flow:
    - rule_maker (between resource_finder and experiment_runner): writes a
      per-run artifact protocol (scoring/interface.md, scoring/eval.py,
      scoring/targets.json, scoring/rule_maker_log.md).
    - scorer (after experiment_runner): executes scoring/eval.py and writes
      scoring/results.json.
Plus a seal/unseal step that moves the scorer-side files out of the workspace
during the runner stage so the runner cannot read them.

The orchestrator manages agent execution flow, monitors completion, handles errors,
and tracks pipeline state.
"""

from pathlib import Path
from typing import Callable, Optional, List, Dict, Any
import json
import shutil
import subprocess
import sys
import time

from agents.resource_finder import run_resource_finder
from agents.eval_verifier import (
    FAILURE_KIND_EVIDENCE_INVALID,
    build_manager_conformance_report,
    extract_eval_contract,
    format_violations_for_retry,
    has_user_eval_contract,
    run_eval_verifier,
)
from agents.rule_maker import (
    generate_rule_maker_prompt,
    run_rule_maker,
    validate_hitl_rule_maker_outputs,
)
from agents.rule_maker_bootstrap import (
    BOOTSTRAP_OUTPUT_FILES,
    generate_managed_baseline_rule_maker_prompt,
    run_bootstrap_rule_maker,
    validate_bootstrap_outputs,
)
from agents.manifest_trimmer import make_trimmer_callable
from core.agent_cli import (
    PROVIDER_WORKSPACE_ROOTS,
    build_agent_command,
    build_agent_environment,
    managed_experiment_prompt,
)
from core.scorer import run_scorer
from core.native_slurm import check_scoring_interruption, service_for
from core.hitl_scoring_workspace import (
    discard_isolated_scoring_workspace,
    prepare_isolated_scoring_artifacts,
    run_isolated_scorer,
    scoring_source_workspace_fingerprint,
    scoring_source_workspace_scope,
)
from core.hitl_artifact_snapshots import (
    discard_hitl_artifact_snapshot,
    restore_hitl_checkpoint_with_artifacts,
    validate_hitl_artifact_snapshot,
)
from core.hitl_runtime_state import (
    HitlRuntimeState,
    HitlRuntimeStateError,
    worker_command_requires_resume,
)
from core.scoring_seal import (
    sealed_dir_for,
    seal_scoring_files,
    unseal_scoring_files,
    verify_sealed_scoring_manifest,
)
from core.workspace_manifest import (
    build_baseline_candidate_manifest,
    build_manifest,
    curate_manifest,
)
from core.phase_state import (
    check_working_directory,
    validate_outputs,
    write_state_document,
)
from core.hitl import (
    HitlValidationError,
    HitlRuntime,
    persist_hitl_required_artifact_contract,
    validate_required_artifact_contract,
)
from core.hitl_resource_finder import run_resource_finder_hitl
from core.hitl_git_state import HitlGitStateStore
from core.hitl_git import delete_git_ref
from core.hitl_run_control import (
    HitlInitialScoringRepairControl,
    HitlRollbackControl,
    HitlRunStopRequested,
    LocalCleanupPending,
)
from core.hitl_mode import HitlMode, normalize_hitl_mode
from core.hitl_planning_mode import (
    COLLABORATIVE_PLANNING_MODE,
    PlanningModeConfig,
    normalize_planning_mode_config,
    require_managed_autoresearch_planning_mode,
)
from core.hitl_paths import hitl_artifact_contract_path
from core.hitl_stage_runtime import (
    HitlStageRollback,
    StagePlanningMeetingHandle,
    continue_worker_after_planning_reopens,
    prepare_stage_planning_meeting_handle,
    run_plan_centered_hitl_stage,
    run_worker_with_replacements,
)
from core.hitl_util import atomic_write_json, utc_now
from core.hitl_workspace_guard import HitlWorkspaceWriteGuard
from core.research_environment import normalize_workspace_mode, read_workspace_mode
from templates.research_agent_instructions import generate_instructions


class PipelineState:
    """Tracks pipeline execution state."""

    def __init__(
        self,
        work_dir: Path,
        *,
        workflow: Optional[str] = None,
        focused_autoresearch: Optional[bool] = None,
    ):
        self.work_dir = Path(work_dir)
        self.workspace_mode = read_workspace_mode(self.work_dir)
        self.state_file = self.work_dir / ".neurico" / "pipeline_state.json"
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        state_existed = self.state_file.exists()

        # Initialize or load state
        if state_existed:
            with open(self.state_file, "r", encoding="utf-8") as f:
                self.state = json.load(f)
        else:
            self.state = {
                "created_at": utc_now(),
                "stages": {},
                "current_stage": None,
                "completed": False,
            }
        recorded_workspace_mode = self.state.get("workspace_mode")
        if recorded_workspace_mode is not None and (
            normalize_workspace_mode(recorded_workspace_mode) is not self.workspace_mode
        ):
            raise RuntimeError(
                "Pipeline state and protected research-environment state disagree."
            )
        self.state["workspace_mode"] = self.workspace_mode.value
        if workflow is not None:
            requested = str(workflow).strip().lower()
            if requested != "ordinary":
                raise ValueError("Only ordinary research records a pipeline workflow marker.")
            recorded = str(self.state.get("workflow", "")).strip().lower()
            if state_existed and recorded != requested:
                raise RuntimeError(
                    "This workspace belongs to AutoResearch and cannot be opened as "
                    "Ordinary research."
                )
            self.state["workflow"] = requested
        recorded_focus = self.state.get("focused_autoresearch")
        if recorded_focus is not None and type(recorded_focus) is not bool:
            raise RuntimeError(
                "Pipeline state has an invalid focused-mode setting."
            )
        if focused_autoresearch is not None:
            if type(focused_autoresearch) is not bool:
                raise TypeError("focused_autoresearch must be a Boolean when supplied.")
            established_focus = bool(recorded_focus) if recorded_focus is not None else False
            if state_existed and focused_autoresearch != established_focus:
                raise RuntimeError(
                    "This workspace already has a different focused-mode setting."
                )
            if not state_existed:
                self.state["focused_autoresearch"] = focused_autoresearch
                recorded_focus = focused_autoresearch
        self.focused_autoresearch = (
            bool(recorded_focus) if recorded_focus is not None else False
        )
        self.state.setdefault("stages", {})
        self.state.setdefault("current_stage", None)
        self.state.setdefault("completed", False)
        self._save()

    @classmethod
    def read_focused_autoresearch(cls, work_dir: Path) -> bool:
        """Read the established focused-mode setting without mutating state."""
        state_file = Path(work_dir) / ".neurico" / "pipeline_state.json"
        if not state_file.is_file():
            return False
        try:
            payload = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError("The workspace pipeline state is unreadable.") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("The workspace pipeline state is invalid.")
        value = payload.get("focused_autoresearch")
        if value is not None and type(value) is not bool:
            raise RuntimeError(
                "Pipeline state has an invalid focused-mode setting."
            )
        return bool(value) if value is not None else False

    @classmethod
    def read_workflow(cls, work_dir: Path) -> str:
        """Read the established workflow marker without mutating state."""
        state_file = Path(work_dir) / ".neurico" / "pipeline_state.json"
        if not state_file.is_file():
            return ""
        try:
            payload = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError("The workspace pipeline state is unreadable.") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("The workspace pipeline state is invalid.")
        workflow = str(payload.get("workflow", "")).strip().lower()
        if workflow not in {"", "ordinary"}:
            raise RuntimeError("Pipeline state has an invalid workflow marker.")
        return workflow or "autoresearch"

    @classmethod
    def read_focused_managed_ordinary(cls, work_dir: Path) -> bool:
        """Return whether the workspace is focused managed Ordinary research."""
        return (
            cls.read_workflow(work_dir) == "ordinary"
            and cls.read_focused_autoresearch(work_dir)
        )

    @classmethod
    def require_compatible_workflow(cls, work_dir: Path, requested_workflow: str) -> None:
        """Reject an unsupported switch between Ordinary and AutoResearch."""
        requested = str(requested_workflow).strip().lower()
        if requested not in {"ordinary", "autoresearch"}:
            raise ValueError("Choose ordinary research or AutoResearch.")
        state_file = Path(work_dir) / ".neurico" / "pipeline_state.json"
        if not state_file.is_file():
            return
        try:
            payload = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError("The workspace pipeline state is unreadable.") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("The workspace pipeline state is invalid.")
        recorded = str(payload.get("workflow", "")).strip().lower()
        if recorded and recorded not in {"ordinary", "autoresearch"}:
            raise RuntimeError("The workspace pipeline state has an unsupported workflow.")
        if requested == "ordinary" and recorded != "ordinary":
            raise RuntimeError(
                "This workspace belongs to AutoResearch and cannot be opened as "
                "Ordinary research."
            )
        if requested == "autoresearch" and recorded == "ordinary":
            raise RuntimeError(
                "This workspace belongs to Ordinary research and cannot be opened as "
                "AutoResearch."
            )

    def _save(self):
        """Save state to disk."""
        atomic_write_json(self.state_file, self.state, fsync_parent=False)
        write_state_document(self.work_dir, self.state)

    def start_stage(
        self,
        stage_name: str,
        expected_outputs: Optional[List[str]] = None,
        next_steps: Optional[List[str]] = None,
    ):
        """Mark a stage as started."""
        self.state["current_stage"] = stage_name
        workspace_check = check_working_directory(self.work_dir)
        self.state["stages"][stage_name] = {
            "status": "in_progress",
            "started_at": utc_now(),
            "completed_at": None,
            "success": None,
            "outputs": {},
            "expected_outputs": list(expected_outputs or []),
            "next_steps": list(next_steps or []),
            "workspace_check": workspace_check,
        }
        self._save()

    def complete_stage(
        self, stage_name: str, success: bool, outputs: Optional[Dict] = None
    ) -> bool:
        """Mark a stage as completed."""
        if stage_name not in self.state["stages"]:
            self.state["stages"][stage_name] = {}

        stage = self.state["stages"][stage_name]
        completion_workspace_check = check_working_directory(self.work_dir)
        validation = validate_outputs(self.work_dir, stage.get("expected_outputs", []))
        final_success = (
            bool(success)
            and completion_workspace_check["healthy"]
            and validation["valid"]
        )
        self.state["stages"][stage_name].update(
            {
                "status": "completed" if final_success else "failed",
                "completed_at": utc_now(),
                "success": final_success,
                "outputs": outputs or {},
                "workspace_check_at_completion": completion_workspace_check,
                "output_validation": validation,
            }
        )
        self.state["current_stage"] = None
        self._save()
        return final_success

    def mark_completed(self):
        """Mark entire pipeline as completed."""
        self.state["completed"] = True
        self.state["completed_at"] = utc_now()
        self._save()

    def convert_completed_ordinary_to_autoresearch(self) -> None:
        """Commit the one supported workflow transition after baseline approval."""
        recorded = str(self.state.get("workflow", "")).strip().lower()
        if recorded == "" and bool(self.state.get("completed")):
            return
        if recorded != "ordinary" or not bool(self.state.get("completed")):
            raise RuntimeError(
                "Baseline construction requires a completed Ordinary research workspace."
            )
        self.state.pop("workflow", None)
        self._save()

    def get_stage_status(self, stage_name: str) -> Optional[str]:
        """Get status of a stage (in_progress, completed, failed, or None)."""
        return self.state["stages"].get(stage_name, {}).get("status")

    def is_stage_completed(self, stage_name: str) -> bool:
        """Check if a stage completed successfully."""
        stage = self.state["stages"].get(stage_name, {})
        return stage.get("status") == "completed" and stage.get("success", False)

    def set_runtime_recovery(self, stage_name: str, payload: Dict[str, Any]) -> None:
        recovery = self.state.setdefault("runtime_recovery", {})
        recovery[stage_name] = dict(payload)
        self._save()

    def get_runtime_recovery(self, stage_name: str) -> Optional[Dict[str, Any]]:
        recovery = self.state.get("runtime_recovery", {})
        if not isinstance(recovery, dict):
            return None
        value = recovery.get(stage_name)
        return value if isinstance(value, dict) else None

    def clear_runtime_recovery(self, stage_name: str) -> None:
        recovery = self.state.get("runtime_recovery")
        if isinstance(recovery, dict) and stage_name in recovery:
            del recovery[stage_name]
            if not recovery:
                self.state.pop("runtime_recovery", None)
            self._save()


# Stage names tracked in PipelineState when scoring_enabled=True
RULE_MAKER_STAGE = "rule_maker"
SCORER_STAGE = "scorer"
INITIAL_SCORING_REPAIR_KIND = "initial_scoring_repair"

# Stage names tracked in PipelineState when bootstrap_mode=True
BOOTSTRAP_MANIFEST_STAGE = "bootstrap_manifest"
BOOTSTRAP_RULE_MAKER_STAGE = "bootstrap_rule_maker"

# Runtime artifacts moved out of the workspace during the bootstrap rule_maker
# stage so the agent cannot see values that would bias target choice. Restored
# before the scorer runs. Mirrors the forward-mode scoring_seal seal/unseal
# pattern but for an existing-workspace's outputs rather than scoring inputs.
BOOTSTRAP_SEALED_PATHS: List[str] = [
    "results",
    "experiments",
    "logs",
    "paper_draft",
    "paper",
    "REPORT.md",
    "planning.md",
]


def _require_reviewed_workspace_unchanged(
    work_dir: Path,
    reviewed_fingerprint: str,
    reviewed_scope: Optional[Dict[str, Any]] = None,
) -> None:
    """Refuse a HITL handoff when public artifacts changed after review began."""
    from core.hitl_workspace_guard import HitlWorkspaceWriteGuard

    expected = str(reviewed_fingerprint or "").strip()
    current = HitlWorkspaceWriteGuard.public_fingerprint(
        work_dir,
        scope=reviewed_scope,
    )
    if not expected or current != expected:
        raise RuntimeError(
            "HITL workspace changed after its reviewed snapshot or has no saved fingerprint; "
            "refusing to approve changed or unverified stage outputs."
        )


def _is_saved_initial_stage_approval(request: Dict[str, Any]) -> bool:
    """Recognize completion from the durable manager response, not worker-only flags."""
    return (
        request.get("pipeline_stage") in {"resource_finder", RULE_MAKER_STAGE}
        and request.get("kind") == "phase_finish"
        and request.get("status") == "resolved"
        and request.get("hitl_stage") in {"execution", "review"}
        and (request.get("response") or {}).get("status") == "approved"
    )


def _is_saved_plan_to_execution_handoff(
    request: Any,
    continuation: Any,
    *,
    pipeline_stage: str,
    actor: str,
    provenance: Optional[Dict[str, Any]] = None,
) -> bool:
    """Recognize the existing approved-plan continuation boundary."""

    if not isinstance(request, dict) or not isinstance(continuation, dict):
        return False
    response = request.get("response")
    expected_provenance = dict(provenance or {})
    return bool(
        request.get("kind") == "phase_finish"
        and request.get("pipeline_stage") == pipeline_stage
        and request.get("hitl_stage") == "plan"
        and request.get("status") == "resolved"
        and isinstance(response, dict)
        and response.get("status") == "approved"
        and not bool(response.get("final"))
        and continuation.get("pipeline_stage") == pipeline_stage
        and continuation.get("hitl_stage") == "execution"
        and continuation.get("actor") == actor
        and dict(request.get("provenance") or {}) == expected_provenance
        and dict(continuation.get("provenance") or {}) == expected_provenance
        and bool(str(continuation.get("prompt_block", "")).strip())
    )


def _terminal_worker_request_precedes(
    request: Any,
    *,
    boundary_started_at: Any,
) -> bool:
    """Prove that a terminal global request predates the current owner boundary."""

    if request is None:
        return True
    if not isinstance(request, dict) or worker_command_requires_resume(request):
        return False
    created_at = str(request.get("created_at", "")).strip()
    started_at = str(boundary_started_at or "").strip()
    return bool(
        request.get("status") in {"resolved", "cancelled"}
        and created_at
        and started_at
        and created_at < started_at
    )


class ResearchPipelineOrchestrator:
    """
    Orchestrates multi-agent research pipeline.

    Pipeline stages:
    1. resource_finder: Gather papers, datasets, code (CLI agent)
    2. (optional) human_review: Wait for human approval
    3. experiment_runner: Run experiments and analysis (CLI agent by default, Scribe optional)
    """

    def __init__(
        self,
        work_dir: Path,
        templates_dir: Optional[Path] = None,
        *,
        hitl_manager: Optional[Any] = None,
        hitl_channel: Optional[Any] = None,
        hitl_manager_config: Optional[Dict[str, Any]] = None,
        hitl_autoresearch: bool = False,
        managed_initial_run: bool = False,
        baseline_construction: bool = False,
        hitl_mode: HitlMode | str = HitlMode.FULL,
        planning_mode_config: Optional[PlanningModeConfig] = None,
        focused_autoresearch: Optional[bool] = None,
    ):
        """
        Initialize pipeline orchestrator.

        Args:
            work_dir: Working directory for research
            templates_dir: Path to templates directory (auto-detected if None)
        """
        self.work_dir = Path(work_dir)
        self.hitl_autoresearch = hitl_autoresearch
        self.baseline_construction = baseline_construction
        self.managed_initial_run = managed_initial_run or hitl_autoresearch or baseline_construction
        focused_managed_ordinary = bool(
            managed_initial_run and not hitl_autoresearch and not baseline_construction
        )
        focused_workflow = bool(hitl_autoresearch or focused_managed_ordinary)
        if focused_autoresearch is not None and not focused_workflow:
            raise ValueError(
                "Focused mode is valid only for managed Ordinary research or HITL AutoResearch."
            )
        state_path = self.work_dir / ".neurico" / "pipeline_state.json"
        focus_request = focused_autoresearch
        if focused_workflow and not state_path.exists() and focus_request is None:
            focus_request = False
        self.state = PipelineState(
            self.work_dir,
            workflow=(
                "ordinary"
                if self.managed_initial_run and not self.hitl_autoresearch
                else None
            ),
            focused_autoresearch=focus_request if focused_workflow else None,
        )
        self.focused_autoresearch = (
            self.state.focused_autoresearch if focused_workflow else False
        )
        self.focused_managed_ordinary = bool(
            focused_managed_ordinary and self.focused_autoresearch
        )
        self.workspace_mode = self.state.workspace_mode

        # Auto-detect templates directory if not provided
        if templates_dir is None:
            templates_dir = Path(__file__).parent.parent.parent / "templates"
        self.templates_dir = templates_dir
        self.hitl_manager = hitl_manager
        self.hitl_channel = hitl_channel
        self.hitl_manager_config = hitl_manager_config or {}
        self.hitl_mode = normalize_hitl_mode(hitl_mode)
        self._task_context: Optional[Dict[str, Any]] = None
        self.planning_mode_config = require_managed_autoresearch_planning_mode(
            normalize_planning_mode_config(planning_mode_config),
            managed_autoresearch=hitl_autoresearch,
        )

    def _bind_task_context(self, idea: Dict[str, Any]) -> None:
        self._task_context = HitlRuntimeState(self.work_dir).bind_task_context(idea)

    def _restore_task_context(self) -> None:
        if self._task_context is not None:
            self._bind_task_context(self._task_context)

    @staticmethod
    def _initial_stage_planning_owner(
        stage: str,
        rollback: HitlStageRollback,
    ) -> Dict[str, Any]:
        return {
            "kind": "initial_stage",
            "pipeline_stage": stage,
            "rollback_ref": rollback.hitl_snapshot.ref,
        }

    def _initial_stage_planning_record_root(
        self,
        *,
        stage: str,
        rollback: HitlStageRollback,
    ) -> Path:
        invocation_key = rollback.hitl_snapshot.ref.rsplit("/", 1)[-1]
        if not invocation_key:
            raise RuntimeError("Initial stage has no planning invocation identity.")
        return (
            self.work_dir
            / "logs"
            / "hitl"
            / "planning_discussions"
            / stage
            / invocation_key
        )

    def _initial_stage_planning_requested(self) -> bool:
        return bool(
            self.planning_mode_config.mode == COLLABORATIVE_PLANNING_MODE
            or HitlRuntimeState(
                self.work_dir
            ).stage_planning_discussion_attachment()
            is not None
        )

    def _initial_stage_planning_meeting(
        self,
        *,
        runtime: HitlRuntime,
        idea: Dict[str, Any],
        rollback: HitlStageRollback,
        worker_prompt_contexts: Dict[str, str],
        provider: str,
        timeout: Optional[int],
        full_permissions: bool,
    ) -> tuple[
        Optional[StagePlanningMeetingHandle],
        Optional[Callable[[], StagePlanningMeetingHandle]],
    ]:
        """Bind an existing meeting or return its lazy initial-stage initializer."""

        attachment = HitlRuntimeState(
            self.work_dir
        ).stage_planning_discussion_attachment()
        if (
            attachment is None
            and self.planning_mode_config.mode != COLLABORATIVE_PLANNING_MODE
        ):
            return None, None
        owner = self._initial_stage_planning_owner(
            runtime.pipeline_stage,
            rollback,
        )
        if attachment is not None:
            if attachment.get("owner") != owner:
                raise RuntimeError(
                    "Another stage invocation already owns a planning discussion."
                )
            session = dict(attachment["session"])
            participant_count = int(session["participant_count"])
            discussion_rounds = int(session["max_response_rounds"])
        else:
            participant_count = int(
                self.planning_mode_config.participant_count or 0
            )
            discussion_rounds = int(
                self.planning_mode_config.discussion_rounds or 0
            )
        from agents.planning_discussion import stage_planning_discussion_subject

        def factory() -> StagePlanningMeetingHandle:
            return prepare_stage_planning_meeting_handle(
                runtime=runtime,
                idea=idea,
                owner=owner,
                subject=stage_planning_discussion_subject(
                    pipeline_stage=runtime.pipeline_stage,
                    planning_context=worker_prompt_contexts["plan"],
                ),
                participant_count=participant_count,
                max_response_rounds=discussion_rounds,
                record_root=self._initial_stage_planning_record_root(
                    stage=runtime.pipeline_stage,
                    rollback=rollback,
                ),
                worker_prompt_contexts=worker_prompt_contexts,
                provenance=None,
                provider=provider,
                templates_dir=self.templates_dir,
                timeout=timeout,
                full_permissions=full_permissions,
            )

        return (factory() if attachment is not None else None), factory

    def _managed_initial_stages(self) -> tuple[str, ...]:
        """Return stages that belong to this managed initial workflow."""
        if self.hitl_autoresearch:
            return ("resource_finder", RULE_MAKER_STAGE, "experiment_runner")
        if self.baseline_construction:
            return (RULE_MAKER_STAGE,)
        return ("resource_finder", "experiment_runner")

    def _create_hitl_runtime(self, pipeline_stage: str) -> HitlRuntime:
        self._restore_task_context()
        whiteboard_mode: Dict[str, bool] = {}
        if self.hitl_autoresearch:
            whiteboard_mode["use_hitl_autoresearch_whiteboard"] = True
        if self.hitl_manager is None:
            return HitlRuntime(
                self.work_dir,
                pipeline_stage,
                hitl_mode=self.hitl_mode,
                restore_task_context=self._restore_task_context,
                **whiteboard_mode,
            )
        return HitlRuntime(
            self.work_dir,
            pipeline_stage,
            manager=self.hitl_manager,
            channel=self.hitl_channel,
            config=self.hitl_manager_config,
            hitl_mode=self.hitl_mode,
            restore_task_context=self._restore_task_context,
            **whiteboard_mode,
        )

    def _initial_stage_request(self, stage: str) -> Optional[Dict[str, Any]]:
        """Find replayable work belonging to this incomplete initial stage."""
        if not self.managed_initial_run or self.state.is_stage_completed(stage):
            return None
        state = HitlRuntimeState(self.work_dir)
        pending = state.pending_worker_command()
        if not pending or pending.get("pipeline_stage") != stage:
            return None
        started_at = self.state.state["stages"].get(stage, {}).get("started_at")
        if started_at and pending.get("created_at") and pending["created_at"] < started_at:
            return None  # A prior invocation's approval is not this stage's work.
        provenance = pending.get("provenance") or {}
        if provenance:
            raise RuntimeError(
                "Initial recovery found a request belonging to an AutoResearch attempt."
            )
        response = pending.get("response") or {}
        if not pending.get("request_key"):
            raise RuntimeError("Initial worker request has no request key.")
        if pending.get("status") == "resolved" and (
            response.get("final") or _is_saved_initial_stage_approval(pending)
        ):
            if pending.get("kind") != "phase_finish" or not (
                response.get("status") == "approved" or response.get("rule_maker_repair_requested")
            ) or (
                stage in {"resource_finder", RULE_MAKER_STAGE}
                and not _is_saved_initial_stage_approval(pending)
            ):
                raise RuntimeError("Initial recovery found an invalid final stage response.")
            if (
                self.hitl_autoresearch
                and stage == "experiment_runner"
                and not response.get("rule_maker_repair_requested")
            ):
                score = response.get("scorer_result") or {}
                if not isinstance(score.get("results"), dict) or not score.get("scored_checkpoint_sha"):
                    raise RuntimeError("Initial approval has no durable scored checkpoint/result.")
            return pending
        continuation = state.worker_continuation() or {}
        if _is_saved_plan_to_execution_handoff(
            pending,
            continuation,
            pipeline_stage=stage,
            actor=stage,
        ):
            return pending
        if not worker_command_requires_resume(pending):
            return None
        if (
            continuation.get("pipeline_stage") != stage
            or continuation.get("actor") != stage
            or continuation.get("provenance")
            or continuation.get("hitl_stage") not in {"plan", "execution", "review"}
            or not continuation.get("prompt_block")
            or pending.get("kind") not in {"phase_finish", "raised_idea"}
        ):
            raise RuntimeError("Initial worker request has no matching stage continuation.")
        return pending

    def _initial_stage_planning_meeting_requires_resume(
        self,
        *,
        stage: str,
        boundary: Dict[str, Any],
    ) -> bool:
        """Recognize one meeting owned by this exact initial-stage rollback."""

        runtime_state = HitlRuntimeState(self.work_dir)
        attachment = runtime_state.stage_planning_discussion_attachment()
        if attachment is None:
            return False
        expected_owner = {
            "kind": "initial_stage",
            "pipeline_stage": stage,
            "rollback_ref": str(boundary.get("hitl_snapshot_ref", "")).strip(),
        }
        if attachment.get("owner") != expected_owner:
            return False
        session = runtime_state.stage_planning_discussion_snapshot(
            owner=expected_owner
        )
        phase = str(session.get("phase", "")).strip()
        pending = runtime_state.pending_worker_command()
        continuation = runtime_state.worker_continuation()
        stage_started_at = (
            self.state.state.get("stages", {}).get(stage, {}).get("started_at")
        )

        def workspace_matches(
            fingerprint: Any,
            scope: Any,
        ) -> bool:
            try:
                return bool(
                    str(fingerprint or "").strip()
                    == HitlWorkspaceWriteGuard.public_fingerprint(
                        self.work_dir,
                        scope=scope,
                    )
                )
            except (OSError, RuntimeError, ValueError):
                return False

        if phase in {"initial", "opening", "response", "decision"}:
            if not _terminal_worker_request_precedes(
                pending,
                boundary_started_at=stage_started_at,
            ):
                return False
            return workspace_matches(
                session.get("workspace_fingerprint"),
                session.get("workspace_fingerprint_scope"),
            )
        if phase == "reopen_pending":
            try:
                recovery = runtime_state.bind_stage_planning_discussion(
                    owner=expected_owner
                ).reopen_recovery_snapshot()
            except HitlRuntimeStateError:
                return False
            handoff = recovery.get("handoff")
            return bool(
                isinstance(handoff, dict)
                and workspace_matches(
                    handoff.get("workspace_fingerprint"),
                    handoff.get("workspace_fingerprint_scope"),
                )
            )
        if phase != "final_writing":
            return False
        if _is_saved_plan_to_execution_handoff(
            pending,
            continuation,
            pipeline_stage=stage,
            actor=stage,
        ):
            return True
        if continuation is not None:
            return bool(
                isinstance(continuation, dict)
                and continuation.get("pipeline_stage") == stage
                and continuation.get("hitl_stage") == "plan"
                and continuation.get("actor") == stage
                and not dict(continuation.get("provenance") or {})
                and bool(str(continuation.get("prompt_block", "")).strip())
                and _terminal_worker_request_precedes(
                    pending,
                    boundary_started_at=continuation.get("started_at"),
                )
            )
        if not _terminal_worker_request_precedes(
            pending,
            boundary_started_at=stage_started_at,
        ):
            return False
        return workspace_matches(
            session.get("workspace_fingerprint"),
            session.get("workspace_fingerprint_scope"),
        )

    def prepare_initial_resume(self) -> bool:
        """Recover before new work; return whether reviewed inputs must be preserved."""
        if not self.managed_initial_run:
            return False
        self._resume_initial_rollback()
        self._complete_rollback_artifact_capture("experiment_runner")
        self._complete_rollback_artifact_capture("initial_stage")
        stages = self._managed_initial_stages()
        if self.hitl_autoresearch:
            repair = self._reconcile_initial_rule_maker_repair_handoff()
            if repair is not None:
                completed_at = str(
                    self.state.state["stages"].get(RULE_MAKER_STAGE, {}).get("completed_at") or ""
                )
                if (
                    repair.get("status") == "ready"
                    and self.state.is_stage_completed(RULE_MAKER_STAGE)
                    and completed_at
                    and completed_at >= str(repair.get("prepared_at") or "~")
                ):
                    self.state.clear_runtime_recovery(RULE_MAKER_STAGE)
                else:
                    self._prepare_initial_rule_maker_repair()
        boundary = self.state.get_runtime_recovery("initial_stage")
        experiment = (
            self.state.get_runtime_recovery("experiment_runner")
            if self.hitl_autoresearch
            else None
        )
        if boundary:
            stage = str(boundary.get("stage", ""))
            if stage not in stages:
                raise RuntimeError("Unknown initial stage rollback boundary.")
            if self.state.is_stage_completed(stage):
                self._discard_initial_boundary(boundary)
            elif self._initial_stage_request(stage):
                HitlStageRollback.from_descriptor(self.work_dir, boundary)
                if self.hitl_autoresearch and stage == "experiment_runner":
                    verify_sealed_scoring_manifest(sealed_dir_for(self.work_dir))
                return True
            elif self._initial_stage_planning_meeting_requires_resume(
                stage=stage,
                boundary=boundary,
            ):
                HitlStageRollback.from_descriptor(self.work_dir, boundary)
                if self.hitl_autoresearch and stage == "experiment_runner":
                    verify_sealed_scoring_manifest(sealed_dir_for(self.work_dir))
                return True
            elif stage != "experiment_runner" or not experiment:
                rollback = HitlStageRollback.from_descriptor(self.work_dir, boundary)
                runtime = self._create_hitl_runtime(stage)
                try:
                    rollback.restore(
                        runtime,
                        "Recovering interrupted initial stage.",
                        cleanup_label="restored",
                        post_restore_cleanup=self._initial_scoring_cleanup_record(),
                        cleanup_after_restore=self._retire_initial_scoring_resources,
                    )
                finally:
                    runtime.clear_idea_tool_context()
                self.state = PipelineState(self.work_dir)
        if experiment:
            if self.state.is_stage_completed("experiment_runner"):
                return True
            if self._initial_stage_request("experiment_runner"):
                verify_sealed_scoring_manifest(sealed_dir_for(self.work_dir))
                return True
            self._recover_experiment_runner_from_runtime_checkpoint()
        for stage in stages:
            if self._initial_stage_request(stage):
                return True
        runtime_state = HitlRuntimeState(self.work_dir)
        meeting = runtime_state.stage_planning_discussion_attachment()
        if (
            isinstance(meeting, dict)
            and (meeting.get("owner") or {}).get("kind") == "initial_stage"
        ):
            owner = meeting["owner"]
            recovery = self.state.get_runtime_recovery("initial_stage") or {}
            if (
                recovery.get("stage") != owner.get("pipeline_stage")
                or recovery.get("hitl_snapshot_ref") != owner.get("rollback_ref")
            ):
                raise RuntimeError(
                    "Cannot recover collaborative planning: its initial-stage "
                    "rollback boundary is missing."
                )
        continuation = runtime_state.worker_continuation() or {}
        stage = str(continuation.get("pipeline_stage", ""))
        if (
            stage in stages
            and self.state.get_stage_status(stage) == "in_progress"
            and not self.state.get_runtime_recovery("initial_stage")
            and not self.state.get_runtime_recovery("experiment_runner")
            and str(continuation.get("started_at") or "")
            >= str(self.state.state["stages"][stage].get("started_at") or "~")
        ):
            raise RuntimeError("Cannot recover interrupted initial work: its rollback boundary is missing.")
        return self.state.is_stage_completed("experiment_runner")

    def _discard_initial_boundary(self, boundary: Dict[str, Any]) -> None:
        # A completed stage can survive a crash after its snapshot was discarded.
        ref = str(boundary.get("hitl_snapshot_ref", ""))
        if not ref.startswith("refs/neurico/hitl-rollback/"):
            raise RuntimeError("Invalid initial-stage snapshot reference.")
        stage = str(boundary.get("stage", "")).strip()
        if stage:
            HitlRuntimeState(self.work_dir).clear_stage_planning_discussion(
                owner={
                    "kind": "initial_stage",
                    "pipeline_stage": stage,
                    "rollback_ref": ref,
                }
            )
        HitlGitStateStore(self.work_dir).discard(ref)
        artifact_snapshot_id = str(boundary.get("artifact_snapshot_id", "")).strip()
        if artifact_snapshot_id:
            discard_hitl_artifact_snapshot(self.work_dir, artifact_snapshot_id)
        self.state.clear_runtime_recovery("initial_stage")

    def restore_stopped_initial_run(self) -> Optional[Dict[str, str]]:
        """Restore an explicitly stopped managed run to its active stage boundary."""
        if not self.managed_initial_run:
            return None
        restored = self._resume_initial_rollback()
        if restored is not None:
            boundary = restored["boundary"]
            return {
                "stage": str(boundary.get("stage", "")),
                "checkpoint_sha": str(boundary["checkpoint_sha"]),
            }
        self._complete_rollback_artifact_capture("experiment_runner")
        self._complete_rollback_artifact_capture("initial_stage")
        boundary = self.state.get_runtime_recovery("initial_stage")
        if not boundary:
            return None
        stage = str(boundary.get("stage", ""))
        if stage not in self._managed_initial_stages():
            raise RuntimeError("Unknown initial stage rollback boundary.")
        if self.state.is_stage_completed(stage):
            self._discard_initial_boundary(boundary)
            return {"stage": stage, "checkpoint_sha": str(boundary.get("checkpoint_sha", ""))}
        rollback = HitlStageRollback.from_descriptor(self.work_dir, boundary)
        runtime = self._create_hitl_runtime(stage)
        try:
            rollback.restore(
                runtime,
                "The managed research run was stopped and runtime is restoring its stage boundary.",
                cleanup_label="stopped",
                post_restore_cleanup=self._initial_scoring_cleanup_record(),
                cleanup_after_restore=self._retire_initial_scoring_resources,
            )
        finally:
            runtime.clear_idea_tool_context()
        self.state = PipelineState(self.work_dir)
        return {"stage": stage, "checkpoint_sha": rollback.checkpoint_sha}

    def _stage_rollback(
        self, stage: str, message: str, *, repair: bool = False
    ) -> HitlStageRollback:
        self._resume_initial_rollback()
        if self.managed_initial_run:
            self._complete_rollback_artifact_capture("experiment_runner")
            existing = self._complete_rollback_artifact_capture("initial_stage")
            if existing:
                if existing.get("stage") != stage:
                    raise RuntimeError("Another initial stage still owns the rollback boundary.")
                return HitlStageRollback.from_descriptor(self.work_dir, existing)
            if self._initial_stage_request(stage):
                experiment = (
                    self.state.get_runtime_recovery("experiment_runner")
                    if self.hitl_autoresearch
                    else None
                )
                if stage == "experiment_runner" and experiment:
                    return HitlStageRollback.from_descriptor(
                        self.work_dir,
                        {
                            **experiment,
                            "hitl_snapshot_paths": list(HitlGitStateStore.rollback_paths()),
                        },
                    )
                raise RuntimeError(
                    "Cannot resume initial worker: its original rollback boundary is missing."
                )
            state = HitlRuntimeState(self.work_dir)
            previous = state.pending_worker_command() or {}
            if previous.get("pipeline_stage") == stage and previous.get("status") == "resolved":
                # A deliberately reopened stage must not inherit its old final
                # response through the shared command's idempotent retry path.
                state.clear_completed_worker_command(str(previous["request_key"]))
        capture_artifacts = (
            self.hitl_autoresearch
            and stage == "experiment_runner"
            and hitl_artifact_contract_path(self.work_dir).is_file()
        )
        rollback = HitlStageRollback.capture(
            self.work_dir,
            message,
            include_rule_maker_repair_state=repair,
            capture_artifacts=capture_artifacts,
            defer_artifact_capture=True,
        )
        if self.managed_initial_run:
            self._register_rollback_boundary(
                "initial_stage",
                rollback,
                {"stage": stage, **rollback.descriptor()},
            )
        return rollback

    def _register_rollback_boundary(
        self,
        owner: str,
        rollback: HitlStageRollback,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Persist rollback ownership before copying any private artifacts."""
        if not rollback.artifact_snapshot_id:
            try:
                self.state.set_runtime_recovery(owner, payload)
            except Exception:
                self.state = PipelineState(self.work_dir)
                rollback.discard(cleanup_label="unregistered")
                raise
            return dict(payload)

        capturing = {**payload, "artifact_capture_status": "capturing"}
        try:
            self.state.set_runtime_recovery(owner, capturing)
        except Exception:
            self.state = PipelineState(self.work_dir)
            rollback.discard(cleanup_label="unregistered")
            raise

        rollback.capture_artifacts()
        prepared = {**capturing, "artifact_capture_status": "prepared"}
        try:
            self.state.set_runtime_recovery(owner, prepared)
        except Exception:
            # Preserve the last durable `capturing` record so this object can
            # retry through the same recovery path without becoming invisible.
            self.state = PipelineState(self.work_dir)
            raise
        return dict(prepared)

    def _complete_rollback_artifact_capture(self, owner: str) -> Optional[Dict[str, Any]]:
        """Complete a registered rollback capture before using its boundary."""
        record = self.state.get_runtime_recovery(owner)
        if record is None:
            return None
        status = str(record.get("artifact_capture_status", "")).strip()
        if not status:
            # Records written before the capture lifecycle was introduced are
            # already complete and retain their established interpretation.
            return dict(record)
        if status == "prepared":
            return dict(record)
        artifact_snapshot_id = str(record.get("artifact_snapshot_id", "")).strip()
        if status != "capturing" or not artifact_snapshot_id:
            raise RuntimeError(f"{owner} has an invalid rollback artifact capture state.")

        rollback = HitlStageRollback.from_capture_descriptor(self.work_dir, record)
        rollback.capture_artifacts()
        prepared = {**record, "artifact_capture_status": "prepared"}
        try:
            self.state.set_runtime_recovery(owner, prepared)
        except Exception:
            self.state = PipelineState(self.work_dir)
            raise
        return dict(prepared)

    def _discard_stage_rollback(self, rollback: HitlStageRollback, *, cleanup_label: str) -> None:
        if self.managed_initial_run:
            boundary = self.state.get_runtime_recovery("initial_stage")
            experiment = self.state.get_runtime_recovery("experiment_runner") or {}
            if experiment.get("hitl_snapshot_ref") == rollback.hitl_snapshot.ref:
                self.state.clear_runtime_recovery("initial_stage")
                return  # The outer experiment boundary still owns this snapshot.
            if boundary:
                try:
                    self._discard_initial_boundary(boundary)
                except Exception as cleanup_error:
                    print(
                        f"⚠️  Could not clean {cleanup_label} HITL rollback boundary: "
                        f"{cleanup_error}"
                    )
                return
        rollback.discard(cleanup_label=cleanup_label)

    def _clear_completed_stage_planning_meeting(
        self,
        *,
        stage: str,
        rollback: HitlStageRollback,
    ) -> None:
        """Retire only the meeting owned by this completed stage boundary."""

        runtime_state = HitlRuntimeState(self.work_dir)
        if runtime_state.stage_planning_discussion_attachment() is None:
            return
        runtime_state.clear_stage_planning_discussion(
            owner={
                "kind": "initial_stage",
                "pipeline_stage": stage,
                "rollback_ref": rollback.hitl_snapshot.ref,
            }
        )

    def _restore_stage_rollback(
        self, rollback: HitlStageRollback, runtime: HitlRuntime, reason: str
    ) -> None:
        if self.hitl_autoresearch:
            experiment = self.state.get_runtime_recovery("experiment_runner") or {}
            if experiment.get("hitl_snapshot_ref") == rollback.hitl_snapshot.ref:
                runtime.abandon_pending_worker_request_for_rollback(reason)
                runtime.clear_idea_tool_context()
                self._recover_experiment_runner_from_runtime_checkpoint()
                runtime.reload_manager_after_state_restore()
                runtime.clear_idea_tool_context()
                return
        post_restore_cleanup = None
        cleanup_after_restore = None
        if self.hitl_autoresearch or self.baseline_construction:
            # Both scoring-capable initial workflows can own asynchronous
            # scorer state. Quiesce it and register its runtime-owned resources
            # for disposal only after the complete rollback succeeds.
            runtime.abandon_pending_worker_request_for_rollback(reason)
            runtime.clear_idea_tool_context()
            post_restore_cleanup = self._initial_scoring_cleanup_record()
            cleanup_after_restore = self._retire_initial_scoring_resources
        if post_restore_cleanup is None:
            rollback.restore(runtime, reason, cleanup_label="restored")
        else:
            rollback.restore(
                runtime,
                reason,
                cleanup_label="restored",
                post_restore_cleanup=post_restore_cleanup,
                cleanup_after_restore=cleanup_after_restore,
            )
        if self.managed_initial_run:
            self.state = PipelineState(self.work_dir)

    def _resume_initial_worker(
        self,
        runtime: HitlRuntime,
        launch_worker: Callable[..., Dict[str, Any]],
        worker_prompt_contexts: Dict[str, str],
        validator: Any,
        *,
        scoring_handler: Any = None,
        scoring_repair_cleanup: Optional[Callable[[], None]] = None,
        baseline_construction: bool = False,
        baseline_candidate_manifest: Optional[Dict[str, Any]] = None,
        plan_finish_validator: Any = None,
        planning_meeting: Optional[StagePlanningMeetingHandle] = None,
    ) -> Optional[tuple[Dict[str, Any], Dict[str, Any]]]:
        if not self.managed_initial_run:
            return None
        pending = self._initial_stage_request(runtime.pipeline_stage)
        if pending is None:
            return None
        tool_options = {
            "requires_human_approval": getattr(
                runtime, "requires_human_plan_approval", True
            ),
            "plan_finish_validator": plan_finish_validator,
            "phase_finish_validator": validator,
            "allow_scoring_approval": scoring_handler is not None,
            "scoring_handler": scoring_handler,
            "scoring_repair_cleanup": scoring_repair_cleanup,
            "baseline_construction": baseline_construction,
            "baseline_candidate_manifest": baseline_candidate_manifest,
        }
        if (
            planning_meeting is not None
            and planning_meeting.state_binding.snapshot().get("phase")
            == "reopen_pending"
        ):
            planning_meeting.run_or_resume(**tool_options)
            return None
        if pending.get("status") == "resolved" and (
            (pending.get("response") or {}).get("final")
            or _is_saved_initial_stage_approval(pending)
        ):
            if runtime.pipeline_stage in {"resource_finder", RULE_MAKER_STAGE} or (
                runtime.pipeline_stage == "experiment_runner"
                and not self.hitl_autoresearch
            ):
                if baseline_construction:
                    scorer_result = (pending.get("response") or {}).get("scorer_result")
                    if not isinstance(scorer_result, dict) or not isinstance(
                        scorer_result.get("results"), dict
                    ):
                        raise HitlValidationError(
                            "Recovered baseline approval has no durable scoring result."
                        )
                else:
                    reviewed_scope = pending.get("workspace_fingerprint_scope")
                    if reviewed_scope is None:
                        _require_reviewed_workspace_unchanged(
                            self.work_dir, str(pending.get("workspace_fingerprint", ""))
                        )
                    else:
                        _require_reviewed_workspace_unchanged(
                            self.work_dir,
                            str(pending.get("workspace_fingerprint", "")),
                            reviewed_scope,
                        )
                    if validator is not None:
                        validation = validator()
                        if not validation.get("valid"):
                            raise HitlValidationError(
                                f"Recovered {runtime.pipeline_stage} approval failed artifact validation: "
                                f"{validation.get('issues', [])}"
                            )
            HitlRuntimeState(self.work_dir).clear_worker_continuation()
            return {"success": True, "resumed": True}, {"approved": True}
        from core.hitl import _load_hitl_template

        continuation = runtime.worker_continuation()
        if continuation["hitl_stage"] == "plan" and planning_meeting is not None:
            planning_meeting.prepare_owner_tools(**tool_options)
        else:
            runtime.prepare_idea_tool_context(
                hitl_stage=continuation["hitl_stage"],
                actor=runtime.pipeline_stage,
                worker_prompt_contexts=worker_prompt_contexts,
                **tool_options,
            )
        approved_plan_handoff = _is_saved_plan_to_execution_handoff(
            pending,
            continuation,
            pipeline_stage=runtime.pipeline_stage,
            actor=runtime.pipeline_stage,
        )
        return run_worker_with_replacements(
            runtime=runtime,
            launch_worker=launch_worker,
            prompt=(
                str(continuation["prompt_block"])
                if approved_plan_handoff
                else _load_hitl_template("worker_resume_pending_request.txt")
            ),
            log_prefix=f"hitl/{runtime.pipeline_stage}_resume",
            phase="stage",
            worker_name=runtime.pipeline_stage,
            record_continuation=False,
        )

    def _completed_initial_stage(self, stage: str) -> Optional[Dict[str, Any]]:
        if not self.managed_initial_run or not self.state.is_stage_completed(stage):
            return None
        result = dict(self.state.state["stages"][stage].get("outputs") or {})
        result.update(success=True, hitl=True, phase="complete")
        if stage == "experiment_runner" and self.hitl_autoresearch:
            scorer = dict(self.state.state["stages"].get(SCORER_STAGE, {}).get("outputs") or {})
            if not isinstance(scorer.get("results"), dict) or not scorer.get(
                "scored_checkpoint_sha"
            ):
                raise RuntimeError(
                    "Completed initial experiment has no durable scored checkpoint/result."
                )
            restore_hitl_checkpoint_with_artifacts(
                self.work_dir,
                checkpoint_sha=scorer["scored_checkpoint_sha"],
                artifact_snapshot_id=self._pending_artifact_snapshot_id(required=True),
            )
            result["scorer"] = scorer
        return result

    def _pending_artifact_snapshot_id(
        self,
        *,
        required: bool = False,
    ) -> Optional[str]:
        pending = HitlRuntimeState(self.work_dir).pending_worker_command() or {}
        isolated = pending.get("isolated_scoring")
        snapshot_id = (
            str(isolated.get("artifact_snapshot_id", "")).strip() or None
            if isinstance(isolated, dict)
            else None
        )
        if (
            required
            and snapshot_id is None
            and hitl_artifact_contract_path(self.work_dir).is_file()
        ):
            raise RuntimeError(
                "Persisted initial scoring handoff has no artifact snapshot."
            )
        return snapshot_id

    def _run_hitl_stage_until_complete(
        self,
        *,
        stage_name: str,
        run_stage: Callable[[], Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Relaunch a HITL stage only after its runtime rollback completed."""
        from core.hitl_run_control import hitl_run_stop_requested

        if self.managed_initial_run and not (
            stage_name == RULE_MAKER_STAGE
            and self.hitl_autoresearch
            and self._initial_rule_maker_repair_recovery()
        ):
            completed = self._completed_initial_stage(stage_name)
            if completed is not None:
                return completed
        restart_count = 0
        while True:
            result = run_stage()
            if hitl_run_stop_requested():
                raise HitlRunStopRequested("HITL run stop requested.")
            if (
                result.get("success")
                or result.get("hitl_terminal_failure")
                or not result.get("hitl_rollback_completed")
            ):
                return result
            restart_count += 1
            print(
                f"↻ HITL {stage_name} rollback completed; "
                f"relaunching from its clean stage boundary (restart {restart_count})."
            )

    def run_pipeline(
        self,
        idea: Dict[str, Any],
        provider: str = "claude",
        pause_after_resources: bool = False,
        skip_resource_finder: bool = False,
        resource_finder_timeout: Optional[int] = 2700,  # 45 min
        experiment_runner_timeout: Optional[int] = 10800,  # 3 hours
        full_permissions: bool = True,
        use_scribe: bool = False,
        scoring_enabled: bool = False,
        benchmark_mode: bool = False,
        rule_maker_timeout: Optional[int] = 1800,  # 30 min
        scorer_timeout: Optional[int] = 600,  # 10 min
        bootstrap_mode: bool = False,
        manifest_trimmer_timeout: int = 300,  # 5 min
        hitl_enabled: bool = False,
    ) -> Dict[str, Any]:
        """
        Execute complete research pipeline.

        Args:
            idea: Full idea specification
            provider: AI provider (claude, codex, agy)
            pause_after_resources: If True, pause for human review after resource finding
            skip_resource_finder: If True, skip resource finding stage (resources already gathered)
            resource_finder_timeout: Timeout for resource finder in seconds
            experiment_runner_timeout: Timeout for experiment runner in seconds
            full_permissions: Allow full permissions to agents
            use_scribe: If True, use scribe for notebook integration (default: False, raw CLI)
            scoring_enabled: If True, run in rule_maker (scored) mode. Adds two stages
                             (rule_maker between resource_finder and experiment_runner,
                             scorer after experiment_runner) and seals scoring/ inputs
                             from the runner. Default False = legacy two-stage flow.
            benchmark_mode: If True, the scored workspace artifact is the output;
                             do not require the research-only REPORT.md deliverable.
            rule_maker_timeout: Timeout for rule_maker stage in seconds (scoring mode only)
            scorer_timeout: Timeout for scorer stage in seconds (scoring mode only)
            bootstrap_mode: If True, design scoring for an existing workspace whose
                             experiment_runner has already produced its outputs. Skips
                             resource_finder, forward rule_maker, and experiment_runner.
                             Inserts the workspace_manifest two-pass curation and the
                             bootstrap rule_maker, then runs the scorer. Implies
                             scoring_enabled=True.
            manifest_trimmer_timeout: Timeout for the manifest_trimmer agent per call
                             (bootstrap mode only).
            hitl_enabled: If True, run supported worker stages through the
                             plan-centered HITL workflow.

        Returns:
            Dictionary with pipeline execution results
        """
        if bootstrap_mode:
            return self._run_bootstrap_pipeline(
                idea=idea,
                provider=provider,
                full_permissions=full_permissions,
                manifest_trimmer_timeout=manifest_trimmer_timeout,
                rule_maker_timeout=rule_maker_timeout,
                scorer_timeout=scorer_timeout,
            )

        if hitl_enabled:
            self._bind_task_context(idea)
        if self.managed_initial_run and hitl_enabled:
            self.prepare_initial_resume()
            self._restore_task_context()

        print()
        print("=" * 80)
        if scoring_enabled:
            print("MULTI-AGENT RESEARCH PIPELINE  (SCORING MODE)")
        else:
            print("MULTI-AGENT RESEARCH PIPELINE")
        print("=" * 80)
        print(f"Work directory: {self.work_dir}")
        print(f"Provider: {provider}")
        print(f"Use scribe (notebooks): {use_scribe}")
        print(f"Pause after resources: {pause_after_resources}")
        print(f"Skip resource finder: {skip_resource_finder}")
        print(f"HITL enabled: {hitl_enabled}")
        if scoring_enabled:
            print("Scoring enabled: True (rule_maker + scorer stages)")
        print("=" * 80)
        print()

        results = {"success": False, "stages": {}, "work_dir": str(self.work_dir)}
        if scoring_enabled:
            results["mode"] = "scored"
        experiment_recovery_armed = False

        try:
            # STAGE 1: Resource Finder
            if not skip_resource_finder:
                if hitl_enabled:
                    results["stages"]["resource_finder"] = self._run_hitl_stage_until_complete(
                        stage_name="resource_finder",
                        run_stage=lambda: self._run_resource_finder_hitl(
                            idea=idea,
                            provider=provider,
                            timeout=resource_finder_timeout,
                            full_permissions=full_permissions,
                        ),
                    )
                else:
                    results["stages"]["resource_finder"] = self._run_resource_finder(
                        idea=idea,
                        provider=provider,
                        timeout=resource_finder_timeout,
                        full_permissions=full_permissions,
                        scoring_enabled=scoring_enabled,
                    )

                if not results["stages"]["resource_finder"]["success"]:
                    print()
                    print("⚠️  Resource finder stage failed!")
                    print("   You can:")
                    print("   1. Review logs and fix issues")
                    print(
                        "   2. Re-run with --skip-resource-finder if resources are already gathered"
                    )
                    print("   3. Manually add resources to workspace and continue")
                    return results
            else:
                print("⏭️  Skipping resource finder stage (resources assumed to be ready)")
                completed = self._completed_initial_stage("resource_finder")
                if completed is not None:
                    results["stages"]["resource_finder"] = completed
                else:
                    self.state.complete_stage(
                        "resource_finder", success=True, outputs={"skipped": True}
                    )
                    results["stages"]["resource_finder"] = {"success": True, "skipped": True}

            # STAGE 2: Human Review (Optional)
            if pause_after_resources:
                results["stages"]["human_review"] = self._wait_for_human_approval()

                if not results["stages"]["human_review"]["approved"]:
                    print()
                    print("🛑 Pipeline paused. Human did not approve continuation.")
                    return results

            # STAGE 2.5 (scoring mode only): Rule Maker
            # Writes scoring/interface.md, scoring/eval.py, scoring/targets.json,
            # scoring/rule_maker_log.md before the runner sees the workspace.
            pending_repair: Optional[Dict[str, Any]] = None
            if scoring_enabled:
                if hitl_enabled:
                    self._reconcile_initial_rule_maker_repair_handoff()
                    pending_repair = self._initial_rule_maker_repair_recovery()
                    repair_feedback = (
                        self._prepare_initial_rule_maker_repair()
                        if pending_repair is not None
                        else ""
                    )
                    results["stages"][RULE_MAKER_STAGE] = self._run_hitl_stage_until_complete(
                        stage_name=RULE_MAKER_STAGE,
                        run_stage=lambda: self._run_rule_maker_hitl(
                            idea=idea,
                            provider=provider,
                            timeout=rule_maker_timeout,
                            full_permissions=full_permissions,
                            initial_scoring_repair_feedback=repair_feedback,
                        ),
                    )
                else:
                    results["stages"][RULE_MAKER_STAGE] = self._run_rule_maker(
                        idea=idea,
                        provider=provider,
                        timeout=rule_maker_timeout,
                        full_permissions=full_permissions,
                    )
                if not results["stages"][RULE_MAKER_STAGE]["success"]:
                    print()
                    print("⚠️  Rule maker stage failed -- aborting.")
                    return results
                if hitl_enabled and pending_repair is not None:
                    self.state.clear_runtime_recovery(RULE_MAKER_STAGE)

            # STAGE 3: Experiment Runner
            # In scoring mode, seal eval.py / targets.json / rule_maker_log.md
            # out of the workspace for the duration of the runner stage. Always
            # unseal in the finally block (even on runner failure) so the scorer
            # can run.
            while True:
                completed = self._completed_initial_stage("experiment_runner")
                if completed is not None:
                    results["stages"]["experiment_runner"] = completed
                    experiment_recovery_armed = bool(self.state.get_runtime_recovery("experiment_runner"))
                    break
                if scoring_enabled and hitl_enabled:
                    recovery = (
                        self.state.get_runtime_recovery("experiment_runner")
                        if self.hitl_autoresearch else None
                    ) or self._arm_experiment_runner_recovery_checkpoint()
                    results["experiment_runner_recovery"] = recovery
                    experiment_recovery_armed = True

                if scoring_enabled and self.hitl_autoresearch and sealed_dir_for(self.work_dir).exists():
                    sealed_dir = seal_scoring_files(self.work_dir, immutable=True)
                else:
                    sealed_dir = self._seal_runner_inputs() if scoring_enabled else None
                try:
                    if hitl_enabled:
                        results["stages"]["experiment_runner"] = (
                            self._run_hitl_stage_until_complete(
                                stage_name="experiment_runner",
                                run_stage=lambda: self._run_experiment_runner_hitl(
                                    idea=idea,
                                    provider=provider,
                                    timeout=experiment_runner_timeout,
                                    full_permissions=full_permissions,
                                    use_scribe=use_scribe,
                                    scoring_enabled=scoring_enabled,
                                    benchmark_mode=benchmark_mode,
                                    scorer_timeout=scorer_timeout,
                                    sealed_dir=sealed_dir,
                                ),
                            )
                        )
                    else:
                        results["stages"]["experiment_runner"] = self._run_experiment_runner(
                            idea=idea,
                            provider=provider,
                            timeout=experiment_runner_timeout,
                            full_permissions=full_permissions,
                            use_scribe=use_scribe,
                            scoring_enabled=scoring_enabled,
                            benchmark_mode=benchmark_mode,
                        )
                finally:
                    if scoring_enabled and not hitl_enabled:
                        self._unseal_runner_inputs(sealed_dir)

                experiment_result = results["stages"]["experiment_runner"]
                if not (
                    scoring_enabled
                    and hitl_enabled
                    and experiment_result.get("rule_maker_repair_requested")
                ):
                    break

                repair_feedback = str(experiment_result.get("manager_feedback", "")).strip()
                if not repair_feedback:
                    raise RuntimeError(
                        "Initial rule-maker repair returned without manager feedback."
                    )
                self._begin_initial_rule_maker_repair(repair_feedback)
                repair_feedback = self._prepare_initial_rule_maker_repair()
                experiment_recovery_armed = False
                sealed_dir = None
                results["stages"][RULE_MAKER_STAGE] = self._run_hitl_stage_until_complete(
                    stage_name=RULE_MAKER_STAGE,
                    run_stage=lambda: self._run_rule_maker_hitl(
                        idea=idea,
                        provider=provider,
                        timeout=rule_maker_timeout,
                        full_permissions=full_permissions,
                        initial_scoring_repair_feedback=repair_feedback,
                    ),
                )
                if not results["stages"][RULE_MAKER_STAGE]["success"]:
                    print()
                    print("⚠️  Rule maker repair failed -- aborting.")
                    return results
                self.state.clear_runtime_recovery(RULE_MAKER_STAGE)

            # STAGE 4 (scoring mode only): Scorer
            # Executes scoring/eval.py and captures results.json.
            if scoring_enabled and hitl_enabled:
                results["stages"][SCORER_STAGE] = results["stages"]["experiment_runner"].get(
                    "scorer",
                    {
                        "success": False,
                        "error": "HITL experiment runner did not produce a scoring result.",
                    },
                )
            elif scoring_enabled:
                results["stages"][SCORER_STAGE] = self._run_scorer(
                    timeout=scorer_timeout, idea=idea)

            runner_ok = results["stages"]["experiment_runner"]["success"]

            if scoring_enabled:
                scorer_ok = results["stages"][SCORER_STAGE]["success"]
                # In HITL, runner success is emitted only after runtime has
                # preserved score evidence and the manager has finalized its
                # review. The outer pipeline must not re-judge that decision
                # using the scorer process exit status.
                scoring_boundary_ok = (
                    runner_ok if hitl_enabled else runner_ok and scorer_ok
                )
                if scoring_boundary_ok:
                    print()
                    print("🎉 PIPELINE COMPLETED SUCCESSFULLY!")
                    self.state.mark_completed()
                    if experiment_recovery_armed:
                        self._discard_experiment_runner_hitl_recovery_state()
                        self.state.clear_runtime_recovery("experiment_runner")
                        experiment_recovery_armed = False
                    results["success"] = True
                elif runner_ok and not scorer_ok:
                    print()
                    print("⚠️  Runner finished but scorer failed -- artifact may be unmeasured.")
                else:
                    print()
                    print("⚠️  Pipeline finished with issues.")
            else:
                if runner_ok:
                    print()
                    print("🎉 PIPELINE COMPLETED SUCCESSFULLY!")
                    self.state.mark_completed()
                    results["success"] = True
                else:
                    print()
                    print("⚠️  Experiment runner stage completed with issues.")

        except HitlRunStopRequested:
            raise
        except Exception as e:
            print()
            print(f"❌ Pipeline error: {e}")
            results["error"] = str(e)
            raise

        finally:
            if experiment_recovery_armed and not results.get("success", False):
                if self.hitl_autoresearch:
                    # Shutdown and restart must select the same durable boundary,
                    # including a pending or already-scored initial candidate.
                    self.prepare_initial_resume()
                else:
                    self._recover_experiment_runner_from_runtime_checkpoint()

            # Sweep any Modal-side resources before the workspace is closed out.
            # Gated on .neurico/modal_resources.json — non-Modal runs are a
            # filesystem stat and return immediately.
            self._modal_sweep_if_used(provider)

            # Save final results
            results_file = self.work_dir / ".neurico" / "pipeline_results.json"
            atomic_write_json(results_file, results)

            print()
            print(f"📄 Pipeline results saved to: {results_file}")

        return results

    def _arm_experiment_runner_recovery_checkpoint(self) -> Dict[str, Any]:
        self._resume_initial_rollback()
        existing = self._complete_rollback_artifact_capture("experiment_runner")
        if existing is not None:
            return existing
        rollback = HitlStageRollback.capture(
            self.work_dir,
            "HITL pre-experiment recovery checkpoint",
            capture_artifacts=hitl_artifact_contract_path(self.work_dir).is_file(),
            defer_artifact_capture=True,
        )
        payload = {
            "kind": "pre_experiment_checkpoint",
            **rollback.descriptor(),
            "armed_at": utc_now(),
        }
        return self._register_rollback_boundary(
            "experiment_runner", rollback, payload
        )

    def _initial_rule_maker_repair_recovery(self) -> Optional[Dict[str, Any]]:
        """Return one validated durable initial-scoring repair handoff."""
        recovery = self.state.get_runtime_recovery(RULE_MAKER_STAGE)
        if recovery is None:
            return None
        if str(recovery.get("kind", "")).strip() != INITIAL_SCORING_REPAIR_KIND:
            raise RuntimeError("Unsupported rule_maker runtime recovery record.")
        status = str(recovery.get("status", "")).strip()
        if status not in {"requested", "ready"}:
            raise RuntimeError(
                "Initial rule-maker repair recovery has an invalid status."
            )
        if not str(recovery.get("manager_feedback", "")).strip():
            raise RuntimeError(
                "Initial rule-maker repair recovery is missing manager feedback."
            )
        return dict(recovery)

    def _begin_initial_rule_maker_repair(self, manager_feedback: str) -> Dict[str, Any]:
        """Persist the repair decision before restoring the experiment boundary."""
        feedback = str(manager_feedback).strip()
        if not feedback:
            raise RuntimeError("Initial rule-maker repair requires manager feedback.")
        existing = self._initial_rule_maker_repair_recovery()
        if existing is not None:
            if str(existing.get("manager_feedback", "")).strip() != feedback:
                raise RuntimeError(
                    "A different initial rule-maker repair is already pending."
                )
            HitlInitialScoringRepairControl(self.work_dir).request(feedback)
            return existing
        handoff = HitlInitialScoringRepairControl(self.work_dir).request(feedback)
        record = {
            "kind": INITIAL_SCORING_REPAIR_KIND,
            "status": "requested",
            "manager_feedback": feedback,
            "requested_at": handoff["requested_at"],
        }
        self.state.set_runtime_recovery(RULE_MAKER_STAGE, record)
        return dict(record)

    def _reconcile_initial_rule_maker_repair_handoff(
        self,
    ) -> Optional[Dict[str, Any]]:
        """Restore a repair record rolled back between its decision and preparation."""
        control = HitlInitialScoringRepairControl(self.work_dir)
        handoff = control.record()
        existing = self._initial_rule_maker_repair_recovery()
        if handoff is None:
            return existing

        feedback = str(handoff["manager_feedback"]).strip()
        if existing is not None:
            if str(existing.get("manager_feedback", "")).strip() != feedback:
                raise RuntimeError(
                    "Initial-scoring repair handoff conflicts with pipeline state."
                )
            if existing["status"] == "ready":
                control.clear()
            return existing

        record = {
            "kind": INITIAL_SCORING_REPAIR_KIND,
            "status": "requested",
            "manager_feedback": feedback,
            "requested_at": handoff["requested_at"],
        }
        self.state.set_runtime_recovery(RULE_MAKER_STAGE, record)
        return dict(record)

    def _prepare_initial_rule_maker_repair(self) -> str:
        """Replay the pre-experiment handoff and make rule-maker repair ready."""
        record = self._reconcile_initial_rule_maker_repair_handoff()
        if record is None:
            raise RuntimeError("No initial rule-maker repair is pending.")
        feedback = str(record["manager_feedback"]).strip()
        if record["status"] == "ready":
            HitlInitialScoringRepairControl(self.work_dir).clear()
            return feedback

        # The manager selected rule-maker repair while the initial experiment
        # recovery boundary still owned the workspace. Complete that established
        # rollback first; the separate rule-maker recovery record survives it.
        self._recover_experiment_runner_from_runtime_checkpoint()

        canonical_sealed_dir = sealed_dir_for(self.work_dir)
        if canonical_sealed_dir.exists():
            self._restore_rule_maker_inputs_for_initial_scoring_repair(
                canonical_sealed_dir
            )
        else:
            required = (
                "scoring/eval.py",
                "scoring/targets.json",
                "scoring/interface.md",
            )
            missing = [
                relative
                for relative in required
                if not (self.work_dir / relative).is_file()
            ]
            if missing:
                raise RuntimeError(
                    "Initial rule-maker repair has neither a sealed evaluator nor "
                    "complete restored evaluator artifacts: " + ", ".join(missing)
                )

        ready = {
            **record,
            "status": "ready",
            "prepared_at": utc_now(),
        }
        self.state.set_runtime_recovery(RULE_MAKER_STAGE, ready)
        HitlInitialScoringRepairControl(self.work_dir).clear()
        return feedback

    def _discard_experiment_runner_hitl_recovery_state(self) -> None:
        recovery = self.state.get_runtime_recovery("experiment_runner")
        if not recovery:
            return
        snapshot_ref = str(recovery.get("hitl_snapshot_ref", "")).strip()
        if snapshot_ref:
            HitlGitStateStore(self.work_dir).discard(snapshot_ref)
        artifact_snapshot_id = str(recovery.get("artifact_snapshot_id", "")).strip()
        if artifact_snapshot_id:
            discard_hitl_artifact_snapshot(self.work_dir, artifact_snapshot_id)

    def _recover_experiment_runner_from_runtime_checkpoint(self) -> None:
        self._resume_initial_rollback()
        recovery = self._complete_rollback_artifact_capture("experiment_runner")
        if not recovery:
            return
        self._complete_rollback_artifact_capture("initial_stage")
        initial_boundary = self.state.get_runtime_recovery("initial_stage") if self.hitl_autoresearch else None
        # Register score cleanup in the durable rollback handoff. The resources
        # remain available until both public and private restoration succeed.
        rollback = HitlStageRollback.from_descriptor(
            self.work_dir,
            {**recovery, "hitl_snapshot_paths": list(HitlGitStateStore.rollback_paths())},
        )
        post_restore_cleanup = self._initial_scoring_cleanup_record()
        canceller = getattr(self.hitl_manager, "abandon_worker_request_for_rollback", None)
        if callable(canceller):
            canceller(
                "The scored HITL experiment did not complete and runtime is restoring the pre-experiment state."
            )
        print()
        print("↩️  Recovering workspace to pre-experiment HITL checkpoint...")
        HitlRollbackControl(self.work_dir).request(
            {**recovery, **rollback.descriptor(), "stage": "experiment_runner"},
            discard_boundaries=[initial_boundary] if initial_boundary else [],
            post_restore_cleanup=post_restore_cleanup,
        )
        self._resume_initial_rollback()

    def _resume_initial_rollback(self) -> Optional[Dict[str, Any]]:
        return HitlStageRollback.restore_pending(
            self.work_dir,
            after_restore=self._reload_after_initial_rollback,
            cleanup_after_restore=self._retire_initial_scoring_resources,
        )

    def _reload_after_initial_rollback(self, record: Dict[str, Any]) -> None:
        """Reconcile restored state before the durable handoff releases its snapshots."""
        reloader = getattr(self.hitl_manager, "reload_after_runtime_restore", None)
        if callable(reloader):
            reloader()
        self.state.state = PipelineState(self.work_dir).state
        if record["boundary"].get("kind") == "pre_experiment_checkpoint":
            if self.hitl_autoresearch:
                self._reconcile_initial_rule_maker_repair_handoff()
                if record["discard_boundaries"]:
                    self.state.clear_runtime_recovery("initial_stage")
            self.state.state_file.parent.mkdir(parents=True, exist_ok=True)
            self.state.clear_runtime_recovery("experiment_runner")

    def _initial_scoring_cleanup_record(self) -> Dict[str, Any]:
        """Capture scorer resources before private rollback removes their owner."""
        pending = HitlRuntimeState(self.work_dir).pending_worker_command()
        refs: set[str] = set()
        artifact_snapshot_id = ""
        if isinstance(pending, dict):
            isolated = pending.get("isolated_scoring")
            if isinstance(isolated, dict):
                scorer_result = isolated.get("scorer_result")
                if isinstance(scorer_result, dict):
                    scoring_ref = str(scorer_result.get("scoring_ref", "")).strip()
                    if scoring_ref:
                        refs.add(scoring_ref)
                request_key = str(pending.get("request_key", "")).strip()
                if request_key:
                    refs.add(f"refs/neurico/hitl/scoring/{request_key}")
                artifact_snapshot_id = str(
                    isolated.get("artifact_snapshot_id", "")
                ).strip()
        return {
            "kind": "initial_scoring",
            "scoring_refs": sorted(refs),
            "artifact_snapshot_id": artifact_snapshot_id,
        }

    def _retire_initial_scoring_resources(self, cleanup: Dict[str, Any]) -> None:
        """Idempotently retire scorer resources after rollback succeeds."""
        discard_isolated_scoring_workspace(self.work_dir)
        for scoring_ref in cleanup["scoring_refs"]:
            delete_git_ref(self.work_dir, scoring_ref, strict=True)
        artifact_snapshot_id = str(cleanup["artifact_snapshot_id"]).strip()
        if artifact_snapshot_id:
            discard_hitl_artifact_snapshot(self.work_dir, artifact_snapshot_id)

    # Provider → top-level skills directory inside the workspace. runner.py
    # copies templates/skills/* to every provider's directory so skills work
    # regardless of which CLI the agent invokes — but the orchestrator's
    # cleanup must not assume any one of them is populated.
    _PROVIDER_SKILL_DIRS = PROVIDER_WORKSPACE_ROOTS

    def _modal_sweep_if_used(self, provider: str) -> None:
        """
        Tear down any per-experiment Modal environment registered by the run.

        The modal-training / modal-vllm skills' lifecycle.register() writes
        .neurico/modal_resources.json on first use. If the file is absent,
        this method is a no-op (~50µs). If present, it picks the right
        sweep script for the workspace: a vllm sweep when the sentinel
        records a vllm deployment (endpoint_captured flag or any apps),
        otherwise the modal-training sweep. The vllm sweep additionally
        redacts the live endpoint JSON to artifacts/ before teardown, which
        the training sweep never does — using the wrong one on a vllm-only
        workspace leaks live proxy-auth tokens into the artifact dir.

        Skills are copied into per-provider directories (.claude/.codex/
        .agents); we try the running provider's directory first and fall
        back across the others so cleanup works on any provider. If the
        chosen skill's sweep is missing under any directory, fall back to
        the training sweep so at least the env gets destroyed.
        """
        sentinel_path = self.work_dir / ".neurico" / "modal_resources.json"
        if not sentinel_path.exists():
            return

        try:
            sentinel_data = json.loads(sentinel_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            sentinel_data = {}

        # vllm marker: either the redacted-endpoint flag has been set, or the
        # sentinel claims a deployed app (vllm deploys always register one;
        # modal-training never does).
        uses_vllm = bool(sentinel_data.get("endpoint_captured") or sentinel_data.get("apps"))
        primary_skill = "modal-vllm" if uses_vllm else "modal-training"
        fallback_skill = "modal-training"

        preferred = self._PROVIDER_SKILL_DIRS.get(
            provider, next(iter(self._PROVIDER_SKILL_DIRS.values()))
        )
        search_order = [preferred] + [
            d for d in self._PROVIDER_SKILL_DIRS.values() if d != preferred
        ]

        def _find_sweep(skill: str):
            for skill_root in search_order:
                cand = self.work_dir / skill_root / "skills" / skill / "scripts" / "modal_sweep.py"
                if cand.exists():
                    return cand
            return None

        sweep_script = _find_sweep(primary_skill)
        if sweep_script is None and primary_skill != fallback_skill:
            sweep_script = _find_sweep(fallback_skill)
        if sweep_script is None:
            print()
            print(
                f"⚠️  Modal sentinel present at {sentinel_path} but no sweep "
                f"script found under any of "
                f"{list(self._PROVIDER_SKILL_DIRS.values())} for "
                f"{primary_skill}/{fallback_skill}; clean up manually "
                f"with `modal environment list`."
            )
            return

        print()
        print(
            f"🧹 Modal sweep ({sweep_script.parent.parent.name}): "
            f"tearing down per-experiment environment"
        )
        try:
            subprocess.run(
                [sys.executable, str(sweep_script), "--workspace", str(self.work_dir)],
                timeout=180,
                check=False,
            )
        except Exception as exc:
            # Never raise from finally — the workspace still needs its results
            # file written. The sweep script's own error output is enough.
            print(f"⚠️  Modal sweep encountered an error: {exc}")

    def _run_resource_finder(
        self, idea: Dict[str, Any], provider: str, timeout: int, full_permissions: bool,
        scoring_enabled: bool = False
    ) -> Dict[str, Any]:
        """Run resource finder stage."""
        print()
        print("─" * 80)
        print("STAGE 1: RESOURCE FINDER")
        print("─" * 80)
        print()

        self.state.start_stage(
            "resource_finder",
            expected_outputs=["literature_review.md", "resources.md"],
            next_steps=["Review the literature and resource catalog before running experiments."],
        )

        try:
            result = run_resource_finder(
                idea=idea,
                work_dir=self.work_dir,
                provider=provider,
                templates_dir=self.templates_dir,
                timeout=timeout,
                full_permissions=full_permissions,
                scoring_enabled=scoring_enabled,
            )

            result["success"] = self.state.complete_stage(
                "resource_finder", result["success"], result.get("outputs")
            )

            return result

        except HitlRunStopRequested:
            raise
        except Exception as e:
            print(f"❌ Resource finder stage failed: {e}")
            self.state.complete_stage("resource_finder", False)
            raise

    def _run_resource_finder_hitl(
        self, idea: Dict[str, Any], provider: str, timeout: Optional[int], full_permissions: bool
    ) -> Dict[str, Any]:
        """Run resource_finder through the plan-centered HITL workflow."""
        print()
        print("─" * 80)
        print("STAGE 1: RESOURCE FINDER  (HITL)")
        print("─" * 80)
        print()

        if not self._initial_stage_request("resource_finder"):
            self.state.start_stage("resource_finder")
        runtime = self._create_hitl_runtime("resource_finder")
        # Keep ordinary-stage HITL failure semantics consistent: a failed
        # resource run must not leave public artifacts or private idea state.
        rollback = self._stage_rollback(
            "resource_finder",
            "HITL resource finder starting state",
        )
        planning_requested = self._initial_stage_planning_requested()

        def restore_failed_hitl_state() -> None:
            self._restore_stage_rollback(
                rollback, runtime,
                "The resource-finder HITL stage failed and runtime is restoring its prior state.",
            )

        def finalize_failed(failed: Dict[str, Any]) -> Dict[str, Any]:
            restore_failed_hitl_state()
            return {
                **failed,
                "success": False,
                "hitl": True,
                "hitl_rollback_completed": True,
            }

        def discard_completed_rollback_snapshot() -> None:
            self._discard_stage_rollback(rollback, cleanup_label="completed")

        def complete_approved(
            result: Dict[str, Any],
            finish: Dict[str, Any],
        ) -> Dict[str, Any]:
            self.state.complete_stage("resource_finder", True, result.get("outputs"))
            self._clear_completed_stage_planning_meeting(
                stage="resource_finder",
                rollback=rollback,
            )
            discard_completed_rollback_snapshot()
            return {
                **result,
                "success": True,
                "hitl": True,
                "phase": "complete",
                **(
                    {"worker_exit_warning": finish["worker_exit_warning"]}
                    if finish.get("worker_exit_warning")
                    else {}
                ),
            }

        try:
            return run_resource_finder_hitl(
                runtime=runtime,
                idea=idea,
                work_dir=self.work_dir,
                provider=provider,
                templates_dir=self.templates_dir,
                timeout=timeout,
                full_permissions=full_permissions,
                on_approved=complete_approved,
                on_failed=finalize_failed,
                resume_worker=self._resume_initial_worker,
                execution_log_prefix="resource_finder_hitl_execute_1",
                planning_mode_config=self.planning_mode_config,
                planning_meeting_owner=(
                    self._initial_stage_planning_owner(
                        "resource_finder",
                        rollback,
                    )
                    if planning_requested
                    else None
                ),
                planning_meeting_record_root=(
                    self._initial_stage_planning_record_root(
                        stage="resource_finder",
                        rollback=rollback,
                    )
                    if planning_requested
                    else None
                ),
                focused_autoresearch=(
                    self.focused_autoresearch if self.hitl_autoresearch else False
                ),
                focused_managed_ordinary=self.focused_managed_ordinary,
            )

        except HitlRunStopRequested:
            raise
        except Exception as e:
            print(f"❌ HITL resource finder stage failed: {e}")
            try:
                restore_failed_hitl_state()
            except Exception as restore_error:
                print(f"⚠️  Failed to restore HITL resource finder state: {restore_error}")
                failure = {"success": False, "error": str(e), "rollback_error": str(restore_error)}
                self.state.complete_stage("resource_finder", False, failure)
                return failure
            return {
                "success": False,
                "hitl": True,
                "error": str(e),
                "hitl_rollback_completed": True,
            }
        finally:
            runtime.clear_idea_tool_context()

    def _wait_for_human_approval(self) -> Dict[str, Any]:
        """Wait for human to review resources and approve continuation."""
        print()
        print("─" * 80)
        print("STAGE 2: HUMAN REVIEW CHECKPOINT")
        print("─" * 80)
        print()

        self.state.start_stage("human_review")

        print("🛑 Pipeline paused for human review.")
        print()
        print("Please review the gathered resources:")
        print(f"   - Literature review: {self.work_dir / 'literature_review.md'}")
        print(f"   - Resources catalog: {self.work_dir / 'resources.md'}")
        print(f"   - Papers: {self.work_dir / 'papers'}")
        print(f"   - Datasets: {self.work_dir / 'datasets'}")
        print(f"   - Code: {self.work_dir / 'code'}")
        print()
        print("=" * 80)

        response = input("Continue with experiment runner? (yes/no): ").strip().lower()

        approved = response in ["yes", "y"]

        result = {"approved": approved, "timestamp": utc_now()}

        self.state.complete_stage("human_review", approved, result)

        if approved:
            print("✅ Proceeding to experiment runner stage...")
        else:
            print("🛑 Pipeline stopped by user.")

        return result

    def _run_experiment_runner(
        self,
        idea: Dict[str, Any],
        provider: str,
        timeout: Optional[int],
        full_permissions: bool,
        use_scribe: bool = False,
        scoring_enabled: bool = False,
        benchmark_mode: bool = False,
        runtime_prompt: Optional[str] = None,
        log_prefix: str = "execution",
        track_pipeline_state: bool = True,
        env_extra: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Run experiment runner stage (raw CLI by default, scribe optional)."""
        print()
        print("─" * 80)
        if scoring_enabled:
            print("STAGE 3: EXPERIMENT RUNNER  (scored prompt)")
        else:
            print("STAGE 3: EXPERIMENT RUNNER")
        print("─" * 80)
        print()

        if track_pipeline_state:
            self.state.start_stage(
                "experiment_runner",
                expected_outputs=[] if benchmark_mode else ["REPORT.md"],
                next_steps=[
                    "Validate the report and experimental artifacts before finalizing."
                ],
            )

        # Import here to avoid circular dependency
        import shlex

        dsi_remote_info = None
        # Only a stage that created an SSH remote workspace may remove one: a
        # native stage must never act on a leftover dsi-slurm record.
        created_ssh_workspace = False
        try:
            from core.dsi_slurm_remote import (
                build_native_workspace_info,
                create_remote_workspace,
                is_dsi_slurm_backend,
                is_dsi_slurm_native_backend,
                remove_remote_workspace,
            )

            if is_dsi_slurm_native_backend(idea) and not service_for(self.work_dir):
                dsi_remote_info = build_native_workspace_info(self.work_dir)
                print(f"DSI native workspace (shared FS): {dsi_remote_info['remote_root']}")
            elif is_dsi_slurm_backend(idea):
                dsi_remote_info = create_remote_workspace(self.work_dir)
                created_ssh_workspace = True
                print(f"DSI remote workspace: {dsi_remote_info['remote_root']}")

            # Ordinary runs build their standard task prompt here. HITL passes
            # one runtime-composed phase prompt and never appends a second,
            # conflicting instruction layer.
            if runtime_prompt is None:
                from templates.prompt_generator import PromptGenerator

                prompt_generator = PromptGenerator(
                    self.templates_dir,
                    workspace_mode=self.workspace_mode,
                )
                prompt = prompt_generator.generate_research_prompt(
                    idea, root_dir=self.work_dir, scoring_enabled=scoring_enabled
                )
                domain = idea.get("idea", {}).get("domain", "general")
                session_instructions = generate_instructions(
                    prompt=prompt,
                    work_dir=str(self.work_dir),
                    use_scribe=use_scribe,
                    domain=domain,
                    idea_spec=idea.get("idea", {}),
                    provider=provider,
                    scoring_enabled=scoring_enabled,
                    full_permissions=full_permissions,
                )
            else:
                prompt = runtime_prompt
                session_instructions = managed_experiment_prompt(
                    runtime_prompt, provider=provider, full_permissions=full_permissions
                )

            # Save prompt
            if log_prefix == "execution":
                prompt_file = self.work_dir / "logs" / "research_prompt.txt"
                session_file = self.work_dir / "logs" / "session_instructions.txt"
            else:
                prompt_file = self.work_dir / "logs" / f"{log_prefix}_research_prompt.txt"
                session_file = self.work_dir / "logs" / f"{log_prefix}_session_instructions.txt"
            prompt_file.parent.mkdir(parents=True, exist_ok=True)
            with open(prompt_file, "w", encoding="utf-8") as f:
                f.write(prompt)

            print(f"📝 Research prompt generated ({len(prompt)} chars)")
            print(f"   Saved to: {prompt_file}")
            print()

            # Save session instructions
            session_file.parent.mkdir(parents=True, exist_ok=True)
            with open(session_file, "w", encoding="utf-8") as f:
                f.write(session_instructions)

            cmd = build_agent_command(
                provider,
                full_permissions=full_permissions,
                use_scribe=use_scribe,
            )

            log_file = self.work_dir / "logs" / f"{log_prefix}_{provider}.log"
            transcript_file = self.work_dir / "logs" / f"{log_prefix}_{provider}_transcript.jsonl"

            mode_str = "scribe (notebooks)" if use_scribe else "raw CLI"
            print(f"▶️  Launching {provider} in {mode_str} mode...")
            print(f"   Command: {cmd}")
            print(f"   Log file: {log_file}")
            print(f"   Transcript: {transcript_file}")
            print()
            print("=" * 80)
            print("EXPERIMENT RUNNER OUTPUT (streaming)")
            print("=" * 80)
            print()

            # Set environment
            env = build_agent_environment(provider, env_extra)
            if dsi_remote_info is not None:
                env["NEURICO_DSI_REMOTE_ROOT"] = dsi_remote_info["remote_root"]
                env["NEURICO_DSI_RSYNC_REMOTE_ROOT"] = dsi_remote_info["rsync_remote_root"]
            if use_scribe:
                env["SCRIBE_RUN_DIR"] = str(self.work_dir)

            # Execute agent
            from core.agent_runner import run_prebuilt_cli_agent

            start_time = time.time()
            run_result = run_prebuilt_cli_agent(
                command_argv=shlex.split(cmd),
                prompt=session_instructions,
                work_dir=self.work_dir,
                log_file=log_file,
                transcript_file=transcript_file,
                env=env,
                timeout=timeout,
                provider=provider,
                defer_provider_failure_to_runtime=runtime_prompt is not None,
            )
            return_code = run_result["return_code"]

            print()
            print("=" * 80)

            elapsed = time.time() - start_time
            print(f"⏱️  Experiment runner completed in {elapsed:.1f}s ({elapsed / 60:.1f} minutes)")

            if run_result.get("timed_out"):
                print(f"\n⏱️  Experiment runner timed out after {timeout} seconds")
                success = False
            elif run_result.get("background_processes_terminated"):
                print("⚠️  Experiment runner left background processes; runtime terminated them.")
                success = False
            elif run_result.get("success"):
                print("✅ Experiment execution completed successfully!")
                success = True
            else:
                if run_result.get("error"):
                    print(f"⚠️  Experiment execution failed: {run_result['error']}")
                else:
                    print(f"⚠️  Experiment execution finished with return code: {return_code}")
                success = False

            result = {
                "success": success,
                "return_code": return_code,
                "elapsed_time": elapsed,
                "log_file": str(log_file),
                "transcript_file": str(transcript_file),
                "background_processes_terminated": bool(
                    run_result.get("background_processes_terminated")
                ),
            }
            if run_result.get("error"):
                result["error"] = run_result["error"]
            if run_result.get("permission_denied"):
                result["permission_denied"] = True
            if runtime_prompt is not None:
                result["provider_process_failed"] = bool(
                    run_result.get("provider_process_failed")
                )
            if success and dsi_remote_info is not None:
                from core.dsi_slurm_artifacts import archive_dsi_slurm_artifacts

                archived_dsi_artifacts = archive_dsi_slurm_artifacts(self.work_dir)
                if archived_dsi_artifacts is not None:
                    result["dsi_slurm_artifacts"] = str(archived_dsi_artifacts)

            if track_pipeline_state:
                result["success"] = self.state.complete_stage(
                    "experiment_runner", success, result
                )

            return result

        except Exception as e:
            print(f"❌ Experiment runner stage failed: {e}")
            result = {"success": False, "error": str(e)}
            if track_pipeline_state:
                self.state.complete_stage("experiment_runner", False, result)
            raise
        finally:
            if created_ssh_workspace:
                try:
                    remove_remote_workspace(self.work_dir)
                except Exception as cleanup_error:
                    print("⚠️  Failed to remove dsi-cluster remote workspace: " f"{cleanup_error}")

    def _hitl_experiment_runner_source_prompt(
        self,
        *,
        idea: Dict[str, Any],
        provider: str,
        use_scribe: bool,
        scoring_enabled: bool,
        hitl_phase: str,
        benchmark_mode: bool = False,
    ) -> str:
        """Render exactly one source context for an experiment-runner HITL phase."""
        from templates.prompt_generator import PromptGenerator

        generator = PromptGenerator(
            self.templates_dir,
            workspace_mode=self.workspace_mode,
        )

        def apply_focused_scope(prompt: str) -> str:
            if not self.focused_autoresearch:
                return prompt
            template_name = (
                "hitl/focused_managed_ordinary_experiment_runner.txt"
                if self.focused_managed_ordinary
                else "hitl/focused_autoresearch_experiment_runner.txt"
            )
            contract = generator.render_template(
                generator.load_template(template_name),
                {"hitl_phase": hitl_phase},
            ).strip()
            return f"{prompt.rstrip()}\n\n{contract}\n"

        if hitl_phase == "execution":
            ordinary_benchmark = benchmark_mode and not scoring_enabled and not self.hitl_autoresearch
            ordinary_prompt = generator.generate_research_prompt(
                idea,
                root_dir=self.work_dir,
                scoring_enabled=scoring_enabled,
                include_implicit_time_limit=False,
                focused_autoresearch=(
                    self.focused_autoresearch if self.hitl_autoresearch else False
                ),
                focused_managed_ordinary=self.focused_managed_ordinary,
                benchmark_mode=ordinary_benchmark,
            )
            return apply_focused_scope(
                generate_instructions(
                    prompt=ordinary_prompt,
                    work_dir=str(self.work_dir),
                    use_scribe=use_scribe,
                    domain=idea.get("idea", {}).get("domain", "general"),
                    idea_spec=idea.get("idea", {}),
                    provider=provider,
                    scoring_enabled=(scoring_enabled and not self.hitl_autoresearch),
                    focused_autoresearch=(
                        self.focused_autoresearch if self.hitl_autoresearch else False
                    ),
                    focused_managed_ordinary=self.focused_managed_ordinary,
                    benchmark_mode=ordinary_benchmark,
                )
            )
        if hitl_phase not in {"plan", "review"}:
            raise ValueError(f"Unsupported HITL experiment-runner phase: {hitl_phase}")
        interface_path = self.work_dir / "scoring" / "interface.md"
        return apply_focused_scope(
            generator.render_template(
                generator.load_template("hitl/experiment_runner_context.txt"),
                {
                    "hitl_phase": hitl_phase,
                    "idea_json": json.dumps(idea, indent=2, default=str),
                    "scoring_interface": (
                        interface_path.read_text(encoding="utf-8")
                        if scoring_enabled and interface_path.is_file()
                        else ""
                    ),
                },
            )
        )

    def _experiment_runner_artifact_validator(
        self,
        *,
        scoring_enabled: bool,
        benchmark_mode: bool = False,
    ) -> Optional[Callable[[], Dict[str, Any]]]:
        """Return the existing completion contract for this experiment workflow."""
        if scoring_enabled:
            return lambda: validate_required_artifact_contract(self.work_dir)
        if benchmark_mode:
            return None
        if not (self.managed_initial_run and not self.hitl_autoresearch):
            return None

        def validate_ordinary_report() -> Dict[str, Any]:
            validation = validate_outputs(self.work_dir, ["REPORT.md"])
            issues = [
                f"Required ordinary research output is missing: {path}"
                for path in validation.get("missing", [])
            ]
            return {
                **validation,
                "issues": issues,
                "worker_feedback": (
                    "Ordinary research is incomplete because REPORT.md is missing. "
                    "Create the completed research report, then call hitl-finish-phase again."
                    if issues
                    else ""
                ),
            }

        return validate_ordinary_report

    def _run_experiment_runner_hitl(
        self,
        idea: Dict[str, Any],
        provider: str,
        timeout: Optional[int],
        full_permissions: bool,
        use_scribe: bool = False,
        scoring_enabled: bool = False,
        scorer_timeout: Optional[int] = 600,
        sealed_dir: Optional[Path] = None,
        planning_meeting: Optional[StagePlanningMeetingHandle] = None,
        benchmark_mode: bool = False,
    ) -> Dict[str, Any]:
        """Run experiment_runner through the plan-centered HITL workflow."""
        print()
        print("─" * 80)
        print("STAGE 3: EXPERIMENT RUNNER  (HITL)")
        print("─" * 80)
        print()

        managed_ordinary = self.managed_initial_run and not self.hitl_autoresearch
        if self.hitl_autoresearch and not self.state.get_runtime_recovery("experiment_runner"):
            self._arm_experiment_runner_recovery_checkpoint()
        if not self._initial_stage_request("experiment_runner"):
            self.state.start_stage(
                "experiment_runner",
                expected_outputs=["REPORT.md"] if managed_ordinary and not benchmark_mode else None,
            )
        runtime = self._create_hitl_runtime("experiment_runner")
        worker_prompt_contexts = {
            phase: self._hitl_experiment_runner_source_prompt(
                idea=idea,
                provider=provider,
                use_scribe=use_scribe,
                scoring_enabled=scoring_enabled,
                hitl_phase=phase,
                benchmark_mode=benchmark_mode,
            )
            for phase in ("plan", "execution", "review")
        }
        # HITL must be able to restore the public workspace after any failed
        # plan/execution/review invocation, including non-scoring runs.
        from core.autoresearch import CheckpointManager

        rollback = self._stage_rollback(
            "experiment_runner",
            "HITL experiment runner starting state",
        )
        planning_meeting_factory = None
        if planning_meeting is None and self.hitl_autoresearch:
            planning_meeting, planning_meeting_factory = (
                self._initial_stage_planning_meeting(
                    runtime=runtime,
                    idea=idea,
                    rollback=rollback,
                    worker_prompt_contexts=worker_prompt_contexts,
                    provider=provider,
                    timeout=timeout,
                    full_permissions=full_permissions,
                )
            )
        scored_checkpoint_sha: Optional[str] = None

        artifact_validator = self._experiment_runner_artifact_validator(
            scoring_enabled=scoring_enabled,
            benchmark_mode=benchmark_mode,
        )

        def restore_failed_hitl_state() -> None:
            self._restore_stage_rollback(
                rollback, runtime,
                "The experiment-runner HITL stage failed and runtime is restoring its prior state.",
            )

        def finalize_failed(failed: Dict[str, Any]) -> Dict[str, Any]:
            restore_failed_hitl_state()
            return {
                **failed,
                "success": False,
                "hitl": True,
                "hitl_rollback_completed": True,
            }

        def discard_completed_rollback_snapshot() -> None:
            self._discard_stage_rollback(rollback, cleanup_label="completed")

        def launch_worker(
            worker_prompt: str,
            worker_log_prefix: str,
            *,
            record_continuation: bool,
        ) -> Dict[str, Any]:
            if record_continuation:
                runtime.register_worker_prompt(worker_prompt)
            return self._run_experiment_runner(
                idea=idea,
                provider=provider,
                timeout=timeout,
                full_permissions=full_permissions,
                use_scribe=use_scribe,
                scoring_enabled=scoring_enabled,
                runtime_prompt=worker_prompt,
                log_prefix=worker_log_prefix,
                track_pipeline_state=False,
                env_extra=runtime.idea_tool_env(),
            )

        def complete_approved_worker(worker_result: Dict[str, Any]) -> Dict[str, Any]:
            """Finish the stage after a worker has received runtime approval."""
            nonlocal scored_checkpoint_sha
            finish_result = (
                runtime.phase_finish_result()
                or runtime.resolved_worker_response()
                or {}
            )
            if finish_result.get("rule_maker_repair_requested"):
                discard_completed_rollback_snapshot()
                return {
                    **worker_result,
                    "success": False,
                    "hitl": True,
                    "phase": "complete",
                    "rule_maker_repair_requested": True,
                    "context": str(finish_result.get("context", "")),
                    "manager_feedback": str(
                        finish_result.get("manager_feedback")
                        or finish_result.get("feedback", "")
                    ),
                    "record": dict(finish_result.get("record") or {}),
                }
            if self.hitl_autoresearch and not scored_checkpoint_sha:
                scored_checkpoint_sha = str((finish_result.get("scorer_result") or {}).get("scored_checkpoint_sha", "")) or None
            if scored_checkpoint_sha:
                restore_hitl_checkpoint_with_artifacts(
                    self.work_dir,
                    checkpoint_sha=scored_checkpoint_sha,
                    artifact_snapshot_id=(
                        self._pending_artifact_snapshot_id(required=True)
                        if self.hitl_autoresearch
                        else None
                    ),
                )
            self.state.complete_stage("experiment_runner", True, worker_result)
            if self.hitl_autoresearch and isinstance(finish_result.get("scorer_result"), dict):
                self.state.complete_stage(SCORER_STAGE, True, finish_result["scorer_result"])
            self._clear_completed_stage_planning_meeting(
                stage="experiment_runner",
                rollback=rollback,
            )
            discard_completed_rollback_snapshot()
            completed = {
                **worker_result,
                "success": True,
                "hitl": True,
                "phase": "complete",
            }
            if isinstance(finish_result.get("scorer_result"), dict):
                completed["scorer"] = dict(finish_result["scorer_result"])
            return completed

        def discard_repairable_scoring_handoff() -> None:
            """Ensure a repair scores revised work rather than a cached failure."""
            runtime_state = HitlRuntimeState(self.work_dir)
            pending = runtime_state.pending_worker_command() or {}
            request_key = str(pending.get("request_key", "")).strip()
            if not request_key:
                raise RuntimeError("HITL initial scoring repair has no held runtime request.")
            isolated = pending.get("isolated_scoring")
            scorer_result = (
                dict(isolated.get("scorer_result") or {})
                if isinstance(isolated, dict)
                else {}
            )
            refs = {
                f"refs/neurico/hitl/scoring/{request_key}",
                str(scorer_result.get("scoring_ref", "")).strip(),
            }
            for scoring_ref in refs:
                if scoring_ref:
                    delete_git_ref(self.work_dir, scoring_ref, strict=False)
            artifact_snapshot_id = (
                str(isolated.get("artifact_snapshot_id", "")).strip()
                if isinstance(isolated, dict)
                else ""
            )
            if artifact_snapshot_id:
                discard_hitl_artifact_snapshot(
                    self.work_dir,
                    artifact_snapshot_id,
                )
            runtime_state.update_pending_worker_command(
                request_key,
                isolated_scoring=None,
            )

        def score_in_background(approval: Dict[str, Any]) -> None:
            """Run scoring while the finishing worker remains held in its command."""
            nonlocal scored_checkpoint_sha
            scoring_review_idea_id = str(approval.get("scoring_review_idea_id", "")).strip()
            runtime_state = HitlRuntimeState(self.work_dir)
            pending = runtime_state.pending_worker_command() or {}
            request_key = str(pending.get("request_key", "")).strip()
            if not request_key:
                raise RuntimeError("HITL initial scoring has no held runtime request.")
            isolated = pending.get("isolated_scoring")
            cached_score = isolated if isinstance(isolated, dict) else None
            if cached_score and cached_score.get("status") == "scored":
                scorer_result = dict(cached_score.get("scorer_result") or {})
                scored_checkpoint_sha = str(cached_score.get("scored_checkpoint_sha", "")).strip() or None
                if not scorer_result:
                    raise RuntimeError("Persisted isolated initial scoring handoff is incomplete.")
                artifact_snapshot_id = str(
                    cached_score.get("artifact_snapshot_id") or ""
                ).strip()
                if artifact_snapshot_id:
                    validate_hitl_artifact_snapshot(
                        self.work_dir,
                        artifact_snapshot_id,
                        source_checkpoint_sha=str(
                            cached_score.get("source_checkpoint_sha") or ""
                        ).strip(),
                    )
            else:
                checkpoints = CheckpointManager(self.work_dir)
                reviewed_fingerprint = scoring_source_workspace_fingerprint(
                    pending,
                    cached_score,
                )
                reviewed_scope = scoring_source_workspace_scope(
                    pending,
                    cached_score,
                )
                if not reviewed_fingerprint:
                    raise RuntimeError(
                        "HITL initial scoring is missing its reviewed workspace fingerprint."
                    )
                current_fingerprint = HitlWorkspaceWriteGuard.public_fingerprint(
                    self.work_dir,
                    scope=reviewed_scope,
                )
                if current_fingerprint != reviewed_fingerprint:
                    raise RuntimeError(
                        "The public workspace changed after the worker submitted its reviewed finish "
                        "boundary. Runtime will not score an unreviewed initial experiment."
                    )
                source_sha = str((cached_score or {}).get("source_checkpoint_sha", "")).strip()
                source_fingerprint = reviewed_fingerprint
                if source_sha:
                    if not checkpoints.checkpoint_exists(source_sha):
                        raise RuntimeError(
                            "Persisted isolated initial scoring source checkpoint no longer exists."
                        )
                else:
                    # A public score is a review copy, never part of the next
                    # immutable source tree.
                    stale_results = self.work_dir / "scoring" / "results.json"
                    stale_results.unlink(missing_ok=True)
                    source_fingerprint = (
                        HitlWorkspaceWriteGuard.public_fingerprint(
                            self.work_dir,
                            scope=reviewed_scope,
                        )
                    )
                    source_sha = checkpoints.create_checkpoint(
                        "HITL initial experiment before isolated scoring"
                    ).sha
                artifact_snapshot_id, _ = prepare_isolated_scoring_artifacts(
                    work_dir=self.work_dir,
                    runtime_state=runtime_state,
                    request_key=request_key,
                    source_checkpoint_sha=source_sha,
                    source_workspace_fingerprint=(
                        str(
                            (cached_score or {}).get(
                                "source_workspace_fingerprint",
                                source_fingerprint,
                            )
                        ).strip()
                        or source_fingerprint
                    ),
                    source_workspace_fingerprint_scope=reviewed_scope,
                    cached_score=cached_score,
                )
                try:
                    self.state.start_stage(SCORER_STAGE)
                    scorer_result = run_isolated_scorer(
                        work_dir=self.work_dir,
                        source_sha=source_sha,
                        sealed_dir=sealed_dir,
                        scorer=lambda scorer_work_dir: run_scorer(
                            work_dir=scorer_work_dir,
                            timeout=scorer_timeout,
                            idea=idea,
                        ),
                        temporary_ref=f"refs/neurico/hitl/scoring/{request_key}",
                        artifact_snapshot_id=artifact_snapshot_id,
                    )
                    score_evidence_available = isinstance(scorer_result.get("results"), dict) and bool(
                        scorer_result.get("scored_checkpoint_sha")
                    )
                    self.state.complete_stage(SCORER_STAGE, score_evidence_available, scorer_result)
                except Exception as exc:
                    check_scoring_interruption(self.work_dir)
                    scorer_result = {"success": False, "error": f"Runtime isolated scorer failed: {exc}"}
                    self.state.complete_stage(SCORER_STAGE, False, scorer_result)
                scored_checkpoint_sha = str(
                    scorer_result.get("scored_checkpoint_sha", "")
                ).strip() or None
                if isinstance(scorer_result.get("results"), dict) and scored_checkpoint_sha is None:
                    raise RuntimeError(
                        "Runtime isolated scorer produced score evidence without an immutable scored checkpoint."
                    )
                runtime_state.update_pending_worker_command(
                    request_key,
                    isolated_scoring={
                        "status": "scored",
                        "source_checkpoint_sha": source_sha,
                        "scored_checkpoint_sha": scored_checkpoint_sha,
                        "scorer_result": scorer_result,
                        **(
                            {"artifact_snapshot_id": artifact_snapshot_id}
                            if artifact_snapshot_id
                            else {}
                        ),
                    },
                )

            def persist_score_review(review: Dict[str, Any]) -> Dict[str, Any]:
                record = runtime.log_initial_scoring_decision(
                    scoring_review_idea_id=scoring_review_idea_id,
                    approved=review["status"] == "approved",
                    context=str(review["context"]),
                    manager_feedback=str(review.get("manager_feedback", "")),
                    repair_target=str(review.get("repair_target", "")),
                )
                if review["status"] == "approved":
                    runtime.set_scoring_result(dict(scorer_result))
                    return {
                        **review,
                        "final": True,
                        "scorer_result": dict(scorer_result),
                    }
                discard_repairable_scoring_handoff()
                response_factory = (
                    runtime.initial_rule_maker_repair_response
                    if review["repair_target"] == "rule_maker"
                    else runtime.scoring_repair_response
                )
                return response_factory(
                    context=str(review["context"]),
                    manager_feedback=str(review["manager_feedback"]),
                    record=record,
                )

            runtime.manager.review_initial_scoring_result(
                scorer_result=scorer_result,
                on_finalize=persist_score_review,
            )

        try:
            resumed = self._resume_initial_worker(
                runtime, launch_worker, worker_prompt_contexts, artifact_validator,
                scoring_handler=score_in_background if scoring_enabled else None,
                scoring_repair_cleanup=(
                    discard_repairable_scoring_handoff if scoring_enabled else None
                ),
                planning_meeting=planning_meeting,
            )
            if resumed is not None:
                result, finish = resumed
                result, finish = continue_worker_after_planning_reopens(
                    runtime=runtime,
                    launch_worker=launch_worker,
                    worker_name="experiment_runner",
                    plan_log_prefix="hitl/experiment_runner_hitl_plan",
                    result=result,
                    finish=finish,
                    planning_meeting=planning_meeting,
                    owner_tool_options={
                        "requires_human_approval": (
                            runtime.requires_human_plan_approval
                        ),
                        "allow_scoring_approval": scoring_enabled,
                        "phase_finish_validator": artifact_validator,
                        "scoring_handler": (
                            score_in_background if scoring_enabled else None
                        ),
                        "scoring_repair_cleanup": (
                            discard_repairable_scoring_handoff
                            if scoring_enabled
                            else None
                        ),
                    },
                )
                return complete_approved_worker(result) if finish.get("approved") else finalize_failed(finish or result)
            plan_approved = runtime.plan_has_required_approval()

            if not plan_approved:
                owner_tool_options = {
                    "requires_human_approval": (
                        runtime.requires_human_plan_approval
                    ),
                    "allow_scoring_approval": scoring_enabled,
                    "phase_finish_validator": artifact_validator,
                    "scoring_handler": (
                        score_in_background if scoring_enabled else None
                    ),
                    "scoring_repair_cleanup": (
                        discard_repairable_scoring_handoff
                        if scoring_enabled
                        else None
                    ),
                }
                if (
                    planning_meeting is None
                    and planning_meeting_factory is not None
                ):
                    planning_meeting = planning_meeting_factory()
                if planning_meeting is not None:
                    planning_meeting.run_or_resume(**owner_tool_options)
                    planning_meeting.prepare_owner_tools(**owner_tool_options)
                    plan_prompt = planning_meeting.owner_prompt()
                else:
                    runtime.prepare_idea_tool_context(
                        hitl_stage="plan",
                        actor="experiment_runner",
                        worker_prompt_contexts=worker_prompt_contexts,
                        **owner_tool_options,
                    )
                    plan_prompt = runtime.compose_worker_prompt(
                        hitl_stage="plan",
                        phase_prompt=runtime.plan_prompt_block(),
                    )
                result, finish = run_worker_with_replacements(
                    runtime=runtime,
                    launch_worker=launch_worker,
                    worker_name="experiment_runner",
                    prompt=plan_prompt,
                    log_prefix="hitl/experiment_runner_hitl_plan",
                    phase="stage",
                )
                result, finish = continue_worker_after_planning_reopens(
                    runtime=runtime,
                    launch_worker=launch_worker,
                    worker_name="experiment_runner",
                    plan_log_prefix="hitl/experiment_runner_hitl_plan",
                    result=result,
                    finish=finish,
                    planning_meeting=planning_meeting,
                    owner_tool_options=owner_tool_options,
                )
                if finish and finish.get("approved"):
                    return complete_approved_worker(result)

                return finalize_failed(finish or result)

            runtime.prepare_idea_tool_context(
                hitl_stage="execution",
                actor="experiment_runner",
                allow_scoring_approval=scoring_enabled,
                phase_finish_validator=artifact_validator,
                scoring_handler=score_in_background if scoring_enabled else None,
                scoring_repair_cleanup=(
                    discard_repairable_scoring_handoff if scoring_enabled else None
                ),
                worker_prompt_contexts=worker_prompt_contexts,
            )
            result, finish = run_worker_with_replacements(
                runtime=runtime,
                launch_worker=launch_worker,
                worker_name="experiment_runner",
                prompt=runtime.compose_worker_prompt(
                    hitl_stage="execution",
                    phase_prompt=runtime.execution_prompt_block(mode="execute"),
                ),
                log_prefix="hitl/experiment_runner_hitl_execute_1",
                phase="execute",
            )
            if finish and finish.get("approved"):
                return complete_approved_worker(result)

            return finalize_failed(finish or result)

        except HitlRunStopRequested:
            raise
        except Exception as e:
            print(f"❌ HITL experiment runner stage failed: {e}")
            try:
                restore_failed_hitl_state()
            except Exception as restore_error:
                print(f"⚠️  Failed to restore HITL experiment runner state: {restore_error}")
                failure = {"success": False, "error": str(e), "rollback_error": str(restore_error)}
                self.state.complete_stage("experiment_runner", False, failure)
                return failure
            return {
                "success": False,
                "hitl": True,
                "error": str(e),
                "hitl_rollback_completed": True,
            }
        finally:
            runtime.clear_idea_tool_context()

    # ---- Scoring-mode helpers (rule_maker / scorer / seal) ---------------
    # These methods are only invoked when run_pipeline(scoring_enabled=True).
    # In default mode they are not called; their presence does not affect the
    # legacy two-stage flow.

    def _run_rule_maker(
        self, idea: Dict[str, Any], provider: str, timeout: int, full_permissions: bool
    ) -> Dict[str, Any]:
        """Run the rule_maker stage (scoring mode only)."""
        print()
        print("─" * 80)
        print("STAGE: RULE MAKER")
        print("─" * 80)
        print()

        self.state.start_stage(
            RULE_MAKER_STAGE,
            expected_outputs=[
                "scoring/interface.md",
                "scoring/eval.py",
                "scoring/targets.json",
                "scoring/rule_maker_log.md",
            ],
        )
        try:
            result = run_rule_maker(
                idea=idea,
                work_dir=self.work_dir,
                provider=provider,
                templates_dir=self.templates_dir,
                timeout=timeout,
                full_permissions=full_permissions,
            )
            if result["success"]:
                result = self._verify_eval_contract(
                    idea=idea,
                    rule_maker_result=result,
                    provider=provider,
                    timeout=timeout,
                    full_permissions=full_permissions,
                )
            result["success"] = self.state.complete_stage(
                RULE_MAKER_STAGE, result["success"], result.get("outputs")
            )
            return result
        except Exception as e:
            print(f"❌ Rule maker stage failed: {e}")
            self.state.complete_stage(RULE_MAKER_STAGE, False)
            raise

    def _verify_eval_contract(
        self,
        idea: Dict[str, Any],
        rule_maker_result: Dict[str, Any],
        provider: str,
        timeout: int,
        full_permissions: bool,
    ) -> Dict[str, Any]:
        """
        Verify the rule_maker's scoring/ outputs against the user's declared
        evaluation contract (idea.evaluation, mandated local functions).

        Only runs when the idea actually declares a contract. On a failed
        verdict the rule_maker is re-run ONCE with the verifier's findings
        appended to its prompt, then re-verified; if it still fails, the
        rule_maker stage fails. This runs before sealing, so a rejected
        harness never reaches the experiment_runner.
        """
        if not has_user_eval_contract(idea):
            return rule_maker_result

        print()
        print("─" * 80)
        print("STAGE: EVAL VERIFIER (user evaluation contract declared)")
        print("─" * 80)
        print()

        verdict = run_eval_verifier(
            idea=idea,
            work_dir=self.work_dir,
            templates_dir=self.templates_dir,
        )
        if verdict["success"] and verdict["passed"]:
            rule_maker_result["verification"] = verdict
            return rule_maker_result
        if (
            not verdict["success"]
            and verdict.get("failure_kind") != FAILURE_KIND_EVIDENCE_INVALID
        ):
            # Provider failures and malformed remote verdicts are not defects
            # the rule maker can repair. Fail closed without wasting its one
            # artifact-repair attempt on an external failure.
            rule_maker_result["verification"] = verdict
            rule_maker_result["success"] = False
            print("⚠️  Eval verifier could not produce a usable review; failing "
                  "the rule maker stage without a repair retry.")
            return rule_maker_result

        print()
        if verdict.get("failure_kind") == FAILURE_KIND_EVIDENCE_INVALID:
            print("↻ Verifier could not safely assemble the scoring artifacts -- "
                  "re-running rule maker once to repair them.")
        else:
            print("↻ Verifier rejected the scoring contract -- re-running rule maker "
                  "once with the findings appended.")
        retry = run_rule_maker(
            idea=idea,
            work_dir=self.work_dir,
            provider=provider,
            templates_dir=self.templates_dir,
            timeout=timeout,
            full_permissions=full_permissions,
            prompt_suffix=format_violations_for_retry(
                verdict.get("violations"), extract_eval_contract(idea)
            ),
        )
        if retry["success"]:
            verdict = run_eval_verifier(
                idea=idea,
                work_dir=self.work_dir,
                templates_dir=self.templates_dir,
            )
            retry["verification"] = verdict
            retry["success"] = verdict["success"] and verdict["passed"]

        if not retry["success"]:
            retry_failure = (retry.get("verification") or {}).get("failure_kind")
            if retry_failure == FAILURE_KIND_EVIDENCE_INVALID:
                print("⚠️  Scoring artifacts still cannot be safely assembled after "
                      "one retry -- failing the rule maker stage.")
            else:
                print("⚠️  Scoring contract was not verified after one retry -- "
                      "failing the rule maker stage.")
        return retry

    def _scoring_conformance_report(
        self,
        idea: Dict[str, Any],
    ) -> str:
        """Run a tool-less API verifier and return an advisory manager report.

        Evidence for the manager's rule-maker review, never a gate. Provider
        unavailability becomes ``API NOT AVAILABLE``. Invalid local evidence
        becomes a fixed ``CONCERNS`` report so the worker cannot disguise an
        artifact failure as an external outage.

        The runtime reads a fixed allowlist of scorer files plus only the staged
        functions named by the user's evaluation contract, applies byte limits,
        and sends their contents to an OpenAI-compatible API without tools. The
        remote model receives no filesystem paths it can open, no shell, no MCP,
        and no write callback. For HITL this call persists neither the raw prompt,
        raw response, audit log, nor ``verification.json`` in the workspace; the
        already-durable canned manager report is the only handoff.
        """
        try:
            scoring_src = self.work_dir / "scoring"
            if not scoring_src.is_dir():
                return build_manager_conformance_report({
                    "success": False,
                    "failure_kind": FAILURE_KIND_EVIDENCE_INVALID,
                })
            verdict = run_eval_verifier(
                idea=idea,
                work_dir=self.work_dir,
                templates_dir=self.templates_dir,
                persist_verdict=False,
                persist_audit=False,
            )
            # The declared contract is the user's own input (not sealed), so
            # the report may name the specific unmet requirements verbatim.
            return build_manager_conformance_report(
                verdict, extract_eval_contract(idea)
            )
        except HitlRunStopRequested:
            raise
        except Exception as exc:
            # Keep arbitrary provider/runtime exception prose out of manager
            # and console channels. Every failure at this advisory boundary
            # collapses to the one runtime-owned unavailable status.
            print("\u26a0\ufe0f  Conformance verifier could not run "
                  f"({type(exc).__name__}).")
            return build_manager_conformance_report({"success": False})

    def _run_rule_maker_hitl(
        self,
        idea: Dict[str, Any],
        provider: str,
        timeout: Optional[int],
        full_permissions: bool,
        initial_scoring_repair_feedback: str = "",
        worker_prompt_contexts: Optional[Dict[str, str]] = None,
        artifact_validator: Optional[Callable[[], Dict[str, Any]]] = None,
        plan_finish_validator: Optional[Callable[[], Dict[str, Any]]] = None,
        scoring_handler: Optional[Callable[[Dict[str, Any]], None]] = None,
        scoring_repair_cleanup: Optional[Callable[[], None]] = None,
        baseline_construction: bool = False,
        baseline_candidate_manifest: Optional[Dict[str, Any]] = None,
        runtime_override: Optional[HitlRuntime] = None,
        rule_maker_output_validator: Optional[
            Callable[[Path], Dict[str, Any]]
        ] = None,
        persist_required_contract: bool = True,
        planning_meeting: Optional[StagePlanningMeetingHandle] = None,
    ) -> Dict[str, Any]:
        """Run forward rule-maker HITL or reopen its review for scoring repair."""
        print()
        print("─" * 80)
        print("STAGE: RULE MAKER  (HITL)")
        print("─" * 80)
        print()

        if not self._initial_stage_request(RULE_MAKER_STAGE):
            self.state.start_stage(RULE_MAKER_STAGE)
        runtime = runtime_override or self._create_hitl_runtime(RULE_MAKER_STAGE)
        # Give the manager a sanitized conformance report as advisory evidence:
        # the verifier reads the private evaluator draft (which the manager may not) and
        # reports conclusions only. The manager still owns the accept/rerun call.
        # No-op unless the idea declares an evaluation contract.
        if has_user_eval_contract(idea):
            runtime.set_scoring_conformance_reporter(
                lambda: self._scoring_conformance_report(idea)
            )
        if worker_prompt_contexts is None:
            worker_prompt_contexts = {
                phase: generate_rule_maker_prompt(
                    idea,
                    self.work_dir,
                    self.templates_dir,
                    hitl_phase=phase,
                    focused_autoresearch=self.focused_autoresearch,
                )
                for phase in ("plan", "execution", "review")
            }
        repair_feedback = str(initial_scoring_repair_feedback).strip()
        rollback = self._stage_rollback(
            RULE_MAKER_STAGE,
            "HITL rule maker starting state",
            repair=bool(repair_feedback),
        )
        planning_meeting_factory = None
        if (
            planning_meeting is None
            and self.hitl_autoresearch
            and not repair_feedback
        ):
            planning_meeting, planning_meeting_factory = (
                self._initial_stage_planning_meeting(
                    runtime=runtime,
                    idea=idea,
                    rollback=rollback,
                    worker_prompt_contexts=worker_prompt_contexts,
                    provider=provider,
                    timeout=timeout,
                    full_permissions=full_permissions,
                )
            )

        def rule_maker_artifact_validator() -> Dict[str, Any]:
            if callable(artifact_validator):
                boundary = artifact_validator()
                if not boundary.get("valid"):
                    return boundary
            validator = rule_maker_output_validator or validate_hitl_rule_maker_outputs
            validation = validator(self.work_dir)
            if not validation.get("valid"):
                return validation
            if persist_required_contract:
                try:
                    persist_hitl_required_artifact_contract(self.work_dir)
                except Exception as exc:
                    return {"valid": False, "issues": [str(exc)]}
            return validation

        def restore_failed_hitl_state() -> None:
            self._restore_stage_rollback(
                rollback, runtime,
                "The rule-maker HITL stage failed and runtime is restoring its prior state.",
            )

        def finalize_failed(failed: Dict[str, Any]) -> Dict[str, Any]:
            restore_failed_hitl_state()
            return {
                **failed,
                "success": False,
                "hitl": True,
                "hitl_rollback_completed": True,
            }

        def discard_completed_rollback_snapshot() -> None:
            self._discard_stage_rollback(rollback, cleanup_label="completed")

        def complete_approved(
            result: Dict[str, Any],
            finish: Dict[str, Any],
        ) -> Dict[str, Any]:
            # The manager reviewed a fingerprinted workspace while the worker
            # was blocked in hitl-finish-phase. Recheck after the provider
            # process has exited so the evaluator we hand to sealing is exactly
            # the public snapshot that was validated and reviewed. This also
            # catches accidental background writers during a long API/manager
            # turn instead of approving stale conformance evidence.
            # The worker-facing response intentionally contains only the
            # continuation/result payload.  The reviewed workspace fingerprint
            # belongs to the runtime's phase result, or to the durable pending
            # command when this completion is being recovered after restart.
            reviewed_approval = runtime.phase_finish_result() or {}
            if not reviewed_approval.get("workspace_fingerprint"):
                reviewed_approval = (
                    self._initial_stage_request(RULE_MAKER_STAGE)
                    or reviewed_approval
                )
            approved_response = runtime.resolved_worker_response() or {}
            if scoring_handler is None:
                reviewed_scope = reviewed_approval.get("workspace_fingerprint_scope")
                if reviewed_scope is None:
                    _require_reviewed_workspace_unchanged(
                        self.work_dir,
                        str(reviewed_approval.get("workspace_fingerprint", "")),
                    )
                else:
                    _require_reviewed_workspace_unchanged(
                        self.work_dir,
                        str(reviewed_approval.get("workspace_fingerprint", "")),
                        reviewed_scope,
                    )
            self.state.complete_stage(RULE_MAKER_STAGE, True, result.get("outputs"))
            self._clear_completed_stage_planning_meeting(
                stage=RULE_MAKER_STAGE,
                rollback=rollback,
            )
            discard_completed_rollback_snapshot()
            completed = {
                **result,
                "success": True,
                "hitl": True,
                "phase": "complete",
                **(
                    {"worker_exit_warning": finish["worker_exit_warning"]}
                    if finish.get("worker_exit_warning")
                    else {}
                ),
            }
            scorer_result = approved_response.get("scorer_result")
            if not isinstance(scorer_result, dict):
                scorer_result = reviewed_approval.get("scorer_result")
            if isinstance(scorer_result, dict):
                completed["scorer"] = dict(scorer_result)
            return completed

        def launch_worker(
            worker_prompt: str,
            worker_log_prefix: str,
            *,
            record_continuation: bool,
        ) -> Dict[str, Any]:
            if record_continuation:
                runtime.register_worker_prompt(worker_prompt)
            return run_rule_maker(
                idea=idea,
                work_dir=self.work_dir,
                provider=provider,
                templates_dir=self.templates_dir,
                timeout=timeout,
                full_permissions=full_permissions,
                completion_mode="hitl_runtime",
                log_prefix=worker_log_prefix,
                include_hitl_outputs=True,
                env_extra=runtime.idea_tool_env(),
                prompt_override=worker_prompt,
            )

        try:
            resumed = self._resume_initial_worker(
                runtime,
                launch_worker,
                worker_prompt_contexts,
                rule_maker_artifact_validator,
                scoring_handler=scoring_handler,
                scoring_repair_cleanup=scoring_repair_cleanup,
                baseline_construction=baseline_construction,
                baseline_candidate_manifest=baseline_candidate_manifest,
                plan_finish_validator=plan_finish_validator,
                planning_meeting=planning_meeting,
            )
            if resumed is not None:
                result, finish = resumed
                result, finish = continue_worker_after_planning_reopens(
                    runtime=runtime,
                    launch_worker=launch_worker,
                    worker_name=RULE_MAKER_STAGE,
                    plan_log_prefix="hitl/rule_maker_hitl_plan",
                    result=result,
                    finish=finish,
                    planning_meeting=planning_meeting,
                    owner_tool_options={
                        "requires_human_approval": getattr(
                            runtime, "requires_human_plan_approval", True
                        ),
                        "plan_finish_validator": plan_finish_validator,
                        "phase_finish_validator": rule_maker_artifact_validator,
                        "allow_scoring_approval": bool(scoring_handler),
                        "scoring_handler": scoring_handler,
                        "scoring_repair_cleanup": scoring_repair_cleanup,
                        "baseline_construction": baseline_construction,
                        "baseline_candidate_manifest": baseline_candidate_manifest,
                    },
                )
                return complete_approved(result, finish) if finish.get("approved") else finalize_failed(finish or result)
            if repair_feedback:
                runtime.prepare_idea_tool_context(
                    hitl_stage="review",
                    actor=RULE_MAKER_STAGE,
                    phase_finish_validator=rule_maker_artifact_validator,
                    plan_finish_validator=plan_finish_validator,
                    worker_prompt_contexts=worker_prompt_contexts,
                    allow_scoring_approval=bool(scoring_handler),
                    scoring_handler=scoring_handler,
                    scoring_repair_cleanup=scoring_repair_cleanup,
                    baseline_construction=baseline_construction,
                    baseline_candidate_manifest=baseline_candidate_manifest,
                )
                result, finish = run_worker_with_replacements(
                    runtime=runtime,
                    launch_worker=launch_worker,
                    worker_name=RULE_MAKER_STAGE,
                    prompt=runtime.compose_worker_prompt(
                        hitl_stage="review",
                        phase_prompt=runtime.review_prompt_block(repair_feedback),
                    ),
                    log_prefix="hitl/rule_maker_hitl_initial_scoring_repair",
                    phase="review",
                )
                if finish and finish.get("approved"):
                    return complete_approved(result, finish)
                return finalize_failed(finish or result)

            return run_plan_centered_hitl_stage(
                runtime=runtime,
                actor=RULE_MAKER_STAGE,
                worker_name=RULE_MAKER_STAGE,
                worker_prompt_contexts=worker_prompt_contexts,
                phase_finish_validator=rule_maker_artifact_validator,
                launch_worker=launch_worker,
                plan_log_prefix="hitl/rule_maker_hitl_plan",
                execution_log_prefix="hitl/rule_maker_hitl_execute_1",
                on_approved=complete_approved,
                on_failed=finalize_failed,
                plan_finish_validator=plan_finish_validator,
                allow_scoring_approval=bool(scoring_handler),
                scoring_handler=scoring_handler,
                scoring_repair_cleanup=scoring_repair_cleanup,
                baseline_construction=baseline_construction,
                baseline_candidate_manifest=baseline_candidate_manifest,
                planning_meeting=planning_meeting,
                planning_meeting_factory=planning_meeting_factory,
            )

        except LocalCleanupPending:
            raise
        except HitlRunStopRequested:
            try:
                restore_failed_hitl_state()
            except Exception as restore_error:
                raise RuntimeError(
                    "HITL rule maker stopped, but its stage rollback could not complete."
                ) from restore_error
            raise
        except Exception as exc:
            print(f"❌ HITL rule maker stage failed: {exc}")
            try:
                restore_failed_hitl_state()
            except Exception as restore_error:
                print(f"⚠️  Failed to restore HITL rule maker state: {restore_error}")
                failure = {
                    "success": False,
                    "error": str(exc),
                    "rollback_error": str(restore_error),
                }
                self.state.complete_stage(RULE_MAKER_STAGE, False, failure)
                return failure
            return {
                "success": False,
                "hitl": True,
                "error": str(exc),
                "hitl_rollback_completed": True,
            }
        finally:
            runtime.clear_idea_tool_context()

    def _run_scorer(self, timeout: Optional[int],
                    idea: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Run the scorer stage (scoring mode only). Executes scoring/eval.py
        and captures the structured results into scoring/results.json. The
        trusted idea makes the staged-function integrity check fail closed.
        """
        print()
        print("─" * 80)
        print("STAGE: SCORER")
        print("─" * 80)
        print()

        self.state.start_stage(SCORER_STAGE, expected_outputs=["scoring/results.json"])
        try:
            result = run_scorer(work_dir=self.work_dir, timeout=timeout,
                                idea=idea)
            result["success"] = self.state.complete_stage(SCORER_STAGE, result["success"], result)
            return result
        except Exception as e:
            print(f"❌ Scorer stage failed: {e}")
            self.state.complete_stage(SCORER_STAGE, False)
            raise

    def _sealed_dir_for(self) -> Path:
        """
        Return the sibling directory where sealed scoring files live during
        the experiment_runner stage.

        For a workspace at <workspaces>/<name>/, the sealed directory is at
        <workspaces>/.scoring_sealed/<name>/. Sealed files keep their
        relative path inside that directory (e.g. scoring/eval.py).
        """
        return sealed_dir_for(self.work_dir)

    def _seal_runner_inputs(self) -> Optional[Path]:
        """
        Move hidden scoring files out of the workspace BEFORE the runner stage.

        Returns the sealed directory path so it can be passed to
        _unseal_runner_inputs(). Returns None if nothing was sealed (e.g.,
        the rule_maker output files did not exist).

        Defense level: against an aligned-but-undisciplined runner, this is
        a hard guarantee -- the files are not in the workspace at all. Against
        an actively adversarial runner with full filesystem access, it is a
        speed bump (the runner could traverse `..` and find the sealed dir).
        Full hardening against adversarial runners requires sandboxing
        (deferred to v1.0).
        """
        return seal_scoring_files(self.work_dir)

    def _unseal_runner_inputs(self, sealed_dir: Optional[Path]) -> None:
        """
        Move sealed files back to the workspace AFTER the runner stage.

        Best-effort: logs failures but does not raise. The caller must not
        let an unseal error mask an experiment_runner failure -- this is
        always called in a finally block.
        """
        unseal_scoring_files(self.work_dir, sealed_dir)

    def _restore_rule_maker_inputs_for_initial_scoring_repair(
        self,
        sealed_dir: Optional[Path],
    ) -> None:
        """Restore the approved evaluator before reopening rule-maker review."""
        if sealed_dir is None:
            raise RuntimeError(
                "Initial rule-maker repair cannot start without a sealed evaluator."
            )

        verify_sealed_scoring_manifest(sealed_dir)
        self._unseal_runner_inputs(sealed_dir)

        if sealed_dir.exists():
            raise RuntimeError(
                "Initial rule-maker repair did not fully restore the sealed evaluator payload."
            )

        required = (
            "scoring/eval.py",
            "scoring/targets.json",
            "scoring/interface.md",
        )
        missing = [
            relative for relative in required if not (self.work_dir / relative).is_file()
        ]
        if missing:
            raise RuntimeError(
                "Initial rule-maker repair could not restore required evaluator artifacts: "
                + ", ".join(missing)
            )

    # === Bootstrap mode ====================================================
    # When bootstrap_mode=True, the workspace was produced by an earlier
    # experiment_runner whose outputs we want to retrofit a scoring protocol
    # around. The bootstrap path runs:
    #   1. workspace_manifest.build_manifest  (mechanical Pass 1)
    #   2. workspace_manifest.curate_manifest (manifest_trimmer agent, Pass 2)
    #   3. seal runtime artifacts             (results/, REPORT.md, etc.)
    #   4. rule_maker_bootstrap               (writes scoring/{interface,eval,targets,log})
    #   5. unseal runtime artifacts
    #   6. scorer                             (executes scoring/eval.py)
    # The forward-mode resource_finder, rule_maker, and experiment_runner are
    # skipped — they already ran in the original session that produced this
    # workspace.

    def run_managed_baseline_construction(
        self,
        *,
        idea: Dict[str, Any],
        provider: str,
        full_permissions: bool,
        manifest_trimmer_timeout: int,
        rule_maker_timeout: Optional[int],
        scorer_timeout: Optional[int],
    ) -> Dict[str, Any]:
        """Construct and review an evaluator for a completed Ordinary run."""
        if not self.baseline_construction:
            raise RuntimeError(
                "Managed baseline construction requires baseline_construction=True."
            )
        self._bind_task_context(idea)
        if str(self.state.state.get("workflow", "")).strip().lower() != "ordinary" or not bool(
            self.state.state.get("completed")
        ):
            raise RuntimeError(
                "Baseline construction requires a completed Ordinary research workspace."
            )

        results: Dict[str, Any] = {
            "success": False,
            "mode": "construct_baseline",
            "work_dir": str(self.work_dir),
            "stages": {},
        }
        # Keep the legacy bootstrap trimmer unchanged. Managed construction
        # uses deterministic structural candidates and assigns the semantic
        # output choice to the reviewed rule-maker plan.
        manifest_result = self._run_managed_baseline_manifest()
        results["stages"][BOOTSTRAP_MANIFEST_STAGE] = manifest_result
        if not manifest_result.get("success"):
            return results

        candidate_manifest = manifest_result["candidate_manifest"]
        candidate_paths = set(candidate_manifest.get("candidate_output_paths", []))
        sealed_outputs = self._seal_bootstrap_inputs()
        output_guard = HitlWorkspaceWriteGuard.capture_public(self.work_dir)
        scoring_result: Dict[str, Any] = {}

        def validate_bootstrap_evaluator(path: Path) -> Dict[str, Any]:
            report = validate_bootstrap_outputs(
                path,
                allowed_primary_outputs=candidate_paths,
            )
            checks = dict(report.get("checks") or {})
            missing = [
                f"scoring/{filename} is missing."
                for filename in BOOTSTRAP_OUTPUT_FILES.values()
                if not (Path(path) / "scoring" / filename).is_file()
            ]
            failed = [name for name, passed in checks.items() if passed is False]
            issues = list(missing)
            primary_output_error = str(report.get("primary_output_error") or "").strip()
            if primary_output_error:
                issues.append(primary_output_error)
            if checks.get("targets_avoid_generic_artifact_validity") is False:
                issues.append(
                    "scoring/targets.json uses the generic `artifact_validity` "
                    "property instead of a meaningful research property."
                )
            explained = {
                "primary_outputs_parse",
                "primary_outputs_are_candidates",
                "targets_avoid_generic_artifact_validity",
            }
            issues.extend(
                f"Bootstrap evaluator check failed: {name}."
                for name in failed
                if name not in explained
            )
            return {
                "valid": not issues,
                "issues": issues,
                "validation": report,
            }

        def validate_baseline_artifacts() -> Dict[str, Any]:
            integrity = output_guard.allow_only_under(
                [
                    "scoring",
                    "data/.test",
                    "plans/rule_maker_plan.md",
                ]
            )
            if not integrity.get("valid"):
                return {
                    **integrity,
                    "restart_stage": True,
                    "worker_feedback": (
                        "Runtime rejected this rule-maker invocation because it changed "
                        "the completed experiment outside the evaluator boundary."
                    ),
                }
            return {"valid": True, "issues": []}

        def validate_baseline_plan() -> Dict[str, Any]:
            integrity = output_guard.allow_only_under(
                ["plans/rule_maker_plan.md"]
            )
            if not integrity.get("valid"):
                return {
                    **integrity,
                    "restart_stage": True,
                    "worker_feedback": (
                        "Runtime rejected this rule-maker invocation because it changed "
                        "the completed experiment during planning."
                    ),
                }
            return managed_runtime._validate_living_plan_file()

        def discard_repairable_baseline_handoff() -> None:
            """Return a failed baseline score to its existing repair boundary."""
            nonlocal sealed_outputs
            runtime_state = HitlRuntimeState(self.work_dir)
            pending = runtime_state.pending_worker_command() or {}
            request_key = str(pending.get("request_key", "")).strip()
            if not request_key:
                raise RuntimeError("Baseline scoring repair has no held rule-maker request.")
            isolated = pending.get("isolated_scoring")
            scorer_result = (
                dict(isolated.get("scorer_result") or {})
                if isinstance(isolated, dict)
                else {}
            )
            refs = {
                f"refs/neurico/hitl/scoring/{request_key}",
                str(scorer_result.get("scoring_ref", "")).strip(),
            }
            for scoring_ref in refs:
                if scoring_ref:
                    delete_git_ref(self.work_dir, scoring_ref, strict=False)
            artifact_snapshot_id = (
                str(isolated.get("artifact_snapshot_id", "")).strip()
                if isinstance(isolated, dict)
                else ""
            )
            if artifact_snapshot_id:
                discard_hitl_artifact_snapshot(
                    self.work_dir,
                    artifact_snapshot_id,
                )
            runtime_state.update_pending_worker_command(
                request_key,
                isolated_scoring=None,
            )
            (self.work_dir / "scoring" / "results.json").unlink(missing_ok=True)
            if sealed_outputs is None:
                sealed_outputs = self._seal_bootstrap_inputs()
            evaluator_dir = sealed_dir_for(self.work_dir)
            unseal_scoring_files(self.work_dir, evaluator_dir)

        def score_baseline(approval: Dict[str, Any]) -> None:
            nonlocal sealed_outputs, scoring_result
            runtime = managed_runtime
            runtime_state = HitlRuntimeState(self.work_dir)
            pending = runtime_state.pending_worker_command() or {}
            request_key = str(pending.get("request_key", "")).strip()
            if not request_key:
                raise RuntimeError("Baseline scoring has no held rule-maker request.")
            isolated = pending.get("isolated_scoring")
            cached_score = isolated if isinstance(isolated, dict) else None
            evaluator_dir = sealed_dir_for(self.work_dir)
            stale_results = self.work_dir / "scoring" / "results.json"
            if cached_score and cached_score.get("status") == "scored":
                scoring_result = dict(cached_score.get("scorer_result") or {})
                if not scoring_result:
                    raise RuntimeError("Persisted baseline scoring handoff is incomplete.")
                artifact_snapshot_id = str(
                    cached_score.get("artifact_snapshot_id") or ""
                ).strip()
                if artifact_snapshot_id:
                    validate_hitl_artifact_snapshot(
                        self.work_dir,
                        artifact_snapshot_id,
                        source_checkpoint_sha=str(
                            cached_score.get("source_checkpoint_sha") or ""
                        ).strip(),
                    )
            else:
                reviewed = scoring_source_workspace_fingerprint(pending, cached_score)
                reviewed_scope = scoring_source_workspace_scope(pending, cached_score)
                if (
                    HitlWorkspaceWriteGuard.public_fingerprint(
                        self.work_dir,
                        scope=reviewed_scope,
                    )
                    != reviewed
                ):
                    raise RuntimeError(
                        "The baseline workspace changed after rule-maker review; refusing to score it."
                    )

                evaluator_dir = seal_scoring_files(self.work_dir)
                if evaluator_dir is None:
                    raise RuntimeError("Baseline scoring has no evaluator payload.")
                self._unseal_bootstrap_inputs(sealed_outputs)
                sealed_outputs = None
                stale_results.unlink(missing_ok=True)
                reviewed = HitlWorkspaceWriteGuard.public_fingerprint(
                    self.work_dir,
                    scope=reviewed_scope,
                )
                from core.autoresearch import CheckpointManager

                source_sha = str(
                    (cached_score or {}).get("source_checkpoint_sha", "")
                ).strip()
                if not source_sha:
                    source_sha = CheckpointManager(self.work_dir).create_checkpoint(
                        "Managed baseline before isolated scoring"
                    ).sha
                artifact_snapshot_id, _ = prepare_isolated_scoring_artifacts(
                    work_dir=self.work_dir,
                    runtime_state=runtime_state,
                    request_key=request_key,
                    source_checkpoint_sha=source_sha,
                    source_workspace_fingerprint=reviewed,
                    source_workspace_fingerprint_scope=reviewed_scope,
                    cached_score=cached_score,
                )
                self.state.start_stage(SCORER_STAGE)
                try:
                    scoring_result = run_isolated_scorer(
                        work_dir=self.work_dir,
                        source_sha=source_sha,
                        sealed_dir=evaluator_dir,
                        scorer=lambda scorer_work_dir: run_scorer(
                            work_dir=scorer_work_dir,
                            timeout=scorer_timeout,
                            idea=idea,
                        ),
                        temporary_ref=f"refs/neurico/hitl/scoring/{request_key}",
                        artifact_snapshot_id=artifact_snapshot_id,
                    )
                    self.state.complete_stage(
                        SCORER_STAGE,
                        isinstance(scoring_result.get("results"), dict),
                        scoring_result,
                    )
                except Exception as exc:
                    check_scoring_interruption(self.work_dir)
                    scoring_result = {
                        "success": False,
                        "error": f"Runtime isolated scorer failed: {exc}",
                    }
                    self.state.complete_stage(SCORER_STAGE, False, scoring_result)
                runtime_state.update_pending_worker_command(
                    request_key,
                    isolated_scoring={
                        "status": "scored",
                        "source_checkpoint_sha": source_sha,
                        "scored_checkpoint_sha": str(
                            scoring_result.get("scored_checkpoint_sha", "")
                        ).strip(),
                        "scorer_result": scoring_result,
                        **(
                            {"artifact_snapshot_id": artifact_snapshot_id}
                            if artifact_snapshot_id
                            else {}
                        ),
                    },
                )

            def finalize_review(review: Dict[str, Any]) -> Dict[str, Any]:
                nonlocal sealed_outputs
                approved = review["status"] == "approved"
                record = runtime.log_baseline_construction_decision(
                    scoring_review_idea_id=str(
                        approval.get("scoring_review_idea_id", "")
                    ),
                    approved=approved,
                    context=str(review["context"]),
                    manager_feedback=str(review.get("manager_feedback", "")),
                )
                if approved:
                    runtime.set_scoring_result(dict(scoring_result))
                    return {
                        **review,
                        "final": True,
                        "scorer_result": dict(scoring_result),
                    }

                discard_repairable_baseline_handoff()
                return runtime.scoring_repair_response(
                    context=str(review["context"]),
                    manager_feedback=str(review["manager_feedback"]),
                    record=record,
                )

            runtime.manager.review_baseline_scoring_result(
                scorer_result=scoring_result,
                on_finalize=finalize_review,
            )

        worker_prompt_contexts = {
            phase: generate_managed_baseline_rule_maker_prompt(
                candidate_manifest,
                self.work_dir,
                self.templates_dir,
                hitl_phase=phase,
            )
            for phase in ("plan", "execution", "review")
        }
        managed_runtime = self._create_hitl_runtime(RULE_MAKER_STAGE)

        try:
            rule_result = self._run_hitl_stage_until_complete(
                stage_name=RULE_MAKER_STAGE,
                run_stage=lambda: self._run_rule_maker_hitl(
                    idea=idea,
                    provider=provider,
                    timeout=rule_maker_timeout,
                    full_permissions=full_permissions,
                    worker_prompt_contexts=worker_prompt_contexts,
                    artifact_validator=validate_baseline_artifacts,
                    plan_finish_validator=validate_baseline_plan,
                    scoring_handler=score_baseline,
                    scoring_repair_cleanup=discard_repairable_baseline_handoff,
                    baseline_construction=True,
                    baseline_candidate_manifest=candidate_manifest,
                    runtime_override=managed_runtime,
                    rule_maker_output_validator=validate_bootstrap_evaluator,
                ),
            )
        except Exception:
            if sealed_outputs is not None:
                self._unseal_bootstrap_inputs(sealed_outputs)
                sealed_outputs = None
            evaluator_dir = sealed_dir_for(self.work_dir)
            if evaluator_dir.exists():
                unseal_scoring_files(self.work_dir, evaluator_dir)
            raise
        finally:
            managed_runtime.clear_idea_tool_context()

        results["stages"][RULE_MAKER_STAGE] = rule_result
        results["stages"][SCORER_STAGE] = dict(scoring_result)
        results["success"] = bool(
            rule_result.get("success")
            and isinstance(scoring_result.get("results"), dict)
        )
        if not results["success"] and sealed_outputs is not None:
            self._unseal_bootstrap_inputs(sealed_outputs)
        return results

    def _run_managed_baseline_manifest(self) -> Dict[str, Any]:
        """Persist deterministic output candidates for Construct baseline only."""
        print()
        print("=" * 80)
        print(f"STAGE: {BOOTSTRAP_MANIFEST_STAGE}")
        print("=" * 80)
        relative_path = ".neurico/baseline_candidate_manifest.json"
        self.state.start_stage(
            BOOTSTRAP_MANIFEST_STAGE,
            expected_outputs=[relative_path],
        )
        try:
            raw_manifest = build_manifest(self.work_dir)
            candidate_manifest = build_baseline_candidate_manifest(raw_manifest)
            candidates = candidate_manifest.get("candidate_outputs", [])
            if not candidates:
                raise RuntimeError(
                    "The completed Ordinary workspace has no mechanically identifiable "
                    "experiment output for baseline construction."
                )
            manifest_path = self.work_dir / relative_path
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            manifest_path.write_text(
                json.dumps(candidate_manifest, indent=2),
                encoding="utf-8",
            )
            outputs = {
                "candidate_manifest_path": str(manifest_path),
                "curation": "mechanical_candidates",
                "candidate_count": len(candidates),
            }
            success = self.state.complete_stage(
                BOOTSTRAP_MANIFEST_STAGE,
                success=True,
                outputs=outputs,
            )
            print(
                f"📐 Mechanical baseline candidates: {len(candidates)} "
                "(semantic selection deferred to the rule maker)"
            )
            return {
                "success": success,
                "candidate_manifest": candidate_manifest,
                **outputs,
            }
        except Exception as exc:
            error = str(exc)
            print(f"❌ Baseline candidate manifest error: {error}")
            self.state.complete_stage(
                BOOTSTRAP_MANIFEST_STAGE,
                success=False,
                outputs={"error": error},
            )
            return {"success": False, "error": error}

    def _run_bootstrap_pipeline(
        self,
        idea: Dict[str, Any],
        provider: str,
        full_permissions: bool,
        manifest_trimmer_timeout: int,
        rule_maker_timeout: int,
        scorer_timeout: int,
    ) -> Dict[str, Any]:
        """Top-level driver for bootstrap_mode pipelines."""
        print()
        print("=" * 80)
        print("MULTI-AGENT RESEARCH PIPELINE  (BOOTSTRAP MODE)")
        print("=" * 80)
        print(f"Work directory: {self.work_dir}")
        print(f"Provider: {provider}")
        print(f"Manifest trimmer timeout: {manifest_trimmer_timeout}s")
        print(f"Rule maker timeout: {rule_maker_timeout}s")
        print(f"Scorer timeout: {scorer_timeout}s")
        print("=" * 80)

        results: Dict[str, Any] = {
            "work_dir": str(self.work_dir),
            "provider": provider,
            "stages": {},
            "success": False,
        }

        # STAGE B1: Workspace manifest (Pass 1 mechanical + Pass 2 trimmer agent).
        manifest_result = self._run_bootstrap_manifest(
            provider=provider,
            full_permissions=full_permissions,
            manifest_trimmer_timeout=manifest_trimmer_timeout,
        )
        results["stages"][BOOTSTRAP_MANIFEST_STAGE] = manifest_result
        if not manifest_result.get("success"):
            print()
            print("⚠️  Bootstrap manifest stage failed -- aborting.")
            return results

        curated_manifest = manifest_result["curated_manifest"]

        # STAGE B2: Seal runtime artifacts so the bootstrap rule_maker cannot
        # peek at values that would bias target choice. The finally block
        # restores them even if the rule_maker crashes, so the scorer can run.
        sealed_dir = self._seal_bootstrap_inputs()
        try:
            results["stages"][BOOTSTRAP_RULE_MAKER_STAGE] = self._run_bootstrap_rule_maker(
                curated_manifest=curated_manifest,
                provider=provider,
                timeout=rule_maker_timeout,
                full_permissions=full_permissions,
            )
        finally:
            self._unseal_bootstrap_inputs(sealed_dir)

        if not results["stages"][BOOTSTRAP_RULE_MAKER_STAGE].get("success"):
            print()
            print("⚠️  Bootstrap rule_maker stage failed -- aborting before scorer.")
            return results

        # STAGE B3: Scorer (executes scoring/eval.py against the existing artifacts).
        results["stages"][SCORER_STAGE] = self._run_scorer(
            timeout=scorer_timeout, idea=idea)

        scorer_ok = results["stages"][SCORER_STAGE].get("success", False)
        if scorer_ok:
            print()
            print("🎉 BOOTSTRAP PIPELINE COMPLETED SUCCESSFULLY!")
            self.state.mark_completed()
            results["success"] = True
        else:
            print()
            print("⚠️  Scorer stage failed.")
        return results

    def _run_bootstrap_manifest(
        self,
        provider: str,
        full_permissions: bool,
        manifest_trimmer_timeout: int,
    ) -> Dict[str, Any]:
        """
        Run Pass 1 (mechanical) + Pass 2 (manifest_trimmer agent) and persist
        the curated manifest to .neurico/bootstrap_curated_manifest.json.

        Returns a dict with success, curated_manifest (the in-memory result),
        and curated_path (the on-disk artifact for reproducibility).
        """
        print()
        print("=" * 80)
        print(f"STAGE: {BOOTSTRAP_MANIFEST_STAGE}")
        print("=" * 80)
        self.state.start_stage(
            BOOTSTRAP_MANIFEST_STAGE,
            expected_outputs=[".neurico/bootstrap_curated_manifest.json"],
        )

        try:
            raw_manifest = build_manifest(self.work_dir)
            print(
                f"📐 Pass 1 (mechanical): {len(raw_manifest['files'])} files indexed, "
                f"{len(raw_manifest['python_signatures'])} python signatures, "
                f"{len(raw_manifest['json_schemas'])} JSON schemas"
            )

            trimmer = make_trimmer_callable(
                provider=provider,
                templates_dir=self.templates_dir,
                timeout=manifest_trimmer_timeout,
                full_permissions=full_permissions,
            )
            curated = curate_manifest(
                raw_manifest,
                self.work_dir,
                trimmer,
                max_retries=3,
                verbose=True,
            )
            print(f"📐 Pass 2 (agent curation): {curated.get('curation')}")

            curated_path = self.work_dir / ".neurico" / "bootstrap_curated_manifest.json"
            curated_path.parent.mkdir(parents=True, exist_ok=True)
            curated_path.write_text(
                json.dumps(curated, indent=2),
                encoding="utf-8",
            )

            # Both 'trimmer_agent' and 'mechanical_fallback' are acceptable
            # outcomes -- the fallback path exists precisely so a flaky trimmer
            # agent does not crash the bootstrap pipeline. The rule_maker can
            # operate on the raw mechanical manifest in degraded mode.
            curation_mode = curated.get("curation")
            success = curation_mode in ("trimmer_agent", "mechanical_fallback")
            if curation_mode == "mechanical_fallback":
                fb_reason = curated.get("curation_fallback_reason")
                print(
                    "⚠️  Trimmer agent exhausted retries -- proceeding on the "
                    "raw mechanical manifest. The rule_maker may see broader "
                    "workspace structure than usual."
                )
                if fb_reason:
                    print(f"    Last error: {fb_reason}")
            outputs = {
                "curated_path": str(curated_path),
                "curation": curation_mode,
                "curation_fallback_reason": curated.get("curation_fallback_reason"),
                "task_shape": curated.get("task_shape"),
                "intent_summary": curated.get("intent_summary"),
                "output_description": curated.get("output_description"),
            }
            success = self.state.complete_stage(
                BOOTSTRAP_MANIFEST_STAGE, success=success, outputs=outputs
            )
            return {
                "success": success,
                "curated_manifest": curated,
                **outputs,
            }
        except Exception as e:
            print(f"❌ Bootstrap manifest stage error: {e}")
            self.state.complete_stage(
                BOOTSTRAP_MANIFEST_STAGE, success=False, outputs={"error": str(e)}
            )
            return {"success": False, "error": str(e)}

    def _run_bootstrap_rule_maker(
        self,
        curated_manifest: Dict[str, Any],
        provider: str,
        timeout: int,
        full_permissions: bool,
    ) -> Dict[str, Any]:
        """Launch the bootstrap rule_maker agent."""
        print()
        print("=" * 80)
        print(f"STAGE: {BOOTSTRAP_RULE_MAKER_STAGE}")
        print("=" * 80)
        self.state.start_stage(
            BOOTSTRAP_RULE_MAKER_STAGE,
            expected_outputs=[
                "scoring/interface.md",
                "scoring/eval.py",
                "scoring/targets.json",
                "scoring/rule_maker_log.md",
            ],
        )

        try:
            result = run_bootstrap_rule_maker(
                curated_manifest=curated_manifest,
                work_dir=self.work_dir,
                provider=provider,
                templates_dir=self.templates_dir,
                timeout=timeout,
                full_permissions=full_permissions,
                log_dir=self.work_dir / ".neurico" / "bootstrap_logs",
            )
            result["success"] = self.state.complete_stage(
                BOOTSTRAP_RULE_MAKER_STAGE,
                success=result.get("success", False),
                outputs={
                    "return_code": result.get("return_code"),
                    "outputs_exist": result.get("outputs_exist"),
                    "validation": result.get("validation"),
                    "transcript_file": result.get("transcript_file"),
                },
            )
            return result
        except Exception as e:
            print(f"❌ Bootstrap rule_maker stage error: {e}")
            self.state.complete_stage(
                BOOTSTRAP_RULE_MAKER_STAGE, success=False, outputs={"error": str(e)}
            )
            return {"success": False, "error": str(e)}

    def _bootstrap_sealed_dir_for(self) -> Path:
        """Sibling sealed dir for bootstrap mode."""
        return self.work_dir.parent / ".bootstrap_sealed" / self.work_dir.name

    def _seal_bootstrap_inputs(self) -> Optional[Path]:
        """
        Move runtime artifacts out of the workspace BEFORE the bootstrap
        rule_maker stage. Mirrors _seal_runner_inputs but with the inverted
        artifact set: forward mode hides scoring/* from the runner, bootstrap
        mode hides results/, REPORT.md, etc. from the rule_maker.
        """
        sealed_dir = self._bootstrap_sealed_dir_for()
        sealed_dir.mkdir(parents=True, exist_ok=True)

        moved: List[str] = []
        for rel in BOOTSTRAP_SEALED_PATHS:
            src = self.work_dir / rel
            if not src.exists():
                continue
            dst = sealed_dir / rel
            if dst.exists():
                if dst.is_dir():
                    shutil.rmtree(dst)
                else:
                    dst.unlink()
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            moved.append(rel)

        if not moved:
            try:
                sealed_dir.rmdir()
                sealed_dir.parent.rmdir()
            except OSError:
                pass
            print("🔒 Nothing to seal (no runtime artifacts present).")
            return None

        print(f"🔒 Sealed {len(moved)} runtime artifacts to {sealed_dir}:")
        for rel in moved:
            print(f"     - {rel}")
        print(
            f"   (manual recovery if orchestrator crashes: " f"mv {sealed_dir}/* {self.work_dir}/)"
        )
        return sealed_dir

    def _unseal_bootstrap_inputs(self, sealed_dir: Optional[Path]) -> None:
        """
        Restore runtime artifacts AFTER the bootstrap rule_maker stage.

        Best-effort: logs failures but does not raise so an unseal error does
        not mask a rule_maker failure. Always called from a finally block.
        """
        if sealed_dir is None:
            return
        if not sealed_dir.exists():
            print(f"⚠️  Bootstrap sealed dir disappeared: {sealed_dir}")
            return

        restored: List[str] = []
        errors: List[str] = []
        for rel in BOOTSTRAP_SEALED_PATHS:
            src = sealed_dir / rel
            if not src.exists():
                continue
            dst = self.work_dir / rel
            try:
                if dst.exists():
                    if dst.is_dir():
                        shutil.rmtree(dst)
                    else:
                        dst.unlink()
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
                restored.append(rel)
            except OSError as e:
                errors.append(f"{rel}: {e}")

        if restored:
            print(f"🔓 Restored {len(restored)} runtime artifacts from {sealed_dir}")
        if errors:
            print(f"⚠️  Unseal errors -- sealed dir kept at {sealed_dir} for " "manual recovery:")
            for e in errors:
                print(f"     - {e}")
            return

        try:
            has_files = (
                any(p.is_file() for p in sealed_dir.rglob("*")) if sealed_dir.exists() else False
            )
            if sealed_dir.exists() and not has_files:
                shutil.rmtree(sealed_dir)
                parent = sealed_dir.parent
                try:
                    parent.rmdir()
                except OSError:
                    pass
            elif has_files:
                print(
                    f"ℹ️  Unexpected files remain in {sealed_dir}; "
                    "leaving the directory for inspection."
                )
        except OSError as e:
            print(f"⚠️  Could not clean up {sealed_dir}: {e}")

    def get_pipeline_status(self) -> Dict[str, Any]:
        """Get current pipeline execution status."""
        return {
            "current_stage": self.state.state.get("current_stage"),
            "completed": self.state.state.get("completed", False),
            "stages": self.state.state.get("stages", {}),
            "state_file": str(self.state.state_file),
        }

    def resume_pipeline(
        self,
        idea: Dict[str, Any],
        provider: str = "claude",
        pause_after_resources: bool = False,
        full_permissions: bool = True,
        use_scribe: bool = False,
    ) -> Dict[str, Any]:
        """
        Resume pipeline from last completed stage.

        Useful if pipeline was interrupted or failed mid-execution.

        Args:
            idea: Full idea specification
            provider: AI provider
            pause_after_resources: Pause for human review
            full_permissions: Allow full permissions
            use_scribe: If True, use scribe for notebook integration

        Returns:
            Pipeline execution results
        """
        print()
        print("🔄 Resuming pipeline from last state...")
        print()

        # Check what stages are already completed
        resource_finder_done = self.state.is_stage_completed("resource_finder")
        experiment_runner_done = self.state.is_stage_completed("experiment_runner")

        skip_resource_finder = resource_finder_done

        print(
            f"   Resource Finder: {'✅ Completed' if resource_finder_done else '❌ Not completed'}"
        )
        print(
            f"   Experiment Runner: {'✅ Completed' if experiment_runner_done else '❌ Not completed'}"
        )
        print()

        if resource_finder_done and experiment_runner_done:
            print("✅ All stages already completed!")
            return {"success": True, "resumed": False, "message": "Pipeline already complete"}

        # Resume from last incomplete stage
        return self.run_pipeline(
            idea=idea,
            provider=provider,
            pause_after_resources=pause_after_resources,
            skip_resource_finder=skip_resource_finder,
            full_permissions=full_permissions,
            use_scribe=use_scribe,
        )
