# Hugging Face Integration

Hugging Face dataset upload is optional and off by default. With
`--hf-dataset`, NeuriCo publishes selected workspace files to a
Hugging Face **dataset** repository after the run finishes. The
`hf-upload` command publishes an already finished workspace without
rerunning the research.

## What gets uploaded

NeuriCo selects data files from two directories and preserves their
workspace-relative paths.

- **`results/`** — data files (`.json`, `.jsonl`, `.parquet`, `.csv`, `.tsv`,
  `.md`, `.txt`, `.yaml`, `.npy`, `.npz`, `.arrow`, `.h5`, ...; compressed
  variants such as `.jsonl.gz` too).
- **`datasets/`** — data files that pass the download and file filters below.

NeuriCo uses heuristics to identify downloads in `datasets/`. **Unrecognized
downloads can be uploaded.** For example, NeuriCo may include a CSV saved
under a new name if the download notes omit it. To review the files before
publishing, finish the run without `--hf-dataset` and use
`./neurico hf-upload <idea_id> --dry-run`.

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

Everywhere, hidden files and directories, Python and Hugging Face caches,
`.env`-style files, symlinks that leave the directory and non-data files
(checkpoints, code, binaries) are skipped.

The uploader skips linked `README.md`, `REPORT.md` and `resources.md` files,
including links to files inside the workspace and documents under linked
directories. If the workspace README is a symlink, NeuriCo leaves it
untouched and tries `REPORT.md` for the dataset description.

### Credential scanning

Every candidate file is scanned for credentials, with the same patterns and
configured `.env` values NeuriCo uses before pushing to GitHub; a file with a
match is skipped. Large files are scanned in overlapping chunks.

- **Compressed files are decompressed for scanning:** gzip, bzip2 and xz
  (`.gz`, `.bz2`, `.xz`), and zip containers such as `.npz` and `.xlsx`,
  detected from the file's content, not its name. Decompression is streamed
  and capped at 1 GB per file. A file that exceeds the cap, is corrupt, is
  encrypted, nests more than two compression layers (or a zip inside another
  compressed file), or uses a format NeuriCo cannot decompress (such as
  zstd) is **excluded**, because it cannot be verified.
- **Binary formats are only scanned as raw bytes.** Data inside `.parquet`,
  `.arrow`, `.feather`, `.npy` or `.h5` files that the format compresses
  internally is not decoded, so a credential stored there may not be found.
  Review such files before publishing.
- **The dataset card is scanned too.** It quotes the idea title, hypothesis
  and README summary; any credential in that text is replaced with a
  `[REDACTED_...]` placeholder, and the upload stops if one survives
  redaction.

Preview the selection without contacting the Hub. It lists every file that
would be uploaded and every skipped path with its reason, then prints the
dataset card. Review it before publishing:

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

With `--pause-after-resources`, automatic upload requires a “yes” at the
resource review prompt. Declining or interrupting the review skips the
upload. After approval, a failed experiment can still publish its outputs.

The upload happens once, at the end of the run, before the final GitHub push.
For ordinary research published to GitHub, NeuriCo adds a "Data on Hugging
Face" link to the workspace `README.md`. For AutoResearch, including baseline
construction and continuation, the uploader leaves the README unchanged
to preserve the saved checkpoint.

In both cases, NeuriCo prints the dataset URL and records the upload in the
idea's metadata under `hf_dataset_repo_id`, `hf_dataset_url`,
`hf_dataset_private` and, with a collection, `hf_collection_url`.

A failed upload prints a warning and never fails the research run. A stopped
HITL run does not upload. Large uploads are committed in batches of 500
files. If a later batch fails, the earlier ones are already on the Hub: the
warning gives the dataset URL, its visibility and how many files were
confirmed uploaded (for example `500 of 1200 files`), and says the dataset
may be incomplete. Use the printed retry command to complete it.

## Upload a finished workspace

| Docker | Local `uv` |
| --- | --- |
| `./neurico hf-upload <idea_id>` | `uv run python src/cli/hf_upload.py <idea_id>` |
| `./neurico hf-upload workspaces/<run> --hf-org MyOrg --hf-collection "NeuriCo runs"` | `uv run python src/cli/hf_upload.py workspaces/<run> --hf-org MyOrg --hf-collection "NeuriCo runs"` |

The target is an idea id or a workspace directory. Options: `--hf-org`,
`--hf-collection`, `--repo-name`, `--private` / `--public` and `--dry-run`.
The command does not edit the workspace README.

## Repository name and visibility

Automatic uploads and `hf-upload` choose the first available name in this order.

1. The `--repo-name` override for `hf-upload`.
2. The GitHub repository name recorded on the idea.
3. The repository name from the idea's recorded GitHub URL.
4. The repository name from the workspace's own GitHub `origin`.
5. The idea ID, or the workspace directory name if the ID is unavailable.

The same naming rules apply with `--no-github`. NeuriCo adjusts the name to
Hub rules (letters, digits, `-`, `_`, `.`, at most 96 characters, no `--`
or `..`). If the repository already exists in the namespace, NeuriCo adds
a new commit to it.

When GitHub integration is disabled (including `--no-github`), the runner
requests a **private** dataset even if the workspace has a public remote.
Otherwise the runner and standalone `hf-upload` command use the current
visibility of the workspace's own repository by default.

| GitHub repository, checked at upload time | Dataset visibility |
| --- | --- |
| Public | Public |
| Private (even if it was public at submission) | Private |
| No GitHub `origin` in the workspace | Private |
| Recorded repository differs from `origin` or its URL is missing or invalid | Private |
| Lookup failed or visibility unknown | Private |

When the idea records a GitHub URL, its owner and repository name must
match `origin`. SSH and HTTPS URLs for the same repository match, regardless
of capitalization. A different fork defaults to private without a GitHub
lookup. A name alone cannot identify the owner, so a name without a URL
also defaults to private. With no recorded repository, NeuriCo checks the
workspace's own `origin`.

The repository is the `origin` remote of the workspace's **own** git
repository: the workspace directory must be the top level of that repository.
A local-only workspace nested inside another checkout (such as the NeuriCo
repository) never uses the parent's remote, so its dataset is private.
Credentials embedded in the remote URL are stripped and never printed. The
visibility recorded in the idea metadata at submission is not used, because
the repository may have changed since. The lookup uses the run's GitHub
client, or `GITHUB_TOKEN` for `hf-upload` (needed to see private
repositories). NeuriCo prints the chosen visibility and the reason.
`hf-upload --private` / `--public` overrides the rule.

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

### Upload failed partway

Run the command printed after `Retry` from the NeuriCo project directory.
It specifies the original repository name and organization. For a personal
upload, `--hf-org=` clears the default organization. Use the same Hugging Face
account. For local `uv` runs, replace `./neurico hf-upload` with
`uv run python src/cli/hf_upload.py` and keep the arguments.

Private uploads retry with `--private`. For public uploads, NeuriCo checks
GitHub visibility again. A retry uploads the selected files again in new
commits, including files from earlier successful batches.

### Collection could not be updated

The dataset is still uploaded. Confirm the token can write collections in the
namespace, then rerun `hf-upload`; it reuses the repository and collection.
