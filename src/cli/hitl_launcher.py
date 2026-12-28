"""Shared workspace and run-launch plumbing for HITL user interfaces."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import yaml

from core.config_loader import ConfigLoader
from core.hitl_frontier import HitlFrontierStore
from core.hitl_lock import (
    HITL_MANAGER_PROVIDERS,
    HitlWorkspaceRunActiveError,
    active_hitl_workspace_run,
    select_hitl_manager_provider,
)
from core.hitl_manager_inbox import HitlManagerInbox
from core.hitl_mode import normalize_hitl_mode
from core.hitl_planning_mode import (
    COLLABORATIVE_PLANNING_MODE,
    normalize_planning_mode_config,
    require_managed_autoresearch_planning_mode,
)
from core.hitl_paths import hitl_launch_requests_dir, hitl_launch_status_path
from core.hitl_proposal_round import (
    COLLABORATIVE_PROPOSAL_MODE,
    INDEPENDENT_RANKED_PROPOSAL_MODE,
    normalize_proposal_mode_config,
    require_managed_autoresearch_proposal_mode,
)
from core.hitl_run_control import request_hitl_run_stop
from core.hitl_util import atomic_write_json, utc_now
from core.hitl_workspace_view import HitlWorkspaceView
from core.idea_manager import IdeaManager, resolve_ideas_dir


def workspace_for_idea(project_root: Path, idea_id: str) -> Path:
    """Resolve or initialize the local workspace recorded for an idea."""
    idea_manager = IdeaManager(resolve_ideas_dir(Path(project_root)))
    idea = idea_manager.get_idea(idea_id)
    if idea is None:
        raise ValueError(f"Idea not found: {idea_id}")

    metadata = dict(idea.get("idea", {}).get("metadata", {}) or {})
    workspace_root = ConfigLoader().get_workspace_parent_dir()
    candidates: list[Path] = []
    local_workspace = str(metadata.get("local_workspace", "")).strip()
    if local_workspace:
        candidates.append(Path(local_workspace).expanduser())
    candidates.append(workspace_root / idea_id)

    for candidate in candidates:
        if candidate.is_dir():
            return candidate.resolve()

    workspace = (workspace_root / idea_id).resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    idea.setdefault("idea", {}).setdefault("metadata", {})["local_workspace"] = str(workspace)
    with idea_manager.get_idea_path(idea_id).open("w", encoding="utf-8") as handle:
        yaml.safe_dump(idea, handle, default_flow_style=False, sort_keys=False)
    return workspace


def initialize_manager_task(project_root: Path, idea_id: str, work_dir: Path) -> None:
    """Supply pre-Start manager context without refreshing an existing binding."""
    from core.hitl_runtime_state import HitlRuntimeState

    idea = IdeaManager(resolve_ideas_dir(Path(project_root))).get_idea(idea_id)
    if idea is None:
        raise ValueError(f"Idea not found: {idea_id}")
    HitlRuntimeState(work_dir).bind_task_context(idea)


class HitlRunController:
    """Launch and report one workspace-owned managed research run at a time."""

    def __init__(
        self,
        *,
        idea_id: str,
        work_dir: Path,
        project_root: Path,
        host: Any,
        interface: str,
        on_status_change: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        if interface not in {"web", "cli"}:
            raise ValueError("NeuriCo run interface must be 'web' or 'cli'.")
        self.idea_id = str(idea_id)
        self.work_dir = Path(work_dir)
        self.project_root = Path(project_root)
        self.host = host
        self.interface = interface
        self.on_status_change = on_status_change
        self._lock = threading.Lock()

    def snapshot(self) -> Dict[str, Any]:
        return HitlWorkspaceView(self.work_dir).live_status()

    def launch(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        operation = str(payload.get("operation", "research")).strip().lower()
        if operation not in {"research", "construct_baseline"}:
            raise ValueError("Choose research or AutoResearch baseline construction.")
        workflow = str(payload.get("workflow", "autoresearch")).strip().lower()
        if operation == "construct_baseline":
            workflow = "ordinary"
        elif workflow not in {"ordinary", "autoresearch"}:
            raise ValueError("Choose ordinary research or AutoResearch.")
        focus_supplied = "focused_autoresearch" in payload
        requested_focus = payload.get("focused_autoresearch", False)
        if type(requested_focus) is not bool:
            raise ValueError("Focused mode must be true or false.")
        if operation != "research" and focus_supplied:
            raise ValueError("Focused mode is supported only for research runs.")
        provider = str(payload.get("provider", "")).strip().lower()
        if provider not in HITL_MANAGER_PROVIDERS:
            raise ValueError(
                "Choose Claude, Codex or Antigravity for HITL research so the workers and manager "
                "can use the same backend."
            )
        iterations = 1
        if operation == "research" and workflow == "autoresearch":
            raw_iterations = payload.get("iterations", 1)
            try:
                iterations = int(raw_iterations)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("Iterations must be a whole number.") from exc
            if isinstance(raw_iterations, bool) or (
                isinstance(raw_iterations, float) and not raw_iterations.is_integer()
            ):
                raise ValueError("Iterations must be a whole number.")
            if not 1 <= iterations <= 100:
                raise ValueError("Iterations must be between 1 and 100.")
        from core.hitl_run_control import validate_run_time_limit

        time_limit_seconds = validate_run_time_limit(payload.get("time_limit_seconds"))
        if (
            (operation != "research" or workflow != "autoresearch")
            and time_limit_seconds is not None
        ):
            raise ValueError("A run time limit is supported only for managed AutoResearch.")
        style = "auto"
        if operation == "research":
            style = str(payload.get("paper_style", "auto")).strip().lower()
            if style not in {"auto", "neurips", "icml", "acl"}:
                raise ValueError("Choose a supported paper style.")
        from core.native_slurm import NATIVE, managed_backend
        from core.slurm_resources import ScorerResources, uses_runtime_scorer

        hitl_mode = normalize_hitl_mode(payload.get("hitl_mode")).value
        backend = managed_backend(self.work_dir, payload.get("compute_backend"))
        resources = None
        if backend == NATIVE and uses_runtime_scorer(workflow, operation):
            resources = ScorerResources.parse(payload.get("scorer_resources"))
        elif "scorer_resources" in payload:
            raise ValueError("Scoring resources require native Slurm AutoResearch or baseline construction.")
        proposal_mode_config = require_managed_autoresearch_proposal_mode(
            normalize_proposal_mode_config(
                payload.get("proposal_mode"),
                proposer_count=payload.get("proposer_count"),
                reviewer_count=payload.get("reviewer_count"),
                participant_count=payload.get("participant_count"),
                discussion_rounds=payload.get("discussion_rounds"),
            ),
            managed_autoresearch=(
                operation == "research" and workflow == "autoresearch"
            ),
        )
        planning_mode_config = require_managed_autoresearch_planning_mode(
            normalize_planning_mode_config(
                payload.get("planning_mode"),
                participant_count=payload.get("planning_participant_count"),
                discussion_rounds=payload.get("planning_discussion_rounds"),
            ),
            managed_autoresearch=(
                operation == "research" and workflow == "autoresearch"
            ),
        )

        with self._lock:
            external_owner = active_hitl_workspace_run(self.work_dir)
            if external_owner is not None:
                raise HitlWorkspaceRunActiveError(self.work_dir, external_owner)
            if HitlManagerInbox(self.work_dir).snapshot().get("active") is not None:
                raise RuntimeError(
                    "Wait for the current manager message to finish before starting research."
                )
            from core.pipeline_orchestrator import PipelineState

            PipelineState.require_compatible_workflow(self.work_dir, workflow)
            pipeline_exists = (
                self.work_dir / ".neurico" / "pipeline_state.json"
            ).is_file()
            if operation == "research":
                if pipeline_exists:
                    focused_autoresearch = PipelineState.read_focused_autoresearch(
                        self.work_dir
                    )
                    if focus_supplied and requested_focus != focused_autoresearch:
                        raise RuntimeError(
                            "This workspace already has a different focused-mode setting."
                        )
                else:
                    focused_autoresearch = requested_focus
            else:
                focused_autoresearch = False
            if operation == "construct_baseline":
                from core.hitl_autoresearch import (
                    managed_baseline_construction_eligibility,
                )

                eligibility = managed_baseline_construction_eligibility(self.work_dir)
                if not eligibility.get("available"):
                    raise RuntimeError(str(eligibility.get("reason", "")).strip())
            launch_path = hitl_launch_status_path(self.work_dir)
            if launch_path.exists():
                try:
                    launch_state = json.loads(launch_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    launch_state = {}
                saved_status = str(launch_state.get("status", "")).strip()
                if saved_status in {"starting", "running"}:
                    try:
                        launch_age = max(0.0, time.time() - launch_path.stat().st_mtime)
                    except OSError:
                        launch_age = 0.0
                    handoff_grace = 30.0 if saved_status == "starting" else 5.0
                    if launch_age < handoff_grace:
                        raise RuntimeError("Research is already starting for this workspace.")
                    stale_request_id = str(launch_state.get("request_id", "")).strip()
                    if stale_request_id:
                        requests_dir = hitl_launch_requests_dir(
                            ConfigLoader().get_workspace_parent_dir()
                        )
                        for suffix in (".json", ".json.claimed"):
                            stale_request = requests_dir / (
                                f"request.{self.idea_id}.{stale_request_id}{suffix}"
                            )
                            stale_request.unlink(missing_ok=True)
            select_hitl_manager_provider(self.work_dir, provider)
            if operation == "construct_baseline":
                mode = "continue"
            else:
                if workflow == "autoresearch":
                    from core.hitl_autoresearch import initial_publication_requires_resume

                    continuation = (
                        HitlFrontierStore(self.work_dir).exists()
                        and not initial_publication_requires_resume(self.work_dir)
                    )
                else:
                    continuation = (
                        self.work_dir / ".neurico" / "pipeline_state.json"
                    ).is_file()
                mode = "continue" if continuation else "fresh"
            request_id = uuid.uuid4().hex
            request = {
                "version": (
                    9
                    if resources
                    else 8
                    if backend != "local"
                    else 7
                    if planning_mode_config.mode == COLLABORATIVE_PLANNING_MODE
                    else 6
                    if proposal_mode_config.mode == COLLABORATIVE_PROPOSAL_MODE
                    else 5
                ),
                "request_id": request_id,
                "idea_id": self.idea_id,
                "work_dir": str(self.work_dir.resolve()),
                "project_root": str(self.project_root.resolve()),
                "provider": provider,
                "write_paper": bool(payload.get("write_paper", False)),
                "paper_style": None if style == "auto" else style,
                "github": bool(payload.get("github", False)),
                "mode": mode,
                "operation": operation,
                "workflow": workflow,
                "hitl_mode": hitl_mode,
                "compute_backend": backend,
                "proposal_mode": proposal_mode_config.mode,
                "interface": self.interface,
                "created_at": utc_now(),
            }
            if resources:
                request["scorer_resources"] = resources.to_dict()
            if proposal_mode_config.mode == INDEPENDENT_RANKED_PROPOSAL_MODE:
                request["proposer_count"] = proposal_mode_config.proposer_count
                request["reviewer_count"] = proposal_mode_config.reviewer_count
            elif proposal_mode_config.mode == COLLABORATIVE_PROPOSAL_MODE:
                request["participant_count"] = proposal_mode_config.participant_count
                request["discussion_rounds"] = proposal_mode_config.discussion_rounds
            if planning_mode_config.mode == COLLABORATIVE_PLANNING_MODE:
                request["planning_mode"] = planning_mode_config.mode
                request["planning_participant_count"] = (
                    planning_mode_config.participant_count
                )
                request["planning_discussion_rounds"] = (
                    planning_mode_config.discussion_rounds
                )
            if operation == "construct_baseline":
                request["write_paper"] = False
                request["paper_style"] = None
            else:
                request["focused_autoresearch"] = focused_autoresearch
                if workflow == "autoresearch":
                    request["iterations"] = iterations
                    request["time_limit_seconds"] = time_limit_seconds
            requests_dir = hitl_launch_requests_dir(ConfigLoader().get_workspace_parent_dir())
            requests_dir.mkdir(parents=True, exist_ok=True)
            request_path = requests_dir / f"request.{self.idea_id}.{request_id}.json"
            prepare_handoff = getattr(self.host, "prepare_run_handoff", None)
            cancel_handoff = getattr(self.host, "cancel_run_handoff", None)
            if callable(prepare_handoff):
                prepare_handoff()
            try:
                atomic_write_json(request_path, request)
                atomic_write_json(
                    hitl_launch_status_path(self.work_dir),
                    {
                        "status": "starting",
                        "request_id": request_id,
                        "created_at": request["created_at"],
                        "updated_at": request["created_at"],
                        "mode": mode,
                        "operation": operation,
                        "workflow": workflow,
                        "hitl_mode": hitl_mode,
                        "compute_backend": backend,
                        "provider": provider,
                        **(
                            {"focused_autoresearch": focused_autoresearch}
                            if operation == "research"
                            else {}
                        ),
                    },
                )
                if os.environ.get("NEURICO_HITL_DOCKER_HANDOFF") != "1":
                    log_path = self.work_dir / "logs" / "hitl_runtime.log"
                    log_path.parent.mkdir(parents=True, exist_ok=True)
                    with log_path.open("ab") as output:
                        process = subprocess.Popen(
                            [
                                sys.executable,
                                str(self.project_root / "src" / "cli" / "hitl_run_worker.py"),
                                "--request",
                                str(request_path),
                            ],
                            cwd=self.project_root,
                            stdin=subprocess.DEVNULL,
                            stdout=output,
                            stderr=subprocess.STDOUT,
                            start_new_session=True,
                            close_fds=True,
                        )
                        threading.Thread(
                            target=process.wait,
                            name=f"hitl-run-reaper-{request_id[:8]}",
                            daemon=True,
                        ).start()
            except Exception:
                request_path.unlink(missing_ok=True)
                if callable(cancel_handoff):
                    cancel_handoff()
                raise
        self._publish_status()
        return {
            "status": "accepted",
            "mode": mode,
            "operation": operation,
            "workflow": workflow,
            **(
                {"focused_autoresearch": focused_autoresearch}
                if operation == "research"
                else {}
            ),
        }

    def stop(self) -> Dict[str, Any]:
        """Request a clean stop through the workspace-owned run protocol."""
        with self._lock:
            result = request_hitl_run_stop(
                self.work_dir,
                requested_by=self.interface,
            )
        self._publish_status()
        return result

    def _publish_status(self) -> None:
        if self.on_status_change is not None:
            self.on_status_change(self.snapshot())
