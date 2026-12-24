<div align="center">

<img src="assets/banner.png" alt="NeuriCo - AI-Powered Research Acceleration" width="600"/>

[![GitHub Stars](https://img.shields.io/github/stars/ChicagoHAI/neurico?style=flat-square)](https://github.com/ChicagoHAI/neurico)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg?style=flat-square)](https://www.python.org/downloads/)
[![Docker](https://img.shields.io/badge/Docker-Ready-2496ED?style=flat-square&logo=docker&logoColor=white)](docker/)
[![License](https://img.shields.io/badge/License-Apache%202.0-green.svg?style=flat-square)](LICENSE)
[![X Follow](https://img.shields.io/badge/X-Follow-black?style=flat-square&logo=x)](https://x.com/ChicagoHAI)
[![Discord](https://img.shields.io/badge/Discord-Join-5865F2?style=flat-square&logo=discord&logoColor=white)](https://discord.gg/n65caV7NhC)

</div>

<!-- agent-summary: NeuriCo is an autonomous and human-in-the-loop research framework. Input: YAML, Markdown/text, or IdeaHub. Use hitl-web or hitl-cli for managed AutoResearch or Ordinary research. Auto delegates decisions to the manager. Full HITL includes human review. Standard runs the pipeline once. Outputs: code, results, logs, scores, and an optional paper. Providers: Claude Code, Codex, agy (Antigravity). Installation: Docker or local uv. License: Apache 2.0. -->

**NeuriCo** (**Neur**al **Co**-Scientist, inspired by Enrico Fermi) takes
structured research ideas and coordinates agents to find resources, design and
run experiments, analyze results, and document the work.

<div align="center">
<img src="assets/neurico-6x.gif" alt="NeuriCo Demo" width="700"/>
</div>

## Key features

| Feature | Description |
| --- | --- |
| **Minimal Input** | Provide a title, domain, and hypothesis; agents handle the research workflow |
| **Agent-Driven Research** | Finds literature, datasets, and baselines before running experiments |
| **Multi-Provider Support** | Works with Claude Code, Codex, and Antigravity CLI (agy) |
| **[Managed AutoResearch](#autoresearch)** | Build a scored baseline, test improvements, and keep checkpoints |
| **[Research manager](#research-manager)** | Run AutoResearch or Ordinary research autonomously with Auto or review decisions with Full HITL |
| **Domain-Agnostic** | Supports ML, data science, AI, systems, theory, and more |
| **Smart Documentation** | Produces reports, code, results, and optional papers |
| **GitHub Integration** | Optionally creates repositories and pushes results |
| **Harbor Agent** | Runs Harbor instructions through NeuriCo's existing AutoResearch workflow using a locked ACP adapter |

### Harbor agent integration

The experimental, benchmark-focused Harbor adapter converts Harbor's
instruction through the existing local-idea path and runs fresh AutoResearch
in Harbor's supplied workspace. NeuriCo constructs a scored baseline, proposes
improvements, scores candidates, and retains the best checkpoint; paper
generation is disabled. See
[`integrations/harbor/README.md`](integrations/harbor/README.md) for the hosted
manifest, credential contract, and local protocol test.

## Requirements

**Minimal** (choose one):

- **Docker:** [Git](https://git-scm.com/) and a running [Docker](https://docs.docker.com/get-docker/) installation
- **Local `uv`:** Git, Python 3.10+, and [`uv`](https://docs.astral.sh/uv/getting-started/installation/)

**Provider access:**

- [Claude Code](https://docs.anthropic.com/en/docs/claude-code), [Codex](https://github.com/openai/codex), or Antigravity CLI (`agy`; install with `curl -fsSL https://antigravity.google/cli/install.sh | bash`)
- Provider login uses OAuth; provider API keys are not required

**Recommended for GitHub publishing:**

- A classic GitHub token with `repo` scope; [create one](https://github.com/settings/tokens/new) and follow [Configuration](#environment-variables-env)
- Skip this when research should remain local

## Quick start

Choose Docker or local `uv` and use the same route throughout.

### 1. Install

#### Docker

```bash
git clone https://github.com/ChicagoHAI/neurico.git
cd neurico
./neurico setup --quick
```

For Codex or agy, run `./neurico setup` instead.

<details>
<summary>Install the Docker route with one command</summary>

```bash
curl -fsSL https://raw.githubusercontent.com/ChicagoHAI/neurico/main/install.sh | bash
```

The installer clones NeuriCo into `./neurico` and opens the full setup wizard.

</details>

#### Local `uv` (native)

```bash
git clone https://github.com/ChicagoHAI/neurico.git
cd neurico
uv sync
cp .env.example .env
claude  # or: codex, agy
```

More information about provider authentication, workspace location, and
optional services is available under [Configuration](#configuration).

### 2. Write and submit an idea

Create a YAML idea file:

```yaml
idea:
  title: "Do LLMs distinguish causation from correlation?"
  domain: artificial_intelligence
  hypothesis: >
    Explicit causal prompts improve causal-reasoning accuracy compared with
    otherwise equivalent direct prompts.
```

Submit it and keep the printed `<idea_id>`:

| Docker | Local `uv` (native) |
| --- | --- |
| `./neurico submit path/to/idea.yaml` | `uv run python src/cli/submit.py path/to/idea.yaml` |

Additional input formats and submission options are available under [Idea
submission](#idea-submission).

### 3. Choose a research mode

Replace `<idea_id>` with the ID printed during submission. For new iterative
projects, we recommend **[managed AutoResearch](#autoresearch)**.

| Mode | Docker | Local `uv` (native) | Behavior |
| --- | --- | --- | --- |
| **[Standard](#standard)** | `./neurico run <idea_id>` | `uv run python src/core/runner.py <idea_id>` | Run the standalone pipeline once, from resource discovery to paper |
| **[Managed research — web](#web-interface)** | `./neurico hitl-web <idea_id>` | `uv run python src/cli/hitl_web.py <idea_id>` | Click **Start research** to configure the run |
| **[Managed research — terminal](#terminal-interface)** | `./neurico hitl-cli <idea_id>` | `uv run python src/cli/hitl_cli.py <idea_id>` | Enter `/run` to configure the run |

Both manager interfaces offer the same choices. **Research** selects the
workflow. **Auto** controls who makes decisions.

| Research | Auto = Yes (default) | Auto = No (Full HITL) |
| --- | --- | --- |
| **AutoResearch** (default) | The manager directs scored improvement rounds. | You review plans and proposals as the work progresses. |
| **Ordinary** | The manager directs one research pass. | You review key decisions during that pass. |

See [Research modes](#research-modes) for focused mode, time budgets, and compute backends.

## Configuration

### CLI authentication

Sign in with the provider CLI in the environment that runs NeuriCo. For
Claude Code or Codex, run `claude` or `codex`. For Antigravity, use the native
CLI (tested with 1.6.1).

```bash
agy --version
agy login
agy login --status
```

If the session expires, repeat `agy login` and check the status again. Keep
credentials in the CLI's own storage. A host login stored in macOS Keychain
may be unavailable to Docker. In that case, run `./neurico login agy`, sign
in with `agy login` in the container shell, then exit.

Choose **Antigravity** in the managed web interface or select `agy` for
`/run` in the managed terminal client. This selects both the manager and the
workers. See [managed Antigravity runs](docs/HITL_AUTORESEARCH.md#antigravity)
for permissions, resumption and verification.

For direct worker runs, use `--provider agy`. Omit `--model` for the CLI
default or choose a model from `agy models`. Leave `--use-scribe` off because
the integration needs native stream-JSON input and output.

### Workspace configuration

Workspaces default to `workspaces/`. With Docker, change the location through
the configuration menu:

```bash
./neurico config
```

With local `uv`, copy the workspace example and set `parent_dir`:

```bash
cp config/workspace.yaml.example config/workspace.yaml
```

```yaml
workspace:
  parent_dir: "/path/to/your/workspaces"
  auto_create: true
```

### Environment variables (`.env`)

With Docker, configure environment variables through the interactive menu:

```bash
./neurico config
```

With local `uv`, edit `.env` directly. Here's what each variable does:

**GitHub publishing** — `GITHUB_TOKEN` is required only when publishing to
GitHub; `GITHUB_ORG` is optional (uses the personal account if empty)

| Variable | Required | Description |
| --- | --- | --- |
| `GITHUB_TOKEN` | Yes | GitHub Classic Personal Access Token ([create here](https://github.com/settings/tokens/new), select `repo` scope) |
| `GITHUB_ORG` | No | GitHub org name (default: personal account) |

**Hugging Face data upload** is optional. Use `--hf-dataset` or `hf-upload`
to publish selected workspace files. The filter can miss downloads in
`datasets/`. Preview the selection with `./neurico hf-upload <idea_id> --dry-run`.
[Hugging Face integration](docs/HUGGINGFACE_INTEGRATION.md)

| Variable | Required | Description |
| --- | --- | --- |
| `HF_TOKEN` | For upload | Hugging Face token with write access ([create here](https://huggingface.co/settings/tokens)) |
| `HF_ORG` | No | Hugging Face org name (default: the token owner's namespace) |
| `HF_COLLECTION` | No | Collection title to add uploaded datasets to (created if missing) |

<details>
<summary>Paper Finder, scoring verifier, and agent API keys</summary>

**Paper Finder and scoring verifier** — `S2_API_KEY` is required for full
paper-finder, together with `OPENROUTER_KEY` or `OPENAI_API_KEY`. With both set,
paper-finder uses OpenRouter first and falls back to direct OpenAI when the
OpenRouter key is rejected, over its limit, out of credits, or rate limited. Scoring-contract
verification uses OpenRouter if its key is set, otherwise OpenAI, with no fallback. The verifier sends the
declared contract and a bounded allowlist of scorer/function source to the
configured external API; it never
launches a coding agent. OpenRouter requests require zero-data-retention and
deny data collection per request. In HITL mode an unavailable verifier is
reported as `API NOT AVAILABLE`, a malformed response is reported as
`VERIFICATION INCONCLUSIVE`, and manager review continues. In non-HITL
scoring, verification remains a gate and an unavailable API fails the
rule-maker stage. The verifier performs one request with SDK retries disabled
and enforces an outer wall-clock deadline over the complete request.
`COHERE_API_KEY` is optional (improves paper ranking).

| Variable | Required | Description |
| --- | --- | --- |
| `OPENROUTER_KEY` | Yes, unless `OPENAI_API_KEY` is set | OpenRouter access for paper-finder, IdeaHub conversion, LLM repo naming, and experiments that need it |
| `OPENAI_API_KEY` | Yes, unless `OPENROUTER_KEY` is set | Direct OpenAI access (paper-finder's fallback when both keys are set) for paper-finder, IdeaHub conversion, LLM repo naming, and experiments that need it |
| `NEURICO_EVAL_VERIFIER_MODEL` | No | Override the verifier model (`openai/gpt-4.1` through OpenRouter or `gpt-4.1` through OpenAI by default) |
| `S2_API_KEY` | For paper-finder | Semantic Scholar API key ([get here](https://www.semanticscholar.org/product/api)) |
| `COHERE_API_KEY` | No | Improves paper-finder ranking (~7% boost) |

**Agent API Keys** — optional, provided to the agent during automated
experiments

| Variable | Purpose |
| --- | --- |
| `ANTHROPIC_API_KEY` | Claude API access |
| `GOOGLE_API_KEY` | Google AI / Gemini API access |
| `OPENROUTER_KEY` | OpenRouter multi-model access |
| `HF_TOKEN` | Hugging Face model/dataset access (also used by `--hf-dataset`) |
| `WANDB_API_KEY` | Weights & Biases experiment tracking |

</details>

## Idea submission

NeuriCo accepts YAML, Markdown or text, and IdeaHub pages. Follow the
[Idea quickstart](docs/IDEA_QUICKSTART.md) to prepare your first idea. See the
[complete Idea guide](docs/IDEA_GUIDE.md) for all available fields and options.

| Input | Docker | Local `uv` (native) |
| --- | --- | --- |
| YAML | `./neurico submit <idea.yaml>` | `uv run python src/cli/submit.py <idea.yaml>` |
| [Markdown or text](docs/LOCAL_IDEA_SUBMISSION.md) | `./neurico submit-local idea.md` | `uv run python src/cli/submit_local.py idea.md` |
| [IdeaHub](docs/IDEAHUB_INTEGRATION.md) | `./neurico fetch <ideahub_url>` | `uv run python src/cli/fetch_from_ideahub.py <ideahub_url>` |
| [Web form](docs/IDEA_SUBMISSION_WEB.md) | not yet available | `uv run python src/cli/submit_web.py` |

Without `--submit`, Markdown, text, and IdeaHub inputs are converted to a YAML
draft for review; submit the reviewed draft later with the YAML command above.
Add `--submit` to submit the converted YAML directly to NeuriCo.

### Publishing options

If `GITHUB_TOKEN` is configured, submission also creates and prepares a
research repository.

| Flag | Purpose |
| --- | --- |
| `--no-github` | Disable repository creation for this submission |
| `--github-org ORG` | Create the repository in a GitHub organization |
| `--private` | Create a private repository |
| `--no-hash` | Omit the random hash from the generated repository name |
| `--provider NAME`, `--model NAME` | Add the provider and model to the repository name, e.g. `{slug}-{hash}-claude-opus-5-5` |

## Research modes

### Standard

Standard performs one end-to-end research run: it finds resources, designs and
executes experiments, analyzes the results, and writes a paper draft. Choose it
when you want one complete pass without iterative improvement.

| Docker | Local `uv` (native) |
| --- | --- |
| `./neurico run <idea_id>` | `uv run python src/core/runner.py <idea_id>` |

#### Common options

| Flag | Default | Purpose |
| --- | --- | --- |
| `--provider claude\|codex\|agy` | `claude` | Select the research worker provider |
| `--model NAME` | provider CLI default | Select the model every agent stage runs, e.g. `claude-opus-5-5` or `gpt-5.6-sol` |
| `--compute-backend local\|dsi-slurm\|dsi-slurm-native\|modal` | `local` | Select where experiments execute |
| `--timeout SECONDS` | `3600` | Set the experiment-runner timeout |
| `--no-full-permissions` | full permissions | Restore normal provider permission prompts |
| `--no-write-paper` | paper enabled | Skip paper generation |
| `--paper-style neurips\|icml\|acl\|ams` | domain default | Select the paper template |
| `--no-github` | GitHub when configured | Disable GitHub publishing. If `--hf-dataset` is enabled, the dataset must be private. |
| `--hf-dataset` | off | Upload selected workspace files to a Hugging Face dataset ([details](docs/HUGGINGFACE_INTEGRATION.md)) |
| `--force-fresh` | reuse workspace | Ignore an existing workspace and start again |

<details>
<summary>Remote compute backends</summary>

| Backend | Setup |
| --- | --- |
| `modal` | Run `modal token new` on the host. Docker automatically mounts `~/.modal.toml`. |
| `dsi-slurm` | Requires University of Chicago DSI cluster access and an SSH host configured as `login.ds`. |
| `dsi-slurm-native` | Run NeuriCo (local `uv`) directly on the DSI cluster. Jobs are submitted with `sbatch` from the workspace on the shared filesystem — no SSH or rsync. For iterative runs, follow the [managed Native Slurm instructions](#native-slurm). |

</details>

<details>
<summary>Advanced Standard pipeline controls</summary>

| Flag | Purpose |
| --- | --- |
| `--pause-after-resources` | Review resources before experimentation |
| `--skip-resource-finder` | Use an already prepared workspace |
| `--resource-finder-timeout SECONDS` | Change the resource-finder timeout; default `2700` |
| `--use-scribe` | Use the optional notebook-oriented execution path |
| `--enable-scoring` | Add a sealed rule-maker and scorer stage |
| `--comment-mode` | Apply targeted changes from comments in the submitted idea |

</details>

### AutoResearch

Managed AutoResearch builds a scored baseline, proposes changes, runs
experiments, and scores candidates. NeuriCo saves checkpoints and tracks
the research directions you can continue.

#### Start fresh

Open the [web](#web-interface) or [terminal](#terminal-interface) interface.
Choose **Research → AutoResearch**. Leave **Auto** set to **Yes** to let the
manager handle decisions, or choose **No** for Full HITL. Review the
[common options](#managed-options) before starting.

For unattended scripts using local `uv`, use `--hitl-autoresearch cli --auto`
for a fresh managed run and `--hitl-continue-autoresearch cli --auto` to
continue one. Replace `IDEA_ID` with your submitted ID to run three improvement rounds.

```bash
uv run python src/core/runner.py IDEA_ID --hitl-autoresearch cli --auto \
  --autoresearch-iterations 3 --no-github
```

#### Continue an existing AutoResearch workspace

Reopen the same idea and click **Start research** or enter `/run`.
NeuriCo detects the saved research frontier and continues from the selected
checkpoint. The workspace retains its workflow and focused mode.

#### Construct a baseline from Ordinary research

After a completed managed **Ordinary** run, choose **Construct AutoResearch
baseline** when offered in the browser or `construct` at the terminal's
**Action** prompt. This scores the existing work. Reopen the idea to start
improvement rounds from that baseline.

<a id="managed-options"></a>

#### Common options

| Setting | Applies to | How to choose |
| --- | --- | --- |
| **Focused mode** | Both workflows | Enable at workspace creation to pursue one selected direction in AutoResearch or concentrate on the best solution to the supplied task in Ordinary research. |
| **Compute** | Both workflows | Choose **Local** (default) or [Native Slurm](#native-slurm) on a shared cluster. |
| **Iterations** | AutoResearch | Set 1–100 improvement rounds. Both interfaces default to 2. |
| **Budget** | AutoResearch | Enter a total time limit in seconds, such as `3600` for one hour. Leave blank for no time limit. Slurm queue time counts toward this budget. |
| **Proposals** | AutoResearch | Choose **Single** (default), **Independent ranked** to compare proposals, or **Collaborative** to develop a proposal together. |
| **Planning** | AutoResearch | Choose a single planner or a collaborative team. |

<a id="hitl-autoresearch"></a>

### Research manager

The browser and terminal share the same manager, conversation, and workspace.
Choose **Ordinary** for a single managed pass or **AutoResearch** for iterative
improvement. Either workflow supports Auto and Full HITL.

#### Web interface

| Docker | Local `uv` (native) |
| --- | --- |
| `./neurico hitl-web <idea_id>` | `uv run python src/cli/hitl_web.py <idea_id>` |

The web interface opens at `http://localhost:7890`. Opening it does not start
research. Click **Start research**, choose the **Research** workflow,
set **Auto** to **Yes** or **No**, review the settings, and start the run.

| Flag | Default | Purpose |
| --- | --- | --- |
| `--port N` | `7890` | Use a different port |
| `--no-browser` | browser opens | Start the server without opening a browser |

#### Terminal interface

| Docker | Local `uv` (native) |
| --- | --- |
| `./neurico hitl-cli <idea_id>` | `uv run python src/cli/hitl_cli.py <idea_id>` |

Enter `/run`. At **Research**, press Enter for AutoResearch or type `ordinary`.
At `Auto [Y] (Y/n)`, press Enter for Auto or enter `n` for Full HITL.
Follow the remaining prompts to choose compute and run settings.

| Control | Purpose |
| --- | --- |
| `/run` | Configure and start a fresh or continuing HITL run |
| `/status` | Show the current research stage, phase, timer, and next step |
| `/activity` | Show recent durable phase, idea, and review activity |
| `/idea <ID>` | Show the complete record for a specific idea, such as `I7` |
| `/reply <number>` | Choose an option for the active human request |
| `/reply <feedback>` | Resolve a request with free-form feedback |
| `/help` | Show interface commands |
| `/quit` | Close the terminal interface |

See the [managed AutoResearch guide](docs/HITL_AUTORESEARCH.md) for review,
scoring, and recovery.

#### Native Slurm

On DSI, use local `uv` on a [session node](https://cluster-policy.ds.uchicago.edu/using-the-cluster/login-nodes/).
Keep NeuriCo, the workspace, the Python environment, and caches on shared
storage visible to compute nodes at the same paths. Run `uv sync` and sign
in to your provider CLI on the session node.

Start the controller in `tmux` with `uv run python src/cli/hitl_cli.py <idea_id>`.
Enter `/run`, choose **AutoResearch**, select `dsi-slurm-native` at the
**Compute** prompt, and set the [scoring resources](docs/HITL_AUTORESEARCH.md#scoring-resources).
In the browser, choose **Compute → Native Slurm**.

For AutoResearch and baseline construction, choose the scorer's partition,
GPU count and type, CPUs, memory, and time limit. Set the GPU count to zero
for CPU-only scoring. Scripts can supply these settings with
`--compute-backend dsi-slurm-native --scorer-resources FILE`.
Ordinary research skips scorer setup.

The controller submits experiments and the private scorer as separate batch
jobs. A replacement worker can monitor existing experiments within the same
run. If the controller stops unexpectedly, reopen the same idea. NeuriCo
cancels outstanding jobs before recovery and warns the worker to check
partial outputs. See the [Native Slurm guide](docs/HITL_AUTORESEARCH.md#native-slurm).

<details>
<summary>Legacy AutoResearch compatibility for existing workspaces</summary>

The standalone `--autoresearch` and `--continue-autoresearch` flags use the
legacy workflow. Use the [legacy guide](docs/AUTORESEARCH.md) only for
workspaces and scripts that already depend on it. For new autonomous runs,
use `hitl-web` or `hitl-cli` with **Auto → Yes**.

</details>

### Zero-shot baselines

A baseline for comparison with the pipeline: one Claude Code or Codex session
with full permissions and a single instruction takes the idea to a paper.

```bash
./neurico baseline ideas/my_idea.yaml --provider codex --model gpt-5.6-sol
scripts/run_methods.py ideas/my_idea.yaml   # NeuriCo and baselines together
```

More information is available in the [baseline guide](baseline/README.md).

## Docker utilities

```bash
./neurico update   # Pull the latest code and Docker image
./neurico shell    # Open a shell in the container
./neurico help     # Show all commands
```

Set `NEURICO_GPUS` (for example `NEURICO_GPUS=0,2`) to limit a container to
specific host GPUs; by default it sees all of them.

## Research outputs

A research workspace can contain:

```text
workspaces/<research-workspace>/
├── README.md         # Project overview
├── REPORT.md         # Research findings
├── STATE.md          # Pipeline state
├── src/              # Experiment code
├── results/          # Metrics and generated results
├── logs/             # Run logs and transcripts
├── .neurico/runs/    # Managed run data, including Slurm job records and logs
├── artifacts/        # Models and checkpoints
├── scoring/          # When scoring is enabled
├── notebooks/        # With --use-scribe
└── paper_draft/      # When paper writing is enabled
```

Submitted idea files move through `ideas/submitted/`, `ideas/in_progress/`, and
`ideas/completed/` as runs progress. Workspace contents depend on the mode and
run options.

<details>
<summary>Workflow overview</summary>

```mermaid
flowchart LR
    A["Idea (YAML, text, or IdeaHub)"] --> B["Submit and validate"]
    B --> C{"Choose a mode"}
    C --> D["Standard"]
    C --> E{"Research manager"}
    E --> F["AutoResearch"]
    E --> K["Ordinary"]
    F --> L{"Auto setting"}
    K --> L
    L --> M["Yes · Auto"]
    L --> N["No · Full HITL"]
    D --> G["Research workspace"]
    M --> G
    N --> G
    G --> H["Code, results, logs, and reports"]
    G --> I["Optional scoring and paper"]
    G --> J["Optional GitHub publication"]
```

</details>

## Customizing NeuriCo

### Selected domains

| Domain | Examples |
| --- | --- |
| Artificial Intelligence | LLM evaluation, agents, and benchmarking |
| Machine Learning | Model training, evaluation, and tuning |
| Data Science | Statistical analysis and visualization |
| Mathematics | Proofs and formal verification |
| Scientific Computing | Numerical methods and simulation |

See the complete [domain definitions](config/domains.yaml) for all supported
domains and domain keys.

### Templates and skills

Files under `templates/` control NeuriCo's agent behavior. Docker reads these
files directly from the checkout, so changes take effect without rebuilding the
image.

| Behavior | File or directory |
| --- | --- |
| Experiment workflow | `templates/agents/session_instructions.txt` |
| Paper writing | `templates/agents/paper_writer.txt` |
| Resource discovery | `templates/agents/resource_finder.txt` |
| Base research method | `templates/base/researcher.txt` |
| Domain guidance | `templates/domains/<domain>/core.txt` |
| Research skills | [`templates/skills/`](templates/skills/) |
| Domain and skill authoring | [`templates/README.md`](templates/README.md) |

## Documentation

| Guide | What it covers |
| --- | --- |
| [Workflow](docs/WORKFLOW.md) | Setup, idea submission, and research modes for Docker and local `uv` |
| [Idea quickstart](docs/IDEA_QUICKSTART.md) | Prepare and submit a first idea |
| [Idea guide](docs/IDEA_GUIDE.md) | All available idea fields and options |
| [Local idea submission](docs/LOCAL_IDEA_SUBMISSION.md) | Convert Markdown or text and use local resources |
| [IdeaHub](docs/IDEAHUB_INTEGRATION.md) | Import ideas from IdeaHub |
| [Managed AutoResearch](docs/HITL_AUTORESEARCH.md) | Auto and Full HITL, focused mode, scoring, Native Slurm, and recovery |
| [Architecture and roadmap](docs/ARCHITECTURE_AND_ROADMAP.md) | System architecture, template design, and planned directions |
| [GitHub integration](docs/GITHUB_INTEGRATION.md) | Optional repository creation and publishing |
| [Hugging Face integration](docs/HUGGINGFACE_INTEGRATION.md) | Optional upload of a run's data to a Hugging Face dataset |
| [ClawHub skill](clawskill/SKILL.md) | ClawHub discovery and onboarding package |

ClawHub provides installation and onboarding metadata. Run NeuriCo with Docker
or local `uv`. The [documentation index](docs/README.md) separates user guides
from developer, internal, and legacy documents.

## Contributing

Contributions are welcome. Areas of interest include domain templates,
evaluation contracts, experiment integrations, and research-mode improvements.
Open an issue before starting a large change.

## Citation

If you use NeuriCo in research, please cite:

```bibtex
@software{neurico_2025,
  title={NeuriCo: Autonomous Research Framework},
  author={Haokun Liu, Chenhao Tan},
  year={2025},
  url={https://github.com/ChicagoHAI/neurico}
}
```

## Acknowledgments

Some skills in `templates/skills/` were inspired by
[claude-scientific-skills](https://github.com/K-Dense-AI/claude-scientific-skills)
(MIT License, K-Dense Inc.). See [`NOTICE`](NOTICE) for details.

## License

Apache 2.0. See [`LICENSE`](LICENSE).

For questions and feedback, [open an issue](https://github.com/ChicagoHAI/neurico/issues)
or join the [NeuriCo Discord](https://discord.gg/BgkfTvBdbV).
