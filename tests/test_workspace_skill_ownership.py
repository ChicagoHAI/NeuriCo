"""Workspace setup and AutoResearch checkpoints leave the user's own skills alone."""

import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

import core.runner as runner_module  # noqa: E402
from core.autoresearch import CheckpointManager  # noqa: E402

PROVIDER_ROOTS = (".claude", ".codex", ".agents")


def _make_runner(project_root: Path):
    runner = object.__new__(runner_module.ResearchRunner)
    runner.project_root = project_root
    return runner


def _bundled_skills(tmp_path: Path) -> Path:
    project_root = tmp_path / "project"
    skills = project_root / "templates" / "skills"
    (skills / "data-analysis").mkdir(parents=True)
    (skills / "data-analysis" / "SKILL.md").write_text(
        "Run {{ research_python_path }} analysis.py\n", encoding="utf-8"
    )
    (skills / "data-analysis" / "scripts").mkdir()
    (skills / "data-analysis" / "scripts" / "helper.py").write_text("print(1)\n")
    (skills / "dsi-slurm").mkdir()
    (skills / "dsi-slurm" / "SKILL.md").write_text("cluster\n", encoding="utf-8")
    return project_root


def test_existing_user_skill_folder_is_skipped_and_logged(tmp_path, capsys):
    project_root = _bundled_skills(tmp_path)
    work_dir = tmp_path / "workspace"
    user_skill = work_dir / ".agents" / "skills" / "data-analysis"
    user_skill.mkdir(parents=True)
    (user_skill / "custom.md").write_text("my notes\n", encoding="utf-8")

    _make_runner(project_root)._copy_workspace_resources(work_dir)

    assert (user_skill / "custom.md").read_text(encoding="utf-8") == "my notes\n"
    assert not (user_skill / "SKILL.md").exists()
    output = capsys.readouterr().out
    assert "Skipped 1 existing skill folder(s) in .agents/skills/" in output
    assert "data-analysis" in output
    # Providers without a user folder still get the rendered bundled copy.
    copied = work_dir / ".claude" / "skills" / "data-analysis" / "SKILL.md"
    assert copied.read_text(encoding="utf-8") == "Run .venv/bin/python analysis.py\n"


def test_rerun_refreshes_neurico_copy_but_keeps_user_added_files(tmp_path, capsys):
    project_root = _bundled_skills(tmp_path)
    work_dir = tmp_path / "workspace"
    runner = _make_runner(project_root)
    runner._copy_workspace_resources(work_dir)

    managed = work_dir / ".codex" / "skills" / "data-analysis"
    (managed / "user-extra.md").write_text("keep me\n", encoding="utf-8")
    source = project_root / "templates" / "skills" / "data-analysis"
    (source / "SKILL.md").write_text("v2\n", encoding="utf-8")
    (source / "scripts" / "helper.py").unlink()

    runner._copy_workspace_resources(work_dir)

    assert (managed / "SKILL.md").read_text(encoding="utf-8") == "v2\n"
    assert not (managed / "scripts" / "helper.py").exists()
    assert (managed / "user-extra.md").read_text(encoding="utf-8") == "keep me\n"
    assert "Skipped" not in capsys.readouterr().out


def test_unselected_compute_skill_removes_only_neurico_copy(tmp_path):
    project_root = _bundled_skills(tmp_path)
    work_dir = tmp_path / "workspace"
    runner = _make_runner(project_root)
    user_slurm = work_dir / ".agents" / "skills" / "dsi-slurm"
    user_slurm.mkdir(parents=True)
    (user_slurm / "SKILL.md").write_text("my cluster notes\n", encoding="utf-8")

    runner._copy_workspace_resources(work_dir, compute_backend="dsi-slurm")
    assert (work_dir / ".claude" / "skills" / "dsi-slurm" / "SKILL.md").is_file()

    runner._copy_workspace_resources(work_dir, compute_backend="local")

    assert not (work_dir / ".claude" / "skills" / "dsi-slurm").exists()
    assert (user_slurm / "SKILL.md").read_text(encoding="utf-8") == "my cluster notes\n"


