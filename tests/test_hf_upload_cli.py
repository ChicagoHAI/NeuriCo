"""CLI wiring for Hugging Face uploads: runner flags, hf_upload.py, docker/run.sh."""

import os
import shlex
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cli import hf_upload  # noqa: E402
from core import huggingface_manager as hf  # noqa: E402
from core import runner as runner_module  # noqa: E402
from test_huggingface_manager import (  # noqa: E402
    FakeHfApi,
    FakeIdeaManager,
    init_repo,
    make_runner,
    write,
)

HF_TOKEN = "hf_" + "b" * 34


@pytest.fixture
def research_cli(monkeypatch, tmp_path):
    research = Mock(spec=runner_module.ResearchRunner)
    research.run_research.return_value = {"success": True, "work_dir": str(tmp_path)}
    constructor = Mock(return_value=research)
    monkeypatch.setattr(runner_module, "ResearchRunner", constructor)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *args, **kwargs: False)
    for name in ("HF_ORG", "HF_COLLECTION"):
        monkeypatch.delenv(name, raising=False)

    def invoke(*arguments):
        monkeypatch.setattr(sys, "argv", ["runner.py", "smoke", "--no-github", *arguments])
        runner_module.main()

    return invoke, constructor, research


def test_runner_hf_flags_default_off(research_cli):
    invoke, constructor, _ = research_cli
    invoke()
    kwargs = constructor.call_args.kwargs
    assert kwargs["hf_dataset"] is False
    assert kwargs["hf_org"] == ""
    assert kwargs["hf_collection"] == ""


def test_runner_hf_flags_forwarded(research_cli):
    invoke, constructor, _ = research_cli
    invoke("--hf-dataset", "--hf-org", "ChicagoHAI", "--hf-collection", "NeuriCo runs",
           "--autoresearch")
    kwargs = constructor.call_args.kwargs
    assert kwargs["hf_dataset"] is True
    assert kwargs["hf_org"] == "ChicagoHAI"
    assert kwargs["hf_collection"] == "NeuriCo runs"


def test_runner_hf_env_defaults(research_cli, monkeypatch):
    monkeypatch.setenv("HF_ORG", "EnvOrg")
    monkeypatch.setenv("HF_COLLECTION", "EnvCollection")
    invoke, constructor, _ = research_cli
    invoke("--hf-dataset")
    kwargs = constructor.call_args.kwargs
    assert kwargs["hf_org"] == "EnvOrg"
    assert kwargs["hf_collection"] == "EnvCollection"


# ---------------------------------------------------------------------------
# src/cli/hf_upload.py
# ---------------------------------------------------------------------------

@pytest.fixture
def finished(tmp_path, monkeypatch):
    monkeypatch.setattr(hf_upload, "_load_env", lambda: None)
    monkeypatch.setattr(hf, "_commit_operation", lambda path, content: (path, content))
    monkeypatch.setenv("HF_TOKEN", HF_TOKEN)
    # Never reach GitHub: tests that need a visibility answer inject one.
    monkeypatch.setattr(hf, "github_visibility", lambda owner, name: None, raising=False)
    for name in ("HF_ORG", "HF_COLLECTION"):
        monkeypatch.delenv(name, raising=False)
    ws = tmp_path / "workspaces" / "study-ab12-claude"
    write(ws / "results" / "metrics.json", "{}")
    write(ws / ".neurico" / "idea.yaml",
          yaml.safe_dump({"idea": {"title": "Study", "metadata": {"idea_id": "idea_1"}}}))
    ideas = FakeIdeaManager(
        tmp_path / "idea.yaml",
        {"idea": {"title": "Study", "hypothesis": "H", "metadata": {
            "idea_id": "idea_1",
            "github_repo_name": "study-ab12-claude",
            "github_repo_url": "https://github.com/ChicagoHAI/study-ab12-claude",
            "github_repo_private": False,
            "local_workspace": str(ws),
        }}},
    )
    return ws, ideas


