"""agy (Antigravity CLI) command construction and stdin prompt encoding."""

import json
import shlex
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core.agent_cli import (  # noqa: E402
    AgyPermissionDeniedError,
    build_agent_command,
    agy_final_response,
    encode_agent_prompt,
    managed_experiment_prompt,
    provider_skill_root,
)


def test_managed_experiment_guidance_preserves_unaffected_prompts():
    prompt = "  Continue the approved phase.\n\n"
    for provider, full_permissions in [
        ("agy", True), ("claude", False), ("codex", False),
    ]:
        assert managed_experiment_prompt(
            prompt, provider=provider, full_permissions=full_permissions
        ) == prompt
    assert managed_experiment_prompt("  ", provider="agy", full_permissions=False) == "  "


@pytest.mark.parametrize("provider,full_permissions", [
    ("agy", False), ("agy", True), ("claude", False), ("codex", False),
])
def test_legacy_candidate_checkpoint_guidance(tmp_path, monkeypatch, provider, full_permissions):
    from agents import comment_handler
    from core.autoresearch import AutoResearchController, run_autoresearch_loop

    prompts = []

    def capture(**kwargs):
        prompts.append(kwargs["prompt"])
        return {"success": True, "return_code": 0, "timed_out": False}

    monkeypatch.setattr(comment_handler, "run_prebuilt_cli_agent", capture)
    idea = {"idea": {"title": "Study", "comments": "Improve the model."}}
    options = {"provider": provider, "full_permissions": full_permissions}
    comment_handler.run_comment_handler(idea, tmp_path, **options)

    def run_candidate(self, iterations):
        return self.comment_mode(idea, tmp_path)

    monkeypatch.setattr(AutoResearchController, "run", run_candidate)
    run_autoresearch_loop(idea, "study", tmp_path, tmp_path / "history", 1, **options)
    standalone, candidate = prompts
    assert "Leave Git writes" not in standalone
    assert candidate == managed_experiment_prompt(standalone, **options)
    assert candidate.count("Leave Git writes") == int(provider == "agy" and not full_permissions)


def test_agy_command_reads_stream_json_from_stdin(monkeypatch):
    monkeypatch.delenv("NEURICO_AGENT_MODEL", raising=False)
    argv = shlex.split(build_agent_command("agy", full_permissions=True))
    assert argv[0] == "agy"
    assert "--no-server" in argv
    # agy's -p flag consumes the next token as the prompt, so it must not be used.
    assert "-p" not in argv and "--print" not in argv
    assert argv[argv.index("--input-format") + 1] == "stream-json"
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert argv.count("--output-format") == 1
    assert "--dangerously-skip-permissions" in argv


def test_agy_model_override(monkeypatch):
    monkeypatch.setenv("NEURICO_AGENT_MODEL", "gemini-4-neon-xhigh")
    argv = shlex.split(build_agent_command("agy", full_permissions=False))
    assert argv[argv.index("--model") + 1] == "gemini-4-neon-xhigh"
    assert "--dangerously-skip-permissions" not in argv


def test_agy_prompt_is_one_stream_json_user_message():
    prompt = 'line one\nline "two"\n'
    payload = encode_agent_prompt("agy", prompt)
    assert payload.endswith("\n") and payload.count("\n") == 1
    message = json.loads(payload)
    assert message == {
        "event": "user",
        "message": {"role": "user", "content": prompt},
    }


def test_other_providers_receive_raw_prompt():
    for provider in ("claude", "codex", None):
        assert encode_agent_prompt(provider, "hello") == "hello"


@pytest.mark.parametrize("result", [{}, {"response": "ok"}, {"status": "ERROR"}, None])
def test_malformed_terminal_result(result):
    with pytest.raises(ValueError):
        agy_final_response(json.dumps({"event": "result", "result": result}))


def test_duplicate_turns_are_rejected():
    event = '{"event":"result","result":{"status":"SUCCESS","response":"ok"}}'
    with pytest.raises(ValueError):
        agy_final_response(event + "\n" + event)


def test_agy_skills_live_under_dot_agents():
    assert provider_skill_root("agy") == ".agents/skills"


def test_agy_rejects_scribe():
    with pytest.raises(ValueError, match="--use-scribe does not support --provider agy"):
        build_agent_command("agy", full_permissions=True, use_scribe=True)
    assert build_agent_command("claude", full_permissions=False, use_scribe=True).startswith("scribe claude")


@pytest.mark.parametrize("status", [None, "ERROR", "SUCCESS"])
def test_worker_verifies_terminal_event(tmp_path, status):
    from core.agent_runner import run_prebuilt_cli_agent

    event = {"event": "init"}
    if status:
        event = {"event": "result", "result": {"status": status, "response": "done"}}
    script = (
        "import json,sys; "
        "assert json.load(sys.stdin)['message']['content']=='one\\ntwo'; "
        f"print({json.dumps(event)!r})"
    )
    result = run_prebuilt_cli_agent(
        command_argv=[sys.executable, "-c", script],
        provider="agy", prompt="one\ntwo", env={}, work_dir=tmp_path,
        log_file=tmp_path / "log", transcript_file=tmp_path / "transcript",
        defer_provider_failure_to_runtime=True,
    )
    assert result["return_code"] == 0
    assert result["success"] == (status == "SUCCESS")
    assert result["provider_process_failed"] == (status != "SUCCESS")