def test_unmarked_copy_identical_to_bundled_skill_stays_user_owned(tmp_path, capsys):
    project_root = _bundled_skills(tmp_path)
    work_dir = tmp_path / "workspace"
    legacy = work_dir / ".agents" / "skills" / "data-analysis"
    (legacy / "scripts").mkdir(parents=True)
    (legacy / "SKILL.md").write_text("Run .venv/bin/python analysis.py\n", encoding="utf-8")
    (legacy / "scripts" / "helper.py").write_text("print(1)\n")

    _git(work_dir, "init", "-q")
    _git(work_dir, "config", "user.name", "Test")
    _git(work_dir, "config", "user.email", "test@example.invalid")
    _git(work_dir, "add", "-A")
    _git(work_dir, "commit", "-q", "-m", "user baseline")
    runner = _make_runner(project_root)
    runner._copy_workspace_resources(work_dir)
    assert "Skipped" in capsys.readouterr().out

    source = project_root / "templates" / "skills" / "data-analysis" / "SKILL.md"
    source.write_text("v2\n", encoding="utf-8")
    runner._copy_workspace_resources(work_dir)
    (work_dir / "main.py").write_text("pass\n")
    checkpoint = CheckpointManager(work_dir).create_checkpoint("update")
    tracked = f"{checkpoint.sha}:.agents/skills/data-analysis/SKILL.md"
    assert _git(work_dir, "show", tracked) == "Run .venv/bin/python analysis.py\n"


def test_refresh_preserves_local_edits_and_new_name_collisions(tmp_path):
    project = _bundled_skills(tmp_path)
    work = tmp_path / "workspace"
    runner = _make_runner(project)
    runner._copy_workspace_resources(work)
    dest = work / ".agents/skills/data-analysis"
    (dest / "SKILL.md").write_text("my edits")
    (dest / "notes.txt").write_text("personal notes")
    (project / "templates/skills/data-analysis/notes.txt").write_text("bundle notes")
    for _ in range(2):
        runner._copy_workspace_resources(work)
        assert (dest / "SKILL.md").read_text() == "my edits"
        assert (dest / "notes.txt").read_text() == "personal notes"


def _git(work_dir: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=work_dir, check=True, capture_output=True, text=True
    ).stdout


def test_checkpoint_keeps_git_tracked_user_skill(tmp_path):
    project_root = _bundled_skills(tmp_path)
    work_dir = tmp_path / "workspace"
    work_dir.mkdir()
    _git(work_dir, "init", "-q")
    _git(work_dir, "config", "user.name", "Test")
    _git(work_dir, "config", "user.email", "test@example.invalid")
    (work_dir / "main.py").write_text("print('v1')\n", encoding="utf-8")
    user_skill = work_dir / ".agents" / "skills" / "my-skill" / "SKILL.md"
    user_skill.parent.mkdir(parents=True)
    user_skill.write_text("my skill v1\n", encoding="utf-8")
    _git(work_dir, "add", "-A")
    _git(work_dir, "commit", "-q", "-m", "user baseline")

    _make_runner(project_root)._copy_workspace_resources(work_dir)
    manager = CheckpointManager(work_dir)
    (work_dir / "main.py").write_text("print('v2')\n", encoding="utf-8")
    user_skill.write_text("my skill v2\n", encoding="utf-8")
    checkpoint = manager.create_checkpoint("checkpoint")

    tracked = _git(work_dir, "ls-tree", "-r", "--name-only", checkpoint.sha).splitlines()
    assert ".agents/skills/my-skill/SKILL.md" in tracked
    assert _git(work_dir, "show", f"{checkpoint.sha}:.agents/skills/my-skill/SKILL.md") == (
        "my skill v2\n"
    )
    # NeuriCo's own skill copies stay out of the checkpoint.
    assert not any("data-analysis" in path for path in tracked)
    assert "D  .agents/skills/my-skill/SKILL.md" not in _git(work_dir, "status", "--short")


def test_checkpoint_drops_tracked_neurico_skill_copies(tmp_path):
    project_root = _bundled_skills(tmp_path)
    work_dir = tmp_path / "workspace"
    work_dir.mkdir()
    _git(work_dir, "init", "-q")
    _git(work_dir, "config", "user.name", "Test")
    _git(work_dir, "config", "user.email", "test@example.invalid")
    (work_dir / "main.py").write_text("print('v1')\n", encoding="utf-8")
    _make_runner(project_root)._copy_workspace_resources(work_dir)
    # Even an explicitly staged local skill with a quoted Git path stays local.
    local = work_dir / ".agents/skills/本地/SKILL.md"
    local.parent.mkdir()
    local.write_text("personal")
    # A legacy run committed NeuriCo's skill copy before checkpoint excludes.
    _git(work_dir, "add", "-A")
    _git(work_dir, "reset", "--", str(local))
    _git(work_dir, "commit", "-q", "-m", "legacy commit with skill copies")
    _git(work_dir, "add", "-f", str(local))

    manager = CheckpointManager(work_dir)
    (work_dir / "main.py").write_text("print('v2')\n", encoding="utf-8")
    checkpoint = manager.create_checkpoint("checkpoint")

    tracked = _git(work_dir, "ls-tree", "-r", "--name-only", checkpoint.sha).splitlines()
    assert "main.py" in tracked
    assert not any(path.startswith((".agents/", ".claude/", ".codex/")) for path in tracked)
    assert (work_dir / ".agents" / "skills" / "data-analysis" / "SKILL.md").is_file()