def test_hf_upload_by_idea_id_checks_current_github_visibility(finished, capsys):
    ws, ideas = finished
    init_repo(ws, "https://github.com/ChicagoHAI/study-ab12-claude.git")
    lookup = Mock(return_value=False)
    api = FakeHfApi()
    code = hf_upload.main(
        ["idea_1", "--hf-org", "ChicagoHAI", "--hf-collection", "Runs"],
        api=api, idea_manager=ideas, github_lookup=lookup,
    )
    assert code == 0
    lookup.assert_called_once_with("ChicagoHAI", "study-ab12-claude")
    assert api.created == [("ChicagoHAI/study-ab12-claude", False)]
    assert api.collection_items[0][1] == "ChicagoHAI/study-ab12-claude"
    stored = yaml.safe_load((ideas.path).read_text())["idea"]["metadata"]
    assert stored["hf_dataset_url"] == "https://huggingface.co/datasets/ChicagoHAI/study-ab12-claude"
    assert stored["hf_collection_url"].startswith("https://huggingface.co/collections/")
    out = capsys.readouterr().out
    assert HF_TOKEN not in out
    assert "Visibility: Public (GitHub reports ChicagoHAI/study-ab12-claude is public)" in out


@pytest.mark.parametrize("remote", [
    "git@github.com:OtherOwner/study-ab12-claude.git",
    "https://github.com/ChicagoHAI/other-project.git",
])
def test_hf_upload_mismatched_origin_defaults_to_private(finished, remote, capsys):
    ws, ideas = finished
    init_repo(ws, remote)
    lookup = Mock(return_value=False)
    api = FakeHfApi()

    code = hf_upload.main([str(ws)], api=api, idea_manager=ideas, github_lookup=lookup)

    assert code == 0
    lookup.assert_not_called()
    assert api.created == [("alice/study-ab12-claude", True)]
    assert "does not match" in capsys.readouterr().out


def test_hf_upload_matches_owner_and_name_across_git_formats(finished):
    ws, ideas = finished
    init_repo(ws, "git@github.com:chicagohai/STUDY-ab12-claude.git")
    lookup = Mock(return_value=False)
    api = FakeHfApi()

    assert hf_upload.main(["idea_1"], api=api, idea_manager=ideas, github_lookup=lookup) == 0
    lookup.assert_called_once_with("chicagohai", "STUDY-ab12-claude")
    assert api.created == [("alice/study-ab12-claude", False)]


def test_hf_upload_repo_made_private_since_submission(finished, capsys):
    """Recorded public at submission, private now: the dataset is private."""
    ws, ideas = finished
    init_repo(ws, "https://github.com/ChicagoHAI/study-ab12-claude.git")
    api = FakeHfApi()
    code = hf_upload.main(
        ["idea_1"], api=api, idea_manager=ideas, github_lookup=Mock(return_value=True)
    )
    assert code == 0
    assert api.created == [("alice/study-ab12-claude", True)]
    assert "it was public at submission" in capsys.readouterr().out


@pytest.mark.parametrize("lookup", [
    Mock(side_effect=RuntimeError("API down")),
    Mock(return_value=None),
])
def test_hf_upload_github_api_failure_gives_private(finished, lookup):
    ws, ideas = finished
    init_repo(ws, "https://github.com/ChicagoHAI/study-ab12-claude.git")
    api = FakeHfApi()
    assert hf_upload.main(["idea_1"], api=api, idea_manager=ideas, github_lookup=lookup) == 0
    assert api.created == [("alice/study-ab12-claude", True)]


def test_hf_upload_nested_workspace_without_own_repo_is_private(finished, capsys):
    """A workspace inside another checkout must not use that checkout's origin."""
    ws, ideas = finished
    init_repo(ws.parents[1], "https://github.com/ChicagoHAI/NeuriCo.git")
    lookup = Mock(return_value=False)
    api = FakeHfApi()
    assert hf_upload.main(["idea_1"], api=api, idea_manager=ideas, github_lookup=lookup) == 0
    lookup.assert_not_called()
    assert api.created == [("alice/study-ab12-claude", True)]
    assert "no GitHub repository of its own" in capsys.readouterr().out


def test_hf_upload_partial_failure_reports_url_and_count(finished, monkeypatch, capsys):
    ws, ideas = finished
    monkeypatch.setattr(hf, "UPLOAD_BATCH_SIZE", 1)
    write(ws / "results" / "more.json", "{}")
    api = FakeHfApi(fail_commit_at=2)
    assert hf_upload.main(["idea_1"], api=api, idea_manager=ideas) == 1
    err = capsys.readouterr().err
    assert "https://huggingface.co/datasets/alice/study-ab12-claude" in err
    assert "1 of 2 files" in err
    assert "may be incomplete" in err


