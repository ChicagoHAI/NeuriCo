"""
Bootstrap Rule Maker Agent

Designs a scoring harness for an EXISTING research workspace whose
experiment_runner has already produced its outputs. The bootstrap rule_maker
reads the value-redacted curated manifest from the workspace_manifest feature
(plus the idea and resource_finder output), and writes the standard four-file
scoring protocol into the workspace's scoring/ directory:

    scoring/interface.md
    scoring/eval.py
    scoring/targets.json
    scoring/rule_maker_log.md

The workspace's actual artifact contents are NOT read by this agent. The
manifest is the only structural view it has; targets must derive from external
anchors (idea / literature / dataset conventions / task priors) per the
auditable-citation discipline.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any, Dict, Optional
import json
import os
import shlex
import subprocess
import sys
import time

# Add parent directory to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent))

from core.agent_runner import finish_cli_process
from core.security import sanitize_text
from core.agent_cli import (
    AgyTurn,
    CLI_COMMANDS,
    build_agent_command,
    build_agent_environment,
    encode_agent_prompt,
)
from core.research_environment import (
    read_workspace_mode,
    research_environment_template_variables,
)

# Files the bootstrap rule_maker is responsible for producing (relative to scoring/)
BOOTSTRAP_OUTPUT_FILES = {
    "interface": "interface.md",
    "eval_script": "eval.py",
    "targets": "targets.json",
    "rationale_log": "rule_maker_log.md",
}


_RESOURCE_HINT_FILES = (
    "literature_review.md",
    "resources.md",
    "papers/",
)


def _summarize_resource_hints(work_dir: Path) -> str:
    """
    Brief listing of pre-experiment context the agent may read on disk.

    Mirrors the resource_listing format of the normal rule_maker. The agent
    sees this AS A HINT only; the actual reading happens via its file tools
    inside the workspace.
    """
    work_dir = Path(work_dir)
    parts: list[str] = []
    for entry in _RESOURCE_HINT_FILES:
        path = work_dir / entry
        if path.exists():
            kind = "directory" if path.is_dir() else "file"
            parts.append(f"  - {entry} ({kind})")
    if not parts:
        return "  (no resource_finder output present in this workspace)"
    return "\n".join(parts)


def _read_idea_yaml(work_dir: Path) -> str:
    """
    Read the research idea from .neurico/idea.yaml in the workspace. Returns
    a short message if absent (some old workspaces may not have one).
    """
    idea_path = Path(work_dir) / ".neurico" / "idea.yaml"
    if not idea_path.exists():
        return "(idea.yaml not present in this workspace — design targets from manifest + literature only)"
    try:
        return idea_path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError) as e:
        return f"(idea.yaml could not be read: {e})"


def generate_bootstrap_rule_maker_prompt(
    curated_manifest: Dict[str, Any],
    work_dir: Path,
    templates_dir: Path,
    *,
    hitl_phase: Optional[str] = None,
) -> str:
    """
    Build the bootstrap rule_maker prompt by substituting workspace details,
    the curated manifest, idea, and resource hint into the template.
    """
    work_dir = Path(work_dir)
    templates_dir = Path(templates_dir)
    template_path = templates_dir / "agents" / "rule_maker_bootstrap.txt"
    if not template_path.exists():
        raise FileNotFoundError(
            f"bootstrap rule_maker template not found at {template_path}"
        )
    template = template_path.read_text(encoding="utf-8")

    scoring_dir = work_dir / "scoring"

    substitutions = {
        "{workspace}": str(work_dir),
        "{scoring_dir}": str(scoring_dir),
        "{curated_manifest_json}": json.dumps(curated_manifest, indent=2),
        "{idea_yaml}": _read_idea_yaml(work_dir),
        "{resource_listing}": _summarize_resource_hints(work_dir),
        "{research_project_path}": research_environment_template_variables(
            read_workspace_mode(work_dir)
        )["research_project_path"],
    }

    prompt = template
    for placeholder, value in substitutions.items():
        prompt = prompt.replace(placeholder, value)
    if hitl_phase is None:
        return prompt
    if hitl_phase not in {"plan", "execution", "review"}:
        raise ValueError(f"Unsupported managed bootstrap rule-maker phase: {hitl_phase}")
    phase_instruction = {
        "plan": (
            "This is the planning phase. Design the complete bootstrap evaluator, but do "
            "not create or modify evaluator artifacts until the plan is approved."
        ),
        "execution": (
            "This is the execution phase. Implement the approved bootstrap evaluator "
            "without changing the completed experiment or its outputs."
        ),
        "review": (
            "This is the review-revision phase. Apply only the returned feedback to the "
            "bootstrap evaluator, preserving the completed experiment and its outputs."
        ),
    }[hitl_phase]
    prompt = f"{phase_instruction}\n\n{prompt}"
    return prompt


def generate_managed_baseline_rule_maker_prompt(
    candidate_manifest: Dict[str, Any],
    work_dir: Path,
    templates_dir: Path,
    *,
    hitl_phase: str,
) -> str:
    """Render the candidate-selection prompt used only by Construct baseline."""
    if hitl_phase not in {"plan", "execution", "review"}:
        raise ValueError(f"Unsupported managed baseline rule-maker phase: {hitl_phase}")
    work_dir = Path(work_dir)
    template_path = Path(templates_dir) / "agents" / "rule_maker_baseline.txt"
    if not template_path.is_file():
        raise FileNotFoundError(
            f"managed baseline rule_maker template not found at {template_path}"
        )
    phase_instruction = {
        "plan": (
            "This is the planning phase. Select and justify the completed experiment "
            "outputs to evaluate, and design the complete evaluator. Do not create or "
            "modify evaluator artifacts until the plan is approved."
        ),
        "execution": (
            "This is the execution phase. Implement the approved evaluator without "
            "changing the completed experiment or its outputs."
        ),
        "review": (
            "This is the review-revision phase. Apply only the returned evaluator "
            "feedback, preserving the completed experiment and its outputs."
        ),
    }[hitl_phase]
    research_environment = research_environment_template_variables(
        read_workspace_mode(work_dir)
    )
    substitutions = {
        "{workspace}": str(work_dir),
        "{scoring_dir}": str(work_dir / "scoring"),
        "{candidate_manifest_json}": json.dumps(candidate_manifest, indent=2),
        "{idea_yaml}": _read_idea_yaml(work_dir),
        "{resource_listing}": _summarize_resource_hints(work_dir),
        "{research_python_path}": research_environment["research_python_path"],
    }
    prompt = template_path.read_text(encoding="utf-8")
    for placeholder, value in substitutions.items():
        prompt = prompt.replace(placeholder, value)
    return f"{phase_instruction}\n\n{prompt}"


def run_bootstrap_rule_maker(
    curated_manifest: Dict[str, Any],
    work_dir: Path,
    provider: str = "claude",
    templates_dir: Optional[Path] = None,
    timeout: int = 1800,
    full_permissions: bool = True,
    log_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Launch the bootstrap rule_maker agent against a workspace.

    Returns a dict with success, return_code, elapsed_time, transcript_file,
    prompt_file, and a per-output-file existence summary.
    """
    if provider not in CLI_COMMANDS:
        raise ValueError(
            f"Unsupported provider: {provider}. Choose from: {list(CLI_COMMANDS.keys())}"
        )

    if templates_dir is None:
        templates_dir = Path(__file__).parent.parent.parent / "templates"

    work_dir = Path(work_dir)
    scoring_dir = work_dir / "scoring"
    scoring_dir.mkdir(parents=True, exist_ok=True)

    prompt = generate_bootstrap_rule_maker_prompt(
        curated_manifest=curated_manifest,
        work_dir=work_dir,
        templates_dir=Path(templates_dir),
    )

    if log_dir is not None:
        log_dir = Path(log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "bootstrap_rule_maker_prompt.txt").write_text(prompt, encoding="utf-8")

    cmd = build_agent_command(provider, full_permissions=full_permissions)

    print(f"📐 Launching Bootstrap Rule Maker ({provider})")
    print(f"   Command: {cmd}")
    print(f"   Workspace: {work_dir}")
    print(f"   Scoring dir: {scoring_dir}")
    print(f"   Prompt length: {len(prompt)} chars")
    print(f"   Timeout: {timeout}s")

    transcript_path: Optional[Path] = None
    if log_dir is not None:
        transcript_path = log_dir / f"bootstrap_rule_maker_{provider}_transcript.jsonl"

    env = build_agent_environment(provider)

    start_time = time.time()
    return_code: Optional[int] = None
    error: Optional[str] = None

    try:
        process = subprocess.Popen(
            shlex.split(cmd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            text=True,
            encoding="utf-8",
            bufsize=1,
            cwd=str(work_dir),
            start_new_session=os.name == "posix",
        )

        transcript_file = transcript_path.open("w", encoding="utf-8") if transcript_path else None
        try:
            turn = AgyTurn() if provider == "agy" else None
            if provider == "agy":
                # Apply the timeout to input and output, including a stalled CLI.
                output, _ = process.communicate(input=encode_agent_prompt(provider, prompt), timeout=timeout)
                lines = output.splitlines(keepends=True)
            else:
                process.stdin.write(encode_agent_prompt(provider, prompt))
                process.stdin.close()
                lines = iter(process.stdout.readline, "")

            for line in lines:
                if not line:
                    continue
                if turn is not None:
                    turn.feed(line)
                clean = sanitize_text(line)
                if transcript_file is not None:
                    transcript_file.write(clean)

            return_code = process.wait(timeout=timeout)
            if turn is not None and return_code == 0:
                try:
                    turn.response()
                except ValueError as exc:
                    error = str(exc)
        finally:
            if transcript_file is not None:
                transcript_file.close()
    except subprocess.TimeoutExpired:
        finish_cli_process(process, terminate=True)
        error = f"bootstrap rule_maker timed out after {timeout}s"
        print(f"⏱️  {error}")
    except Exception as e:
        error = f"bootstrap rule_maker error: {e}"
        print(f"❌ {error}")
        raise

    elapsed = time.time() - start_time

    outputs_exist = {
        key: (scoring_dir / fname).exists()
        for key, fname in BOOTSTRAP_OUTPUT_FILES.items()
    }
    all_outputs_present = all(outputs_exist.values())

    # Hard structural gate: a return_code=0 with all four files written can still
    # produce malformed scoring artifacts (eval.py SyntaxError, targets.json with
    # invalid directions). Gate success on the validator so downstream scorer
    # crashes turn into bootstrap-stage failures, not silent passes.
    validation: Dict[str, Any] = {}
    hard_checks_ok = False
    if all_outputs_present and return_code == 0 and error is None:
        validation = validate_bootstrap_outputs(work_dir)
        checks = validation.get("checks", {})
        hard_checks_ok = (
            checks.get("eval_parses_as_python") is True
            and checks.get("targets_parses_as_json") is True
            and checks.get("targets_has_properties") is True
            and checks.get("targets_all_directions_valid") is True
        )

    success = (
        return_code == 0
        and all_outputs_present
        and (error is None)
        and hard_checks_ok
    )

    if success:
        print(f"✅ Bootstrap rule_maker completed in {elapsed:.1f}s")
    else:
        missing = [k for k, present in outputs_exist.items() if not present]
        failed_hard_checks = [
            k for k in (
                "eval_parses_as_python",
                "targets_parses_as_json",
                "targets_has_properties",
                "targets_all_directions_valid",
            )
            if validation.get("checks", {}).get(k) is False
        ]
        print(
            f"⚠️  Bootstrap rule_maker finished with issues "
            f"(return_code={return_code}, missing={missing}, "
            f"failed_checks={failed_hard_checks}, error={error})"
        )

    return {
        "success": success,
        "return_code": return_code,
        "elapsed_time": elapsed,
        "outputs_exist": outputs_exist,
        "validation": validation,
        "transcript_file": str(transcript_path) if transcript_path else None,
        "prompt_file": str(log_dir / "bootstrap_rule_maker_prompt.txt") if log_dir else None,
        "error": error,
    }


def _parse_primary_output_table(interface_path: Path) -> list[str]:
    """Parse the managed-baseline ``Primary outputs`` table."""
    lines = interface_path.read_text(encoding="utf-8").splitlines()
    try:
        start = next(i for i, line in enumerate(lines) if line.strip() == "## Primary outputs")
    except StopIteration as exc:
        raise ValueError("scoring/interface.md is missing `## Primary outputs`.") from exc
    idx = start + 1
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    if idx + 1 >= len(lines):
        raise ValueError("`## Primary outputs` must be followed by a Markdown table.")

    def cells(line: str) -> list[str]:
        stripped = line.strip()
        if stripped.startswith("|"):
            stripped = stripped[1:]
        if stripped.endswith("|"):
            stripped = stripped[:-1]
        return [cell.strip() for cell in stripped.split("|")]

    if cells(lines[idx]) != ["Path", "Format", "Purpose"]:
        raise ValueError(
            "Primary-outputs header must be exactly `Path | Format | Purpose`."
        )
    alignment = cells(lines[idx + 1])
    if len(alignment) != 3 or any(
        "-" not in value or value.replace(":", "").replace("-", "")
        for value in alignment
    ):
        raise ValueError("Primary-outputs table has an invalid alignment row.")

    selected: list[str] = []
    row = idx + 2
    while row < len(lines) and lines[row].strip().startswith("|"):
        values = cells(lines[row])
        if len(values) != 3:
            raise ValueError("Primary-outputs rows must have exactly three cells.")
        raw_path = values[0].strip().strip("`")
        pure = PurePosixPath(raw_path)
        if (
            not raw_path
            or pure.is_absolute()
            or ".." in pure.parts
            or str(pure) in {"", "."}
        ):
            raise ValueError(f"Invalid primary output path: {raw_path!r}")
        normalized = pure.as_posix()
        if normalized in selected:
            raise ValueError(f"Duplicate primary output path: {normalized}")
        selected.append(normalized)
        row += 1
    if not selected:
        raise ValueError("Primary-outputs table must select at least one candidate.")
    return selected


def validate_bootstrap_outputs(
    work_dir: Path,
    *,
    allowed_primary_outputs: Optional[set[str]] = None,
) -> Dict[str, Any]:
    """
    Mechanical post-run validation of the four scoring files. Mirrors the
    normal rule_maker's validate_rule_maker_outputs but does not require
    that targets references match any specific source.

    Returns a dict with per-file existence + parsability checks.
    """
    import ast
    work_dir = Path(work_dir)
    scoring_dir = work_dir / "scoring"
    result: Dict[str, Any] = {"workspace": work_dir.name, "checks": {}}

    interface = scoring_dir / BOOTSTRAP_OUTPUT_FILES["interface"]
    result["checks"]["interface_exists"] = interface.exists()
    if interface.exists():
        text = interface.read_text(encoding="utf-8", errors="replace")
        result["checks"]["interface_has_primary_outputs_section"] = (
            "## Primary outputs" in text or "## primary outputs" in text.lower()
        )
        result["checks"]["interface_has_producer_api_section"] = (
            "## Producer API" in text or "producer api" in text.lower()
        )
        if allowed_primary_outputs is not None:
            try:
                selected_outputs = _parse_primary_output_table(interface)
                result["checks"]["primary_outputs_parse"] = True
                result["checks"]["primary_outputs_are_candidates"] = all(
                    path in allowed_primary_outputs for path in selected_outputs
                )
                result["selected_primary_outputs"] = selected_outputs
                undeclared = [
                    path for path in selected_outputs if path not in allowed_primary_outputs
                ]
                if undeclared:
                    result["primary_output_error"] = (
                        "Primary outputs are not present in the mechanical candidate "
                        f"manifest: {undeclared}"
                    )
            except (OSError, ValueError) as exc:
                result["checks"]["primary_outputs_parse"] = False
                result["checks"]["primary_outputs_are_candidates"] = False
                result["primary_output_error"] = str(exc)

    eval_py = scoring_dir / BOOTSTRAP_OUTPUT_FILES["eval_script"]
    result["checks"]["eval_exists"] = eval_py.exists()
    if eval_py.exists():
        text = eval_py.read_text(encoding="utf-8", errors="replace")
        try:
            ast.parse(text)
            result["checks"]["eval_parses_as_python"] = True
        except SyntaxError as e:
            result["checks"]["eval_parses_as_python"] = False
            result["checks"]["eval_syntax_error"] = str(e)
        result["checks"]["eval_reads_targets_json"] = "targets.json" in text
        result["checks"]["eval_writes_results_json"] = "results.json" in text

    targets = scoring_dir / BOOTSTRAP_OUTPUT_FILES["targets"]
    result["checks"]["targets_exists"] = targets.exists()
    if targets.exists():
        try:
            payload = json.loads(targets.read_text(encoding="utf-8"))
            result["checks"]["targets_parses_as_json"] = True
            props = payload.get("properties")
            result["checks"]["targets_has_properties"] = isinstance(props, dict) and len(props) > 0
            if isinstance(props, dict):
                directions = {p.get("direction") for p in props.values() if isinstance(p, dict)}
                result["checks"]["targets_all_directions_valid"] = directions.issubset({"max", "min"})
                result["checks"]["targets_property_count"] = len(props)
                if allowed_primary_outputs is not None:
                    result["checks"]["targets_avoid_generic_artifact_validity"] = (
                        "artifact_validity" not in props
                    )
        except json.JSONDecodeError as e:
            result["checks"]["targets_parses_as_json"] = False
            result["checks"]["targets_json_error"] = str(e)

    log = scoring_dir / BOOTSTRAP_OUTPUT_FILES["rationale_log"]
    result["checks"]["log_exists"] = log.exists()
    if log.exists():
        text = log.read_text(encoding="utf-8", errors="replace")
        result["checks"]["log_has_target_justifications"] = "Target justifications" in text
        result["checks"]["log_has_anchor_types"] = any(
            anchor in text for anchor in (
                "stated_success_criterion", "literature_baseline",
                "dataset_convention", "task_prior",
            )
        )

    result["all_files_present"] = all(
        result["checks"].get(f"{key}_exists", False)
        for key in ("interface", "eval", "targets", "log")
    )
    return result
