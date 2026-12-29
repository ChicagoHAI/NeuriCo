"""Hugging Face dataset publication with a fake Hub client (no network)."""

import bz2
import gzip
import io
import lzma
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from core import huggingface_manager as hf  # noqa: E402
from core import runner as runner_module  # noqa: E402
from core.huggingface_manager import (  # noqa: E402
    HuggingFaceManager,
    add_dataset_link_to_readme,
    build_dataset_card,
    dataset_private_for_run,
    dataset_repo_name_for_run,
    find_source_datasets,
    github_repo_from_remote,
    plan_run_upload,
    sanitize_dataset_repo_name,
    summarize_markdown,
)

HF_TOKEN = "hf_" + "a" * 34


class FakeHfApi:
    """Records Hub calls; mirrors the HfApi methods NeuriCo uses."""

    def __init__(self, *, user="alice", orgs=("ChicagoHAI",), existing_private=None,
                 collections=(), fail_commit=False, fail_collection=False,
                 fail_commit_at=None):
        self.user = user
        self.orgs = list(orgs)
        self.existing_private = existing_private
        self.collections = [SimpleNamespace(title=t, slug=f"{user}/{t}-123") for t in collections]
        self.fail_commit = fail_commit
        self.fail_commit_at = fail_commit_at  # 1-based commit number that fails
        self.fail_collection = fail_collection
        self.created = []
        self.commits = []
        self.created_collections = []
        self.collection_items = []
        self.private = {}

    def whoami(self):
        return {"name": self.user, "orgs": [{"name": org} for org in self.orgs]}

    def create_repo(self, repo_id, *, repo_type, private, exist_ok):
        assert repo_type == "dataset" and exist_ok is True
        self.created.append((repo_id, private))
        self.private.setdefault(
            repo_id, private if self.existing_private is None else self.existing_private
        )
        return f"https://huggingface.co/datasets/{repo_id}"

    def repo_info(self, repo_id, *, repo_type):
        return SimpleNamespace(private=self.private[repo_id])

    def create_commit(self, *, repo_id, repo_type, operations, commit_message):
        if self.fail_commit or self.fail_commit_at == len(self.commits) + 1:
            raise RuntimeError(f"upload failed with token {HF_TOKEN}")
        self.commits.append((repo_id, list(operations), commit_message))

    def list_collections(self, *, owner, limit):
        if self.fail_collection:
            raise RuntimeError("collections unavailable")
        return [c for c in self.collections if c.slug.startswith(f"{owner}/")] or [
            c for c in self.collections
        ]

    def create_collection(self, *, title, namespace, private, exists_ok):
        collection = SimpleNamespace(title=title, slug=f"{namespace}/{title.replace(' ', '-')}-1")
        self.created_collections.append((title, namespace, private))
        self.collections.append(collection)
        return collection

    def add_collection_item(self, slug, *, item_id, item_type, exists_ok):
        self.collection_items.append((slug, item_id, item_type))

    # helpers
    def uploaded_paths(self):
        return [op[0] for _, ops, _ in self.commits for op in ops]

    def card(self):
        for _, ops, _ in self.commits:
            for path, content in ops:
                if path == "README.md":
                    return content.decode("utf-8")
        return None


@pytest.fixture(autouse=True)
def fake_operations(monkeypatch):
    # (path_in_repo, content) tuples instead of huggingface_hub objects.
    monkeypatch.setattr(hf, "_commit_operation", lambda path, content: (path, content))
    monkeypatch.setenv("HF_TOKEN", HF_TOKEN)
    # Never reach GitHub: tests that need a visibility answer inject one.
    monkeypatch.setattr(hf, "github_visibility", lambda owner, name: None, raising=False)