@pytest.mark.parametrize("use_github", [False, True])
@pytest.mark.parametrize(
    "recorded, origin, expected",
    [
        ({"github_repo_name": "from-name", "github_repo_url": "https://github.com/O/from-url"},
         "from-origin", "from-name"),
        ({"github_repo_name": "name-only"}, None, "name-only"),
        ({"github_repo_url": "https://github.com/O/from-url.git"}, "from-origin", "from-url"),
        ({"github_repo_url": "invalid"}, "from-origin", "from-origin"),
        ({}, "from-origin", "from-origin"),
        ({}, None, "idea_1"),
    ],
)
def test_runner_and_cli_choose_same_dataset(finished, tmp_path, use_github, recorded, origin, expected):
    ws, _ = finished
    if origin:
        init_repo(ws, f"git@github.com:O/{origin}.git")
    metadata = {**recorded, "local_workspace": str(ws)}
    api = FakeHfApi()
    runner = make_runner(tmp_path, api=api, metadata=metadata, use_github=use_github)
    if use_github:
        runner.github_manager.github.get_repo.return_value.private = True
    url = f"https://github.com/O/{origin}" if use_github and origin else None

    runner._publish_hf_dataset("idea_1", ws, url, "Study")
    assert hf_upload.main(["idea_1"], api=api, idea_manager=runner.idea_manager) == 0
    assert api.created == [(f"alice/{expected}", True)] * 2


@pytest.mark.parametrize("org", [None, "ChicagoHAI"])
def test_runner_partial_upload_retry_preserves_destination(finished, monkeypatch, capsys, org):
    ws, ideas = finished
    monkeypatch.setattr(hf, "UPLOAD_BATCH_SIZE", 1)
    write(ws / "results/more.json", "{}")
    api = FakeHfApi(fail_commit_at=2)
    runner = make_runner(ws.parent, api=api, collection="Research runs")
    runner.idea_manager = ideas
    runner.hf_manager = hf.HuggingFaceManager(api=api, org_name=org)

    upload = runner._publish_hf_dataset("idea_1", ws, None, "Study")
    repo_id = f"{org or 'alice'}/study-ab12-claude"
    assert upload["status"] == "partial"
    assert upload["repo_id"] == repo_id
    retry = shlex.split(capsys.readouterr().out.split("Retry: ")[-1].strip())
    assert retry[:3] == ["./neurico", "hf-upload", "idea_1"]
    assert "--private" in retry

    # A new environment default and a public remote must not redirect the retry.
    monkeypatch.setenv("HF_ORG", "" if org else "ChicagoHAI")
    init_repo(ws, "https://github.com/ChicagoHAI/study-ab12-claude.git")
    api.fail_commit_at = None
    assert hf_upload.main(retry[2:], api=api, idea_manager=ideas, github_lookup=lambda *_: False) == 0
    assert api.created == [(repo_id, True)] * 2
    assert {commit[0] for commit in api.commits} == {repo_id}
    assert set(api.uploaded_paths()) == {"results/metrics.json", "results/more.json", "README.md"}
    assert api.created_collections == [("Research runs", org or "alice", True)]


def test_cli_retry_keeps_override_and_rechecks_public_visibility(finished, monkeypatch, capsys):
    ws, ideas = finished
    ws = ws.rename(ws.parent / "Study with spaces")
    init_repo(ws, "https://github.com/ChicagoHAI/study-ab12-claude.git")
    monkeypatch.setattr(hf, "UPLOAD_BATCH_SIZE", 1)
    write(ws / "results/more.json", "{}")
    api = FakeHfApi(fail_commit_at=2)
    args = [str(ws), "--repo-name", "Custom dataset", "--public"]
    assert hf_upload.main(args, api=api, idea_manager=ideas) == 1
    retry = shlex.split(capsys.readouterr().err.split("Retry: ")[-1].strip())
    assert retry[:3] == ["./neurico", "hf-upload", str(ws)]
    assert "--public" not in retry and "--private" not in retry

    api.fail_commit_at = None
    lookup = Mock(return_value=True)
    assert hf_upload.main(retry[2:], api=api, idea_manager=ideas, github_lookup=lookup) == 1
    lookup.assert_called_once_with("ChicagoHAI", "study-ab12-claude")
    assert api.created == [("alice/Custom-dataset", False), ("alice/Custom-dataset", True)]
    assert len(api.commits) == 1


