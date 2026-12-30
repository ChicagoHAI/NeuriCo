"""
Prompt Generator - Combines templates with idea specifications

This module generates complete prompts for research agents by:
1. Loading template files (base + domain-specific)
2. Rendering templates with idea-specific variables
3. Composing multi-layer prompts
"""

from pathlib import Path
from typing import Dict, Any, Optional
import re
import yaml
from jinja2 import Environment, FileSystemLoader
import sys

# Add parent directory to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent))
from core.config_loader import ConfigLoader, normalize_domain
from core.compute_backend import get_runtime_compute_backend
from core.agent_cli import provider_skill_root
from core.research_environment import (
    WorkspaceMode,
    normalize_workspace_mode,
    research_environment_template_variables,
)

# The scoring-only obligation for a required_for_evaluation function, stated
# once. It binds eval.py in the scoring pipeline, so it must never appear in
# ordinary unscored prompts (resource finding included).
MANDATED_FUNCTION_OBLIGATION = (
    "MANDATORY FOR EVALUATION: all evaluation MUST call this function; "
    "never reimplement its metric.")


def mandated_function_obligation(func: Any, scoring_enabled: bool) -> Optional[str]:
    """
    Return the obligation line to render for a local function, or None when
    it must not be rendered (unscored run, or function not mandated).

    Every prompt surface that lists local functions goes through this one
    gate; a new surface that forgets it can only omit the mandate, never
    leak it into an unscored run.
    """
    if scoring_enabled and isinstance(func, dict) and func.get('required_for_evaluation'):
        return MANDATED_FUNCTION_OBLIGATION
    return None


