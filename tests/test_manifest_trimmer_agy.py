"""The manifest trimmer reads agy's answer from the final stream-json result event."""

import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core.agent_cli import agy_final_response
from agents.manifest_trimmer import run_manifest_trimmer  # noqa: E402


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
    assert json.loads(agy_final_response(stream)) == DECISION


def test_final_response_rejects_missing_or_failed_result():
    init_only = json.dumps({"event": "init", "init": {"cwd": "/w"}}) + "\n"
    with pytest.raises(ValueError, match="no final result"):
        agy_final_response(init_only)
    with pytest.raises(ValueError, match="status"):
        agy_final_response(_agy_stream("{}", status="ERROR"))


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


def test_agy_bootstrap_timeouts_cover_output(tmp_path, monkeypatch):
    from agents.rule_maker_bootstrap import run_bootstrap_rule_maker

    fake_agy = tmp_path / "agy"
    fake_agy.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(5)\n")
    fake_agy.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")
    params = dict(work_dir=tmp_path, provider="agy", timeout=0.2)
    with pytest.raises(TimeoutError):
        run_manifest_trimmer(manifest={"files": []}, **params)
    result = run_bootstrap_rule_maker(curated_manifest={"files": []}, **params)
    assert not result["success"]
    assert "timed out" in result["error"]


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
@pytest.mark.parametrize("agent", ["trimmer", "rule_maker"])
def test_bootstrap_timeout_stops_stubborn_child(tmp_path, monkeypatch, agent):
    from agents.rule_maker_bootstrap import run_bootstrap_rule_maker

    # The CLI exits on TERM, but its child keeps running until explicitly killed.
    child = """
import signal, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path("ready").touch()
for _ in range(1000):
    if Path("returned").exists():
        Path("late-write").touch()
        break
    time.sleep(0.01)
"""
    fake_agy = tmp_path / "agy"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {child!r}])\n"
        "time.sleep(10)\n"
    )
    fake_agy.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")
    params = dict(work_dir=tmp_path, provider="agy", timeout=1)
    if agent == "trimmer":
        with pytest.raises(TimeoutError, match="timed out"):
            run_manifest_trimmer(manifest={"files": []}, **params)
    else:
        result = run_bootstrap_rule_maker(curated_manifest={"files": []}, **params)
        assert not result["success"]
        assert "timed out" in result["error"]

    assert (tmp_path / "ready").exists()
    (tmp_path / "returned").touch()
    time.sleep(0.3)
    assert not (tmp_path / "late-write").exists()