def test_hf_upload_by_path_uses_remote_without_leaking_token(finished, capsys):
    ws, _ = finished
    ideas = FakeIdeaManager(ws.parent / "other.yaml", {"idea": {}})
    ideas.get_idea = lambda idea_id: None
    remote_token = "ghp_" + "c" * 36
    subprocess.run(["git", "init", "-q", str(ws)], check=True)
    subprocess.run(
        ["git", "-C", str(ws), "remote", "add", "origin",
         f"https://{remote_token}@github.com/Org/remote-name.git"],
        check=True,
    )
    lookup = Mock(return_value=None)
    api = FakeHfApi()
    code = hf_upload.main([str(ws)], api=api, idea_manager=ideas, github_lookup=lookup)
    assert code == 0
    lookup.assert_called_once_with("Org", "remote-name")
    assert api.created == [("alice/remote-name", True)]  # unknown visibility -> private
    out = capsys.readouterr().out
    assert remote_token not in out
    assert "https://github.com/Org/remote-name" in out


@pytest.mark.parametrize("flag, expected", [("--private", True), ("--public", False)])
def test_hf_upload_visibility_override(finished, flag, expected):
    ws, ideas = finished
    init_repo(ws, "https://github.com/OtherOwner/fork.git")
    lookup = Mock()
    api = FakeHfApi()
    assert hf_upload.main(["idea_1", flag], api=api, idea_manager=ideas, github_lookup=lookup) == 0
    lookup.assert_not_called()
    assert api.created[0][1] is expected


def test_hf_upload_dry_run_needs_no_token_or_hub(finished, monkeypatch, capsys):
    _, ideas = finished
    monkeypatch.delenv("HF_TOKEN")
    api = FakeHfApi()
    code = hf_upload.main(["idea_1", "--dry-run"], api=api, idea_manager=ideas)
    assert code == 0
    assert api.created == []
    out = capsys.readouterr().out
    assert "+ results/metrics.json" in out
    assert "## Source datasets" in out


def test_hf_upload_requires_token(finished, monkeypatch):
    _, ideas = finished
    monkeypatch.delenv("HF_TOKEN")
    assert hf_upload.main(["idea_1"], api=FakeHfApi(), idea_manager=ideas) == 1


def test_hf_upload_failure_exits_nonzero_without_token(finished, capsys):
    _, ideas = finished
    api = FakeHfApi(fail_commit=True)
    assert hf_upload.main(["idea_1"], api=api, idea_manager=ideas) == 1
    captured = capsys.readouterr()
    assert "hf_" + "a" * 34 not in captured.err + captured.out


def test_hf_upload_unknown_target(finished):
    _, ideas = finished
    ideas.get_idea = lambda idea_id: None
    assert hf_upload.main(["missing"], api=FakeHfApi(), idea_manager=ideas) == 1


# ---------------------------------------------------------------------------
# docker/run.sh
# ---------------------------------------------------------------------------

RUN_SH = ROOT / "docker" / "run.sh"