class PromptGenerator:
    """
    Generates research prompts from templates and idea specifications.

    Uses Jinja2 templating to inject idea-specific content into
    structured prompt templates.
    """

    def __init__(
        self,
        template_dir: Optional[Path] = None,
        *,
        workspace_mode: WorkspaceMode | str = WorkspaceMode.NATIVE,
    ):
        """
        Initialize prompt generator.

        Args:
            template_dir: Root directory containing template files.
                         Defaults to project_root/templates/
            workspace_mode: Dependency layout rendered into agent instructions.
        """
        if template_dir is None:
            # Assume we're in src/templates/, go up to project root
            project_root = Path(__file__).parent.parent.parent
            template_dir = project_root / "templates"

        self.template_dir = Path(template_dir)
        self.workspace_mode = normalize_workspace_mode(workspace_mode)

        # Set up Jinja2 environment
        self.env = Environment(
            loader=FileSystemLoader(str(self.template_dir)),
            autoescape=False,
            trim_blocks=True,
            lstrip_blocks=True
        )

        # Add custom filters
        self.env.filters['upper'] = str.upper
        self.env.filters['lower'] = str.lower
        self.env.filters['title'] = str.title
        self.env.globals.update(
            **research_environment_template_variables(self.workspace_mode)
        )

    def _load_template_with_domain_override(self, template_path: str, domain: str) -> str:
        """
        Load a template file, checking for a domain-specific override first.

        Looks for templates/domains/{domain}/{filename} before falling
        back to the universal template at template_path. Override only activates
        if the override file physically exists.

        Args:
            template_path: Path relative to template_dir (e.g. 'agents/resource_finder.txt')
            domain: Domain name (e.g. 'mathematics')

        Returns:
            Template content as string
        """
        filename = Path(template_path).name
        override_path = f"domains/{domain}/{filename}"

        try:
            return self.load_template(override_path)
        except FileNotFoundError:
            return self.load_template(template_path)

    def load_template(self, template_path: str) -> str:
        """
        Load a template file as plain text.

        Args:
            template_path: Path relative to template_dir

        Returns:
            Template content as string
        """
        full_path = self.template_dir / template_path

        if not full_path.exists():
            raise FileNotFoundError(f"Template not found: {full_path}")

        with open(full_path, 'r', encoding='utf-8') as f:
            return f.read()

    def render_template(self, template_content: str, variables: Dict[str, Any]) -> str:
        """
        Render a template string with variables.

        Args:
            template_content: Template string (may contain Jinja2 syntax)
            variables: Dictionary of variables to inject

        Returns:
            Rendered template string
        """
        template = self.env.from_string(template_content)
        return template.render(**variables)

    def generate_research_prompt(self, idea: Dict[str, Any],
                                 root_dir: Optional[Path] = None,
                                 scoring_enabled: bool = False,
                                 include_implicit_time_limit: bool = True,
                                 focused_autoresearch: bool = False,
                                 focused_managed_ordinary: bool = False,
                                 benchmark_mode: bool = False) -> str:
        """
        Generate the main research prompt from an idea specification.

        This composes:
        1. Base researcher template
        2. Domain-specific template
        3. Idea-specific content (hypothesis, constraints, etc.)
        4. (scoring mode) Scoring protocol / output-adherence addendum

        Args:
            idea: Idea specification (parsed from YAML)
            root_dir: Root directory for the research project (for paths)
            scoring_enabled: If True, append base/researcher_scoring_addendum.txt
                             as an extra banner-delimited section. Default False
                             preserves bit-identical behavior to the legacy mode.
            include_implicit_time_limit: If True, ideas with constraints but no
                             explicit time limit retain the legacy 3600-second
                             prompt default.

        Returns:
            Complete research prompt string
        """
        # Extract idea details
        idea_spec = idea.get('idea', {})

        # Load base researcher template
        base_template = self.load_template('base/researcher.txt')

        # Load domain-specific template with intelligent fallback
        config_loader = ConfigLoader()
        domain = idea_spec.get('domain', 'machine_learning')

        # Normalize domain (falls back to default if unknown)
        normalized_domain = normalize_domain(domain)

        if domain != normalized_domain:
            print(f"ℹ️  Domain '{domain}' not recognized, using '{normalized_domain}' template")

        # Try to load domain template
        domain_template = ""
        domain_template_path = f'domains/{normalized_domain}/core.txt'

        try:
            domain_template = self.load_template(domain_template_path)
        except FileNotFoundError:
            # If no specific template exists, try the default domain
            default_domain = config_loader.get_default_domain()
            default_template_path = f'domains/{default_domain}/core.txt'

            print(f"ℹ️  No template for '{normalized_domain}', using '{default_domain}' template")

            try:
                domain_template = self.load_template(default_template_path)
            except FileNotFoundError:
                # Ultimate fallback: no domain-specific guidance
                print("⚠️  No domain templates available, using base template only")
                domain_template = ""

        # Prepare variables for template rendering
        variables = self._prepare_variables(idea_spec, root_dir)
        variables['focused_autoresearch'] = bool(focused_autoresearch)
        variables['focused_managed_ordinary'] = bool(focused_managed_ordinary)
        variables['benchmark_mode'] = bool(benchmark_mode)

        # Compose the full prompt
        prompt_parts = [
            "=" * 80,
            "                    RESEARCH TASK SPECIFICATION",
            "=" * 80,
            "",
            self._generate_task_section(
                idea_spec,
                scoring_enabled=scoring_enabled,
                include_implicit_time_limit=include_implicit_time_limit,
            ),
            "",
            "=" * 80,
            "                 RESEARCH METHODOLOGY (UNIVERSAL)",
            "=" * 80,
            "",
            base_template,
            ""
        ]

        if domain_template:
            prompt_parts.extend([
                "=" * 80,
                f"           DOMAIN-SPECIFIC GUIDELINES: {domain.upper().replace('_', ' ')}",
                "=" * 80,
                "",
                domain_template,
                ""
            ])

        # Scoring-mode addendum: when the rule_maker has written a per-run
        # artifact protocol under scoring/, append the corresponding
        # instructions so the runner reads interface.md and conforms to it.
        # In default (non-scoring) mode this block is skipped and the prompt
        # is bit-identical to the legacy version.
        if scoring_enabled:
            try:
                addendum = self.load_template('base/researcher_scoring_addendum.txt')
            except FileNotFoundError:
                print("⚠️  scoring_enabled=True but "
                      "templates/base/researcher_scoring_addendum.txt not found; "
                      "continuing without scoring addendum")
                addendum = ""
            if addendum:
                prompt_parts.extend([
                    "=" * 80,
                    addendum,
                    ""
                ])

        # Join all parts
        full_prompt = "\n".join(prompt_parts)

        # Render with variables (in case templates use Jinja2 syntax)
        rendered_prompt = self.render_template(full_prompt, variables)

        return rendered_prompt

    def generate_critic_prompt(self, critic_type: str,
                              idea: Dict[str, Any],
                              run_dir: Path) -> str:
        """
        Generate a critic/evaluation prompt.

        Args:
            critic_type: Type of critic (code_quality, scientific_rigor, reproducibility)
            idea: Original idea specification
            run_dir: Directory containing research outputs

        Returns:
            Complete critic prompt string
        """
        # Load critic template
        critic_template_path = f'evaluation/{critic_type}.txt'

        try:
            critic_template = self.load_template(critic_template_path)
        except FileNotFoundError:
            raise ValueError(f"Unknown critic type: {critic_type}")

        # Prepare variables
        idea_spec = idea.get('idea', {})
        variables = {
            'idea': idea_spec,
            'run_dir': str(run_dir),
            'notebooks_dir': str(run_dir / 'notebooks'),
            'results_dir': str(run_dir / 'results'),
            'logs_dir': str(run_dir / 'logs'),
        }

        # Compose prompt
        prompt = f"""
{'='*80}
EVALUATION TASK: {critic_type.upper().replace('_', ' ')}
{'='*80}

Research to Evaluate: {idea_spec.get('title', 'Untitled')}
Location: {run_dir}

{'='*80}

{critic_template}
"""

        # Render with variables
        rendered_prompt = self.render_template(prompt, variables)

        return rendered_prompt

    def _prepare_variables(self, idea_spec: Dict[str, Any],
                          root_dir: Optional[Path] = None) -> Dict[str, Any]:
        """
        Prepare variables dictionary for template rendering.

        Args:
            idea_spec: Idea specification
            root_dir: Root directory for paths

        Returns:
            Dictionary of template variables
        """
        if root_dir is None:
            root_dir = Path.cwd()

        variables = {
            'idea': idea_spec,
            'root_dir': str(root_dir),
            'title': idea_spec.get('title', 'Untitled Research'),
            'domain': idea_spec.get('domain', 'unknown'),
            'hypothesis': idea_spec.get('hypothesis', 'No hypothesis specified'),
            'constraints': idea_spec.get('constraints', {}),
            'expected_outputs': idea_spec.get('expected_outputs', []),
            'evaluation_criteria': idea_spec.get('evaluation_criteria', []),
            'background': idea_spec.get('background', {}),
            'methodology': idea_spec.get('methodology', {}),
        }

        return variables

    def _generate_task_section(self, idea_spec: Dict[str, Any],
                               scoring_enabled: bool = False,
                               include_implicit_time_limit: bool = True) -> str:
        """
        Generate the task-specific section of the prompt.

        This section contains idea-specific details like hypothesis,
        constraints, expected outputs, etc.

        Args:
            idea_spec: Idea specification
            scoring_enabled: If True, render scoring-only obligations such as
                             required_for_evaluation. Ordinary research runs
                             are unscored, so those obligations are omitted.
            include_implicit_time_limit: If True, preserve the legacy
                             3600-second default when no limit is declared.

        Returns:
            Formatted task section string
        """
        lines = []

        # Title
        title = idea_spec.get('title', 'Untitled Research')
        lines.append(f"## RESEARCH TITLE\n\n{title}\n")

        # Domain
        domain = idea_spec.get('domain', 'unknown')
        lines.append(f"## RESEARCH DOMAIN\n\n{domain.replace('_', ' ').title()}\n")

        # Hypothesis
        hypothesis = idea_spec.get('hypothesis', 'No hypothesis specified')
        lines.append(f"## HYPOTHESIS / RESEARCH QUESTION\n\n{hypothesis}\n")

        # Background (if provided)
        background = idea_spec.get('background', {})
        if background:
            lines.append("## BACKGROUND\n")

            if 'description' in background and background['description']:
                lines.append("### User-Provided Instructions and Context:\n")
                lines.append(f">>> {background['description']} <<<\n")
                lines.append("(Note: Follow any specific instructions above with high priority)\n")

            if 'papers' in background and background['papers']:
                lines.append("### Relevant Papers:\n")
                for paper in background['papers']:
                    if 'url' in paper:
                        lines.append(f"- [{paper.get('description', 'Paper')}]({paper['url']})")
                    elif 'path' in paper:
                        lines.append(f"- {paper.get('description', 'Paper')}: {paper['path']}")
                lines.append("")

            if 'datasets' in background and background['datasets']:
                lines.append("### Datasets:\n")
                for dataset in background['datasets']:
                    name = dataset.get('name', 'Unknown')
                    source = dataset.get('source', 'Unknown source')
                    desc = dataset.get('description', '')
                    lines.append(f"- **{name}**: {source}")
                    if desc:
                        lines.append(f"  {desc}")
                lines.append("")

            if 'code_references' in background and background['code_references']:
                lines.append("### Code References:\n")
                lines.append("**IMPORTANT**: The following repositories are specifically mentioned and MUST be downloaded and explored:\n")
                for repo in background['code_references']:
                    if isinstance(repo, dict):
                        repo_url = repo.get('repo', repo.get('url', ''))
                        desc = repo.get('description', 'Code repository')
                        lines.append(f"- **{desc}**")
                        lines.append(f"  - URL: {repo_url}")
                        lines.append(
                            "  - ACTION REQUIRED: Clone this repository and explore its capabilities"
                        )
                    else:
                        lines.append(f"- {repo}")
                lines.append("")

        # Local resources (staged into the workspace before any agent runs)
        local_resources = idea_spec.get('local_resources', {})
        if local_resources:
            lines.append("## LOCAL RESOURCES (STAGED IN WORKSPACE)\n")
            lines.append("The submitter declared resources that already exist in this workspace.")
            lines.append("Their stated usage is BINDING: use them exactly as described, and do")
            lines.append("NOT download, re-collect, or reimplement substitutes.\n")

            for dataset in local_resources.get('datasets') or []:
                if not isinstance(dataset, dict):
                    continue
                lines.append(f"### Dataset: {dataset.get('path', 'unknown')}")
                lines.append(f"- **Usage**: {dataset.get('usage', 'not stated')}")
                lines.append("")

            for func in local_resources.get('functions') or []:
                if not isinstance(func, dict):
                    continue
                entrypoint = func.get('entrypoint', 'unknown')
                lines.append(f"### Function: {entrypoint}() in {func.get('path', 'unknown')}")
                lines.append(f"- **Usage**: {func.get('usage', 'not stated')}")
                obligation = mandated_function_obligation(func, scoring_enabled)
                if obligation:
                    lines.append(f"- **{obligation}**")
                lines.append("")

        # Methodology (if provided)
        methodology = idea_spec.get('methodology', {})
        if methodology:
            lines.append("## PROPOSED METHODOLOGY\n")

            if 'approach' in methodology and methodology['approach']:
                lines.append(f"**Approach**: {methodology['approach']}\n")

            if 'steps' in methodology and methodology['steps']:
                lines.append("**Steps**:")
                for i, step in enumerate(methodology['steps'], 1):
                    lines.append(f"{i}. {step}")
                lines.append("")

            if 'baselines' in methodology and methodology['baselines']:
                lines.append(f"**Baselines**: {', '.join(methodology['baselines'])}\n")

            if 'metrics' in methodology and methodology['metrics']:
                lines.append(f"**Evaluation Metrics**: {', '.join(methodology['metrics'])}\n")

        # Constraints
        constraints = idea_spec.get('constraints', {})
        if constraints:
            lines.append("## CONSTRAINTS\n")

            compute = constraints.get('compute', 'any')
            lines.append(f"- **Compute**: {compute}")

            time_limit = constraints.get('time_limit')
            if time_limit is not None or include_implicit_time_limit:
                time_limit = 3600 if time_limit is None else time_limit
                hours = time_limit // 3600
                minutes = (time_limit % 3600) // 60
                time_str = f"{hours}h {minutes}m" if hours > 0 else f"{minutes}m"
                lines.append(f"- **Time Limit**: {time_str} ({time_limit} seconds)")

            if 'memory' in constraints:
                lines.append(f"- **Memory**: {constraints['memory']}")

            if 'budget' in constraints:
                lines.append(f"- **Budget**: ${constraints['budget']:.2f}")

            if 'dependencies' in constraints and constraints['dependencies']:
                lines.append(f"- **Dependencies**: {', '.join(constraints['dependencies'])}")

            lines.append("")

        # Expected Outputs
        expected_outputs = idea_spec.get('expected_outputs', [])
        if expected_outputs:
            lines.append("## EXPECTED OUTPUTS\n")
            lines.append("Your research MUST produce the following outputs:\n")

            for output in expected_outputs:
                output_type = output.get('type', 'unknown')
                format_spec = output.get('format', 'unknown')
                desc = output.get('description', '')

                lines.append(f"### {output_type.title()} Output")
                lines.append(f"- **Format**: {format_spec}")

                if 'fields' in output and output['fields']:
                    lines.append(f"- **Fields**: {', '.join(output['fields'])}")

                if desc:
                    lines.append(f"- **Description**: {desc}")

                lines.append("")

        # Evaluation Criteria
        eval_criteria = idea_spec.get('evaluation_criteria', [])
        if eval_criteria:
            lines.append("## SUCCESS CRITERIA\n")
            lines.append("Your research will be evaluated on:\n")
            for criterion in eval_criteria:
                lines.append(f"- {criterion}")
            lines.append("")

        # Structured user evaluation spec (applied verbatim by the rule maker)
        evaluation = idea_spec.get('evaluation', {})
        if evaluation:
            lines.append("## USER EVALUATION SPEC (APPLY FAITHFULLY)\n")
            lines.append("The submitter stated these metrics explicitly. They are transcribed")
            lines.append("verbatim into the scoring contract; produce results in these exact terms:\n")

            for metric in evaluation.get('metrics') or []:
                if not isinstance(metric, dict):
                    continue
                entry = f"- **{metric.get('name', 'unnamed')}**: {metric.get('definition', '')}"
                if metric.get('target'):
                    entry += f" | Target: {metric['target']}"
                lines.append(entry)

            if evaluation.get('results_format'):
                lines.append(f"- **Results format**: {evaluation['results_format']}")
            lines.append("")

        return "\n".join(lines)

    def generate_paper_writer_prompt(self, work_dir: Path, style: str = "neurips",
                                      style_config: Optional[Dict[str, Any]] = None,
                                      provider: str = "claude",
                                      domain: str = 'general') -> str:
        """
        Generate paper writer prompt from template.

        Args:
            work_dir: Workspace directory with experiment results
            style: Paper style (neurips, icml, acl, or any custom style)
            style_config: Style configuration dict with package_name, package_options, bib_style
            provider: AI provider (claude, codex, agy) for skill path resolution
            domain: Research domain for template override lookup

        Returns:
            Complete prompt string for paper writing
        """
        # Load template (with domain override if available)
        template = self._load_template_with_domain_override('agents/paper_writer.txt', domain)

        # Load experiment results
        report_content = ""
        planning_content = ""
        lit_review_content = ""

        report_path = work_dir / "REPORT.md"
        planning_path = work_dir / "planning.md"
        lit_review_path = work_dir / "literature_review.md"

        if report_path.exists():
            report_content = report_path.read_text(encoding='utf-8')
        else:
            report_content = "No REPORT.md found"

        if planning_path.exists():
            planning_content = planning_path.read_text(encoding='utf-8')
        else:
            planning_content = "No planning.md found"

        if lit_review_path.exists():
            lit_review_content = lit_review_path.read_text(encoding='utf-8')
        else:
            lit_review_content = "No literature_review.md found"

        # Determine author line from idea metadata
        author_line = "NeuriCo"
        idea_yaml_path = work_dir / ".neurico" / "idea.yaml"
        if idea_yaml_path.exists():
            try:
                idea_meta = yaml.safe_load(idea_yaml_path.read_text(encoding='utf-8'))
                submitter = idea_meta.get('idea', {}).get('metadata', {}).get('author')
                if submitter:
                    author_line = f"{submitter} and NeuriCo"
            except Exception:
                pass

        # Default style config if not provided
        if style_config is None:
            style_config = {
                'package_name': style,
                'package_options': '',
                'bib_style': 'plainnat'
            }

        # Build usepackage line based on config
        package_name = style_config.get('package_name', style)
        package_options = style_config.get('package_options', '')
        if package_options:
            usepackage_line = f"\\usepackage[{package_options}]{{{package_name}}}"
        else:
            usepackage_line = f"\\usepackage{{{package_name}}}"

        # Resolve provider-specific skill path
        skill_root = provider_skill_root(provider)
        skill_path = f"{skill_root}/paper-writer/SKILL.md"
        figures_skill_path = f"{skill_root}/scientific-figures/SKILL.md"

        # Prepare variables
        variables = {
            'style': style.upper(),
            'style_lower': style.lower(),
            'package_name': package_name,
            'package_options': package_options,
            'usepackage_line': usepackage_line,
            'bib_style': style_config.get('bib_style', 'plainnat'),
            'report_content': report_content,
            'planning_content': planning_content,
            'lit_review_content': lit_review_content,
            'author_line': author_line,
            'skill_path': skill_path,
            'figures_skill_path': figures_skill_path,
        }

        return self.render_template(template, variables)

    @staticmethod
    def _skill_root_for_provider(provider: str) -> str:
        return provider_skill_root(provider)

    def _generate_compute_backend_section(
        self, idea_spec: Dict[str, Any], mode: str, provider: str = "claude"
    ) -> str:
        """
        Generate operational compute-backend constraints for execution agents.

        Missing --compute-backend means local and intentionally emits nothing.
        """
        backend = get_runtime_compute_backend(idea_spec)
        if backend == "local":
            return ""
        if backend == "modal" and mode == "comment":
            return ""

        skill_root = self._skill_root_for_provider(provider)
        dsi_skill_path = f"{skill_root}/dsi-slurm/SKILL.md"
        dsi_native_skill_path = f"{skill_root}/dsi-slurm-native/SKILL.md"
        summary_target = "REPORT.md"
        if mode == "comment":
            summary_target = "REPORT.md or the comment-handler summary"

        backend_sections = {
            "dsi-slurm-native": f"""
════════════════════════════════════════════════════════════════════════════════
COMPUTE BACKEND: dsi-slurm-native
════════════════════════════════════════════════════════════════════════════════

NeuriCo is running directly on the DSI cluster (controller host). This
workspace is on the cluster's shared filesystem, so Slurm jobs can read and
write it in place. There is no remote workspace, no SSH hop, and no rsync.

Use the `{skill_root}/dsi-slurm-native/` skill for any training, evaluation,
or batch execution. Before writing or submitting Slurm jobs, read
`{dsi_native_skill_path}` and follow its guidance.

Keep the controller lightweight. Do not run training, evaluation, model
selection, benchmarking, scored-output generation, smoke tests, or
result-changing validation here. Local commands may inspect files, edit code,
prepare scripts, package inputs, and verify results that jobs wrote.

DSI Slurm (`sbatch`, `srun`, `salloc`, run directly here) is the only allowed
compute surface for experiment workload.

When using this backend:

1. Submit jobs with the workspace root as the working directory
   (`sbatch --chdir="$PWD"`), so outputs land at the same relative paths.
2. Run the skill's setup/discovery checks before the first submission.
   Surface missing account, partition, module, storage, or GPU details in the
   final report instead of guessing.
3. Start with a cheap smoke job when possible, then scale to the full run.
4. Write each job's Slurm logs and `job.json` under
   `dsi-slurm-artifacts/<JOB_ID>/`. NeuriCo runtime archives that directory
   into logs after the stage.
5. Do not leave jobs running when you finish; cancel anything you no longer
   need with `scancel`.
6. Do not write important outputs only to node-local scratch; copy them into
   the workspace before the job ends.

Do not use SSH to `login.ds`, Modal, or any other backend unless the user
reruns NeuriCo with a different `--compute-backend`.

If `{dsi_native_skill_path}` is missing, `sbatch` is unavailable, or required
details such as account, partition, or GPU type are unavailable, do not switch
to another backend. Record the missing requirement clearly in
{summary_target}, mark the experiment as blocked by configuration, and keep any
local preparatory work reproducible.

""",
            "dsi-slurm": f"""
════════════════════════════════════════════════════════════════════════════════
COMPUTE BACKEND: dsi-slurm
════════════════════════════════════════════════════════════════════════════════

Use the `{skill_root}/dsi-slurm/` skill for any cluster training, evaluation,
or batch execution. Before writing or submitting Slurm jobs, read
`{dsi_skill_path}` and follow its guidance.

The local workspace is for orchestration and reporting only. Do not run
training, evaluation, model selection, benchmarking, scored-output generation,
smoke tests, or result-changing validation locally.

Local commands may inspect files, edit code, prepare scripts, package inputs,
and verify already-copied results only.

DSI Slurm is the only allowed compute surface for experiment workload.

When using this backend:

1. Use the operating guidance and resource conventions from the `dsi-slurm`
   skill. Do not hand-write an unrelated cluster workflow.
2. NeuriCo runtime creates the remote workspace and records it in
   `.neurico/dsi_slurm_remote_workspace.json`. Use only that remote workspace.
   Do not create, choose, or reuse another remote root.
3. Run the skill's setup/discovery checks before the first cluster submission.
   Surface missing account, partition, module, storage, or GPU details in the
   final report instead of guessing.
4. Start with a cheap smoke job when possible, then scale to the full run.
5. You are responsible for copying required experiment outputs from the remote
   workspace back to the same relative paths in the local workspace before
   reporting success. This includes configs, checkpoints, metrics, reports,
   figures, predictions, evaluation outputs, and files required by scoring.
6. Copy each terminal job's `dsi-slurm-artifacts/<JOB_ID>/` bundle back to the
   local workspace. NeuriCo runtime archives local `dsi-slurm-artifacts/` into
   logs after the stage.
7. Do not remove the remote workspace. NeuriCo runtime removes it after the
   stage finishes.
8. At the end of the run, the local workspace must contain enough information
   to reproduce or resume the experiment without relying on hidden cluster
   state.

Do not use Modal, local GPU fallback, or any other off-machine backend unless
the user reruns NeuriCo with a different `--compute-backend`.

If `{dsi_skill_path}` is missing, or required DSI Slurm details such as
account, partition, GPU type, or submission access are unavailable, do not
submit jobs and do not switch to another backend. Record the missing
requirement clearly in {summary_target}, mark the experiment as blocked by
configuration, and keep any local preparatory work reproducible.

""",
            "modal": """
════════════════════════════════════════════════════════════════════════════════

COMPUTE BACKENDS BEYOND THE LOCAL CONTAINER
────────────────────────────────────────────────────────────────────────────────

If your experiment needs model training, fine-tuning, or LLM serving that
exceeds the local Docker container's GPU (or there is no local GPU), check
.claude/skills/ for a compute backend that fits.

DISCOVERY (do not hard-code a specific backend):

1. List candidate skills in one shot:
       grep -l "compute-backend" .claude/skills/*/SKILL.md
   That returns every SKILL.md whose frontmatter declares the
   `compute-backend` tag. Don't read every SKILL.md linearly.
2. For each match, read the frontmatter section only (top of file, between
   the `---` fences) to learn which sub-tag it carries:
   - Tag `training` → fine-tuning, LoRA SFT, full SFT, data prep, GPU eval
   - Tag `serving` → deploying a model as an HTTPS endpoint for queries
3. Pick the backend that matches your need; read its SKILL.md end-to-end
   before writing any code that uses it. The skill describes a setup doctor,
   a scaffolder, and a leave-no-trace lifecycle that you MUST follow — your
   scaffolded script will call lifecycle.register() / pull_all() /
   teardown() automatically.

REQUIREMENTS WHEN A COMPUTE BACKEND IS USED:

✓ Use the skill's scaffolder to generate the off-machine app — do NOT
  hand-write volume / environment / app names. The lifecycle sweep finds
  resources by name and only the scaffolder names them correctly.
✓ Run the skill's setup doctor (e.g. `check_modal_setup.py`) BEFORE the
  first off-machine call. Surface its `fix:` output if anything fails.
✓ Pull all training logs, trained models, run configs, and metadata into
  the workspace BEFORE teardown — the skill enforces this, do not override.
✓ At the end of the run the workspace must contain enough to reproduce the
  experiment without any cloud-side state.

✗ Do not assume Modal specifically. The skills directory may grow other
  backends; the discovery + reproducibility contract above applies to all.

If no compute-backend skill is present and the experiment cannot run on the
local container, document the gap in REPORT.md and reduce model scale until
it fits.

════════════════════════════════════════════════════════════════════════════════

""",
        }

        return backend_sections.get(backend, "")

    def generate_session_instructions(self, prompt: str, work_dir: str,
                                       use_scribe: bool = False, domain: str = 'general',
                                       idea_spec: Optional[Dict[str, Any]] = None,
                                       provider: str = "claude",
                                       scoring_enabled: bool = False,
                                       phase_name: str = "experiment_runner",
                                       focused_autoresearch: bool = False,
                                       focused_managed_ordinary: bool = False,
                                       benchmark_mode: bool = False,
                                       full_permissions: bool = True) -> str:
        """
        Generate session instructions from template.

        Args:
            prompt: The research task prompt (from generate_research_prompt)
            work_dir: Working directory path for the research
            use_scribe: If True, include notebook instructions; if False, use Python scripts
            domain: Research domain for template override lookup
            scoring_enabled: If True, render scoring-only obligations
                             (required_for_evaluation) in the resource contract
            phase_name: Pipeline phase whose STATE.md notes block this agent owns

        Returns:
            Complete session instructions string
        """
        # Load template (with domain override if available)
        template = self._load_template_with_domain_override('agents/session_instructions.txt', domain)

        # Extract user instructions
        user_instructions = self._extract_user_instructions(prompt)

        # Build priority section
        priority_section = ""
        if user_instructions:
            priority_section = f'''
════════════════════════════════════════════════════════════════════════════════
⚠️  HIGHEST PRIORITY: USER-PROVIDED INSTRUCTIONS
════════════════════════════════════════════════════════════════════════════════

The idea submitter has provided SPECIFIC INSTRUCTIONS that MUST take precedence
over the general research workflow. Read carefully and follow these:

{user_instructions}

────────────────────────────────────────────────────────────────────────────────
IMPORTANT: The above instructions from the user have HIGHER PRIORITY than the
general workflow steps below. If there is any conflict between user instructions
and the general workflow, ALWAYS follow the user's instructions.
────────────────────────────────────────────────────────────────────────────────

'''

        # Local resource contract: read from the structured idea fields, not
        # from the rendered prompt, so it cannot be lost to regex extraction
        priority_section += self._generate_local_resource_contract(
            idea_spec or {}, scoring_enabled=scoring_enabled)
        priority_section += self._generate_agy_normal_permissions_checkpoint_guidance(
            provider=provider,
            full_permissions=full_permissions,
            benchmark_mode=benchmark_mode,
        )

        # Code workflow instructions depend on whether we're using notebooks or scripts
        if use_scribe:
            session_start = "Start a new session for research execution."
            code_workflow = "✓ Use Jupyter notebooks as needed for experiments and analysis"
            code_reminder = "- Use Jupyter notebooks for experiments and analysis (saved in notebooks/ directory)"
        else:
            session_start = "Begin research execution."
            code_workflow = "✓ Write Python scripts in src/ directory for experiments and analysis"
            code_reminder = "- Write Python scripts (.py) in src/ for experiments (NOT Jupyter notebooks)"

        from core.native_slurm import WORKER_INSTRUCTIONS, service_for

        compute_backend_section = (
            WORKER_INSTRUCTIONS if service_for(Path(work_dir))
            else self._generate_compute_backend_section(
                idea_spec or {}, mode="experiment", provider=provider
            )
        )
        try:
            max_directions = int((idea_spec or {}).get('max_directions', 3))
        except (TypeError, ValueError):
            max_directions = 3
        max_directions = max(1, min(max_directions, 10))
        state_contract = self.render_template(
            self.load_template('agents/state_contract.txt'),
            {
                'max_directions': max_directions,
                'phase_name': phase_name,
                'focused_autoresearch': bool(focused_autoresearch),
                'focused_managed_ordinary': bool(focused_managed_ordinary),
            },
        )

        # Prepare variables
        variables = {
            'session_start': session_start,
            'priority_section': priority_section,
            'compute_backend_section': compute_backend_section,
            'code_workflow': code_workflow,
            'code_reminder': code_reminder,
            'prompt': prompt,
            'work_dir': work_dir,
            'max_directions': max_directions,
            'state_contract': state_contract,
            'focused_autoresearch': bool(focused_autoresearch),
            'focused_managed_ordinary': bool(focused_managed_ordinary),
            'benchmark_mode': bool(benchmark_mode),
        }

        rendered = self.render_template(template, variables)
        # Domain overrides predate the shared state contract and may not have
        # the placeholder. Ensure every experiment runner receives it.
        if 'RESEARCH STATE CONTRACT' not in rendered:
            rendered = state_contract + "\n" + rendered
        return rendered

    @staticmethod
    def _generate_agy_normal_permissions_checkpoint_guidance(
        *,
        provider: str,
        full_permissions: bool,
        benchmark_mode: bool = False,
    ) -> str:
        """Preventive file-based checkpoint guidance for headless agy normal permissions."""
        if provider != "agy" or full_permissions:
            return ""
        final_target = (
            "required task deliverables on disk"
            if benchmark_mode
            else "final deliverables including `REPORT.md` on disk"
        )
        return f"""
HEADLESS CHECKPOINTING (NORMAL PERMISSIONS)
────────────────────────────────────────────────────────────────────────────────
This session runs headless `agy` without full command-approval bypass. Commands
requiring interactive approval are auto-denied and can abort the turn.

- Do NOT run `git add`, `git commit`, or other Git write/checkpoint commands.
  NeuriCo handles repository commits after the session completes.
- Save durable file-based checkpoints inside the workspace instead: persist
  intermediate configs, metrics, and artifacts under `results/`, record phase
  milestones in `planning.md` and your `STATE.md` notes block, and write the
  {final_target}.

"""

    def _generate_local_resource_contract(self, idea_spec: Dict[str, Any],
                                          scoring_enabled: bool = False) -> str:
        """
        Build the binding local-resource banner for session instructions.

        Reads idea.local_resources directly (the staged, workspace-relative
        paths) and renders a HIGHEST PRIORITY block so the contract survives
        even when no free-text user instructions were extracted.

        Args:
            idea_spec: Inner idea dictionary (idea['idea'])
            scoring_enabled: If True, render scoring-only obligations such as
                             required_for_evaluation; unscored runs omit them

        Returns:
            Banner string, or empty string when no local resources declared
        """
        resources = idea_spec.get('local_resources')
        if not isinstance(resources, dict):
            return ""

        lines = []
        for dataset in resources.get('datasets') or []:
            if isinstance(dataset, dict) and dataset.get('path'):
                lines.append(f"- Dataset {dataset['path']}: {dataset.get('usage', 'usage not stated')}")

        for func in resources.get('functions') or []:
            if isinstance(func, dict) and func.get('path'):
                entrypoint = func.get('entrypoint', 'unknown')
                line = f"- Function {entrypoint}() in {func['path']}: {func.get('usage', 'usage not stated')}"
                obligation = mandated_function_obligation(func, scoring_enabled)
                if obligation:
                    line += f"\n  {obligation}"
                lines.append(line)

        if not lines:
            return ""

        listing = "\n".join(lines)
        return f'''
════════════════════════════════════════════════════════════════════════════════
⚠️  BINDING LOCAL RESOURCES (STAGED IN THIS WORKSPACE)
════════════════════════════════════════════════════════════════════════════════

The submitter declared these resources. They are already staged at the paths
below (relative to the workspace root). Their stated usage is binding: use
them exactly as described, and do NOT download, re-collect, or reimplement
substitutes.

{listing}

────────────────────────────────────────────────────────────────────────────────

'''

    def _extract_user_instructions(self, prompt: str) -> str:
        """
        Extract user-provided instructions from the prompt.

        Looks for content in the "User-Provided Instructions and Context" section
        or any content marked with >>> <<< delimiters.

        Args:
            prompt: The research task prompt

        Returns:
            Extracted user instructions, or empty string if none found
        """
        import re

        # Look for explicitly marked user instructions section
        pattern = r'###\s*User-Provided Instructions and Context:\s*\n>>>\s*(.*?)\s*<<<'
        match = re.search(pattern, prompt, re.DOTALL | re.IGNORECASE)
        if match:
            instructions = match.group(1).strip()
            # Only return if there's substantial content (not just whitespace)
            if instructions and len(instructions) > 20:
                return instructions

        # Also check for description content that looks like instructions
        # (contains action words like "run", "test", "implement", "use", etc.)
        desc_pattern = r'description:\s*["\']?(.*?)["\']?\s*(?:\n|$)'
        desc_match = re.search(desc_pattern, prompt, re.DOTALL | re.IGNORECASE)
        if desc_match:
            desc = desc_match.group(1).strip()
            # Check if description contains actionable instructions
            action_words = ['run', 'test', 'implement', 'use', 'focus', 'try', 'ensure', 'make sure', 'should', 'must']
            if any(word in desc.lower() for word in action_words) and len(desc) > 50:
                return desc

        return ""

    def generate_resource_finder_prompt(
        self,
        idea: Dict[str, Any],
        *,
        hitl_runtime_completion: bool = False,
        provider: str = "claude",
        hitl_phase: Optional[str] = None,
        scoring_enabled: bool = False,
        objective: str = "",
        invocation_mode: str = "bootstrap",
        focused_autoresearch: bool = False,
        focused_managed_ordinary: bool = False,
    ) -> str:
        """
        Generate resource finder prompt from template.

        Args:
            idea: Full idea specification (YAML dict)

        Returns:
            Complete prompt string for resource finder agent
        """
        if hitl_phase not in {None, "plan", "execution", "review", "discussion"}:
            raise ValueError(f"Unsupported HITL resource-finder phase: {hitl_phase}")
        if hitl_phase is not None and not hitl_runtime_completion:
            raise ValueError("HITL resource-finder phases require HITL runtime completion mode.")
        if invocation_mode not in {"bootstrap", "additive"}:
            raise ValueError(
                "Resource-finder invocation_mode must be 'bootstrap' or 'additive'."
            )

        idea_spec = idea.get('idea', {})
        domain = idea_spec.get('domain', 'general')

        # Plan and review receive research context only. The full ordinary
        # resource-finder procedure is execution-only in HITL mode.
        template = ""
        if hitl_phase in {None, "execution"}:
            template = self._load_template_with_domain_override('agents/resource_finder.txt', domain)

        # Extract key information
        title = idea_spec.get('title', 'Untitled Research')
        hypothesis = idea_spec.get('hypothesis', '')
        domain = idea_spec.get('domain', 'general')
        background = idea_spec.get('background', {})
        constraints = idea_spec.get('constraints', {})

        # Build research context section
        research_context = f"""
═══════════════════════════════════════════════════════════════════════════════
                         RESEARCH TOPIC SPECIFICATION
═══════════════════════════════════════════════════════════════════════════════

RESEARCH TITLE:
{title}

RESEARCH HYPOTHESIS:
{hypothesis}

RESEARCH DOMAIN:
{domain}
"""

        if objective.strip():
            research_context += (
                "\nRESOURCE-FINDING OBJECTIVE FOR THIS INVOCATION:\n"
                f"{objective.strip()}\n"
            )

        # Add background information if provided
        if background:
            research_context += "\nBACKGROUND INFORMATION:\n"

            # Harbor keeps the complete task here; the hypothesis may be shortened.
            if focused_managed_ordinary and background.get('description'):
                research_context += (
                    "\n### User-Provided Instructions and Context:\n\n"
                    f">>> {background['description']} <<<\n\n"
                    "(Note: Follow any specific instructions above with high priority)\n"
                )

            if 'context' in background:
                research_context += f"\nContext:\n{background['context']}\n"

            if 'papers' in background and background['papers']:
                research_context += "\nRelevant papers mentioned:\n"
                for paper in background['papers']:
                    if isinstance(paper, dict):
                        research_context += f"- {paper.get('title', 'Unknown')}"
                        if 'url' in paper:
                            research_context += f" ({paper['url']})"
                        research_context += "\n"
                    else:
                        research_context += f"- {paper}\n"

            if 'datasets' in background and background['datasets']:
                research_context += "\nRelevant datasets mentioned:\n"
                for dataset in background['datasets']:
                    if isinstance(dataset, dict):
                        research_context += f"- {dataset.get('name', 'Unknown')}"
                        if 'source' in dataset:
                            research_context += f" (from: {dataset['source']})"
                        research_context += "\n"
                    else:
                        research_context += f"- {dataset}\n"

            if 'code_references' in background and background['code_references']:
                if hitl_phase == "discussion":
                    research_context += "\n**REQUIRED CODE REFERENCES**:\n"
                    research_context += (
                        "The following repositories are required research inputs for "
                        "the eventual resource-finder plan:\n"
                    )
                else:
                    research_context += "\n**CRITICAL - REPOSITORIES TO CLONE**:\n"
                    research_context += "The following repositories are EXPLICITLY SPECIFIED by the user and MUST be cloned:\n"
                for repo in background['code_references']:
                    if isinstance(repo, dict):
                        repo_url = repo.get('repo', repo.get('url', ''))
                        desc = repo.get('description', 'Code repository')
                        research_context += f"- {desc}\n"
                        research_context += f"  URL: {repo_url}\n"
                        if hitl_phase == "discussion":
                            research_context += (
                                "  → Discuss how the eventual plan should use this "
                                "repository; do not clone it during this task.\n"
                            )
                        elif hitl_phase in {"plan", "review"}:
                            research_context += (
                                "  → Account for this repository in the living plan; "
                                "do not clone it in this phase.\n"
                            )
                        else:
                            research_context += "  → You MUST clone this repository to code/ directory\n"
                    else:
                        research_context += f"- {repo}\n"
                if hitl_phase == "discussion":
                    research_context += (
                        "\nTreat these repositories as binding inputs when comparing "
                        "possible resource-finding plans.\n"
                    )
                elif hitl_phase in {"plan", "review"}:
                    research_context += (
                        "\nThese repositories are required research inputs. Record their "
                        "execution treatment in the living plan.\n"
                    )
                else:
                    research_context += "\nThese are NOT optional - they are specified by the research author.\n"

            if 'related_work' in background:
                research_context += f"\nRelated work:\n{background['related_work']}\n"

        # Add staged local resources if declared (already copied into the
        # workspace by the runner; the finder must not fetch substitutes)
        local_resources = idea_spec.get('local_resources', {})
        if isinstance(local_resources, dict) and local_resources:
            research_context += "\n**LOCAL RESOURCES - ALREADY STAGED IN THIS WORKSPACE**:\n"
            if hitl_phase == "discussion":
                research_context += (
                    "The following resources were declared by the submitter and are "
                    "already present at the paths below. Treat them as binding inputs "
                    "when comparing possible plans; do not replace them or update the "
                    "resource summary during this discussion task.\n"
                )
            else:
                research_context += ("The following resources were declared by the submitter and are "
                                     "already present\nat the paths below. Do NOT search for, download, "
                                     "or clone substitutes for them.\nVerify each exists and record it "
                                     "in your resources summary with its usage.\n")
            for dataset in local_resources.get('datasets') or []:
                if isinstance(dataset, dict):
                    research_context += f"- Dataset: {dataset.get('path', 'unknown')}\n"
                    research_context += f"  Usage: {dataset.get('usage', 'not stated')}\n"
            for func in local_resources.get('functions') or []:
                if isinstance(func, dict):
                    research_context += (f"- Function: {func.get('entrypoint', 'unknown')}() "
                                         f"in {func.get('path', 'unknown')}\n")
                    research_context += f"  Usage: {func.get('usage', 'not stated')}\n"
                    obligation = mandated_function_obligation(func, scoring_enabled)
                    if obligation:
                        research_context += f"  {obligation}\n"

        # Add constraints if provided
        if constraints:
            research_context += "\nCONSTRAINTS AND REQUIREMENTS:\n"

            if 'computational' in constraints:
                research_context += f"Computational: {constraints['computational']}\n"

            if 'time' in constraints:
                research_context += f"Time: {constraints['time']}\n"

            if 'budget' in constraints:
                research_context += f"Budget: {constraints['budget']}\n"

            if 'other' in constraints:
                research_context += f"Other: {constraints['other']}\n"

        research_context += "\n" + "="*79 + "\n"

        if hitl_phase in {"plan", "review", "discussion"}:
            template = self.render_template(
                self.load_template("hitl/resource_finder_context.txt"),
                {"hitl_phase": hitl_phase},
            )
        else:
            # Render completion protocol explicitly. Normal NeuriCo keeps its
            # marker-based contract; HITL receives its runtime-command contract
            # from the caller's HITL suffix.
            template = self.render_template(
                template,
                {
                    "hitl_runtime_completion": hitl_runtime_completion,
                    "skill_root": provider_skill_root(provider),
                    "resource_workspace_mode": invocation_mode,
                },
            )
            if invocation_mode == "additive":
                # Domain templates also contain optional package-install recipes
                # outside their bootstrap section. An additive invocation must
                # not mutate the persistent, non-rollbackable environment.
                template = re.sub(
                    r"(?im)^.*(?:\buv\s+(?:add|pip\s+install|venv)\b|"
                    r"\bpip\s+install\b).*$",
                    "",
                    template,
                )

        # Combine research context with template
        # Insert research context before the main template content
        try:
            max_directions = int(idea_spec.get('max_directions', 3))
        except (TypeError, ValueError):
            max_directions = 3
        max_directions = max(1, min(max_directions, 10))
        if hitl_phase == "discussion":
            state_contract = (
                "RESOURCE-FINDER DIRECTION LIMIT\n"
                "────────────────────────────────────────────────────────────────────────────────\n\n"
                "The eventual resource-finder execution may retain at most "
                f"{max_directions} prioritized research directions.\n"
            )
        else:
            state_contract = self.render_template(
                self.load_template('agents/state_contract.txt'),
                {
                    'max_directions': max_directions,
                    'phase_name': 'resource_finder',
                    'focused_autoresearch': bool(focused_autoresearch),
                    'focused_managed_ordinary': bool(focused_managed_ordinary),
                },
            )
        full_prompt = research_context + "\n" + state_contract + "\n" + template
        if invocation_mode == "additive":
            if hitl_phase == "discussion":
                full_prompt += """

═══════════════════════════════════════════════════════════════════════════════
              ADDITIVE INVOCATION — PLANNING CONSTRAINTS
═══════════════════════════════════════════════════════════════════════════════

The eventual plan must preserve the existing project, environment, dependency
metadata, and useful resources. It must not depend on recreating `.venv`,
replacing dependency files, or installing packages. Consider only focused
resource additions needed for the supplied objective.
"""
            else:
                workspace_label = (
                    "managed research" if focused_managed_ordinary else "AutoResearch"
                )
                full_prompt += f"""

═══════════════════════════════════════════════════════════════════════════════
              ADDITIVE INVOCATION — EXISTING WORKSPACE IS AUTHORITATIVE
═══════════════════════════════════════════════════════════════════════════════

This invocation runs inside an established {workspace_label} workspace. Preserve the
existing project, environment, dependency metadata, and useful resources.

- Do NOT create, recreate, or replace `.venv`.
- Do NOT create, recreate, or replace `pyproject.toml` or another dependency file.
- Do NOT install packages or otherwise mutate the persistent environment.
- If an unavailable dependency would help, document it in `resources.md` for a
  later experiment worker instead of installing it now.
- Add or update only the resources needed for the focused objective above.

These additive-invocation rules override any bootstrap or package-installation
instruction elsewhere in the resource-finder template.
"""

        if focused_managed_ordinary:
            focused_contract = self.render_template(
                self.load_template("hitl/focused_managed_ordinary_resource_finder.txt"),
                {"invocation_mode": invocation_mode},
            ).strip()
            full_prompt += f"\n\n{focused_contract}\n"
        elif focused_autoresearch:
            focused_contract = self.render_template(
                self.load_template("hitl/focused_autoresearch_resource_finder.txt"),
                {"invocation_mode": invocation_mode},
            ).strip()
            full_prompt += f"\n\n{focused_contract}\n"

        return full_prompt

    def generate_comment_prompt(
        self, idea: Dict[str, Any], work_dir: Path, provider: str = "claude"
    ) -> str:
        """
        Generate comment handler prompt from template.

        This creates a lightweight prompt for making targeted improvements
        to existing workspaces based on user comments/feedback.

        Args:
            idea: Full idea specification (YAML dict) with 'comments' field
            work_dir: Working directory (existing workspace)

        Returns:
            Complete prompt string for comment handler agent
        """
        # Load template
        template = self.load_template('agents/comment_handler.txt')

        idea_spec = idea.get('idea', idea)

        # Extract key information
        title = idea_spec.get('title', 'Untitled Research')
        domain = idea_spec.get('domain', '')
        comments = idea_spec.get('comments', '')

        # For comment mode, the comments ARE the user's instructions
        # No need for separate priority section extraction
        priority_section = ""

        # Prepare variables for template
        variables = {
            'title': title,
            'domain': domain,
            'comments': comments,
            'work_dir': str(work_dir),
            'priority_section': priority_section,
            'compute_backend_section': self._generate_compute_backend_section(
                idea_spec, mode="comment", provider=provider
            ),
            'whiteboard_active_tips_md': _render_whiteboard_for_prompt(work_dir),
        }

        # Render template with variables
        return self.render_template(template, variables)


