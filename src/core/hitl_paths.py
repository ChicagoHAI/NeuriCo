"""Canonical paths for runtime-owned HITL state."""

from __future__ import annotations

from pathlib import Path, PurePosixPath


HITL_RELATIVE_ROOT = PurePosixPath(".neurico/hitl")
HITL_WHITEBOARD_RELATIVE_PATH = HITL_RELATIVE_ROOT / "whiteboard" / "whiteboard.json"
HITL_ATTEMPT_MARKER_RELATIVE_PATH = HITL_RELATIVE_ROOT / "whiteboard" / ".current_attempt"


def hitl_state_dir(work_dir: Path) -> Path:
    return Path(work_dir) / Path(HITL_RELATIVE_ROOT)


def hitl_manager_dir(work_dir: Path) -> Path:
    return hitl_state_dir(work_dir) / "manager"


def hitl_idea_log_path(work_dir: Path) -> Path:
    return hitl_state_dir(work_dir) / "idea" / "idea.jsonl"


def hitl_runtime_state_path(work_dir: Path) -> Path:
    return hitl_state_dir(work_dir) / "runtime.json"


def hitl_launch_status_path(work_dir: Path) -> Path:
    return hitl_state_dir(work_dir) / "launch.json"


def hitl_run_control_dir(work_dir: Path) -> Path:
    return hitl_state_dir(work_dir) / "control"


def hitl_scorer_resources_path(work_dir: Path) -> Path:
    return hitl_run_control_dir(work_dir) / "scorer_resources.json"


def hitl_run_budget_path(work_dir: Path) -> Path:
    return hitl_run_control_dir(work_dir) / "budget.json"


def hitl_stop_request_path(work_dir: Path, request_id: str) -> Path:
    return hitl_run_control_dir(work_dir) / f"stop.{request_id}.json"


def hitl_initial_scoring_repair_control_path(work_dir: Path) -> Path:
    return hitl_run_control_dir(work_dir) / "initial_scoring_repair.json"


def hitl_rollback_control_path(work_dir: Path) -> Path:
    return hitl_run_control_dir(work_dir) / "rollback.json"


def hitl_launch_requests_dir(workspace_root: Path) -> Path:
    return Path(workspace_root) / ".neurico" / "hitl-launch-requests"


def hitl_artifact_contract_path(work_dir: Path) -> Path:
    return hitl_state_dir(work_dir) / "artifact_contract.json"


def hitl_artifact_snapshots_dir(work_dir: Path) -> Path:
    """Private ignored-artifact snapshots retained outside Git-backed HITL state."""
    return Path(work_dir) / ".neurico" / "hitl-artifacts"


def hitl_research_state_path(work_dir: Path) -> Path:
    return Path(work_dir) / ".neurico" / "research_state.json"