def _bash(script: str, tmp_path: Path) -> str:
    env = {**os.environ, "HOME": str(tmp_path)}
    completed = subprocess.run(
        ["bash", "-c", f'source "{RUN_SH}"\n{script}'],
        capture_output=True, text=True, env=env, cwd=tmp_path, timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout


def test_run_sh_syntax():
    subprocess.run(["bash", "-n", str(RUN_SH)], check=True)


@pytest.mark.parametrize("entry", ["HF_COLLECTION=Old\n", "# HF_COLLECTION=Old\n", ""])
@pytest.mark.parametrize("title", [
    "Research & Development",
    "Research | Development",
    r"Research\Development",
    "NeuriCo runs",
    r"R&D | results\new\1",
])
def test_config_preserves_collection_title(tmp_path, entry, title):
    env_file = tmp_path / ".env"
    env_file.write_text(f"HF_ORG=Team\n{entry}", encoding="utf-8")

    status = _bash(
        'PROJECT_ROOT="$PWD"\n'
        f"config_set_env HF_COLLECTION {shlex.quote(title)}\n"
        "GREEN= NC= format_status HF_COLLECTION false",
        tmp_path,
    )

    assert status == f"[SET: {title}]\n"
    assert env_file.read_text(encoding="utf-8") == f"HF_ORG=Team\nHF_COLLECTION={title}\n"


@pytest.mark.parametrize("flags", [
    ["--submit", "--no-github"],
    ["--submit", "--run", "--hf-dataset", "--hf-collection", "Runs"],
    ["--submit", "--run", "--hf-dataset", "--hf-org", "MyOrg", "--hf-collection", "NeuriCo runs"],
    ["--submit", "--run", "--hf-dataset", "--hf-collection=NeuriCo runs"],
])
def test_fetch_preserves_arguments(tmp_path, flags):
    args = ["https://ideahub.example.com/idea/123", *flags]
    out = _bash(
        "ensure_directories() { :; }; check_env_file() { :; }; warn_if_outdated() { :; }\n"
        "get_gpu_flags() { echo '--gpus all'; }; get_user_flags() { :; }\n"
        "get_cli_credential_mounts() { echo '-v \"/tmp/test mount:/config:ro\"'; }\n"
        "get_workspace_dir() { echo '/tmp/test workspace'; }; get_tty_flag() { echo -i; }\n"
        'docker() { printf "ARG:%s\\n" "$@"; }\n'
        f"cmd_fetch {shlex.join(args)}\n",
        tmp_path,
    )
    argv = [line[4:] for line in out.splitlines() if line.startswith("ARG:")]
    assert argv[argv.index("/app/src/cli/fetch_from_ideahub.py") + 1:] == args
    assert argv[argv.index("--gpus") + 1] == "all"
    assert "/tmp/test mount:/config:ro" in argv
    assert "/tmp/test workspace:/workspaces" in argv


def test_hf_upload_container_target(tmp_path):
    ws_root = tmp_path / "workspaces"
    (ws_root / "run-a").mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    out = _bash(
        f'hf_upload_container_target "{ws_root}/run-a" "{ws_root}"\n'
        f'hf_upload_container_target "{elsewhere}" "{ws_root}"\n'
        f'hf_upload_container_target idea_1 "{ws_root}"\n',
        tmp_path,
    )
    assert out.splitlines() == ["/workspaces/run-a", str(elsewhere), "idea_1"]


@pytest.mark.parametrize("command", ["cmd_submit", "cmd_submit_local"])
@pytest.mark.parametrize("no_github", [True, False])
@pytest.mark.parametrize("hf_dataset", [True, False])
def test_submit_run_preserves_github_choice(tmp_path, command, no_github, hf_dataset):
    idea = write(tmp_path / "idea.yaml", "idea: {}\n")
    flags = ["--run"]
    if command == "cmd_submit_local":
        flags.append("--submit")
    if no_github:
        flags.append("--no-github")
    if hf_dataset:
        flags.append("--hf-dataset")

    out = _bash(
        "ensure_directories() { :; }; check_env_file() { :; }; warn_if_outdated() { :; }\n"
        "get_gpu_flags() { :; }; get_user_flags() { :; }; get_cli_credential_mounts() { :; }\n"
        "get_workspace_dir() { echo /tmp/ws; }; get_tty_flag() { :; }\n"
        'docker() { echo "SUBMIT: $*"; echo "Idea ID: idea_9"; '
        'echo "Idea submitted successfully: idea_9"; }\n'
        'cmd_run() { echo "RUN: $*"; }\n'
        f'{command} "{idea}" {" ".join(flags)}\n',
        tmp_path,
    )
    submit = next(line.split() for line in out.splitlines() if line.startswith("SUBMIT:"))
    run = next(line.split() for line in out.splitlines() if line.startswith("RUN:"))
    assert submit.count("--no-github") == int(no_github)
    assert run.count("--no-github") == int(no_github)
    assert run.count("--hf-dataset") == int(hf_dataset)


def test_submit_run_forwards_hf_flags_to_runner(tmp_path):
    idea = write(tmp_path / "idea.yaml", "idea: {}\n")
    out = _bash(
        "ensure_directories() { :; }; check_env_file() { :; }; warn_if_outdated() { :; }\n"
        "get_gpu_flags() { :; }; get_user_flags() { :; }; get_cli_credential_mounts() { :; }\n"
        "get_workspace_dir() { echo /tmp/ws; }; get_tty_flag() { :; }\n"
        'docker() { echo "SUBMIT_ARGS: ${*: -3}"; echo "Idea ID: idea_9"; }\n'
        'cmd_run() { printf "RUN:"; printf " [%s]" "$@"; echo; }\n'
        f'cmd_submit "{idea}" --run --hf-dataset --hf-org MyOrg '
        '--hf-collection "NeuriCo runs" --no-hash\n',
        tmp_path,
    )
    run_line = next(line for line in out.splitlines() if line.startswith("RUN:"))
    assert run_line == (
        "RUN: [idea_9] [--provider] [claude] [--hf-dataset] [--hf-org] [MyOrg] "
        "[--hf-collection] [NeuriCo runs]"
    )
    submit_line = next(line for line in out.splitlines() if line.startswith("SUBMIT_ARGS"))
    assert "--hf" not in submit_line and "--no-hash" in submit_line
