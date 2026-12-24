"""
Scorer Stage

Executes scoring/eval.py (written by the rule_maker agent) against the
artifact produced by experiment_runner. Captures structured results in
scoring/results.json and stdout/stderr in scoring/eval_log.txt.

The scorer is mechanical: no agent invocation, no LLM call. It simply
runs the per-run evaluation script as a subprocess and surfaces the JSON
it writes.
"""

from pathlib import Path
from typing import Optional, Dict, Any
import json
import math
import os
import shlex
import sys
import time

from core.research_environment import (
    WorkspaceMode,
    read_workspace_mode,
    reject_ambiguous_root_venv,
    research_python_candidates,
)


# Files the scorer reads / writes (relative to <workspace>/scoring/)
EVAL_SCRIPT_NAME = "eval.py"
RESULTS_FILE_NAME = "results.json"
LOG_FILE_NAME = "eval_log.txt"


def _resolve_python_executable(work_dir: Path) -> str:
    """
    Pick the Python interpreter to invoke eval.py with.

    The experiment_runner creates the workspace mode's research environment
    during setup and installs task-specific dependencies there. eval.py
    typically imports those same dependencies (numpy, torch, sklearn, etc.),
    so it must run under the selected research interpreter rather than the
    orchestrator's. In embedded mode a root .venv is never used because it may
    belong to the task or verifier.
    """
    posix, windows = research_python_candidates(work_dir)
    if posix.exists() and posix.is_file():
        return str(posix)
    if windows.exists() and windows.is_file():
        return str(windows)
    reject_ambiguous_root_venv(work_dir)
    if read_workspace_mode(work_dir) is WorkspaceMode.EMBEDDED:
        raise RuntimeError(
            "The configured embedded NeuriCo research environment is unavailable. "
            "No Python interpreter exists under neurico-research-env/.venv. "
            "Rebuild dependencies under neurico-research-env before scoring."
        )
    return sys.executable


# dsi-slurm-native: NeuriCo itself runs on a shared controller host, where heavy
# evaluation is not allowed. eval.py is run inside a Slurm job via `srun`
# instead (the workspace is on the shared filesystem, so paths are identical).
DSI_SCORER_SRUN_ARGS_ENV = "NEURICO_DSI_SCORER_SRUN_ARGS"
DSI_SCORER_QUEUE_WAIT_ENV = "NEURICO_DSI_SCORER_QUEUE_WAIT"
DEFAULT_DSI_SCORER_SRUN_ARGS = (
    "--partition=general --gres=gpu:1 --cpus-per-task=8 --mem=32G"
)
DEFAULT_DSI_SCORER_QUEUE_WAIT = 7200


def _dsi_native_scorer_command(
    cmd: list, work_dir: Path, timeout: Optional[int]
) -> tuple[list, Optional[int]]:
    """Wrap the eval command in `srun` and extend the wall-clock timeout.

    Slurm enforces the evaluation time limit (`--time`); the local timeout
    additionally allows for queue wait, which can be long on a busy cluster.
    """
    extra = shlex.split(
        os.environ.get(DSI_SCORER_SRUN_ARGS_ENV) or DEFAULT_DSI_SCORER_SRUN_ARGS
    )
    srun = [
        "srun",
        "--job-name=neurico-scorer",
        f"--chdir={Path(work_dir).resolve()}",
        "--kill-on-bad-exit=1",
        "--quit-on-interrupt",
        *extra,
    ]
    local_timeout = timeout
    if timeout:
        srun.append(f"--time={math.ceil(timeout / 60) + 2}")
        try:
            queue_wait = int(os.environ.get(DSI_SCORER_QUEUE_WAIT_ENV, DEFAULT_DSI_SCORER_QUEUE_WAIT))
        except ValueError:
            queue_wait = DEFAULT_DSI_SCORER_QUEUE_WAIT
        local_timeout = timeout + max(queue_wait, 0)
    return srun + list(cmd), local_timeout


