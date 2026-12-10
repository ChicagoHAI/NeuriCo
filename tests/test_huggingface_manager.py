"""Hugging Face dataset publication with a fake Hub client (no network)."""

import sys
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
                 collections=(), fail_commit=False, fail_collection=False):
        self.user = user
        self.orgs = list(orgs)
        self.existing_private = existing_private
        self.collections = [SimpleNamespace(title=t, slug=f"{user}/{t}-123") for t in collections]
        self.fail_commit = fail_commit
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
        if self.fail_commit:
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


def write(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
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


def test_repo_name_prefers_github_then_idea():
    assert dataset_repo_name_for_run("idea_1", github_repo_name="study-ab12-claude") == (
        "study-ab12-claude"
    )
    assert dataset_repo_name_for_run(
        "idea_1", github_url="https://github.com/Org/from-url.git"
    ) == "from-url"
    assert dataset_repo_name_for_run("idea 1") == "idea-1"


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
    "metadata, github_url, expected_private, expected_name",
    [
        ({"github_repo_name": "study-claude", "github_repo_private": True},
         "https://github.com/O/study-claude", True, "study-claude"),
        ({"github_repo_name": "study-claude", "github_repo_private": False},
         "https://github.com/O/study-claude", False, "study-claude"),
        ({}, None, True, "idea_1"),
    ],
)
def test_finalize_uploads_with_github_visibility_and_records_metadata(
    tmp_path, workspace, metadata, github_url, expected_private, expected_name
):
    api = FakeHfApi()
    runner = make_runner(tmp_path, api=api, metadata=metadata, collection="Runs")
    runner._finalize_research("idea_1", workspace, github_url, "My Study", "claude", True)

    assert api.created == [(f"alice/{expected_name}", expected_private)]
    stored = yaml.safe_load((tmp_path / "idea.yaml").read_text())["idea"]["metadata"]
    assert stored["hf_dataset_repo_id"] == f"alice/{expected_name}"
    assert stored["hf_dataset_url"] == f"https://huggingface.co/datasets/alice/{expected_name}"
    assert stored["hf_dataset_private"] is expected_private
    assert stored["hf_collection_url"].startswith("https://huggingface.co/collections/alice/")
    assert runner.hf_dataset_upload["status"] == "uploaded"
    assert runner.idea_manager.statuses == ["completed"]


def test_visibility_queried_from_github_when_not_recorded(tmp_path, workspace):
    api = FakeHfApi()
    runner = make_runner(tmp_path, api=api, use_github=True)
    runner.github_manager.get_research_repo.return_value = {"private": False}
    runner.github_manager.commit_and_push.return_value = False
    runner._finalize_research(
        "idea_1", workspace, "https://github.com/O/repo-x", "My Study", "claude", True
    )
    runner.github_manager.get_research_repo.assert_called_once_with("repo-x")
    assert api.created == [("alice/repo-x", False)]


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

    def push(work_dir, message, push_if_clean=False):
        seen["readme"] = (Path(work_dir) / "README.md").read_text()
        return False

    runner.github_manager.commit_and_push.side_effect = push
    runner._finalize_research(
        "idea_1", workspace, "https://github.com/O/repo", "My Study", "claude", True
    )
    assert "https://huggingface.co/datasets/alice/repo" in seen["readme"]


def test_no_readme_link_without_github(tmp_path, workspace):
    runner = make_runner(tmp_path, api=FakeHfApi())
    before = (workspace / "README.md").read_text()
    runner._finalize_research("idea_1", workspace, None, "My Study", "claude", True)
    assert (workspace / "README.md").read_text() == before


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