def write(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def init_repo(path: Path, remote: str) -> Path:
    """Make ``path`` the top level of a git repository with ``origin``."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", remote], check=True)
    return path


@pytest.fixture
def workspace(tmp_path):
    """A workspace shaped like a real run: third-party downloads plus run output."""
    ws = tmp_path / "ws"
    write(ws / "README.md", "# My Study\n\nThis study shows that agents coordinate.\n\n## More\n\ntext\n")
    write(ws / "resources.md", "Used `huggingface:nvidia/Open-SWE-Traces` for traces.\n")
    write(ws / "results" / "metrics.json", '{"acc": 1}')
    write(ws / "results" / "nested" / "scores.csv", "a,b\n1,2\n")
    write(ws / "results" / "model.pt", "weights")
    write(ws / "results" / ".env", "SECRET=1")
    write(ws / "results" / "__pycache__" / "x.json", "{}")
    write(ws / "results" / "leak.json", f'{{"token": "{HF_TOKEN}"}}')
    d = ws / "datasets"
    write(d / "README.md",
          "## OpenThoughts\nSource: huggingface:open-thoughts/OpenThoughts-114k\n"
          "```python\nhf_hub_download(\"nebius/SWE-rebench\", \"x.parquet\")\n```\n"
          "Stored in `shards_v2/`.\n")
    write(d / ".gitignore", "*\n")
    # Downloaded via hf_hub_download(local_dir=...)
    write(d / "openthoughts" / "data.parquet")
    write(d / "openthoughts" / ".cache" / "huggingface" / "download" / "data.parquet.metadata")
    # Named after a source
    write(d / "open_swe_traces" / "shard.jsonl")
    # Documented as a download path in datasets/README.md
    write(d / "shards_v2" / "part.parquet")
    # Own README names a source
    write(d / "other" / "README.md", "From huggingface:org/other-data")
    write(d / "other" / "x.json")
    # Staged local resources
    write(d / "local" / "user.csv")
    # Third-party samples
    write(d / "samples.json", "[]")
    write(d / "archive.zip", "zip")
    # Run-created
    write(d / "generated" / "pairs.jsonl", '{"a": 1}\n')
    write(d / "generated" / "samples" / "s.json", "[]")
    write(d / "generated" / ".env.local", "X=1")
    write(d / "synthetic_eval.csv", "q,a\n")
    return ws


# ---------------------------------------------------------------------------
# Selection and card
# ---------------------------------------------------------------------------

def test_plan_selects_only_run_owned_data(workspace):
    plan = plan_run_upload(workspace, title="My Study")
    assert sorted(plan.repo_paths) == [
        "datasets/generated/pairs.jsonl",
        "datasets/synthetic_eval.csv",
        "results/metrics.json",
        "results/nested/scores.csv",
    ]
    skipped = dict(plan.skipped)
    assert "downloaded (contains a Hugging Face download cache)" == skipped["datasets/openthoughts/"]
    assert skipped["datasets/open_swe_traces/"].startswith("downloaded (matches source")
    assert "documented" in skipped["datasets/shards_v2/"]
    assert "README names" in skipped["datasets/other/"]
    assert skipped["datasets/local/"] == "user-provided local resources"
    assert skipped["datasets/samples.json"] == "third-party samples"
    assert skipped["datasets/generated/samples/"] == "third-party samples"
    assert "archive" in skipped["datasets/archive.zip"]
    assert skipped["datasets/README.md"].startswith("download notes")
    assert skipped["results/model.pt"] == "not a data file"
    assert skipped["results/.env"] == "environment/secrets file"
    assert skipped["results/__pycache__/"] == "hidden or cache directory"
    assert skipped["results/leak.json"] == "contains a credential"
    assert skipped["datasets/generated/.env.local"] == "environment/secrets file"
    assert skipped["datasets/.gitignore"] == "hidden file or directory"


def test_hf_cache_at_datasets_root_excludes_all_of_datasets(tmp_path):
    write(tmp_path / "datasets" / ".cache" / "huggingface" / "x")
    write(tmp_path / "datasets" / "mine.json")
    write(tmp_path / "results" / "r.json")
    plan = plan_run_upload(tmp_path)
    assert plan.repo_paths == ["results/r.json"]
    assert plan.skipped[0][0] == "datasets/"


def test_hidden_cache_and_symlinks_are_skipped(tmp_path):
    write(tmp_path / "results" / ".hidden" / "a.json")
    write(tmp_path / "results" / "models--org--m" / "b.json")
    outside = write(tmp_path / "secret.json", "{}")
    (tmp_path / "results").joinpath("link.json").symlink_to(outside)
    write(tmp_path / "results" / "keep.jsonl.gz")
    plan = plan_run_upload(tmp_path)
    assert plan.repo_paths == ["results/keep.jsonl.gz"]
    skipped = dict(plan.skipped)
    assert skipped["results/.hidden/"] == "hidden or cache directory"
    assert skipped["results/models--org--m/"] == "Hugging Face cache directory"
    assert skipped["results/link.json"] == "symlink outside the directory"


@pytest.mark.parametrize("external", [True, False])
def test_linked_readme_is_neither_quoted_nor_modified(tmp_path, external):
    ws = tmp_path / "study"
    write(ws / "results/metrics.json", "{}")
    target = write((tmp_path if external else ws) / "template.md", "Unrelated project notes.\n")
    readme = ws / "README.md"
    readme.symlink_to(target)
    write(ws / "REPORT.md", "Summary from this run.\n")

    api = FakeHfApi()
    runner = make_runner(tmp_path, api=api, use_github=True)
    runner.github_manager.commit_and_push.return_value = False
    runner._finalize_research(
        "idea_1", ws, "https://github.com/O/study", "My Study", "claude", True
    )

    assert runner.hf_dataset_upload["status"] == "uploaded"
    assert "Summary from this run." in api.card()
    assert "Unrelated project notes." not in api.card()
    assert readme.is_symlink()
    assert target.read_text() == "Unrelated project notes.\n"


def test_linked_documentation_cannot_supply_descriptions_or_sources(tmp_path):
    ws = tmp_path / "study"
    write(ws / "datasets/generated/rows.csv", "a,b\n")
    notes = write(tmp_path / "notes.md", "Unrelated source huggingface:other/project\n")
    for name in ("REPORT.md", "resources.md", "datasets/README.md"):
        (ws / name).symlink_to(notes)

    plan = plan_run_upload(ws)

    assert plan.sources == []
    assert "other/project" not in plan.card
    assert plan.repo_paths == ["datasets/generated/rows.csv"]


@pytest.mark.parametrize("external", [True, False])
def test_linked_datasets_directory_cannot_supply_sources(tmp_path, external):
    ws = tmp_path / "study"
    write(ws / "results/metrics.json", "{}")
    target = (tmp_path if external else ws) / "other"
    write(target / "README.md", "huggingface:other/project")
    (ws / "datasets").symlink_to(target, target_is_directory=True)

    plan = plan_run_upload(ws)

    assert plan.sources == []
    assert plan.repo_paths == ["results/metrics.json"]


def test_nested_linked_readme_is_skipped_as_documentation_and_data(tmp_path):
    dataset = tmp_path / "datasets/generated"
    write(dataset / "rows.csv", "a,b\n")
    notes = write(dataset / ".notes", "huggingface:other/project")
    (dataset / "README.md").symlink_to(notes)

    plan = plan_run_upload(tmp_path)

    assert plan.repo_paths == ["datasets/generated/rows.csv"]
    assert "datasets/generated/README.md" in dict(plan.skipped)


def test_readme_link_loop_is_skipped(tmp_path):
    readme = tmp_path / "README.md"
    readme.symlink_to(readme)
    write(tmp_path / "REPORT.md", "Summary from this run.\n")

    assert "Summary from this run." in plan_run_upload(tmp_path).card
    assert not add_dataset_link_to_readme(tmp_path, "o/r", "https://h/o/r")


def test_source_detection_patterns():
    text = (
        "huggingface:open-thoughts/OpenThoughts-114k, "
        "hf_hub_download(repo_id='nvidia/Open-SWE-Traces', filename='a') "
        'load_dataset("nebius/SWE-rebench") '
        "https://huggingface.co/datasets/org/x. huggingface:open-thoughts/OpenThoughts-114k"
    )
    assert find_source_datasets(text) == [
        "open-thoughts/OpenThoughts-114k",
        "nvidia/Open-SWE-Traces",
        "nebius/SWE-rebench",
        "org/x",
    ]


def test_card_lists_sources_description_and_files(workspace):
    plan = plan_run_upload(
        workspace,
        title="My Study",
        hypothesis="Agents coordinate.",
        github_url="https://github.com/ChicagoHAI/my-study",
    )
    card = plan.card
    front = yaml.safe_load(card.split("---")[1])
    assert front["license"] == "other"
    assert "neurico" in front["tags"]
    assert front["pretty_name"] == "My Study"
    assert front["source_datasets"] == [
        "open-thoughts/OpenThoughts-114k",
        "nebius/SWE-rebench",
        "nvidia/Open-SWE-Traces",
    ]
    assert "## Source datasets" in card
    assert "(https://huggingface.co/datasets/nvidia/Open-SWE-Traces)" in card
    assert "This study shows that agents coordinate." in card
    assert "## More" not in card  # workspace README is summarized, not copied
    assert "**Hypothesis:** Agents coordinate." in card
    assert "https://github.com/ChicagoHAI/my-study" in card
    assert "- `results/metrics.json`" in card
    assert "Generated by NeuriCo" in card


def test_card_without_sources_or_github_and_long_listing():
    files = [(f"results/{i}.json", 10) for i in range(60)]
    card = build_dataset_card(title=None, files=files)
    assert "source_datasets" not in card
    assert "No Hugging Face source datasets were detected." in card
    assert "This run was not published to GitHub." in card
    assert "... and 10 more files" in card


def test_summary_prefers_abstract():
    text = "---\na: 1\n---\n# T\n\n| table |\n\n## Abstract\n\nThe abstract.\n\nBody."
    assert summarize_markdown(text) == "The abstract."


# ---------------------------------------------------------------------------
# Names, remotes and visibility
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw, expected",
    [
        ("llm-theory-of-mind-a3f2-claude", "llm-theory-of-mind-a3f2-claude"),
        ("My Idea: v2!", "My-Idea-v2"),
        ("--a..b--c__", "a-b-c"),
        ("", "neurico-dataset"),
        ("!!!", "neurico-dataset"),
        ("x" * 120, "x" * 96),
    ],
)
def test_sanitize_dataset_repo_name(raw, expected):
    assert sanitize_dataset_repo_name(raw) == expected


def test_repo_name_falls_back_to_idea_or_workspace(tmp_path):
    ws = tmp_path / "Study files"
    ws.mkdir()
    assert dataset_repo_name_for_run("idea 1", {}, ws) == "idea-1"
    assert dataset_repo_name_for_run(None, {}, ws) == "Study-files"


@pytest.mark.parametrize(
    "github_private, expected", [(True, True), (False, False), (None, True)]
)
def test_visibility_follows_github(github_private, expected):
    assert dataset_private_for_run(github_private) is expected


@pytest.mark.parametrize(
    "remote, expected",
    [
        ("https://ghp_secret@github.com/Org/repo.git", ("Org", "repo")),
        ("https://x-access-token:abc@github.com/Org/repo", ("Org", "repo")),
        ("git@github.com:Org/repo.git", ("Org", "repo")),
        ("ssh://git@github.com/Org/repo", ("Org", "repo")),
        ("https://gitlab.com/Org/repo", None),
        ("", None),
    ],
)
def test_github_repo_from_remote_strips_credentials(remote, expected):
    assert github_repo_from_remote(remote) == expected


# ---------------------------------------------------------------------------
# Hub client
# ---------------------------------------------------------------------------

def test_manager_requires_token(monkeypatch):
    monkeypatch.delenv("HF_TOKEN")
    with pytest.raises(ValueError, match="HF_TOKEN"):
        HuggingFaceManager(api=FakeHfApi())


def test_org_and_personal_namespaces():
    assert HuggingFaceManager(org_name="ChicagoHAI", api=FakeHfApi()).namespace == "ChicagoHAI"
    personal = HuggingFaceManager(api=FakeHfApi())
    assert personal.namespace == "alice" and personal.use_personal_account
    with pytest.raises(ValueError, match="not a member of organization 'NotMine'"):
        HuggingFaceManager(org_name="NotMine", api=FakeHfApi())


def test_publish_uploads_under_relative_paths_with_card(workspace):
    api = FakeHfApi()
    manager = HuggingFaceManager(org_name="ChicagoHAI", api=api)
    result = manager.publish_run(workspace, "my study", private=True, title="My Study")
    assert result["status"] == "uploaded"
    assert result["repo_id"] == "ChicagoHAI/my-study"
    assert result["url"] == "https://huggingface.co/datasets/ChicagoHAI/my-study"
    assert result["private"] is True
    assert api.created == [("ChicagoHAI/my-study", True)]
    assert sorted(api.uploaded_paths()) == [
        "README.md",
        "datasets/generated/pairs.jsonl",
        "datasets/synthetic_eval.csv",
        "results/metrics.json",
        "results/nested/scores.csv",
    ]
    assert "## Source datasets" in api.card()
    assert "collection" not in result


def test_publish_batches_large_uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(hf, "UPLOAD_BATCH_SIZE", 2)
    for i in range(5):
        write(tmp_path / "results" / f"{i}.json")
    api = FakeHfApi()
    HuggingFaceManager(api=api).publish_run(tmp_path, "r", private=True)
    assert len(api.commits) == 3
    assert api.commits[-1][2].endswith("(part 3/3)")
    assert [p for p, _ in api.commits[-1][1]][-1] == "README.md"


def test_publish_skips_when_nothing_to_upload(tmp_path):
    api = FakeHfApi()
    write(tmp_path / "datasets" / "dl" / ".cache" / "huggingface" / "x")
    write(tmp_path / "datasets" / "dl" / "a.parquet")
    result = HuggingFaceManager(api=api).publish_run(tmp_path, "r", private=True)
    assert result["status"] == "skipped"
    assert api.created == [] and api.commits == []


def test_refuses_public_existing_repo_for_private_run(workspace):
    api = FakeHfApi(existing_private=False)
    with pytest.raises(RuntimeError, match="is public"):
        HuggingFaceManager(api=api).publish_run(workspace, "r", private=True)
    assert api.commits == []


def test_existing_private_repo_stays_private(workspace):
    api = FakeHfApi(existing_private=True)
    result = HuggingFaceManager(api=api).publish_run(workspace, "r", private=False)
    assert result["private"] is True


def test_collection_created_when_missing(workspace):
    api = FakeHfApi()
    result = HuggingFaceManager(org_name="ChicagoHAI", api=api).publish_run(
        workspace, "r", private=True, collection="NeuriCo runs"
    )
    assert api.created_collections == [("NeuriCo runs", "ChicagoHAI", True)]
    assert api.collection_items == [("ChicagoHAI/NeuriCo-runs-1", "ChicagoHAI/r", "dataset")]
    assert result["collection"] == {
        "status": "added",
        "title": "NeuriCo runs",
        "slug": "ChicagoHAI/NeuriCo-runs-1",
        "url": "https://huggingface.co/collections/ChicagoHAI/NeuriCo-runs-1",
    }


def test_existing_collection_reused(workspace):
    api = FakeHfApi(collections=("NeuriCo runs",))
    result = HuggingFaceManager(api=api).publish_run(
        workspace, "r", private=False, collection="neurico RUNS"
    )
    assert api.created_collections == []
    assert api.collection_items == [("alice/NeuriCo runs-123", "alice/r", "dataset")]
    assert result["collection"]["status"] == "added"


def test_collection_failure_is_non_fatal(workspace):
    api = FakeHfApi(fail_collection=True)
    result = HuggingFaceManager(api=api).publish_run(
        workspace, "r", private=True, collection="C"
    )
    assert result["status"] == "uploaded"
    assert result["collection"]["status"] == "failed"


@pytest.mark.parametrize(
    "repo_id, collection, expected_url",
    [
        ("alice/run", None, "https://huggingface.co/collections/alice/old"),
        ("alice/other", None, None),
        ("ChicagoHAI/run", {"status": "failed"}, None),
        (
            "alice/other",
            {"status": "added", "url": "https://huggingface.co/collections/alice/new"},
            "https://huggingface.co/collections/alice/new",
        ),
    ],
)
def test_record_hf_publication_on_republish(repo_id, collection, expected_url):
    metadata = {
        "hf_dataset_repo_id": "alice/run",
        "hf_collection_url": "https://huggingface.co/collections/alice/old",
    }
    result = {
        "repo_id": repo_id,
        "url": f"https://huggingface.co/datasets/{repo_id}",
        "private": True,
        "collection": collection,
    }

    hf.record_hf_publication(metadata, result)

    assert metadata["hf_dataset_repo_id"] == repo_id
    if expected_url is None:
        assert "hf_collection_url" not in metadata
    else:
        assert metadata["hf_collection_url"] == expected_url


def test_readme_link_is_idempotent(tmp_path):
    assert add_dataset_link_to_readme(tmp_path, "o/r", "https://h/o/r") is False
    write(tmp_path / "README.md", "# Title\n")
    assert add_dataset_link_to_readme(tmp_path, "o/r", "https://h/o/r") is True
    assert add_dataset_link_to_readme(tmp_path, "o/r", "https://h/o/r") is False
    assert add_dataset_link_to_readme(tmp_path, "o/r2", "https://h/o/r2") is True
    text = (tmp_path / "README.md").read_text()
    assert text.count(hf.README_LINK_START) == 1 and "o/r2" in text


# ---------------------------------------------------------------------------
# Runner integration
# ---------------------------------------------------------------------------

class FakeIdeaManager:
    def __init__(self, path: Path, idea: dict):
        self.path = path
        path.write_text(yaml.safe_dump(idea), encoding="utf-8")
        self.statuses = []

    def get_idea(self, idea_id):
        return yaml.safe_load(self.path.read_text(encoding="utf-8"))

    def get_idea_path(self, idea_id):
        return self.path

    def update_status(self, idea_id, status):
        self.statuses.append(status)


def make_runner(tmp_path, *, api=None, metadata=None, use_github=False, collection=""):
    runner = runner_module.ResearchRunner.__new__(runner_module.ResearchRunner)
    runner.idea_manager = FakeIdeaManager(
        tmp_path / "idea.yaml",
        {"idea": {"title": "My Study", "hypothesis": "H", "metadata": metadata or {}}},
    )
    runner.use_github = use_github
    runner.github_manager = Mock() if use_github else None
    runner.hf_dataset = api is not None
    runner.hf_collection = collection
    runner.hf_manager = HuggingFaceManager(api=api) if api is not None else None
    return runner


@pytest.mark.parametrize(
    "metadata, github_url, github_private, expected_private, expected_name",
    [
        ({"github_repo_url": "https://github.com/O/study-claude", "github_repo_private": True},
         "https://github.com/O/study-claude", True, True, "study-claude"),
        ({"github_repo_url": "https://github.com/O/study-claude", "github_repo_private": False},
         "https://github.com/O/study-claude", False, False, "study-claude"),
        ({}, None, None, True, "idea_1"),
    ],
)
def test_finalize_uploads_with_github_visibility_and_records_metadata(
    tmp_path, workspace,
    metadata, github_url, github_private, expected_private, expected_name,
):
    api = FakeHfApi()
    runner = make_runner(
        tmp_path, api=api, metadata=metadata, use_github=bool(github_url), collection="Runs"
    )
    if github_url:
        init_repo(workspace, github_url + ".git")
        runner.github_manager.github.get_repo.return_value = SimpleNamespace(private=github_private)
        runner.github_manager.commit_and_push.return_value = False
    runner._finalize_research("idea_1", workspace, github_url, "My Study", "claude", True)

    assert api.created == [(f"alice/{expected_name}", expected_private)]
    stored = yaml.safe_load((tmp_path / "idea.yaml").read_text())["idea"]["metadata"]
    assert stored["hf_dataset_repo_id"] == f"alice/{expected_name}"
    assert stored["hf_dataset_url"] == f"https://huggingface.co/datasets/alice/{expected_name}"
    assert stored["hf_dataset_private"] is expected_private
    assert stored["hf_collection_url"].startswith("https://huggingface.co/collections/alice/")
    assert runner.hf_dataset_upload["status"] == "uploaded"
    assert runner.idea_manager.statuses == ["completed"]


def test_github_disabled_keeps_dataset_private_with_public_origin(tmp_path, workspace, monkeypatch):
    init_repo(workspace, "https://github.com/O/study.git")
    lookup = Mock(return_value=False)
    monkeypatch.setattr(hf, "github_visibility", lookup)
    api = FakeHfApi()
    runner = make_runner(tmp_path, api=api, use_github=False)

    runner._finalize_research("idea_1", workspace, None, "My Study", "claude", True)

    assert api.created == [("alice/study", True)]
    lookup.assert_not_called()


def test_visibility_queried_from_github_when_not_recorded(tmp_path, workspace):
    init_repo(workspace, "https://ghp_" + "t" * 36 + "@github.com/O/repo-x.git")
    api = FakeHfApi()
    runner = make_runner(tmp_path, api=api, use_github=True)
    runner.github_manager.github.get_repo.return_value = SimpleNamespace(private=False)
    runner.github_manager.commit_and_push.return_value = False
    runner._finalize_research(
        "idea_1", workspace, "https://github.com/O/repo-x", "My Study", "claude", True
    )
    runner.github_manager.github.get_repo.assert_called_once_with("O/repo-x")
    assert api.created == [("alice/repo-x", False)]


def test_repo_made_private_since_submission_gives_private_dataset(
    tmp_path, workspace, capsys
):
    init_repo(workspace, "https://github.com/O/repo-x.git")
    api = FakeHfApi()
    runner = make_runner(
        tmp_path, api=api, use_github=True,
        metadata={"github_repo_url": "https://github.com/O/repo-x", "github_repo_private": False},
    )
    runner.github_manager.github.get_repo.return_value = SimpleNamespace(private=True)
    runner.github_manager.commit_and_push.return_value = False
    runner._finalize_research(
        "idea_1", workspace, "https://github.com/O/repo-x", "My Study", "claude", True
    )
    assert api.created == [("alice/repo-x", True)]
    assert "GitHub reports O/repo-x is private" in capsys.readouterr().out


@pytest.mark.parametrize("metadata", [
    {"github_repo_url": "https://github.com/Original/study", "github_repo_private": True},
    {"github_repo_url": "https://github.com/O/wrong-name"},
    {"github_repo_url": "https://[invalid"},
    {"github_repo_url": "https://github.com/O/study", "github_repo_name": "other"},
    {"github_repo_name": "other"},
    {"github_repo_name": "study"},
])
def test_runner_rejects_mismatched_repo_for_public_upload(tmp_path, workspace, metadata):
    origin = "https://github.com/O/study"
    init_repo(workspace, origin + ".git")
    api = FakeHfApi()
    runner = make_runner(tmp_path, api=api, metadata=metadata, use_github=True)
    runner.github_manager.github.get_repo.return_value = SimpleNamespace(private=False)

    result = runner._publish_hf_dataset("idea_1", workspace, origin, "My Study")

    assert result["status"] == "uploaded"
    assert result["private"] is True
    runner.github_manager.github.get_repo.assert_not_called()


def test_github_api_error_gives_private_dataset(tmp_path, workspace, capsys):
    init_repo(workspace, "https://github.com/O/repo-x.git")
    api = FakeHfApi()
    runner = make_runner(
        tmp_path, api=api, use_github=True,
        metadata={"github_repo_url": "https://github.com/O/repo-x", "github_repo_private": False},
    )
    runner.github_manager.github.get_repo.side_effect = RuntimeError("API rate limit")
    runner.github_manager.commit_and_push.return_value = False
    runner._finalize_research(
        "idea_1", workspace, "https://github.com/O/repo-x", "My Study", "claude", True
    )
    assert api.created == [("alice/repo-x", True)]
    assert "could not check O/repo-x on GitHub" in capsys.readouterr().out


def test_nested_workspace_does_not_inherit_parent_repo_visibility(tmp_path, monkeypatch):
    parent = init_repo(tmp_path / "NeuriCo", "https://github.com/ChicagoHAI/NeuriCo.git")
    workspace = parent / "workspaces" / "run-1"
    write(workspace / "results" / "metrics.json", "{}")
    lookup = Mock(return_value=False)
    monkeypatch.setattr(hf, "github_visibility", lookup)
    private, reason = hf.resolve_dataset_visibility(workspace)
    assert private is True
    assert "no GitHub repository of its own" in reason
    lookup.assert_not_called()

    api = FakeHfApi()
    runner = make_runner(tmp_path, api=api, metadata={"github_repo_private": False})
    runner._finalize_research("idea_1", workspace, None, "My Study", "claude", True)
    assert api.created == [("alice/idea_1", True)]
    lookup.assert_not_called()


def test_github_visibility_lookup_failure_is_unknown(monkeypatch):
    class BrokenGithub:
        def __init__(self, *args, **kwargs):
            pass

        def get_repo(self, full_name):
            raise RuntimeError("boom")

    fake = SimpleNamespace(Github=BrokenGithub, Auth=SimpleNamespace(Token=lambda t: t))
    monkeypatch.setitem(sys.modules, "github", fake)
    assert hf.github_visibility("O", "r") is None


def test_upload_failure_does_not_fail_run_and_hides_token(tmp_path, workspace, capsys):
    api = FakeHfApi(fail_commit=True)
    runner = make_runner(tmp_path, api=api)
    runner._finalize_research("idea_1", workspace, None, "My Study", "claude", True)
    out = capsys.readouterr().out
    assert "Failed to upload data to Hugging Face" in out
    assert HF_TOKEN not in out
    assert runner.hf_dataset_upload["status"] == "failed"
    assert runner.idea_manager.statuses == ["completed"]
    stored = yaml.safe_load((tmp_path / "idea.yaml").read_text())["idea"]["metadata"]
    assert "hf_dataset_url" not in stored


def test_readme_link_added_before_github_push(tmp_path, workspace):
    api = FakeHfApi()
    runner = make_runner(
        tmp_path, api=api, use_github=True,
        metadata={"github_repo_name": "repo", "github_repo_private": True},
    )
    seen = {}

    def push(work_dir, message, push_if_clean=False, *, preserve_checkpoint=False):
        assert not preserve_checkpoint
        seen["readme"] = (Path(work_dir) / "README.md").read_text()
        return False

    runner.github_manager.commit_and_push.side_effect = push
    runner._finalize_research(
        "idea_1", workspace, "https://github.com/O/repo", "My Study", "claude", True
    )
    assert "https://huggingface.co/datasets/alice/repo" in seen["readme"]


@pytest.mark.parametrize("local_data", [False, True])
def test_autoresearch_upload_preserves_checkpoint_and_continuation(
    tmp_path, monkeypatch, capsys, local_data
):
    from git import Repo

    from core.autoresearch import validate_continue_autoresearch_workspace
    from core.github_manager import GitHubManager
    from core.idea_manager import IdeaManager
    from core.pipeline_orchestrator import ResearchPipelineOrchestrator

    remote = Repo.init(tmp_path / "remote.git", bare=True)
    ws = init_repo(tmp_path / "study", str(remote.git_dir))
    readme = write(ws / "README.md", "# My Study\n")
    write(ws / "results/metrics.json", '{"score": 1}')
    for name in ("targets.json", "interface.md", "eval.py"):
        write(ws / "scoring" / name, "{}")
    write(
        ws / "scoring/results.json",
        '{"properties":{"acc":{"direction":"max","target":1,"value":0.8,"satisfied":false}}}'
    )

    api = FakeHfApi()
    runner = make_runner(tmp_path, api=api, use_github=True)
    runner.idea_manager = IdeaManager(tmp_path / "ideas")
    idea = {"title": "My Study", "metadata": {"github_repo_name": "study"}}
    if local_data:
        source = write(tmp_path / "source.csv", "x\n1\n")
        idea["local_resources"] = {"datasets": [{"path": str(source)}]}
    idea_id = runner.idea_manager.submit_idea({"idea": idea}, validate=False)
    runner.project_root = ROOT
    runner._copy_workspace_resources = Mock()
    runner.github_manager.get_workspace_path.return_value = ws
    git_manager = GitHubManager.__new__(GitHubManager)
    runner.github_manager.commit_and_push = git_manager.commit_and_push
    monkeypatch.setattr(
        ResearchPipelineOrchestrator, "run_pipeline", Mock(return_value={"success": True})
    )

    options = dict(write_paper=False, paper_style="default", autoresearch_iterations=0)
    fresh = runner.run_research(idea_id, autoresearch=True, **options)
    assert fresh["success"]
    assert fresh["hf_dataset"]["status"] == "uploaded"
    checkpoint = fresh["autoresearch"]["current_best_sha"]
    assert readme.read_text() == "# My Study\n"
    assert remote.commit("main").hexsha == checkpoint
    assert validate_continue_autoresearch_workspace(ws) == checkpoint
    assert api.card()
    url = "https://huggingface.co/datasets/alice/study"
    assert runner.idea_manager.get_idea(idea_id)["idea"]["metadata"]["hf_dataset_url"] == url
    assert url in capsys.readouterr().out

    resumed = runner.run_research(idea_id, continue_autoresearch=True, **options)
    assert resumed["success"]
    assert resumed["hf_dataset"]["status"] == "uploaded"
    assert resumed["hf_dataset"]["url"] == url
    assert validate_continue_autoresearch_workspace(ws) == checkpoint
    assert not Repo(ws).is_dirty(untracked_files=True)
    assert remote.commit("main").hexsha == checkpoint


def test_hitl_bootstrap_upload_preserves_selected_checkpoint(tmp_path, monkeypatch):
    from core.autoresearch import CheckpointManager
    from core.hitl_frontier import HitlFrontierStore

    ws = init_repo(tmp_path / "study", "https://github.com/O/study.git")
    readme = write(ws / "README.md", "# Baseline\n")
    write(ws / "results/metrics.json", '{"score": 1}')
    checkpoints = CheckpointManager(ws)
    checkpoint = checkpoints.create_checkpoint("Baseline").sha
    frontier = HitlFrontierStore(ws)
    frontier.initialize_root(
        node_sha=checkpoint,
        plan_text="Plan",
        objective_score={"score": 1},
        reason_for_acceptance="Baseline",
    )
    node = SimpleNamespace(success=True, mode="bootstrap", current_best_sha=checkpoint, reason="")
    monkeypatch.setattr(
        "core.hitl_autoresearch.construct_bootstrap_hitl_baseline", Mock(return_value=node)
    )
    runner = make_runner(tmp_path, api=FakeHfApi(), use_github=True)
    runner.project_root = ROOT
    runner._copy_workspace_resources = Mock()
    runner.github_manager.get_workspace_path.return_value = ws
    runner.github_manager.commit_and_push.return_value = True

    result = runner.run_research(
        "idea_1", hitl_bootstrap_autoresearch_baseline=True, paper_style="default"
    )
    assert result["success"]
    assert result["hf_dataset"]["status"] == "uploaded"
    assert readme.read_text() == "# Baseline\n"
    assert not checkpoints.repo.is_dirty(untracked_files=True)
    assert checkpoints.current_sha() == frontier.state()["selected_frontier_node_sha"] == checkpoint


def test_no_readme_link_without_github(tmp_path, workspace):
    runner = make_runner(tmp_path, api=FakeHfApi())
    before = (workspace / "README.md").read_text()
    runner._finalize_research("idea_1", workspace, None, "My Study", "claude", True)
    assert (workspace / "README.md").read_text() == before


@pytest.mark.parametrize("autoresearch", [False, True])
@pytest.mark.parametrize("answer", ["no", "yes", None], ids=["declined", "approved", "interrupted"])
def test_upload_requires_resource_review_approval(tmp_path, monkeypatch, autoresearch, answer):
    from core.pipeline_orchestrator import ResearchPipelineOrchestrator

    ws = init_repo(tmp_path / "study", "https://github.com/O/study.git")
    write(ws / "datasets/measurements.csv", "value\n1\n")
    api = FakeHfApi()
    runner = make_runner(tmp_path, api=api, use_github=True)
    runner.project_root = ROOT
    runner._copy_workspace_resources = Mock()
    runner.github_manager.get_workspace_path.return_value = ws
    runner.github_manager.github.get_repo.return_value = SimpleNamespace(private=False)
    runner.github_manager.commit_and_push.return_value = False

    prompt = Mock(return_value=answer, side_effect=EOFError if answer is None else None)
    monkeypatch.setattr("builtins.input", prompt)
    # A later stage failure must not undo explicit approval.
    next_stage = Mock(return_value={"success": False})
    stage = "_run_rule_maker" if autoresearch else "_run_experiment_runner"
    monkeypatch.setattr(ResearchPipelineOrchestrator, stage, next_stage)

    result = runner.run_research(
        "idea_1", autoresearch=autoresearch, skip_resource_finder=True,
        pause_after_resources=True, write_paper=False, paper_style="default",
    )

    prompt.assert_called_once()
    runner.github_manager.commit_and_push.assert_called_once()
    assert not result["success"]
    if answer == "yes":
        next_stage.assert_called_once()
        assert result["hf_dataset"]["status"] == "uploaded"
        assert "datasets/measurements.csv" in api.uploaded_paths()
    else:
        next_stage.assert_not_called()
        assert "hf_dataset" not in result
        assert api.created == [] and api.commits == []


def test_stopped_hitl_run_does_not_upload(tmp_path, workspace):
    api = FakeHfApi()
    runner = make_runner(tmp_path, api=api)
    runner._finalize_research(
        "idea_1", workspace, None, "My Study", "claude", False, publish_github=False
    )
    assert api.created == []


def test_disabled_upload_is_a_no_op(tmp_path, workspace):
    runner = make_runner(tmp_path)
    runner._finalize_research("idea_1", workspace, None, "T", "claude", True)
    assert runner.hf_dataset_upload is None


def test_runner_init_skips_without_token(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("HF_TOKEN")
    monkeypatch.setenv("NEURICO_WORKSPACE", str(tmp_path / "ws"))
    runner = runner_module.ResearchRunner(project_root=tmp_path, use_github=False, hf_dataset=True)
    assert runner.hf_dataset is False and runner.hf_manager is None
    assert "HF_TOKEN not set" in capsys.readouterr().out


def test_runner_init_builds_manager(tmp_path, monkeypatch):
    monkeypatch.setenv("NEURICO_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setattr(hf, "_make_api", lambda token: FakeHfApi())
    runner = runner_module.ResearchRunner(
        project_root=tmp_path, use_github=False, hf_dataset=True,
        hf_org="ChicagoHAI", hf_collection=" Runs ",
    )
    assert runner.hf_manager.namespace == "ChicagoHAI"
    assert runner.hf_collection == "Runs"


def test_large_files_are_scanned_for_secrets(tmp_path, monkeypatch):
    import core.huggingface_manager as hfm

    monkeypatch.setattr(hfm, "MAX_SCAN_BYTES", 1024)
    monkeypatch.setattr(hfm, "_SCAN_CHUNK_BYTES", 4096)
    clean = tmp_path / "clean.jsonl"
    clean.write_text('{"text": "nothing to see"}\n' * 2000)
    leaky = tmp_path / "leaky.jsonl"
    filler = '{"text": "filler"}\n' * 300
    # The key straddles a chunk boundary, so only the overlap catches it.
    key = "hf_" + "Q" * 34
    split = 4096 - len(filler) - 10
    leaky.write_text(filler + "x" * split + key + "\n" + filler)
    assert not hfm._contains_secret(clean)
    assert hfm._contains_secret(leaky)


# ---------------------------------------------------------------------------
# Credentials in compressed files and in the card
# ---------------------------------------------------------------------------

FAKE_GITHUB_PAT = "ghp_" + "F" * 36  # matches a pattern; not a configured value


def _zip_bytes(name: str, data: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(name, data)
    return buffer.getvalue()


COMPRESSORS = {
    "scores.csv.gz": gzip.compress,
    "scores.csv.bz2": bz2.compress,
    "scores.csv.xz": lzma.compress,
    "arrays.npz": lambda data: _zip_bytes("a.npy", data),
    "table.xlsx": lambda data: _zip_bytes("xl/sharedStrings.xml", data),
}


@pytest.mark.parametrize("name", sorted(COMPRESSORS))
@pytest.mark.parametrize("token", [FAKE_GITHUB_PAT, HF_TOKEN])
def test_compressed_file_with_credential_is_excluded(tmp_path, name, token):
    compress = COMPRESSORS[name]
    leaky = tmp_path / "results" / name
    leaky.parent.mkdir(parents=True)
    leaky.write_bytes(compress(f"id,key\n1,{token}\n".encode()))
    clean = tmp_path / "results" / f"clean-{name}"
    clean.write_bytes(compress(b"id,score\n1,0.5\n" * 100))

    plan = plan_run_upload(tmp_path)
    assert f"results/{name}" not in plan.repo_paths
    assert (f"results/{name}", "contains a credential") in plan.skipped
    assert f"results/clean-{name}" in plan.repo_paths


def test_gz_csv_with_credential_is_not_uploaded(tmp_path):
    write(tmp_path / "results" / "plain.csv", f"id,key\n1,{FAKE_GITHUB_PAT}\n")
    (tmp_path / "datasets").mkdir()
    (tmp_path / "datasets" / "gen.csv.gz").write_bytes(
        gzip.compress(f"id,key\n1,{FAKE_GITHUB_PAT}\n".encode())
    )
    write(tmp_path / "results" / "ok.json", "{}")
    api = FakeHfApi()
    HuggingFaceManager(api=api).publish_run(tmp_path, "r", private=True)
    assert sorted(api.uploaded_paths()) == ["README.md", "results/ok.json"]


def test_nested_compression_is_scanned(tmp_path):
    inner = gzip.compress(f"key={FAKE_GITHUB_PAT}".encode())
    path = tmp_path / "results" / "nested.npz"
    path.parent.mkdir(parents=True)
    path.write_bytes(_zip_bytes("inner.gz", inner))
    assert hf._contains_secret(path) == "contains a credential"


def test_decompression_bomb_is_excluded(tmp_path, monkeypatch):
    monkeypatch.setattr(hf, "MAX_DECOMPRESSED_SCAN_BYTES", 1024)
    monkeypatch.setattr(hf, "_SCAN_CHUNK_BYTES", 256)
    path = tmp_path / "results" / "big.jsonl.gz"
    path.parent.mkdir(parents=True)
    path.write_bytes(gzip.compress(b"0" * 100_000))
    plan = plan_run_upload(tmp_path)
    assert plan.repo_paths == []
    (_, reason), = plan.skipped
    assert "too large to scan" in reason and "could not verify" in reason


@pytest.mark.parametrize("payload", [
    gzip.compress(b"a,b\n1,2\n" * 100)[:-20],  # truncated stream
    b"\x1f\x8b" + b"not really gzip",
    b"PK\x03\x04" + b"not really zip",
    b"\x28\xb5\x2f\xfd" + b"zstd frame",  # no zstd decompressor
])
def test_unreadable_compressed_files_fail_closed(tmp_path, payload):
    path = tmp_path / "results" / "data.csv.gz"
    path.parent.mkdir(parents=True)
    path.write_bytes(payload)
    plan = plan_run_upload(tmp_path)
    assert plan.repo_paths == []
    assert plan.skipped and plan.skipped[0][0] == "results/data.csv.gz"


@pytest.mark.parametrize("token", [FAKE_GITHUB_PAT, HF_TOKEN])
def test_credential_in_run_summary_is_redacted_from_card(tmp_path, token, capsys):
    write(tmp_path / "README.md", f"# Study\n\nWe called the API with {token} to fetch data.\n")
    write(tmp_path / "results" / "metrics.json", "{}")
    api = FakeHfApi()
    HuggingFaceManager(api=api).publish_run(
        tmp_path, "r", private=True, title=f"Study {token}", hypothesis=f"H {token}"
    )
    card = api.card()
    assert token not in card
    assert "[REDACTED_" in card
    assert "We called the API with" in card
    assert "Redacted a credential from the dataset card" in capsys.readouterr().out
    assert token not in plan_run_upload(tmp_path, title="t").card


def test_card_is_rechecked_before_upload(tmp_path):
    write(tmp_path / "results" / "metrics.json", "{}")
    plan = plan_run_upload(tmp_path)
    plan.card += f"\n{FAKE_GITHUB_PAT}\n"
    api = FakeHfApi()
    HuggingFaceManager(api=api).upload_plan(plan, "r", private=True)
    assert FAKE_GITHUB_PAT not in api.card()


# ---------------------------------------------------------------------------
# Partial uploads
# ---------------------------------------------------------------------------

def _five_result_files(root: Path) -> None:
    for i in range(5):
        write(root / "results" / f"{i}.json")


def test_managed_baseline_returns_partial_upload(tmp_path, monkeypatch):
    ws = tmp_path / "study"
    _five_result_files(ws)
    monkeypatch.setattr(hf, "UPLOAD_BATCH_SIZE", 2)
    runner = make_runner(
        tmp_path, api=FakeHfApi(fail_commit_at=2), metadata={"local_workspace": str(ws)}
    )
    runner.project_root = ROOT
    monkeypatch.setattr(
        "core.hitl_autoresearch.managed_baseline_construction_eligibility",
        Mock(return_value={"available": True}),
    )
    node = SimpleNamespace(success=True, mode="baseline", current_best_sha="abc", reason="")
    monkeypatch.setattr("core.hitl_autoresearch.construct_managed_baseline", Mock(return_value=node))

    result = runner.run_research(
        "idea_1", hitl_construct_baseline="cli", hitl_host=Mock(), paper_style="default"
    )

    assert result["success"]
    assert result["construct_baseline"]["current_best_sha"] == "abc"
    assert result["github_publication"] is None
    upload = result["hf_dataset"]
    assert upload["status"] == "partial"
    assert upload["uploaded_files"] == 2 and upload["files"] == 5
    assert upload["url"] == "https://huggingface.co/datasets/alice/idea_1"


@pytest.mark.parametrize("status", ["failed", "skipped", None])
def test_bootstrap_returns_upload_only_when_enabled(tmp_path, monkeypatch, status):
    ws = tmp_path / "study"
    ws.mkdir()
    if status != "skipped":
        write(ws / "results/metrics.json", "{}")
    api = FakeHfApi(fail_commit=True) if status else None
    runner = make_runner(tmp_path, api=api, metadata={"local_workspace": str(ws)})
    runner.project_root = ROOT
    runner._copy_workspace_resources = Mock()
    monkeypatch.setattr(
        "core.autoresearch.construct_bootstrap_initial_node", Mock(return_value={"success": True})
    )

    result = runner.run_research(
        "idea_1", bootstrap_autoresearch_baseline=True, paper_style="default"
    )

    assert result["success"]
    assert "github_publication" not in result
    if status is None:
        assert "hf_dataset" not in result
    else:
        assert result["hf_dataset"]["status"] == status


def test_continuation_cli_summarizes_partial_upload(tmp_path, monkeypatch, capsys):
    ws = tmp_path / "study"
    subprocess.run(["git", "init", "-q", str(ws)], check=True)
    _five_result_files(ws)
    monkeypatch.setattr(hf, "UPLOAD_BATCH_SIZE", 2)
    runner = make_runner(
        tmp_path, api=FakeHfApi(fail_commit_at=2), metadata={"local_workspace": str(ws)}
    )
    runner.project_root = ROOT
    runner._copy_workspace_resources = Mock()
    monkeypatch.setattr("dotenv.load_dotenv", lambda *args, **kwargs: False)
    monkeypatch.setattr(runner_module, "ResearchRunner", Mock(return_value=runner))
    monkeypatch.setattr(
        "core.autoresearch.continue_from_current_best", Mock(return_value={"success": True})
    )
    monkeypatch.setattr(
        sys, "argv",
        ["runner.py", "idea_1", "--no-github", "--hf-dataset",
         "--continue-autoresearch", "--no-write-paper"],
    )

    runner_module.main()

    assert (
        "Hugging Face dataset (incomplete): https://huggingface.co/datasets/alice/idea_1 "
        "(2 of 5 files uploaded)"
    ) in capsys.readouterr().out


def test_second_batch_failure_reports_partial_upload(tmp_path, monkeypatch):
    monkeypatch.setattr(hf, "UPLOAD_BATCH_SIZE", 2)
    _five_result_files(tmp_path)
    api = FakeHfApi(fail_commit_at=2)
    with pytest.raises(hf.PartialUploadError) as raised:
        HuggingFaceManager(api=api).publish_run(tmp_path, "r", private=True)
    error = raised.value
    assert error.uploaded == 2 and error.total == 5
    assert error.url == "https://huggingface.co/datasets/alice/r"
    assert "2 of 5 files" in error.summary()
    assert HF_TOKEN not in str(error)


@pytest.mark.parametrize("failure", ["prepare", "commit"])
def test_runner_reports_partial_upload_with_url(tmp_path, monkeypatch, capsys, failure):
    monkeypatch.setattr(hf, "UPLOAD_BATCH_SIZE", 2)
    ws = tmp_path / "ws"
    _five_result_files(ws)
    api = FakeHfApi(fail_commit_at=2 if failure == "commit" else None)
    if failure == "prepare":
        prepare = hf._commit_operation

        def prepare_file(path, content):
            if path == "results/2.json":
                raise FileNotFoundError(content)
            return prepare(path, content)

        monkeypatch.setattr(hf, "_commit_operation", prepare_file)
    runner = make_runner(tmp_path, api=api)
    runner._finalize_research("idea_1", ws, None, "My Study", "claude", True)
    out = capsys.readouterr().out
    assert len(api.commits) == 1
    assert "no data files were uploaded" not in out
    assert "https://huggingface.co/datasets/alice/idea_1" in out
    assert "2 of 5 files" in out
    assert "may be incomplete" in out
    assert "private" in out
    assert "remains local" not in out
    assert HF_TOKEN not in out
    assert runner.hf_dataset_upload["status"] == "partial"
    assert runner.hf_dataset_upload["uploaded_files"] == 2
    assert runner.idea_manager.statuses == ["completed"]
