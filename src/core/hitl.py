"""
Plan-centered human-in-the-loop runtime.

HITL v1 keeps the stage worker responsible for stage work and its living plan.
Managers and humans resolve raised ideas; the stage worker receives feedback,
updates the plan, and resumes from the current workspace state.
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
import csv
import json
import logging
import os
import re
import stat
import hashlib
import http.server
import sys
import threading
import secrets
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence

from core.hitl_discussion import MAX_DISCUSSION_CONTRIBUTION_ESTIMATED_TOKENS
from core.hitl_lock import exclusive_file_lock
from core.hitl_mode import HitlMode, normalize_hitl_mode
from core.hitl_paths import (
    hitl_artifact_contract_path,
    hitl_idea_log_path,
    hitl_state_dir,
)
from core.hitl_tool_client import DECISION_SCOPES
from core.hitl_util import (
    atomic_write_json,
    atomic_write_text,
    read_jsonl_objects,
    sha256_file as _sha256_file,
    utc_now,
)

LOGGER = logging.getLogger(__name__)


PIPELINE_STAGES = {
    "resource_finder",
    "rule_maker",
    "experiment_runner",
    "scorer",
    "paper_writer",
}
HITL_WORKER_ACTORS = PIPELINE_STAGES | {
    "autoresearch_proposer",
    "comment_handler",
    "proposal_verifier",
    "proposal_reviewer",
}
HITL_STAGES = {"plan", "execution", "proposal", "review"}
LEVELS = {"A", "B", "C"}
IDEA_TYPES = {"decision", "evidence", "proposal"}
MAX_CONSECUTIVE_PROVIDER_FAILURES = 3

_WORKER_COMMAND_MODULES = {
    "hitl-slurm": "hitl_slurm.py",
    "hitl-report-idea": "hitl_report_idea.py",
    "hitl-raise-idea": "hitl_raise_idea.py",
    "hitl-view-ideas": "hitl_view_ideas.py",
    "hitl-time-budget": "hitl_time_budget.py",
    "hitl-finish-phase": "hitl_finish_phase.py",
    "hitl-resume-worker-request": "hitl_resume_worker_request.py",
    "hitl-submit-proposal": "hitl_submit_proposal.py",
    "hitl-finish-proposal-verification": "hitl_finish_proposal_verification.py",
    "hitl-finish-proposal-review": "hitl_finish_proposal_review.py",
    "hitl-finish-discussion-turn": "hitl_finish_discussion_turn.py",
    "hitl-decide-discussion": "hitl_decide_discussion.py",
    "hitl-view-discussion": "hitl_view_discussion.py",
    "hitl-reopen-discussion": "hitl_reopen_discussion.py",
    "view_current_frontier": "hitl_view_current_frontier.py",
}
_RANKED_COMMAND_PROFILES = {
    "proposal_candidate": {
        "role": "proposer",
        "actor": "autoresearch_proposer",
        "hitl_stage": "proposal",
        "round_stage": "proposing",
        "commands": {
            "hitl-view-ideas",
            "hitl-report-idea",
            "view_current_frontier",
            "hitl-submit-proposal",
        },
    },
    "proposal_verifier": {
        "role": "verifier",
        "actor": "proposal_verifier",
        "hitl_stage": "review",
        "round_stages": frozenset({"proposing", "verifying"}),
        "commands": {
            "hitl-view-ideas",
            "hitl-report-idea",
            "view_current_frontier",
            "hitl-finish-proposal-verification",
        },
    },
    "proposal_reviewer": {
        "role": "reviewer",
        "actor": "proposal_reviewer",
        "hitl_stage": "review",
        "round_stage": "reviewing",
        "commands": {
            "hitl-view-ideas",
            "hitl-report-idea",
            "view_current_frontier",
            "hitl-finish-proposal-review",
        },
    },
}
_DISCUSSION_COMMAND_PROFILES = {
    "proposal_discussion_turn": {
        "discussion_kind": "proposal",
        "actor": "autoresearch_proposer",
        "hitl_stage": "proposal",
        "discussion_phases": frozenset({"initial", "opening", "response"}),
        "commands": {
            "hitl-view-ideas",
            "hitl-report-idea",
            "view_current_frontier",
            "hitl-view-discussion",
            "hitl-finish-discussion-turn",
        },
    },
    "proposal_discussion_decision": {
        "discussion_kind": "proposal",
        "actor": "autoresearch_proposer",
        "hitl_stage": "proposal",
        "discussion_phases": frozenset({"decision"}),
        "commands": {
            "hitl-view-ideas",
            "hitl-report-idea",
            "view_current_frontier",
            "hitl-view-discussion",
            "hitl-decide-discussion",
        },
    },
    "planning_discussion_turn": {
        "discussion_kind": "planning",
        "actors": frozenset(
            {"comment_handler", "resource_finder", "rule_maker", "experiment_runner"}
        ),
        "hitl_stage": "plan",
        "discussion_phases": frozenset({"initial", "opening", "response"}),
        "commands": {
            "hitl-view-ideas",
            "hitl-report-idea",
            "hitl-view-discussion",
            "hitl-finish-discussion-turn",
        },
    },
    "planning_discussion_decision": {
        "discussion_kind": "planning",
        "actors": frozenset(
            {"comment_handler", "resource_finder", "rule_maker", "experiment_runner"}
        ),
        "hitl_stage": "plan",
        "discussion_phases": frozenset({"decision"}),
        "commands": {
            "hitl-view-ideas",
            "hitl-report-idea",
            "hitl-view-discussion",
            "hitl-decide-discussion",
        },
    },
}


def _closed_scoped_task_profile_spec(profile: Any) -> Optional[Dict[str, Any]]:
    """Return the closed scoped-task contract for one worker profile."""

    spec = _RANKED_COMMAND_PROFILES.get(str(profile).strip())
    if spec is not None:
        return {**spec, "scope_kind": "ranked"}
    spec = _DISCUSSION_COMMAND_PROFILES.get(str(profile).strip())
    if spec is not None:
        return {**spec, "scope_kind": "discussion"}
    return None


def _is_closed_scoped_task_profile(profile: Any) -> bool:
    return _closed_scoped_task_profile_spec(profile) is not None


def _parse_tool_scope_kind(value: str) -> str:
    """Classify one exact scoped-task identity without weakening either parser."""

    from core.hitl_proposal_round import parse_proposal_task_id

    try:
        parse_proposal_task_id(value)
        return "ranked"
    except ValueError:
        pass
    from core.hitl_proposal_discussion import parse_proposal_discussion_task_id

    try:
        parse_proposal_discussion_task_id(value)
        return "discussion"
    except ValueError as exc:
        raise ValueError(
            "HITL tool scope must be a validated ranked or discussion task ID."
        ) from exc


PROPOSAL_KINDS = {"exploitation", "exploration"}
EVIDENCE_IDEA_CATEGORIES = {
    "paper_finding",
    "dataset_property",
    "implementation_fact",
    "experiment_result",
    "constraint_or_risk",
    "proposal_verification",
    "proposal_review",
    "other",
}
RANKED_RESULT_EVIDENCE_CATEGORIES = {"proposal_verification", "proposal_review"}
DECISION_IDEA_CATEGORIES = {
    "dataset_choice",
    "search_strategy",
    "method_choice",
    "evaluation_choice",
    "compute_resource_choice",
    "artifact_boundary_choice",
    "other",
}
IDEA_CATEGORIES_BY_TYPE = {
    "evidence": EVIDENCE_IDEA_CATEGORIES,
    "decision": DECISION_IDEA_CATEGORIES,
}
ROUTING_OPTION_MARKERS = (
    "ask human",
    "ask manager",
    "escalate to human",
    "escalate to manager",
    "manager review",
    "human review",
)
IDEA_RECORD_FIELD_ORDER = [
    "idea_id",
    "timestamp",
    "pipeline_stage",
    "hitl_stage",
    "idea_type",
    "level",
    "actor",
    "parent_node_id",
    "attempt_id",
    "proposal_task_id",
    "discussion_turn_id",
    "premises",
    "worker_context",
    "context",
    "related_artifacts",
    "idea_category",
    "proposal_type",
    "proposal",
    "decision_needed",
    "evidence",
    "ranking",
    "options",
    "decision",
    "human_feedback",
    "manager_feedback",
    "raised",
    "worker_escalation_reason",
    "manager_escalation_reason",
]
RUNTIME_PROVENANCE_FIELDS = (
    "parent_node_id",
    "attempt_id",
    "proposal_task_id",
    "discussion_turn_id",
)


def _now() -> str:
    return utc_now(timespec="seconds")


def _provider_failure_counter_update(result: Dict[str, Any]) -> Optional[bool]:
    """Return the existing HITL provider-counter update for one launch result."""

    if "provider_process_failed" not in result:
        return None
    failed = bool(result.get("provider_process_failed"))
    if failed:
        return True
    if result.get("return_code") == 0:
        return False
    return None


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


_DECISION_SCOPE_FIELDS = ("scope", "depends_on_decisions")


def _decision_scope_metadata(
    record: Dict[str, Any], *, idea_type: Optional[str] = None
) -> Dict[str, Any]:
    metadata = {key: record[key] for key in _DECISION_SCOPE_FIELDS if key in record}
    if not metadata:
        return metadata
    if (idea_type or record.get("idea_type")) not in {"decision", "proposal"}:
        raise HitlValidationError("Scope metadata is only valid on decisions and proposals.")
    if "scope" in metadata and metadata["scope"] not in DECISION_SCOPES:
        raise HitlValidationError("Scope must be low, medium, high, or unknown.")
    if "depends_on_decisions" in metadata:
        links = metadata["depends_on_decisions"]
        if not isinstance(links, list) or any(
            not isinstance(link, str) or not link.strip() for link in links
        ):
            raise HitlValidationError("depends_on_decisions must be a list of idea IDs.")
        metadata["depends_on_decisions"] = sorted({link.strip() for link in links})
    return metadata


def _ordered_idea_record(record: Dict[str, Any]) -> Dict[str, Any]:
    ordered: Dict[str, Any] = {}
    for key in IDEA_RECORD_FIELD_ORDER:
        if key in record:
            ordered[key] = record[key]
    for key, value in record.items():
        if key not in ordered:
            ordered[key] = value
    return ordered


def _apply_runtime_provenance(
    record: Dict[str, Any],
    provenance: Optional[Dict[str, Any]],
) -> None:
    for key in RUNTIME_PROVENANCE_FIELDS:
        value = (provenance or {}).get(key)
        if value is not None and str(value).strip():
            record[key] = str(value)


def _runtime_provenance(provenance: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """Return only schema-approved runtime provenance fields."""
    return {
        key: str(value)
        for key in RUNTIME_PROVENANCE_FIELDS
        if (value := (provenance or {}).get(key)) is not None and str(value).strip()
    }


def _with_runtime_premises(
    premises: List[str],
    provenance: Optional[Dict[str, Any]],
) -> List[str]:
    """Add runtime-known causal dependencies without exposing extra log fields."""
    proposal_idea_id = str((provenance or {}).get("proposal_idea_id", "")).strip()
    return _normalize_premises([*premises, *([proposal_idea_id] if proposal_idea_id else [])])


def _as_related_artifacts(value: Any) -> List[Dict[str, str]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise HitlValidationError(
            "related_artifacts must be a list of workspace-relative artifact objects"
        )
    artifacts: List[Dict[str, str]] = []
    for index, item in enumerate(value, start=1):
        if not isinstance(item, dict):
            raise HitlValidationError(
                f"related_artifacts[{index}] must be an object with path and description"
            )
        path = str(item.get("path", "")).strip()
        description = str(item.get("description", "")).strip()
        if not path:
            raise HitlValidationError(
                f"related_artifacts[{index}].path must be a non-empty workspace-relative path"
            )
        if not description:
            raise HitlValidationError(f"related_artifacts[{index}].description must be non-empty")
        _validate_related_artifact_path(path)
        artifacts.append({"path": path, "description": description})
    return artifacts


def _validate_related_artifact_path(path: str) -> None:
    """Validate NeuriCo's HITL artifact path convention."""
    raw = str(path).strip()
    if not raw:
        raise HitlValidationError("related_artifacts[].path must be non-empty")
    if raw.startswith("/") or "\\" in raw:
        raise HitlValidationError(
            "related_artifacts[].path must be a relative POSIX path under the workspace root"
        )
    parsed = PurePosixPath(raw)
    if str(parsed) in {".", ""} or any(part in {"", ".", ".."} for part in parsed.parts):
        raise HitlValidationError(
            "related_artifacts[].path must not be empty, '.', or contain '..'"
        )


def _validate_substantive_options(
    value: Any,
    *,
    error_prefix: str,
    allow_empty: bool = False,
) -> List[Dict[str, str]]:
    if value is None:
        if allow_empty:
            return []
        raise HitlValidationError(f"{error_prefix} requires options")
    if not isinstance(value, list):
        raise HitlValidationError(f"{error_prefix} options must be a list")
    options = _normalize_options(value)
    if not options:
        if allow_empty:
            return []
        raise HitlValidationError(f"{error_prefix} requires options")
    for option in options:
        lowered = option["text"].lower()
        if any(marker in lowered for marker in ROUTING_OPTION_MARKERS):
            raise HitlValidationError(
                f"{error_prefix} options must be substantive workflow choices"
            )
    return options


def _normalize_premises(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise HitlValidationError(
            "HITL_ERROR invalid_premises\n"
            "`premises` must be a list of existing idea ids.\n"
            "Retry with repeated `--premise I<N>` values, or omit premises if no prior idea is relevant."
        )
    premises: List[str] = []
    seen = set()
    for item in value:
        premise = str(item).strip()
        if not premise:
            continue
        if not premise.startswith("I") or not premise[1:].isdigit():
            raise HitlValidationError(
                "HITL_ERROR invalid_premise_id\n"
                f"Invalid premise id: {premise}\n"
                "Retry using finalized idea ids shown by `hitl-view-ideas`, such as `--premise I3`."
            )
        if premise in seen:
            raise HitlValidationError(
                "HITL_ERROR duplicate_premise\n"
                f"Duplicate premise id: {premise}\n"
                "Retry with each premise id at most once."
            )
        seen.add(premise)
        premises.append(premise)
    return premises


def _validate_premises(premises: List[str], existing_ids: Optional[set[str]]) -> None:
    if existing_ids is None:
        return
    missing = [premise for premise in premises if premise not in existing_ids]
    if missing:
        raise HitlValidationError(
            "HITL_ERROR unknown_premise\n"
            f"Unknown premise idea id(s): {', '.join(missing)}\n"
            "Run `hitl-view-ideas`, then retry using only finalized idea ids that appear there."
        )



def _validate_decision_dependencies(
    links: List[str], records: Iterable[Dict[str, Any]]
) -> None:
    choice_ids = {
        idea["idea_id"]
        for idea in records
        if idea.get("idea_type") in {"decision", "proposal"}
    }
    invalid = sorted(set(links) - choice_ids)
    if invalid:
        raise HitlValidationError(
            f"Dependency IDs must refer to prior decisions or proposals: {', '.join(invalid)}."
        )


def visible_ranked_idea_records(
    records: Iterable[Dict[str, Any]],
    *,
    parent_node_id: str,
    candidate_attempt_id: str,
    base_idea_number: int,
    proposal_task_id: str,
    role: str,
    seed_idea_ids: Iterable[str] = (),
) -> List[Dict[str, Any]]:
    """Derive one ranked task's visible records from the authoritative idea log."""

    from core.hitl_proposal_round import parse_proposal_task_id

    if not str(parent_node_id).strip() or not str(candidate_attempt_id).strip():
        raise HitlValidationError("Ranked idea visibility requires parent and attempt identity.")
    if isinstance(base_idea_number, bool) or not isinstance(base_idea_number, int):
        raise HitlValidationError("Ranked idea visibility requires an integer idea boundary.")
    if base_idea_number < 0:
        raise HitlValidationError("Ranked idea visibility boundary must be non-negative.")
    try:
        task_identity = parse_proposal_task_id(proposal_task_id)
    except ValueError as exc:
        raise HitlValidationError(str(exc)) from exc
    if role not in {"proposer", "verifier", "reviewer"} or task_identity.role != role:
        raise HitlValidationError("Ranked idea visibility role does not match its task ID.")

    all_records = list(records)
    records_by_id = {
        str(record.get("idea_id", "")).strip(): record
        for record in all_records
        if str(record.get("idea_id", "")).strip()
    }
    base_ids = set()
    for idea_id in records_by_id:
        if not idea_id.startswith("I") or not idea_id[1:].isdigit():
            raise HitlValidationError("Finalized HITL idea has an invalid runtime idea ID.")
        if int(idea_id[1:]) <= base_idea_number:
            base_ids.add(idea_id)

    own_ids = {
        idea_id
        for idea_id, record in records_by_id.items()
        if str(record.get("parent_node_id", "")) == str(parent_node_id)
        and str(record.get("attempt_id", "")) == str(candidate_attempt_id)
        and str(record.get("proposal_task_id", "")) == proposal_task_id
    }
    seeds = _normalize_premises(list(seed_idea_ids))
    if role == "proposer" and seeds:
        raise HitlValidationError("Proposer idea visibility must not include result seeds.")
    if role in {"verifier", "reviewer"} and not seeds:
        raise HitlValidationError(f"{role.capitalize()} idea visibility requires result seeds.")

    closure_ids = set()
    pending = list(seeds)
    while pending:
        idea_id = pending.pop()
        if idea_id in closure_ids:
            continue
        record = records_by_id.get(idea_id)
        if record is None:
            raise HitlValidationError(
                "Ranked idea visibility references an unavailable finalized idea."
            )
        closure_ids.add(idea_id)
        pending.extend(_normalize_premises(record.get("premises")))

    visible_ids = base_ids | own_ids | closure_ids
    return [
        record
        for record in all_records
        if str(record.get("idea_id", "")).strip() in visible_ids
    ]


def visible_discussion_idea_records(
    records: Iterable[Dict[str, Any]],
    *,
    parent_node_id: str,
    candidate_attempt_id: str,
    discussion_turn_id: str,
    discussion_state: Dict[str, Any],
    actor: str = "autoresearch_proposer",
    pipeline_stage: str = "",
    hitl_stage: str = "proposal",
    discussion_kind: str = "proposal",
    seed_idea_ids: Iterable[str] = (),
) -> List[Dict[str, Any]]:
    """Derive one collaborative turn's visible records from the idea log."""

    if discussion_kind == "proposal":
        from core.hitl_proposal_discussion import (
            published_proposal_discussion_task_ids as published_task_ids,
        )
        from core.hitl_proposal_discussion import (
            validate_proposal_discussion_task_id as validate_task_id,
        )
    elif discussion_kind == "planning":
        from core.hitl_planning_discussion import (
            published_planning_discussion_task_ids as published_task_ids,
        )
        from core.hitl_planning_discussion import (
            validate_planning_discussion_task_id as validate_task_id,
        )
    else:
        raise HitlValidationError("Discussion idea visibility has an invalid kind.")

    has_parent = bool(str(parent_node_id).strip())
    has_attempt = bool(str(candidate_attempt_id).strip())
    if has_parent != has_attempt:
        raise HitlValidationError(
            "Discussion idea visibility requires both parent and attempt identity or neither."
        )
    if not isinstance(discussion_state, dict):
        raise HitlValidationError("Discussion idea visibility requires meeting state.")
    physical_attempt = str(discussion_state.get("candidate_attempt_id", "")).strip()
    if physical_attempt and physical_attempt != str(candidate_attempt_id):
        raise HitlValidationError(
            "Discussion idea visibility does not match its physical attempt."
        )
    base_idea_number = discussion_state.get("base_idea_number")
    if isinstance(base_idea_number, bool) or not isinstance(base_idea_number, int):
        raise HitlValidationError(
            "Discussion idea visibility requires an integer idea boundary."
        )
    if base_idea_number < 0:
        raise HitlValidationError(
            "Discussion idea visibility boundary must be non-negative."
        )
    participant_count = discussion_state.get("participant_count")
    max_response_rounds = discussion_state.get("max_response_rounds")
    try:
        current_turn = validate_task_id(
            discussion_turn_id,
            participant_count=participant_count,
            max_response_rounds=max_response_rounds,
        )
        published_turn_ids = set(published_task_ids(discussion_state))
    except ValueError as exc:
        raise HitlValidationError(str(exc)) from exc
    tasks = discussion_state.get("tasks")
    if not isinstance(tasks, dict) or discussion_turn_id not in tasks:
        raise HitlValidationError(
            "Discussion idea visibility does not match a meeting task."
        )

    all_records = list(records)
    records_by_id = {
        str(record.get("idea_id", "")).strip(): record
        for record in all_records
        if str(record.get("idea_id", "")).strip()
    }
    base_ids: set[str] = set()
    for idea_id in records_by_id:
        if not idea_id.startswith("I") or not idea_id[1:].isdigit():
            raise HitlValidationError("Finalized HITL idea has an invalid runtime idea ID.")
        if int(idea_id[1:]) <= base_idea_number:
            base_ids.add(idea_id)

    own_ids: set[str] = set()
    published_ids: set[str] = set()
    for idea_id, record in records_by_id.items():
        if (
            (has_parent and str(record.get("parent_node_id", "")) != str(parent_node_id))
            or (has_attempt and str(record.get("attempt_id", "")) != str(candidate_attempt_id))
            or str(record.get("actor", "")) != str(actor)
            or str(record.get("hitl_stage", "")) != str(hitl_stage)
            or (
                str(pipeline_stage).strip()
                and str(record.get("pipeline_stage", "")) != str(pipeline_stage)
            )
        ):
            continue
        record_turn_id = str(record.get("discussion_turn_id", "")).strip()
        if not record_turn_id or record_turn_id not in tasks:
            continue
        try:
            record_turn = validate_task_id(
                record_turn_id,
                participant_count=participant_count,
                max_response_rounds=max_response_rounds,
            )
        except ValueError as exc:
            raise HitlValidationError(str(exc)) from exc
        if record_turn.participant_ordinal == current_turn.participant_ordinal:
            own_ids.add(idea_id)
        if record_turn_id in published_turn_ids:
            published_ids.add(idea_id)

    closure_ids: set[str] = set()
    pending = [
        *_normalize_premises(list(seed_idea_ids)),
        *own_ids,
        *published_ids,
    ]
    while pending:
        idea_id = pending.pop()
        if idea_id in closure_ids:
            continue
        record = records_by_id.get(idea_id)
        if record is None:
            raise HitlValidationError(
                "Discussion idea visibility references an unavailable finalized idea."
            )
        closure_ids.add(idea_id)
        pending.extend(_normalize_premises(record.get("premises")))

    visible_ids = base_ids | closure_ids
    return [
        record
        for record in all_records
        if str(record.get("idea_id", "")).strip() in visible_ids
    ]


def _normalize_proposal_ranking(value: Any) -> List[str]:
    if not isinstance(value, (list, tuple)) or not value:
        raise HitlValidationError("Proposal review evidence requires a non-empty ranking.")
    ranking: List[str] = []
    seen = set()
    for item in value:
        candidate_id = str(item).strip()
        if not candidate_id.startswith("I") or not candidate_id[1:].isdigit():
            raise HitlValidationError(
                f"Proposal review ranking contains an invalid idea id: {candidate_id or '<empty>'}"
            )
        if candidate_id in seen:
            raise HitlValidationError(
                f"Proposal review ranking contains a duplicate candidate: {candidate_id}"
            )
        seen.add(candidate_id)
        ranking.append(candidate_id)
    return ranking


def _validate_proposal_ranking_candidates(
    ranking: List[str],
    *,
    existing_records: Optional[Iterable[Dict[str, Any]]],
    expected_candidate_ids: Optional[Iterable[str]],
) -> None:
    if existing_records is not None:
        records_by_id = {
            str(record.get("idea_id", "")).strip(): record for record in existing_records
        }
        invalid = [
            candidate_id
            for candidate_id in ranking
            if candidate_id not in records_by_id
            or records_by_id[candidate_id].get("idea_type") != "proposal"
        ]
        if invalid:
            raise HitlValidationError(
                "Proposal review ranking contains unknown proposal candidate(s): "
                + ", ".join(invalid)
            )
    if expected_candidate_ids is None:
        return
    expected = _normalize_proposal_ranking(list(expected_candidate_ids))
    if len(ranking) != len(expected) or set(ranking) != set(expected):
        raise HitlValidationError(
            "Proposal review ranking must contain every current-round candidate exactly once."
        )


def _validate_idea_category(idea_type: str, idea_category: Any) -> str:
    category = str(idea_category or "").strip()
    allowed = IDEA_CATEGORIES_BY_TYPE.get(idea_type, set())
    if not category:
        raise HitlValidationError(
            "HITL_ERROR missing_category\n"
            f"{idea_type} ideas require `idea_category`.\n"
            f"Retry with one category: {', '.join(sorted(allowed))}."
        )
    if category not in allowed:
        raise HitlValidationError(
            "HITL_ERROR invalid_category\n"
            f"Invalid {idea_type} idea category: {category}\n"
            f"Retry with one category: {', '.join(sorted(allowed))}."
        )
    return category


def _normalize_options(value: Any) -> List[Dict[str, str]]:
    if not isinstance(value, list):
        return []
    options: List[Dict[str, str]] = []
    for idx, item in enumerate(value, start=1):
        if isinstance(item, dict):
            text = str(item.get("text", item.get("label", item.get("value", "")))).strip()
            if not text:
                label = str(item.get("option", "")).strip()
                description = str(item.get("description", "")).strip()
                text = f"{label}: {description}".strip(": ")
        else:
            text = str(item).strip()
        if text:
            options.append({"option_id": f"O{idx}", "text": text})
    return options


def _option_texts(options: List[Dict[str, str]]) -> List[str]:
    return [option["text"] for option in options]


def _resolve_option_decision(response: str, options: List[Dict[str, str]]) -> Dict[str, str]:
    raw = response.strip()
    if raw.isdigit():
        idx = int(raw) - 1
        if 0 <= idx < len(options):
            option = options[idx]
            return {"decision": option["option_id"], "feedback": option["text"]}
    normalized_raw = raw.lower().strip().rstrip(".")
    for option in options:
        normalized_text = option["text"].lower().strip().rstrip(".")
        option_aliases = {normalized_text}
        if normalized_text.endswith(" plan"):
            option_aliases.add(normalized_text.removesuffix(" plan").strip())
        if raw == option["option_id"] or raw == option["text"] or normalized_raw in option_aliases:
            return {"decision": option["option_id"], "feedback": option["text"]}
    return {"decision": "CUSTOM", "feedback": raw}


def _is_feedback_placeholder(response: str) -> bool:
    normalized = response.strip().lower().rstrip(".")
    return normalized in {"", "provide feedback", "feedback"}


def _require_text(value: Any, field_name: str, context: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise HitlValidationError(f"{context} must include non-empty `{field_name}`.")
    return text


def _hitl_template_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "templates" / "hitl"


def _load_hitl_template(name: str, **kwargs: Any) -> str:
    from templates.prompt_generator import PromptGenerator

    templates_dir = _hitl_template_dir().parent
    generator = PromptGenerator(templates_dir)
    template = generator.load_template(f"hitl/{name}")
    return generator.render_template(template, kwargs)


def render_hitl_template(name: str, **kwargs: Any) -> str:
    """Render a HITL prompt template from templates/hitl."""
    return _load_hitl_template(name, **kwargs)


def _resolve_manager_option(response: str, options: List[Dict[str, str]]) -> Dict[str, str]:
    raw = response.strip()
    if raw == "CUSTOM":
        return {"decision": "CUSTOM", "feedback": raw}
    resolved = _resolve_option_decision(response, options)
    if resolved["decision"] == "CUSTOM":
        raise HitlValidationError(
            "Manager-resolved decision must match a substantive option or explicitly use CUSTOM"
        )
    return resolved


def _resolve_human_decision(response: str, options: List[Dict[str, str]]) -> Dict[str, str]:
    resolved = _resolve_option_decision(response, options)
    return {
        "decision": resolved["decision"],
        "human_feedback": resolved["feedback"],
    }


def _decision_record_requires_options(record: Dict[str, Any]) -> bool:
    return bool(record.get("raised"))


def _decision_record_uses_option_id(record: Dict[str, Any]) -> bool:
    if "options" not in record or record.get("options") is None:
        return False
    return record.get("level") in {"A", "B"}


class HitlValidationError(ValueError):
    """Raised when a HITL idea is malformed."""


class HitlProposalDiscussionCapacityError(HitlValidationError):
    """Raised when a discussion cannot enter its mandatory first segment."""


class HitlActiveWorkerRequestError(RuntimeError):
    """Raised when another worker command arrives while one is unresolved."""

    def __init__(self, request: Optional[Dict[str, Any]] = None):
        request = request or {}
        lines = [
            "HITL_WORKER_REQUEST_ACTIVE",
            "",
            "Another blocking worker request is still unresolved.",
        ]
        for key in ("kind", "pipeline_stage", "hitl_stage"):
            value = str(request.get(key, "")).strip()
            if value:
                lines.append(f"{key}: {value}")
        lines.extend(
            [
                "",
                "Keep the current workspace state unchanged.",
                "Wait for runtime feedback, then continue in this same worker session.",
            ]
        )
        super().__init__("\n".join(lines))


class HitlIdeaLog:
    """Append-only finalized HITL idea log stored under .neurico/hitl/idea/."""

    def __init__(self, work_dir: Path):
        self.work_dir = Path(work_dir)
        self.hitl_dir = hitl_state_dir(self.work_dir)
        self.hitl_dir.mkdir(parents=True, exist_ok=True)
        self.path = hitl_idea_log_path(self.work_dir)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def append(
        self,
        idea: Dict[str, Any],
        *,
        idempotent: bool = False,
        proposal_review_candidate_ids: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        """Finalize one idea, optionally treating an identical retry as a no-op.

        Runtime finalizers use ``idempotent=True`` because an interrupted process
        can leave a worker request active after its audit record was already written.
        Worker C-level reporting keeps its existing command-level semantics.
        """
        with self._locked_log():
            existing_records = self.records()
            known_ids = {
                str(record.get("idea_id", "")).strip()
                for record in existing_records
                if str(record.get("idea_id", "")).strip()
            }
            record = dict(idea)
            if idempotent:
                expected = self.logical_payload(record)
                for existing_record in reversed(existing_records):
                    if self.logical_payload(existing_record) == expected:
                        return existing_record
            if not str(record.get("idea_id", "")).strip():
                record["idea_id"] = f"I{self._next_number(existing_records)}"
            elif str(record["idea_id"]).strip() in known_ids:
                raise HitlValidationError(
                    f"HITL idea_id already exists: {str(record['idea_id']).strip()}"
                )
            record.setdefault("timestamp", _now())
            record.setdefault("premises", [])
            record["premises"] = _normalize_premises(record["premises"])
            if record.get("idea_type") == "decision" and "options" in record:
                record["options"] = _normalize_options(record["options"])
                if record.get("level") == "C":
                    selected = _resolve_option_decision(
                        str(record.get("decision", "")),
                        record["options"],
                    )
                    if selected["decision"] == "CUSTOM":
                        raise HitlValidationError(
                            "C-level decision idea must select one of its declared options. "
                            "Add the selected action as an option, then retry."
                        )
                    record["decision"] = selected["decision"]
            if (
                record.get("idea_type") == "evidence"
                and record.get("idea_category") == "proposal_review"
            ):
                record["ranking"] = _normalize_proposal_ranking(record.get("ranking"))
            self.validate(
                record,
                existing_ids=known_ids,
                existing_records=existing_records,
                proposal_review_candidate_ids=proposal_review_candidate_ids,
                require_proposal_review_candidates=True,
            )
            ordered = _ordered_idea_record(record)
            existing = self.path.read_text(encoding="utf-8") if self.path.exists() else ""
            addition = _compact_json(ordered) + "\n"
            atomic_write_text(self.path, existing + addition)
        # The idea log is authoritative. Reconciliation is derived state, so a
        # projection failure must not turn a successfully finalized idea into a
        # failed worker command that an agent will retry and duplicate. A later
        # manager turn can rebuild the projection from this durable log.
        from core.hitl_world_model import HitlWorldModelSync

        try:
            HitlWorldModelSync(self.work_dir).reconcile()
        except Exception:
            LOGGER.warning(
                "HITL world-model projection failed after idea %s was finalized; "
                "the next manager reconciliation will retry it.",
                ordered["idea_id"],
                exc_info=True,
            )
        try:
            from core.hitl_runtime_state import HitlRuntimeState

            HitlRuntimeState(self.work_dir).record_interface_idea(ordered["idea_id"])
        except Exception:
            LOGGER.warning(
                "HITL interface notification failed after idea %s was finalized; "
                "the authoritative idea record remains available.",
                ordered["idea_id"],
                exc_info=True,
            )
        return ordered

    def append_many(self, ideas: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
        records = list(ideas)
        if len(records) != 1:
            raise HitlValidationError(
                "HITL ideas must be finalized one at a time so every premise refers "
                "to an earlier finalized record."
            )
        return [self.append(records[0])]

    @staticmethod
    def logical_payload(record: Dict[str, Any]) -> Dict[str, Any]:
        """Normalize one command submission while ignoring runtime-assigned identity."""
        payload = {
            key: value for key, value in dict(record).items() if key not in {"idea_id", "timestamp"}
        }
        payload.update(_decision_scope_metadata(payload))
        payload.setdefault("premises", [])
        payload["premises"] = _normalize_premises(payload["premises"])
        if payload.get("idea_type") == "decision" and "options" in payload:
            payload["options"] = _normalize_options(payload["options"])
        if (
            payload.get("idea_type") == "evidence"
            and payload.get("idea_category") == "proposal_review"
        ):
            payload["ranking"] = _normalize_proposal_ranking(payload.get("ranking"))
        return payload

    def find_equivalent(self, record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Return an identical already-finalized submission for a safe retry."""
        expected = self.logical_payload(record)
        for existing in reversed(self.records()):
            if self.logical_payload(existing) == expected:
                return existing
        return None

    @contextmanager
    def _locked_log(self) -> Iterator[None]:
        lock_path = self.path.with_suffix(".jsonl.lock")
        with exclusive_file_lock(lock_path):
            yield

    @staticmethod
    def _next_number(records: Iterable[Dict[str, Any]]) -> int:
        numbers = []
        for record in records:
            idea_id = str(record.get("idea_id", "")).strip()
            if idea_id.startswith("I") and idea_id[1:].isdigit():
                numbers.append(int(idea_id[1:]))
        return max(numbers, default=0) + 1

    def records(self) -> List[Dict[str, Any]]:
        if not self.path.exists():
            return []
        return read_jsonl(self.path)

    @staticmethod
    def premise_closure(
        records: Iterable[Dict[str, Any]],
        *,
        seed_idea_ids: Iterable[str],
    ) -> List[Dict[str, Any]]:
        """Resolve finalized seeds and their premises in seed-first order."""
        records_by_id = {
            str(record.get("idea_id", "")).strip(): record for record in records
        }
        pending = _normalize_premises(list(seed_idea_ids))
        seen: set[str] = set()
        result: List[Dict[str, Any]] = []
        for idea_id in pending:
            if idea_id in seen:
                continue
            record = records_by_id.get(idea_id)
            if record is None:
                raise HitlValidationError(
                    "Idea premise closure references an unavailable finalized idea."
                )
            seen.add(idea_id)
            result.append(dict(record))
            pending.extend(_normalize_premises(record.get("premises")))
        return result

    def render_for_agent(
        self,
        *,
        idea_id: Optional[str] = None,
        records: Optional[Iterable[Dict[str, Any]]] = None,
        proposal_verification_pairs: Optional[Sequence[tuple[str, str]]] = None,
    ) -> str:
        visible_records = self.records() if records is None else list(records)
        if not visible_records:
            return "No finalized HITL ideas have been recorded yet."
        rendered_records = visible_records
        if idea_id:
            rendered_records = [
                record for record in visible_records if record.get("idea_id") == idea_id
            ]
            if not rendered_records:
                raise HitlValidationError(f"No finalized HITL idea exists with id {idea_id}.")
        record_ids = [
            str(record.get("idea_id", "")).strip()
            for record in visible_records
            if str(record.get("idea_id", "")).strip()
        ]
        used_by: Dict[str, List[str]] = {idea_id: [] for idea_id in record_ids}
        for record in visible_records:
            record_id = str(record.get("idea_id", "")).strip()
            for premise in _normalize_premises(record.get("premises")):
                if premise in used_by:
                    used_by[premise].append(record_id)

        if idea_id:
            blocks = [f"Finalized HITL idea: {idea_id}"]
        else:
            roots = [
                record_id
                for record_id, record in zip(record_ids, visible_records)
                if not _normalize_premises(record.get("premises"))
            ]
            leaves = [record_id for record_id in record_ids if not used_by.get(record_id)]
            evidence_count = sum(
                1 for record in visible_records if record.get("idea_type") == "evidence"
            )
            decision_count = sum(
                1 for record in visible_records if record.get("idea_type") == "decision"
            )
            proposal_count = sum(
                1 for record in visible_records if record.get("idea_type") == "proposal"
            )
            blocks = [
                f"Finalized HITL ideas: {len(visible_records)}",
                f"Evidence: {evidence_count}",
                f"Decision: {decision_count}",
                f"Proposal: {proposal_count}",
                f"Roots: {', '.join(roots) if roots else 'none'}",
                f"Leaves: {', '.join(leaves) if leaves else 'none'}",
            ]
            if proposal_verification_pairs:
                records_by_id = {
                    str(record.get("idea_id", "")).strip(): record
                    for record in visible_records
                }
                ordered_pair_ids: List[str] = []
                seen_pair_ids = set()
                normalized_pairs: List[tuple[str, str]] = []
                for proposal_id, verification_id in proposal_verification_pairs:
                    pair = (str(proposal_id).strip(), str(verification_id).strip())
                    if not all(pair) or any(item not in records_by_id for item in pair):
                        raise HitlValidationError(
                            "Reviewer proposal-verification mapping references an unavailable idea."
                        )
                    if any(item in seen_pair_ids for item in pair):
                        raise HitlValidationError(
                            "Reviewer proposal-verification mapping contains a duplicate idea."
                        )
                    normalized_pairs.append(pair)
                    ordered_pair_ids.extend(pair)
                    seen_pair_ids.update(pair)
                pair_positions = [
                    index
                    for index, record in enumerate(visible_records)
                    if str(record.get("idea_id", "")).strip() in seen_pair_ids
                ]
                insert_at = min(pair_positions)
                remaining = [
                    record
                    for record in visible_records
                    if str(record.get("idea_id", "")).strip() not in seen_pair_ids
                ]
                before_count = sum(
                    1
                    for record in visible_records[:insert_at]
                    if str(record.get("idea_id", "")).strip() not in seen_pair_ids
                )
                rendered_records = [
                    *remaining[:before_count],
                    *(records_by_id[item] for item in ordered_pair_ids),
                    *remaining[before_count:],
                ]
                blocks.extend(["", "Proposal and verification pairs, in presentation order:"])
                blocks.extend(
                    f"- {proposal_id} -> {verification_id}"
                    for proposal_id, verification_id in normalized_pairs
                )
                blocks.extend(["", "Ideas in presentation order:"])
            else:
                blocks.extend(["", "Chronological ideas:"])
        for record in rendered_records:
            record_id = str(record.get("idea_id", "")).strip()
            idea_type = str(record.get("idea_type", "")).strip()
            category = str(record.get("idea_category", "")).strip()
            level = str(record.get("level", "")).strip()
            actor = str(record.get("actor", "")).strip()
            stage = f"{record.get('pipeline_stage', '')}/{record.get('hitl_stage', '')}"
            blocks.append("")
            blocks.append(
                f"{record_id} [{idea_type}/{category}] level={level} actor={actor} stage={stage}"
            )
            for key in (
                "proposal_task_id",
                "discussion_turn_id",
                "context",
                "proposal_type",
                "proposal",
                "evidence",
                "decision_needed",
                "decision",
                "manager_feedback",
                "worker_context",
                "worker_escalation_reason",
            ):
                value = record.get(key)
                if value is not None and str(value).strip():
                    blocks.append(f"{key}: {value}")
            ranking = record.get("ranking")
            if isinstance(ranking, list) and ranking:
                blocks.append(f"ranking: {', '.join(str(item) for item in ranking)}")
            options = record.get("options")
            if isinstance(options, list) and options:
                blocks.append("options:")
                for option in _normalize_options(options):
                    blocks.append(f"  {option['option_id']}: {option['text']}")
            premises = _normalize_premises(record.get("premises"))
            blocks.append(f"premises: {', '.join(premises) if premises else 'none'}")
            if "scope" in record:
                blocks.append(f"scope: {record['scope']}")
            if record.get("depends_on_decisions"):
                blocks.append(f"depends_on_decisions: {', '.join(record['depends_on_decisions'])}")
            children = used_by.get(record_id, [])
            blocks.append(f"used_by: {', '.join(children) if children else 'none'}")
            artifacts = record.get("related_artifacts")
            if isinstance(artifacts, list) and artifacts:
                blocks.append("related_artifacts:")
                for artifact in _as_related_artifacts(artifacts):
                    description = artifact.get("description", "")
                    blocks.append(f"  {artifact['path']}: {description}")
        return "\n".join(blocks)

    @staticmethod
    def validate(
        record: Dict[str, Any],
        *,
        existing_ids: Optional[set[str]] = None,
        existing_records: Optional[Iterable[Dict[str, Any]]] = None,
        proposal_review_candidate_ids: Optional[Iterable[str]] = None,
        require_proposal_review_candidates: bool = False,
    ) -> None:
        required = [
            "idea_id",
            "timestamp",
            "pipeline_stage",
            "hitl_stage",
            "level",
            "actor",
            "idea_type",
            "context",
            "raised",
        ]
        missing = [k for k in required if k not in record]
        if missing:
            raise HitlValidationError(f"Missing HITL idea field(s): {missing}")
        if record["pipeline_stage"] not in PIPELINE_STAGES:
            raise HitlValidationError(f"Invalid pipeline_stage: {record['pipeline_stage']}")
        if record["hitl_stage"] not in HITL_STAGES:
            raise HitlValidationError(f"Invalid hitl_stage: {record['hitl_stage']}")
        if record["level"] not in LEVELS:
            raise HitlValidationError(f"Invalid level: {record['level']}")
        scope_metadata = _decision_scope_metadata(record)
        links = scope_metadata.get("depends_on_decisions", [])
        if links:
            if existing_records is None:
                _validate_premises(links, existing_ids)
            else:
                _validate_decision_dependencies(links, existing_records)
        if record["idea_type"] not in IDEA_TYPES:
            raise HitlValidationError(f"Invalid idea_type: {record['idea_type']}")
        idea_id = str(record["idea_id"]).strip()
        if not idea_id.startswith("I") or not idea_id[1:].isdigit():
            raise HitlValidationError("HITL idea_id must use the runtime format I<N>")
        if existing_ids is not None and idea_id in existing_ids:
            raise HitlValidationError(f"HITL idea_id already exists: {idea_id}")
        premises = _normalize_premises(record.get("premises"))
        _validate_premises(premises, existing_ids)
        if not str(record["context"]).strip():
            raise HitlValidationError("HITL idea context must be non-empty")
        actor = str(record["actor"]).strip()
        if record["level"] == "A" and actor != "human":
            raise HitlValidationError("A-level HITL ideas must be finalized by actor 'human'")
        if record["level"] == "B" and actor != "manager":
            raise HitlValidationError("B-level HITL ideas must be finalized by actor 'manager'")
        if record["level"] == "C" and actor not in HITL_WORKER_ACTORS:
            raise HitlValidationError(
                "C-level HITL ideas must be finalized by a recognized HITL worker actor"
            )
        proposal_task_id = str(record.get("proposal_task_id", "")).strip()
        discussion_turn_id = str(record.get("discussion_turn_id", "")).strip()
        if proposal_task_id and discussion_turn_id:
            raise HitlValidationError(
                "HITL idea cannot have ranked and discussion task provenance together."
            )
        ranked_actor_roles = {
            "autoresearch_proposer": "proposer",
            "proposal_verifier": "verifier",
            "proposal_reviewer": "reviewer",
        }
        if proposal_task_id:
            from core.hitl_proposal_round import parse_proposal_task_id

            try:
                task_identity = parse_proposal_task_id(proposal_task_id)
            except ValueError as exc:
                raise HitlValidationError(str(exc)) from exc
            if actor not in ranked_actor_roles or ranked_actor_roles[actor] != task_identity.role:
                raise HitlValidationError(
                    "Proposal task provenance does not match the finalized idea actor."
                )
            if not str(record.get("parent_node_id", "")).strip() or not str(
                record.get("attempt_id", "")
            ).strip():
                raise HitlValidationError(
                    "Proposal task provenance requires parent_node_id and attempt_id."
                )
        elif actor in {"proposal_verifier", "proposal_reviewer"}:
            raise HitlValidationError(
                "Proposal verifier and reviewer ideas require proposal_task_id provenance."
            )
        if discussion_turn_id:
            from core.hitl_discussion import parse_discussion_task_id

            try:
                parse_discussion_task_id(discussion_turn_id)
            except ValueError as exc:
                raise HitlValidationError(str(exc)) from exc
            discussion_actor_stage = (actor, str(record.get("hitl_stage", "")))
            if discussion_actor_stage not in {
                ("autoresearch_proposer", "proposal"),
                ("comment_handler", "plan"),
                ("resource_finder", "plan"),
                ("rule_maker", "plan"),
                ("experiment_runner", "plan"),
            }:
                if record.get("hitl_stage") == "proposal":
                    raise HitlValidationError(
                        "Discussion turn provenance requires the autoresearch proposer "
                        "actor."
                    )
                raise HitlValidationError(
                    "Planning discussion turn provenance requires a recognized planning "
                    "actor at the plan stage."
                )
            if actor in {"autoresearch_proposer", "comment_handler"} and (
                not str(record.get("parent_node_id", "")).strip()
                or not str(record.get("attempt_id", "")).strip()
            ):
                raise HitlValidationError(
                    "Discussion turn provenance requires parent_node_id and attempt_id."
                )
        for field in ("basis", "human_basis"):
            if field in record:
                raise HitlValidationError(
                    f"HITL idea records no longer support `{field}`; use finalized premises instead."
                )
        if "related_artifacts" in record:
            _as_related_artifacts(record["related_artifacts"])

        if record["idea_type"] == "decision":
            _validate_idea_category(record["idea_type"], record.get("idea_category"))
            if "evidence" in record:
                raise HitlValidationError("Decision idea must not include evidence")
            if "proposal" in record:
                raise HitlValidationError("Decision idea must not include proposal fields")
            if "ranking" in record:
                raise HitlValidationError("Decision idea must not include ranking")
            if not premises:
                raise HitlValidationError("Decision idea requires at least one finalized premise")
            if "decision_needed" not in record or not str(record["decision_needed"]).strip():
                raise HitlValidationError("Decision idea requires non-empty decision_needed")
            _validate_substantive_options(
                record.get("options"),
                error_prefix="Decision idea",
            )
            if "decision" not in record or not str(record["decision"]).strip():
                raise HitlValidationError("Decision idea requires non-empty decision")
            if _decision_record_requires_options(record):
                _validate_substantive_options(
                    record.get("options"),
                    error_prefix="Raised decision idea",
                )
            elif "options" in record and record.get("options") is not None:
                _validate_substantive_options(
                    record.get("options"),
                    error_prefix="C-level decision idea",
                    allow_empty=True,
                )
            if _decision_record_uses_option_id(record) and record["decision"] != "CUSTOM":
                option_ids = {
                    option["option_id"] for option in _normalize_options(record["options"])
                }
                if record["decision"] not in option_ids:
                    raise HitlValidationError(
                        "A/B option-based decision must be an option id or CUSTOM"
                    )
        elif record["idea_type"] == "evidence":
            category = _validate_idea_category(
                record["idea_type"], record.get("idea_category")
            )
            if "proposal" in record:
                raise HitlValidationError("Evidence idea must not include proposal fields")
            forbidden = [
                field
                for field in ("decision_needed", "options", "decision")
                if field in record and record.get(field) not in (None, "", [])
            ]
            if forbidden:
                raise HitlValidationError(
                    f"Evidence idea must not include decision field(s): {forbidden}"
                )
            if "evidence" not in record or not str(record["evidence"]).strip():
                raise HitlValidationError("Evidence idea requires non-empty evidence")
            if category == "proposal_verification":
                if actor != "proposal_verifier":
                    raise HitlValidationError(
                        "Proposal verification evidence must be finalized by proposal_verifier."
                    )
                if "ranking" in record:
                    raise HitlValidationError(
                        "Proposal verification evidence must not include ranking."
                    )
            elif category == "proposal_review":
                if actor != "proposal_reviewer":
                    raise HitlValidationError(
                        "Proposal review evidence must be finalized by proposal_reviewer."
                    )
                ranking = _normalize_proposal_ranking(record.get("ranking"))
                if require_proposal_review_candidates and proposal_review_candidate_ids is None:
                    raise HitlValidationError(
                        "Runtime must supply the current-round candidates for proposal review."
                    )
                _validate_proposal_ranking_candidates(
                    ranking,
                    existing_records=existing_records,
                    expected_candidate_ids=proposal_review_candidate_ids,
                )
                missing_candidate_premises = [
                    candidate_id for candidate_id in ranking if candidate_id not in premises
                ]
                if missing_candidate_premises:
                    raise HitlValidationError(
                        "Proposal review evidence must cite every ranked proposal as a premise."
                    )
            elif "ranking" in record:
                raise HitlValidationError(
                    "Ranking is valid only on proposal_review evidence."
                )
            if category in RANKED_RESULT_EVIDENCE_CATEGORIES and record["hitl_stage"] != "review":
                raise HitlValidationError(
                    "Proposal verification and review evidence must use the review HITL stage."
                )
        else:
            forbidden = [
                field
                for field in (
                    "idea_category",
                    "decision_needed",
                    "options",
                    "decision",
                    "evidence",
                    "ranking",
                )
                if field in record and record.get(field) not in (None, "", [])
            ]
            if forbidden:
                raise HitlValidationError(
                    f"Proposal idea must not include decision/evidence field(s): {forbidden}"
                )
            proposal_type = str(record.get("proposal_type", "")).strip()
            if proposal_type not in PROPOSAL_KINDS:
                raise HitlValidationError(
                    "Proposal idea requires proposal_type 'exploitation' or 'exploration'"
                )
            if not premises:
                raise HitlValidationError("Proposal idea requires at least one finalized premise")
            if not str(record.get("proposal", "")).strip():
                raise HitlValidationError("Proposal idea requires non-empty proposal content")


@dataclass
class HitlPaths:
    work_dir: Path
    pipeline_stage: str
    tool_scope: Optional[str] = None

    @property
    def plan_path(self) -> Path:
        return self.work_dir / "plans" / f"{self.pipeline_stage}_plan.md"

    @property
    def hitl_dir(self) -> Path:
        return hitl_state_dir(self.work_dir)

    @property
    def manager_dir(self) -> Path:
        return self.hitl_dir / "manager"

    @property
    def manager_conversation_db_path(self) -> Path:
        return self.manager_dir / "history.sqlite"

    @property
    def tool_bin_dir(self) -> Path:
        root = self.hitl_dir / "bin"
        return root / self.tool_scope if self.tool_scope else root

    @property
    def report_idea_command(self) -> Path:
        return self.tool_bin_dir / "hitl-report-idea"

    @property
    def raise_idea_command(self) -> Path:
        return self.tool_bin_dir / "hitl-raise-idea"

    @property
    def finish_phase_command(self) -> Path:
        return self.tool_bin_dir / "hitl-finish-phase"

    @property
    def resume_worker_request_command(self) -> Path:
        return self.tool_bin_dir / "hitl-resume-worker-request"

    @property
    def view_ideas_command(self) -> Path:
        return self.tool_bin_dir / "hitl-view-ideas"

    @property
    def submit_proposal_command(self) -> Path:
        return self.tool_bin_dir / "hitl-submit-proposal"

    @property
    def view_current_frontier_command(self) -> Path:
        return self.tool_bin_dir / "view_current_frontier"


def log_frontier_decision_record(
    work_dir: Path,
    *,
    proposal_idea_id: str,
    accepted: bool,
    reason: str,
    provenance: Dict[str, Any],
) -> Dict[str, Any]:
    """Persist one manager-finalized frontier decision without starting a manager."""
    log = HitlIdeaLog(work_dir)
    parent_node_id = str(provenance.get("parent_node_id", "")).strip()
    attempt_id = str(provenance.get("attempt_id", "")).strip()
    for existing in log.records():
        if (
            parent_node_id
            and attempt_id
            and existing.get("parent_node_id") == parent_node_id
            and existing.get("attempt_id") == attempt_id
            and existing.get("idea_type") == "decision"
            and existing.get("actor") == "manager"
            and existing.get("decision_needed")
            == "Should the scored candidate be retained in the HITL research frontier?"
        ):
            return existing
    premises = [proposal_idea_id]
    from core.hitl_runtime_state import HitlRuntimeState

    pending_request = HitlRuntimeState(work_dir).pending_worker_command()
    scoring_review_idea_id = str(
        (pending_request or {}).get("scoring_review_idea_id", "")
    ).strip()
    if scoring_review_idea_id and scoring_review_idea_id not in premises:
        premises.append(scoring_review_idea_id)
    record = {
        "pipeline_stage": "experiment_runner",
        "hitl_stage": "review",
        "idea_type": "decision",
        "idea_category": "method_choice",
        "level": "B",
        "actor": "manager",
        "premises": premises,
        "context": "Manager reviewed the scored AutoResearch candidate against its active frontier direction.",
        "related_artifacts": [],
        "decision_needed": "Should the scored candidate be retained in the HITL research frontier?",
        "options": [
            "Accept candidate into the frontier.",
            "Reject candidate and restore its parent frontier node.",
        ],
        "decision": "O1" if accepted else "O2",
        "manager_feedback": str(reason).strip(),
        "raised": False,
    }
    _apply_runtime_provenance(record, provenance)
    return log.append(record, idempotent=True)


def compose_hitl_worker_prompt(
    worker_prompt_contexts: Optional[Mapping[str, Any]],
    *,
    hitl_stage: str,
    phase_prompt: str,
) -> str:
    """Join one existing stage source context with its HITL phase contract."""

    if not worker_prompt_contexts:
        return str(phase_prompt)
    source_context = str(worker_prompt_contexts.get(hitl_stage, "")).strip()
    if not source_context:
        raise HitlValidationError(
            f"HITL worker prompt context is missing for phase {hitl_stage!r}."
        )
    return f"{source_context}\n\n{str(phase_prompt).strip()}\n"


class HitlRuntime:
    """Small orchestration helper for one plan-centered HITL stage."""

    def __init__(
        self,
        work_dir: Path,
        pipeline_stage: str,
        *,
        channel: Optional[Any] = None,
        manager: Optional[Any] = None,
        config: Optional[Dict[str, Any]] = None,
        use_hitl_autoresearch_whiteboard: bool = False,
        hitl_mode: HitlMode | str = HitlMode.FULL,
        tool_scope: Optional[str] = None,
        restore_task_context: Optional[Callable[[], None]] = None,
    ):
        if pipeline_stage not in PIPELINE_STAGES:
            raise ValueError(f"Unsupported HITL pipeline stage: {pipeline_stage}")
        self.work_dir = Path(work_dir)
        self._restore_task_context = restore_task_context
        self.pipeline_stage = pipeline_stage
        self.use_hitl_autoresearch_whiteboard = use_hitl_autoresearch_whiteboard
        self.hitl_mode = normalize_hitl_mode(hitl_mode)
        normalized_tool_scope = str(tool_scope or "").strip() or None
        tool_scope_kind: Optional[str] = None
        if normalized_tool_scope is not None:
            tool_scope_kind = _parse_tool_scope_kind(normalized_tool_scope)
        self.tool_scope = normalized_tool_scope
        self._tool_scope_kind = tool_scope_kind
        self.paths = HitlPaths(self.work_dir, pipeline_stage, normalized_tool_scope)
        self.paths.plan_path.parent.mkdir(parents=True, exist_ok=True)
        self.paths.hitl_dir.mkdir(parents=True, exist_ok=True)
        self.log = HitlIdeaLog(self.work_dir)
        self.channel = channel or self._default_channel()
        self.manager = manager or self._default_manager(
            config or {},
            work_dir=self.work_dir,
            channel=self.channel,
        )
        self.current_hitl_stage = "execution"
        self._tool_server: Optional[http.server.ThreadingHTTPServer] = None
        self._tool_thread: Optional[threading.Thread] = None
        self._tool_url: str = ""
        self._tool_token: str = ""
        self._tool_context: Dict[str, Any] = {}
        # Optional callback that returns a sanitized scoring-conformance report
        # for the manager's rule-maker review. Set per stage by the orchestrator;
        # None for stages that have no evaluator to report on.
        self._scoring_conformance_reporter: Optional[Callable[[], str]] = None
        self._phase_finish_result: Optional[Dict[str, Any]] = None
        self._phase_finish_request_key: str = ""
        self._phase_finish_response: Optional[Dict[str, Any]] = None
        self._proposal_submit_result: Optional[Dict[str, Any]] = None
        self._raised_idea_results: Dict[str, Dict[str, Any]] = {}
        self._started_scoring_requests: set[str] = set()
        self._scoring_threads: set[threading.Thread] = set()
        self._scoring_threads_lock = threading.Lock()
        self._tool_lock = threading.RLock()
        from core.native_slurm import service_for

        self._slurm = service_for(self.work_dir)
        self._slurm_owner = ""
        self._slurm_invocation = 0
        # This only serializes concurrent HTTP command handlers inside this
        # runtime process. Cross-process ownership lives in HitlRuntimeState.
        self._worker_request_lock = threading.Lock()

    @staticmethod
    def _default_channel() -> Any:
        from interactive.channel import TerminalChannel

        return TerminalChannel()

    @staticmethod
    def _default_manager(
        config: Dict[str, Any],
        work_dir: Optional[Path] = None,
        channel: Optional[Any] = None,
    ) -> Any:
        from core.hitl_manager_react import HitlManager

        return HitlManager(config, work_dir=work_dir, channel=channel)

    def _autoresearch_candidate_prompt_context(
        self,
        provenance: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        if provenance is None:
            provenance = self._tool_context.get("provenance")
        if not isinstance(provenance, Mapping):
            provenance = {}
        assigned_candidate_sha = str(provenance.get("parent_node_id", "")).strip()
        autoresearch_attempt = bool(
            assigned_candidate_sha
            and str(provenance.get("attempt_id", "")).strip()
            and str(provenance.get("proposal_idea_id", "")).strip()
        )
        focused_autoresearch = False
        if autoresearch_attempt:
            from core.pipeline_orchestrator import PipelineState

            focused_autoresearch = PipelineState.read_focused_autoresearch(self.work_dir)
        return {
            "autoresearch_attempt": autoresearch_attempt,
            "assigned_candidate_sha": assigned_candidate_sha,
            "parent_node_id": assigned_candidate_sha,
            "focused_autoresearch": focused_autoresearch,
        }

    def plan_prompt_block(
        self,
        approved_proposal: str = "",
        *,
        requires_human_approval: Optional[bool] = None,
        provenance: Optional[Mapping[str, Any]] = None,
    ) -> str:
        if requires_human_approval is None:
            requires_human_approval = self.requires_human_plan_approval
        elif requires_human_approval and not self.requires_human_plan_approval:
            requires_human_approval = False
        rel_plan = self.paths.plan_path.relative_to(self.work_dir)
        return _load_hitl_template(
            "worker_plan.txt",
            pipeline_stage=self.pipeline_stage,
            plan_path=rel_plan,
            approved_proposal=approved_proposal,
            requires_human_approval=requires_human_approval,
            hitl_stage="plan",
            allow_raised_ideas=False,
            hitl_mode=self.hitl_mode.value,
            **self._autoresearch_candidate_prompt_context(provenance),
        )

    def execution_prompt_block(self, mode: str = "execute", feedback: str = "") -> str:
        rel_plan = self.paths.plan_path.relative_to(self.work_dir)
        return _load_hitl_template(
            "worker_execution.txt",
            pipeline_stage=self.pipeline_stage,
            mode=mode,
            plan_path=rel_plan,
            hitl_stage="execution",
            allow_raised_ideas=True,
            feedback=feedback,
            hitl_mode=self.hitl_mode.value,
            baseline_construction=bool(self._tool_context.get("baseline_construction")),
            **self._autoresearch_candidate_prompt_context(),
        )

    def review_prompt_block(self, feedback: str = "") -> str:
        rel_plan = self.paths.plan_path.relative_to(self.work_dir)
        return _load_hitl_template(
            "worker_review_revision.txt",
            pipeline_stage=self.pipeline_stage,
            plan_path=rel_plan,
            hitl_stage="review",
            allow_raised_ideas=True,
            feedback=feedback,
            hitl_mode=self.hitl_mode.value,
            baseline_construction=bool(self._tool_context.get("baseline_construction")),
            **self._autoresearch_candidate_prompt_context(),
        )

    def plan_revision_prompt_block(self, feedback: str) -> str:
        rel_plan = self.paths.plan_path.relative_to(self.work_dir)
        return _load_hitl_template(
            "worker_plan_revision.txt",
            pipeline_stage=self.pipeline_stage,
            plan_path=rel_plan,
            hitl_stage="plan",
            allow_raised_ideas=False,
            feedback=feedback,
            hitl_mode=self.hitl_mode.value,
            **self._autoresearch_candidate_prompt_context(),
        )

    def compose_worker_prompt(self, *, hitl_stage: str, phase_prompt: str) -> str:
        """Join a stage-specific source context with one HITL phase contract.

        Ordinary-stage workers register all three source contexts when they
        enter HITL. Runtime then returns the same complete prompt to the live
        worker and to any runtime-owned replacement worker. Other HITL callers
        that do not have an external stage-worker source prompt keep their
        dedicated prompt contract unchanged.
        """
        return compose_hitl_worker_prompt(
            self._tool_context.get("worker_prompt_contexts"),
            hitl_stage=hitl_stage,
            phase_prompt=phase_prompt,
        )

    def proposal_replacement_prompt_block(self, feedback: str) -> str:
        return _load_hitl_template(
            "worker_proposal_replacement.txt",
            feedback=_require_text(feedback, "feedback", "Proposal continuation"),
        )

    def idea_reporting_prompt_block(self, hitl_stage: str) -> str:
        if hitl_stage not in HITL_STAGES:
            raise ValueError(f"Unsupported HITL stage for C-level idea reporting: {hitl_stage}")
        return _load_hitl_template(
            "worker_autonomous_idea_contract.txt",
            pipeline_stage=self.pipeline_stage,
            hitl_stage=hitl_stage,
            allow_raised_ideas=hitl_stage in {"execution", "review"},
            hitl_mode=self.hitl_mode.value,
        )

    @property
    def requires_human_plan_approval(self) -> bool:
        return self.hitl_mode is HitlMode.FULL

    def plan_has_required_approval(self) -> bool:
        if not self.paths.plan_path.exists():
            return False
        from core.hitl_runtime_state import HitlRuntimeState

        levels = ("A",) if self.requires_human_plan_approval else ("A", "B")
        return HitlRuntimeState(self.work_dir).has_plan_approval(
            pipeline_stage=self.pipeline_stage,
            plan_fingerprint=self._current_plan_fingerprint(),
            approval_levels=levels,
        )

    def plan_has_human_approval(self) -> bool:
        if not self.paths.plan_path.exists():
            return False
        from core.hitl_runtime_state import HitlRuntimeState

        return HitlRuntimeState(self.work_dir).has_plan_approval(
            pipeline_stage=self.pipeline_stage,
            plan_fingerprint=self._current_plan_fingerprint(),
        )

    def resolve_raised_payload(
        self,
        payload: Dict[str, Any],
        *,
        provenance: Optional[Dict[str, Any]] = None,
        already_validated: bool = False,
    ) -> Dict[str, Any]:
        raised_idea = dict(payload)
        raised_idea["pipeline_stage"] = self.pipeline_stage
        raised_idea["hitl_stage"] = str(raised_idea.get("hitl_stage") or self.current_hitl_stage)
        if not already_validated:
            self.validate_raised_idea(
                raised_idea,
                existing_ids={
                    str(record.get("idea_id", "")).strip()
                    for record in self.log.records()
                    if str(record.get("idea_id", "")).strip()
                },
            )
        finalized: Dict[str, Dict[str, Any]] = {}

        def persist_resolution(review: Dict[str, Any]) -> Dict[str, Any]:
            record = self._raised_resolution_record(
                raised_idea=raised_idea,
                review=review,
                provenance=provenance,
                decision_options=self._raised_idea_decision_options(raised_idea),
            )
            finalized["record"] = self.log.append(record, idempotent=True)
            return {**review, "idea_id": finalized["record"]["idea_id"]}

        review = self.manager.review_raised_idea(
            pipeline_stage=self.pipeline_stage,
            raised_idea=raised_idea,
            plan_text=self._read_optional(self.paths.plan_path),
            on_finalize=persist_resolution,
            hitl_mode=self.hitl_mode,
            request_context=dict(provenance or {}),
            scoring_enabled=bool(self._tool_context.get("allow_scoring_approval")),
            baseline_construction=bool(
                self._tool_context.get("baseline_construction")
            ),
            baseline_candidate_manifest=dict(
                self._tool_context.get("baseline_candidate_manifest") or {}
            ),
        )
        if "record" not in finalized:
            return self._recover_raised_resolution(raised_idea, review)
        return finalized["record"]

    def _recover_raised_resolution(
        self,
        raised_idea: Dict[str, Any],
        review: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Read the finalized record for a resolved request without appending."""
        if "idea_id" in review:
            idea_id = _require_text(review.get("idea_id"), "idea_id", "Resolved raised request")
            record = self._idea_record_by_id(idea_id)
            if record is None:
                raise HitlValidationError(
                    f"Resolved raised request refers to missing finalized idea {idea_id}."
                )
            return record

        pending = self._pending_worker_command()
        if (
            not isinstance(pending, dict)
            or pending.get("kind") != "raised_idea"
            or pending.get("status") != "resolved"
            or pending.get("raised_idea") != raised_idea
        ):
            raise HitlValidationError("No matching resolved raised request exists for replay.")
        saved_idea = pending["raised_idea"]
        provenance = (
            pending.get("provenance")
            if "provenance" in pending
            else _runtime_provenance(saved_idea)
        )
        # Older Full-HITL finalizations could store manager-rewritten options.
        # Reconstruct that historical representation only to find its record.
        decision_options = (
            _validate_substantive_options(
                review.get("options", saved_idea.get("options")),
                error_prefix="Manager-reviewed decision",
            )
            if saved_idea["idea_type"] == "decision"
            else []
        )
        expected = self._raised_resolution_record(
            raised_idea=saved_idea,
            review=review,
            provenance=provenance,
            decision_options=decision_options,
        )
        record = self.log.find_equivalent(expected)
        if record is None:
            raise HitlValidationError("Resolved raised request has no matching finalized idea.")
        return record

    def _raised_resolution_record(
        self,
        *,
        raised_idea: Dict[str, Any],
        review: Dict[str, Any],
        provenance: Optional[Dict[str, Any]],
        decision_options: List[Dict[str, str]],
    ) -> Dict[str, Any]:
        level = str(review.get("level", "")).strip()
        actor = str(review.get("actor", "")).strip()
        if (level, actor) not in {("B", "manager"), ("A", "human")}:
            raise HitlValidationError(
                "Manager raised-idea resolution must finalize as B/manager or A/human."
            )
        feedback = _require_text(
            review.get("manager_feedback"),
            "manager_feedback",
            "Manager raised-idea resolution",
        )
        if raised_idea["idea_type"] == "decision":
            raw_decision = _require_text(
                review.get("decision"),
                "decision",
                "Finalized raised decision idea",
            )
            decision = (
                _resolve_option_decision(raw_decision, decision_options)["decision"]
                if actor == "human"
                else _resolve_manager_option(raw_decision, decision_options)["decision"]
            )
        else:
            decision = str(review.get("decision", feedback)).strip()

        extra: Dict[str, Any] = {"manager_feedback": feedback}
        if actor == "human":
            extra["human_feedback"] = _require_text(
                review.get("human_feedback"),
                "human_feedback",
                "Human-resolved raised idea",
            )
            extra["manager_escalation_reason"] = str(
                review.get("manager_escalation_reason", "")
            ).strip()
        if raised_idea["idea_type"] == "decision":
            extra["options"] = decision_options

        record = self._record_from_raised_idea(
            raised_idea=raised_idea,
            level=level,
            actor=actor,
            decision=decision,
            manager_context=str(review.get("context", raised_idea.get("context", ""))),
            extra=extra,
        )
        _apply_runtime_provenance(record, provenance)
        return record

    def prepare_idea_tool_context(
        self,
        *,
        hitl_stage: str,
        command_profile: str = "default",
        actor: Optional[str] = None,
        provenance: Optional[Dict[str, Any]] = None,
        idea_visibility: Optional[Dict[str, Any]] = None,
        requires_human_approval: Optional[bool] = None,
        allow_scoring_approval: bool = False,
        proposal_submission_validator: Optional[Callable[[], Dict[str, Any]]] = None,
        proposal_review_path: Optional[Path] = None,
        plan_finish_validator: Optional[Callable[[], Dict[str, Any]]] = None,
        phase_finish_validator: Optional[Callable[[], Dict[str, Any]]] = None,
        scoring_handler: Optional[Callable[[Dict[str, Any]], None]] = None,
        scoring_repair_cleanup: Optional[Callable[[], None]] = None,
        worker_prompt_contexts: Optional[Dict[str, str]] = None,
        baseline_construction: bool = False,
        baseline_candidate_manifest: Optional[Dict[str, Any]] = None,
        proposal_preparation_attempt_id: Optional[str] = None,
        proposal_discussion_attempt_dir: Optional[Path] = None,
        planning_discussion_attempt_dir: Optional[Path] = None,
        planning_discussion_record_dir: Optional[Path] = None,
        planning_discussion_stage_owner: Optional[Dict[str, Any]] = None,
        proposal_discussion_final_owner: bool = False,
        planning_discussion_final_owner: bool = False,
        planning_discussion_prompt_composer: Optional[Callable[..., str]] = None,
        planning_discussion_reopen_capacity_validator: Optional[
            Callable[[Dict[str, Any]], None]
        ] = None,
        scoped_task_cancel_event: Optional[threading.Event] = None,
    ) -> None:
        if hitl_stage not in HITL_STAGES:
            raise HitlValidationError(f"Invalid HITL idea tool hitl_stage: {hitl_stage}")
        profile = str(command_profile).strip()
        profile_spec = _closed_scoped_task_profile_spec(profile)
        if profile != "default" and profile_spec is None:
            raise HitlValidationError(f"Invalid HITL worker command profile: {profile}")
        normalized_actor = str(actor or self.pipeline_stage).strip()
        normalized_provenance = dict(provenance or {})
        normalized_preparation_attempt_id = str(proposal_preparation_attempt_id or "").strip()
        normalized_discussion_final_owner = bool(proposal_discussion_final_owner)
        normalized_planning_final_owner = bool(planning_discussion_final_owner)
        if normalized_discussion_final_owner and normalized_planning_final_owner:
            raise HitlValidationError(
                "One worker cannot own proposal and planning discussion final writing."
            )
        normalized_proposal_discussion_attempt_dir = (
            Path(proposal_discussion_attempt_dir).resolve()
            if proposal_discussion_attempt_dir is not None
            else None
        )
        normalized_planning_discussion_attempt_dir = (
            Path(planning_discussion_attempt_dir).resolve()
            if planning_discussion_attempt_dir is not None
            else None
        )
        normalized_planning_discussion_record_dir = (
            Path(planning_discussion_record_dir).resolve()
            if planning_discussion_record_dir is not None
            else None
        )
        if planning_discussion_stage_owner is None:
            normalized_planning_stage_owner = None
        else:
            from core.hitl_planning_discussion import (
                normalize_stage_planning_discussion_owner,
            )

            try:
                normalized_planning_stage_owner = (
                    normalize_stage_planning_discussion_owner(
                        planning_discussion_stage_owner
                    )
                )
            except ValueError as exc:
                raise HitlValidationError(str(exc)) from exc
        if (
            normalized_planning_stage_owner is not None
            and normalized_planning_discussion_attempt_dir is not None
        ):
            raise HitlValidationError(
                "Planning discussion tools cannot bind candidate and stage state together."
            )
        if (
            normalized_planning_stage_owner is None
            and normalized_planning_discussion_record_dir is not None
        ):
            raise HitlValidationError(
                "A stage planning record directory requires its stage owner."
            )
        stage_owner_provenance_matches = False
        if normalized_planning_stage_owner is not None:
            if normalized_planning_stage_owner["kind"] == "initial_stage":
                stage_owner_provenance_matches = not any(
                    str(normalized_provenance.get(key, "")).strip()
                    for key in (
                        "parent_node_id",
                        "attempt_id",
                        "additional_agent_ordinal",
                    )
                )
            else:
                stage_owner_provenance_matches = all(
                    (
                        str(normalized_provenance.get("parent_node_id", "")).strip()
                        == str(normalized_planning_stage_owner["parent_node_id"]),
                        str(normalized_provenance.get("attempt_id", "")).strip()
                        == str(normalized_planning_stage_owner["attempt_id"]),
                        str(
                            normalized_provenance.get("additional_agent_ordinal", "")
                        ).strip()
                        == str(
                            normalized_planning_stage_owner[
                                "additional_agent_ordinal"
                            ]
                        ),
                    )
                )
        if profile == "default":
            if self.tool_scope is not None or idea_visibility is not None or scoped_task_cancel_event is not None:
                raise HitlValidationError(
                    "Scoped proposal tools require a closed ranked command profile."
                )
            if normalized_discussion_final_owner:
                if (
                    self.pipeline_stage != "experiment_runner"
                    or hitl_stage != "proposal"
                    or normalized_actor != "autoresearch_proposer"
                    or not normalized_preparation_attempt_id
                    or normalized_proposal_discussion_attempt_dir is None
                    or normalized_planning_discussion_attempt_dir is not None
                    or not str(normalized_provenance.get("parent_node_id", "")).strip()
                    or not str(normalized_provenance.get("attempt_id", "")).strip()
                    or normalized_proposal_discussion_attempt_dir.name
                    != str(normalized_provenance.get("attempt_id", "")).strip()
                ):
                    raise HitlValidationError(
                        "Collaborative final-owner tools require their proposal discussion identity."
                    )
            elif normalized_planning_final_owner:
                candidate_owner = normalized_planning_stage_owner is None
                valid_candidate_owner = bool(
                    candidate_owner
                    and self.pipeline_stage == "experiment_runner"
                    and normalized_actor == "comment_handler"
                    and normalized_preparation_attempt_id
                    and normalized_planning_discussion_attempt_dir is not None
                    and normalized_planning_discussion_record_dir is None
                    and str(normalized_provenance.get("parent_node_id", "")).strip()
                    and str(normalized_provenance.get("attempt_id", "")).strip()
                    and str(normalized_provenance.get("proposal_idea_id", "")).strip()
                    and normalized_planning_discussion_attempt_dir.name
                    == str(normalized_provenance.get("attempt_id", "")).strip()
                )
                valid_stage_owner = bool(
                    not candidate_owner
                    and normalized_planning_stage_owner is not None
                    and self.pipeline_stage
                    == normalized_planning_stage_owner["pipeline_stage"]
                    and normalized_actor == self.pipeline_stage
                    and not normalized_preparation_attempt_id
                    and normalized_planning_discussion_attempt_dir is None
                    and normalized_planning_discussion_record_dir is not None
                    and stage_owner_provenance_matches
                )
                if (
                    hitl_stage != "plan"
                    or normalized_proposal_discussion_attempt_dir is not None
                    or not (valid_candidate_owner or valid_stage_owner)
                ):
                    raise HitlValidationError(
                        "Collaborative plan-owner tools require their planning discussion identity."
                    )
            elif (
                normalized_preparation_attempt_id
                or normalized_proposal_discussion_attempt_dir is not None
                or normalized_planning_discussion_attempt_dir is not None
                or normalized_planning_discussion_record_dir is not None
                or normalized_planning_stage_owner is not None
            ):
                raise HitlValidationError(
                    "Scoped proposal tools require a closed ranked command profile."
                )
        elif profile_spec["scope_kind"] == "ranked":
            from core.hitl_proposal_round import parse_proposal_task_id

            if self.pipeline_stage != "experiment_runner" or self.tool_scope is None:
                raise HitlValidationError(
                    "Ranked command profiles require a scoped experiment-runner runtime."
                )
            if profile_spec["scope_kind"] != "ranked" or self._tool_scope_kind != "ranked":
                raise HitlValidationError(
                    "Ranked command profile requires a ranked proposal task scope."
                )
            if normalized_actor != profile_spec["actor"]:
                raise HitlValidationError(
                    "Ranked command profile does not match its worker actor."
                )
            if hitl_stage != profile_spec["hitl_stage"]:
                raise HitlValidationError(
                    "Ranked command profile does not match its HITL stage."
                )
            task_id = str(normalized_provenance.get("proposal_task_id", "")).strip()
            try:
                task_identity = parse_proposal_task_id(task_id)
            except ValueError as exc:
                raise HitlValidationError(str(exc)) from exc
            if (
                task_id != self.tool_scope
                or task_identity.role != profile_spec["role"]
                or not str(normalized_provenance.get("parent_node_id", "")).strip()
                or not str(normalized_provenance.get("attempt_id", "")).strip()
            ):
                raise HitlValidationError(
                    "Ranked command profile does not match its runtime provenance."
                )
            if not isinstance(idea_visibility, dict):
                raise HitlValidationError(
                    "Ranked command profiles require derived idea visibility inputs."
                )
            if not normalized_preparation_attempt_id:
                raise HitlValidationError(
                    "Ranked command profiles require their proposal preparation attempt."
                )
            if (
                normalized_proposal_discussion_attempt_dir is not None
                or normalized_planning_discussion_attempt_dir is not None
            ):
                raise HitlValidationError(
                    "Ranked command profiles do not use a discussion attempt directory."
                )
        else:
            from core.hitl_discussion import parse_discussion_task_id

            discussion_kind = str(profile_spec["discussion_kind"])
            stage_planning = bool(
                discussion_kind == "planning"
                and normalized_planning_stage_owner is not None
            )
            if self.tool_scope is None or self._tool_scope_kind != "discussion":
                raise HitlValidationError(
                    "Discussion command profiles require a scoped discussion runtime."
                )
            expected_actor = profile_spec.get("actor")
            allowed_actors = profile_spec.get("actors")
            if (
                expected_actor is not None
                and normalized_actor != expected_actor
            ) or (
                allowed_actors is not None
                and normalized_actor not in allowed_actors
            ):
                raise HitlValidationError(
                    "Discussion command profile does not match its worker actor."
                )
            if stage_planning and (
                self.pipeline_stage
                != normalized_planning_stage_owner["pipeline_stage"]
                or normalized_actor != self.pipeline_stage
                or not stage_owner_provenance_matches
            ):
                raise HitlValidationError(
                    "Planning discussion profile does not match its stage invocation."
                )
            if not stage_planning and self.pipeline_stage != "experiment_runner":
                raise HitlValidationError(
                    "Candidate discussion profiles require an experiment-runner runtime."
                )
            if hitl_stage != profile_spec["hitl_stage"]:
                raise HitlValidationError(
                    "Discussion command profile does not match its HITL stage."
                )
            task_id = str(normalized_provenance.get("discussion_turn_id", "")).strip()
            try:
                task_identity = parse_discussion_task_id(task_id)
            except ValueError as exc:
                raise HitlValidationError(str(exc)) from exc
            if (
                task_id != self.tool_scope
                or task_identity.phase not in profile_spec["discussion_phases"]
                or str(normalized_provenance.get("proposal_task_id", "")).strip()
                or (
                    not stage_planning
                    and not str(
                        normalized_provenance.get("parent_node_id", "")
                    ).strip()
                )
                or (
                    not stage_planning
                    and not str(normalized_provenance.get("attempt_id", "")).strip()
                )
            ):
                raise HitlValidationError(
                    "Discussion command profile does not match its runtime provenance."
                )
            if not isinstance(idea_visibility, dict):
                raise HitlValidationError(
                    "Discussion command profiles require derived idea visibility inputs."
                )
            if not stage_planning and not normalized_preparation_attempt_id:
                raise HitlValidationError(
                    "Discussion command profiles require their proposal preparation attempt."
                )
            normalized_discussion_attempt_dir = (
                normalized_proposal_discussion_attempt_dir
                if discussion_kind == "proposal"
                else normalized_planning_discussion_attempt_dir
            )
            unused_discussion_attempt_dir = (
                normalized_planning_discussion_attempt_dir
                if discussion_kind == "proposal"
                else normalized_proposal_discussion_attempt_dir
            )
            candidate_directory_valid = bool(
                normalized_discussion_attempt_dir is not None
                and unused_discussion_attempt_dir is None
                and normalized_discussion_attempt_dir.name
                == str(normalized_provenance.get("attempt_id", "")).strip()
                and normalized_planning_discussion_record_dir is None
            )
            stage_directory_valid = bool(
                stage_planning
                and normalized_discussion_attempt_dir is None
                and unused_discussion_attempt_dir is None
                and normalized_planning_discussion_record_dir is not None
            )
            if not (stage_directory_valid or candidate_directory_valid):
                directory_kind = "record" if stage_planning else "attempt"
                raise HitlValidationError(
                    "Discussion command profiles require their matching "
                    f"{discussion_kind} {directory_kind} directory."
                )
            if discussion_kind == "planning" and not stage_planning and not str(
                normalized_provenance.get("proposal_idea_id", "")
            ).strip():
                raise HitlValidationError(
                    "Planning discussion profiles require their admitted proposal premise."
                )
            if not callable(phase_finish_validator):
                raise HitlValidationError(
                    "Discussion command profiles require a read-only boundary validator."
                )
        if worker_prompt_contexts is not None:
            required_context_phases = {"plan", "execution", "review"}
            missing_contexts = sorted(
                phase
                for phase in required_context_phases
                if not str(worker_prompt_contexts.get(phase, "")).strip()
            )
            if missing_contexts:
                raise HitlValidationError(
                    "HITL worker prompt contexts must define plan, execution, and review; "
                    f"missing: {', '.join(missing_contexts)}."
                )
        if requires_human_approval is None:
            requires_human_approval = (
                hitl_stage == "plan" and self.requires_human_plan_approval
            )
        elif requires_human_approval and not self.requires_human_plan_approval:
            requires_human_approval = False
        self.stop_idea_tool_server()
        self.paths.hitl_dir.mkdir(parents=True, exist_ok=True)
        self.paths.tool_bin_dir.mkdir(parents=True, exist_ok=True)
        if (
            hitl_stage == "proposal"
            and proposal_submission_validator is None
            and not (
                profile_spec is not None
                and profile_spec["scope_kind"] == "discussion"
            )
        ):
            from core.hitl_workspace_guard import HitlWorkspaceWriteGuard

            proposal_guard = HitlWorkspaceWriteGuard.capture_public(
                self.work_dir,
                scope=self._workspace_guard_scope(),
            )
            proposal_submission_validator = proposal_guard.require_unchanged
        allowed_worker_commands = (
            self._worker_commands_for_stage(hitl_stage)
            if profile == "default"
            else set(profile_spec["commands"])
        )
        if normalized_discussion_final_owner or normalized_planning_final_owner:
            allowed_worker_commands.update(
                {"hitl-view-discussion", "hitl-reopen-discussion"}
            )
        if self._time_budget_command_available():
            allowed_worker_commands.add("hitl-time-budget")
        if not _is_closed_scoped_task_profile(profile):
            from core.hitl_runtime_state import (
                HitlRuntimeState,
                worker_command_requires_resume,
            )

            pending_command = HitlRuntimeState(self.work_dir).pending_worker_command()
            if worker_command_requires_resume(pending_command):
                allowed_worker_commands.add("hitl-resume-worker-request")

        self._tool_context = {
            "work_dir": str(self.work_dir.resolve()),
            "pipeline_stage": self.pipeline_stage,
            "hitl_stage": hitl_stage,
            "command_profile": profile,
            "actor": normalized_actor,
            "level": "C",
            "provenance": normalized_provenance,
            **(
                {"proposal_preparation_attempt_id": normalized_preparation_attempt_id}
                if profile != "default"
                or normalized_discussion_final_owner
                or normalized_planning_final_owner
                else {}
            ),
            **(
                {
                    "proposal_discussion_attempt_dir": str(
                        normalized_proposal_discussion_attempt_dir
                    )
                }
                if normalized_proposal_discussion_attempt_dir is not None
                else {}
            ),
            **(
                {
                    "planning_discussion_attempt_dir": str(
                        normalized_planning_discussion_attempt_dir
                    )
                }
                if normalized_planning_discussion_attempt_dir is not None
                else {}
            ),
            **(
                {
                    "planning_discussion_record_dir": str(
                        normalized_planning_discussion_record_dir
                    )
                }
                if normalized_planning_discussion_record_dir is not None
                else {}
            ),
            **(
                {"planning_discussion_stage_owner": normalized_planning_stage_owner}
                if normalized_planning_stage_owner is not None
                else {}
            ),
            "proposal_discussion_final_owner": normalized_discussion_final_owner,
            "planning_discussion_final_owner": normalized_planning_final_owner,
            "planning_discussion_prompt_composer": planning_discussion_prompt_composer,
            "planning_discussion_reopen_capacity_validator": (
                planning_discussion_reopen_capacity_validator
            ),
            **(
                {"scoped_task_cancel_event": scoped_task_cancel_event}
                if scoped_task_cancel_event is not None
                else {}
            ),
            "idea_visibility": dict(idea_visibility) if idea_visibility is not None else None,
            "requires_human_approval": requires_human_approval,
            "hitl_mode": self.hitl_mode.value,
            "allow_scoring_approval": allow_scoring_approval,
            "proposal_submission_validator": proposal_submission_validator,
            "proposal_review_path": str(Path(proposal_review_path).resolve())
            if proposal_review_path is not None
            else "",
            "supplied_plan_finish_validator": plan_finish_validator,
            "supplied_phase_finish_validator": phase_finish_validator,
            "scoring_handler": scoring_handler,
            "scoring_repair_cleanup": scoring_repair_cleanup,
            "worker_prompt_contexts": dict(worker_prompt_contexts or {}),
            "baseline_construction": bool(baseline_construction),
            "baseline_candidate_manifest": dict(baseline_candidate_manifest or {}),
            "allowed_worker_commands": allowed_worker_commands,
        }
        self._enable_slurm_for_stage()
        self._install_stage_guards(hitl_stage)
        self._phase_finish_result = None
        self._phase_finish_request_key = ""
        self._phase_finish_response = None
        self._proposal_submit_result = None
        self._raised_idea_results = {}
        self._started_scoring_requests = set()
        self._start_idea_tool_server()
        self._write_idea_tool_commands()

    def _install_stage_guards(self, hitl_stage: str) -> None:
        """Install the runtime-owned validation boundary for one worker stage."""
        from core.hitl_workspace_guard import HitlWorkspaceWriteGuard

        self._tool_context["plan_finish_validator"] = None
        self._tool_context["phase_finish_validator"] = None
        profile_spec = _closed_scoped_task_profile_spec(
            self._tool_context.get("command_profile", "")
        )
        if profile_spec is not None and profile_spec["scope_kind"] == "discussion":
            supplied = self._tool_context.get("supplied_phase_finish_validator")
            if callable(supplied):
                self._tool_context["phase_finish_validator"] = supplied
            return
        if hitl_stage == "plan":
            supplied = self._tool_context.get("supplied_plan_finish_validator")
            if callable(supplied):
                self._tool_context["plan_finish_validator"] = supplied
                return
            plan_guard = HitlWorkspaceWriteGuard.capture_public(
                self.work_dir,
                scope=self._workspace_guard_scope(),
            )
            plan_path = self.paths.plan_path.relative_to(self.work_dir).as_posix()

            def validate_plan_finish() -> Dict[str, Any]:
                guard_result = plan_guard.allow_only([plan_path])
                if not bool(guard_result.get("valid")):
                    return guard_result
                return self._validate_living_plan_file()

            self._tool_context["plan_finish_validator"] = validate_plan_finish
            return
        if hitl_stage not in {"execution", "review"}:
            return

        protected_paths = ["scoring/results.json", ".neurico/autoresearch_state.json"]
        if self.pipeline_stage != "rule_maker":
            # Evaluator internals are runtime/rule-maker owned. Their absence
            # from a worker workspace is part of the protected boundary too,
            # so a worker-created replacement is retryable at finish time and
            # can never become the evaluator for a later attempt.
            from core.scoring_seal import SEALED_PATHS

            protected_paths = [
                "scoring/interface.md",
                *(relative.rstrip("/") for relative in SEALED_PATHS),
                *protected_paths,
            ]
        protected_guard = HitlWorkspaceWriteGuard.capture_paths(
            self.work_dir,
            protected_paths,
        )
        supplied = self._tool_context.get("supplied_phase_finish_validator")

        def combined_phase_finish_validator() -> Dict[str, Any]:
            protection = protected_guard.require_unchanged()
            if not bool(protection.get("valid")):
                return protection
            if callable(supplied):
                return supplied()
            return {"valid": True, "issues": []}

        self._tool_context["phase_finish_validator"] = combined_phase_finish_validator

    def _validate_living_plan_file(self) -> Dict[str, Any]:
        """Require the worker-owned plan to remain a regular workspace file."""
        try:
            plan = self.paths.plan_path
            relative = plan.relative_to(self.work_dir.resolve())
            if not relative.parts:
                raise ValueError("missing workspace-relative plan path")
            stats = plan.lstat()
            if stat.S_ISLNK(stats.st_mode) or not stat.S_ISREG(stats.st_mode):
                raise ValueError("living plan must be a regular file")
            if not plan.read_text(encoding="utf-8").strip():
                raise ValueError("living plan must not be empty")
        except (OSError, ValueError) as exc:
            return {"valid": False, "issues": [f"Invalid living plan: {exc}"]}
        return {"valid": True, "issues": []}

    def transition_worker_stage(self, to_stage: str, *, prompt_block: str = "") -> None:
        """Move one live worker session to its next runtime-owned HITL stage.

        A stage prompt and command surface are a single protocol boundary.  This
        method is deliberately the only in-session transition path so a worker
        cannot receive execution instructions while plan guards remain active.
        """
        self._require_default_worker_state("worker stage transitions")
        from_stage = str(self._tool_context.get("hitl_stage", self.current_hitl_stage))
        allowed = {"plan": {"execution"}, "execution": {"review"}}
        if to_stage not in allowed.get(from_stage, set()):
            raise HitlValidationError(
                f"Invalid HITL worker stage transition: {from_stage} -> {to_stage}."
            )
        self._tool_context["hitl_stage"] = to_stage
        self.current_hitl_stage = to_stage
        self._tool_context["requires_human_approval"] = False
        self._tool_context["allowed_worker_commands"] = self._worker_commands_for_stage(to_stage)
        if to_stage == "execution":
            self._tool_context["planning_discussion_final_owner"] = False
        if self._time_budget_command_available():
            self._tool_context["allowed_worker_commands"].add("hitl-time-budget")
        self._enable_slurm_for_stage()
        self._install_stage_guards(to_stage)
        self._write_idea_tool_commands()
        if prompt_block:
            from core.hitl_runtime_state import HitlRuntimeState

            HitlRuntimeState(self.work_dir).update_worker_continuation(
                hitl_stage=to_stage,
                prompt_block=prompt_block,
                status="running",
            )

    @staticmethod
    def _worker_commands_for_stage(hitl_stage: str) -> set[str]:
        """Return the command surface owned by one worker invocation.

        The worker receives read/reporting commands plus the one workflow
        transition appropriate to its stage.  Runtime can later add the resume
        command only when it launches a replacement against a held request.
        """
        commands = {"hitl-report-idea", "hitl-view-ideas"}
        if hitl_stage == "proposal":
            commands.update({"hitl-submit-proposal", "view_current_frontier"})
        elif hitl_stage in {"execution", "review"}:
            commands.update({"hitl-raise-idea", "hitl-finish-phase"})
        else:
            commands.add("hitl-finish-phase")
        return commands

    def _enable_worker_command(self, command_name: str) -> None:
        self._require_default_worker_state("dynamic worker commands")
        if command_name not in _WORKER_COMMAND_MODULES:
            raise HitlValidationError(f"Unknown HITL worker command: {command_name}")
        commands = self._tool_context.get("allowed_worker_commands")
        if not isinstance(commands, set):
            commands = set(commands or [])
            self._tool_context["allowed_worker_commands"] = commands
        if command_name not in commands:
            commands.add(command_name)
            self._write_idea_tool_commands()

    def _time_budget_command_available(self) -> bool:
        from core.hitl_run_control import current_hitl_run_time_usage

        return current_hitl_run_time_usage(self.work_dir) is not None

    def _require_worker_command(self, command_name: str) -> None:
        commands = self._tool_context.get("allowed_worker_commands")
        allowed = set(commands or [])
        if command_name in allowed:
            profile = str(self._tool_context.get("command_profile", ""))
            if profile in _DISCUSSION_COMMAND_PROFILES:
                self._discussion_task_state_context(
                    allow_completed=command_name
                    in {"hitl-finish-discussion-turn", "hitl-decide-discussion"}
                )
            return
        stage = str(self._tool_context.get("hitl_stage", self.current_hitl_stage))
        available = ", ".join(f"`{name}`" for name in sorted(allowed)) or "none"
        raise HitlValidationError(
            "HITL_ERROR command_unavailable\n"
            f"`{command_name}` is not available during the current {stage} worker invocation.\n"
            f"Runtime currently allows: {available}.\n"
            "Follow the current runtime instruction and retry only with an available command."
        )

    def _require_default_worker_state(self, operation: str) -> None:
        profile = str(self._tool_context.get("command_profile", "default"))
        if profile != "default":
            raise HitlValidationError(
                f"Scoped proposal task sessions do not use global {operation}."
            )

    def require_scoped_task_session_boundary(self) -> None:
        """Require ordinary worker lifecycle state to be terminal before scoped tasks."""

        from core.hitl_runtime_state import HitlRuntimeState, worker_command_requires_resume

        state = HitlRuntimeState(self.work_dir)
        pending = state.pending_worker_command()
        continuation = state.worker_continuation()
        status = str((pending or {}).get("status", "")).strip()
        if worker_command_requires_resume(pending) or (
            isinstance(pending, dict) and status not in {"resolved", "cancelled"}
        ):
            raise HitlValidationError(
                "Scoped proposal tasks cannot start while an ordinary worker request is unresolved."
            )
        if isinstance(continuation, dict):
            raise HitlValidationError(
                "Scoped proposal tasks cannot start while an ordinary worker continuation exists."
            )

    def register_worker_prompt(self, prompt_block: str) -> None:
        """Persist the runtime-owned continuation point for the active worker.

        A provider process can exit after receiving feedback or phase approval.
        The worker never owns this state: runtime records the exact already-rendered
        prompt and may launch a continuation worker against the same tool server.
        """
        self._require_default_worker_state("worker continuation state")
        prompt = _require_text(prompt_block, "prompt_block", "HITL worker continuation")
        from core.hitl_runtime_state import HitlRuntimeState

        HitlRuntimeState(self.work_dir).record_worker_continuation(
            {
                "pipeline_stage": self.pipeline_stage,
                "hitl_stage": str(self._tool_context.get("hitl_stage", self.current_hitl_stage)),
                "actor": str(self._tool_context.get("actor", self.pipeline_stage)),
                "provenance": dict(self._tool_context.get("provenance") or {}),
                "hitl_mode": self.hitl_mode.value,
                "prompt_block": prompt,
                "replacement_count": 0,
                "status": "running",
            }
        )

    def _update_worker_continuation(
        self,
        *,
        prompt_block: Optional[str] = None,
        hitl_stage: Optional[str] = None,
        status: Optional[str] = None,
    ) -> None:
        self._require_default_worker_state("worker continuation state")
        updates: Dict[str, Any] = {}
        if prompt_block:
            updates["prompt_block"] = prompt_block
        if hitl_stage:
            updates["hitl_stage"] = hitl_stage
        if status:
            updates["status"] = status
        if updates:
            from core.hitl_runtime_state import HitlRuntimeState

            HitlRuntimeState(self.work_dir).update_worker_continuation(**updates)

    def _clear_worker_continuation(self) -> None:
        self._require_default_worker_state("worker continuation state")
        from core.hitl_runtime_state import HitlRuntimeState

        HitlRuntimeState(self.work_dir).clear_worker_continuation()

    def set_scoring_result(self, scorer_result: Dict[str, Any]) -> None:
        """Attach a runtime-owned initial-stage scoring result to phase completion."""
        if not isinstance(scorer_result, dict):
            raise HitlValidationError("Runtime scorer result must be a JSON object.")
        self._tool_context["scorer_result"] = dict(scorer_result)

    def set_scored_candidate(self, candidate: Dict[str, Any]) -> None:
        """Attach the finalized AutoResearch candidate to the held finish request."""
        if not isinstance(candidate, dict):
            raise HitlValidationError("Runtime scored candidate must be a JSON object.")
        self._tool_context["scored_candidate"] = dict(candidate)

    def worker_continuation(self) -> Optional[Dict[str, Any]]:
        """Return the runtime-owned replacement-worker state, when present."""
        self._require_default_worker_state("worker continuation state")
        from core.hitl_runtime_state import HitlRuntimeState

        continuation = HitlRuntimeState(self.work_dir).worker_continuation()
        return dict(continuation) if isinstance(continuation, dict) else None

    def _record_worker_provider_result(self, result: Dict[str, Any]) -> None:
        """Stop after the active continuation exhausts its provider attempts."""
        self._require_default_worker_state("worker provider-failure state")
        failed = _provider_failure_counter_update(result)
        if failed is None:
            return

        from core.hitl_runtime_state import HitlRuntimeState

        failures = HitlRuntimeState(self.work_dir).record_worker_provider_result(
            failed=failed
        )
        self._stop_after_provider_failure_threshold(failures)

    @staticmethod
    def _stop_after_provider_failure_threshold(failures: int) -> None:
        if failures < MAX_CONSECUTIVE_PROVIDER_FAILURES:
            return

        from core.hitl_run_control import (
            HitlRunStopRequested,
            active_hitl_run_stop_control,
        )

        control = active_hitl_run_stop_control()
        if control is not None:
            control.request(requested_by="provider_unavailable")
        raise HitlRunStopRequested(
            "HITL run stopped after three consecutive provider process failures."
        )

    def resolved_worker_response(self) -> Optional[Dict[str, Any]]:
        """Return the response retained for an idempotent worker-command retry."""
        self._require_default_worker_state("pending worker state")
        from core.hitl_runtime_state import HitlRuntimeState

        pending = HitlRuntimeState(self.work_dir).pending_worker_command()
        if not isinstance(pending, dict) or pending.get("status") != "resolved":
            return None
        response = pending.get("response")
        return dict(response) if isinstance(response, dict) else None

    def _replacement_prompt_after_worker_exit(
        self,
        prompt_block: str,
        result: Dict[str, Any],
    ) -> str:
        """Report prior job cleanup only when runtime actually performed it."""
        prompt = str(prompt_block).strip()
        if not result.get("background_processes_terminated"):
            return prompt
        notice = _load_hitl_template(
            "worker_previous_background_jobs_terminated.txt"
        ).strip()
        return f"{notice}\n\n{prompt}"

    def _pending_worker_request_replacement(
        self,
        *,
        phase: str,
        worker_name: str,
        result: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Reconnect a replacement worker to one durable held command."""
        self._require_default_worker_state("pending worker state")
        from core.hitl_runtime_state import HitlRuntimeState, worker_command_requires_resume

        state = HitlRuntimeState(self.work_dir)
        pending = state.pending_worker_command()
        continuation = state.worker_continuation()
        if not worker_command_requires_resume(pending) or not isinstance(continuation, dict):
            return None
        if not str(continuation.get("prompt_block", "")).strip():
            return None

        prompt_block = self._replacement_prompt_after_worker_exit(
            _load_hitl_template("worker_resume_pending_request.txt"),
            result,
        )
        self._update_worker_continuation(
            prompt_block=prompt_block,
            hitl_stage=str(continuation.get("hitl_stage", "")).strip() or None,
            status="replacement_pending",
        )
        state.mark_worker_replacement()
        self._enable_worker_command("hitl-resume-worker-request")
        return {
            "status": "replacement",
            "approved": False,
            "replacement": True,
            "prompt_block": prompt_block,
            "phase": phase,
            "worker_exit_warning": (
                f"{worker_name} exited while a runtime-held request still required replay. "
                "Runtime terminated its remaining processes and will reconnect a "
                "replacement worker to the preserved request."
            ),
        }

    def _join_live_worker_request_handler(self) -> None:
        """Finish any active runtime-held request before handling worker exit."""
        # The handler owns this lock from validation, before its durable record
        # exists, through review and result handling.
        with self._worker_request_lock:
            pass

    def idea_tool_env(self, base_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        env = dict(base_env or os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        if _is_closed_scoped_task_profile(
            self._tool_context.get("command_profile", "")
        ):
            # Scoped proposal tasks are read-only. Match NeuriCo's Docker
            # runtime so importing workspace modules cannot create bytecode.
            env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["NEURICO_HITL_URL"] = self._tool_url
        env["NEURICO_HITL_TOKEN"] = self._tool_token
        if self._slurm_owner:
            env["NEURICO_SLURM_OWNER"] = self._slurm_owner
        env["NEURICO_PROJECT_ROOT"] = str(Path(__file__).resolve().parents[2])
        env["NEURICO_PYTHON"] = sys.executable
        env["NEURICO_HITL_MODE"] = self.hitl_mode.value
        env["PATH"] = f"{self.paths.tool_bin_dir}{os.pathsep}{env.get('PATH', '')}"
        if self.use_hitl_autoresearch_whiteboard:
            from core.hitl_whiteboard import hitl_whiteboard_env

            env.update(hitl_whiteboard_env())
        return env

    def clear_idea_tool_context(self) -> None:
        mutation_gated_session = (
            _is_closed_scoped_task_profile(
                self._tool_context.get("command_profile", "")
            )
            or bool(self._tool_context.get("proposal_discussion_final_owner"))
            or bool(self._tool_context.get("planning_discussion_final_owner"))
        )
        self.stop_idea_tool_server()
        # A stopped worker can unwind before its asynchronous scorer finishes
        # observing the shared stop request. Keep recovery behind that existing
        # ownership boundary so no scorer can publish state after rollback.
        while True:
            with self._scoring_threads_lock:
                active = [
                    thread
                    for thread in self._scoring_threads
                    if thread is not threading.current_thread()
                ]
            if not active:
                break
            for thread in active:
                thread.join()
        self.end_slurm_worker()
        gate = self._tool_lock if mutation_gated_session else nullcontext()
        with gate:
            # A handler which passed the HTTP entry check must either finish
            # before this revocation or revalidate against the cleared command
            # surface at its mutation point.
            self._tool_context = {}
            self._phase_finish_result = None
            self._phase_finish_request_key = ""
            self._phase_finish_response = None
            self._proposal_submit_result = None
            self._raised_idea_results = {}

    def reload_manager_after_state_restore(self) -> None:
        """Refresh long-lived manager caches after private HITL rollback."""
        if self._restore_task_context is not None:
            self._restore_task_context()
        reloader = getattr(self.manager, "reload_after_runtime_restore", None)
        if callable(reloader):
            reloader()

    def abandon_pending_worker_request_for_rollback(self, reason: str) -> None:
        """Cancel a held command before restoring its failed attempt boundary."""
        canceller = getattr(self.manager, "abandon_worker_request_for_rollback", None)
        if callable(canceller):
            canceller(reason)

    def stop_idea_tool_server(self) -> None:
        server = self._tool_server
        if server is not None:
            server.shutdown()
            server.server_close()
        thread = self._tool_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=1)
        self._tool_server = None
        self._tool_thread = None
        self._tool_url = ""
        self._tool_token = ""

    def _visible_idea_records_for_tool(self) -> List[Dict[str, Any]]:
        records = self.log.records()
        visibility = self._tool_context.get("idea_visibility")
        if visibility is None:
            return records
        if not isinstance(visibility, dict):
            raise HitlValidationError("Scoped idea visibility context must be an object.")
        provenance = self._tool_context.get("provenance")
        if not isinstance(provenance, dict):
            raise HitlValidationError("Scoped idea visibility requires runtime provenance.")
        profile = str(self._tool_context.get("command_profile", ""))
        profile_spec = _closed_scoped_task_profile_spec(profile)
        if profile_spec is None:
            raise HitlValidationError(
                "Scoped idea visibility requires a closed task command profile."
            )
        if profile_spec["scope_kind"] == "discussion":
            task_context = self._discussion_task_state_context()
            seed_idea_ids = _normalize_premises(
                visibility.get("seed_idea_ids", ())
            )
            if (
                profile_spec.get("discussion_kind") == "planning"
                and "admitted_proposal_idea_id" in task_context["session"]
            ):
                seed_idea_ids.append(
                    str(task_context["session"]["admitted_proposal_idea_id"])
                )
            return visible_discussion_idea_records(
                records,
                parent_node_id=provenance.get("parent_node_id", ""),
                candidate_attempt_id=provenance.get("attempt_id", ""),
                discussion_turn_id=provenance.get("discussion_turn_id", ""),
                discussion_state=task_context["session"],
                actor=str(self._tool_context.get("actor", "")),
                pipeline_stage=str(self._tool_context.get("pipeline_stage", "")),
                hitl_stage=str(profile_spec["hitl_stage"]),
                discussion_kind=str(profile_spec["discussion_kind"]),
                seed_idea_ids=seed_idea_ids,
            )
        ranked_spec = _RANKED_COMMAND_PROFILES.get(profile)
        if ranked_spec is None:
            raise HitlValidationError(
                "Ranked idea visibility requires a closed ranked command profile."
            )
        return visible_ranked_idea_records(
            records,
            parent_node_id=provenance.get("parent_node_id", ""),
            candidate_attempt_id=provenance.get("attempt_id", ""),
            base_idea_number=visibility.get("base_idea_number"),
            proposal_task_id=provenance.get("proposal_task_id", ""),
            role=str(ranked_spec["role"]),
            seed_idea_ids=visibility.get("seed_idea_ids", ()),
        )

    def validate_visible_idea_premises(self, premises: Any) -> List[str]:
        """Validate premises against the same records exposed by the idea tools."""

        normalized = _normalize_premises(premises)
        if self._tool_context.get("idea_visibility") is not None:
            visible_ids = {
                str(record.get("idea_id", "")).strip()
                for record in self._visible_idea_records_for_tool()
                if str(record.get("idea_id", "")).strip()
            }
            _validate_premises(normalized, visible_ids)
        return normalized

    def _discussion_task_state_context(
        self,
        *,
        allow_completed: bool = False,
    ) -> Dict[str, Any]:
        """Resolve one authenticated task from durable discussion state."""

        from core.hitl_discussion import parse_discussion_task_id
        from core.hitl_runtime_state import HitlRuntimeState, HitlRuntimeStateError

        profile = str(self._tool_context.get("command_profile", ""))
        profile_spec = _DISCUSSION_COMMAND_PROFILES.get(profile)
        if profile_spec is None or self.tool_scope is None:
            raise HitlValidationError(
                "Discussion task access requires a scoped discussion command profile."
            )
        provenance = self._tool_context.get("provenance")
        if not isinstance(provenance, dict):
            raise HitlValidationError("Discussion task access requires runtime provenance.")
        task_id = str(provenance.get("discussion_turn_id", "")).strip()
        try:
            task_identity = parse_discussion_task_id(task_id)
        except ValueError as exc:
            raise HitlValidationError(str(exc)) from exc
        if (
            task_id != self.tool_scope
            or task_identity.phase not in profile_spec["discussion_phases"]
        ):
            raise HitlValidationError(
                "Discussion task access does not match its authenticated task session."
            )
        state = HitlRuntimeState(self.work_dir)
        discussion_kind = str(profile_spec["discussion_kind"])
        stage_owner = self._tool_context.get("planning_discussion_stage_owner")
        identity: Dict[str, str] = {}
        planning_binding = None
        if discussion_kind == "planning" and isinstance(stage_owner, dict):
            try:
                planning_binding = state.bind_stage_planning_discussion(
                    owner=stage_owner
                )
            except HitlRuntimeStateError as exc:
                raise HitlValidationError(str(exc)) from exc
        else:
            identity = {
                "parent_node_sha": str(
                    provenance.get("parent_node_id", "")
                ).strip(),
                "preparation_attempt_id": str(
                    self._tool_context.get("proposal_preparation_attempt_id", "")
                ).strip(),
                "candidate_attempt_id": str(
                    provenance.get("attempt_id", "")
                ).strip(),
            }
            if not all(identity.values()):
                raise HitlValidationError(
                    "Discussion task access has incomplete identity."
                )
            if discussion_kind == "planning":
                planning_binding = state.bind_candidate_planning_discussion(**identity)
        try:
            if discussion_kind == "proposal" and allow_completed:
                session = state.proposal_discussion_snapshot(**identity)
                task = state.proposal_discussion_task_snapshot(
                    **identity,
                    discussion_task_id=task_id,
                )
            elif discussion_kind == "proposal":
                active = state.active_proposal_discussion_task_snapshot(
                    **identity,
                    discussion_task_id=task_id,
                )
                session = active["session"]
                task = active["task"]
            elif allow_completed:
                session = planning_binding.snapshot()
                task = planning_binding.task_snapshot(task_id)
            else:
                active = planning_binding.task_snapshot(
                    task_id,
                    require_active=True,
                )
                session = active["session"]
                task = active["task"]
        except HitlRuntimeStateError as exc:
            raise HitlValidationError(str(exc)) from exc
        expected_kind = "decision" if task_identity.phase == "decision" else "contribution"
        if task.get("kind") != expected_kind:
            raise HitlValidationError("Discussion task kind does not match its task identity.")
        if allow_completed and task.get("result_record_id") is None:
            try:
                if discussion_kind == "proposal":
                    active = state.active_proposal_discussion_task_snapshot(
                        **identity,
                        discussion_task_id=task_id,
                    )
                else:
                    active = planning_binding.task_snapshot(
                        task_id,
                        require_active=True,
                    )
            except HitlRuntimeStateError as exc:
                raise HitlValidationError(str(exc)) from exc
            session = active["session"]
            task = active["task"]
        visibility = self._tool_context.get("idea_visibility")
        if (
            not isinstance(visibility, dict)
            or visibility.get("base_idea_number") != session.get("base_idea_number")
            or visibility.get("whiteboard_boundary_sha")
            != session.get("whiteboard_boundary_sha")
        ):
            raise HitlValidationError(
                "Discussion task visibility does not match its durable meeting boundary."
            )
        if (
            discussion_kind == "planning"
            and not isinstance(stage_owner, dict)
            and str(
                provenance.get("proposal_idea_id", "")
            ).strip()
            != str(session.get("admitted_proposal_idea_id", "")).strip()
        ):
            raise HitlValidationError(
                "Planning discussion task does not match its admitted proposal premise."
            )
        return {
            "state": state,
            "identity": identity,
            "planning_binding": planning_binding,
            "session": session,
            "task": task,
            "task_id": task_id,
            "task_identity": task_identity,
            "profile": profile,
            "discussion_kind": discussion_kind,
        }

    def _ranked_task_state_context(
        self,
        *,
        allow_completed_prior_stage: bool = False,
    ) -> Dict[str, Any]:
        """Resolve one authenticated ranked task from durable round state."""

        from core.hitl_proposal_round import parse_proposal_task_id
        from core.hitl_runtime_state import HitlRuntimeState, HitlRuntimeStateError

        profile = str(self._tool_context.get("command_profile", ""))
        profile_spec = _RANKED_COMMAND_PROFILES.get(profile)
        if profile_spec is None or self.tool_scope is None:
            raise HitlValidationError(
                "Proposal task finalization requires a scoped ranked command profile."
            )
        provenance = self._tool_context.get("provenance")
        if not isinstance(provenance, dict):
            raise HitlValidationError("Proposal task finalization requires runtime provenance.")
        task_id = str(provenance.get("proposal_task_id", "")).strip()
        try:
            task_identity = parse_proposal_task_id(task_id)
        except ValueError as exc:
            raise HitlValidationError(str(exc)) from exc
        role = str(profile_spec["role"])
        if task_id != self.tool_scope or task_identity.role != role:
            raise HitlValidationError(
                "Proposal task finalization does not match its authenticated task session."
            )
        identity = {
            "parent_node_sha": str(provenance.get("parent_node_id", "")).strip(),
            "preparation_attempt_id": str(
                self._tool_context.get("proposal_preparation_attempt_id", "")
            ).strip(),
            "candidate_attempt_id": str(provenance.get("attempt_id", "")).strip(),
            "round_ordinal": task_identity.round_ordinal,
        }
        if not all(str(value).strip() for value in identity.values()):
            raise HitlValidationError("Proposal task finalization has incomplete round identity.")
        state = HitlRuntimeState(self.work_dir)
        try:
            round_state = state.proposal_round_snapshot(**identity)
        except HitlRuntimeStateError as exc:
            raise HitlValidationError(str(exc)) from exc
        task = round_state.get("tasks", {}).get(task_id)
        if not isinstance(task, dict) or task.get("role") != role:
            raise HitlValidationError("No matching proposal task exists in the active round.")
        active_stage = str(round_state.get("stage", ""))
        expected_stages = profile_spec.get("round_stages")
        if expected_stages is None:
            expected_stages = frozenset({str(profile_spec["round_stage"])})
        if active_stage not in expected_stages:
            stage_order = {
                "proposing": 0,
                "verifying": 1,
                "reviewing": 2,
                "manager_selection": 3,
                "selected": 4,
            }
            completed_prior_stage = bool(
                allow_completed_prior_stage
                and task.get("result_idea_id") is not None
                and stage_order.get(active_stage, -1)
                > max(stage_order.get(str(stage), -1) for stage in expected_stages)
            )
            if not completed_prior_stage:
                raise HitlValidationError(
                    "Proposal task finalization does not match the active round stage."
                )
        visibility = self._tool_context.get("idea_visibility")
        if not isinstance(visibility, dict) or visibility.get(
            "base_idea_number"
        ) != round_state.get("base_idea_number"):
            raise HitlValidationError(
                "Proposal task idea visibility does not match the active round boundary."
            )
        seed_idea_ids = _normalize_premises(visibility.get("seed_idea_ids"))
        if role == "proposer":
            expected_seed_ids: List[str] = []
        elif role == "verifier":
            assigned_id = str(task.get("assigned_proposal_idea_id") or "").strip()
            expected_seed_ids = [assigned_id] if assigned_id else []
        else:
            dependencies = self._ranked_round_results(round_state)
            expected_seed_ids = [
                *dependencies["candidate_ids"],
                *dependencies["verification_ids"],
            ]
        if len(seed_idea_ids) != len(expected_seed_ids) or set(seed_idea_ids) != set(
            expected_seed_ids
        ):
            raise HitlValidationError(
                "Proposal task idea visibility does not match its runtime-owned dependencies."
            )
        return {
            "state": state,
            "identity": identity,
            "round_state": round_state,
            "task": task,
            "task_id": task_id,
            "role": role,
        }

    @staticmethod
    def _ranked_round_results(round_state: Dict[str, Any]) -> Dict[str, List[str]]:
        """Derive canonical candidates and their assigned verifications."""

        from core.hitl_proposal_round import proposal_round_results

        try:
            return proposal_round_results(round_state)
        except ValueError as exc:
            raise HitlValidationError(str(exc)) from exc

    def _validate_ranked_task_workspace(self, role: str) -> None:
        validator_name = (
            "proposal_submission_validator" if role == "proposer" else "phase_finish_validator"
        )
        validator = self._tool_context.get(validator_name)
        if not callable(validator):
            raise HitlValidationError(
                "Proposal task finalization is missing its workspace boundary validator."
            )
        try:
            validation = validator()
        except BaseException:
            cancel_event = self._tool_context.get("scoped_task_cancel_event")
            if isinstance(cancel_event, threading.Event):
                cancel_event.set()
            raise
        if not isinstance(validation, dict) or not bool(validation.get("valid")):
            cancel_event = self._tool_context.get("scoped_task_cancel_event")
            if isinstance(cancel_event, threading.Event):
                cancel_event.set()
            issues = validation.get("issues", []) if isinstance(validation, dict) else []
            if not isinstance(issues, list):
                issues = [str(issues)]
            details = "\n".join(f"- {str(issue)}" for issue in issues if str(issue).strip())
            raise HitlValidationError(
                "HITL_ERROR proposal_task_workspace_boundary\n"
                "Runtime rejected this conclusion because the ranked proposal task changed "
                "its read-only workspace boundary."
                + (f"\n{details}" if details else "")
                + "\nRestore the task workspace boundary, then retry the same finish command."
            )

    def _validate_discussion_task_workspace(self, *, discussion_kind: str) -> None:
        validator = self._tool_context.get("phase_finish_validator")
        if not callable(validator):
            raise HitlValidationError(
                "Discussion task finalization is missing its workspace boundary validator."
            )
        try:
            validation = validator()
        except BaseException:
            cancel_event = self._tool_context.get("scoped_task_cancel_event")
            if isinstance(cancel_event, threading.Event):
                cancel_event.set()
            raise
        if not isinstance(validation, dict) or not bool(validation.get("valid")):
            cancel_event = self._tool_context.get("scoped_task_cancel_event")
            if isinstance(cancel_event, threading.Event):
                cancel_event.set()
            issues = validation.get("issues", []) if isinstance(validation, dict) else []
            if not isinstance(issues, list):
                issues = [str(issues)]
            details = "\n".join(
                f"- {str(issue)}" for issue in issues if str(issue).strip()
            )
            raise HitlValidationError(
                f"HITL_ERROR {discussion_kind}_discussion_workspace_boundary\n"
                "Runtime rejected this result because the discussion task changed "
                "its read-only workspace or whiteboard boundary."
                + (f"\n{details}" if details else "")
                + "\nRestore the task boundary, then retry the same finish command."
            )

    def _proposal_discussion_record_store(self):
        from core.hitl_proposal_discussion import ProposalDiscussionRecordStore

        attempt_dir = str(
            self._tool_context.get("proposal_discussion_attempt_dir", "")
        ).strip()
        if not attempt_dir:
            raise HitlValidationError("Discussion task has no public record directory.")
        return ProposalDiscussionRecordStore(Path(attempt_dir))

    def _planning_discussion_record_store(self):
        from core.hitl_planning_discussion import PlanningDiscussionRecordStore

        record_dir = str(
            self._tool_context.get("planning_discussion_record_dir", "")
        ).strip()
        if record_dir:
            return PlanningDiscussionRecordStore.from_root(Path(record_dir))
        attempt_dir = str(
            self._tool_context.get("planning_discussion_attempt_dir", "")
        ).strip()
        if not attempt_dir:
            raise HitlValidationError("Discussion task has no public record directory.")
        return PlanningDiscussionRecordStore(Path(attempt_dir))

    def _discussion_record_store(self, task_context: Dict[str, Any]):
        if task_context.get("discussion_kind") == "planning":
            return self._planning_discussion_record_store()
        return self._proposal_discussion_record_store()

    def _normalize_discussion_task_output(
        self,
        payload: Dict[str, Any],
        task_context: Dict[str, Any],
    ) -> Dict[str, Any]:
        from core.hitl_manager_context import estimate_compact_json_tokens
        if task_context.get("discussion_kind") == "planning":
            from core.hitl_planning_discussion import (
                normalize_planning_discussion_record as normalize_record,
            )
        else:
            from core.hitl_proposal_discussion import (
                normalize_proposal_discussion_record as normalize_record,
            )

        if not isinstance(payload, dict):
            raise HitlValidationError("Discussion task finish payload must be a JSON object.")
        try:
            record = normalize_record(
                task_context["task_id"],
                task_context["task"]["kind"],
                payload,
            )
        except ValueError as exc:
            raise HitlValidationError(str(exc)) from exc
        normalized = record["result"]
        contribution = normalized.get("contribution")
        if contribution is not None:
            estimated_tokens = estimate_compact_json_tokens(record)
            if estimated_tokens > MAX_DISCUSSION_CONTRIBUTION_ESTIMATED_TOKENS:
                raise HitlValidationError(
                    "Discussion contribution exceeds the 2,000 estimated-token limit."
                )
        return normalized

    def _validate_discussion_result_reference(
        self,
        task_context: Dict[str, Any],
    ) -> Dict[str, Any]:
        record_id = str(task_context["task"].get("result_record_id") or "").strip()
        if record_id != task_context["task_id"]:
            raise HitlValidationError(
                "Completed discussion task has an invalid public record reference."
            )
        matches = [
            record
            for record in self._discussion_record_store(task_context).records()
            if record.get("record_id") == record_id
        ]
        if len(matches) != 1:
            raise HitlValidationError(
                "Completed discussion task references a missing or duplicate public record."
            )
        record = matches[0]
        if record.get("kind") != task_context["task"]["kind"]:
            raise HitlValidationError(
                "Completed discussion task references the wrong public record kind."
            )
        if record["kind"] == "decision" and record["result"].get("choice") != (
            task_context["task"].get("choice")
        ):
            raise HitlValidationError(
                "Completed discussion decision does not match durable scheduling state."
            )
        return record

    def _scoped_task_cancelled(self) -> bool:
        cancel_event = self._tool_context.get("scoped_task_cancel_event")
        return isinstance(cancel_event, threading.Event) and cancel_event.is_set()

    def _reject_cancelled_scoped_task_mutation(self) -> None:
        if self._scoped_task_cancelled():
            raise HitlValidationError(
                "This scoped proposal stage was cancelled. Do not issue further "
                "mutating commands from this worker session."
            )

    @staticmethod
    def _require_exact_payload_fields(
        payload: Dict[str, Any],
        *,
        fields: set[str],
        context: str,
    ) -> None:
        unexpected = sorted(set(payload) - fields)
        missing = sorted(fields - set(payload))
        if missing:
            raise HitlValidationError(
                f"{context} is missing required field(s): {', '.join(missing)}."
            )
        if unexpected:
            raise HitlValidationError(
                f"{context} contains unsupported field(s): {', '.join(unexpected)}."
            )

    def _normalize_ranked_task_output(
        self,
        payload: Dict[str, Any],
        task_context: Dict[str, Any],
    ) -> tuple[Dict[str, Any], Dict[str, List[str]]]:
        if not isinstance(payload, dict):
            raise HitlValidationError("Proposal task finish payload must be a JSON object.")
        role = str(task_context["role"])
        dependencies: Dict[str, List[str]] = {
            "candidate_ids": [],
            "verification_ids": [],
        }
        if role == "proposer":
            self._require_exact_payload_fields(
                payload,
                fields={"proposal_type", "premises", "proposal"}
                | (payload.keys() & _DECISION_SCOPE_FIELDS),
                context="Proposal candidate output",
            )
            record = self._record_from_proposal_tool_payload(payload)
            premises = self.validate_visible_idea_premises(record.get("premises"))
            if not premises:
                raise HitlValidationError(
                    "Proposal candidate output requires at least one finalized premise."
                )
            return {
                "proposal_type": record["proposal_type"],
                "premises": premises,
                "proposal": record["proposal"],
                **_decision_scope_metadata(record),
            }, dependencies

        if role == "verifier":
            self._require_exact_payload_fields(
                payload,
                fields={"premises", "assessment"},
                context="Proposal verification output",
            )
            supplied_premises = self.validate_visible_idea_premises(payload.get("premises"))
            assigned_id = str(task_context["task"].get("assigned_proposal_idea_id") or "").strip()
            if not assigned_id:
                raise HitlValidationError("Proposal verifier task has no assigned proposal.")
            dependencies["candidate_ids"] = [assigned_id]
            return {
                "premises": [premise for premise in supplied_premises if premise != assigned_id],
                "assessment": _require_text(
                    payload.get("assessment"),
                    "assessment",
                    "Proposal verification output",
                ),
            }, dependencies

        if role == "reviewer":
            self._require_exact_payload_fields(
                payload,
                fields={"ranking", "premises", "assessment"},
                context="Proposal review output",
            )
            dependencies = self._ranked_round_results(task_context["round_state"])
            ranking = _normalize_proposal_ranking(payload.get("ranking"))
            _validate_proposal_ranking_candidates(
                ranking,
                existing_records=self.log.records(),
                expected_candidate_ids=dependencies["candidate_ids"],
            )
            supplied_premises = self.validate_visible_idea_premises(payload.get("premises"))
            mandatory = set([*dependencies["candidate_ids"], *dependencies["verification_ids"]])
            return {
                "ranking": ranking,
                "premises": [premise for premise in supplied_premises if premise not in mandatory],
                "assessment": _require_text(
                    payload.get("assessment"),
                    "assessment",
                    "Proposal review output",
                ),
            }, dependencies

        raise HitlValidationError("Unsupported proposal task role.")

    def _ranked_task_result_record(
        self,
        *,
        role: str,
        normalized_output: Dict[str, Any],
        dependencies: Dict[str, List[str]],
    ) -> Dict[str, Any]:
        provenance = self._tool_context.get("provenance")
        if role == "proposer":
            return self._record_from_proposal_tool_payload(normalized_output)
        if role == "verifier":
            record: Dict[str, Any] = {
                "pipeline_stage": "experiment_runner",
                "hitl_stage": "review",
                "idea_type": "evidence",
                "idea_category": "proposal_verification",
                "level": "C",
                "actor": "proposal_verifier",
                "premises": _normalize_premises(
                    [
                        *normalized_output["premises"],
                        *dependencies["candidate_ids"],
                    ]
                ),
                "context": "Scientific verification of one proposal candidate.",
                "related_artifacts": [],
                "evidence": normalized_output["assessment"],
                "raised": False,
            }
        elif role == "reviewer":
            record = {
                "pipeline_stage": "experiment_runner",
                "hitl_stage": "review",
                "idea_type": "evidence",
                "idea_category": "proposal_review",
                "level": "C",
                "actor": "proposal_reviewer",
                "premises": _normalize_premises(
                    [
                        *normalized_output["premises"],
                        *dependencies["candidate_ids"],
                        *dependencies["verification_ids"],
                    ]
                ),
                "context": "Independent comparative review of current proposal candidates.",
                "related_artifacts": [],
                "evidence": normalized_output["assessment"],
                "ranking": normalized_output["ranking"],
                "raised": False,
            }
        else:
            raise HitlValidationError("Unsupported proposal task role.")
        _apply_runtime_provenance(record, provenance)
        return record

    def _idea_record_by_id(self, idea_id: str) -> Optional[Dict[str, Any]]:
        matches = [record for record in self.log.records() if record.get("idea_id") == idea_id]
        if len(matches) > 1:
            raise HitlValidationError(f"Finalized HITL idea ID is duplicated: {idea_id}.")
        return matches[0] if matches else None

    def _unreferenced_ranked_task_results(self, role: str) -> List[Dict[str, Any]]:
        provenance = _runtime_provenance(self._tool_context.get("provenance"))
        actor = {
            "proposer": "autoresearch_proposer",
            "verifier": "proposal_verifier",
            "reviewer": "proposal_reviewer",
        }[role]
        return [
            record
            for record in self.log.records()
            if record.get("actor") == actor
            and all(str(record.get(key, "")) == value for key, value in provenance.items())
            and (
                (role == "proposer" and record.get("idea_type") == "proposal")
                or (
                    role == "verifier"
                    and record.get("idea_type") == "evidence"
                    and record.get("idea_category") == "proposal_verification"
                )
                or (
                    role == "reviewer"
                    and record.get("idea_type") == "evidence"
                    and record.get("idea_category") == "proposal_review"
                )
            )
        ]

    @staticmethod
    def _ranked_task_instruction(role: str) -> str:
        return {
            "proposer": "The proposal candidate is recorded. Stop proposal generation now.",
            "verifier": "The proposal verification is recorded. Stop verification now.",
            "reviewer": "The proposal review is recorded. Stop review now.",
        }[role]

    def finish_proposal_discussion_task(
        self,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Commit one speaking or decision result through durable state first."""

        from core.hitl_runtime_state import HitlRuntimeStateError

        with self._tool_lock:
            self._reject_cancelled_scoped_task_mutation()
            task_context = self._discussion_task_state_context(allow_completed=True)
            self._validate_discussion_task_workspace(
                discussion_kind=task_context["discussion_kind"]
            )
            normalized = self._normalize_discussion_task_output(payload, task_context)
            task = task_context["task"]
            if task.get("result_record_id") is not None:
                record = self._validate_discussion_result_reference(task_context)
                if record["result"] != normalized:
                    raise HitlValidationError(
                        "Discussion task is already complete with a different result."
                    )
                self._tool_context["scoped_task_terminal"] = True
                return {
                    "status": "recorded",
                    "record_id": record["record_id"],
                    "instruction": "The discussion task is recorded. Stop this worker session.",
                }

            store = self._discussion_record_store(task_context)
            if task.get("pending_finalization") is None and any(
                record.get("record_id") == task_context["task_id"]
                for record in store.records()
            ):
                raise HitlValidationError(
                    "Discussion task has an unreferenced public result. Runtime will not "
                    "adopt artifact content into task state."
                )
            if (
                task_context["discussion_kind"] == "proposal"
                and task.get("pending_finalization") is None
                and normalized.get("choice") == "continue"
            ):
                self._validate_proposal_discussion_continue_capacity(
                    task_context=task_context,
                    result=normalized,
                )
            if (
                task_context["discussion_kind"] == "proposal"
                and task.get("pending_finalization") is None
                and normalized.get("choice") == "finalize"
            ):
                self._validate_proposal_discussion_finalize_capacity(
                    task_context=task_context,
                    result=normalized,
                )
            if (
                task_context["discussion_kind"] == "planning"
                and task.get("pending_finalization") is None
                and task_context["task_identity"].phase != "initial"
            ):
                self._validate_planning_discussion_task_capacity(
                    task_context=task_context,
                    result=normalized,
                )
            try:
                if task_context["discussion_kind"] == "planning":
                    intent = task_context["planning_binding"].begin_task_finalization(
                        task_context["task_id"],
                        normalized,
                    )
                else:
                    intent = task_context[
                        "state"
                    ].begin_proposal_discussion_task_finalization(
                        **task_context["identity"],
                        discussion_task_id=task_context["task_id"],
                        normalized_output=normalized,
                    )
            except HitlRuntimeStateError as exc:
                raise HitlValidationError(str(exc)) from exc
            try:
                record = store.append(
                    record_id=task_context["task_id"],
                    kind=task["kind"],
                    result=intent,
                )
            except (RuntimeError, ValueError) as exc:
                raise HitlValidationError(str(exc)) from exc
            try:
                if task_context["discussion_kind"] == "planning":
                    task_context["planning_binding"].complete_task_finalization(
                        task_context["task_id"],
                        intent,
                        record["record_id"],
                    )
                else:
                    task_context[
                        "state"
                    ].complete_proposal_discussion_task_finalization(
                        **task_context["identity"],
                        discussion_task_id=task_context["task_id"],
                        normalized_output=intent,
                        result_record_id=record["record_id"],
                    )
            except HitlRuntimeStateError as exc:
                raise HitlValidationError(str(exc)) from exc
            self._tool_context["scoped_task_terminal"] = True
            return {
                "status": "recorded",
                "record_id": record["record_id"],
                "instruction": "The discussion task is recorded. Stop this worker session.",
            }

    def reconcile_proposal_discussion_task(self) -> Dict[str, Any]:
        """Validate or replay one durable discussion task without launching an agent."""

        with self._tool_lock:
            if self._scoped_task_cancelled():
                return {
                    "status": "cancelled",
                    "complete": False,
                    "cancelled": True,
                    "record_id": None,
                }
            task_context = self._discussion_task_state_context(allow_completed=True)
            self._validate_discussion_task_workspace(
                discussion_kind=task_context["discussion_kind"]
            )
            task = task_context["task"]
            result_record_id = str(task.get("result_record_id") or "").strip()
            pending = task.get("pending_finalization")
            matching_records = [
                record
                for record in self._discussion_record_store(task_context).records()
                if record.get("record_id") == task_context["task_id"]
            ]
            if result_record_id:
                if pending is not None:
                    raise HitlValidationError(
                        "Completed discussion task still owns a pending finalization intent."
                    )
                record = self._validate_discussion_result_reference(task_context)
                self._tool_context["scoped_task_terminal"] = True
                return {
                    "status": "recorded",
                    "complete": True,
                    "record_id": record["record_id"],
                }
            if pending is not None:
                if not isinstance(pending, dict) or not pending:
                    raise HitlValidationError(
                        "Discussion task has an invalid pending finalization intent."
                    )
                finalized = self.finish_proposal_discussion_task(dict(pending))
                return {
                    "status": "recorded",
                    "complete": True,
                    "record_id": finalized["record_id"],
                }
            if matching_records:
                raise HitlValidationError(
                    "Discussion task has an unreferenced public result. Runtime will not "
                    "adopt artifact content into task state."
                )
            return {
                "status": "incomplete",
                "complete": False,
                "record_id": None,
            }

    def proposal_discussion_task_result_after_worker_exit(
        self,
        result: Dict[str, Any],
        *,
        replacement_prompt: str,
        worker_name: str,
    ) -> Dict[str, Any]:
        """Resolve one finite discussion-task process without global continuation."""

        from core.hitl_run_control import (
            HitlRunStopRequested,
            hitl_run_stop_requested,
            raise_if_hitl_run_stop_requested,
        )

        with self._tool_lock:
            task_context = self._discussion_task_state_context(allow_completed=True)
            self._validate_discussion_task_workspace(
                discussion_kind=task_context["discussion_kind"]
            )
            if task_context["task"].get("result_record_id") is not None:
                record = self._validate_discussion_result_reference(task_context)
                self._tool_context["scoped_task_terminal"] = True
                return {
                    "status": "recorded",
                    "complete": True,
                    "replacement": False,
                    "record_id": record["record_id"],
                    "worker_exit_warning": (
                        f"{worker_name} exited after its discussion result was recorded. "
                        "Runtime retained the durable result."
                        if not result.get("success")
                        else ""
                    ),
                }

            pending = task_context["task"].get("pending_finalization")
            if pending is not None:
                if not isinstance(pending, dict) or not pending:
                    raise HitlValidationError(
                        "Discussion task has an invalid pending finalization intent."
                    )
                finalized = self.finish_proposal_discussion_task(dict(pending))
                return {
                    "status": "recorded",
                    "complete": True,
                    "replacement": False,
                    "record_id": finalized["record_id"],
                    "worker_exit_warning": (
                        f"{worker_name} exited while its discussion result commit was pending. "
                        "Runtime completed the durable commit without relaunching the worker."
                    ),
                }

            if hitl_run_stop_requested():
                raise_if_hitl_run_stop_requested()
            if result.get("stopped"):
                raise HitlRunStopRequested("HITL run stop requested by the user.")
            if result.get("cancelled") or self._scoped_task_cancelled():
                return {
                    "status": "cancelled",
                    "complete": False,
                    "replacement": False,
                    "cancelled": True,
                    "record_id": None,
                }

            failed = _provider_failure_counter_update(result)
            if failed is not None:
                if task_context["discussion_kind"] == "planning":
                    failures = task_context["planning_binding"].record_provider_result(
                        task_context["task_id"], failed
                    )
                else:
                    failures = task_context[
                        "state"
                    ].record_proposal_discussion_task_provider_result(
                        **task_context["identity"],
                        discussion_task_id=task_context["task_id"],
                        failed=failed,
                    )
                self._stop_after_provider_failure_threshold(failures)

            prompt_block = self._replacement_prompt_after_worker_exit(
                _require_text(
                    replacement_prompt,
                    "replacement_prompt",
                    "Discussion task replacement",
                ),
                result,
            )
            return {
                "status": "replacement",
                "complete": False,
                "replacement": True,
                "prompt_block": prompt_block,
                "worker_exit_warning": (
                    f"{worker_name} exited before recording its discussion result. Runtime "
                    "will relaunch the same logical task from authoritative meeting state."
                ),
            }

    def finish_ranked_proposal_task(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Commit one authenticated ranked-task result through durable state first."""

        from core.hitl_runtime_state import HitlRuntimeStateError

        with self._tool_lock:
            self._reject_cancelled_scoped_task_mutation()
            task_context = self._ranked_task_state_context()
            role = str(task_context["role"])
            self._validate_ranked_task_workspace(role)
            normalized_output, dependencies = self._normalize_ranked_task_output(
                payload,
                task_context,
            )
            result_record = self._ranked_task_result_record(
                role=role,
                normalized_output=normalized_output,
                dependencies=dependencies,
            )
            result_idea_id = str(task_context["task"].get("result_idea_id") or "").strip()
            if result_idea_id:
                existing = self._idea_record_by_id(result_idea_id)
                if existing is None:
                    raise HitlValidationError(
                        "Completed proposal task references a missing finalized idea."
                    )
                if HitlIdeaLog.logical_payload(existing) != HitlIdeaLog.logical_payload(
                    result_record
                ):
                    raise HitlValidationError(
                        "Proposal task is already complete with a different result."
                    )
                self._tool_context["scoped_task_terminal"] = True
                return {
                    "status": "recorded",
                    "idea_id": result_idea_id,
                    "instruction": self._ranked_task_instruction(role),
                }

            state = task_context["state"]
            state_args = {
                **task_context["identity"],
                "proposal_task_id": task_context["task_id"],
                "role": role,
            }
            if task_context["task"].get("pending_finalization") is None:
                if self._unreferenced_ranked_task_results(role):
                    raise HitlValidationError(
                        "Proposal task has an unreferenced terminal idea. Runtime will not "
                        "adopt idea-log content into task state."
                    )
            try:
                intent = state.begin_proposal_task_finalization(
                    **state_args,
                    normalized_output=normalized_output,
                )
            except HitlRuntimeStateError as exc:
                raise HitlValidationError(str(exc)) from exc
            result_record = self._ranked_task_result_record(
                role=role,
                normalized_output=intent,
                dependencies=dependencies,
            )
            logged = self.log.append(
                result_record,
                idempotent=True,
                proposal_review_candidate_ids=(
                    dependencies["candidate_ids"] if role == "reviewer" else None
                ),
            )
            try:
                state.complete_proposal_task_finalization(
                    **state_args,
                    normalized_output=intent,
                    result_idea_id=logged["idea_id"],
                )
            except HitlRuntimeStateError as exc:
                raise HitlValidationError(str(exc)) from exc
            self._tool_context["scoped_task_terminal"] = True
            return {
                "status": "recorded",
                "idea_id": logged["idea_id"],
                "instruction": self._ranked_task_instruction(role),
            }

    def reconcile_ranked_proposal_task(self) -> Dict[str, Any]:
        """Validate or replay one durable ranked task without launching an agent."""

        with self._tool_lock:
            if self._scoped_task_cancelled():
                return {
                    "status": "cancelled",
                    "complete": False,
                    "cancelled": True,
                    "idea_id": None,
                }
            task_context = self._ranked_task_state_context(
                allow_completed_prior_stage=True,
            )
            role = str(task_context["role"])
            self._validate_ranked_task_workspace(role)
            result_idea_id = str(
                task_context["task"].get("result_idea_id") or ""
            ).strip()
            pending = task_context["task"].get("pending_finalization")
            terminal_results = self._unreferenced_ranked_task_results(role)
            if result_idea_id:
                if pending is not None:
                    raise HitlValidationError(
                        "Completed proposal task still owns a pending finalization intent."
                    )
                unreferenced = [
                    record
                    for record in terminal_results
                    if str(record.get("idea_id", "")).strip() != result_idea_id
                ]
                if unreferenced:
                    raise HitlValidationError(
                        "Proposal task has an unreferenced terminal idea. Runtime will not "
                        "adopt idea-log content into task state."
                    )
                record = self._validate_ranked_task_result_reference(task_context)
                self._tool_context["scoped_task_terminal"] = True
                return {
                    "status": "recorded",
                    "complete": True,
                    "idea_id": record["idea_id"],
                }

            if pending is not None:
                if not isinstance(pending, dict) or not pending:
                    raise HitlValidationError(
                        "Proposal task has an invalid pending finalization intent."
                    )
                finalized = self.finish_ranked_proposal_task(dict(pending))
                return {
                    "status": "recorded",
                    "complete": True,
                    "idea_id": finalized["idea_id"],
                }

            if terminal_results:
                raise HitlValidationError(
                    "Proposal task has an unreferenced terminal idea. Runtime will not "
                    "adopt idea-log content into task state."
                )
            return {
                "status": "incomplete",
                "complete": False,
                "idea_id": None,
            }

    def _validate_ranked_task_result_reference(
        self,
        task_context: Dict[str, Any],
    ) -> Dict[str, Any]:
        idea_id = str(task_context["task"].get("result_idea_id") or "").strip()
        record = self._idea_record_by_id(idea_id)
        if record is None:
            raise HitlValidationError(
                "Completed proposal task references a missing finalized idea."
            )
        provenance = _runtime_provenance(self._tool_context.get("provenance"))
        if any(str(record.get(key, "")) != value for key, value in provenance.items()):
            raise HitlValidationError(
                "Completed proposal task references an idea with mismatched provenance."
            )
        role = str(task_context["role"])
        terminal_shape = {
            "proposer": ("proposal", "proposal", None),
            "verifier": ("review", "evidence", "proposal_verification"),
            "reviewer": ("review", "evidence", "proposal_review"),
        }[role]
        if (
            record.get("hitl_stage") != terminal_shape[0]
            or record.get("idea_type") != terminal_shape[1]
            or (
                terminal_shape[2] is not None
                and record.get("idea_category") != terminal_shape[2]
            )
        ):
            raise HitlValidationError(
                "Completed proposal task references an idea with the wrong role schema."
            )
        dependencies = (
            self._ranked_round_results(task_context["round_state"])
            if role == "reviewer"
            else {"candidate_ids": [], "verification_ids": []}
        )
        records = self.log.records()
        existing_ids = {
            str(candidate.get("idea_id", "")).strip()
            for candidate in records
            if str(candidate.get("idea_id", "")).strip() != idea_id
        }
        HitlIdeaLog.validate(
            record,
            existing_ids=existing_ids,
            existing_records=records,
            proposal_review_candidate_ids=(
                dependencies["candidate_ids"] if role == "reviewer" else None
            ),
            require_proposal_review_candidates=role == "reviewer",
        )
        premises = _normalize_premises(record.get("premises"))
        if role == "verifier":
            assigned_id = str(
                task_context["task"].get("assigned_proposal_idea_id") or ""
            ).strip()
            if not assigned_id or assigned_id not in premises:
                raise HitlValidationError(
                    "Completed proposal verification does not cite its assigned proposal."
                )
        elif role == "reviewer":
            missing_verifications = [
                verification_id
                for verification_id in dependencies["verification_ids"]
                if verification_id not in premises
            ]
            if missing_verifications:
                raise HitlValidationError(
                    "Completed proposal review does not cite every current verification."
                )
        return record

    def ranked_task_result_after_worker_exit(
        self,
        result: Dict[str, Any],
        *,
        replacement_prompt: str,
        worker_name: str,
    ) -> Dict[str, Any]:
        """Resolve one ranked provider exit without global worker continuation state."""

        from core.hitl_run_control import (
            HitlRunStopRequested,
            hitl_run_stop_requested,
            raise_if_hitl_run_stop_requested,
        )

        with self._tool_lock:
            task_context = self._ranked_task_state_context()
            role = str(task_context["role"])
            self._validate_ranked_task_workspace(role)
            if task_context["task"].get("result_idea_id") is not None:
                record = self._validate_ranked_task_result_reference(task_context)
                self._tool_context["scoped_task_terminal"] = True
                return {
                    "status": "recorded",
                    "complete": True,
                    "replacement": False,
                    "idea_id": record["idea_id"],
                    "worker_exit_warning": (
                        f"{worker_name} exited after its ranked task result was recorded. "
                        "Runtime retained the durable result."
                        if not result.get("success")
                        else ""
                    ),
                }

            pending = task_context["task"].get("pending_finalization")
            if pending is not None:
                if not isinstance(pending, dict) or not pending:
                    raise HitlValidationError(
                        "Proposal task has an invalid pending finalization intent."
                    )
                finalized = self.finish_ranked_proposal_task(dict(pending))
                return {
                    "status": "recorded",
                    "complete": True,
                    "replacement": False,
                    "idea_id": finalized["idea_id"],
                    "worker_exit_warning": (
                        f"{worker_name} exited while its result commit was pending. "
                        "Runtime completed the durable commit without relaunching the worker."
                    ),
                }

            if hitl_run_stop_requested():
                raise_if_hitl_run_stop_requested()
            if result.get("stopped"):
                raise HitlRunStopRequested("HITL run stop requested by the user.")

            if result.get("cancelled") or self._scoped_task_cancelled():
                return {
                    "status": "cancelled",
                    "complete": False,
                    "replacement": False,
                    "cancelled": True,
                    "idea_id": None,
                }

            failed = _provider_failure_counter_update(result)
            if failed is not None:
                state_args = {
                    **task_context["identity"],
                    "proposal_task_id": task_context["task_id"],
                    "role": role,
                }
                failures = task_context["state"].record_proposal_task_provider_result(
                    **state_args,
                    failed=failed,
                )
                self._stop_after_provider_failure_threshold(failures)

            prompt_block = self._replacement_prompt_after_worker_exit(
                _require_text(
                    replacement_prompt,
                    "replacement_prompt",
                    "Ranked proposal task replacement",
                ),
                result,
            )
            return {
                "status": "replacement",
                "complete": False,
                "replacement": True,
                "prompt_block": prompt_block,
                "worker_exit_warning": (
                    f"{worker_name} exited before recording a ranked task result. Runtime "
                    "will relaunch the same logical task from its reproducible prompt."
                ),
            }

    def log_reported_payload(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._tool_lock:
            self._require_active_proposal_discussion_final_owner_mutation()
            self._require_active_planning_discussion_final_owner_mutation()
            self._require_worker_command("hitl-report-idea")
            self._reject_cancelled_scoped_task_mutation()
            if self._tool_context.get("scoped_task_terminal"):
                raise HitlValidationError(
                    "This proposal task is already complete. Stop this worker session."
                )
            record = self._record_from_tool_payload(payload, raised=False)
            self.validate_visible_idea_premises(record.get("premises"))
            existing = self.log.find_equivalent(record)
            if existing is not None:
                return existing
            return self.log.append(record)

    def submit_proposal_payload(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if self._tool_context.get("command_profile") == "proposal_candidate":
            result = self.finish_ranked_proposal_task(payload)
            return {
                "status": result["status"],
                "proposal_idea_id": result["idea_id"],
                "instruction": result["instruction"],
            }
        if not self._worker_request_lock.acquire(blocking=False):
            raise HitlActiveWorkerRequestError(self._pending_worker_command())
        try:
            return self._submit_proposal_payload_locked(payload)
        finally:
            self._worker_request_lock.release()

    def _submit_proposal_payload_locked(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._tool_lock:
            self._require_active_proposal_discussion_final_owner_mutation()
            self._require_worker_command("hitl-submit-proposal")
            validator = self._tool_context.get("proposal_submission_validator")
            if callable(validator):
                validation = validator()
                if not bool(validation.get("valid")):
                    issues = validation.get("issues", [])
                    if not isinstance(issues, list):
                        issues = [str(issues)]
                    raise HitlValidationError(
                        "HITL_ERROR proposal_workspace_boundary\n"
                        "Runtime rejected this proposal because proposal generation changed public "
                        "workspace files before approval:\n"
                        + "\n".join(f"- {str(issue)}" for issue in issues if str(issue).strip())
                        + "\nDo not make further public workspace changes in this proposer session. "
                        "Runtime will discard this invalid attempt."
                    )
            record = self._record_from_proposal_tool_payload(payload)
            submission_key = self._proposal_submission_key(record)
            prior_result = self._proposal_submit_result
            if isinstance(prior_result, dict):
                prior_idea_id = str(prior_result.get("proposal_idea_id", "")).strip()
                prior_record = self._proposal_record(prior_idea_id)
                if (
                    prior_record is not None
                    and self._proposal_submission_key(prior_record) == submission_key
                ):
                    return dict(prior_result)
            proposal_record = self.log.append(record, idempotent=True)
            prior_admission = self._terminal_proposal_admission(proposal_record)
            if prior_admission is not None:
                self._proposal_submit_result = prior_admission
                return dict(prior_admission)
            finalized: Dict[str, Dict[str, Any]] = {}

            def persist_admission(review: Dict[str, Any]) -> Dict[str, Any]:
                manager_record = self._log_proposal_manager_review(
                    proposal_record=proposal_record,
                    review=review,
                )
                if review["status"] == "rejected_illegal":
                    feedback = str(review["manager_feedback"]).strip()
                    finalized["result"] = {
                        "status": "feedback",
                        "feedback": feedback,
                        "instruction": (
                            "This proposal is rejected. Do not edit or resubmit it. Create a "
                            "new proposal that follows this feedback, then submit that new proposal "
                            "with `hitl-submit-proposal` in this same proposer session."
                        ),
                        "proposal_idea_id": proposal_record["idea_id"],
                        "manager_idea_id": manager_record["idea_id"],
                    }
                elif self.hitl_mode is HitlMode.AUTO:
                    finalized["result"] = self._finalize_proposal_manager_admission(
                        proposal_record=proposal_record,
                        manager_record=manager_record,
                        review=review,
                    )
                else:
                    finalized["result"] = self._finalize_proposal_human_admission(
                        proposal_record=proposal_record,
                        manager_record=manager_record,
                        review=review,
                    )
                self._write_proposal_review_artifact(
                    proposal_record=proposal_record,
                    manager_record=manager_record,
                    admission=finalized["result"],
                )
                return review

            self.manager.review_proposal(
                pipeline_stage=self.pipeline_stage,
                proposal_text=str(proposal_record["proposal"]),
                on_finalize=persist_admission,
                request_context={
                    "proposal_idea_id": proposal_record["idea_id"],
                    "proposal_submission_key": submission_key,
                    "proposal_payload": {
                        "proposal_type": proposal_record["proposal_type"],
                        "premises": proposal_record["premises"],
                        "proposal": proposal_record["proposal"],
                    },
                },
                hitl_mode=self.hitl_mode,
            )
            try:
                result = finalized["result"]
            except KeyError as exc:
                raise RuntimeError(
                    "Proposal HITL worker request finalized without admission records."
                ) from exc
            self._proposal_submit_result = result
            if result.get("status") == "feedback":
                self._update_worker_continuation(
                    prompt_block=self.proposal_replacement_prompt_block(
                        str(result.get("feedback", ""))
                    ),
                    hitl_stage="proposal",
                    status="running",
                )
            return result

    def _terminal_ranked_proposal_admission(
        self,
        *,
        proposal_record: Dict[str, Any],
        manager_selection_decision_idea_id: str,
    ) -> Optional[tuple[Dict[str, Any], Dict[str, Any]]]:
        """Recover a completed legality/human review for one selected proposal."""

        proposal_id = str(proposal_record["idea_id"])
        legality_question = (
            "Is this AutoResearch proposal legal for admission review?"
            if self.hitl_mode is HitlMode.AUTO
            else "Is this AutoResearch proposal legal to show to the human for approval?"
        )
        records = self.log.records()
        legality_record = next(
            (
                record
                for record in reversed(records)
                if record.get("idea_type") == "decision"
                and record.get("idea_category") == "artifact_boundary_choice"
                and record.get("level") == "B"
                and record.get("actor") == "manager"
                and record.get("decision_needed") == legality_question
                and proposal_id in _normalize_premises(record.get("premises"))
            ),
            None,
        )
        if legality_record is None:
            return None
        common = {
            "proposal_idea_id": proposal_id,
            "manager_idea_id": legality_record["idea_id"],
            "manager_admission_idea_id": manager_selection_decision_idea_id,
        }
        if legality_record.get("decision") == "O2":
            return legality_record, {
                **common,
                "status": "feedback",
                "feedback": str(legality_record.get("manager_feedback", "")).strip(),
                "instruction": (
                    "The selected proposal is illegal. Runtime will open a new proposal round."
                ),
            }
        if self.hitl_mode is HitlMode.AUTO:
            return legality_record, {
                **common,
                "status": "approved",
                "instruction": "The selected proposal is admitted for execution.",
                "proposal": proposal_record["proposal"],
            }
        human_record = next(
            (
                record
                for record in reversed(records)
                if record.get("idea_type") == "decision"
                and record.get("level") == "A"
                and record.get("actor") == "human"
                and record.get("decision_needed")
                == "Should this AutoResearch proposal be admitted to experiment execution?"
                and proposal_id in _normalize_premises(record.get("premises"))
                and legality_record["idea_id"]
                in _normalize_premises(record.get("premises"))
            ),
            None,
        )
        if human_record is None:
            return None
        if human_record.get("decision") == "O1":
            return legality_record, {
                **common,
                "status": "approved",
                "instruction": "The selected proposal is admitted for execution.",
                "proposal": proposal_record["proposal"],
                "human_idea_id": human_record["idea_id"],
            }
        return legality_record, {
            **common,
            "status": "feedback",
            "feedback": str(human_record.get("manager_feedback", "")).strip(),
            "human_feedback": str(human_record.get("human_feedback", "")).strip(),
            "instruction": (
                "The human rejected the selected proposal. Runtime will open a new proposal round."
            ),
            "human_idea_id": human_record["idea_id"],
        }

    def review_selected_ranked_proposal(
        self,
        *,
        proposal_idea_id: str,
        manager_selection_decision_idea_id: str,
        proposal_review_path: Path,
    ) -> Dict[str, Any]:
        """Run the existing manager/human admission boundary for a selected proposal."""

        if not self._worker_request_lock.acquire(blocking=False):
            raise HitlActiveWorkerRequestError(self._pending_worker_command())
        try:
            with self._tool_lock:
                proposal_id = _require_text(
                    proposal_idea_id,
                    "proposal_idea_id",
                    "Selected ranked proposal review",
                )
                selection_decision_id = _require_text(
                    manager_selection_decision_idea_id,
                    "manager_selection_decision_idea_id",
                    "Selected ranked proposal review",
                )
                proposal_record = self._proposal_record(proposal_id)
                if proposal_record is None:
                    raise HitlValidationError(
                        "Selected ranked proposal review requires a finalized proposal idea."
                    )
                from core.hitl_runtime_state import HitlRuntimeState

                action = HitlRuntimeState(self.work_dir).snapshot().get(
                    "next_autoresearch_action"
                )
                round_state = action.get("proposal_round") if isinstance(action, dict) else None
                selection = (
                    round_state.get("selection") if isinstance(round_state, dict) else None
                )
                if (
                    not isinstance(action, dict)
                    or action.get("kind") != "prepare_proposal"
                    or action.get("status") != "resolved"
                    or not isinstance(round_state, dict)
                    or round_state.get("stage") != "selected"
                    or not isinstance(selection, dict)
                    or selection.get("choice") != "select"
                    or selection.get("proposal_idea_id") != proposal_id
                    or selection.get("decision_idea_id") != selection_decision_id
                    or proposal_record.get("parent_node_id")
                    != action.get("parent_node_sha")
                    or proposal_record.get("attempt_id")
                    != round_state.get("candidate_attempt_id")
                ):
                    raise HitlValidationError(
                        "Selected ranked proposal review does not match current round state."
                    )
                selection_record = next(
                    (
                        record
                        for record in self.log.records()
                        if record.get("idea_id") == selection_decision_id
                    ),
                    None,
                )
                if not isinstance(selection_record, dict):
                    raise HitlValidationError(
                        "Selected ranked proposal review requires its exact manager selection decision."
                    )
                from core.hitl_proposal_round import (
                    aggregate_proposal_round_reviews,
                    proposal_selection_decision_record,
                )

                expected_round = dict(round_state)
                expected_round["stage"] = "manager_selection"
                try:
                    aggregate = aggregate_proposal_round_reviews(
                        expected_round,
                        self.log.records(),
                    )
                    expected_selection = proposal_selection_decision_record(
                        round_state=expected_round,
                        aggregate=aggregate,
                        parent_node_id=str(action["parent_node_sha"]),
                    )
                except ValueError as exc:
                    raise HitlValidationError(str(exc)) from exc
                if HitlIdeaLog.logical_payload(
                    selection_record
                ) != HitlIdeaLog.logical_payload(expected_selection):
                    raise HitlValidationError(
                        "Selected ranked proposal review requires its exact manager selection decision."
                    )

                terminal = self._terminal_ranked_proposal_admission(
                    proposal_record=proposal_record,
                    manager_selection_decision_idea_id=selection_decision_id,
                )
                if terminal is not None:
                    manager_record, admission = terminal
                    self._write_proposal_review_artifact(
                        proposal_record=proposal_record,
                        manager_record=manager_record,
                        admission=admission,
                        proposal_review_path=proposal_review_path,
                    )
                    return admission

                finalized: Dict[str, Dict[str, Any]] = {}

                def persist_admission(review: Dict[str, Any]) -> Dict[str, Any]:
                    manager_record = self._log_proposal_manager_review(
                        proposal_record=proposal_record,
                        review=review,
                    )
                    if review["status"] == "rejected_illegal":
                        admission = {
                            "status": "feedback",
                            "feedback": str(review["manager_feedback"]).strip(),
                            "instruction": (
                                "The selected proposal is illegal. Runtime will open a new "
                                "proposal round."
                            ),
                            "proposal_idea_id": proposal_id,
                            "manager_idea_id": manager_record["idea_id"],
                            "manager_admission_idea_id": selection_decision_id,
                        }
                    elif self.hitl_mode is HitlMode.AUTO:
                        admission = {
                            "status": "approved",
                            "instruction": (
                                "The selected proposal is admitted for execution."
                            ),
                            "proposal_idea_id": proposal_id,
                            "manager_idea_id": manager_record["idea_id"],
                            "manager_admission_idea_id": selection_decision_id,
                            "proposal": proposal_record["proposal"],
                        }
                    else:
                        admission = self._finalize_proposal_human_admission(
                            proposal_record=proposal_record,
                            manager_record=manager_record,
                            review=review,
                        )
                        admission["manager_admission_idea_id"] = selection_decision_id
                    finalized["result"] = admission
                    self._write_proposal_review_artifact(
                        proposal_record=proposal_record,
                        manager_record=manager_record,
                        admission=admission,
                        proposal_review_path=proposal_review_path,
                    )
                    return review

                request_key = hashlib.sha256(
                    (
                        "selected_ranked_proposal_admission_v1:"
                        + _compact_json(
                            {
                                "parent_node_id": proposal_record.get("parent_node_id"),
                                "candidate_attempt_id": round_state.get(
                                    "candidate_attempt_id"
                                ),
                                "proposal_idea_id": proposal_id,
                                "manager_selection_decision_idea_id": selection_decision_id,
                            }
                        )
                    ).encode("utf-8")
                ).hexdigest()
                self.manager.review_proposal(
                    pipeline_stage=self.pipeline_stage,
                    proposal_text=str(proposal_record["proposal"]),
                    on_finalize=persist_admission,
                    request_context={
                        "proposal_idea_id": proposal_id,
                        "manager_selection_decision_idea_id": selection_decision_id,
                        "candidate_attempt_id": round_state["candidate_attempt_id"],
                    },
                    hitl_mode=self.hitl_mode,
                    legality_only=True,
                    request_key=request_key,
                )
                result = finalized.get("result")
                if result is None:
                    terminal = self._terminal_ranked_proposal_admission(
                        proposal_record=proposal_record,
                        manager_selection_decision_idea_id=selection_decision_id,
                    )
                    if terminal is None:
                        raise RuntimeError(
                            "Selected proposal review finalized without admission records."
                        )
                    manager_record, result = terminal
                    self._write_proposal_review_artifact(
                        proposal_record=proposal_record,
                        manager_record=manager_record,
                        admission=result,
                        proposal_review_path=proposal_review_path,
                    )
                return dict(result)
        finally:
            self._worker_request_lock.release()

    @staticmethod
    def _proposal_submission_key(record: Dict[str, Any]) -> str:
        """Identify one proposal command retry without exposing runtime request ids."""
        return hashlib.sha256(
            _compact_json(
                {
                    "proposal_type": record.get("proposal_type"),
                    "premises": record.get("premises", []),
                    "proposal": record.get("proposal"),
                    **_decision_scope_metadata(record),
                    "provenance": {
                        key: record.get(key)
                        for key in ("parent_node_id", "attempt_id")
                        if str(record.get(key, "")).strip()
                    },
                }
            ).encode("utf-8")
        ).hexdigest()

    def _write_proposal_review_artifact(
        self,
        *,
        proposal_record: Dict[str, Any],
        manager_record: Dict[str, Any],
        admission: Dict[str, Any],
        proposal_review_path: Optional[Path] = None,
    ) -> None:
        """Materialize the runtime-owned public review trace for one proposal."""
        raw_path = str(
            proposal_review_path or self._tool_context.get("proposal_review_path", "")
        ).strip()
        if not raw_path:
            return
        path = Path(raw_path)
        payload = {
            "proposal_idea_id": proposal_record["idea_id"],
            "proposal_type": proposal_record["proposal_type"],
            "proposal": proposal_record["proposal"],
            "premises": proposal_record["premises"],
            "parent_node_sha": proposal_record.get("parent_node_id", ""),
            "attempt_id": proposal_record.get("attempt_id", ""),
            "manager_legality_decision_idea_id": manager_record["idea_id"],
            "admission_status": admission.get("status", ""),
            "manager_feedback": admission.get("feedback", ""),
        }
        if admission.get("human_idea_id"):
            payload["human_admission_decision_idea_id"] = admission["human_idea_id"]
        if admission.get("manager_admission_idea_id"):
            payload["manager_admission_decision_idea_id"] = admission[
                "manager_admission_idea_id"
            ]
        atomic_write_json(
            path,
            payload,
            ensure_ascii=False,
            indent=2,
            fsync_parent=False,
        )

    @staticmethod
    def _raised_idea_request_key(record: Dict[str, Any]) -> str:
        """Identify one blocking command retry within the current worker session."""
        return hashlib.sha256(
            _compact_json(HitlIdeaLog.logical_payload(record)).encode("utf-8")
        ).hexdigest()

    def _phase_finish_request_key_for(
        self,
        *,
        hitl_stage: str,
        plan_fingerprint: str,
        workspace_fingerprint: str,
        summary: str,
        related_artifacts: List[Dict[str, str]],
    ) -> str:
        return hashlib.sha256(
            _compact_json(
                {
                    "pipeline_stage": self.pipeline_stage,
                    "hitl_stage": hitl_stage,
                    "plan_fingerprint": plan_fingerprint,
                    "workspace_fingerprint": workspace_fingerprint,
                    "summary": summary,
                    "related_artifacts": related_artifacts,
                    "actor": self._tool_context.get("actor", self.pipeline_stage),
                    "provenance": self._tool_context.get("provenance", {}),
                }
            ).encode("utf-8")
        ).hexdigest()

    def _current_plan_fingerprint(self) -> str:
        """Fingerprint the worker-owned control artifact for finish-command retries."""
        try:
            stats = self.paths.plan_path.lstat()
        except FileNotFoundError:
            return "missing"
        if stat.S_ISLNK(stats.st_mode) or not stat.S_ISREG(stats.st_mode):
            return "invalid"
        return hashlib.sha256(self.paths.plan_path.read_bytes()).hexdigest()

    def _proposal_record(self, idea_id: str) -> Optional[Dict[str, Any]]:
        for candidate in reversed(self.log.records()):
            if candidate.get("idea_id") != idea_id:
                continue
            if candidate.get("idea_type") != "proposal":
                return None
            return candidate
        return None

    def _terminal_proposal_admission(
        self,
        proposal_record: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Return the terminal admission already recorded for one proposal.

        An exact retry after runtime has finalized an illegal or human-rejected
        proposal must not reopen the proposal-review request. The worker must
        create a new proposal instead. An approved retry is harmless and
        returns the original approval.
        """
        proposal_id = str(proposal_record.get("idea_id", "")).strip()
        if not proposal_id:
            return None
        for record in reversed(self.log.records()):
            if record.get("idea_type") != "decision":
                continue
            premises = _normalize_premises(record.get("premises"))
            if proposal_id not in premises:
                continue
            decision_needed = str(record.get("decision_needed", "")).strip()
            if (
                record.get("level") == "A"
                and decision_needed
                == "Should this AutoResearch proposal be admitted to experiment execution?"
            ):
                manager_idea_id = next(
                    (
                        idea_id
                        for idea_id in premises
                        if idea_id != proposal_id
                    ),
                    "",
                )
                if record.get("decision") == "O1":
                    return {
                        "status": "approved",
                        "instruction": "The proposal is already admitted. Stop proposal generation now.",
                        "proposal_idea_id": proposal_id,
                        "manager_idea_id": manager_idea_id,
                        "human_idea_id": record.get("idea_id", ""),
                        "proposal": proposal_record.get("proposal", ""),
                    }
                return {
                    "status": "feedback",
                    "feedback": str(record.get("manager_feedback", "")).strip(),
                    "human_feedback": str(record.get("human_feedback", "")).strip(),
                    "instruction": (
                        "This proposal was already rejected. Create a new proposal using "
                        "the returned feedback, then submit that new proposal in this same session."
                    ),
                    "proposal_idea_id": proposal_id,
                    "manager_idea_id": manager_idea_id,
                    "human_idea_id": record.get("idea_id", ""),
                }
            if (
                record.get("level") == "B"
                and record.get("actor") == "manager"
                and decision_needed
                == "Should this AutoResearch proposal be admitted to experiment execution?"
            ):
                manager_idea_id = next(
                    (
                        idea_id
                        for idea_id in premises
                        if idea_id != proposal_id
                    ),
                    "",
                )
                if record.get("decision") == "O1":
                    return {
                        "status": "approved",
                        "instruction": "The proposal is already admitted. Stop proposal generation now.",
                        "proposal_idea_id": proposal_id,
                        "manager_idea_id": manager_idea_id,
                        "manager_admission_idea_id": record.get("idea_id", ""),
                        "proposal": proposal_record.get("proposal", ""),
                    }
                return {
                    "status": "feedback",
                    "feedback": str(record.get("manager_feedback", "")).strip(),
                    "instruction": (
                        "This proposal was already rejected. Create a new proposal using "
                        "the returned feedback, then submit that new proposal in this same session."
                    ),
                    "proposal_idea_id": proposal_id,
                    "manager_idea_id": manager_idea_id,
                    "manager_admission_idea_id": record.get("idea_id", ""),
                }
            if (
                record.get("level") == "B"
                and record.get("actor") == "manager"
                and decision_needed
                in {
                    "Is this AutoResearch proposal legal to show to the human for approval?",
                    "Is this AutoResearch proposal legal for admission review?",
                }
                and record.get("decision") == "O2"
            ):
                return {
                    "status": "feedback",
                    "feedback": str(record.get("manager_feedback", "")).strip(),
                    "instruction": (
                        "This proposal was already rejected. Create a new proposal using "
                        "the returned feedback, then submit that new proposal in this same session."
                    ),
                    "proposal_idea_id": proposal_id,
                    "manager_idea_id": record.get("idea_id", ""),
                }
        return None

    def proposal_submit_result_after_worker_exit(
        self,
        result: Dict[str, Any],
        *,
        worker_name: str,
    ) -> Dict[str, Any]:
        self._require_default_worker_state("proposal worker continuation state")
        self._join_live_worker_request_handler()
        if bool(self._tool_context.get("proposal_discussion_final_owner")):
            task_context = self._proposal_discussion_final_owner_state_context()
            session = task_context["session"]
            if session.get("phase") == "reopen_pending":
                reconciled = self.reconcile_proposal_discussion_reopen()
                return {
                    "status": "reopen_discussion",
                    "complete": True,
                    "replacement": False,
                    "reopen_discussion": True,
                    "reopen_record_id": reconciled["reopen_record_id"],
                    "worker_exit_warning": (
                        f"{worker_name} exited after returning proposal feedback to the "
                        "collaborative discussion. Runtime retained the accepted handoff."
                        if not result.get("success")
                        else ""
                    ),
                }
        cancelled = self._cancelled_worker_command_result(
            result,
            phase="proposal",
            worker_name=worker_name,
        )
        if cancelled is not None:
            return cancelled
        submitted = self._proposal_submit_result
        if submitted and submitted.get("status") == "approved":
            validator = self._tool_context.get("proposal_submission_validator")
            if callable(validator):
                validation = validator()
                if not bool(validation.get("valid")):
                    issues = validation.get("issues", [])
                    if not isinstance(issues, list):
                        issues = [str(issues)]
                    return {
                        "success": False,
                        "hitl": True,
                        "phase": "proposal",
                        "error": (
                            f"{worker_name} changed the public workspace after proposal admission. "
                            "Runtime discarded the proposal:\n"
                            + "\n".join(
                                f"- {str(issue)}" for issue in issues if str(issue).strip()
                            )
                        ),
                    }
            self._clear_worker_continuation()
            return {
                **submitted,
                "worker_exit_warning": (
                    f"{worker_name} exited after runtime admitted the proposal. "
                    "Runtime retained the admitted proposal because no proposer action remained."
                    if not result.get("success")
                    else ""
                ),
            }
        self._record_worker_provider_result(result)
        if submitted and submitted.get("status") == "feedback":
            continuation = self.worker_continuation()
            prompt_block = str((continuation or {}).get("prompt_block", "")).strip()
            if prompt_block:
                prompt_block = self._replacement_prompt_after_worker_exit(
                    prompt_block,
                    result,
                )
                self._update_worker_continuation(status="replacement_pending")
                from core.hitl_runtime_state import HitlRuntimeState

                HitlRuntimeState(self.work_dir).mark_worker_replacement()
                return {
                    **submitted,
                    "replacement": True,
                    "prompt_block": prompt_block,
                    "worker_exit_warning": (
                        f"{worker_name} exited after proposal feedback. Runtime will launch "
                        "a proposer continuation with the same HITL state."
                    ),
                }
            return {
                **result,
                "success": False,
                "hitl": True,
                "phase": "proposal",
                "error": (
                    f"{worker_name} exited after proposal feedback, but runtime has no "
                    "continuation prompt to launch safely."
                ),
            }
        pending_replacement = self._pending_worker_request_replacement(
            phase="proposal",
            worker_name=worker_name,
            result=result,
        )
        if pending_replacement is not None:
            return pending_replacement
        continuation = HitlRuntime.worker_continuation(self)
        prompt_block = str((continuation or {}).get("prompt_block", "")).strip()
        if prompt_block:
            prompt_block = self._replacement_prompt_after_worker_exit(
                prompt_block,
                result,
            )
            self._update_worker_continuation(status="replacement_pending")
            from core.hitl_runtime_state import HitlRuntimeState

            HitlRuntimeState(self.work_dir).mark_worker_replacement()
            return {
                "status": "replacement",
                "replacement": True,
                "prompt_block": prompt_block,
                "worker_exit_warning": (
                    f"{worker_name} exited before proposal admission. Runtime will launch "
                    "a proposer continuation from the preserved HITL state."
                ),
            }
        return {
            **result,
            "success": False,
            "hitl": True,
            "phase": "proposal",
            "error": (
                f"{worker_name} exited without an approved hitl-submit-proposal result. "
                "AutoResearch proposal admission must be runtime-mediated through "
                "hitl-submit-proposal."
            ),
        }

    def _proposal_feedback_source_for_reopen(
        self,
        task_context: Dict[str, Any],
    ) -> Dict[str, str]:
        """Resolve the exact runtime-owned feedback interaction for reopening."""

        from core.hitl_runtime_state import HitlRuntimeState

        state = HitlRuntimeState(self.work_dir)
        pending = state.pending_worker_command()
        continuation = state.worker_continuation()
        session = task_context["session"]
        handoff = session.get("reopen_handoff")
        if session.get("phase") == "reopen_pending" and isinstance(handoff, dict):
            request_key = str(handoff.get("worker_request_key", "")).strip()
            proposal_id = str(handoff.get("proposal_idea_id", "")).strip()
            feedback_ref = str(handoff.get("feedback_ref", "")).strip()
        else:
            request_key = str((pending or {}).get("request_key", "")).strip()
            proposal_id = str((pending or {}).get("proposal_idea_id", "")).strip()
            admission = self._proposal_submit_result
            if not isinstance(admission, dict) and proposal_id:
                proposal_record = self._proposal_record(proposal_id)
                if proposal_record is not None:
                    admission = self._terminal_proposal_admission(proposal_record)
            if (
                not isinstance(admission, dict)
                or admission.get("status") != "feedback"
                or str(admission.get("proposal_idea_id", "")).strip() != proposal_id
            ):
                raise HitlValidationError(
                    "HITL_ERROR discussion_reopen_unavailable\n"
                    "The current proposer does not own completed proposal feedback. "
                    "Submit or revise the proposal through the existing workflow."
                )
            feedback_ref = next(
                (
                    str(admission.get(field, "")).strip()
                    for field in (
                        "human_idea_id",
                        "manager_admission_idea_id",
                        "manager_idea_id",
                    )
                    if str(admission.get(field, "")).strip()
                ),
                "",
            )

        response = pending.get("response") if isinstance(pending, dict) else None
        provenance = (
            continuation.get("provenance")
            if isinstance(continuation, dict)
            else None
        )
        identity = task_context["identity"]
        if (
            not request_key
            or not proposal_id
            or not feedback_ref
            or not isinstance(pending, dict)
            or pending.get("request_key") != request_key
            or pending.get("kind") != "proposal"
            or pending.get("status") != "resolved"
            or pending.get("proposal_idea_id") != proposal_id
            or not isinstance(response, dict)
            or str(response.get("status", "")).strip()
            not in {"feedback", "rejected_illegal"}
            or not isinstance(continuation, dict)
            or continuation.get("pipeline_stage") != "experiment_runner"
            or continuation.get("hitl_stage") != "proposal"
            or continuation.get("actor") != "autoresearch_proposer"
            or not isinstance(provenance, dict)
            or str(provenance.get("parent_node_id", "")).strip()
            != identity["parent_node_sha"]
            or str(provenance.get("attempt_id", "")).strip()
            != identity["candidate_attempt_id"]
        ):
            raise HitlValidationError(
                "HITL_ERROR discussion_reopen_stale\n"
                "The completed feedback no longer owns this proposer continuation. "
                "Follow the current proposal instruction instead."
            )

        proposal_records = [
            record
            for record in self.log.records()
            if record.get("idea_type") == "proposal"
            and record.get("parent_node_id") == identity["parent_node_sha"]
            and record.get("attempt_id") == identity["candidate_attempt_id"]
        ]
        if not proposal_records or proposal_records[-1].get("idea_id") != proposal_id:
            raise HitlValidationError(
                "HITL_ERROR discussion_reopen_superseded\n"
                "A newer proposal superseded the feedback that could reopen discussion."
            )
        feedback_record = next(
            (
                record
                for record in self.log.records()
                if record.get("idea_id") == feedback_ref
            ),
            None,
        )
        if (
            not isinstance(feedback_record, dict)
            or proposal_id not in _normalize_premises(feedback_record.get("premises"))
            or not (
                str(feedback_record.get("manager_feedback", "")).strip()
                or str(feedback_record.get("human_feedback", "")).strip()
            )
        ):
            raise HitlValidationError(
                "HITL_ERROR discussion_reopen_feedback\n"
                "The proposal feedback reference is missing or no longer matches the proposal."
            )
        return {
            "worker_request_key": request_key,
            "proposal_idea_id": proposal_id,
            "feedback_ref": feedback_ref,
        }

    def reopen_proposal_discussion(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Record an eligible final owner's handoff back to bounded discussion."""

        if not self._worker_request_lock.acquire(blocking=False):
            raise HitlActiveWorkerRequestError(self._pending_worker_command())
        try:
            with self._tool_lock:
                from core.hitl_proposal_discussion import (
                    ProposalDiscussionRecordStore,
                    normalize_proposal_discussion_record,
                    reopen_discussion_record_id,
                )
                from core.hitl_runtime_state import HitlRuntimeState, HitlRuntimeStateError

                task_context = self._proposal_discussion_final_owner_state_context()
                session = task_context["session"]
                next_round = int(session["round_ordinal"]) + 1
                if next_round > int(session["max_response_rounds"]):
                    raise HitlValidationError(
                        "HITL_ERROR discussion_round_limit\n"
                        "This meeting has used all configured response rounds. Revise and "
                        "submit a new proposal through the existing proposer workflow."
                    )
                if not isinstance(payload, dict) or set(payload) != {"reason"}:
                    raise HitlValidationError(
                        "Discussion reopening requires exactly one nonempty reason."
                    )
                source = self._proposal_feedback_source_for_reopen(task_context)
                record_id = reopen_discussion_record_id(next_round)
                try:
                    result = normalize_proposal_discussion_record(
                        record_id,
                        "reopen",
                        {
                            "reason": payload.get("reason"),
                            "proposal_idea_id": source["proposal_idea_id"],
                            "feedback_ref": source["feedback_ref"],
                        },
                    )["result"]
                except ValueError as exc:
                    raise HitlValidationError(str(exc)) from exc

                validator = self._tool_context.get("proposal_submission_validator")
                if callable(validator):
                    validation = validator()
                    if not bool(validation.get("valid")):
                        issues = validation.get("issues", [])
                        if not isinstance(issues, list):
                            issues = [str(issues)]
                        raise HitlValidationError(
                            "HITL_ERROR proposal_workspace_boundary\n"
                            "Runtime rejected discussion reopening because final writing "
                            "changed public workspace files:\n"
                            + "\n".join(
                                f"- {str(issue)}"
                                for issue in issues
                                if str(issue).strip()
                            )
                        )
                if session.get("phase") == "final_writing":
                    self._validate_proposal_discussion_reopen_capacity(
                        task_context=task_context,
                        record_id=record_id,
                        result=result,
                    )

                state = HitlRuntimeState(self.work_dir)
                try:
                    state.begin_proposal_discussion_reopen(
                        **task_context["identity"],
                        worker_request_key=source["worker_request_key"],
                        proposal_idea_id=source["proposal_idea_id"],
                        feedback_ref=source["feedback_ref"],
                        reopen_record_id=record_id,
                        result=result,
                    )
                    ProposalDiscussionRecordStore(
                        Path(self._tool_context["proposal_discussion_attempt_dir"])
                    ).append(
                        record_id=record_id,
                        kind="reopen",
                        result=result,
                    )
                    state.complete_proposal_discussion_reopen_finalization(
                        **task_context["identity"],
                        reopen_record_id=record_id,
                        result=result,
                    )
                except HitlRuntimeStateError as exc:
                    raise HitlValidationError(str(exc)) from exc

                commands = self._tool_context.get("allowed_worker_commands")
                if isinstance(commands, set):
                    commands.discard("hitl-report-idea")
                    commands.discard("hitl-submit-proposal")
                    self._write_idea_tool_commands()
                self._tool_context["proposal_discussion_reopen_record_id"] = record_id
                return {
                    "status": "recorded",
                    "record_id": record_id,
                    "instruction": (
                        "Runtime recorded the handoff. Stop this proposer session now; "
                        "the same meeting will continue after runtime settles this process."
                    ),
                }
        finally:
            self._worker_request_lock.release()

    def _planning_feedback_source_for_reopen(
        self,
        task_context: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Validate the exact unchanged plan-feedback boundary for reopening."""

        from core.hitl_workspace_guard import HitlWorkspaceWriteGuard

        pending = self._pending_worker_command()
        continuation = self.worker_continuation()
        response = pending.get("response") if isinstance(pending, dict) else None
        record = response.get("record") if isinstance(response, dict) else None
        provenance = pending.get("provenance") if isinstance(pending, dict) else None
        identity = task_context["identity"]
        session = task_context["session"]
        stage_owner = self._tool_context.get("planning_discussion_stage_owner")
        expected_provenance = dict(self._tool_context.get("provenance") or {})
        stage_planning = isinstance(stage_owner, dict)
        request_key = str((pending or {}).get("request_key", "")).strip()
        feedback_ref = str((record or {}).get("idea_id", "")).strip()
        if (
            not isinstance(pending, dict)
            or pending.get("kind") != "phase_finish"
            or pending.get("pipeline_stage") != self.pipeline_stage
            or pending.get("hitl_stage") != "plan"
            or pending.get("status") != "resolved"
            or not isinstance(response, dict)
            or response.get("status") != "feedback"
            or not isinstance(record, dict)
            or not request_key
            or not feedback_ref
            or not isinstance(provenance, dict)
            or (
                stage_planning
                and dict(provenance) != expected_provenance
            )
            or (
                not stage_planning
                and (
                    str(provenance.get("parent_node_id", "")).strip()
                    != identity["parent_node_sha"]
                    or str(provenance.get("attempt_id", "")).strip()
                    != identity["candidate_attempt_id"]
                    or str(provenance.get("proposal_idea_id", "")).strip()
                    != str(session.get("admitted_proposal_idea_id", "")).strip()
                )
            )
        ):
            raise HitlValidationError(
                "HITL_ERROR planning_reopen_stale\n"
                "The current worker does not own an exact resolved plan-feedback request."
            )
        continuation_provenance = (
            continuation.get("provenance")
            if isinstance(continuation, dict)
            else None
        )
        if (
            not isinstance(continuation, dict)
            or continuation.get("pipeline_stage") != self.pipeline_stage
            or continuation.get("hitl_stage") != "plan"
            or continuation.get("actor")
            != str(self._tool_context.get("actor", self.pipeline_stage))
            or continuation_provenance != provenance
        ):
            raise HitlValidationError(
                "HITL_ERROR planning_reopen_stale\n"
                "The plan-feedback request no longer owns this plan continuation."
            )
        logged = [
            item for item in self.log.records() if item.get("idea_id") == feedback_ref
        ]
        if len(logged) != 1 or HitlIdeaLog.logical_payload(logged[0]) != HitlIdeaLog.logical_payload(record):
            raise HitlValidationError(
                "HITL_ERROR planning_reopen_feedback\n"
                "The finalized plan feedback record is missing or inconsistent."
            )
        plan_fingerprint = str(pending.get("plan_fingerprint", "")).strip()
        workspace_fingerprint = str(
            pending.get("workspace_fingerprint", "")
        ).strip()
        scope = pending.get("workspace_fingerprint_scope")
        scope = dict(scope) if isinstance(scope, dict) and scope else None
        if (
            not plan_fingerprint
            or self._current_plan_fingerprint() != plan_fingerprint
            or not workspace_fingerprint
            or HitlWorkspaceWriteGuard.public_fingerprint(
                self.work_dir,
                scope=scope,
            )
            != workspace_fingerprint
        ):
            raise HitlValidationError(
                "HITL_ERROR planning_reopen_boundary\n"
                "The reviewed plan or workspace has changed. Continue the existing "
                "direct revision; reopening is available only before editing."
            )
        whiteboard_sha = session.get("whiteboard_boundary_sha")
        if whiteboard_sha is not None:
            from core.hitl_git_state import HitlGitStateStore

            git_state = HitlGitStateStore(self.work_dir)
            whiteboard_sha = git_state.hitl_autoresearch_whiteboard_history_sha()
            if not git_state.hitl_autoresearch_whiteboard_matches_commit(
                whiteboard_sha
            ):
                raise HitlValidationError(
                    "HITL_ERROR planning_reopen_boundary\n"
                    "The live whiteboard does not match its canonical history."
                )
        return {
            "worker_request_key": request_key,
            "feedback_ref": feedback_ref,
            "feedback_record": logged[0],
            "whiteboard_boundary_sha": whiteboard_sha,
        }

    def reopen_planning_discussion(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Record one eligible plan-owner handoff back to planning discussion."""

        if not self._worker_request_lock.acquire(blocking=False):
            raise HitlActiveWorkerRequestError(self._pending_worker_command())
        try:
            with self._tool_lock:
                from core.hitl_discussion import reopen_discussion_record_id
                from core.hitl_planning_discussion import (
                    normalize_planning_discussion_record,
                )
                from core.hitl_runtime_state import HitlRuntimeStateError

                task_context = self._planning_discussion_final_owner_state_context()
                session = task_context["session"]
                next_round = int(session["round_ordinal"]) + 1
                if next_round > int(session["max_response_rounds"]):
                    raise HitlValidationError(
                        "HITL_ERROR discussion_round_limit\n"
                        "This planning meeting has used all configured response rounds. "
                        "Revise the plan directly."
                    )
                if not isinstance(payload, dict) or set(payload) != {"reason"}:
                    raise HitlValidationError(
                        "Discussion reopening requires exactly one nonempty reason."
                    )
                source = self._planning_feedback_source_for_reopen(task_context)
                record_id = reopen_discussion_record_id(next_round)
                try:
                    result = normalize_planning_discussion_record(
                        record_id,
                        "reopen",
                        {
                            "reason": payload.get("reason"),
                            "feedback_ref": source["feedback_ref"],
                        },
                    )["result"]
                except ValueError as exc:
                    raise HitlValidationError(str(exc)) from exc
                if session.get("phase") == "final_writing":
                    capacity = self._tool_context.get(
                        "planning_discussion_reopen_capacity_validator"
                    )
                    if not callable(capacity):
                        raise HitlValidationError(
                            "Collaborative planning has no reopen capacity validator."
                        )
                    try:
                        capacity(
                            {
                                "record_id": record_id,
                                "result": result,
                                "feedback_record": source["feedback_record"],
                            }
                        )
                    except ValueError as exc:
                        raise HitlValidationError(
                            "HITL_ERROR discussion_context_too_large\n"
                            "The next planning response round and later revision cannot "
                            "fit the verified worker context. Revise the plan directly."
                        ) from exc
                try:
                    task_context["planning_binding"].begin_reopen(
                        worker_request_key=source["worker_request_key"],
                        feedback_ref=source["feedback_ref"],
                        reopen_record_id=record_id,
                        result=result,
                    )
                    self._planning_discussion_record_store().append(
                        record_id=record_id,
                        kind="reopen",
                        result=result,
                    )
                    task_context[
                        "planning_binding"
                    ].complete_reopen_finalization(
                        reopen_record_id=record_id,
                        result=result,
                    )
                except HitlRuntimeStateError as exc:
                    raise HitlValidationError(str(exc)) from exc
                commands = self._tool_context.get("allowed_worker_commands")
                if isinstance(commands, set):
                    commands.discard("hitl-report-idea")
                    commands.discard("hitl-finish-phase")
                    self._write_idea_tool_commands()
                self._tool_context["planning_discussion_reopen_record_id"] = record_id
                return {
                    "status": "recorded",
                    "record_id": record_id,
                    "instruction": (
                        "Runtime recorded the handoff. Stop this plan-owner session now; "
                        "the same planning meeting will continue after runtime settles it."
                    ),
                }
        finally:
            self._worker_request_lock.release()

    def reopen_discussion(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Dispatch the shared reopen command by authenticated final-owner context."""

        if bool(self._tool_context.get("planning_discussion_final_owner")):
            return self.reopen_planning_discussion(payload)
        return self.reopen_proposal_discussion(payload)

    def reconcile_planning_discussion_reopen(self) -> Dict[str, str]:
        """Finish an accepted planning reopen append after interruption."""

        with self._tool_lock:
            from core.hitl_runtime_state import HitlRuntimeStateError

            task_context = self._planning_discussion_final_owner_state_context()
            session = task_context["session"]
            handoff = session.get("reopen_handoff")
            if session.get("phase") != "reopen_pending" or not isinstance(
                handoff, dict
            ):
                raise HitlValidationError(
                    "Collaborative planning has no accepted reopen handoff to recover."
                )
            record_id = str(handoff.get("reopen_record_id", "")).strip()
            store = self._planning_discussion_record_store()
            pending = handoff.get("pending_finalization")
            if pending is not None:
                try:
                    record = store.append(
                        record_id=record_id,
                        kind="reopen",
                        result=pending,
                    )
                    task_context[
                        "planning_binding"
                    ].complete_reopen_finalization(
                        reopen_record_id=record_id,
                        result=record["result"],
                    )
                except (HitlRuntimeStateError, RuntimeError, ValueError) as exc:
                    raise HitlValidationError(str(exc)) from exc
            else:
                matches = [
                    record
                    for record in store.records()
                    if record.get("record_id") == record_id
                ]
                if len(matches) != 1 or matches[0].get("kind") != "reopen":
                    raise HitlValidationError(
                        "Planning discussion reopen record is missing or duplicated."
                    )
            return {"status": "recorded", "reopen_record_id": record_id}

    def prepare_planning_discussion_reopen_transfer(
        self,
        reopen_record_id: str,
    ) -> Dict[str, Any]:
        """Revalidate the reviewed plan boundary before ownership transfer."""

        with self._tool_lock:
            task_context = self._planning_discussion_final_owner_state_context()
            session = task_context["session"]
            handoff = session.get("reopen_handoff")
            record_id = str(reopen_record_id).strip()
            if (
                session.get("phase") != "reopen_pending"
                or not isinstance(handoff, dict)
                or handoff.get("pending_finalization") is not None
                or handoff.get("reopen_record_id") != record_id
            ):
                raise HitlValidationError(
                    "Collaborative planning reopening is not ready to transfer ownership."
                )
            source = self._planning_feedback_source_for_reopen(task_context)
            return {
                "reopen_record_id": record_id,
                "whiteboard_boundary_sha": source["whiteboard_boundary_sha"],
            }

    def prepare_proposal_discussion_reopen_transfer(
        self,
        reopen_record_id: str,
    ) -> Dict[str, str]:
        """Validate the settled proposer boundary before atomic ownership transfer."""

        with self._tool_lock:
            task_context = self._proposal_discussion_final_owner_state_context()
            session = task_context["session"]
            handoff = session.get("reopen_handoff")
            record_id = str(reopen_record_id).strip()
            if (
                session.get("phase") != "reopen_pending"
                or not isinstance(handoff, dict)
                or handoff.get("pending_finalization") is not None
                or handoff.get("reopen_record_id") != record_id
            ):
                raise HitlValidationError(
                    "Collaborative discussion reopening is not ready to transfer ownership."
                )
            validator = self._tool_context.get("proposal_submission_validator")
            if callable(validator):
                validation = validator()
                if not bool(validation.get("valid")):
                    issues = validation.get("issues", [])
                    if not isinstance(issues, list):
                        issues = [str(issues)]
                    raise HitlValidationError(
                        "HITL_ERROR proposal_workspace_boundary\n"
                        "Runtime cannot transfer discussion ownership because final writing "
                        "changed public workspace files:\n"
                        + "\n".join(
                            f"- {str(issue)}"
                            for issue in issues
                            if str(issue).strip()
                        )
                    )
            from core.hitl_git_state import HitlGitStateStore

            git_state = HitlGitStateStore(self.work_dir)
            whiteboard_sha = git_state.hitl_autoresearch_whiteboard_history_sha()
            if not git_state.hitl_autoresearch_whiteboard_matches_commit(
                whiteboard_sha
            ):
                raise HitlValidationError(
                    "The live whiteboard does not match its current canonical history."
                )
            return {
                "reopen_record_id": record_id,
                "whiteboard_boundary_sha": whiteboard_sha,
            }

    def reconcile_proposal_discussion_reopen(self) -> Dict[str, str]:
        """Finish a durable reopen accepted before worker exit or restart."""

        with self._tool_lock:
            from core.hitl_proposal_discussion import ProposalDiscussionRecordStore
            from core.hitl_runtime_state import HitlRuntimeState, HitlRuntimeStateError

            task_context = self._proposal_discussion_final_owner_state_context()
            session = task_context["session"]
            handoff = session.get("reopen_handoff")
            if session.get("phase") != "reopen_pending" or not isinstance(
                handoff, dict
            ):
                raise HitlValidationError(
                    "Collaborative discussion has no accepted reopen handoff to recover."
                )
            record_id = str(handoff.get("reopen_record_id", "")).strip()
            store = ProposalDiscussionRecordStore(
                Path(self._tool_context["proposal_discussion_attempt_dir"])
            )
            pending = handoff.get("pending_finalization")
            if pending is not None:
                if not isinstance(pending, dict) or not pending:
                    raise HitlValidationError(
                        "Proposal discussion reopen has an invalid finalization intent."
                    )
                try:
                    record = store.append(
                        record_id=record_id,
                        kind="reopen",
                        result=pending,
                    )
                    HitlRuntimeState(
                        self.work_dir
                    ).complete_proposal_discussion_reopen_finalization(
                        **task_context["identity"],
                        reopen_record_id=record_id,
                        result=record["result"],
                    )
                except (HitlRuntimeStateError, RuntimeError, ValueError) as exc:
                    raise HitlValidationError(str(exc)) from exc
            else:
                matches = [
                    record
                    for record in store.records()
                    if record.get("record_id") == record_id
                ]
                if len(matches) != 1:
                    raise HitlValidationError(
                        "Proposal discussion reopen references a missing public record."
                    )
                result = matches[0].get("result")
                if (
                    not isinstance(result, dict)
                    or result.get("proposal_idea_id")
                    != handoff.get("proposal_idea_id")
                    or result.get("feedback_ref") != handoff.get("feedback_ref")
                ):
                    raise HitlValidationError(
                        "Proposal discussion reopen record does not match its durable handoff."
                    )
            return {"reopen_record_id": record_id}

    def view_ideas_for_tool(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        with self._tool_lock:
            visible_records = self._visible_idea_records_for_tool()
            visibility = self._tool_context.get("idea_visibility")
            proposal_verification_pairs = (
                visibility.get("proposal_verification_pairs")
                if isinstance(visibility, dict)
                else None
            )
            idea_id = str((payload or {}).get("idea_id", "")).strip()
            if idea_id:
                try:
                    selected_records = [
                        record
                        for record in visible_records
                        if record.get("idea_id") == idea_id
                    ]
                    if visibility is not None and not selected_records:
                        raise HitlValidationError(
                            f"No finalized HITL idea exists with id {idea_id}."
                        )
                    return {
                        "ideas": selected_records,
                        "text": self.log.render_for_agent(
                            idea_id=idea_id,
                            records=visible_records,
                        ),
                    }
                except HitlValidationError as exc:
                    raise HitlValidationError(
                        "HITL_ERROR unknown_idea_id\n"
                        f"{exc}\n"
                        "Run `hitl-view-ideas` to inspect available finalized idea ids, then retry."
                    ) from exc
            return {
                "ideas": visible_records,
                "text": self.log.render_for_agent(
                    records=visible_records,
                    proposal_verification_pairs=proposal_verification_pairs,
                ),
            }

    def view_proposal_discussion_for_tool(
        self,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Read only the public meeting records authorized by durable state."""

        with self._tool_lock:
            task_context = self._proposal_discussion_reader_state_context()
            if task_context.get("discussion_kind") == "planning":
                from core.hitl_planning_discussion import (
                    permitted_planning_discussion_record_ids,
                )

                store = self._planning_discussion_record_store()
                try:
                    permitted = list(
                        permitted_planning_discussion_record_ids(
                            task_context["session"]
                        )
                    )
                except ValueError as exc:
                    raise HitlValidationError(str(exc)) from exc
                record_subject = "Planning discussion"
            else:
                store = self._proposal_discussion_record_store()
                permitted = self._permitted_proposal_discussion_record_ids(
                    task_context["session"],
                )
                record_subject = "Proposal discussion"
            request = dict(payload or {})
            unexpected = set(request) - {"record_id", "offset", "limit"}
            if unexpected:
                raise HitlValidationError(
                    "Discussion view contains unsupported field(s): "
                    + ", ".join(sorted(unexpected))
                )
            record_id = str(request.get("record_id", "")).strip()
            try:
                if record_id:
                    result = store.read_record_text(
                        permitted,
                        record_id,
                        offset=request.get("offset", 1),
                        limit=request.get("limit", 200),
                    )
                    return {**result, "text": result["content"]}
                result = store.list_records(
                    permitted,
                    offset=request.get("offset", 0),
                    limit=request.get("limit", 50),
                )
            except (RuntimeError, ValueError) as exc:
                raise HitlValidationError(str(exc)) from exc
            lines = [
                f"{record_subject} records: {result['total']}",
                *(
                    f"{item['record_id']} [{item['kind']}] {item['label']}"
                    for item in result["records"]
                ),
            ]
            if result["next_offset"] is not None:
                lines.append(f"next_offset: {result['next_offset']}")
            return {**result, "text": "\n".join(lines)}

    def _proposal_discussion_reader_state_context(self) -> Dict[str, Any]:
        """Authorize either one finite task or the matching final proposal owner."""

        if bool(self._tool_context.get("proposal_discussion_final_owner")):
            return self._proposal_discussion_final_owner_state_context()
        if bool(self._tool_context.get("planning_discussion_final_owner")):
            return self._planning_discussion_final_owner_state_context()
        return self._discussion_task_state_context()

    def _planning_discussion_final_owner_state_context(self) -> Dict[str, Any]:
        """Return the exact planning session owned by the ordinary plan owner."""

        if (
            str(self._tool_context.get("command_profile", "")) != "default"
            or self.tool_scope is not None
            or self._tool_context.get("hitl_stage") != "plan"
        ):
            raise HitlValidationError(
                "Planning discussion reading does not match the final-owner session."
            )
        provenance = self._tool_context.get("provenance")
        if not isinstance(provenance, dict):
            raise HitlValidationError(
                "Collaborative plan-owner access requires runtime provenance."
            )
        from core.hitl_runtime_state import HitlRuntimeState, HitlRuntimeStateError

        state = HitlRuntimeState(self.work_dir)
        stage_owner = self._tool_context.get("planning_discussion_stage_owner")
        try:
            if isinstance(stage_owner, dict):
                binding = state.bind_stage_planning_discussion(owner=stage_owner)
                identity: Dict[str, str] = {}
            else:
                identity = {
                    "parent_node_sha": str(
                        provenance.get("parent_node_id", "")
                    ).strip(),
                    "preparation_attempt_id": str(
                        self._tool_context.get(
                            "proposal_preparation_attempt_id", ""
                        )
                    ).strip(),
                    "candidate_attempt_id": str(
                        provenance.get("attempt_id", "")
                    ).strip(),
                }
                if not all(identity.values()):
                    raise HitlValidationError(
                        "Collaborative plan-owner access has incomplete identity."
                    )
                binding = state.bind_candidate_planning_discussion(**identity)
            session = binding.snapshot()
        except HitlRuntimeStateError as exc:
            raise HitlValidationError(str(exc)) from exc
        if (
            session.get("phase") not in {"final_writing", "reopen_pending"}
            or (
                not isinstance(stage_owner, dict)
                and str(session.get("admitted_proposal_idea_id", "")).strip()
                != str(provenance.get("proposal_idea_id", "")).strip()
            )
        ):
            raise HitlValidationError(
                "Planning discussion records are not owned by the active plan writer."
            )
        return {
            "identity": identity,
            "session": session,
            "planning_binding": binding,
            "discussion_kind": "planning",
        }

    def _proposal_discussion_final_owner_state_context(self) -> Dict[str, Any]:
        """Return the exact collaborative session owned by this final proposer."""

        if (
            str(self._tool_context.get("command_profile", "")) != "default"
            or self.tool_scope is not None
            or self._tool_context.get("hitl_stage") != "proposal"
        ):
            raise HitlValidationError(
                "Proposal discussion reading does not match the final-owner session."
            )
        provenance = self._tool_context.get("provenance")
        if not isinstance(provenance, dict):
            raise HitlValidationError(
                "Collaborative final-owner access requires runtime provenance."
            )
        identity = {
            "parent_node_sha": str(provenance.get("parent_node_id", "")).strip(),
            "preparation_attempt_id": str(
                self._tool_context.get("proposal_preparation_attempt_id", "")
            ).strip(),
            "candidate_attempt_id": str(provenance.get("attempt_id", "")).strip(),
        }
        if not all(identity.values()):
            raise HitlValidationError(
                "Collaborative final-owner access has incomplete identity."
            )
        from core.hitl_runtime_state import HitlRuntimeState, HitlRuntimeStateError

        try:
            session = HitlRuntimeState(self.work_dir).proposal_discussion_snapshot(
                **identity
            )
        except HitlRuntimeStateError as exc:
            raise HitlValidationError(str(exc)) from exc
        if session.get("phase") not in {"final_writing", "reopen_pending"}:
            raise HitlValidationError(
                "Proposal discussion records are not owned by the active final writer."
            )
        return {"identity": identity, "session": session}

    def _require_active_proposal_discussion_final_owner_mutation(self) -> None:
        """Reject final-proposer writes after discussion ownership is transferred."""

        if not bool(self._tool_context.get("proposal_discussion_final_owner")):
            return
        task_context = self._proposal_discussion_final_owner_state_context()
        if task_context["session"].get("phase") != "final_writing":
            raise HitlValidationError(
                "HITL_ERROR proposal_discussion_ownership_transferred\n"
                "This proposer has already returned control to the collaborative "
                "discussion. Stop this worker session; do not report more ideas or "
                "submit another proposal."
            )

    def _require_active_planning_discussion_final_owner_mutation(self) -> None:
        """Reject plan-owner writes after discussion ownership is transferred."""

        if not bool(self._tool_context.get("planning_discussion_final_owner")):
            return
        task_context = self._planning_discussion_final_owner_state_context()
        if task_context["session"].get("phase") != "final_writing":
            raise HitlValidationError(
                "HITL_ERROR planning_discussion_ownership_transferred\n"
                "This plan owner has returned control to collaborative planning. "
                "Stop this worker session; do not report more ideas or finish the phase."
            )

    @staticmethod
    def _permitted_proposal_discussion_record_ids(
        session: Dict[str, Any],
    ) -> List[str]:
        """Derive readable public records without treating artifacts as state."""

        from core.hitl_proposal_discussion import (
            permitted_proposal_discussion_record_ids,
        )

        try:
            return list(permitted_proposal_discussion_record_ids(session))
        except ValueError as exc:
            raise HitlValidationError(str(exc)) from exc

    def proposal_discussion_records_for_prompt(self) -> List[Dict[str, Any]]:
        """Return complete records authorized for the active finite task."""

        with self._tool_lock:
            task_context = self._discussion_task_state_context()
            store = self._proposal_discussion_record_store()
            permitted = self._permitted_proposal_discussion_record_ids(
                task_context["session"],
            )
            try:
                return store.ordered_records(permitted)
            except RuntimeError as exc:
                raise HitlValidationError(str(exc)) from exc

    def planning_discussion_records_for_prompt(self) -> List[Dict[str, Any]]:
        """Return planning records authorized for the active finite task."""

        from core.hitl_planning_discussion import (
            permitted_planning_discussion_record_ids,
        )

        with self._tool_lock:
            task_context = self._discussion_task_state_context()
            if task_context.get("discussion_kind") != "planning":
                raise HitlValidationError(
                    "Planning discussion records require a planning task session."
                )
            try:
                permitted = permitted_planning_discussion_record_ids(
                    task_context["session"]
                )
                return self._planning_discussion_record_store().ordered_records(
                    permitted
                )
            except (RuntimeError, ValueError) as exc:
                raise HitlValidationError(str(exc)) from exc

    def prepare_planning_discussion_prompt(
        self,
        *,
        prompt_template: str,
        public_background: Dict[str, Any],
        next_prompt_template: str = "",
        final_prompt_template: str = "",
    ) -> str:
        """Prepare bounded public meeting context for one planning turn."""

        from core.hitl_planning_discussion import prepare_planning_discussion_prompt
        from core.hitl_planning_discussion import (
            planning_discussion_reopen_source_idea_ids,
        )
        from core.hitl_run_control import current_hitl_run_budget_prompt

        with self._tool_lock:
            task_context = self._discussion_task_state_context()
            if task_context.get("discussion_kind") != "planning":
                raise HitlValidationError(
                    "Planning discussion context requires a planning task session."
                )
            self._tool_context["planning_discussion_next_prompt_template"] = str(
                next_prompt_template
            )
            self._tool_context["planning_discussion_final_prompt_template"] = str(
                final_prompt_template
            )
            self._tool_context["planning_discussion_public_background"] = dict(
                public_background
            )
            summarize_method = getattr(
                self.manager, "summarize_planning_discussion", None
            )

            def summarize(
                background: Dict[str, Any],
                prior_summary: str,
                records: List[Dict[str, Any]],
            ) -> str:
                if not callable(summarize_method):
                    raise ValueError(
                        "Planning discussion compaction requires the configured HITL manager."
                    )
                return str(
                    summarize_method(
                        public_background=background,
                        prior_summary=prior_summary,
                        records=records,
                    )
                )

            def current_session() -> Dict[str, Any]:
                return task_context["planning_binding"].snapshot()

            store = self._planning_discussion_record_store()
            source_ids = planning_discussion_reopen_source_idea_ids(
                task_context["session"], store.records()
            )
            reopen_source_ideas = HitlIdeaLog.premise_closure(
                self.log.records(), seed_idea_ids=source_ids
            )
            self._tool_context["planning_discussion_reopen_source_ideas"] = [
                dict(record) for record in reopen_source_ideas
            ]

            try:
                return prepare_planning_discussion_prompt(
                    store=store,
                    session=task_context["session"],
                    prompt_template=prompt_template,
                    public_background=public_background,
                    runtime_budget_prompt=current_hitl_run_budget_prompt(
                        self.work_dir
                    ),
                    summarize=summarize if callable(summarize_method) else None,
                    current_session=current_session,
                    reopen_source_ideas=reopen_source_ideas,
                )
            except (RuntimeError, ValueError) as exc:
                raise HitlValidationError(str(exc)) from exc

    def _require_planning_discussion_capacity(
        self,
        *,
        projected_session: Dict[str, Any],
        prompt_templates: Sequence[str],
        public_background: Dict[str, Any],
        reserve_contributions: int,
        additional_records: Sequence[Dict[str, Any]] = (),
        record_store: Optional[Any] = None,
        reopen_source_ideas: Sequence[Dict[str, Any]] = (),
    ) -> None:
        """Check one projected planning segment with the shared context budget."""

        from core.hitl_planning_discussion import (
            PLANNING_DISCUSSION_CONTEXT_MARKER,
            prepare_planning_discussion_prompt,
        )
        from core.hitl_run_control import current_hitl_run_budget_prompt

        templates = tuple(str(template) for template in prompt_templates)
        if not templates or any(
            template.count(PLANNING_DISCUSSION_CONTEXT_MARKER) != 1
            for template in templates
        ):
            raise ValueError(
                "Planning discussion capacity requires its exact prompt templates."
            )
        if (
            isinstance(reserve_contributions, bool)
            or not isinstance(reserve_contributions, int)
            or reserve_contributions < 0
        ):
            raise ValueError(
                "Planning discussion contribution reserve must be nonnegative."
            )
        reserve_tokens = (
            reserve_contributions
            * MAX_DISCUSSION_CONTRIBUTION_ESTIMATED_TOKENS
        )
        summarize_method = getattr(
            self.manager, "summarize_planning_discussion", None
        )

        def summarize(
            background: Dict[str, Any],
            prior_summary: str,
            records: List[Dict[str, Any]],
        ) -> str:
            if not callable(summarize_method):
                raise ValueError(
                    "Planning discussion compaction requires the configured HITL manager."
                )
            return str(
                summarize_method(
                    public_background=background,
                    prior_summary=prior_summary,
                    records=records,
                )
            )
        store = record_store or self._planning_discussion_record_store()
        for template in templates:
            prepare_planning_discussion_prompt(
                store=store,
                session=projected_session,
                prompt_template=template,
                public_background=public_background,
                runtime_budget_prompt=current_hitl_run_budget_prompt(self.work_dir),
                summarize=summarize if callable(summarize_method) else None,
                additional_records=additional_records,
                reserve_tokens=reserve_tokens,
                persist_cache=False,
                reopen_source_ideas=reopen_source_ideas,
            )

    def _validate_planning_discussion_task_capacity(
        self,
        *,
        task_context: Dict[str, Any],
        result: Dict[str, Any],
    ) -> None:
        """Reject a turn before it makes the next mandatory prompt impossible."""

        from core.hitl_discussion import parse_discussion_task_id
        from core.hitl_planning_discussion import (
            PLANNING_DISCUSSION_CONTEXT_MARKER,
            project_planning_discussion_task_result,
        )

        next_template = str(
            self._tool_context.get("planning_discussion_next_prompt_template", "")
        )
        final_template = str(
            self._tool_context.get("planning_discussion_final_prompt_template", "")
        )
        background = self._tool_context.get("planning_discussion_public_background")
        raw_reopen_source_ideas = self._tool_context.get(
            "planning_discussion_reopen_source_ideas",
            (),
        )
        if (
            final_template.count(PLANNING_DISCUSSION_CONTEXT_MARKER) != 1
            or not isinstance(background, dict)
            or not isinstance(raw_reopen_source_ideas, (list, tuple))
            or any(not isinstance(record, dict) for record in raw_reopen_source_ideas)
        ):
            raise HitlValidationError(
                "HITL_ERROR discussion_context_unavailable\n"
                "Runtime cannot verify the remaining planning discussion and formal plan."
            )
        try:
            projected, additional = project_planning_discussion_task_result(
                task_context["session"],
                task_id=task_context["task_id"],
                result=result,
            )
            incomplete_contributions = sum(
                1
                for task_id, task in projected["tasks"].items()
                if parse_discussion_task_id(task_id).phase == "response"
                and task.get("result_record_id") != task_id
            )
            templates: list[tuple[Dict[str, Any], str, int]] = []
            if projected["phase"] != "final_writing":
                if next_template.count(PLANNING_DISCUSSION_CONTEXT_MARKER) != 1:
                    raise ValueError(
                        "Planning discussion next-turn template is unavailable."
                    )
                templates.append(
                    (projected, next_template, incomplete_contributions)
                )
            final_projection = json.loads(json.dumps(projected))
            final_projection["phase"] = "final_writing"
            templates.append(
                (final_projection, final_template, incomplete_contributions)
            )
            for capacity_session, template, reserve in templates:
                self._require_planning_discussion_capacity(
                    projected_session=capacity_session,
                    prompt_templates=(template,),
                    public_background=background,
                    reserve_contributions=reserve,
                    additional_records=(additional,),
                    reopen_source_ideas=raw_reopen_source_ideas,
                )
        except ValueError as exc:
            raise HitlValidationError(
                "HITL_ERROR discussion_context_too_large\n"
                "This result would make a required planning turn or the formal plan "
                "prompt exceed the verified context budget. Revise this result and retry."
            ) from exc

    def register_proposal_discussion_prompt_template(self, prompt_template: str) -> None:
        """Retain the current final-owner template for reopen capacity validation."""

        from core.hitl_proposal_discussion import PROPOSAL_DISCUSSION_CONTEXT_MARKER

        with self._tool_lock:
            self._proposal_discussion_final_owner_state_context()
            template = str(prompt_template)
            if template.count(PROPOSAL_DISCUSSION_CONTEXT_MARKER) != 1:
                raise HitlValidationError(
                    "Collaborative final writing requires one discussion context marker."
                )
            self._tool_context["proposal_discussion_prompt_template"] = template

    def _require_proposal_discussion_capacity(
        self,
        *,
        projected_session: Dict[str, Any],
        prompt_templates: Sequence[str],
        public_background: Dict[str, Any],
        reserve_contributions: int,
        additional_records: Sequence[Dict[str, Any]] = (),
        reopen_source_ideas: Sequence[Dict[str, Any]] = (),
        allow_reopen: bool = False,
        maximum_prompt_chars: Optional[int] = None,
        record_store: Optional[Any] = None,
    ) -> None:
        """Check one projected segment using the canonical prompt budget logic."""

        from core.hitl_proposal_discussion import (
            PROPOSAL_DISCUSSION_CONTEXT_MARKER,
            prepare_proposal_discussion_prompt,
        )
        from core.hitl_run_control import current_hitl_run_budget_prompt

        templates = tuple(str(template) for template in prompt_templates)
        if not templates or any(
            template.count(PROPOSAL_DISCUSSION_CONTEXT_MARKER) != 1
            for template in templates
        ):
            raise ValueError(
                "Proposal discussion capacity requires its exact prompt templates."
            )
        if (
            isinstance(reserve_contributions, bool)
            or not isinstance(reserve_contributions, int)
            or reserve_contributions < 0
        ):
            raise ValueError(
                "Proposal discussion contribution reserve must be nonnegative."
            )
        summarize_method = getattr(
            self.manager,
            "summarize_proposal_discussion",
            None,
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

        reserve_tokens = (
            reserve_contributions * MAX_DISCUSSION_CONTRIBUTION_ESTIMATED_TOKENS
        )
        store = record_store or self._proposal_discussion_record_store()
        for template in templates:
            prepare_proposal_discussion_prompt(
                store=store,
                session=projected_session,
                prompt_template=template,
                public_background=public_background,
                runtime_budget_prompt=current_hitl_run_budget_prompt(self.work_dir),
                summarize=summarize if callable(summarize_method) else None,
                allow_reopen=allow_reopen,
                additional_records=additional_records,
                reopen_source_ideas=reopen_source_ideas,
                reserve_tokens=reserve_tokens,
                maximum_prompt_chars=maximum_prompt_chars,
                persist_cache=False,
            )

    def _validate_proposal_discussion_continue_capacity(
        self,
        *,
        task_context: Dict[str, Any],
        result: Dict[str, Any],
    ) -> None:
        """Reject a lead continuation before it commits an over-capacity round."""

        from agents.autoresearch_proposer import (
            MAX_AUTORESEARCH_PROPOSER_PROMPT_CHARS,
        )
        from core.hitl_proposal_discussion import (
            project_next_proposal_discussion_response,
            project_proposal_discussion_final_writing,
        )

        templates = self._tool_context.get(
            "proposal_discussion_capacity_prompt_templates"
        )
        public_background = self._tool_context.get(
            "proposal_discussion_public_background"
        )
        final_template = self._tool_context.get(
            "proposal_discussion_final_prompt_template"
        )
        if (
            not isinstance(templates, tuple)
            or not isinstance(public_background, dict)
            or not isinstance(final_template, str)
            or not final_template
        ):
            raise HitlValidationError(
                "HITL_ERROR discussion_context_unavailable\n"
                "Runtime cannot verify another response round from this lead session. "
                "Choose finalize instead."
            )
        try:
            projected, missing, additional = (
                project_next_proposal_discussion_response(
                    task_context["session"],
                    decision_result=result,
                )
            )
            self._require_proposal_discussion_capacity(
                projected_session=projected,
                prompt_templates=templates,
                public_background=public_background,
                reserve_contributions=missing,
                additional_records=additional,
            )
            final_projected, _ = project_proposal_discussion_final_writing(projected)
            self._require_proposal_discussion_capacity(
                projected_session=final_projected,
                prompt_templates=(final_template,),
                public_background=public_background,
                reserve_contributions=missing,
                additional_records=additional,
                maximum_prompt_chars=MAX_AUTORESEARCH_PROPOSER_PROMPT_CHARS,
            )
        except ValueError as exc:
            raise HitlValidationError(
                "HITL_ERROR discussion_context_too_large\n"
                "Another response round would exceed the verified meeting context budget. "
                "Choose finalize instead."
            ) from exc

    def _validate_proposal_discussion_finalize_capacity(
        self,
        *,
        task_context: Dict[str, Any],
        result: Dict[str, Any],
    ) -> None:
        """Reject final writing before committing a prompt that cannot launch."""

        from agents.autoresearch_proposer import (
            MAX_AUTORESEARCH_PROPOSER_PROMPT_CHARS,
        )
        from core.hitl_proposal_discussion import (
            project_proposal_discussion_final_writing,
        )

        public_background = self._tool_context.get(
            "proposal_discussion_public_background"
        )
        final_template = self._tool_context.get(
            "proposal_discussion_final_prompt_template"
        )
        if (
            not isinstance(public_background, dict)
            or not isinstance(final_template, str)
            or not final_template
        ):
            raise HitlValidationError(
                "HITL_ERROR discussion_context_unavailable\n"
                "Runtime cannot verify formal proposal writing from this lead session."
            )
        try:
            projected, additional = project_proposal_discussion_final_writing(
                task_context["session"],
                decision_result=result,
            )
            self._require_proposal_discussion_capacity(
                projected_session=projected,
                prompt_templates=(final_template,),
                public_background=public_background,
                reserve_contributions=0,
                additional_records=additional,
                maximum_prompt_chars=MAX_AUTORESEARCH_PROPOSER_PROMPT_CHARS,
            )
        except ValueError as exc:
            raise HitlValidationError(
                "HITL_ERROR discussion_context_too_large\n"
                "Formal proposal writing would exceed the verified context budget. "
                "Shorten the final decision explanation and retry."
            ) from exc

    def _validate_proposal_discussion_reopen_capacity(
        self,
        *,
        task_context: Dict[str, Any],
        record_id: str,
        result: Dict[str, Any],
    ) -> None:
        """Verify one more bounded turn and later final writing fit before handoff."""

        from agents.autoresearch_proposer import (
            MAX_AUTORESEARCH_PROPOSER_PROMPT_CHARS,
            collect_public_proposal_context,
        )
        from core.hitl_proposal_discussion import (
            project_next_proposal_discussion_response,
        )

        prompt_template = str(
            self._tool_context.get("proposal_discussion_prompt_template", "")
        )
        if not prompt_template:
            raise HitlValidationError(
                "HITL_ERROR discussion_context_unavailable\n"
                "Runtime cannot verify another meeting round from this proposer launch. "
                "Revise directly through the existing proposal workflow."
            )
        try:
            projected, missing, _additional = (
                project_next_proposal_discussion_response(task_context["session"])
            )
        except ValueError as exc:
            raise HitlValidationError(str(exc)) from exc

        idea_ids = [result["proposal_idea_id"], result["feedback_ref"]]
        ideas_by_id = {
            str(record.get("idea_id", "")): record for record in self.log.records()
        }
        if any(idea_id not in ideas_by_id for idea_id in idea_ids):
            raise HitlValidationError(
                "Proposal discussion reopening references an unavailable finalized idea."
            )
        additional_record = {
            "record_id": record_id,
            "kind": "reopen",
            "result": dict(result),
        }
        public_background = collect_public_proposal_context(
            self.work_dir,
            include_attempt_history=False,
            hitl_autoresearch_whiteboard=True,
        )
        try:
            self._require_proposal_discussion_capacity(
                projected_session=projected,
                prompt_templates=(prompt_template,),
                public_background=public_background,
                reserve_contributions=missing,
                allow_reopen=True,
                additional_records=[additional_record],
                reopen_source_ideas=[ideas_by_id[idea_id] for idea_id in idea_ids],
                maximum_prompt_chars=MAX_AUTORESEARCH_PROPOSER_PROMPT_CHARS,
            )
        except ValueError as exc:
            raise HitlValidationError(
                "HITL_ERROR discussion_context_too_large\n"
                "Another response round would exceed the verified meeting context budget. "
                "Revise directly through the existing proposal workflow."
            ) from exc

    def prepare_proposal_discussion_prompt(
        self,
        *,
        prompt_template: str,
        public_background: Dict[str, Any],
        capacity_prompt_templates: Sequence[str] = (),
        final_prompt_template: str = "",
    ) -> str:
        """Prepare bounded public meeting context for the active finite task."""

        from agents.autoresearch_proposer import (
            MAX_AUTORESEARCH_PROPOSER_PROMPT_CHARS,
        )
        from core.hitl_proposal_discussion import (
            PROPOSAL_DISCUSSION_CONTEXT_MARKER,
            parse_proposal_discussion_task_id,
            prepare_proposal_discussion_prompt,
            project_initial_proposal_discussion_segment,
            project_proposal_discussion_final_writing,
            proposal_discussion_reopen_source_idea_ids,
        )
        from core.hitl_run_control import (
            current_hitl_run_budget_prompt,
            raise_if_hitl_run_stop_requested,
        )

        with self._tool_lock:
            task_context = self._discussion_task_state_context()
            store = self._proposal_discussion_record_store()
            capacity_templates = tuple(
                str(template) for template in capacity_prompt_templates
            )
            formal_template = str(final_prompt_template)
            task_phase = str(
                parse_proposal_discussion_task_id(task_context["task_id"]).phase
            )
            if task_phase in {"initial", "decision"} and (
                not capacity_templates
                or formal_template.count(PROPOSAL_DISCUSSION_CONTEXT_MARKER) != 1
            ):
                raise HitlValidationError(
                    "HITL_ERROR discussion_context_unavailable\n"
                    "Runtime cannot verify the next mandatory discussion segment and "
                    "formal proposal writing."
                )
            self._tool_context[
                "proposal_discussion_capacity_prompt_templates"
            ] = capacity_templates
            self._tool_context[
                "proposal_discussion_final_prompt_template"
            ] = formal_template
            self._tool_context["proposal_discussion_public_background"] = dict(
                public_background
            )

        summarize_method = getattr(
            self.manager,
            "summarize_proposal_discussion",
            None,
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
            with self._tool_lock:
                return dict(self._discussion_task_state_context()["session"])

        raise_if_hitl_run_stop_requested()
        records = store.records()
        source_ids = proposal_discussion_reopen_source_idea_ids(
            task_context["session"],
            records,
        )
        ideas_by_id = {
            str(record.get("idea_id", "")): record for record in self.log.records()
        }
        if any(idea_id not in ideas_by_id for idea_id in source_ids):
            raise HitlValidationError(
                "Proposal discussion reopening references an unavailable finalized idea."
            )
        if task_phase == "initial":
            try:
                opening, response = project_initial_proposal_discussion_segment(
                    task_context["session"]
                )
                if len(capacity_templates) != 2:
                    raise ValueError(
                        "Initial discussion capacity requires opening and response templates."
                    )
                for (projected, missing), template in zip(
                    (opening, response),
                    capacity_templates,
                    strict=True,
                ):
                    self._require_proposal_discussion_capacity(
                        projected_session=projected,
                        prompt_templates=(template,),
                        public_background=public_background,
                        reserve_contributions=missing,
                    )
                final_projected, _ = project_proposal_discussion_final_writing(
                    response[0]
                )
                self._require_proposal_discussion_capacity(
                    projected_session=final_projected,
                    prompt_templates=(formal_template,),
                    public_background=public_background,
                    reserve_contributions=response[1],
                    maximum_prompt_chars=MAX_AUTORESEARCH_PROPOSER_PROMPT_CHARS,
                )
            except ValueError as exc:
                raise HitlProposalDiscussionCapacityError(
                    "HITL_ERROR discussion_context_too_large\n"
                    "The mandatory first response segment would exceed the verified "
                    "meeting context budget."
                ) from exc
        return prepare_proposal_discussion_prompt(
            store=store,
            session=task_context["session"],
            prompt_template=prompt_template,
            public_background=public_background,
            runtime_budget_prompt=current_hitl_run_budget_prompt(self.work_dir),
            summarize=summarize if callable(summarize_method) else None,
            current_session=current_session,
            reopen_source_ideas=[ideas_by_id[idea_id] for idea_id in source_ids],
        )

    def view_current_frontier_for_tool(self) -> Dict[str, Any]:
        profile = str(self._tool_context.get("command_profile", "default"))
        if (
            self.pipeline_stage != "experiment_runner"
            or (
                self._tool_context.get("hitl_stage") != "proposal"
                and profile not in {"proposal_verifier", "proposal_reviewer"}
            )
        ):
            raise HitlValidationError(
                "HITL_ERROR frontier_wrong_context\n"
                "`view_current_frontier` is available only during AutoResearch HITL proposal work.\n"
                "Continue with the command appropriate for the current HITL phase."
            )
        from core.hitl_frontier import HitlFrontierStore

        current = HitlFrontierStore(self.work_dir).current_for_worker()
        return {"frontier": current, "text": json.dumps(current, ensure_ascii=False, indent=2)}

    def resolve_tool_raised_payload(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not self._worker_request_lock.acquire(blocking=False):
            raise HitlActiveWorkerRequestError(self._pending_worker_command())
        try:
            with self._tool_lock:
                raised_idea = self._record_from_tool_payload(payload, raised=True)
                raised_idea["reason_for_escalation"] = _require_text(
                    payload.get("reason_for_escalation"),
                    "reason_for_escalation",
                    "Raised HITL idea",
                )
                return self._resolve_prepared_tool_raised_payload(raised_idea)
        finally:
            self._worker_request_lock.release()

    def _resume_prepared_raised_payload(self, raised_idea: Dict[str, Any]) -> Dict[str, Any]:
        if not self._worker_request_lock.acquire(blocking=False):
            raise HitlActiveWorkerRequestError(self._pending_worker_command())
        try:
            with self._tool_lock:
                return self._resolve_prepared_tool_raised_payload(dict(raised_idea))
        finally:
            self._worker_request_lock.release()

    def _resolve_prepared_tool_raised_payload(
        self,
        raised_idea: Dict[str, Any],
    ) -> Dict[str, Any]:
        request_key = self._raised_idea_request_key(raised_idea)
        prior = self._raised_idea_results.get(request_key)
        if prior is not None:
            return dict(prior)
        logged = self.resolve_raised_payload(
            raised_idea,
            provenance=self._tool_context.get("provenance"),
        )
        result = self._normalize_raised_resolution(logged)
        self._raised_idea_results[request_key] = dict(result)
        return result

    def _normalize_raised_resolution(
        self,
        resolution: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Convert a manager raised-idea resolution into a worker continuation."""
        feedback = str(
            resolution.get("manager_feedback")
            or resolution.get("human_feedback")
            or resolution.get("decision")
            or ""
        ).strip()
        hitl_stage = str(self._tool_context.get("hitl_stage", self.current_hitl_stage))
        if hitl_stage == "review":
            prompt_block = self.compose_worker_prompt(
                hitl_stage="review",
                phase_prompt=self.review_prompt_block(feedback),
            )
        else:
            prompt_block = self.compose_worker_prompt(
                hitl_stage="execution",
                phase_prompt=self.execution_prompt_block(
                    mode="continue",
                    feedback=feedback,
                ),
            )
        self._update_worker_continuation(
            prompt_block=prompt_block,
            hitl_stage=hitl_stage,
            status="running",
        )
        return {
            "idea_id": resolution.get("idea_id"),
            "decision": resolution.get("decision", ""),
            "feedback": feedback,
            "prompt_block": prompt_block,
        }

    def log_frontier_decision(
        self,
        *,
        proposal_idea_id: str,
        accepted: bool,
        reason: str,
        provenance: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Finalize the manager's strategic scored-candidate decision."""
        return log_frontier_decision_record(
            self.work_dir,
            proposal_idea_id=proposal_idea_id,
            accepted=accepted,
            reason=reason,
            provenance=provenance,
        )

    def log_frontier_maintenance_decision(
        self,
        *,
        action: str,
        node_sha: str,
        active_node_shas: List[str],
        reason: str,
        premise_idea_id: str,
    ) -> Dict[str, Any]:
        """Log one runtime-constrained manager frontier decision.

        The manager chooses a node SHA and supplies its rationale. Runtime owns
        the complete option set and translates the selected SHA into the
        schema's stable ``O<n>`` decision id.
        """
        if action not in {"prune", "select"}:
            raise HitlValidationError("Frontier maintenance action must be prune or select")
        chosen = str(node_sha).strip()
        options = [
            {"option_id": f"O{index}", "text": f"Frontier node {sha}"}
            for index, sha in enumerate(active_node_shas, start=1)
        ]
        decision = next(
            (option["option_id"] for option in options if option["text"] == f"Frontier node {chosen}"),
            "",
        )
        if not decision:
            raise HitlValidationError("Manager selected a node outside the runtime frontier options")
        rationale = _require_text(reason, "reason", "Frontier maintenance decision")
        premise = _require_text(
            premise_idea_id, "premise_idea_id", "Frontier maintenance decision"
        )
        decision_needed = (
            "Which active frontier node should be removed from the portfolio?"
            if action == "prune"
            else "Which remaining active frontier node should be the workspace basis for the next proposal?"
        )
        context = (
            "Runtime enforced the active-frontier capacity before the next proposal."
            if action == "prune"
            else "Runtime requested the manager to choose the workspace basis for the next proposal."
        )
        for existing in reversed(self.log.records()):
            if (
                existing.get("idea_type") == "decision"
                and existing.get("level") == "B"
                and existing.get("actor") == "manager"
                and existing.get("decision_needed") == decision_needed
                and existing.get("premises") == [premise]
                and existing.get("decision") == decision
            ):
                return existing
        provenance: Dict[str, Any] = {}
        for record in reversed(self.log.records()):
            if str(record.get("idea_id", "")).strip() == premise:
                provenance = _runtime_provenance(record)
                break
        record = {
            "pipeline_stage": "experiment_runner",
            "hitl_stage": "review",
            "idea_type": "decision",
            "idea_category": "other",
            "level": "B",
            "actor": "manager",
            "premises": [premise],
            "context": context,
            "related_artifacts": [],
            "decision_needed": decision_needed,
            "options": options,
            "decision": decision,
            "manager_feedback": rationale,
            "raised": False,
        }
        _apply_runtime_provenance(record, provenance)
        return self.log.append(record, idempotent=True)

    def log_proposal_preparation_decision(
        self,
        *,
        choice: str,
        reason: str,
        premise_idea_id: str,
        provenance: Dict[str, Any],
        agent: str = "",
        objective: str = "",
    ) -> Dict[str, Any]:
        """Persist one manager-authored proposal-preparation decision.

        Operational run ordinals intentionally stay in preparation-local log
        paths; the idea record carries only the preparation provenance and the
        manager's semantic choice.
        """
        if choice not in {"proceed", "call_additional_agent"}:
            raise HitlValidationError(
                "Proposal preparation choice must be proceed or call_additional_agent"
            )
        rationale = _require_text(reason, "reason", "Proposal preparation decision")
        premise = _require_text(
            premise_idea_id, "premise_idea_id", "Proposal preparation decision"
        )
        selected_agent = str(agent).strip()
        selected_objective = str(objective).strip()
        if choice == "call_additional_agent":
            _require_text(selected_agent, "agent", "Proposal preparation decision")
            _require_text(selected_objective, "objective", "Proposal preparation decision")
        record = {
            "pipeline_stage": "experiment_runner",
            "hitl_stage": "review",
            "idea_type": "decision",
            "idea_category": "search_strategy",
            "level": "B",
            "actor": "manager",
            "premises": [premise],
            "context": (
                "Manager prepared the next proposal within the active "
                "AutoResearch preparation session."
            ),
            "related_artifacts": [],
            "decision_needed": (
                "Should runtime proceed to the next proposal or run an additional agent first?"
            ),
            "options": [
                "Proceed to the next proposal using the available evidence.",
                "Run an additional agent, then return to proposal preparation.",
            ],
            "decision": "O1" if choice == "proceed" else "O2",
            "manager_feedback": (
                rationale
                if choice == "proceed"
                else f"{rationale}\n\nAgent: {selected_agent}\nObjective: {selected_objective}"
            ),
            "raised": False,
        }
        _apply_runtime_provenance(record, provenance)
        return self.log.append(record, idempotent=True)

    def log_scoring_recovery_decision(
        self,
        *,
        scoring_review_idea_id: str,
        context: str,
        manager_feedback: str,
        provenance: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Finalize manager scoring-repair feedback as one idempotent B-level idea."""
        premise = _require_text(
            scoring_review_idea_id,
            "scoring_review_idea_id",
            "AutoResearch scoring-recovery decision",
        )
        feedback = _require_text(
            manager_feedback,
            "manager_feedback",
            "AutoResearch scoring-recovery decision",
        )
        for existing in reversed(self.log.records()):
            if (
                existing.get("pipeline_stage") == "experiment_runner"
                and existing.get("hitl_stage") == "review"
                and existing.get("idea_type") == "decision"
                and existing.get("level") == "B"
                and existing.get("actor") == "manager"
                and existing.get("premises") == [premise]
                and existing.get("decision_needed")
                == "Must this candidate be repaired before objective scoring can continue?"
            ):
                return existing
        record = {
            "pipeline_stage": "experiment_runner",
            "hitl_stage": "review",
            "idea_type": "decision",
            "idea_category": "evaluation_choice",
            "level": "B",
            "actor": "manager",
            "premises": [premise],
            "context": _require_text(
                context,
                "context",
                "AutoResearch scoring-recovery decision",
            ),
            "related_artifacts": [
                {
                    "path": "scoring/results.json",
                    "description": "Runtime-derived scoring output that required repair.",
                }
            ],
            "decision_needed": "Must this candidate be repaired before objective scoring can continue?",
            "options": ["Return the candidate to the worker for repair and rescore."],
            "decision": "O1",
            "manager_feedback": feedback,
            "raised": True,
        }
        _apply_runtime_provenance(record, provenance)
        return self.log.append(record, idempotent=True)

    def log_initial_scoring_decision(
        self,
        *,
        scoring_review_idea_id: str,
        approved: bool,
        context: str,
        manager_feedback: str,
        repair_target: str = "",
    ) -> Dict[str, Any]:
        """Record the manager's final initial-score readiness decision."""
        premise = _require_text(
            scoring_review_idea_id,
            "scoring_review_idea_id",
            "Initial AutoResearch scoring decision",
        )
        feedback = str(manager_feedback).strip()
        target = str(repair_target).strip()
        if approved and target:
            raise HitlValidationError(
                "Approved initial scoring decisions cannot select a repair target."
            )
        if approved:
            feedback = ""
        else:
            feedback = _require_text(
                feedback,
                "manager_feedback",
                "Initial AutoResearch scoring repair decision",
            )
            if target not in {"experiment_runner", "rule_maker"}:
                raise HitlValidationError(
                    "Initial scoring feedback must target experiment_runner or rule_maker."
                )
        record = {
            "pipeline_stage": "experiment_runner",
            "hitl_stage": "review",
            "idea_type": "decision",
            "idea_category": "evaluation_choice",
            "level": "B",
            "actor": "manager",
            "premises": [premise],
            "context": _require_text(
                context,
                "context",
                "Initial AutoResearch scoring decision",
            ),
            "related_artifacts": [
                {
                    "path": "scoring/results.json",
                    "description": "Runtime-produced objective scoring result for the initial experiment.",
                }
            ],
            "decision_needed": "Is the scored initial experiment ready to become the AutoResearch root node?",
            "options": [
                "Accept the error-free scored initial experiment as the root node.",
                "Return targeted repair feedback either to the experiment runner or, after "
                "restoring the pre-experiment boundary, to rule-maker execution review.",
            ],
            "decision": "O1" if approved else "O2",
            "manager_feedback": feedback,
            "repair_target": target,
            "raised": not approved,
        }
        return self.log.append(record, idempotent=True)

    def log_baseline_construction_decision(
        self,
        *,
        scoring_review_idea_id: str,
        approved: bool,
        context: str,
        manager_feedback: str,
    ) -> Dict[str, Any]:
        """Record review of a bootstrap evaluator for a fixed experiment."""
        premise = _require_text(
            scoring_review_idea_id,
            "scoring_review_idea_id",
            "Baseline construction scoring decision",
        )
        feedback = str(manager_feedback).strip()
        if not approved:
            feedback = _require_text(
                feedback,
                "manager_feedback",
                "Baseline evaluator repair decision",
            )
        record = {
            "pipeline_stage": "rule_maker",
            "hitl_stage": "review",
            "idea_type": "decision",
            "idea_category": "evaluation_choice",
            "level": "B",
            "actor": "manager",
            "premises": [premise],
            "context": _require_text(
                context,
                "context",
                "Baseline construction scoring decision",
            ),
            "related_artifacts": [
                {
                    "path": "scoring/results.json",
                    "description": "Runtime-produced score for the completed Ordinary workspace.",
                }
            ],
            "decision_needed": (
                "Is this evaluator valid for publishing the completed workspace as "
                "the AutoResearch root?"
            ),
            "options": [
                "Approve the evaluator and publish the scored workspace.",
                "Return evaluator repair feedback to the rule maker.",
            ],
            "decision": "O1" if approved else "O2",
            "manager_feedback": "" if approved else feedback,
            "raised": not approved,
        }
        return self.log.append(record, idempotent=True)

    def scoring_repair_response(
        self,
        *,
        context: str,
        manager_feedback: str,
        record: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Return one held finish request from scoring to review for repair."""
        feedback = _require_text(
            manager_feedback,
            "manager_feedback",
            "Runtime scoring repair response",
        )
        pending = self._pending_worker_command()
        manager_request_key = str((pending or {}).get("request_key", "")).strip()
        if not manager_request_key:
            raise HitlValidationError(
                "Runtime scoring repair has no pending phase-finish request to resume."
            )
        request_key = self._phase_finish_request_key_for(
            hitl_stage=str((pending or {}).get("hitl_stage", "")).strip(),
            plan_fingerprint=str((pending or {}).get("plan_fingerprint", "")).strip(),
            workspace_fingerprint=str(
                (pending or {}).get("workspace_fingerprint", "")
            ).strip(),
            summary=str((pending or {}).get("finish_summary", "")).strip(),
            related_artifacts=_as_related_artifacts(
                (pending or {}).get("related_artifacts")
            ),
        )
        prompt_block = self.compose_worker_prompt(
            hitl_stage="review",
            phase_prompt=self.review_prompt_block(feedback),
        )
        current_stage = str(self._tool_context.get("hitl_stage", self.current_hitl_stage))
        if current_stage == "execution":
            self.transition_worker_stage("review", prompt_block=prompt_block)
        elif current_stage == "review":
            # A second scoring repair is a new review revision, not an invalid
            # execution-to-review transition.
            self._install_stage_guards("review")
            self._write_idea_tool_commands()
            self._update_worker_continuation(
                prompt_block=prompt_block,
                hitl_stage="review",
                status="running",
            )
        else:
            raise HitlValidationError(
                f"Runtime scoring repair is invalid during HITL stage {current_stage!r}."
            )
        self._phase_finish_result = {
            "called": True,
            "status": "feedback",
            "hitl_stage": "review",
            "manager_feedback": feedback,
            "context": _require_text(context, "context", "Runtime scoring repair response"),
            "record": dict(record),
            "next_phase": "review",
            "final": False,
        }
        return self._remember_phase_finish_response(
            request_key,
            {
                "status": "feedback",
                "feedback": feedback,
                "next_phase": "review",
                "instruction": (
                    "Objective scoring found repairable issues. Apply the manager feedback, "
                    "update the living plan and affected artifacts, then call "
                    "hitl-finish-phase again."
                ),
                "prompt_block": prompt_block,
                "final": False,
                "record": dict(record),
            },
        )

    def initial_rule_maker_repair_response(
        self,
        *,
        context: str,
        manager_feedback: str,
        record: Dict[str, Any],
    ) -> Dict[str, Any]:
        """End the experiment request so runtime can reopen rule-maker review."""
        feedback = _require_text(
            manager_feedback,
            "manager_feedback",
            "Initial rule-maker scoring repair response",
        )
        pending = self._pending_worker_command()
        if not str((pending or {}).get("request_key", "")).strip():
            raise HitlValidationError(
                "Initial rule-maker repair has no pending phase-finish request to resume."
            )
        request_key = self._phase_finish_request_key_for(
            hitl_stage=str((pending or {}).get("hitl_stage", "")).strip(),
            plan_fingerprint=str((pending or {}).get("plan_fingerprint", "")).strip(),
            workspace_fingerprint=str(
                (pending or {}).get("workspace_fingerprint", "")
            ).strip(),
            summary=str((pending or {}).get("finish_summary", "")).strip(),
            related_artifacts=_as_related_artifacts(
                (pending or {}).get("related_artifacts")
            ),
        )
        normalized_context = _require_text(
            context,
            "context",
            "Initial rule-maker scoring repair response",
        )
        self._phase_finish_result = {
            "called": True,
            "status": "feedback",
            "hitl_stage": str((pending or {}).get("hitl_stage", "")).strip(),
            "manager_feedback": feedback,
            "context": normalized_context,
            "record": dict(record),
            "final": True,
            "rule_maker_repair_requested": True,
        }
        return self._remember_phase_finish_response(
            request_key,
            {
                "status": "feedback",
                "feedback": feedback,
                "context": normalized_context,
                "instruction": (
                    "This experiment-worker invocation is complete. Runtime will restore "
                    "the pre-experiment boundary and reopen rule-maker execution review. "
                    "Do not retry hitl-finish-phase."
                ),
                "final": True,
                "rule_maker_repair_requested": True,
                "record": dict(record),
            },
        )

    def set_scoring_conformance_reporter(
        self, reporter: Optional[Callable[[], str]]
    ) -> None:
        """Provide the sanitized scoring-conformance reporter for manager review.

        The report is advisory evidence for the rule-maker review, never a gate.
        A falsy reporter clears it.
        """
        self._scoring_conformance_reporter = reporter or None

    def _scoring_conformance_report_for_review(self, hitl_stage: str) -> str:
        """Produce the manager-facing conformance report for this finish, if any.

        Only runs past the plan phase, where the evaluator exists. A reporter
        that raises degrades to an ``UNAVAILABLE`` note rather than failing the
        review, so a verifier fault never blocks the rule maker. A run stop
        propagates to the existing cancellation path instead.
        """
        from core.hitl_run_control import HitlRunStopRequested

        reporter = self._scoring_conformance_reporter
        if not callable(reporter) or hitl_stage == "plan":
            return ""
        try:
            return str(reporter() or "")
        except HitlRunStopRequested:
            raise
        except Exception as exc:
            print(f"⚠️  Scoring conformance report unavailable: {exc}")
            return (
                "Automated conformance check: UNAVAILABLE (the verifier errored). "
                "Decide from your own review of the public design."
            )

    def _durable_conformance_report(self, request_key: str, hitl_stage: str) -> str:
        """Return the conformance report for this phase-finish request, once.

        The report is part of the durable phase-finish request. A resumed request
        replays the report persisted on its pending command instead of rerunning
        the model verifier, so recovery continues from the same evidence and does
        not repeat an expensive verifier call. It is generated only the first
        time this request is raised, then persisted by ``review_phase_finish``.
        """
        pending = self._pending_worker_command()
        if (
            isinstance(pending, dict)
            and str(pending.get("request_key", "")) == request_key
            and "verifier_report" in pending
        ):
            return str(pending.get("verifier_report") or "")
        return self._scoring_conformance_report_for_review(hitl_stage)

    def _enable_slurm_for_stage(self) -> None:
        context = self._tool_context
        if (self._slurm and context.get("command_profile") == "default"
                and context["hitl_stage"] in {"execution", "review"}
                and self.pipeline_stage in {"resource_finder", "rule_maker", "experiment_runner"}
                and not context.get("baseline_construction")):
            context["allowed_worker_commands"].add("hitl-slurm")

    @property
    def slurm_recovery_notices(self):
        from core.native_slurm import recovery_notices_for

        if self._tool_context.get("command_profile") == "default":
            return recovery_notices_for(self.work_dir)
        return None

    def begin_slurm_worker(self, prompt: str, *, replacement: bool = False) -> str:
        if not self._slurm or self._tool_context.get("command_profile") != "default":
            return prompt
        from core.native_slurm import WORKER_INSTRUCTIONS

        with self._slurm.lock:
            self._slurm_owner = secrets.token_hex(16)
            self._slurm_invocation += 1
            if replacement and "hitl-slurm" in self._tool_context["allowed_worker_commands"]:
                jobs = self._slurm.outstanding_experiments()
                snapshot = self._slurm.describe_jobs(jobs)
                prompt += (
                    "\n\nManaged Slurm jobs survive worker replacement. "
                    f"Last known outstanding jobs: {snapshot or 'none'}. States may have changed. "
                    "Resume any held request first. When authorized to execute, run "
                    "hitl-slurm list --all before submitting more. Check completed outputs "
                    "and failed job logs, and continue monitoring outstanding experiments."
                )
        if WORKER_INSTRUCTIONS not in prompt:
            prompt += "\n\n" + WORKER_INSTRUCTIONS
        return prompt

    def end_slurm_worker(self) -> None:
        if self._slurm:
            # The controller retains allocations across replacements. Only
            # the previous invocation's permission to issue requests expires.
            with self._slurm.lock:
                self._slurm_owner = ""

    def _validate_slurm_invocation(self, invocation: Optional[str]) -> None:
        """Called under the service lock, including between worker launches."""
        from core.hitl_run_control import hitl_run_stop_requested

        if not self._slurm_owner or invocation != self._slurm_owner:
            raise HitlValidationError("This Slurm worker has expired.")
        if self._slurm.closed or hitl_run_stop_requested():
            raise HitlValidationError("Slurm execution has stopped.")

    def slurm_command(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        from core.hitl_runtime_state import UNRESOLVED_WORKER_COMMAND_STATUSES
        from core.native_slurm import SlurmError

        if not self._worker_request_lock.acquire(blocking=False):
            raise HitlActiveWorkerRequestError(self._pending_worker_command())
        try:
            self._require_worker_command("hitl-slurm")
            if not self._slurm or not isinstance(payload, dict):
                raise HitlValidationError("Invalid Slurm request.")
            pending = self._pending_worker_command() or {}
            stage = self._tool_context.get("hitl_stage")
            if (stage not in {"execution", "review"}
                    or pending.get("status") in UNRESOLVED_WORKER_COMMAND_STATUSES
                    or self._terminal_phase_finish_response()):
                raise HitlValidationError("No active Slurm execution phase.")
            with self._slurm.lock:
                self._validate_slurm_invocation(payload.get("owner"))
                provenance = self._tool_context.get("provenance") or {}
                metadata = {
                    "actor": self._tool_context.get("actor"),
                    "hitl_stage": stage,
                    "invocation": self._slurm_invocation,
                    **{k: provenance[k] for k in (
                        "parent_node_id", "attempt_id", "proposal_idea_id",
                        "iteration", "additional_agent_ordinal",
                    ) if k in provenance},
                }
                return self._slurm.worker_command(self.pipeline_stage, payload, metadata=metadata)
        except (KeyError, TypeError, ValueError, SlurmError) as exc:
            raise HitlValidationError(str(exc)) from exc
        finally:
            self._worker_request_lock.release()

    def finish_tool_phase(
        self, payload: Dict[str, Any], *, invocation: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not self._worker_request_lock.acquire(blocking=False):
            raise HitlActiveWorkerRequestError(self._pending_worker_command())
        try:
            # This boundary precedes fingerprinting and asynchronous scoring.
            if self._slurm:
                from core.native_slurm import SlurmError

                try:
                    with self._slurm.lock:
                        self._validate_slurm_invocation(invocation)
                        active = self._slurm.refresh("experiment", phase_finish=True)
                        feedback = self._slurm.describe_jobs(active)
                except SlurmError as exc:
                    raise HitlValidationError(str(exc)) from exc
                if active:
                    raise HitlValidationError(
                        f"Slurm jobs still pending: {feedback}. Use hitl-slurm status, wait or cancel before finishing."
                    )
            return self._finish_tool_phase_locked(payload)
        finally:
            self._worker_request_lock.release()

    def _terminal_phase_finish_response(self) -> Optional[Dict[str, Any]]:
        """Replay the terminal result for this runtime-owned worker invocation."""
        if (
            isinstance(self._phase_finish_result, dict)
            and bool(self._phase_finish_result.get("final"))
            and isinstance(self._phase_finish_response, dict)
            and bool(self._phase_finish_response.get("final"))
        ):
            return dict(self._phase_finish_response)

        pending = self._pending_worker_command()
        if (
            not isinstance(pending, dict)
            or pending.get("kind") != "phase_finish"
            or pending.get("status") != "resolved"
            or pending.get("pipeline_stage") != self.pipeline_stage
        ):
            return None
        response = pending.get("response")
        if not isinstance(response, dict) or not bool(response.get("final")):
            return None
        pending_provenance = pending.get("provenance")
        current_provenance = self._tool_context.get("provenance")
        if (
            not isinstance(pending_provenance, dict)
            or not isinstance(current_provenance, dict)
            or pending_provenance != current_provenance
        ):
            return None
        return dict(response)

    def _phase_finish_response_for_retry(
        self,
        request_key: str,
        *,
        hitl_stage: str,
        plan_fingerprint: str,
        workspace_fingerprint: str,
        summary: str,
        related_artifacts: List[Dict[str, str]],
    ) -> Optional[Dict[str, Any]]:
        if (
            self._phase_finish_request_key == request_key
            and self._phase_finish_response is not None
        ):
            return dict(self._phase_finish_response)
        # A terminal response advances the live tool context to ``complete``
        # (or ``scoring``).  An exact retry after the command response was
        # lost must receive that terminal result, not initiate a fictional
        # review of the terminal state.  Non-terminal feedback remains bound
        # to the plan fingerprint below so a worker revision starts a new
        # review as intended.
        previous = self._phase_finish_result
        if (
            self._phase_finish_response is not None
            and isinstance(previous, dict)
            and bool(previous.get("final"))
            and hitl_stage in {"complete", "scoring"}
            and previous.get("plan_fingerprint") == plan_fingerprint
            and previous.get("workspace_fingerprint") == workspace_fingerprint
            and previous.get("summary") == summary
            and previous.get("related_artifacts") == related_artifacts
        ):
            return dict(self._phase_finish_response)
        # A prior response may have advanced the runtime stage (for example,
        # plan approval enters execution). The worker's exact retry must still
        # receive that prior response rather than start another review.
        if (
            self._phase_finish_response is not None
            and isinstance(previous, dict)
            and previous.get("hitl_stage") == hitl_stage
            and previous.get("plan_fingerprint") == plan_fingerprint
            and previous.get("workspace_fingerprint") == workspace_fingerprint
            and previous.get("summary") == summary
            and previous.get("related_artifacts") == related_artifacts
        ):
            return dict(self._phase_finish_response)
        return None

    def _remember_phase_finish_response(
        self,
        request_key: str,
        response: Dict[str, Any],
    ) -> Dict[str, Any]:
        self._phase_finish_request_key = request_key
        self._phase_finish_response = dict(response)
        prompt_block = str(response.get("prompt_block", "")).strip()
        if prompt_block:
            self._update_worker_continuation(
                prompt_block=prompt_block,
                hitl_stage=str(response.get("next_phase", "")).strip() or None,
                status="running",
            )
        return response

    def _pending_worker_command(self) -> Optional[Dict[str, Any]]:
        from core.hitl_runtime_state import HitlRuntimeState

        return HitlRuntimeState(self.work_dir).pending_worker_command()

    def _workspace_guard_scope(self) -> Dict[str, Any]:
        from core.hitl_runtime_state import HitlRuntimeState

        return HitlRuntimeState(self.work_dir).workspace_guard_scope()

    def _cancelled_worker_command_result(
        self,
        result: Dict[str, Any],
        *,
        phase: str,
        worker_name: str,
    ) -> Optional[Dict[str, Any]]:
        """Turn a cancelled manager request into a non-replaceable worker failure."""
        pending = self._pending_worker_command()
        if not isinstance(pending, dict) or pending.get("status") != "cancelled":
            return None
        self._clear_worker_continuation()
        reason = str(pending.get("cancellation_reason", "")).strip()
        manager_backend_failure = (
            str(pending.get("cancellation_kind", "")).strip() == "manager_backend_failure"
            or "bounded retry budget" in reason
        )
        return {
            **result,
            "success": False,
            "approved": False,
            "replacement": False,
            "hitl": True,
            "phase": phase,
            "hitl_terminal_failure": manager_backend_failure,
            "manager_backend_failure": manager_backend_failure,
            "error": reason
            or (
                f"{worker_name} cannot continue because runtime cancelled its held "
                "HITL manager request."
            ),
        }

    @staticmethod
    def _validate_runtime_scoring_failure(data: Dict[str, Any]) -> Dict[str, Any]:
        if str(data.get("status", "")).strip() != "feedback":
            raise HitlValidationError("A runtime scoring failure requires status='feedback'.")
        return {
            "status": "feedback",
            "context": _require_text(
                data.get("context"),
                "context",
                "Runtime scoring failure",
            ),
            "manager_feedback": _require_text(
                data.get("manager_feedback"),
                "manager_feedback",
                "Runtime scoring failure",
            ),
        }

    def _run_protected_scoring_handler(
        self,
        handler: Callable[[Dict[str, Any]], None],
        approval: Dict[str, Any],
        *,
        finalize_failure: Callable[[Dict[str, Any]], Dict[str, Any]],
    ) -> None:
        """Run one scoring handoff without stranding its held worker request."""
        try:
            handler(approval)
        except Exception as exc:
            if self._slurm:
                from core.hitl_run_control import hitl_run_stop_requested

                if hitl_run_stop_requested():
                    # The blocked worker and manager observe the same stop signal.
                    return
            pending = self._pending_worker_command()
            if isinstance(pending, dict) and pending.get("status") == "cancelled":
                return
            try:
                def finalize_repair(review: Dict[str, Any]) -> Dict[str, Any]:
                    cleanup = self._tool_context.get("scoring_repair_cleanup")
                    if callable(cleanup):
                        cleanup()
                    return finalize_failure(review)

                self.manager.resume_worker_request(
                    prompt=_load_hitl_template(
                        "manager_runtime_scoring_failure.txt",
                        error=str(exc),
                    ),
                    validate=self._validate_runtime_scoring_failure,
                    finalize=finalize_repair,
                    manager_review_kind="scoring_failure",
                )
            except Exception:
                pending = self._pending_worker_command()
                if isinstance(pending, dict) and pending.get("status") == "cancelled":
                    return
                raise

    def _start_protected_scoring_handler(
        self,
        handler: Callable[[Dict[str, Any]], None],
        approval: Dict[str, Any],
        *,
        finalize_failure: Callable[[Dict[str, Any]], Dict[str, Any]],
        name: str,
    ) -> None:
        """Start and retain one scorer thread until its runtime writes are done."""

        def run() -> None:
            try:
                self._run_protected_scoring_handler(
                    handler,
                    approval,
                    finalize_failure=finalize_failure,
                )
            finally:
                with self._scoring_threads_lock:
                    self._scoring_threads.discard(threading.current_thread())

        thread = threading.Thread(target=run, daemon=True, name=name)
        with self._scoring_threads_lock:
            self._scoring_threads.add(thread)
        try:
            thread.start()
        except Exception:
            with self._scoring_threads_lock:
                self._scoring_threads.discard(thread)
            raise

    def _finalize_resumed_scoring_failure(
        self,
        review: Dict[str, Any],
        *,
        pending: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Rebuild the normal repair response when the original finish stack is gone."""
        hitl_stage = _require_text(
            pending.get("hitl_stage"),
            "hitl_stage",
            "Resumed runtime scoring failure",
        )
        if hitl_stage not in {"execution", "review"}:
            raise HitlValidationError(
                f"Runtime scoring failure cannot resume from HITL stage {hitl_stage!r}."
            )
        summary = _require_text(
            pending.get("finish_summary"),
            "finish_summary",
            "Resumed runtime scoring failure",
        )
        related_artifacts = _as_related_artifacts(pending.get("related_artifacts"))
        feedback = _require_text(
            review.get("manager_feedback"),
            "manager_feedback",
            "Resumed runtime scoring failure",
        )
        record = self.log.append(
            self._finish_review_record(
                hitl_stage="review",
                summary=summary,
                related_artifacts=related_artifacts,
                review=review,
                decision="O2",
                raised=True,
                manager_feedback=feedback,
            ),
            idempotent=True,
        )
        return self.scoring_repair_response(
            context=_require_text(
                review.get("context"),
                "context",
                "Resumed runtime scoring failure",
            ),
            manager_feedback=feedback,
            record=record,
        )

    def _resume_pending_scoring_handler(
        self,
        *,
        request_key: str,
        pending: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Reconnect one held command to its persisted scoring lifecycle."""
        handler = self._tool_context.get("scoring_handler")
        if not callable(handler):
            raise HitlValidationError(
                "Runtime resumed a scoring handoff without its scoring handler. "
                "Keep the workspace unchanged and retry after the HITL controller restarts recovery."
            )
        record = self._complete_pending_scoring_approval(
            request_key=request_key,
            pending=pending,
        )
        approval = {
            "status": "approved_for_scoring",
            "context": str(pending.get("scoring_context", "")).strip(),
            "scoring_review_idea_id": str(record["idea_id"]),
        }
        if request_key not in self._started_scoring_requests:
            self._started_scoring_requests.add(request_key)

            def finalize_failure(review: Dict[str, Any]) -> Dict[str, Any]:
                return self._finalize_resumed_scoring_failure(
                    review,
                    pending=pending,
                )

            self._start_protected_scoring_handler(
                handler,
                approval,
                finalize_failure=finalize_failure,
                name="neurico-hitl-resumed-scoring",
            )
        return self.manager.wait_for_worker_request(request_key)

    def resume_pending_worker_command(self, *, invocation: Optional[str] = None) -> Dict[str, Any]:
        """Reconnect a replacement worker to the one runtime-held command.

        The worker provides no workflow data here. Runtime reuses the validated
        request it persisted before the earlier worker process disappeared.
        """
        from core.hitl_runtime_state import HitlRuntimeState

        if self._slurm and self._tool_context.get("hitl_stage") in {"plan", "execution", "review"}:
            with self._slurm.lock:
                self._validate_slurm_invocation(invocation)
        pending = HitlRuntimeState(self.work_dir).pending_worker_command()
        if not isinstance(pending, dict):
            raise HitlValidationError(
                "HITL_ERROR no_pending_worker_request\n"
                "There is no unresolved runtime worker request to resume. Continue with the current phase instructions."
            )
        request_key = str(pending.get("request_key", "")).strip()
        if not request_key:
            raise HitlValidationError("Pending HITL worker request has no request key.")
        kind = str(pending.get("kind", "")).strip()
        if pending.get("status") == "resolved":
            response = pending.get("response")
            if not isinstance(response, dict):
                raise HitlValidationError("Resolved HITL worker request has no runtime response.")
            if kind == "raised_idea":
                raised_idea = pending.get("raised_idea")
                if not isinstance(raised_idea, dict):
                    raise HitlValidationError(
                        "Resolved raised idea request has no worker payload."
                    )
                return self._resume_prepared_raised_payload(raised_idea)
            if (
                kind == "phase_finish"
                and str(response.get("status", "")).strip() == "feedback"
                and not str(response.get("feedback", "")).strip()
            ):
                return self._normalize_phase_finish_feedback(
                    request_key=request_key,
                    hitl_stage=_require_text(
                        pending.get("hitl_stage"),
                        "hitl_stage",
                        "Resolved HITL phase-finish request",
                    ),
                    plan_fingerprint=str(pending.get("plan_fingerprint", "")).strip(),
                    workspace_fingerprint=str(
                        pending.get("workspace_fingerprint", "")
                    ).strip(),
                    summary=str(pending.get("finish_summary", "")).strip(),
                    related_artifacts=_as_related_artifacts(
                        pending.get("related_artifacts")
                    ),
                    review=response,
                    record=response.get("record"),
                )
            return dict(response)
        if kind == "phase_finish":
            from core.hitl_runtime_state import MANAGER_REVIEW_FINALIZERS

            manager_review_kind = str(pending.get("manager_review_kind", "")).strip()
            if manager_review_kind and manager_review_kind not in MANAGER_REVIEW_FINALIZERS:
                raise HitlValidationError(
                    f"Pending HITL worker request has an unsupported manager review kind: "
                    f"{manager_review_kind}."
                )
            if manager_review_kind:
                expected_finalizer = MANAGER_REVIEW_FINALIZERS[manager_review_kind]
                manager_finalizer = str(pending.get("manager_finalizer", "")).strip()
                if manager_finalizer != expected_finalizer:
                    raise HitlValidationError(
                        f"Pending {manager_review_kind} review requires {expected_finalizer}, "
                        f"not {manager_finalizer or '<missing>'}."
                    )
            if pending.get("status") in {"scoring_approval_pending", "scoring"} or (
                pending.get("status") == "pending" and manager_review_kind
            ):
                return self._resume_pending_scoring_handler(
                    request_key=request_key,
                    pending=pending,
                )
            return self.finish_tool_phase(
                {
                    "summary": pending.get("finish_summary", ""),
                    "related_artifacts": pending.get("related_artifacts", []),
                },
                invocation=invocation,
            )
        if kind == "raised_idea":
            raised_idea = pending.get("raised_idea")
            if not isinstance(raised_idea, dict):
                raise HitlValidationError("Pending raised idea request has no worker payload.")
            return self._resume_prepared_raised_payload(raised_idea)
        if kind == "proposal":
            proposal_payload = pending.get("proposal_payload")
            if not isinstance(proposal_payload, dict):
                raise HitlValidationError(
                    "Pending proposal request has no submitted proposal payload."
                )
            return self.submit_proposal_payload(proposal_payload)
        raise HitlValidationError(
            f"Unsupported pending HITL worker request kind: {kind or '<missing>'}."
        )

    def _complete_pending_scoring_approval(
        self,
        *,
        request_key: str,
        pending: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Commit a persisted scoring approval into the idea log exactly once."""
        review = pending.get("scoring_review")
        if not isinstance(review, dict):
            existing_id = str(pending.get("scoring_review_idea_id", "")).strip()
            if existing_id:
                record = next(
                    (
                        candidate
                        for candidate in reversed(self.log.records())
                        if candidate.get("idea_id") == existing_id
                    ),
                    None,
                )
                if isinstance(record, dict):
                    return record
            raise HitlValidationError(
                "Runtime cannot resume scoring because its persisted manager approval is incomplete. "
                "Keep the workspace unchanged and retry after HITL recovery."
            )
        hitl_stage = _require_text(
            pending.get("hitl_stage"), "hitl_stage", "Persisted scoring approval"
        )
        summary = _require_text(
            pending.get("finish_summary"), "finish_summary", "Persisted scoring approval"
        )
        related_artifacts = _as_related_artifacts(pending.get("related_artifacts"))
        record = self.log.append(
            self._finish_review_record(
                hitl_stage=hitl_stage,
                summary=summary,
                related_artifacts=related_artifacts,
                review=review,
                decision="O1",
                raised=False,
                manager_feedback="",
            ),
            idempotent=True,
        )
        from core.hitl_runtime_state import HitlRuntimeState

        HitlRuntimeState(self.work_dir).complete_scoring_handoff(
            request_key,
            scoring_review_idea_id=str(record["idea_id"]),
        )
        return record

    def _finish_tool_phase_locked(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._tool_lock:
            self._require_active_planning_discussion_final_owner_mutation()
            pending = self._pending_worker_command()
            if (
                isinstance(pending, dict)
                and pending.get("kind") == "phase_finish"
                and pending.get("status") == "cancelled"
            ):
                from core.hitl_runtime_state import HitlRuntimeStateError

                reason = str(pending.get("cancellation_reason", "")).strip()
                raise HitlRuntimeStateError(
                    "Runtime cancelled the held worker command while rolling back its failed attempt."
                    + (f" {reason}" if reason else "")
                )
            terminal_response = self._terminal_phase_finish_response()
            if terminal_response is not None:
                return terminal_response
            summary = _require_text(payload.get("summary"), "summary", "HITL phase finish")
            related_artifacts = _as_related_artifacts(payload.get("related_artifacts"))
            hitl_stage = str(self._tool_context.get("hitl_stage", self.current_hitl_stage))
            plan_fingerprint = self._current_plan_fingerprint()
            from core.hitl_workspace_guard import HitlWorkspaceWriteGuard

            workspace_fingerprint_scope = self._workspace_guard_scope()
            workspace_fingerprint = HitlWorkspaceWriteGuard.public_fingerprint(
                self.work_dir,
                scope=workspace_fingerprint_scope,
            )
            request_key = self._phase_finish_request_key_for(
                hitl_stage=hitl_stage,
                plan_fingerprint=plan_fingerprint,
                workspace_fingerprint=workspace_fingerprint,
                summary=summary,
                related_artifacts=related_artifacts,
            )
            prior_response = self._phase_finish_response_for_retry(
                request_key,
                hitl_stage=hitl_stage,
                plan_fingerprint=plan_fingerprint,
                workspace_fingerprint=workspace_fingerprint,
                summary=summary,
                related_artifacts=related_artifacts,
            )
            if prior_response is not None:
                return prior_response
            validator = (
                self._tool_context.get("plan_finish_validator")
                if hitl_stage == "plan"
                else self._tool_context.get("phase_finish_validator")
            )
            if callable(validator):
                validation = validator()
                if not bool(validation.get("valid")):
                    issues = validation.get("issues", [])
                    if not isinstance(issues, list):
                        issues = [str(issues)]
                    issue_text = "\n".join(
                        f"- {str(issue)}" for issue in issues if str(issue).strip()
                    )
                    next_stage = "plan" if hitl_stage == "plan" else "review"
                    provided_feedback = str(validation.get("worker_feedback", "")).strip()
                    feedback = provided_feedback or (
                        "Runtime validation found work outside the allowed HITL boundary. "
                        "Correct only these issues, preserve completed permitted work, then call "
                        "hitl-finish-phase again:\n"
                        + (issue_text or "- Recheck the active HITL workspace boundary.")
                    )
                    feedback_context = str(
                        validation.get(
                            "worker_feedback_context",
                            "Runtime validation rejected the phase boundary before manager review.",
                        )
                    ).strip()
                    feedback_instruction = str(
                        validation.get(
                            "worker_instruction",
                            "Correct the listed runtime validation issues in this same worker "
                            "session, then call hitl-finish-phase again.",
                        )
                    ).strip()
                    if bool(validation.get("restart_stage")):
                        response = {
                            "status": "restart_stage",
                            "feedback": feedback,
                            "next_phase": "complete",
                            "instruction": (
                                "Runtime rejected this worker invocation and will restore the "
                                "clean stage boundary. Stop this worker session now."
                            ),
                            "prompt_block": "",
                            "final": True,
                        }
                        self._phase_finish_result = {
                            "called": True,
                            "status": "restart_stage",
                            "hitl_stage": hitl_stage,
                            "plan_fingerprint": plan_fingerprint,
                            "workspace_fingerprint": workspace_fingerprint,
                            "summary": summary,
                            "related_artifacts": related_artifacts,
                            "manager_feedback": feedback,
                            "context": feedback_context,
                            "next_phase": "complete",
                            "final": True,
                        }
                        return self._remember_phase_finish_response(request_key, response)
                    self._tool_context["hitl_stage"] = next_stage
                    self.current_hitl_stage = next_stage
                    self._phase_finish_result = {
                        "called": True,
                        "status": "feedback",
                        "hitl_stage": next_stage,
                        "plan_fingerprint": plan_fingerprint,
                        "workspace_fingerprint": workspace_fingerprint,
                        "summary": summary,
                        "related_artifacts": related_artifacts,
                        "manager_feedback": feedback,
                        "context": feedback_context,
                        "next_phase": next_stage,
                        "final": False,
                    }
                    prompt_block = self.compose_worker_prompt(
                        hitl_stage=next_stage,
                        phase_prompt=(
                            self.plan_revision_prompt_block(feedback)
                            if next_stage == "plan"
                            else self.review_prompt_block(feedback)
                        ),
                    )
                    return self._remember_phase_finish_response(
                        request_key,
                        {
                            "status": "feedback",
                            "feedback": feedback,
                            "next_phase": next_stage,
                            "instruction": feedback_instruction,
                            "prompt_block": prompt_block,
                        },
                    )
            if hitl_stage == "plan" and not self._latest_worker_plan_idea_id():
                raise HitlValidationError(
                    "HITL_ERROR plan_requires_c_level_idea\n"
                    "Before requesting plan review, report at least one material C-level plan "
                    "evidence or decision with `hitl-report-idea`.\n"
                    "Use `hitl-view-ideas` if prior ideas inform it, then retry hitl-finish-phase."
                )
            finalized: Dict[str, Dict[str, Any]] = {}

            def persist_phase_review(review: Dict[str, Any]) -> Dict[str, Any]:
                status = str(review.get("status", "")).strip()
                human_resolved_plan = bool(
                    hitl_stage == "plan"
                    and self._tool_context.get("requires_human_approval")
                    and str(review.get("human_feedback", "")).strip()
                )
                if status == "feedback" and human_resolved_plan:
                    finalized["record"] = self._finish_human_plan_admission_from_review(review)[
                        "record"
                    ]
                elif status == "feedback":
                    feedback = _require_text(
                        review.get("manager_feedback"),
                        "manager_feedback",
                        "Manager phase finish review with status='feedback'",
                    )
                    next_stage = "review" if hitl_stage == "execution" else hitl_stage
                    finalized["record"] = self.log.append(
                        self._finish_review_record(
                            hitl_stage=next_stage,
                            summary=summary,
                            related_artifacts=related_artifacts,
                            review=review,
                            decision="O2",
                            raised=True,
                            manager_feedback=feedback,
                        ),
                        idempotent=True,
                    )
                elif (
                    status == "approved"
                    and hitl_stage == "plan"
                    and self._tool_context.get("requires_human_approval")
                ):
                    finalized["record"] = self._finish_human_plan_admission_from_review(review)[
                        "record"
                    ]
                elif status == "approved":
                    finalized["record"] = self.log.append(
                        self._finish_review_record(
                            hitl_stage=hitl_stage,
                            summary=summary,
                            related_artifacts=related_artifacts,
                            review=review,
                            decision="O1",
                            raised=False,
                            manager_feedback="",
                        ),
                        idempotent=True,
                    )
                else:
                    raise HitlValidationError(
                        "Manager phase finish review must return status 'approved' or 'feedback'."
                    )
                if (
                    status == "feedback"
                    and hitl_stage == "plan"
                    and bool(
                        self._tool_context.get("planning_discussion_final_owner")
                    )
                ):
                    return {**review, "record": dict(finalized["record"])}
                return review

            def persist_scoring_approval(review: Dict[str, Any]) -> Dict[str, Any]:
                handler = self._tool_context.get("scoring_handler")
                if not callable(handler):
                    raise HitlValidationError(
                        "AutoResearch HITL scoring approval has no runtime scoring handler. "
                        "Preserve this review and retry approve_for_scoring after runtime recovers it."
                    )
                from core.hitl_runtime_state import HitlRuntimeState

                state = HitlRuntimeState(self.work_dir)
                pending = state.pending_worker_command()
                if not isinstance(pending, dict) or not str(pending.get("request_key", "")).strip():
                    raise HitlValidationError(
                        "AutoResearch scoring approval has no held phase-finish request. "
                        "Keep the workspace unchanged and retry approval after runtime recovery."
                    )
                request_key = str(pending["request_key"])
                if pending.get("status") != "scoring_approval_pending":
                    raise HitlValidationError(
                        "AutoResearch scoring approval is missing its persisted handoff state. "
                        "Keep the workspace unchanged and retry approval."
                    )
                record = self._complete_pending_scoring_approval(
                    request_key=request_key,
                    pending=pending,
                )
                finalized["record"] = record
                payload = {**review, "scoring_review_idea_id": record["idea_id"]}

                self._start_protected_scoring_handler(
                    handler,
                    payload,
                    finalize_failure=persist_phase_review,
                    name="neurico-hitl-scoring",
                )
                self._started_scoring_requests.add(request_key)
                return payload

            review = self.manager.review_phase_finish(
                pipeline_stage=self.pipeline_stage,
                hitl_stage=hitl_stage,
                plan_text=self._read_optional(self.paths.plan_path),
                plan_fingerprint=plan_fingerprint,
                workspace_fingerprint=workspace_fingerprint,
                workspace_fingerprint_scope=workspace_fingerprint_scope,
                finish_summary=summary,
                related_artifacts=related_artifacts,
                request_key=request_key,
                requires_human_approval=bool(self._tool_context.get("requires_human_approval")),
                allow_scoring_approval=bool(self._tool_context.get("allow_scoring_approval"))
                and hitl_stage in {"execution", "review"},
                scoring_enabled=bool(self._tool_context.get("allow_scoring_approval")),
                scoring_handoff_context=dict(self._tool_context.get("provenance") or {}),
                verifier_report=self._durable_conformance_report(request_key, hitl_stage),
                baseline_construction=bool(
                    self._tool_context.get("baseline_construction")
                ),
                baseline_candidate_manifest=dict(
                    self._tool_context.get("baseline_candidate_manifest") or {}
                ),
                on_finalize=persist_phase_review,
                on_scoring_approval=persist_scoring_approval,
                hitl_mode=self.hitl_mode,
            )
            if (
                self._phase_finish_request_key == request_key
                and isinstance(self._phase_finish_response, dict)
            ):
                return dict(self._phase_finish_response)
            status = str(review.get("status", "")).strip()
            if status == "feedback":
                logged = finalized.get("record")
                if not logged:
                    raise RuntimeError("Manager feedback was finalized without an audit record.")
                return self._normalize_phase_finish_feedback(
                    request_key=request_key,
                    hitl_stage=hitl_stage,
                    plan_fingerprint=plan_fingerprint,
                    workspace_fingerprint=workspace_fingerprint,
                    summary=summary,
                    related_artifacts=related_artifacts,
                    review=review,
                    record=logged,
                )

            if status != "approved":
                raise HitlValidationError(
                    "Manager phase finish review must return status 'approved' or 'feedback'."
                )

            if hitl_stage == "plan" and self._tool_context.get("requires_human_approval"):
                logged = finalized.get("record")
                if not logged:
                    raise RuntimeError("Human plan approval was finalized without an audit record.")
            else:
                logged = finalized.get("record")
                if not logged:
                    raise RuntimeError("Manager approval was finalized without an audit record.")

            next_phase = "complete"
            final = True
            instruction = "Reviewer approved this stage. Stop this worker session now."
            prompt_block = ""
            if hitl_stage == "plan":
                from core.hitl_runtime_state import HitlRuntimeState

                HitlRuntimeState(self.work_dir).mark_plan_approved(
                    pipeline_stage=self.pipeline_stage,
                    plan_fingerprint=plan_fingerprint,
                    approval_level=(
                        "A"
                        if bool(self._tool_context.get("requires_human_approval"))
                        else "B"
                    ),
                )
                next_phase = "execution"
                final = False
                instruction = (
                    "Plan approved. Do not stop. Continue into execution in this "
                    "same worker session using the execution instructions below."
                )
                prompt_block = self.compose_worker_prompt(
                    hitl_stage="execution",
                    phase_prompt=self.execution_prompt_block(mode="execute"),
                )
                self.transition_worker_stage("execution", prompt_block=prompt_block)
            else:
                self._tool_context["hitl_stage"] = "complete"
                self.current_hitl_stage = "complete"

            self._phase_finish_result = {
                "called": True,
                "status": "approved",
                "hitl_stage": hitl_stage,
                "plan_fingerprint": plan_fingerprint,
                "workspace_fingerprint": workspace_fingerprint,
                "workspace_fingerprint_scope": workspace_fingerprint_scope,
                "summary": summary,
                "related_artifacts": related_artifacts,
                "manager_feedback": "",
                "context": str(review.get("context", "")),
                "record": logged,
                "next_phase": next_phase,
                "final": final,
                **(
                    {"scored_candidate": dict(self._tool_context["scored_candidate"])}
                    if isinstance(self._tool_context.get("scored_candidate"), dict)
                    else {}
                ),
                **(
                    {"scorer_result": dict(self._tool_context["scorer_result"])}
                    if isinstance(self._tool_context.get("scorer_result"), dict)
                    else {}
                ),
            }
            response = {
                "status": "approved",
                "feedback": "",
                "next_phase": next_phase,
                "instruction": instruction,
                "prompt_block": prompt_block,
                "final": final,
                "record": logged,
            }
            if isinstance(self._tool_context.get("scored_candidate"), dict):
                response["scored_candidate"] = dict(self._tool_context["scored_candidate"])
            if isinstance(self._tool_context.get("scorer_result"), dict):
                response["scorer_result"] = dict(self._tool_context["scorer_result"])
            return self._remember_phase_finish_response(request_key, response)

    def phase_finish_result(self) -> Optional[Dict[str, Any]]:
        return dict(self._phase_finish_result) if self._phase_finish_result else None

    def finish_was_approved(self) -> bool:
        return bool(
            self._phase_finish_result and self._phase_finish_result.get("status") == "approved"
        )

    def handle_worker_exit_after_finish(
        self,
        result: Dict[str, Any],
        *,
        phase: str,
        worker_name: str,
    ) -> Dict[str, Any]:
        """Interpret a provider return and request one runtime-owned replacement.

        The normal protocol remains one worker session. This recovery path only
        activates after that external session exits unexpectedly. It preserves the
        live tool-server and request state and gives a continuation worker the runtime
        prompt that the lost worker should have continued from.
        """
        self._require_default_worker_state("worker exit continuation state")
        self._join_live_worker_request_handler()
        if bool(self._tool_context.get("planning_discussion_final_owner")):
            task_context = self._planning_discussion_final_owner_state_context()
            if task_context["session"].get("phase") == "reopen_pending":
                reconciled = self.reconcile_planning_discussion_reopen()
                return {
                    "status": "reopen_discussion",
                    "approved": False,
                    "replacement": False,
                    "reopen_discussion": True,
                    "reopen_record_id": reconciled["reopen_record_id"],
                    "worker_exit_warning": (
                        f"{worker_name} exited after returning plan feedback to the "
                        "collaborative planning meeting. Runtime retained the accepted handoff."
                        if not result.get("success")
                        else ""
                    ),
                }
        cancelled = self._cancelled_worker_command_result(
            result,
            phase=phase,
            worker_name=worker_name,
        )
        if cancelled is not None:
            return cancelled
        finish = self.phase_finish_result()
        resolved = self.resolved_worker_response()
        if finish and finish.get("status") == "restart_stage":
            self._clear_worker_continuation()
            return {
                "approved": False,
                "restart_stage": True,
                "error": str(finish.get("manager_feedback", "")).strip(),
            }
        if resolved and (
            bool(resolved.get("final"))
            or isinstance(resolved.get("scored_candidate"), dict)
            or isinstance(resolved.get("scorer_result"), dict)
        ):
            self._clear_worker_continuation()
            return {
                "approved": True,
                "worker_exit_warning": (
                    f"{worker_name} exited after runtime finalized the held worker request. "
                    "Runtime retained the finalized state because no worker action remained."
                    if not result.get("success")
                    else ""
                ),
            }
        if finish and finish.get("status") == "approved" and finish.get("final"):
            self._clear_worker_continuation()
            return {
                "approved": True,
                "worker_exit_warning": (
                    (
                        f"{worker_name} exited with a provider error after final HITL approval. "
                        "Runtime retained the already-approved state because no worker action remained."
                    )
                    if not result.get("success")
                    else ""
                ),
            }

        self._record_worker_provider_result(result)

        pending_replacement = self._pending_worker_request_replacement(
            phase=phase,
            worker_name=worker_name,
            result=result,
        )
        if pending_replacement is not None:
            return pending_replacement
        continuation = self.worker_continuation()
        if continuation is not None:
            prompt_block = str(
                (finish or {}).get("prompt_block") or continuation.get("prompt_block", "")
            ).strip()
            if prompt_block:
                prompt_block = self._replacement_prompt_after_worker_exit(
                    prompt_block,
                    result,
                )
                self._update_worker_continuation(
                    prompt_block=prompt_block,
                    hitl_stage=str(
                        (finish or {}).get("next_phase") or continuation.get("hitl_stage", "")
                    ).strip()
                    or None,
                    status="replacement_pending",
                )
                from core.hitl_runtime_state import HitlRuntimeState

                HitlRuntimeState(self.work_dir).mark_worker_replacement()
                return {
                    "approved": False,
                    "replacement": True,
                    "prompt_block": prompt_block,
                    "phase": phase,
                    "worker_exit_warning": (
                        f"{worker_name} exited before a final HITL result. Runtime will "
                        "launch a continuation worker from the preserved HITL state."
                    ),
                }

            error = (
                f"{worker_name} exited before final HITL approval, but runtime has no "
                "continuation prompt to launch safely."
            )
        else:
            if finish and finish.get("status") == "feedback":
                error = (
                    "HITL worker exited after reviewer feedback instead of "
                    "continuing in the same session and calling hitl-finish-phase again."
                )
            elif not result.get("success"):
                error = (
                    f"{worker_name} failed before approved HITL finish. Raised HITL "
                    "ideas must be resolved through hitl-raise-idea inside "
                    "the same worker session."
                )
            else:
                error = (
                    f"{worker_name} exited during {phase} without an approved "
                    "hitl-finish-phase result. HITL phase completion must be "
                    "runtime-mediated through hitl-finish-phase."
                )
        return {**result, "success": False, "hitl": True, "phase": phase, "error": error}

    def _finish_feedback_prompt_block(
        self,
        *,
        hitl_stage: str,
        feedback: str,
        feedback_ref: str = "",
    ) -> str:
        if hitl_stage == "plan":
            phase_prompt = self.plan_revision_prompt_block(feedback)
        else:
            phase_prompt = self.review_prompt_block(feedback)
        prompt = self.compose_worker_prompt(
            hitl_stage=hitl_stage,
            phase_prompt=phase_prompt,
        )
        if (
            hitl_stage == "plan"
            and bool(self._tool_context.get("planning_discussion_final_owner"))
        ):
            composer = self._tool_context.get("planning_discussion_prompt_composer")
            if not callable(composer):
                raise HitlValidationError(
                    "Collaborative plan feedback has no meeting-context composer."
                )
            prompt = str(
                composer(
                    prompt,
                    allow_reopen=True,
                    reopen_source_idea_ids=(feedback_ref,),
                )
            ).strip()
            if not prompt:
                raise HitlValidationError(
                    "Collaborative plan feedback produced an empty continuation."
                )
        return prompt

    def _normalize_phase_finish_feedback(
        self,
        *,
        request_key: str,
        hitl_stage: str,
        plan_fingerprint: str,
        workspace_fingerprint: str,
        summary: str,
        related_artifacts: List[Dict[str, str]],
        review: Dict[str, Any],
        record: Any = None,
    ) -> Dict[str, Any]:
        """Convert a manager phase review into the worker-facing continuation."""
        feedback = _require_text(
            review.get("manager_feedback"),
            "manager_feedback",
            "Manager phase finish review with status='feedback'",
        )
        human_resolved_plan = bool(
            hitl_stage == "plan" and str(review.get("human_feedback", "")).strip()
        )
        next_phase = "plan" if human_resolved_plan else (
            "review" if hitl_stage == "execution" else hitl_stage
        )
        normalized_record = dict(record) if isinstance(record, dict) else None
        feedback_ref = str((normalized_record or {}).get("idea_id", "")).strip()
        if (
            next_phase == "plan"
            and bool(self._tool_context.get("planning_discussion_final_owner"))
            and not feedback_ref
        ):
            raise HitlValidationError(
                "Collaborative plan feedback is missing its finalized feedback idea."
            )
        try:
            prompt_block = self._finish_feedback_prompt_block(
                hitl_stage=next_phase,
                feedback=feedback,
                feedback_ref=feedback_ref,
            )
        except ValueError:
            if not (
                next_phase == "plan"
                and bool(self._tool_context.get("planning_discussion_final_owner"))
            ):
                raise
            message = (
                "Collaborative plan feedback cannot fit the verified worker context "
                "after meeting compaction. Runtime will restore the clean candidate "
                "boundary."
            )
            self._phase_finish_result = {
                "called": True,
                "status": "restart_stage",
                "hitl_stage": next_phase,
                "plan_fingerprint": plan_fingerprint,
                "workspace_fingerprint": workspace_fingerprint,
                "summary": summary,
                "related_artifacts": related_artifacts,
                "manager_feedback": message,
                "context": str(review.get("context", "")),
                "next_phase": "complete",
                "final": True,
                **(
                    {"record": normalized_record}
                    if normalized_record is not None
                    else {}
                ),
            }
            return self._remember_phase_finish_response(
                request_key,
                {
                    "status": "restart_stage",
                    "feedback": message,
                    "next_phase": "complete",
                    "instruction": (
                        "Runtime cannot launch the complete collaborative plan revision. "
                        "Stop this worker session now."
                    ),
                    "prompt_block": "",
                    "final": True,
                    **(
                        {"record": normalized_record}
                        if normalized_record is not None
                        else {}
                    ),
                },
            )
        current_stage = str(
            self._tool_context.get("hitl_stage", self.current_hitl_stage)
        ).strip()
        if next_phase != current_stage:
            self.transition_worker_stage(next_phase, prompt_block=prompt_block)
        else:
            self._update_worker_continuation(
                prompt_block=prompt_block,
                hitl_stage=next_phase,
                status="running",
            )

        self._phase_finish_result = {
            "called": True,
            "status": "feedback",
            "hitl_stage": next_phase,
            "plan_fingerprint": plan_fingerprint,
            "workspace_fingerprint": workspace_fingerprint,
            "summary": summary,
            "related_artifacts": related_artifacts,
            "manager_feedback": feedback,
            "context": str(review.get("context", "")),
            "next_phase": next_phase,
            "final": False,
            **({"record": normalized_record} if normalized_record is not None else {}),
        }
        collaborative_plan_feedback = bool(
            next_phase == "plan"
            and self._tool_context.get("planning_discussion_final_owner")
        )
        instruction = (
            "Before editing the reviewed plan, decide whether this feedback needs "
            "another planning discussion round. If needed, call "
            "hitl-reopen-discussion and stop only when runtime records the handoff. "
            "Otherwise revise the living plan directly and call hitl-finish-phase again."
            if collaborative_plan_feedback
            else (
                "Apply this plan feedback, update the living plan, then "
                "call hitl-finish-phase again."
                if human_resolved_plan
                else (
                    "Apply this feedback in the current phase, update the living "
                    "plan/current artifacts, then call hitl-finish-phase again."
                )
            )
        )
        response = {
            "status": "feedback",
            "feedback": feedback,
            "next_phase": next_phase,
            "instruction": instruction,
            "prompt_block": prompt_block,
            "final": False,
            **({"record": normalized_record} if normalized_record is not None else {}),
        }
        return self._remember_phase_finish_response(request_key, response)

    def _record_from_tool_payload(
        self,
        payload: Dict[str, Any],
        *,
        raised: bool,
    ) -> Dict[str, Any]:
        if not isinstance(payload, dict):
            raise HitlValidationError("HITL tool payload must be a JSON object.")
        idea_type = _require_text(payload.get("idea_type"), "idea_type", "HITL tool idea")
        if idea_type not in {"decision", "evidence"}:
            raise HitlValidationError(f"Invalid HITL tool idea_type: {idea_type}")
        hitl_stage = str(self._tool_context.get("hitl_stage", self.current_hitl_stage))
        actor = str(self._tool_context.get("actor", self.pipeline_stage))
        idea_category = _validate_idea_category(
            idea_type,
            payload.get("idea_category"),
        )
        if idea_type == "evidence" and idea_category in RANKED_RESULT_EVIDENCE_CATEGORIES:
            raise HitlValidationError(
                "HITL_ERROR reserved_idea_category\n"
                "Proposal verification and review results must be finalized through their "
                "role-specific finish command."
            )
        record: Dict[str, Any] = {
            "pipeline_stage": self.pipeline_stage,
            "hitl_stage": hitl_stage,
            "idea_type": idea_type,
            "idea_category": idea_category,
            "level": "C",
            "actor": actor,
            "premises": _with_runtime_premises(
                _normalize_premises(payload.get("premises")),
                self._tool_context.get("provenance"),
            ),
            "context": _require_text(payload.get("context"), "context", "HITL tool idea"),
            "related_artifacts": _as_related_artifacts(payload.get("related_artifacts")),
            "raised": raised,
        }
        scope_metadata = _decision_scope_metadata(payload, idea_type=record["idea_type"])
        links = scope_metadata.get("depends_on_decisions", [])
        if links:
            self.validate_visible_idea_premises(links)
            _validate_decision_dependencies(links, self.log.records())
        record.update(scope_metadata)
        _apply_runtime_provenance(record, self._tool_context.get("provenance"))
        if idea_type == "decision":
            record["decision_needed"] = _require_text(
                payload.get("decision_needed"),
                "decision_needed",
                "HITL decision idea",
            )
            record["options"] = payload.get("options")
            if raised:
                _validate_substantive_options(
                    record.get("options"),
                    error_prefix="Raised HITL decision idea",
                )
            else:
                _validate_substantive_options(
                    record.get("options"),
                    error_prefix="C-level HITL decision idea",
                )
                record["decision"] = _require_text(
                    payload.get("decision"),
                    "decision",
                    "C-level HITL decision idea",
                )
        else:
            record["evidence"] = _require_text(
                payload.get("evidence"),
                "evidence",
                "HITL evidence idea",
            )
        return record

    def _record_from_proposal_tool_payload(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(payload, dict):
            raise HitlValidationError("HITL proposal tool payload must be a JSON object.")
        hitl_stage = str(self._tool_context.get("hitl_stage", self.current_hitl_stage))
        actor = str(self._tool_context.get("actor", self.pipeline_stage))
        if self.pipeline_stage != "experiment_runner" or hitl_stage != "proposal":
            raise HitlValidationError(
                "HITL_ERROR proposal_wrong_context\n"
                "`hitl-submit-proposal` can only be used during experiment_runner proposal generation.\n"
                "Continue with the command appropriate for the current HITL phase."
            )
        proposal_type = _require_text(
            payload.get("proposal_type"),
            "proposal_type",
            "HITL proposal idea",
        )
        if proposal_type not in PROPOSAL_KINDS:
            raise HitlValidationError(
                "HITL_ERROR invalid_proposal_type\n"
                "Proposal type must be exactly `exploitation` or `exploration`.\n"
                "Rerun `hitl-submit-proposal` with `--proposal-type exploitation` or `--proposal-type exploration`."
            )
        record: Dict[str, Any] = {
            "pipeline_stage": self.pipeline_stage,
            "hitl_stage": hitl_stage,
            "idea_type": "proposal",
            "proposal_type": proposal_type,
            "level": "C",
            "actor": actor,
            "premises": _normalize_premises(payload.get("premises")),
            "context": "AutoResearch proposer submitted the next experiment proposal.",
            "related_artifacts": [],
            "proposal": _require_text(payload.get("proposal"), "proposal", "HITL proposal idea"),
            "raised": False,
        }
        scope_metadata = _decision_scope_metadata(payload, idea_type=record["idea_type"])
        links = scope_metadata.get("depends_on_decisions", [])
        if links:
            self.validate_visible_idea_premises(links)
            _validate_decision_dependencies(links, self.log.records())
        record.update(scope_metadata)
        _apply_runtime_provenance(record, self._tool_context.get("provenance"))
        return record

    def _log_proposal_manager_review(
        self,
        *,
        proposal_record: Dict[str, Any],
        review: Dict[str, Any],
    ) -> Dict[str, Any]:
        options = _normalize_options(
            [
                "Approve proposal as legal.",
                "Reject illegal proposal and request a new proposal.",
            ]
        )
        legal = review["status"] != "rejected_illegal"
        record = {
            "pipeline_stage": self.pipeline_stage,
            "hitl_stage": "proposal",
            "idea_type": "decision",
            "idea_category": "artifact_boundary_choice",
            "level": "B",
            "actor": "manager",
            "premises": [proposal_record["idea_id"]],
            "context": str(
                review.get("context", "Manager reviewed AutoResearch proposal legality.")
            ).strip(),
            "related_artifacts": [],
            "decision_needed": (
                "Is this AutoResearch proposal legal for admission review?"
                if self.hitl_mode is HitlMode.AUTO
                else "Is this AutoResearch proposal legal to show to the human for approval?"
            ),
            "options": options,
            "decision": "O1" if legal else "O2",
            "manager_feedback": "" if legal else str(review["manager_feedback"]).strip(),
            "raised": False,
        }
        _apply_runtime_provenance(record, self._tool_context.get("provenance"))
        return self.log.append(record, idempotent=True)

    def _finalize_proposal_manager_admission(
        self,
        *,
        proposal_record: Dict[str, Any],
        manager_record: Dict[str, Any],
        review: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Record Auto HITL's manager-owned scientific admission decision."""

        status = str(review.get("status", "")).strip()
        if status == "approved":
            approved = True
            manager_feedback = ""
        elif status == "feedback":
            approved = False
            manager_feedback = str(review["manager_feedback"]).strip()
        else:
            raise RuntimeError(
                "Validated Auto HITL proposal admission reached finalization with an "
                f"unexpected status: {status or '<empty>'}."
            )
        record = {
            "pipeline_stage": self.pipeline_stage,
            "hitl_stage": "proposal",
            "idea_type": "decision",
            "idea_category": "method_choice",
            "level": "B",
            "actor": "manager",
            "premises": [proposal_record["idea_id"], manager_record["idea_id"]],
            "context": str(
                review.get("context", "Manager reviewed AutoResearch proposal admission.")
            ).strip(),
            "related_artifacts": [],
            "decision_needed": (
                "Should this AutoResearch proposal be admitted to experiment execution?"
            ),
            "options": _normalize_options(["Approve proposal.", "Request a new proposal."]),
            "decision": "O1" if approved else "O2",
            "manager_feedback": manager_feedback,
            "raised": False,
        }
        _apply_runtime_provenance(record, self._tool_context.get("provenance"))
        admission_record = self.log.append(record, idempotent=True)
        if approved:
            return {
                "status": "approved",
                "instruction": "The proposal is admitted. Stop proposal generation now.",
                "proposal_idea_id": proposal_record["idea_id"],
                "manager_idea_id": manager_record["idea_id"],
                "manager_admission_idea_id": admission_record["idea_id"],
                "proposal": proposal_record["proposal"],
            }
        return {
            "status": "feedback",
            "feedback": manager_feedback,
            "instruction": (
                "This proposal is rejected. Create a new proposal using this feedback, "
                "then submit the new proposal with `hitl-submit-proposal` in this same session."
            ),
            "proposal_idea_id": proposal_record["idea_id"],
            "manager_idea_id": manager_record["idea_id"],
            "manager_admission_idea_id": admission_record["idea_id"],
        }

    def _finalize_proposal_human_admission(
        self,
        *,
        proposal_record: Dict[str, Any],
        manager_record: Dict[str, Any],
        review: Dict[str, Any],
    ) -> Dict[str, Any]:
        options = _normalize_options(["Approve proposal.", "Provide feedback."])
        human_feedback = _require_text(
            review.get("human_feedback"),
            "human_feedback",
            "Human-resolved AutoResearch proposal admission",
        )
        human_decision = _resolve_human_decision(human_feedback, options)
        decision = human_decision["decision"]
        approved = decision == "O1"
        if not approved and _is_feedback_placeholder(human_feedback):
            raise RuntimeError(
                "HITL proposal feedback must contain concrete instructions for the next proposal."
            )
        expected_status = "approved" if approved else "feedback"
        if review.get("status") != expected_status:
            raise HitlValidationError(
                "Manager proposal admission status does not match the human response returned "
                "through ask_human."
            )
        manager_feedback = ""
        if not approved:
            manager_feedback = _require_text(
                review.get("manager_feedback"),
                "manager_feedback",
                "Manager translation of human proposal feedback",
            )
        record = {
            "pipeline_stage": self.pipeline_stage,
            "hitl_stage": "proposal",
            "idea_type": "decision",
            "idea_category": "artifact_boundary_choice",
            "level": "A",
            "actor": "human",
            "premises": [proposal_record["idea_id"], manager_record["idea_id"]],
            "context": str(
                review.get("context", "Human reviewed a legal AutoResearch proposal.")
            ).strip(),
            "related_artifacts": [],
            "decision_needed": "Should this AutoResearch proposal be admitted to experiment execution?",
            "options": options,
            "decision": decision,
            "human_feedback": human_feedback,
            "manager_feedback": manager_feedback,
            "raised": True,
            "manager_escalation_reason": str(review["manager_escalation_reason"]).strip(),
        }
        _apply_runtime_provenance(record, self._tool_context.get("provenance"))
        human_record = self.log.append(record, idempotent=True)
        if approved:
            return {
                "status": "approved",
                "instruction": "The proposal is admitted. Stop proposal generation now.",
                "proposal_idea_id": proposal_record["idea_id"],
                "manager_idea_id": manager_record["idea_id"],
                "human_idea_id": human_record["idea_id"],
                "proposal": proposal_record["proposal"],
            }
        return {
            "status": "feedback",
            "feedback": manager_feedback,
            "human_feedback": human_feedback,
            "instruction": (
                "This proposal is rejected. Create a new proposal using this feedback, "
                "then submit the new proposal with `hitl-submit-proposal` in this same session."
            ),
            "proposal_idea_id": proposal_record["idea_id"],
            "manager_idea_id": manager_record["idea_id"],
            "human_idea_id": human_record["idea_id"],
        }

    def _finish_review_record(
        self,
        *,
        hitl_stage: str,
        summary: str,
        related_artifacts: List[Dict[str, str]],
        review: Dict[str, Any],
        decision: str,
        raised: bool,
        manager_feedback: str,
    ) -> Dict[str, Any]:
        record = {
            "pipeline_stage": self.pipeline_stage,
            "hitl_stage": hitl_stage,
            "level": "B",
            "actor": "manager",
            "idea_type": "decision",
            "idea_category": "artifact_boundary_choice",
            "context": str(
                review.get(
                    "context",
                    f"Manager reviewed a {hitl_stage} finish request.",
                )
            ),
            "premises": [self._manager_phase_premise_id(hitl_stage)],
            "decision_needed": "Is this HITL phase ready to accept?",
            "options": ["Approve phase.", "Return feedback."],
            "decision": decision,
            "manager_feedback": manager_feedback,
            "raised": raised,
            "worker_context": summary,
            "related_artifacts": related_artifacts or self._plan_artifact(),
        }
        _apply_runtime_provenance(record, self._tool_context.get("provenance"))
        return record

    def _finish_human_plan_admission_from_review(self, review: Dict[str, Any]) -> Dict[str, Any]:
        """Log a manager-mediated human plan decision from one finish request."""
        manager_ready_record = {
            "pipeline_stage": self.pipeline_stage,
            "hitl_stage": "plan",
            "level": "B",
            "actor": "manager",
            "idea_type": "decision",
            "idea_category": "artifact_boundary_choice",
            "context": str(review.get("context", "Manager reviewed the plan.")),
            "premises": [self._manager_phase_premise_id("plan")],
            "decision_needed": "Is this HITL plan ready for human approval?",
            "options": [
                "Accept current plan as ready for human approval.",
                "Return feedback before human approval.",
            ],
            "decision": "O1",
            "raised": False,
            "manager_feedback": "",
            "related_artifacts": self._plan_artifact(),
        }
        _apply_runtime_provenance(manager_ready_record, self._tool_context.get("provenance"))
        manager_ready_record = self.log.append(manager_ready_record, idempotent=True)

        plan_options = _normalize_options(["Approve plan.", "Provide feedback."])
        human_feedback = _require_text(
            review.get("human_feedback"),
            "human_feedback",
            "Human-resolved HITL plan finish",
        )
        human_decision = _resolve_human_decision(human_feedback, plan_options)
        decision = human_decision["decision"]
        approved = decision == "O1"
        manager_feedback = (
            ""
            if approved
            else _require_text(
                review.get("manager_feedback"),
                "manager_feedback",
                "Manager translation of human plan feedback",
            )
        )
        record = {
            "pipeline_stage": self.pipeline_stage,
            "hitl_stage": "plan",
            "level": "A",
            "actor": "human",
            "idea_type": "decision",
            "idea_category": "artifact_boundary_choice",
            "context": str(review.get("context", "Manager presented the plan for approval.")),
            "premises": [manager_ready_record["idea_id"]],
            "decision_needed": "Should this HITL plan be approved for execution?",
            "options": plan_options,
            "decision": decision,
            "raised": True,
            "human_feedback": human_feedback,
            "manager_escalation_reason": _require_text(
                review.get("manager_escalation_reason"),
                "manager_escalation_reason",
                "Human-resolved HITL plan finish",
            ),
            "manager_feedback": manager_feedback,
            "related_artifacts": self._plan_artifact(),
        }
        _apply_runtime_provenance(record, self._tool_context.get("provenance"))
        logged = self.log.append(record, idempotent=True)
        return {
            "approved": approved,
            "feedback": manager_feedback or human_feedback,
            "record": logged,
        }

    def _latest_worker_plan_idea_id(self) -> str:
        expected_provenance = _runtime_provenance(self._tool_context.get("provenance"))
        expected_actor = str(self._tool_context.get("actor", self.pipeline_stage)).strip()
        for record in reversed(self.log.records()):
            if (
                record.get("pipeline_stage") == self.pipeline_stage
                and record.get("hitl_stage") == "plan"
                and record.get("level") == "C"
                and record.get("actor") == expected_actor
                and not str(record.get("discussion_turn_id", "")).strip()
                and all(
                    str(record.get(key, "")) == value for key, value in expected_provenance.items()
                )
            ):
                return str(record.get("idea_id", "")).strip()
        return ""

    def _manager_phase_premise_id(self, hitl_stage: str) -> str:
        if hitl_stage == "plan":
            premise = self._latest_worker_plan_idea_id()
            if premise:
                return premise
        expected_provenance = _runtime_provenance(self._tool_context.get("provenance"))
        for record in reversed(self.log.records()):
            idea_id = str(record.get("idea_id", "")).strip()
            if (
                idea_id
                and record.get("pipeline_stage") == self.pipeline_stage
                and not str(record.get("discussion_turn_id", "")).strip()
                and all(
                    str(record.get(key, "")) == value for key, value in expected_provenance.items()
                )
            ):
                return idea_id
        raise HitlValidationError(
            "A manager decision requires an earlier finalized HITL idea premise from "
            "this pipeline stage and runtime invocation."
        )

    def _start_idea_tool_server(self) -> None:
        from core.hitl_run_control import HitlRunStopRequested

        runtime = self
        token = secrets.token_urlsafe(24)
        max_request_bytes = 1_000_000

        class ToolHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                try:
                    if self.headers.get("Authorization", "") != f"Bearer {token}":
                        self._send_json(403, {"error": "Invalid HITL tool token."})
                        return
                    length = int(self.headers.get("Content-Length", "0"))
                    if length < 0 or length > max_request_bytes:
                        self._send_json(
                            413,
                            {
                                "error": (
                                    "HITL_ERROR request_too_large\n"
                                    "This HITL command payload exceeds the 1 MB runtime limit. "
                                    "Provide the required information concisely and retry the same command."
                                )
                            },
                        )
                        return
                    raw = self.rfile.read(length)
                    payload = json.loads(raw.decode("utf-8") or "{}")
                    if self.path == "/slurm":
                        result = runtime.slurm_command(payload)
                        self._send_json(200, {"ok": True, **result})
                        return
                    if self.path == "/idea/report":
                        runtime._require_worker_command("hitl-report-idea")
                        record = runtime.log_reported_payload(payload)
                        self._send_json(
                            200,
                            {"ok": True, "idea_id": record["idea_id"]},
                        )
                        return
                    if self.path == "/proposal/submit":
                        runtime._require_worker_command("hitl-submit-proposal")
                        result = runtime.submit_proposal_payload(payload)
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "status": result.get("status"),
                                "proposal_idea_id": result.get("proposal_idea_id", ""),
                                "feedback": result.get("feedback", ""),
                                "instruction": result.get("instruction", ""),
                            },
                        )
                        return
                    if self.path == "/proposal/task/finish":
                        profile = str(runtime._tool_context.get("command_profile", ""))
                        command = {
                            "proposal_verifier": "hitl-finish-proposal-verification",
                            "proposal_reviewer": "hitl-finish-proposal-review",
                        }.get(profile)
                        if command is None:
                            raise HitlValidationError(
                                "Proposal task finish is unavailable in this worker session."
                            )
                        runtime._require_worker_command(command)
                        result = runtime.finish_ranked_proposal_task(payload)
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "status": result.get("status"),
                                "idea_id": result.get("idea_id", ""),
                                "instruction": result.get("instruction", ""),
                            },
                        )
                        return
                    if self.path == "/discussion/turn/finish":
                        runtime._require_worker_command("hitl-finish-discussion-turn")
                        result = runtime.finish_proposal_discussion_task(payload)
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "status": result.get("status"),
                                "record_id": result.get("record_id", ""),
                                "instruction": result.get("instruction", ""),
                            },
                        )
                        return
                    if self.path == "/discussion/decision":
                        runtime._require_worker_command("hitl-decide-discussion")
                        result = runtime.finish_proposal_discussion_task(payload)
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "status": result.get("status"),
                                "record_id": result.get("record_id", ""),
                                "instruction": result.get("instruction", ""),
                            },
                        )
                        return
                    if self.path == "/discussion/reopen":
                        runtime._require_worker_command("hitl-reopen-discussion")
                        result = runtime.reopen_discussion(payload)
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "status": result.get("status"),
                                "record_id": result.get("record_id", ""),
                                "instruction": result.get("instruction", ""),
                            },
                        )
                        return
                    if self.path == "/idea/raise":
                        runtime._require_worker_command("hitl-raise-idea")
                        result = runtime.resolve_tool_raised_payload(payload)
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "idea_id": result.get("idea_id"),
                                "decision": result.get("decision", ""),
                                "feedback": result.get("feedback", ""),
                            },
                        )
                        return
                    if self.path == "/idea/view":
                        runtime._require_worker_command("hitl-view-ideas")
                        result = runtime.view_ideas_for_tool(payload)
                        self._send_json(200, {"ok": True, "text": result["text"]})
                        return
                    if self.path == "/discussion/view":
                        runtime._require_worker_command("hitl-view-discussion")
                        result = runtime.view_proposal_discussion_for_tool(payload)
                        self._send_json(200, {"ok": True, "text": result["text"]})
                        return
                    if self.path == "/time-budget":
                        runtime._require_worker_command("hitl-time-budget")
                        from core.hitl_run_control import current_hitl_run_time_usage

                        usage = current_hitl_run_time_usage(runtime.work_dir)
                        if usage is None:
                            self._send_json(409, {"error": "No time budget is active for this run."})
                            return
                        self._send_json(200, {"ok": True, "usage": usage})
                        return
                    if self.path == "/frontier/current":
                        runtime._require_worker_command("view_current_frontier")
                        result = runtime.view_current_frontier_for_tool()
                        self._send_json(200, {"ok": True, "text": result["text"]})
                        return
                    if self.path == "/phase/finish":
                        runtime._require_worker_command("hitl-finish-phase")
                        result = runtime.finish_tool_phase(
                            payload, invocation=self.headers.get("X-NeuriCo-Invocation"),
                        )
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "status": result.get("status"),
                                "feedback": result.get("feedback", ""),
                                "next_phase": result.get("next_phase", ""),
                                "instruction": result.get("instruction", ""),
                                "prompt_block": result.get("prompt_block", ""),
                                "final": bool(result.get("final")),
                            },
                        )
                        return
                    if self.path == "/worker/resume":
                        runtime._require_worker_command("hitl-resume-worker-request")
                        result = runtime.resume_pending_worker_command(
                            invocation=self.headers.get("X-NeuriCo-Invocation"),
                        )
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "status": result.get("status") or "",
                                "idea_id": result.get("idea_id") or "",
                                "decision": result.get("decision") or "",
                                "feedback": result.get("feedback", ""),
                                "next_phase": result.get("next_phase", ""),
                                "instruction": result.get("instruction", ""),
                                "prompt_block": result.get("prompt_block", ""),
                                "final": bool(result.get("final")),
                            },
                        )
                        return
                    self._send_json(404, {"error": f"Unknown HITL endpoint: {self.path}"})
                except HitlRunStopRequested as exc:
                    self._send_json(409, {"error": f"HITL_RUN_STOPPED\n{exc}"})
                except HitlActiveWorkerRequestError as exc:
                    self._send_json(
                        409,
                        {"error": str(exc)},
                    )
                except HitlValidationError as exc:
                    self._send_json(
                        400,
                        {
                            "error": (
                                "HITL_ERROR command_rejected\n"
                                f"{exc}\n"
                                "Correct the command arguments and run the same command again "
                                "in this worker session."
                            )
                        },
                    )
                except Exception:
                    LOGGER.exception("HITL runtime tool request failed for %s", self.path)
                    self._send_json(
                        503,
                        {
                            "error": (
                                "HITL_RUNTIME_ERROR runtime_request_failed\n"
                                "Runtime could not process this command. Retry the same "
                                "command in this worker session without changing the workspace."
                            )
                        },
                    )

            def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
                encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                    # Runtime processing is already complete. A provider that
                    # exits before its blocking command only loses delivery of
                    # this response; durable state remains authoritative.
                    self.close_connection = True
                    LOGGER.info(
                        "HITL runtime response client disconnected for %s",
                        self.path,
                    )

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ToolHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        host, port = server.server_address
        self._tool_server = server
        self._tool_thread = thread
        self._tool_url = f"http://{host}:{port}"
        self._tool_token = token

    def _write_idea_tool_commands(self) -> None:
        commands = set(self._tool_context.get("allowed_worker_commands") or [])
        for command_name in _WORKER_COMMAND_MODULES:
            command_path = self.paths.tool_bin_dir / command_name
            if command_path.exists():
                command_path.unlink()
        for command_name in sorted(commands):
            module_file = _WORKER_COMMAND_MODULES.get(command_name)
            if module_file is None:
                raise HitlValidationError(f"Unknown HITL worker command: {command_name}")
            self._write_tool_command(command_name, module_file)

    def _write_tool_command(self, command_name: str, module_file: str) -> None:
        script = "\n".join(
            [
                "#!/usr/bin/env bash",
                "set -euo pipefail",
                'export PYTHONPATH="${NEURICO_PROJECT_ROOT}/src:${PYTHONPATH:-}"',
                'exec "${NEURICO_PYTHON:-python}" '
                f'"${{NEURICO_PROJECT_ROOT}}/src/core/{module_file}" "$@"',
                "",
            ]
        )
        command_path = self.paths.tool_bin_dir / command_name
        command_path.write_text(script, encoding="utf-8")
        command_path.chmod(0o755)

    @staticmethod
    def validate_raised_idea(
        raised_idea: Dict[str, Any],
        *,
        existing_ids: Optional[set[str]] = None,
    ) -> None:
        _validate_premises(
            _decision_scope_metadata(raised_idea).get("depends_on_decisions", []),
            existing_ids,
        )
        for field in [
            "pipeline_stage",
            "hitl_stage",
            "idea_type",
            "idea_category",
            "context",
            "reason_for_escalation",
        ]:
            if not str(raised_idea.get(field, "")).strip():
                raise HitlValidationError(f"Raised idea missing required field: {field}")
        if raised_idea["idea_type"] not in {"decision", "evidence"}:
            raise HitlValidationError(f"Invalid raised idea_type: {raised_idea['idea_type']}")
        _validate_idea_category(raised_idea["idea_type"], raised_idea.get("idea_category"))
        if raised_idea["hitl_stage"] not in HITL_STAGES:
            raise HitlValidationError(
                f"Invalid raised idea hitl_stage: {raised_idea['hitl_stage']}"
            )
        if raised_idea["pipeline_stage"] not in PIPELINE_STAGES:
            raise HitlValidationError(
                f"Invalid raised idea pipeline_stage: {raised_idea['pipeline_stage']}"
            )
        _validate_premises(
            _normalize_premises(raised_idea.get("premises")),
            existing_ids,
        )
        if raised_idea["idea_type"] == "decision":
            if not _normalize_premises(raised_idea.get("premises")):
                raise HitlValidationError(
                    "Raised decision idea requires at least one finalized premise. "
                    "Use `hitl-view-ideas`, report missing supporting evidence first if needed, then retry."
                )
            if not str(raised_idea.get("decision_needed", "")).strip():
                raise HitlValidationError("Raised decision idea needs decision_needed")
            _validate_substantive_options(
                raised_idea.get("options"),
                error_prefix="Raised decision idea",
            )
        else:
            if not str(raised_idea.get("evidence", "")).strip():
                raise HitlValidationError("Raised evidence idea needs evidence")

    def _record_from_raised_idea(
        self,
        *,
        raised_idea: Dict[str, Any],
        level: str,
        actor: str,
        decision: str,
        manager_context: str,
        extra: Dict[str, Any],
    ) -> Dict[str, Any]:
        idea_type = raised_idea["idea_type"]
        record_extra = dict(extra)
        record: Dict[str, Any] = {
            "pipeline_stage": self.pipeline_stage,
            "hitl_stage": raised_idea.get("hitl_stage", "execution"),
            "level": level,
            "actor": actor,
            "idea_type": idea_type,
            "idea_category": raised_idea["idea_category"],
            "premises": _normalize_premises(raised_idea.get("premises")),
            "context": manager_context,
            "raised": True,
            "worker_context": raised_idea.get("context", ""),
            "worker_escalation_reason": raised_idea.get("reason_for_escalation", ""),
            "related_artifacts": _as_related_artifacts(raised_idea.get("related_artifacts")),
            **_decision_scope_metadata(raised_idea),
            **record_extra,
        }
        if idea_type == "decision":
            options = record_extra.pop(
                "options",
                _normalize_options(raised_idea.get("options", [])),
            )
            record.update(
                {
                    "decision_needed": raised_idea.get("decision_needed", ""),
                    "options": options,
                    "decision": decision,
                }
            )
        else:
            record.update(
                {
                    "evidence": raised_idea.get("evidence", ""),
                }
            )
        return record

    def _raised_idea_decision_options(
        self,
        raised_idea: Dict[str, Any],
    ) -> List[str]:
        if raised_idea["idea_type"] != "decision":
            return []
        return _validate_substantive_options(
            raised_idea.get("options"),
            error_prefix="Raised decision idea",
        )

    def _plan_artifact(self) -> List[Dict[str, str]]:
        rel = self.paths.plan_path.relative_to(self.work_dir)
        return [{"path": str(rel), "description": f"Living HITL plan for {self.pipeline_stage}."}]

    @staticmethod
    def _read_required(path: Path) -> str:
        if not path.exists():
            raise FileNotFoundError(f"Required HITL plan not found: {path}")
        return path.read_text(encoding="utf-8", errors="replace")

    @staticmethod
    def _read_optional(path: Path) -> str:
        if not path.exists():
            return ""
        return path.read_text(encoding="utf-8", errors="replace")


def read_jsonl(path: Path) -> List[Dict[str, Any]]:
    return read_jsonl_objects(path, record_label="finalized HITL idea record")


@dataclass(frozen=True)
class RequiredArtifact:
    path: str
    purpose: str
    required: bool
    any_of_group: Optional[str] = None


_ANY_OF_REQUIREMENT_PREFIX = "any-of:"
_ANY_OF_GROUP_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def _normalize_any_of_group(value: str) -> str:
    group = value.strip().lower()
    if not _ANY_OF_GROUP_PATTERN.fullmatch(group):
        raise HitlValidationError(
            "Any-of artifact group names must start with a lowercase letter or number "
            "and contain only lowercase letters, numbers, hyphens, or underscores: "
            f"{value}"
        )
    return group


def _validate_artifact_requirements(artifacts: Iterable[RequiredArtifact]) -> None:
    artifact_list = list(artifacts)
    groups: Dict[str, List[RequiredArtifact]] = {}
    for artifact in artifact_list:
        if artifact.required and artifact.any_of_group:
            raise HitlValidationError(
                f"Artifact cannot be both individually required and in an any-of group: "
                f"{artifact.path}"
            )
        if artifact.any_of_group:
            groups.setdefault(artifact.any_of_group, []).append(artifact)

    for group, members in groups.items():
        if len(members) < 2:
            raise HitlValidationError(
                f"Any-of artifact group '{group}' must contain at least two paths."
            )

    if not any(artifact.required for artifact in artifact_list) and not groups:
        raise HitlValidationError(
            "Files-to-produce table must include at least one required artifact or "
            "any-of artifact group."
        )


def parse_required_artifacts(interface_path: Path) -> List[RequiredArtifact]:
    """Parse the strict `## Files to produce` table from scoring/interface.md."""
    text = Path(interface_path).read_text(encoding="utf-8")
    lines = text.splitlines()
    try:
        start = next(i for i, line in enumerate(lines) if line.strip() == "## Files to produce")
    except StopIteration as exc:
        raise HitlValidationError("scoring/interface.md missing `## Files to produce`.") from exc

    idx = start + 1
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    if idx + 1 >= len(lines):
        raise HitlValidationError("`## Files to produce` must be followed by a Markdown table.")

    header = _markdown_table_cells(lines[idx])
    if header != ["Path", "Purpose", "Required"]:
        raise HitlValidationError(
            "Files-to-produce header must be exactly `Path | Purpose | Required`."
        )
    alignment = _markdown_table_cells(lines[idx + 1])
    if len(alignment) != 3 or any(not _is_alignment_cell(cell) for cell in alignment):
        raise HitlValidationError("Files-to-produce table has invalid alignment row.")

    artifacts: List[RequiredArtifact] = []
    seen: set[str] = set()
    row_idx = idx + 2
    while row_idx < len(lines) and lines[row_idx].strip().startswith("|"):
        cells = _markdown_table_cells(lines[row_idx])
        if len(cells) != 3:
            raise HitlValidationError("Files-to-produce rows must have exactly three cells.")
        rel_path = _normalize_required_artifact_path(cells[0])
        if rel_path in seen:
            raise HitlValidationError(f"Duplicate required artifact path: {rel_path}")
        seen.add(rel_path)
        required_text = cells[2].strip().lower()
        any_of_group: Optional[str] = None
        if required_text.startswith(_ANY_OF_REQUIREMENT_PREFIX):
            any_of_group = _normalize_any_of_group(
                required_text.removeprefix(_ANY_OF_REQUIREMENT_PREFIX)
            )
        elif required_text not in {"yes", "no", "recommended"}:
            raise HitlValidationError(f"Unknown Required value for {rel_path}: {cells[2]}")
        artifacts.append(
            RequiredArtifact(
                path=rel_path,
                purpose=cells[1].strip(),
                required=required_text == "yes",
                any_of_group=any_of_group,
            )
        )
        row_idx += 1

    _validate_artifact_requirements(artifacts)
    return artifacts


def _verify_required_artifact(root: Path, artifact: RequiredArtifact) -> None:
    path = root / artifact.path
    try:
        path.resolve(strict=False).relative_to(root)
    except ValueError as exc:
        raise HitlValidationError(
            f"Required artifact escapes the workspace: {artifact.path}"
        ) from exc
    if path.is_symlink():
        raise HitlValidationError(f"Required artifact cannot be a symlink: {artifact.path}")
    if not path.exists():
        raise HitlValidationError(f"Required artifact missing: {artifact.path}")
    if artifact.path.endswith("/"):
        if not path.is_dir():
            raise HitlValidationError(
                f"Required artifact should be a directory: {artifact.path}"
            )
        if not any(path.iterdir()):
            raise HitlValidationError(f"Required artifact directory is empty: {artifact.path}")
        return
    if not path.is_file():
        raise HitlValidationError(f"Required artifact should be a file: {artifact.path}")
    if path.stat().st_size == 0:
        raise HitlValidationError(f"Required artifact is empty: {artifact.path}")
    if path.suffix == ".json":
        json.loads(path.read_text(encoding="utf-8"))
    elif path.suffix == ".csv":
        try:
            with path.open(newline="", encoding="utf-8") as f:
                next(csv.reader(f), None)
        except csv.Error as exc:
            raise HitlValidationError(
                f"Required artifact contains invalid CSV: {artifact.path}: {exc}"
            ) from exc


def verify_required_artifacts(work_dir: Path, artifacts: Iterable[RequiredArtifact]) -> None:
    root = Path(work_dir).resolve()
    artifact_list = list(artifacts)
    _validate_artifact_requirements(artifact_list)

    any_of_groups: Dict[str, List[RequiredArtifact]] = {}
    for artifact in artifact_list:
        if artifact.any_of_group:
            any_of_groups.setdefault(artifact.any_of_group, []).append(artifact)
        elif artifact.required:
            _verify_required_artifact(root, artifact)

    for group, members in any_of_groups.items():
        failures: List[str] = []
        for artifact in members:
            try:
                _verify_required_artifact(root, artifact)
                break
            except (OSError, ValueError, json.JSONDecodeError, HitlValidationError) as exc:
                failures.append(str(exc))
        else:
            choices = ", ".join(artifact.path for artifact in members)
            details = "; ".join(failures)
            raise HitlValidationError(
                f"Required any-of artifact group '{group}' is unsatisfied; expected at "
                f"least one valid artifact from: {choices}. Candidate issues: {details}"
            )


def validate_required_artifact_contract(work_dir: Path) -> Dict[str, Any]:
    """Return a worker-retryable validation result for the rule-maker contract."""
    try:
        artifacts = load_hitl_required_artifact_contract(work_dir)
        verify_required_artifacts(work_dir, artifacts)
    except (OSError, ValueError, json.JSONDecodeError, HitlValidationError) as exc:
        return {"valid": False, "issues": [str(exc)]}
    return {"valid": True, "issues": []}


def _artifact_contract_path(work_dir: Path) -> Path:
    return hitl_artifact_contract_path(work_dir)


def persist_hitl_required_artifact_contract(work_dir: Path) -> List[RequiredArtifact]:
    """Freeze the evaluator-owned required-artifact grammar for HITL execution."""
    root = Path(work_dir)
    interface_path = root / "scoring" / "interface.md"
    artifacts = parse_required_artifacts(interface_path)
    payload = {
        "version": 2,
        "interface_sha256": _sha256_file(interface_path),
        "artifacts": [
            {
                "path": artifact.path,
                "purpose": artifact.purpose,
                "required": artifact.required,
                "any_of_group": artifact.any_of_group,
            }
            for artifact in artifacts
        ],
    }
    path = _artifact_contract_path(root)
    atomic_write_json(
        path,
        payload,
        ensure_ascii=False,
        indent=2,
        fsync_parent=False,
    )
    return artifacts


def load_hitl_required_artifact_contract(work_dir: Path) -> List[RequiredArtifact]:
    """Load the runtime-frozen contract, verifying its evaluator source did not change."""
    root = Path(work_dir)
    path = _artifact_contract_path(root)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HitlValidationError(
            "Runtime-required artifact contract is missing or unreadable; rerun rule-maker HITL."
        ) from exc
    if not isinstance(payload, dict) or payload.get("version") not in {1, 2}:
        raise HitlValidationError("Runtime-required artifact contract has an invalid version.")
    version = payload["version"]
    interface_path = root / "scoring" / "interface.md"
    if _sha256_file(interface_path) != payload.get("interface_sha256"):
        raise HitlValidationError(
            "scoring/interface.md changed after runtime froze the rule-maker contract."
        )
    entries = payload.get("artifacts")
    if not isinstance(entries, list):
        raise HitlValidationError("Runtime-required artifact contract has no artifact list.")
    artifacts: List[RequiredArtifact] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("required"), bool):
            raise HitlValidationError("Runtime-required artifact contract has an invalid entry.")
        path = _normalize_required_artifact_path(str(entry.get("path", "")))
        if path in seen:
            raise HitlValidationError(f"Duplicate required artifact path: {path}")
        seen.add(path)
        raw_any_of_group = entry.get("any_of_group") if version == 2 else None
        if raw_any_of_group is not None and not isinstance(raw_any_of_group, str):
            raise HitlValidationError("Runtime-required artifact contract has an invalid entry.")
        any_of_group = (
            _normalize_any_of_group(raw_any_of_group) if raw_any_of_group is not None else None
        )
        artifacts.append(
            RequiredArtifact(
                path=path,
                purpose=str(entry.get("purpose", "")).strip(),
                required=entry["required"],
                any_of_group=any_of_group,
            )
        )
    if not artifacts:
        raise HitlValidationError("Runtime-required artifact contract is empty.")
    _validate_artifact_requirements(artifacts)
    return artifacts


def snapshot_path_state(path: Path) -> Dict[str, Any]:
    path = Path(path)
    if not path.exists():
        return {"state": "missing", "sha256": None}
    if path.is_file():
        return {"state": "file", "sha256": _sha256_file(path)}
    if path.is_dir():
        return {"state": "directory", "sha256": None}
    return {"state": "other", "sha256": None}


def assert_path_state_unchanged(path: Path, expected: Dict[str, Any], label: str) -> None:
    actual = snapshot_path_state(path)
    if actual != expected:
        raise HitlValidationError(
            f"{label} changed unexpectedly: expected {expected}, got {actual}"
        )


def _markdown_table_cells(line: str) -> List[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _is_alignment_cell(cell: str) -> bool:
    return bool(cell) and set(cell) <= {"-", ":"} and "-" in cell


def _normalize_required_artifact_path(value: str) -> str:
    path = value.strip()
    if path.startswith("`") and path.endswith("`") and path.count("`") == 2:
        path = path[1:-1].strip()
    wants_directory = path.endswith("/")
    if not path or path.startswith("/") or "://" in path or "*" in path:
        raise HitlValidationError(f"Unsafe artifact path: {value}")
    parts = Path(path).parts
    if any(part in {"", ".", ".."} for part in parts):
        raise HitlValidationError(f"Unsafe artifact path: {value}")
    normalized = Path(path).as_posix()
    return f"{normalized}/" if wants_directory and not normalized.endswith("/") else normalized