def test_agy_timeout_covers_blocked_prompt_write(tmp_path):
    from core.agent_runner import run_prebuilt_cli_agent

    # The child never reads the prompt, which exceeds the OS pipe capacity.
    result = run_prebuilt_cli_agent(
        command_argv=[sys.executable, "-c", "import time; time.sleep(5)"],
        provider="agy", prompt="x" * 1_000_000, env={}, work_dir=tmp_path,
        log_file=tmp_path / "log", transcript_file=tmp_path / "transcript",
        timeout=0.25, defer_provider_failure_to_runtime=True,
    )
    assert result["timed_out"] and not result["success"]
    assert result["elapsed_time"] < 4


HEADLESS_COMMAND_DENIAL = (
    'agy: no output produced — a tool required the "command" permission '
    "that headless mode cannot prompt for, so it was auto-denied."
)

HEADLESS_COMMAND_DENIAL_WITH_SUFFIX = (
    'agy: no output produced — a tool required the "command" permission '
    "that headless mode cannot prompt for, so it was auto-denied. "
    "Add an allow-rule under permissions.allow in settings.json or secret-payload-123."
)


@pytest.mark.parametrize(
    "diagnostic",
    [HEADLESS_COMMAND_DENIAL, HEADLESS_COMMAND_DENIAL_WITH_SUFFIX],
)
def test_agy_terminal_permission_denial_fails_empty_success(tmp_path, diagnostic):
    from core.agent_runner import run_prebuilt_cli_agent

    stream = "\n".join([
        json.dumps({"event": "init", "init": {"cwd": str(tmp_path)}}),
        json.dumps({
            "event": "step_update",
            "step_update": {"step_index": 1, "state": "ERROR", "step_type": "run_command"},
        }),
        diagnostic,
        json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": ""}}),
    ]) + "\n"

    assert issubclass(AgyPermissionDeniedError, ValueError)
    with pytest.raises(AgyPermissionDeniedError, match="auto-denied") as exc_info:
        agy_final_response(stream)
    assert '"command"' in str(exc_info.value)
    assert "settings.json" not in str(exc_info.value)
    assert "secret-payload-123" not in str(exc_info.value)

    script = (
        "import json, sys; "
        "json.load(sys.stdin); "
        "print(json.dumps({'event': 'init', 'init': {'cwd': '.'}})); "
        "print(json.dumps({'event': 'step_update', 'step_update': {'step_index': 1, 'state': 'ERROR', 'step_type': 'run_command'}})); "
        f"print({diagnostic!r}, file=sys.stderr, flush=True); "
        "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': ''}}))"
    )
    result = run_prebuilt_cli_agent(
        command_argv=[sys.executable, "-c", script],
        provider="agy", prompt="run task", env={}, work_dir=tmp_path,
        log_file=tmp_path / "log", transcript_file=tmp_path / "transcript",
        defer_provider_failure_to_runtime=True,
    )
    assert result["return_code"] == 0
    assert result["success"] is False
    assert result["provider_process_failed"] is False
    assert result["permission_denied"] is True
    assert "auto-denied" in result["error"]
    assert '"command"' in result["error"]
    assert "settings.json" not in result["error"]
    assert "secret-payload-123" not in result["error"]


@pytest.mark.parametrize(
    "extra_lines,final_response,expect_nonfatal_warning",
    [
        (
            [
                json.dumps({"event": "step_update", "step_update": {"step_index": 1, "state": "ERROR"}}),
                json.dumps({"event": "step_update", "step_update": {"step_index": 2, "state": "DONE"}}),
            ],
            "Recovered and wrote REPORT.md",
            False,
        ),
        (
            [
                json.dumps({"event": "step_update", "step_update": {"step_index": 1, "state": "ERROR"}}),
                json.dumps({"event": "step_update", "step_update": {"step_index": 2, "state": "DONE"}}),
            ],
            "",
            False,
        ),
        (
            [
                "PermissionError: [Errno 13] Permission denied: '/restricted'",
                "warning: tool requires approval in another context",
            ],
            "",
            True,
        ),
        (
            [HEADLESS_COMMAND_DENIAL_WITH_SUFFIX],
            "Completed with non-empty output",
            True,
        ),
    ],
)
def test_agy_preserves_recovered_tool_errors_and_nonfatal_generic_warnings(
    tmp_path, monkeypatch, extra_lines, final_response, expect_nonfatal_warning
):
    import core.agent_runner as agent_runner

    lines = [
        json.dumps({"event": "init", "init": {"cwd": str(tmp_path)}}),
        *extra_lines,
        json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": final_response}}),
    ]
    assert agy_final_response("\n".join(lines) + "\n") == final_response

    console_lines = []
    monkeypatch.setattr(
        agent_runner,
        "write_agent_console",
        lambda text="", **_kwargs: console_lines.append(str(text)),
    )

    script = (
        "import json, sys; "
        "json.load(sys.stdin); "
        f"print(*{lines!r}, sep=chr(10))"
    )
    result = agent_runner.run_prebuilt_cli_agent(
        command_argv=[sys.executable, "-c", script],
        provider="agy", prompt="run task", env={}, work_dir=tmp_path,
        log_file=tmp_path / "log", transcript_file=tmp_path / "transcript",
        defer_provider_failure_to_runtime=True,
    )
    assert result["return_code"] == 0
    assert result["success"] is True
    assert result["provider_process_failed"] is False
    assert "permission_denied" not in result
    assert "error" not in result
    has_warning = any("verify required outputs" in line for line in console_lines)
    assert has_warning is expect_nonfatal_warning


