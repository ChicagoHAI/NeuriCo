"""agy (Antigravity CLI) command construction and stdin prompt encoding."""

import json
import shlex
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core.agent_cli import (  # noqa: E402
    build_agent_command,
    agy_final_response,
    encode_agent_prompt,
    provider_skill_root,
)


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
