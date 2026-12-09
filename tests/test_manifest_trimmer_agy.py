"""The manifest trimmer reads agy's answer from the final stream-json result event."""

import json
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agents.manifest_trimmer import _agy_final_response, run_manifest_trimmer  # noqa: E402


DECISION = {"keep": ["src/train.py"], "role_overrides": {}, "task_shape": "x"}


def _agy_stream(response: str, status: str = "SUCCESS") -> str:
    events = [
        {"event": "init", "conversation_id": "c1", "init": {"cwd": "/w", "tools": ["view_file"]}},
        {"event": "step_update", "step_update": {"step_index": 0, "state": "DONE", "step_type": "user_input"}},
        {"event": "step_update", "step_update": {"step_index": 1, "state": "ACTIVE",
                                                 "step_type": "agent_response", "text_delta": "{\"keep\": "}},
        {"event": "result", "result": {"conversation_id": "c1", "status": status,
                                       "response": response, "num_turns": 1}},
    ]
    return "".join(json.dumps(event) + "\n" for event in events)


def test_final_response_skips_init_and_step_events():
    stream = _agy_stream(json.dumps(DECISION) + "\n")
    assert json.loads(_agy_final_response(stream)) == DECISION


def test_final_response_rejects_missing_or_failed_result():
    init_only = json.dumps({"event": "init", "init": {"cwd": "/w"}}) + "\n"
    with pytest.raises(ValueError, match="no final result"):
        _agy_final_response(init_only)
    with pytest.raises(ValueError, match="status"):
        _agy_final_response(_agy_stream("{}", status="ERROR"))


def test_run_manifest_trimmer_parses_agy_result_event(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stream_file = tmp_path / "stream.jsonl"
    stream_file.write_text(_agy_stream("Here is the decision:\n" + json.dumps(DECISION)), encoding="utf-8")
    fake_agy = bin_dir / "agy"
    fake_agy.write_text(f"#!/bin/sh\ncat >/dev/null\ncat '{stream_file}'\n", encoding="utf-8")
    fake_agy.chmod(fake_agy.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.delenv("NEURICO_AGENT_MODEL", raising=False)

    work_dir = tmp_path / "work"
    work_dir.mkdir()
    payload = run_manifest_trimmer(
        manifest={"files": []},
        work_dir=work_dir,
        provider="agy",
        timeout=30,
        log_dir=tmp_path / "logs",
    )
    assert payload == DECISION