def test_unattended_experiment_runner_surfaces_agy_permission_denial_and_keeps_validation(
    tmp_path, monkeypatch
):
    import core.pipeline_orchestrator as pipeline

    script = (
        "import json, sys; "
        "payload = json.load(sys.stdin); "
        "assert 'HEADLESS CHECKPOINTING (NORMAL PERMISSIONS)' in payload['message']['content']; "
        "print(json.dumps({'event': 'init', 'init': {'cwd': '.'}})); "
        "print(json.dumps({'event': 'step_update', 'step_update': {'step_index': 1, 'state': 'ERROR', 'step_type': 'run_command'}})); "
        f"print({HEADLESS_COMMAND_DENIAL_WITH_SUFFIX!r}, file=sys.stderr, flush=True); "
        "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': ''}}))"
    )
    monkeypatch.setattr(
        pipeline,
        "build_agent_command",
        lambda *args, **kwargs: shlex.join([sys.executable, "-c", script]),
    )
    monkeypatch.setattr(pipeline, "build_agent_environment", lambda *args, **kwargs: {})

    orchestrator = pipeline.ResearchPipelineOrchestrator(
        work_dir=tmp_path,
        templates_dir=Path(__file__).resolve().parents[1] / "templates",
    )
    result = orchestrator._run_experiment_runner(
        idea={"idea": {"title": "Synthetic Study", "hypothesis": "Synthetic hypothesis"}},
        provider="agy",
        timeout=10,
        full_permissions=False,
    )

    assert result["success"] is False
    assert result["permission_denied"] is True
    assert "auto-denied" in result["error"]
    assert "settings.json" not in result["error"]
    assert "secret-payload-123" not in result["error"]

    stage = orchestrator.state.state["stages"]["experiment_runner"]
    assert stage["status"] == "failed"
    assert stage["success"] is False
    assert stage["output_validation"]["valid"] is False
    assert stage["output_validation"]["missing"] == ["REPORT.md"]

    session_text = (tmp_path / "logs" / "session_instructions.txt").read_text(encoding="utf-8")
    assert "HEADLESS CHECKPOINTING (NORMAL PERMISSIONS)" in session_text
    assert "Do NOT run `git add`, `git commit`" in session_text
    assert "durable file-based checkpoints" in session_text


@pytest.mark.parametrize("domain", ["general", "battery"])
def test_agy_normal_permissions_checkpoint_guidance_is_scoped(tmp_path, domain):
    from templates.prompt_generator import PromptGenerator

    generator = PromptGenerator(Path(__file__).resolve().parents[1] / "templates")

    agy_normal = generator.generate_session_instructions(
        prompt="Run synthetic experiment",
        work_dir=str(tmp_path),
        domain=domain,
        provider="agy",
        full_permissions=False,
    )
    assert "HEADLESS CHECKPOINTING (NORMAL PERMISSIONS)" in agy_normal
    assert "Do NOT run `git add`, `git commit`" in agy_normal
    assert "durable file-based checkpoints" in agy_normal
    assert "REPORT.md" in agy_normal

    agy_benchmark = generator.generate_session_instructions(
        prompt="Run synthetic benchmark",
        work_dir=str(tmp_path),
        domain=domain,
        provider="agy",
        full_permissions=False,
        benchmark_mode=True,
    )
    assert "HEADLESS CHECKPOINTING (NORMAL PERMISSIONS)" in agy_benchmark
    assert "required task deliverables on disk" in agy_benchmark

    for provider, full_permissions in [
        ("agy", True),
        ("claude", False),
        ("codex", False),
    ]:
        unrelated = generator.generate_session_instructions(
            prompt="Run synthetic experiment",
            work_dir=str(tmp_path),
            domain=domain,
            provider=provider,
            full_permissions=full_permissions,
        )
        assert "HEADLESS CHECKPOINTING (NORMAL PERMISSIONS)" not in unrelated

    argv = shlex.split(build_agent_command("agy", full_permissions=False))
    assert "--dangerously-skip-permissions" not in argv
    assert "--settings" not in argv