def run_scorer(
    work_dir: Path,
    timeout: Optional[int] = 600,
    python_executable: Optional[str] = None,
    *,
    idea: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Execute scoring/eval.py against the runner's artifact.

    Args:
        work_dir: Workspace root containing scoring/eval.py and the
                  runner's outputs.
        timeout: Max execution time for eval.py in seconds.
        python_executable: Python binary to use. Defaults to the workspace's
                  workspace mode's research interpreter (where the runner
                  installed dependencies). Native workspaces fall back to
                  sys.executable when no environment exists; embedded
                  workspaces require their configured environment.
        idea: The trusted submitted idea (held by the orchestrator, outside
                  the worker-visible workspace). Required so the staged-
                  function integrity check always fails closed against it.

    Returns:
        Dict with:
          - success: bool -- eval.py exited 0 AND results.json parsed cleanly
          - return_code: int | None -- eval.py's exit code (None on timeout)
          - results: dict | None -- parsed results.json contents
          - results_path: str -- absolute path to results.json
          - log_path: str -- absolute path to eval_log.txt
          - elapsed_time: float
          - error: str | None -- error message if anything failed
    """
    work_dir = Path(work_dir)
    scoring_dir = work_dir / "scoring"
    eval_script = scoring_dir / EVAL_SCRIPT_NAME
    results_path = scoring_dir / RESULTS_FILE_NAME
    log_path = scoring_dir / LOG_FILE_NAME

    if not eval_script.exists():
        return {
            'success': False,
            'return_code': None,
            'results': None,
            'results_path': str(results_path),
            'log_path': str(log_path),
            'elapsed_time': 0.0,
            'error': f"scoring/eval.py not found at {eval_script}",
        }

    # Integrity guard for user-mandated evaluation functions: eval.py may
    # call code staged under code/local/, so a run that edited those files
    # after staging must not be scored as-is. The trusted idea makes the
    # check fail closed (missing/blanked integrity metadata is itself a
    # mismatch); ideas without staged functions pass trivially.
    from core.local_resources import staged_function_mismatches
    mismatches = staged_function_mismatches(work_dir, idea=idea)
    if mismatches:
        return {
            'success': False,
            'return_code': None,
            'results': None,
            'results_path': str(results_path),
            'log_path': str(log_path),
            'elapsed_time': 0.0,
            'error': "staged evaluation functions failed integrity check: "
                     + "; ".join(mismatches),
        }

    # Clear stale results so we never read leftover values from a prior run.
    # Malformed paths (for example, a directory left by a failed evaluator)
    # are scorer failures rather than uncaught pipeline exceptions.
    try:
        results_path.unlink(missing_ok=True)
    except OSError as e:
        return {
            'success': False,
            'return_code': None,
            'results': None,
            'results_path': str(results_path),
            'log_path': str(log_path),
            'elapsed_time': 0.0,
            'error': f"could not clear stale results.json: {e}",
            'stopped': False,
        }

    python_executable = python_executable or _resolve_python_executable(work_dir)
    cmd = [python_executable, str(eval_script)]
    launch_timeout = timeout

    from core.dsi_slurm_remote import is_dsi_slurm_native_backend
    from core.native_slurm import scoring_service

    service = scoring_service()
    if service is None and is_dsi_slurm_native_backend(idea):
        cmd, launch_timeout = _dsi_native_scorer_command(cmd, work_dir, timeout)
        print("   Compute backend dsi-slurm-native: running eval.py in a Slurm job via srun")

    print(f"📊 Running scorer: {' '.join(cmd)}")
    print(f"   Working dir: {work_dir}")
    print(f"   Python: {python_executable}")
    print(f"   Log: {log_path}")

    start_time = time.time()
    return_code: Optional[int] = None
    error: Optional[str] = None

    stopped = False
    launch = None
    try:
        from core.agent_runner import run_prebuilt_cli_agent

        if service:
            launch = service.score(work_dir, cmd, timeout)
        else:
            launch = run_prebuilt_cli_agent(
                command_argv=cmd,
                prompt="",
                work_dir=work_dir,
                log_file=log_path,
                transcript_file=scoring_dir / "eval_transcript.txt",
                env=os.environ.copy(),
                timeout=launch_timeout,
            )
        return_code = launch.get("return_code")
        stopped = bool(launch.get("stopped"))
        if stopped:
            error = "scorer stopped by the user"
        elif service and launch.get("error"):
            error = launch["error"]
        elif launch.get("timed_out"):
            error = f"scorer timed out after {timeout}s"
            print(f"⏱️  {error}")
        if return_code != 0:
            error = error or f"eval.py exited with non-zero code {return_code}"
    except Exception as e:
        error = f"scorer exception: {e}"
        print(f"❌ {error}")

    elapsed = time.time() - start_time

    results: Optional[Dict[str, Any]] = None
    results_err = None
    if service and (launch is None or stopped):
        # Only a verified terminal attempt may publish output from a batch job.
        pass
    elif service and launch.get("results_unverified"):
        results_err = "Could not verify results.json belongs to the final Slurm execution"
    elif not results_path.exists():
        results_err = f"{RESULTS_FILE_NAME} was not produced"
    else:
        try:
            parsed_results = json.loads(results_path.read_text(encoding='utf-8'))
        except UnicodeDecodeError as e:
            results_err = f"results.json is not valid UTF-8: {e}"
        except OSError as e:
            results_err = f"results.json could not be read: {e}"
        except json.JSONDecodeError as e:
            results_err = f"results.json is not valid JSON: {e}"
        else:
            if isinstance(parsed_results, dict):
                results = parsed_results
            else:
                results_err = "results.json must contain a JSON object"

    failure_detail = None
    if results_err:
        if service:
            # Reader exceptions can contain private worktree paths or file content.
            reason = results_err.partition(":")[0]
            failure_detail = f"{error}; {reason}" if error else reason
        error = f"{error}; {results_err}" if error else results_err

    success = return_code == 0 and results is not None and error is None

    if success:
        print(f"✅ Scorer completed in {elapsed:.1f}s")
    else:
        print(
            f"⚠️  Scorer finished with issues "
            f"(return_code={return_code}, error={error})"
        )

    return {
        'success': success,
        'return_code': return_code,
        'results': results,
        'results_path': str(results_path),
        'log_path': str(log_path),
        'elapsed_time': elapsed,
        'error': error,
        'stopped': stopped,
        **({"failure_detail": failure_detail} if failure_detail else {}),
    }


def load_scoring_results(work_dir: Path) -> Optional[Dict[str, Any]]:
    """
    Read scoring/results.json from a workspace.

    Convenience for downstream consumers (paper_writer, supervisor) that
    only need the score, not the full scorer-run dict.

    Returns:
        Parsed results.json object, or None if the file is missing, invalid,
        or contains a different JSON type.
    """
    results_path = Path(work_dir) / "scoring" / RESULTS_FILE_NAME
    if not results_path.exists():
        return None
    try:
        results = json.loads(results_path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return results if isinstance(results, dict) else None