def _render_whiteboard_for_prompt(work_dir: Path) -> str:
    """Render AutoResearch cross-run whiteboard active tips (markdown)."""
    try:
        from core.whiteboard import Whiteboard
    except ImportError:  # pragma: no cover
        return ""
    try:
        wb = Whiteboard(work_dir).load()
        return wb.render_markdown()
    except Exception as e:  # pragma: no cover
        return f"_(whiteboard read error: {e})_\n"


def main():
    """Test the prompt generator."""
    # Example usage
    generator = PromptGenerator()

    # Load an example idea
    example_idea = {
        'idea': {
            'title': 'Test Fine-tuning vs RAG',
            'domain': 'machine_learning',
            'hypothesis': 'Fine-tuning is more effective than RAG for specialized domains',
            'constraints': {
                'compute': 'gpu_required',
                'time_limit': 3600,
                'memory': '16GB'
            },
            'expected_outputs': [
                {
                    'type': 'metrics',
                    'format': 'json',
                    'fields': ['accuracy', 'f1_score']
                }
            ],
            'evaluation_criteria': [
                'Statistical significance (p < 0.05)',
                'Reproducible results'
            ]
        }
    }

    # Generate research prompt
    prompt = generator.generate_research_prompt(example_idea)
    print("Generated Prompt Length:", len(prompt))
    print("\nFirst 500 characters:")
    print(prompt[:500])


if __name__ == "__main__":
    main()
