"""Read-only projection of canonical HITL workspace artifacts for the web UI.

The browser never reads workspace files directly and never reconstructs research
state from SSE fragments.  This module is the one translation boundary between
the durable HITL records and a complete UI snapshot.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.hitl import HitlIdeaLog, HitlValidationError
from core.hitl_frontier import HitlFrontierError, HitlFrontierStore
from core.hitl_lock import active_hitl_workspace_run
from core.hitl_manager_history import HitlManagerHistory
from core.hitl_manager_inbox import HitlManagerInbox
from core.hitl_manager_context import HitlManagerContext
from core.hitl_paths import (
    hitl_idea_log_path,
    hitl_launch_status_path,
    hitl_run_control_dir,
    hitl_scorer_resources_path,
    hitl_run_budget_path,
    hitl_runtime_state_path,
    hitl_state_dir,
    hitl_stop_request_path,
)
from core.hitl_planning_discussion import (
    planning_discussion_task_id,
    validate_planning_discussion_shape,
    validate_planning_discussion_session_shape,
    validate_stage_planning_discussion_shape,
)
from core.hitl_planning_mode import (
    COLLABORATIVE_PLANNING_MODE,
    PENDING_PLANNING_POLICY_FIELD,
    normalize_pending_planning_policy,
)
from core.hitl_proposal_discussion import proposal_discussion_task_id
from core.hitl_proposal_round import (
    COLLABORATIVE_PROPOSAL_MODE,
    INDEPENDENT_RANKED_PROPOSAL_MODE,
    normalize_proposal_mode_config,
)
from core.hitl_whiteboard import hitl_whiteboard_path
from core.whiteboard import MAX_TIP_CONTENT_CHARS


class HitlWorkspaceViewError(RuntimeError):
    """A durable HITL artifact cannot be faithfully presented."""


def _read_object(path: Path, label: str) -> Dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise HitlWorkspaceViewError(f"Missing {label}: {path}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise HitlWorkspaceViewError(f"Unreadable {label}: {path}") from exc
    if not isinstance(value, dict):
        raise HitlWorkspaceViewError(f"{label.capitalize()} must be a JSON object: {path}")
    return value


def _as_records(value: Any, label: str) -> List[Dict[str, Any]]:
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise HitlWorkspaceViewError(f"{label} must be a list of objects.")
    return [dict(item) for item in value]


class HitlWorkspaceView:
    """Build an immutable, complete UI snapshot from one HITL workspace."""

    def __init__(self, work_dir: Path):
        self.work_dir = Path(work_dir)
        self.root = hitl_state_dir(self.work_dir)
        self._interface_revision: Optional[tuple[Any, ...]] = None
        self._interface_projection: Optional[Dict[str, Any]] = None
        self._idea_revision: Optional[tuple[int, int, int]] = None
        self._projected_ideas: Optional[List[Dict[str, Any]]] = None

    def snapshot(self) -> Dict[str, Any]:
        if not self.root.is_dir():
            raise HitlWorkspaceViewError(f"This workspace has no HITL state at {self.root}.")
        ideas = self._ideas()
        nodes, attempts, frontier = self._frontier()
        whiteboard = self._whiteboard()
        research = self._research_state()
        runtime = self._runtime_state()
        launch_status = self._launch_status()
        inbox = self._inbox(runtime)
        conversation = self._conversation(inbox)
        notifications = self._notifications(runtime, ideas, launch_status)
        return {
            "workspace": self.work_dir.name,
            "autoresearch": self._autoresearch_status(),
            "live": self._live_status(runtime),
            "conversation": conversation,
            "notifications": notifications,
            "inbox": inbox,
            "research": research,
            "ideas": ideas,
            "frontier": frontier,
            "nodes": nodes,
            "attempts": attempts,
            "whiteboard": whiteboard,
            "activity": self._activity(ideas, nodes, attempts, whiteboard),
            "context": self._context(),
        }

    def live_status(self) -> Dict[str, Any]:
        """Project the durable workflow into one interface-neutral live status."""
        runtime = self._runtime_state()
        return self._live_status(runtime)

    def pending_request(self) -> Optional[Dict[str, Any]]:
        """Return the currently actionable request from durable workspace state."""
        request = self._inbox(self._runtime_state()).get("pending_request")
        return dict(request) if isinstance(request, dict) else None

    def notifications(self) -> List[Dict[str, Any]]:
        """Return the shared, user-facing projection of durable interface events."""
        runtime = self._runtime_state()
        return self._notifications(runtime, self._ideas(), self._launch_status())

    def interface_projection(self) -> Dict[str, Any]:
        """Return cached live status and notifications for passive UI refreshes."""
        owner = active_hitl_workspace_run(self.work_dir)
        idea_revision = self._path_revision(hitl_idea_log_path(self.work_dir))
        revision = (
            self._path_revision(hitl_runtime_state_path(self.work_dir)),
            self._path_revision(self.work_dir / ".neurico" / "pipeline_state.json"),
            self._path_revision(hitl_launch_status_path(self.work_dir)),
            self._path_revision(hitl_run_control_dir(self.work_dir)),
            self._path_revision(hitl_run_control_dir(self.work_dir) / "compute.json"),
            self._path_revision(hitl_scorer_resources_path(self.work_dir)),
            self._path_revision(self.root / "manager" / "inbox.json"),
            idea_revision,
            self._path_revision(self.root / "autoresearch_state.json"),
            json.dumps(owner, sort_keys=True) if owner is not None else "",
        )
        if revision == self._interface_revision and self._interface_projection is not None:
            return {
                "live": dict(self._interface_projection["live"]),
                "notifications": [
                    dict(record) for record in self._interface_projection["notifications"]
                ],
            }

        runtime = self._runtime_state()
        if idea_revision != self._idea_revision or self._projected_ideas is None:
            self._projected_ideas = self._ideas()
            self._idea_revision = idea_revision
        projection = {
            "live": self._live_status(runtime, owner=owner, owner_checked=True),
            "notifications": self._notifications(
                runtime,
                self._projected_ideas,
                self._launch_status(),
            ),
        }
        self._interface_revision = revision
        self._interface_projection = projection
        return {
            "live": dict(projection["live"]),
            "notifications": [dict(record) for record in projection["notifications"]],
        }

    @staticmethod
    def _path_revision(path: Path) -> Optional[tuple[int, int, int]]:
        try:
            stat = path.stat()
        except FileNotFoundError:
            return None
        except OSError:
            return None
        return stat.st_ino, stat.st_mtime_ns, stat.st_size

    def _runtime_state(self) -> Dict[str, Any]:
        path = hitl_runtime_state_path(self.work_dir)
        return _read_object(path, "HITL runtime state") if path.exists() else {}

    def _launch_status(self) -> Dict[str, Any]:
        path = hitl_launch_status_path(self.work_dir)
        return _read_object(path, "HITL launch status") if path.exists() else {}

    @staticmethod
    def _record_timestamp(record: Any) -> str:
        if not isinstance(record, dict):
            return ""
        for key in (
            "updated_at",
            "resolved_at",
            "decision_recorded_at",
            "created_at",
            "started_at",
        ):
            value = str(record.get(key, "")).strip()
            if value:
                return value
        return ""

    @staticmethod
    def _phase_start_timestamp(record: Any) -> str:
        if not isinstance(record, dict):
            return ""
        for key in ("started_at", "created_at", "updated_at", "resolved_at"):
            value = str(record.get(key, "")).strip()
            if value:
                return value
        return ""

    @staticmethod
    def _workflow_token(value: Any) -> str:
        token = str(value or "").strip()
        return "" if token.lower() in {"none", "null"} else token

    @staticmethod
    def _parse_timestamp(value: Any) -> Optional[datetime]:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    def _latest_phase_event(
        self,
        runtime: Dict[str, Any],
        run_started_at: str,
    ) -> Dict[str, Any]:
        """Return the latest visible phase transition from the current durable run."""
        run_start = self._parse_timestamp(run_started_at)
        events = runtime.get("interface_events", [])
        if not isinstance(events, list):
            return {}
        for event in reversed(events):
            if not isinstance(event, dict) or event.get("kind") != "phase_transition":
                continue
            if self._retired_run_event(event):
                continue
            if str(event.get("activity", "")).strip() == "revising":
                continue
            created_at = self._parse_timestamp(event.get("created_at"))
            if run_start is not None and (created_at is None or created_at < run_start):
                continue
            return event
        return {}

    @classmethod
    def _retired_run_event(cls, event: Dict[str, Any]) -> bool:
        return cls._workflow_token(event.get("stage")) == "research" and cls._workflow_token(
            event.get("phase")
        ) in {"starting", "completed", "stopped"}

    @staticmethod
    def _stage_label(stage: str) -> str:
        labels = {
            "resource_finder": "Resource finding",
            "rule_maker": "Rule making",
            "experiment_runner": "Experiment",
            "paper_writer": "Paper writing",
        }
        return labels.get(stage, stage.replace("_", " ").strip().title())

    @staticmethod
    def _working_phase_label(phase: str) -> str:
        labels = {
            "proposal": "Preparing proposal",
            "plan": "Planning",
            "execution": "Executing",
            "review": "Revising",
        }
        return labels.get(phase, phase.replace("_", " ").strip().title())

    @staticmethod
    def _review_phase_label(phase: str) -> str:
        labels = {
            "proposal": "Proposal review",
            "plan": "Plan review",
            "execution": "Execution review",
            "review": "Revision review",
        }
        return labels.get(phase, f"{phase.replace('_', ' ').strip().title()} review")

    @staticmethod
    def _next_after_phase(phase: str) -> str:
        return {
            "proposal": "Review follows.",
            "plan": "Review follows.",
            "execution": "Results are reviewed next.",
            "review": "The next research step follows.",
        }.get(phase, "Research continues to the next step.")

    def _pipeline_state(self) -> Dict[str, Any]:
        path = self.work_dir / ".neurico" / "pipeline_state.json"
        return _read_object(path, "pipeline state") if path.exists() else {}

    @staticmethod
    def _ranked_proposal_status(next_action: Dict[str, Any]) -> Dict[str, Any]:
        """Derive interface progress from the authoritative nested round."""
        round_state = next_action.get("proposal_round")
        if (
            next_action.get("kind") != "prepare_proposal"
            or next_action.get("status") != "resolved"
            or not isinstance(round_state, dict)
        ):
            return {}
        try:
            config = normalize_proposal_mode_config(
                INDEPENDENT_RANKED_PROPOSAL_MODE,
                proposer_count=round_state.get("proposer_count"),
                reviewer_count=round_state.get("reviewer_count"),
            )
        except ValueError as exc:
            raise HitlWorkspaceViewError(
                f"Invalid ranked proposal round configuration: {exc}"
            ) from exc
        tasks = round_state.get("tasks")
        if not isinstance(tasks, dict):
            raise HitlWorkspaceViewError("Ranked proposal round tasks must be an object.")

        stage = str(round_state.get("stage", "")).strip()
        stages = {
            "verifying": (
                "verifier",
                int(config.proposer_count or 0),
                "Verifying proposals",
                "Independent verifiers are assessing the candidate experiments.",
                "Ranking begins after every verification is complete.",
            ),
            "reviewing": (
                "reviewer",
                int(config.reviewer_count or 0),
                "Ranking proposals",
                "Independent reviewers are ranking the verified candidates.",
                "The rankings are aggregated after every review is complete.",
            ),
        }

        def completed_for_role(role: str) -> int:
            return sum(
                1
                for task in tasks.values()
                if isinstance(task, dict)
                and task.get("role") == role
                and bool(str(task.get("result_idea_id") or "").strip())
            )

        if stage == "proposing":
            total = int(config.proposer_count or 0)
            completed = completed_for_role("proposer")
            verification_started = any(
                isinstance(task, dict) and task.get("role") == "verifier"
                for task in tasks.values()
            )
            if verification_started:
                verified = completed_for_role("verifier")
                label = "Generating and verifying proposals"
                phase_label = (
                    f"Proposals ({completed}/{total}) · "
                    f"Verifications ({verified}/{total})"
                )
                detail = (
                    "Completed proposals are verified immediately; proposal generation "
                    "and verification may overlap."
                )
                next_step = (
                    "Ranking begins after every proposal and verification is complete."
                )
            else:
                label = "Generating proposals"
                phase_label = f"{label} ({completed}/{total})"
                detail = "Independent proposers are developing candidate experiments."
                next_step = "Each completed proposal enters verification immediately."
        elif stage in stages:
            role, total, label, detail, next_step = stages[stage]
            completed = completed_for_role(role)
            phase_label = f"{label} ({completed}/{total})"
        elif stage == "manager_selection":
            total = 1
            completed = 1 if isinstance(round_state.get("selection"), dict) else 0
            label = "Recording proposal selection" if completed else "Selecting proposal"
            detail = (
                "The manager's proposal selection is being recorded."
                if completed
                else "The manager is selecting from the aggregated ranking."
            )
            next_step = "The selected proposal enters the existing admission path."
            phase_label = f"{label} ({completed}/{total})"
        elif stage == "selected":
            total = completed = 1
            label = "Proposal selected"
            detail = "The selected proposal is entering the existing admission path."
            next_step = "The existing proposal workflow continues automatically."
            phase_label = f"{label} ({completed}/{total})"
        else:
            raise HitlWorkspaceViewError(
                f"Ranked proposal round has an invalid stage: {stage or '<missing>'}."
            )
        return {
            "proposal_mode": INDEPENDENT_RANKED_PROPOSAL_MODE,
            "proposer_count": config.proposer_count,
            "reviewer_count": config.reviewer_count,
            "proposal_round_stage": stage,
            "proposal_progress": {
                "completed": completed,
                "total": total,
            },
            "title": label,
            "phase_label": phase_label,
            "detail": detail,
            "next_action": next_step,
        }

    @staticmethod
    def _collaborative_proposal_status(next_action: Dict[str, Any]) -> Dict[str, Any]:
        """Derive meeting progress from the authoritative discussion session."""

        session = next_action.get("proposal_discussion")
        if (
            next_action.get("kind") != "prepare_proposal"
            or next_action.get("status") != "resolved"
            or not isinstance(session, dict)
        ):
            return {}
        try:
            config = normalize_proposal_mode_config(
                COLLABORATIVE_PROPOSAL_MODE,
                participant_count=session.get("participant_count"),
                discussion_rounds=session.get("max_response_rounds"),
            )
        except ValueError as exc:
            raise HitlWorkspaceViewError(
                f"Invalid collaborative proposal configuration: {exc}"
            ) from exc
        tasks = session.get("tasks")
        if not isinstance(tasks, dict):
            raise HitlWorkspaceViewError(
                "Collaborative proposal discussion tasks must be an object."
            )
        participant_count = int(config.participant_count or 0)
        maximum_rounds = int(config.discussion_rounds or 0)
        round_ordinal = session.get("round_ordinal")
        if isinstance(round_ordinal, bool) or not isinstance(round_ordinal, int):
            raise HitlWorkspaceViewError(
                "Collaborative proposal discussion round must be an integer."
            )
        phase = str(session.get("phase", "")).strip()
        if (
            phase in {"initial", "opening"}
            and round_ordinal != 0
        ) or (
            phase in {"response", "decision", "final_writing", "reopen_pending"}
            and not 1 <= round_ordinal <= maximum_rounds
        ):
            raise HitlWorkspaceViewError(
                "Collaborative proposal discussion has an invalid round for its phase."
            )

        def completed(task_ids: List[str]) -> int:
            count = 0
            for task_id in task_ids:
                task = tasks.get(task_id)
                if not isinstance(task, dict):
                    raise HitlWorkspaceViewError(
                        "Collaborative proposal discussion is missing an active task."
                    )
                if bool(str(task.get("result_record_id") or "").strip()):
                    count += 1
            return count

        if phase == "initial":
            task_ids = [
                proposal_discussion_task_id(
                    "initial",
                    participant_ordinal=ordinal,
                )
                for ordinal in range(1, participant_count + 1)
            ]
            total = participant_count
            complete = completed(task_ids)
            title = "Developing initial directions"
            phase_label = f"Initial contributions ({complete}/{total})"
            detail = "Participants are independently developing possible experiments."
            next_step = "The lead opens the shared discussion after every contribution is ready."
        elif phase == "opening":
            total = 1
            complete = completed(
                [proposal_discussion_task_id("opening", participant_ordinal=1)]
            )
            title = "Opening proposal discussion"
            phase_label = f"Lead opening ({complete}/1)"
            detail = "The lead is framing the shared discussion from the initial directions."
            next_step = "The other participants respond in the first discussion round."
        elif phase == "response":
            task_ids = [
                proposal_discussion_task_id(
                    "response",
                    participant_ordinal=ordinal,
                    round_ordinal=round_ordinal,
                )
                for ordinal in range(2, participant_count + 1)
            ]
            total = participant_count - 1
            complete = completed(task_ids)
            title = f"Discussing proposal directions · Round {round_ordinal}"
            phase_label = f"Response round {round_ordinal} ({complete}/{total})"
            detail = "Participants are responding to the lead and the published meeting record."
            next_step = (
                "The lead writes the proposal after this round."
                if round_ordinal == maximum_rounds
                else "The lead decides whether to continue or write the proposal."
            )
        elif phase == "decision":
            total = 1
            complete = completed(
                [
                    proposal_discussion_task_id(
                        "decision",
                        participant_ordinal=1,
                        round_ordinal=round_ordinal,
                    )
                ]
            )
            title = "Choosing whether to continue discussion"
            phase_label = f"Lead decision after round {round_ordinal} ({complete}/1)"
            detail = "The lead is deciding whether another response round is useful."
            next_step = "Discussion continues, or the lead writes the proposal."
        elif phase == "final_writing":
            total = 1
            complete = 0
            title = "Writing final proposal"
            phase_label = "Final proposal writing"
            detail = "The lead is writing one proposal through the existing admission workflow."
            next_step = "The manager reviews the proposal next."
        elif phase == "reopen_pending":
            total = 1
            complete = 0
            title = "Reopening proposal discussion"
            phase_label = "Reopening handoff"
            detail = "Accepted manager feedback is being transferred back to the meeting."
            next_step = "The participants resume within the remaining shared round allowance."
        else:
            raise HitlWorkspaceViewError(
                "Collaborative proposal discussion has an invalid phase: "
                f"{phase or '<missing>'}."
            )
        return {
            "proposal_mode": COLLABORATIVE_PROPOSAL_MODE,
            "participant_count": config.participant_count,
            "discussion_rounds": config.discussion_rounds,
            "proposal_discussion_phase": phase,
            "discussion_round_ordinal": round_ordinal,
            "discussion_rounds_remaining": max(0, maximum_rounds - round_ordinal),
            "proposal_progress": {
                "completed": complete,
                "total": total,
            },
            "title": title,
            "phase_label": phase_label,
            "detail": detail,
            "next_action": next_step,
        }

    @staticmethod
    def _collaborative_planning_status(next_action: Dict[str, Any]) -> Dict[str, Any]:
        """Derive planning progress from the authoritative discussion session."""

        session = next_action.get("planning_discussion")
        if (
            next_action.get("kind") != "prepare_proposal"
            or next_action.get("status") != "resolved"
            or not isinstance(session, dict)
        ):
            return {}
        try:
            session = validate_planning_discussion_shape(session)
        except ValueError as exc:
            raise HitlWorkspaceViewError(
                f"Invalid collaborative planning configuration: {exc}"
            ) from exc
        shared_session = dict(session)
        shared_session.pop("candidate_attempt_id")
        shared_session.pop("admitted_proposal_idea_id")
        return HitlWorkspaceView._planning_session_status(shared_session)

    @staticmethod
    def _stage_collaborative_planning_status(
        runtime: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Derive progress for the one runtime-bound stage meeting."""

        attachment = runtime.get("stage_planning_discussion")
        if attachment is None:
            return {}
        try:
            attachment = validate_stage_planning_discussion_shape(attachment)
        except ValueError as exc:
            raise HitlWorkspaceViewError(
                f"Invalid stage collaborative planning configuration: {exc}"
            ) from exc
        status = HitlWorkspaceView._planning_session_status(attachment["session"])
        status["planning_owner"] = dict(attachment["owner"])
        return status

    @staticmethod
    def _planning_session_status(session: Dict[str, Any]) -> Dict[str, Any]:
        """Project the shared planning session without assuming its state binding."""

        try:
            session = validate_planning_discussion_session_shape(session)
        except ValueError as exc:
            raise HitlWorkspaceViewError(
                f"Invalid collaborative planning configuration: {exc}"
            ) from exc
        tasks = session["tasks"]
        participant_count = int(session["participant_count"])
        maximum_rounds = int(session["max_response_rounds"])
        round_ordinal = int(session["round_ordinal"])
        phase = str(session["phase"])

        def completed(task_ids: List[str]) -> int:
            return sum(
                1
                for task_id in task_ids
                if bool(str(tasks[task_id].get("result_record_id") or "").strip())
            )

        if phase == "initial":
            task_ids = [
                planning_discussion_task_id(
                    "initial",
                    participant_ordinal=ordinal,
                )
                for ordinal in range(1, participant_count + 1)
            ]
            total = participant_count
            complete = completed(task_ids)
            title = "Developing planning approaches"
            phase_label = f"Initial planning contributions ({complete}/{total})"
            detail = "Participants are independently developing execution approaches."
            next_step = "The lead opens the planning discussion after every contribution is ready."
        elif phase == "opening":
            total = 1
            complete = completed(
                [planning_discussion_task_id("opening", participant_ordinal=1)]
            )
            title = "Opening planning discussion"
            phase_label = f"Planning lead opening ({complete}/1)"
            detail = "The lead is framing the shared discussion from the initial approaches."
            next_step = "The other participants respond in the first planning round."
        elif phase == "response":
            task_ids = [
                planning_discussion_task_id(
                    "response",
                    participant_ordinal=ordinal,
                    round_ordinal=round_ordinal,
                )
                for ordinal in range(2, participant_count + 1)
            ]
            total = participant_count - 1
            complete = completed(task_ids)
            title = f"Discussing the execution plan · Round {round_ordinal}"
            phase_label = f"Planning response round {round_ordinal} ({complete}/{total})"
            detail = "Participants are refining the plan against the published meeting record."
            next_step = (
                "The lead writes the formal plan after this round."
                if round_ordinal == maximum_rounds
                else "The lead decides whether to continue or write the formal plan."
            )
        elif phase == "decision":
            total = 1
            complete = completed(
                [
                    planning_discussion_task_id(
                        "decision",
                        participant_ordinal=1,
                        round_ordinal=round_ordinal,
                    )
                ]
            )
            title = "Choosing whether to continue planning"
            phase_label = f"Planning lead decision after round {round_ordinal} ({complete}/1)"
            detail = "The lead is deciding whether another planning round is useful."
            next_step = "Discussion continues, or the lead writes the formal plan."
        elif phase == "final_writing":
            total = 1
            complete = 0
            title = "Writing formal plan"
            phase_label = "Formal plan writing"
            detail = "The plan owner is writing through the existing planning workflow."
            next_step = "The manager reviews the plan next."
        elif phase == "reopen_pending":
            total = 1
            complete = 0
            title = "Reopening planning discussion"
            phase_label = "Reopening planning handoff"
            detail = "Accepted manager feedback is being transferred back to the meeting."
            next_step = "Participants resume within the remaining shared round allowance."
        else:  # validate_planning_discussion_shape already rejects this.
            raise HitlWorkspaceViewError(
                f"Collaborative planning has an invalid phase: {phase or '<missing>'}."
            )
        return {
            "planning_mode": COLLABORATIVE_PLANNING_MODE,
            "planning_participant_count": participant_count,
            "planning_discussion_rounds": maximum_rounds,
            "planning_discussion_phase": phase,
            "planning_discussion_round_ordinal": round_ordinal,
            "planning_discussion_rounds_remaining": max(
                0, maximum_rounds - round_ordinal
            ),
            "planning_progress": {
                "completed": complete,
                "total": total,
            },
            "title": title,
            "phase_label": phase_label,
            "detail": detail,
            "next_action": next_step,
        }

    def _live_status(
        self,
        runtime: Dict[str, Any],
        *,
        owner: Optional[Dict[str, Any]] = None,
        owner_checked: bool = False,
    ) -> Dict[str, Any]:
        """Interpret runtime facts once for every HITL user interface."""
        from core.native_slurm import compute_state
        from core.slurm_resources import ScorerResources, uses_runtime_scorer

        compute = compute_state(self.work_dir)
        if not owner_checked:
            owner = active_hitl_workspace_run(self.work_dir)
        resource_error = ""
        submitted = (owner or {}).get("scorer_resources")
        try:
            resources = (ScorerResources.parse(submitted) if submitted is not None
                         else ScorerResources.load(self.work_dir))
        except ValueError as exc:
            # A damaged preference must not hide Stop or prevent a local run.
            resources = None
            resource_error = str(exc)
        pipeline = self._pipeline_state()
        pipeline_workflow = (
            "ordinary"
            if str(pipeline.get("workflow", "")).strip().lower() == "ordinary"
            else "autoresearch"
            if pipeline
            else ""
        )
        workflow_locked = bool(pipeline)
        pipeline_focus = pipeline.get("focused_autoresearch")
        if pipeline_focus is not None and type(pipeline_focus) is not bool:
            raise HitlWorkspaceViewError(
                "Pipeline state has an invalid focused-mode setting."
            )
        launch_status = self._launch_status() if not pipeline else {}
        transient_focus = (owner or {}).get(
            "focused_autoresearch",
            launch_status.get("focused_autoresearch", False),
        )
        if type(transient_focus) is not bool:
            transient_focus = False
        focused_autoresearch = (
            bool(pipeline_focus)
            if pipeline_focus is not None
            else bool(transient_focus)
            if not pipeline
            else False
        )
        from core.hitl_autoresearch import managed_baseline_construction_eligibility

        baseline_eligibility = managed_baseline_construction_eligibility(
            self.work_dir,
            pipeline_state=pipeline,
        )
        can_construct_baseline = bool(
            owner is None and baseline_eligibility.get("available")
        )
        pending = runtime.get("pending_worker_command")
        pending = pending if isinstance(pending, dict) else {}
        continuation = runtime.get("worker_continuation")
        continuation = continuation if isinstance(continuation, dict) else {}
        next_action = runtime.get("next_autoresearch_action")
        next_action = next_action if isinstance(next_action, dict) else {}
        ranked_proposal = self._ranked_proposal_status(next_action)
        collaborative_proposal = self._collaborative_proposal_status(next_action)
        if ranked_proposal and collaborative_proposal:
            raise HitlWorkspaceViewError(
                "Proposal preparation cannot contain ranked and collaborative state."
            )
        proposal_status = collaborative_proposal or ranked_proposal
        candidate_planning_status = self._collaborative_planning_status(next_action)
        stage_planning_status = self._stage_collaborative_planning_status(runtime)
        if candidate_planning_status and stage_planning_status:
            raise HitlWorkspaceViewError(
                "Candidate and stage planning meetings cannot be active together."
            )
        planning_status = stage_planning_status or candidate_planning_status
        pending_planning_policy = next_action.get(PENDING_PLANNING_POLICY_FIELD)
        if candidate_planning_status and pending_planning_policy is not None:
            raise HitlWorkspaceViewError(
                "Collaborative planning cannot retain pending policy after session creation."
            )
        planning_configuration: Dict[str, Any] = {}
        if planning_status:
            planning_configuration = {
                "planning_mode": planning_status["planning_mode"],
                "planning_participant_count": planning_status[
                    "planning_participant_count"
                ],
                "planning_discussion_rounds": planning_status[
                    "planning_discussion_rounds"
                ],
            }
        elif pending_planning_policy is not None:
            try:
                policy = normalize_pending_planning_policy(pending_planning_policy)
            except ValueError as exc:
                raise HitlWorkspaceViewError(
                    f"Invalid pending collaborative planning policy: {exc}"
                ) from exc
            planning_configuration = {
                "planning_mode": COLLABORATIVE_PLANNING_MODE,
                "planning_participant_count": policy["participant_count"],
                "planning_discussion_rounds": policy["discussion_rounds"],
            }
        frontier_transition = runtime.get("frontier_decision_transition")
        frontier_transition = frontier_transition if isinstance(frontier_transition, dict) else {}
        root_transition = runtime.get("initial_root_publication_transition")
        root_transition = root_transition if isinstance(root_transition, dict) else {}
        cleanup = runtime.get("rejected_whiteboard_cleanup")
        cleanup = cleanup if isinstance(cleanup, dict) else {}
        pending_status = str(pending.get("status", "")).strip()
        unresolved = pending_status in {
            "pending",
            "scoring_approval_pending",
            "scoring",
        }
        active_pending = pending if unresolved else {}
        stage = self._workflow_token(
            active_pending.get("pipeline_stage")
            or continuation.get("pipeline_stage")
            or pipeline.get("current_stage")
            or ""
        )
        phase = self._workflow_token(
            active_pending.get("hitl_stage") or continuation.get("hitl_stage") or ""
        )
        stage_label = self._stage_label(stage) if stage else ""
        phase_label = self._working_phase_label(phase) if phase else ""
        owner_request_id = str((owner or {}).get("request_id") or "").strip()
        budget_deadline_at = None
        budget_path = hitl_run_budget_path(self.work_dir)
        if owner_request_id and budget_path.exists():
            budget = _read_object(budget_path, "run budget")
            if budget.get("request_id") == owner_request_id:
                from core.hitl_run_control import HitlRunStopControl

                HitlRunStopControl._validate_budget(budget)
                budget_deadline_at = budget["deadline_at"]
        started_at = str((owner or {}).get("started_at") or "").strip()
        provider = str((owner or {}).get("provider") or "").strip()
        mode = str((owner or {}).get("mode") or "").strip()
        operation = str((owner or {}).get("operation") or "research").strip()
        workflow = str(
            pipeline_workflow
            or (owner or {}).get("workflow")
            or "autoresearch"
        ).strip().lower()
        hitl_mode = str(
            (owner or {}).get("hitl_mode")
            or active_pending.get("hitl_mode")
            or continuation.get("hitl_mode")
            or "full"
        ).strip().lower()
        latest_phase_event = self._latest_phase_event(runtime, started_at)
        latest_phase_started_at = str(latest_phase_event.get("created_at", "")).strip()
        paper_phase = bool(
            self._workflow_token(latest_phase_event.get("stage")) == "paper_writer"
            and self._workflow_token(latest_phase_event.get("phase")) == "drafting"
        )

        def projected(
            state: str,
            title: str,
            detail: str,
            *,
            next_step: str,
            record: Any = None,
            active: bool = True,
            display_stage: Optional[str] = None,
            display_phase: Optional[str] = None,
            phase_started_at: Optional[str] = None,
            workflow_stage: Optional[str] = None,
            workflow_phase: Optional[str] = None,
        ) -> Dict[str, Any]:
            visible_stage = stage_label if display_stage is None else display_stage
            visible_phase = phase_label if display_phase is None else display_phase
            label = " · ".join(part for part in (visible_stage, visible_phase) if part) or title
            result = {
                "state": state,
                "active": active,
                "can_launch": not active,
                "budget_deadline_at": budget_deadline_at if active else None,
                "can_construct_baseline": can_construct_baseline and not active,
                "title": title,
                "detail": detail,
                "stage": stage if workflow_stage is None else workflow_stage,
                "stage_label": visible_stage,
                "phase": phase if workflow_phase is None else workflow_phase,
                "phase_label": visible_phase,
                "label": label,
                "mode": mode,
                "operation": operation if operation in {"research", "construct_baseline"} else "research",
                "workflow": workflow if workflow in {"ordinary", "autoresearch"} else "autoresearch",
                "workflow_locked": workflow_locked,
                "focused_autoresearch": (
                    focused_autoresearch if operation == "research" else False
                ),
                "compute_backend": (owner or {}).get("compute_backend") or compute.get("backend", "local"),
                "slurm_jobs": compute.get("jobs", {}),
                "scorer_resources": (resources or ScorerResources()).to_dict(),
                "scorer_resources_error": resource_error,
                "scorer_summary": (
                    resources.summary() if resources and uses_runtime_scorer(workflow, operation) else ""
                ),
                "hitl_mode": hitl_mode if hitl_mode in {"full", "auto"} else "full",
                "provider": provider,
                "started_at": started_at,
                "phase_started_at": (
                    phase_started_at
                    if phase_started_at is not None
                    else latest_phase_started_at
                    or self._phase_start_timestamp(record)
                    or started_at
                ),
                "updated_at": self._record_timestamp(record),
                "next_action": next_step,
                "reason": str(record.get("reason", "")) if isinstance(record, dict) else "",
            }
            if proposal_status:
                result.update(
                    {
                        key: proposal_status[key]
                        for key in (
                            "proposal_mode",
                            "proposer_count",
                            "reviewer_count",
                            "participant_count",
                            "discussion_rounds",
                            "proposal_round_stage",
                            "proposal_discussion_phase",
                            "discussion_round_ordinal",
                            "discussion_rounds_remaining",
                            "proposal_progress",
                        )
                        if key in proposal_status
                    }
                )
            if planning_configuration:
                result.update(planning_configuration)
            if planning_status:
                result.update(
                    {
                        key: planning_status[key]
                        for key in (
                            "planning_discussion_phase",
                            "planning_discussion_round_ordinal",
                            "planning_discussion_rounds_remaining",
                            "planning_progress",
                        )
                    }
                )
            return result

        human_request = unresolved and bool(
            pending.get("human_request_record_id")
            and str(pending.get("human_request_record_id")).strip()
        )
        action_status = str(next_action.get("status", "")).strip()
        frontier_status = str(frontier_transition.get("status", "")).strip()
        root_status = str(root_transition.get("status", "")).strip()
        cleanup_pending = str(cleanup.get("status", "")).strip() == "pending"
        continuation_status = str(continuation.get("status", "")).strip()
        proposal_display_status = proposal_status
        planning_display_status = planning_status
        stage_planning_owner = (
            dict(stage_planning_status.get("planning_owner") or {})
            if stage_planning_status
            else {}
        )
        stage_planning_stage = str(
            stage_planning_owner.get("pipeline_stage", "")
        ).strip()
        planning_display_stage = (
            self._stage_label(stage_planning_stage)
            if stage_planning_stage
            else "Experiment"
        )
        stage_planning_worker_after_plan = False
        if stage_planning_status:
            expected_provenance = (
                {
                    "parent_node_id": str(
                        stage_planning_owner.get("parent_node_id", "")
                    ).strip(),
                    "attempt_id": str(
                        stage_planning_owner.get("attempt_id", "")
                    ).strip(),
                    "additional_agent_ordinal": str(
                        stage_planning_owner.get("additional_agent_ordinal", "")
                    ).strip(),
                }
                if stage_planning_owner.get("kind") == "additional_agent"
                else {}
            )
            continuation_after_plan = bool(
                continuation.get("pipeline_stage") == stage_planning_stage
                and continuation.get("actor") == stage_planning_stage
                and continuation.get("hitl_stage") in {"execution", "review"}
                and dict(continuation.get("provenance") or {})
                == expected_provenance
            )
            pending_after_plan = bool(
                active_pending.get("pipeline_stage") == stage_planning_stage
                and active_pending.get("hitl_stage") in {"execution", "review"}
                and dict(active_pending.get("provenance") or {})
                == expected_provenance
            )
            stage_planning_worker_after_plan = bool(
                continuation_after_plan or pending_after_plan
            )
            initial_stage_completed = bool(
                stage_planning_owner.get("kind") == "initial_stage"
                and (pipeline.get("stages") or {})
                .get(stage_planning_stage, {})
                .get("status")
                == "completed"
            )
            if (
                stage_planning_status.get("planning_discussion_phase")
                == "final_writing"
                and (
                    stage_planning_worker_after_plan
                    or initial_stage_completed
                )
            ):
                planning_display_status = {}
        elif (
            candidate_planning_status.get("planning_discussion_phase")
            == "final_writing"
            and (unresolved or continuation_status)
        ):
            planning_display_status = {}
        proposal_handoff_complete = bool(
            ranked_proposal.get("proposal_round_stage") == "selected"
            or collaborative_proposal.get("proposal_discussion_phase")
            == "final_writing"
        )
        if (
            proposal_handoff_complete
            and continuation_status
            and phase in {"plan", "execution", "review"}
        ):
            proposal_display_status = {}
        launch_status = self._launch_status()
        launch_state = str(launch_status.get("status", "")).strip()
        github_publication = launch_status.get("github_publication")
        github_publication = (
            github_publication if isinstance(github_publication, dict) else {}
        )
        launch_updated_at = self._parse_timestamp(
            launch_status.get("updated_at") or launch_status.get("created_at")
        )
        launch_is_recent = bool(
            launch_updated_at is not None
            and (datetime.now(timezone.utc) - launch_updated_at).total_seconds() < 30
        )
        stop_requested = bool(
            owner_request_id
            and hitl_stop_request_path(self.work_dir, owner_request_id).is_file()
        )

        if owner is None and launch_status:
            mode = str(launch_status.get("mode", mode)).strip()
            operation = str(launch_status.get("operation", operation)).strip()
            if not workflow_locked:
                workflow = str(launch_status.get("workflow", workflow)).strip().lower()
            hitl_mode = str(launch_status.get("hitl_mode", hitl_mode)).strip().lower()
            provider = str(launch_status.get("provider", provider)).strip()
            if not started_at:
                started_at = str(
                    launch_status.get("started_at")
                    or launch_status.get("created_at")
                    or ""
                ).strip()

        pending_kind = str(pending.get("kind", "")).strip()
        manager_review_kind = str(pending.get("manager_review_kind", "")).strip()

        def pending_labels() -> tuple[str, str]:
            if manager_review_kind == "initial_scoring":
                return "Scoring", "Initial result review"
            if manager_review_kind == "baseline_construction_scoring":
                return "Scoring", "Baseline review"
            if manager_review_kind == "frontier_scoring":
                return "Candidate decision", "Accept or reject"
            if manager_review_kind == "scoring_failure":
                return "Scoring", "Repair review"
            if pending_kind == "proposal":
                return "Experiment", "Proposal review"
            return stage_label, self._review_phase_label(phase) if phase else "Review"

        def durable_boundary_labels() -> tuple[str, str]:
            if unresolved:
                return pending_labels()
            if planning_display_status:
                return planning_display_stage, str(
                    planning_display_status["phase_label"]
                )
            if proposal_display_status:
                return "Experiment", str(proposal_display_status["phase_label"])
            if stage_planning_worker_after_plan:
                return planning_display_stage, self._working_phase_label(phase)
            if action_status in {"pending", "decision_recorded"}:
                kind = str(next_action.get("kind", "")).strip()
                if kind == "prune_frontier":
                    return "Frontier", (
                        "Pruning" if action_status == "pending" else "Saving prune decision"
                    )
                if kind == "select_frontier":
                    return "Frontier", (
                        "Selecting next" if action_status == "pending" else "Saving selection"
                    )
                if kind == "prepare_proposal":
                    return "Experiment", (
                        "Preparing proposal"
                        if action_status == "pending"
                        else "Starting additional agent"
                    )
            if frontier_status not in {"", "completed"}:
                return "Candidate decision", "Saving result"
            if root_status not in {"", "completed"}:
                return "Frontier", "Creating root"
            if cleanup_pending:
                return "Candidate decision", "Applying result"
            if continuation_status:
                return stage_label, self._working_phase_label(phase) if phase else "Working"
            if paper_phase:
                return "Paper writing", "Drafting"
            if stage_label:
                return stage_label, "Starting"
            return "Research", "Starting"

        has_pending_work = bool(
            unresolved
            or planning_status
            or proposal_status
            or action_status in {"pending", "decision_recorded"}
            or frontier_status not in {"", "completed"}
            or root_status not in {"", "completed"}
            or cleanup_pending
            or continuation_status
        )
        if owner is not None and stop_requested:
            return projected(
                "stopping",
                "Stopping research",
                "NeuriCo is restoring the latest saved progress.",
                next_step="The run will stop after recovery finishes.",
                record=owner,
                display_stage="Stopping",
                display_phase="Restoring progress",
            )
        if owner is None:
            if launch_state == "starting" and launch_is_recent:
                return projected(
                    "starting",
                    "Starting research",
                    "The workspace runner is taking ownership.",
                    next_step="Research will continue independently of this interface.",
                    record=launch_status,
                    display_stage="Starting",
                    display_phase="",
                )
            if launch_state in {"starting", "running"}:
                interrupted_stage, interrupted_phase = durable_boundary_labels()
                show_coordination_boundary = bool(
                    proposal_display_status or planning_display_status
                )
                return projected(
                    "interrupted",
                    "Research interrupted",
                    "The saved run no longer has an active workspace owner.",
                    next_step="Continue from the latest recoverable progress.",
                    record=launch_status,
                    active=False,
                    display_stage=(
                        interrupted_stage if show_coordination_boundary else "Interrupted"
                    ),
                    display_phase=(
                        f"{interrupted_phase} interrupted"
                        if show_coordination_boundary
                        else ""
                    ),
                )
            if launch_state == "stopped":
                exhausted = launch_status.get("reason") == "budget_exhausted"
                budget_finalization = str(
                    launch_status.get("budget_finalization", "")
                ).strip()
                if exhausted and budget_finalization == "selected_node_restored":
                    detail = (
                        "The time limit was reached and the currently selected "
                        "completed result was restored."
                    )
                    next_step = (
                        "Review the selected result, then start again with a new "
                        "time limit or no limit."
                    )
                elif exhausted and budget_finalization == "no_selected_node":
                    detail = (
                        "The time limit was reached before a completed result was "
                        "selected. Recoverable state was preserved."
                    )
                    next_step = (
                        "Start again with a new time limit or no limit to continue."
                    )
                else:
                    detail = "The run stopped and recoverable progress was preserved."
                    next_step = (
                        "Review the saved progress, then start again with a new time "
                        "limit or no limit."
                        if exhausted
                        else "Continue research when ready."
                    )
                return projected(
                    "stopped",
                    "Time budget exhausted" if exhausted else "Stopped",
                    detail,
                    next_step=next_step,
                    record=launch_status,
                    active=False,
                    display_stage="Stopped",
                    display_phase="",
                )
            if launch_state == "failed":
                return projected(
                    "failed",
                    "Unable to start",
                    str(launch_status.get("message", "")).strip() or "Research could not start.",
                    next_step="Review the issue, then try again.",
                    record=launch_status,
                    active=False,
                    display_stage="Start failed",
                    display_phase="",
                )
            if (
                launch_state == "completed"
                and github_publication.get("status") == "failed"
            ):
                publication_error = str(github_publication.get("message", "")).strip()
                detail = "Research completed locally, but GitHub publication failed."
                if publication_error:
                    detail = f"{detail} {publication_error}"
                return projected(
                    "publication_failed",
                    "GitHub publication failed",
                    detail,
                    next_step="Fix the GitHub issue, then publish the saved checkpoint again.",
                    record=launch_status,
                    active=False,
                    display_stage="Complete",
                    display_phase="GitHub publication failed",
                )
            if has_pending_work:
                if unresolved:
                    record = pending
                elif action_status in {"pending", "decision_recorded"}:
                    record = next_action
                elif frontier_status not in {"", "completed"}:
                    record = frontier_transition
                elif root_status not in {"", "completed"}:
                    record = root_transition
                elif cleanup_pending:
                    record = cleanup
                elif continuation_status:
                    record = continuation
                else:
                    record = next_action
                paused_stage, paused_phase = durable_boundary_labels()
                return projected(
                    "paused",
                    "Paused",
                    "Progress is saved.",
                    next_step="Continue when ready.",
                    record=record,
                    active=False,
                    display_stage=paused_stage,
                    display_phase=f"{paused_phase} paused" if paused_phase else "Paused",
                )
            if (
                launch_state == "completed"
                and workflow == "ordinary"
                and launch_status.get("success") is False
            ):
                completed_at = str(
                    launch_status.get("completed_at")
                    or launch_status.get("updated_at")
                    or ""
                ).strip()
                return projected(
                    "failed",
                    "Research incomplete",
                    "Ordinary research ended without completing successfully.",
                    next_step="Continue research to retry the incomplete stage.",
                    record=launch_status,
                    active=False,
                    display_stage="Incomplete",
                    display_phase="",
                    phase_started_at=completed_at,
                )
            if launch_state == "completed":
                completed_at = str(
                    launch_status.get("completed_at")
                    or launch_status.get("updated_at")
                    or ""
                ).strip()
                return projected(
                    "completed",
                    "Complete",
                    "Research is ready to inspect.",
                    next_step=(
                        "Continue research when ready."
                        if HitlFrontierStore(self.work_dir).exists()
                        else "Inspect the completed research artifacts."
                    ),
                    record=launch_status,
                    active=False,
                    display_stage="Complete",
                    display_phase="",
                    phase_started_at=completed_at,
                )
            if bool(pipeline.get("completed")):
                return projected(
                    "completed",
                    "Complete",
                    "Research is ready to inspect.",
                    next_step=(
                        "Continue research when ready."
                        if HitlFrontierStore(self.work_dir).exists()
                        else "Inspect the completed research artifacts."
                    ),
                    record=pipeline,
                    active=False,
                    display_stage="Complete",
                    display_phase="",
                    phase_started_at=str(pipeline.get("completed_at", "")),
                )
            if HitlFrontierStore(self.work_dir).exists():
                return projected(
                    "idle",
                    "Ready",
                    "Previous research is available.",
                    next_step="Continue research when ready.",
                    active=False,
                    display_stage="Ready",
                    display_phase="",
                )
            return projected(
                "idle",
                "Ready",
                "No research run has started yet.",
                next_step="Start research when ready.",
                active=False,
                display_stage="Ready",
                display_phase="",
            )

        if human_request:
            review_stage, review_phase = pending_labels()
            return projected(
                "review_needed",
                "Review needed",
                "A decision is needed to continue.",
                next_step="Open the request to approve it or provide feedback.",
                record=pending,
                display_stage=review_stage,
                display_phase=review_phase,
            )

        if pending_status == "scoring_approval_pending":
            return projected(
                "evaluating",
                "Preparing scoring",
                "The approved result is being prepared for scoring.",
                next_step="Scoring begins automatically.",
                record=pending,
                display_stage="Scoring",
                display_phase="Preparing",
            )
        if pending_status == "scoring":
            return projected(
                "evaluating",
                "Scoring",
                "Evaluating the latest result.",
                next_step="The score is reviewed next.",
                record=pending,
                display_stage="Scoring",
                display_phase="Evaluating results",
            )
        if pending_status == "pending":
            review_stage, review_phase = pending_labels()
            return projected(
                "reviewing",
                "Reviewing",
                "Checking the latest research.",
                next_step="Research continues or a decision is requested.",
                record=pending,
                display_stage=review_stage,
                display_phase=review_phase,
            )

        if planning_display_status:
            return projected(
                "researching",
                str(planning_display_status["title"]),
                str(planning_display_status["detail"]),
                next_step=str(planning_display_status["next_action"]),
                record=next_action,
                display_stage=planning_display_stage,
                display_phase=str(planning_display_status["phase_label"]),
                workflow_stage=(stage_planning_stage or None),
                workflow_phase=("plan" if stage_planning_stage else None),
            )

        if proposal_display_status:
            return projected(
                "saving"
                if proposal_display_status.get("proposal_round_stage") == "selected"
                else "researching",
                str(proposal_display_status["title"]),
                str(proposal_display_status["detail"]),
                next_step=str(proposal_display_status["next_action"]),
                record=next_action,
                display_stage="Experiment",
                display_phase=str(proposal_display_status["phase_label"]),
            )

        if (
            action_status in {"pending", "decision_recorded"}
            and not stage_planning_worker_after_plan
        ):
            action_stage, action_phase = durable_boundary_labels()
            preparing_proposal = next_action.get("kind") == "prepare_proposal"
            if action_status == "pending":
                return projected(
                    "reviewing",
                    "Preparing proposal" if preparing_proposal else "Reviewing",
                    (
                        "Checking whether more evidence is needed before proposing."
                        if preparing_proposal
                        else "Choosing the next research direction."
                    ),
                    next_step=(
                        "An additional agent runs, or proposal generation begins."
                        if preparing_proposal
                        else "Research continues from the selected direction."
                    ),
                    record=next_action,
                    display_stage=action_stage,
                    display_phase=action_phase,
                )
            return projected(
                "saving",
                "Saving progress",
                (
                    "Starting the requested additional agent."
                    if preparing_proposal
                    else "Updating the research direction."
                ),
                next_step=(
                    "Proposal preparation resumes after the agent finishes."
                    if preparing_proposal
                    else "Research continues from the selected direction."
                ),
                record=next_action,
                display_stage=action_stage,
                display_phase=action_phase,
            )

        transition = (
            frontier_transition if frontier_status not in {"", "completed"} else root_transition
        )
        transition_status = frontier_status if transition is frontier_transition else root_status
        if transition_status not in {"", "completed"}:
            transition_stage, transition_phase = durable_boundary_labels()
            return projected(
                "saving",
                "Saving progress",
                "Recording the latest research.",
                next_step="Research continues from the saved progress.",
                record=transition,
                display_stage=transition_stage,
                display_phase=transition_phase,
            )

        if cleanup_pending:
            record = cleanup
            resume_stage, resume_phase = durable_boundary_labels()
            return projected(
                "resuming",
                "Resuming",
                "Continuing from saved progress.",
                next_step="Research resumes automatically.",
                record=record,
                display_stage=resume_stage,
                display_phase=resume_phase,
            )

        if continuation_status:
            working_stage, working_phase = durable_boundary_labels()
            return projected(
                "researching",
                "Researching",
                "Working on the current research step.",
                next_step=self._next_after_phase(phase),
                record=continuation,
                display_stage=working_stage,
                display_phase=working_phase,
            )

        if paper_phase:
            return projected(
                "researching",
                "Writing paper",
                "Preparing the research paper.",
                next_step="The completed research is available when writing finishes.",
                record=latest_phase_event,
                display_stage="Paper writing",
                display_phase="Drafting",
                phase_started_at=latest_phase_started_at,
            )

        current_stage = self._workflow_token(pipeline.get("current_stage", ""))
        if current_stage:
            stage = current_stage
            stage_label = self._stage_label(stage)
            stage_record = (pipeline.get("stages") or {}).get(stage, {})
            return projected(
                "researching",
                "Researching",
                "Working on the current research step.",
                next_step="Review follows when this step is ready.",
                record=stage_record,
                display_phase="Starting",
            )

        return projected(
            "starting",
            "Starting",
            "Preparing the research.",
            next_step="Research begins shortly.",
            record=owner,
            display_stage="Research",
            display_phase="Starting",
        )

    def _autoresearch_status(self) -> Dict[str, Any]:
        has_frontier_state = HitlFrontierStore(self.work_dir).exists()
        return {
            "mode": "continue" if has_frontier_state else "fresh",
            "has_frontier_state": has_frontier_state,
        }

    @staticmethod
    def _compact_notification_text(value: Any, limit: int = 220) -> str:
        text = " ".join(str(value or "").split())
        if len(text) <= limit:
            return text
        shortened = text[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:")
        return f"{shortened or text[: limit - 1]}…"

    @staticmethod
    def _decision_option_text(idea: Dict[str, Any]) -> str:
        selected = str(idea.get("decision", "")).strip()
        if selected == "CUSTOM":
            return (
                str(idea.get("human_feedback", "")).strip()
                or str(idea.get("manager_feedback", "")).strip()
                or selected
            )
        for option in idea.get("options", []):
            if isinstance(option, str):
                option_id = option_text = option
            elif isinstance(option, dict):
                option_id = str(option.get("option_id", "")).strip()
                option_text = str(option.get("text", "")).strip()
            else:
                continue
            if selected and selected in {option_id, option_text}:
                return option_text
        return selected

    def _phase_notification(self, event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        stage = self._workflow_token(event.get("stage", ""))
        phase = self._workflow_token(event.get("phase", ""))
        activity = str(event.get("activity", "")).strip()
        if activity == "revising":
            return None
        stage_labels = {
            "research": "Research",
            "scoring": "Scoring",
            "candidate_decision": "Candidate decision",
            "frontier": "Frontier",
        }
        title = stage_labels.get(stage, self._stage_label(stage) if stage else "Research")

        special_summaries = {
            "starting": "Starting.",
            "completed": "Run completed.",
            "stopped": "Run stopped.",
            "initial_result_review": "Reviewing the initial score.",
            "accept_or_reject": "Reviewing whether to accept or reject the latest result.",
            "repair_review": "Reviewing a scoring issue.",
            "preparing": "Preparing the approved result for scoring.",
            "evaluating_results": "Evaluating the latest result.",
            "pruning": "Pruning the frontier.",
            "selecting_next": "Selecting the next research basis.",
            "saving_prune_decision": "Saving the prune decision.",
            "saving_selection": "Saving the frontier selection.",
            "saving_result": "Saving the candidate decision.",
            "creating_root": "Creating the initial frontier root.",
            "applying_result": "Applying the candidate decision.",
        }
        summary = special_summaries.get(phase, "")
        if not summary and not phase and stage == "experiment_runner" and activity == "reviewing":
            summary = "Proposal review started."
        if not summary:
            if activity == "reviewing":
                phase_label = self._review_phase_label(phase)
            elif activity == "revising":
                phase_label = (
                    "Revising" if phase == "review" else f"Revising {phase.replace('_', ' ')}"
                )
            else:
                phase_label = self._working_phase_label(phase)
            summary = f"{phase_label} started." if phase_label else "Research advanced."
        return {
            "id": str(event.get("id", "")),
            "kind": "phase",
            "created_at": str(event.get("created_at", "")),
            "tone": "neutral",
            "title": title,
            "summary": summary,
        }

    def _idea_notification(
        self,
        event: Dict[str, Any],
        idea: Dict[str, Any],
    ) -> Dict[str, Any]:
        idea_type = str(idea.get("idea_type", "")).strip()
        idea_id = str(idea.get("idea_id", "")).strip()
        if idea_type == "decision":
            title = "Decision made"
            question = self._compact_notification_text(idea.get("decision_needed"), 120)
            decision = self._compact_notification_text(self._decision_option_text(idea), 160)
            if question and decision:
                summary = f"About {question}: {decision}"
            else:
                summary = decision or question or "A research decision was recorded."
            tone = "decision"
        elif idea_type == "evidence":
            title = "Evidence recorded"
            summary = self._compact_notification_text(
                idea.get("evidence") or idea.get("context") or "New research evidence was recorded."
            )
            tone = "evidence"
        else:
            title = "Proposal generated"
            summary = self._compact_notification_text(
                idea.get("proposal")
                or idea.get("context")
                or "A new research proposal was generated."
            )
            tone = "proposal"
        return {
            "id": str(event.get("id", "")),
            "kind": "idea",
            "created_at": str(event.get("created_at", "")),
            "tone": tone,
            "title": title,
            "summary": summary,
            "idea_id": idea_id,
            "idea_type": idea_type,
        }

    def _request_notification(self, event: Dict[str, Any]) -> Dict[str, Any]:
        outcome = str(event.get("outcome", "")).strip().lower()
        summaries = {
            "approved": "Approved. Research continues.",
            "feedback": "Feedback recorded. Revision follows.",
            "rejected": "Not approved. Research continues from saved progress.",
        }
        return {
            "id": str(event.get("id", "")),
            "kind": "request",
            "created_at": str(event.get("created_at", "")),
            "tone": "resolved",
            "title": "Review resolved",
            "summary": summaries.get(outcome, "Response recorded. Research continues."),
        }

    def _launch_failure_notification(
        self,
        launch_status: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        if str(launch_status.get("status", "")).strip() != "failed":
            return None
        created_at = str(
            launch_status.get("failed_at") or launch_status.get("updated_at") or ""
        ).strip()
        request_id = str(launch_status.get("request_id", "")).strip()
        return {
            "id": f"launch_failed:{request_id or created_at}",
            "kind": "run",
            "created_at": created_at,
            "tone": "error",
            "title": "Research could not start",
            "summary": self._compact_notification_text(
                launch_status.get("message") or "Research could not start."
            ),
        }

    def _notifications(
        self,
        runtime: Dict[str, Any],
        ideas: List[Dict[str, Any]],
        launch_status: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        events = runtime.get("interface_events", [])
        if not isinstance(events, list):
            events = []
        ideas_by_id = {str(idea.get("idea_id", "")): idea for idea in ideas}
        projected: List[Dict[str, Any]] = []
        last_phase_signature: Optional[tuple[str, str]] = None
        first_phase_event = next(
            (
                event
                for event in events
                if isinstance(event, dict)
                and event.get("kind") == "phase_transition"
                and not self._retired_run_event(event)
            ),
            None,
        )
        if first_phase_event is not None and not (
            self._workflow_token(first_phase_event.get("stage")) == "research"
            and self._workflow_token(first_phase_event.get("phase")) == "starting"
        ):
            projected.append(
                {
                    "id": f"start:{first_phase_event.get('id', '')}",
                    "kind": "phase",
                    "created_at": str(first_phase_event.get("created_at", "")),
                    "tone": "phase",
                    "title": "Research",
                    "summary": "Starting.",
                }
            )
        for event in events:
            if not isinstance(event, dict):
                continue
            if event.get("kind") == "phase_transition":
                if self._retired_run_event(event):
                    continue
                notification = self._phase_notification(event)
                if notification is not None:
                    phase_signature = (
                        str(notification.get("title", "")),
                        str(notification.get("summary", "")),
                    )
                    if phase_signature == last_phase_signature:
                        continue
                    last_phase_signature = phase_signature
                    projected.append(notification)
            elif event.get("kind") == "idea_created":
                idea = ideas_by_id.get(str(event.get("idea_id", "")))
                if idea is not None:
                    projected.append(self._idea_notification(event, idea))
            elif event.get("kind") == "request_resolved":
                if bool(event.get("human_involved")):
                    projected.append(self._request_notification(event))
        launch_notification = self._launch_failure_notification(launch_status or {})
        if launch_notification is not None:
            projected.append(launch_notification)
        return sorted(projected, key=lambda item: str(item.get("created_at", "")))

    def _ideas(self) -> List[Dict[str, Any]]:
        log = HitlIdeaLog(self.work_dir)
        records = log.records()
        seen: set[str] = set()
        validated_records: List[Dict[str, Any]] = []
        for record in records:
            try:
                HitlIdeaLog.validate(
                    record,
                    existing_ids=seen,
                    existing_records=validated_records,
                )
            except HitlValidationError as exc:
                raise HitlWorkspaceViewError(
                    f"Invalid finalized HITL idea {record.get('idea_id', '<unknown>')}: {exc}"
                ) from exc
            seen.add(str(record["idea_id"]))
            validated_records.append(record)
        return records

    def _frontier(self) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
        store = HitlFrontierStore(self.work_dir)
        if not store.exists():
            return [], [], {"selected_frontier_node_sha": None, "active_frontier_node_shas": []}
        try:
            state = store.state(allow_unselected=True)
        except HitlFrontierError as exc:
            raise HitlWorkspaceViewError(str(exc)) from exc

        node_paths = sorted((self.root / "nodes").glob("*/*.json"))
        nodes: List[Dict[str, Any]] = []
        attempts: List[Dict[str, Any]] = []
        nodes_by_sha: Dict[str, Dict[str, Any]] = {}
        for path in node_paths:
            payload = _read_object(path, "frontier node")
            payload.pop("artifact_snapshot_id", None)
            node_sha = str(payload.get("node_sha", "")).strip()
            if not node_sha or node_sha != path.stem:
                raise HitlWorkspaceViewError(f"Invalid node identity in {path}")
            if node_sha in nodes_by_sha:
                raise HitlWorkspaceViewError(f"Duplicate HITL node record for {node_sha}")
            plan_path = path.with_suffix(".md")
            if not plan_path.is_file():
                raise HitlWorkspaceViewError(
                    f"Accepted HITL node is missing its saved plan: {node_sha}"
                )
            try:
                payload["plan"] = plan_path.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as exc:
                raise HitlWorkspaceViewError(
                    f"Accepted HITL node has an unreadable saved plan: {node_sha}"
                ) from exc
            payload["active"] = node_sha in state["active_frontier_node_shas"]
            payload["selected"] = node_sha == state["selected_frontier_node_sha"]
            nodes_by_sha[node_sha] = payload
            nodes.append(payload)

        for parent_dir in sorted((self.root / "nodes").glob("*")):
            attempts_dir = parent_dir / "attempts"
            if not attempts_dir.is_dir():
                continue
            parent_sha = parent_dir.name
            if parent_sha not in nodes_by_sha:
                raise HitlWorkspaceViewError(
                    f"Attempt history has no parent frontier node: {parent_sha}"
                )
            for path in sorted(attempts_dir.glob("*.json")):
                payload = _read_object(path, "frontier attempt")
                candidate = str(payload.get("node_sha", "")).strip()
                if not candidate or candidate != path.stem:
                    raise HitlWorkspaceViewError(f"Invalid attempt identity in {path}")
                if not isinstance(payload.get("accepted"), bool):
                    raise HitlWorkspaceViewError(f"Attempt accepted flag must be boolean: {path}")
                if payload["accepted"] and candidate not in nodes_by_sha:
                    raise HitlWorkspaceViewError(
                        f"Accepted attempt {candidate} is missing its frontier node record."
                    )
                payload["parent_node_sha"] = parent_sha
                attempts.append(payload)

        missing_active = [
            sha for sha in state["active_frontier_node_shas"] if sha not in nodes_by_sha
        ]
        if missing_active:
            raise HitlWorkspaceViewError(
                "Active frontier refers to missing node record(s): " + ", ".join(missing_active)
            )
        return nodes, attempts, state

    def _whiteboard(self) -> Dict[str, Any]:
        path = hitl_whiteboard_path(self.work_dir)
        if not path.exists():
            return {"tips": []}
        payload = _read_object(path, "HITL whiteboard")
        tips = _as_records(payload.get("tips", []), "HITL whiteboard tips")
        for tip in tips:
            content = str(tip.get("content", ""))
            if not str(tip.get("id", "")).strip() or not content.strip():
                raise HitlWorkspaceViewError("Every HITL whiteboard tip requires id and content.")
            if len(content) > MAX_TIP_CONTENT_CHARS:
                tip["content"] = content[:MAX_TIP_CONTENT_CHARS]
            if not isinstance(tip.get("affects", []), list) or any(
                not isinstance(value, str) for value in tip.get("affects", [])
            ):
                raise HitlWorkspaceViewError(
                    "Every HITL whiteboard tip affects field must be a list of paths."
                )
        return {"tips": tips}

    def _research_state(self) -> Dict[str, Any]:
        path = self.work_dir / ".neurico" / "research_state.json"
        if not path.exists():
            return {"narrative": "", "crux": "", "hypotheses": [], "open_questions": []}
        state = _read_object(path, "research state")
        for key in ("narrative", "crux"):
            if key in state and not isinstance(state[key], str):
                raise HitlWorkspaceViewError(f"Research state {key} must be a string.")
        for key in ("hypotheses", "experiments", "findings", "decisions"):
            if key in state:
                _as_records(state[key], f"research state {key}")
        questions = state.get("open_questions", [])
        if not isinstance(questions, list) or any(not isinstance(item, str) for item in questions):
            raise HitlWorkspaceViewError("Research state open_questions must be a list of strings.")
        return state

    def _context(self) -> Dict[str, int]:
        manager_dir = self.root / "manager"
        if not (manager_dir / "context.jsonl").exists():
            return {"used_tokens": 0, "limit_tokens": 300_000, "percent": 0}
        try:
            return HitlManagerContext(manager_dir).usage()
        except Exception as exc:
            raise HitlWorkspaceViewError("Could not read NeuriCo conversation context.") from exc

    @staticmethod
    def _artifact_timestamp(path: Path) -> str:
        try:
            return (
                datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
                .isoformat()
                .replace("+00:00", "Z")
            )
        except OSError as exc:
            raise HitlWorkspaceViewError(f"Could not read artifact timestamp: {path}") from exc

    def _activity(
        self,
        ideas: List[Dict[str, Any]],
        nodes: List[Dict[str, Any]],
        attempts: List[Dict[str, Any]],
        whiteboard: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        """Chronological activity sourced only from durable HITL artifacts."""
        activity: List[Dict[str, Any]] = [
            {
                "id": f"idea:{idea['idea_id']}",
                "kind": "idea",
                "timestamp": idea["timestamp"],
                "record": idea,
            }
            for idea in ideas
        ]
        for node in nodes:
            path = self.root / "nodes" / str(node["node_sha"]) / f"{node['node_sha']}.json"
            activity.append(
                {
                    "id": f"node:{node['node_sha']}",
                    "kind": "node",
                    "timestamp": self._artifact_timestamp(path),
                    "record": node,
                }
            )
        for attempt in attempts:
            if bool(attempt.get("accepted")):
                continue
            parent = str(attempt["parent_node_sha"])
            candidate = str(attempt["node_sha"])
            path = self.root / "nodes" / parent / "attempts" / f"{candidate}.json"
            activity.append(
                {
                    "id": f"attempt:{candidate}",
                    "kind": "attempt",
                    "timestamp": self._artifact_timestamp(path),
                    "record": attempt,
                }
            )
        for tip in whiteboard["tips"]:
            timestamp = tip.get("written_at")
            if isinstance(timestamp, (int, float)):
                timestamp = (
                    datetime.fromtimestamp(timestamp, tz=timezone.utc)
                    .isoformat()
                    .replace("+00:00", "Z")
                )
            if not isinstance(timestamp, str) or not timestamp.strip():
                timestamp = self._artifact_timestamp(hitl_whiteboard_path(self.work_dir))
            activity.append(
                {
                    "id": f"whiteboard:{tip['id']}",
                    "kind": "whiteboard",
                    "timestamp": timestamp,
                    "record": tip,
                }
            )
        return sorted(activity, key=lambda entry: str(entry["timestamp"]))

    def _conversation(self, inbox: Dict[str, Any]) -> List[Dict[str, str]]:
        manager_dir = self.root / "manager"
        path = manager_dir / "history.sqlite"
        if not path.exists():
            return []
        try:
            records = HitlManagerHistory.read_messages(manager_dir)
        except Exception as exc:
            raise HitlWorkspaceViewError("Could not read NeuriCo conversation history.") from exc
        # A request is a manager conversation turn with an additional structured
        # action surface.  Keep it in the durable transcript; the browser hides
        # that exact turn only while its request panel remains unresolved.
        del inbox
        conversation: List[Dict[str, str]] = []
        for record in records:
            content = str(record.get("content") or "").strip()
            metadata = record.get("metadata")
            if not isinstance(metadata, dict) or metadata.get("visibility") != "human":
                # Older manager hosts persisted these user-facing notices before
                # tagging them for the workspace renderer.  Recover only the
                # exact NeuriCo notice family; ordinary untagged manager context
                # remains private.
                legacy_notice = str(record.get("speaker") or "") == "manager" and any(
                    content.startswith(prefix)
                    for prefix in (
                        "NeuriCo skipped a malformed queued message",
                        "NeuriCo could not read the next queued message",
                        "NeuriCo finished without a reply",
                        "NeuriCo could not complete the conversation",
                    )
                )
                if not legacy_notice:
                    continue
                metadata = {"visibility": "human", "kind": "manager_reply"}
            if metadata.get("kind") not in {
                "human_message",
                "human_reply",
                "human_request",
                "manager_reply",
            }:
                continue
            if not content or content.lower() == "null":
                continue
            normalized = dict(record)
            normalized["content"] = content
            normalized["metadata"] = metadata
            conversation.append(normalized)
        return conversation

    def _inbox(self, runtime: Dict[str, Any]) -> Dict[str, Any]:
        try:
            payload = HitlManagerInbox(self.work_dir).snapshot()
        except Exception as exc:
            raise HitlWorkspaceViewError("Could not read the NeuriCo input state.") from exc
        queue = _as_records(payload.get("queue", []), "NeuriCo input queue")
        for entry in queue:
            if not str(entry.get("id", "")).strip() or not str(entry.get("text", "")).strip():
                raise HitlWorkspaceViewError("Every queued NeuriCo message requires id and text.")
        active_value = payload.get("active")
        active = dict(active_value) if isinstance(active_value, dict) else None
        if active is not None and (
            not str(active.get("id", "")).strip() or not str(active.get("text", "")).strip()
        ):
            raise HitlWorkspaceViewError("The active NeuriCo message requires id and text.")
        pending = runtime.get("pending_worker_command")
        pending = pending if isinstance(pending, dict) else None
        record_id = str((pending or {}).get("human_request_record_id") or "").strip()
        request = None
        if record_id:
            request_key = str(pending.get("request_key", "")).strip()
            queued_reply = payload.get("resolution_reply")
            if (
                isinstance(queued_reply, dict)
                and str(queued_reply.get("request_key", "")).strip() == request_key
            ):
                record_id = ""
        if record_id:
            request_key = str(pending.get("request_key", "")).strip()
            try:
                record = next(
                    item
                    for item in HitlManagerHistory.read_messages(self.root / "manager")
                    if str(item.get("record_id", "")) == record_id
                )
            except StopIteration as exc:
                raise HitlWorkspaceViewError(
                    "The pending request is missing its conversation record."
                ) from exc
            metadata = record.get("metadata")
            if (
                not request_key
                or not isinstance(metadata, dict)
                or metadata.get("kind") != "human_request"
                or str(metadata.get("request_key", "")) != request_key
            ):
                raise HitlWorkspaceViewError("The pending request is incomplete.")
            options = metadata.get("options")
            if not isinstance(options, list):
                raise HitlWorkspaceViewError("The pending request options are invalid.")
            request = {
                "request_key": request_key,
                "message": str(record.get("content", "")).strip(),
                "options": [
                    {"id": f"option_{index + 1}", "text": str(option)}
                    for index, option in enumerate(options)
                    if str(option).strip()
                ],
                "created_at": record.get("created_at", ""),
                "conversation_record_id": record_id,
            }
        return {"active": active, "queue": queue, "pending_request": request}
