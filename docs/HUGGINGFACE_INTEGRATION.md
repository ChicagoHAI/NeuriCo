# Hugging Face Integration

Hugging Face dataset upload is optional and off by default. With
`--hf-dataset`, NeuriCo publishes the data a research run produced to a
Hugging Face **dataset** repository after the run finishes. The
`hf-upload` command publishes an already finished workspace without
rerunning the research.

## What gets uploaded

Only the run's own data is published, at the same relative paths it has in
the workspace:

- **`results/`** — data files (`.json`, `.jsonl`, `.parquet`, `.csv`, `.tsv`,
  `.md`, `.txt`, `.yaml`, `.npy`, `.npz`, `.arrow`, `.h5`, ...; compressed
  variants such as `.jsonl.gz` too).
- **`datasets/`** — only the files the run *created*. Downloaded data is not
  re-uploaded.

A `datasets/` entry is treated as downloaded, and skipped, when it:

- contains a Hugging Face download cache (`.cache/huggingface` from
  `hf_hub_download(local_dir=...)`, or `models--*` / `datasets--*` cache
  directories);
- has its own `README.md` naming a Hugging Face source;
- matches a source dataset listed in `datasets/README.md` or `resources.md`;
- is referenced as a path (`datasets/<name>`, `` `<name>` ``, `<name>/`) in
  `datasets/README.md` or `resources.md`, where the resource finder documents
  its downloads;
- is an archive, a `samples*` / `examples*` file or directory (third-party
  samples), `datasets/README.md`, or `datasets/local/` (staged
  `local_resources`).

When NeuriCo cannot tell, it excludes the path and logs why. Everywhere,
hidden files and directories, Python and Hugging Face caches, `.env`-style
files, symlinks that leave the directory, non-data files (checkpoints, code,
binaries) and files containing a configured credential are skipped.
Every file is scanned for credentials; files over 50 MB are scanned in chunks.

Preview the selection without contacting the Hub:

| Docker | Local `uv` |
| --- | --- |
| `./neurico hf-upload <idea_id> --dry-run` | `uv run python src/cli/hf_upload.py <idea_id> --dry-run` |

### Dataset card

NeuriCo writes the repository's `README.md` card with:

- YAML front matter: `license: other`, `pretty_name`, tags (including
  `neurico`) and `source_datasets`;
- the idea title, a description taken from the first summary paragraph of the
  workspace `README.md` (or `REPORT.md`) and the hypothesis;
- a link to the GitHub research repository, if any;
- a **Source datasets** section linking every Hub dataset referenced in
  `datasets/README.md` or `resources.md` as `huggingface:<org>/<name>`,
  `hf_hub_download("<org>/<name>", ...)`, `load_dataset("<org>/<name>")` or a
  `huggingface.co/datasets/<org>/<name>` URL;
- a listing of the uploaded files (first 50).

Review `license: other` and edit the card on the Hub if the data's license is
known.

## Configure Hugging Face

Create a token with **write** access at
<https://huggingface.co/settings/tokens>, then add it to `.env`:

```dotenv
HF_TOKEN=hf_...
HF_ORG=
HF_COLLECTION=
```

Leave `HF_ORG` empty to use the token owner's personal namespace. Set it to an
organization name only when the token owner is a member that can create
repositories there. If the token owner is not a member of that organization,
the upload stops with an error instead of falling back to the personal
namespace. `--hf-org ORG` overrides `HF_ORG` for one command.

Set `HF_COLLECTION` (or pass `--hf-collection NAME`) to add each uploaded
dataset to the collection with that title in the target namespace. NeuriCo
creates the collection, with the dataset's visibility, when it is missing.

- **Docker:** run `./neurico config` (items 9, 12 and 13) or edit `.env`.
- **Local `uv`:** edit `.env` directly and run `uv sync` once so
  `huggingface_hub` is installed. Docker users need an image that includes
  `huggingface_hub`: rebuild with `./neurico build`, or `./neurico update`
  once a published image includes it.

Do not commit `.env` or print the token in logs. NeuriCo never prints it.

## Upload during a run

Add `--hf-dataset` to any research run:

| Docker | Local `uv` |
| --- | --- |
| `./neurico run <idea_id> --provider claude --hf-dataset` | `uv run python src/core/runner.py <idea_id> --provider claude --hf-dataset` |
| `./neurico run <idea_id> --provider claude --autoresearch --autoresearch-iterations 3 --hf-dataset --hf-org MyOrg` | `uv run python src/core/runner.py <idea_id> --provider claude --autoresearch --autoresearch-iterations 3 --hf-dataset --hf-org MyOrg` |

It also works with `--hitl-research` / `--hitl-autoresearch` started from
`runner.py`, `--legacy-mode`, and the `--run` options of `submit`,
`submit-local` and `fetch`. Runs launched from the HITL web portal or
`hitl-cli` `/run` do not upload; use `hf-upload` afterwards.

The upload happens once, at the end of the run, before the final GitHub push.
When the run publishes to GitHub, NeuriCo adds a "Data on Hugging Face" link
to the workspace `README.md` so the push includes it. The dataset URL is
printed and recorded in the idea's metadata as `hf_dataset_repo_id`,
`hf_dataset_url`, `hf_dataset_private` and, with a collection,
`hf_collection_url`.

A failed upload prints a warning and never fails the research run. A stopped
HITL run does not upload.

## Upload a finished workspace

| Docker | Local `uv` |
| --- | --- |
| `./neurico hf-upload <idea_id>` | `uv run python src/cli/hf_upload.py <idea_id>` |
| `./neurico hf-upload workspaces/<run> --hf-org MyOrg --hf-collection "NeuriCo runs"` | `uv run python src/cli/hf_upload.py workspaces/<run> --hf-org MyOrg --hf-collection "NeuriCo runs"` |

The target is an idea id or a workspace directory. Options: `--hf-org`,
`--hf-collection`, `--repo-name`, `--private` / `--public` and `--dry-run`.
The command does not edit the workspace README.

## Repository name and visibility

The dataset repository uses the GitHub repository's name when the run has
one, otherwise the idea id, adjusted to Hub naming rules (letters, digits,
`-`, `_`, `.`; at most 96 characters; no `--` or `..`). If the repository
already exists in the namespace, NeuriCo adds a new commit to it.

| GitHub repository | Dataset visibility |
| --- | --- |
| Private | Private |
| Public | Public |
| None (`--no-github`) | Private |
| Visibility unknown | Private |

The GitHub repository and its visibility come from the idea metadata, or for
`hf-upload` from the workspace's `origin` remote (credentials embedded in the
remote URL are stripped and never printed). `hf-upload --private` / `--public`
overrides the rule.

NeuriCo never writes into an existing **public** dataset when the run calls
for a private one; it refuses and asks you to fix the visibility on the Hub.
An existing private dataset stays private.

## Troubleshooting

### Upload skipped: HF_TOKEN not set

Add `HF_TOKEN` to `.env`. Runs print the warning at startup and continue
without uploading.

### Nothing uploaded

`results/` has no data files and every `datasets/` entry looked downloaded.
Run `hf-upload <idea_id> --dry-run` to see each skipped path and its reason.

### 401 or 403 errors

Confirm the token has write scope and has not been revoked. For an
organization, confirm the token owner can create repositories there, or leave
`HF_ORG` empty to use the personal namespace.

### Existing dataset is public but the run is private

Make the dataset private on the Hub (Settings → Change visibility) or delete
it, then rerun `hf-upload`.

### Collection could not be updated

The dataset is still uploaded. Confirm the token can write collections in the
namespace, then rerun `hf-upload`; it reuses the repository and collection.
