"""Resource contract for the private scorer in managed native Slurm runs."""
from __future__ import annotations

from dataclasses import asdict, dataclass, fields
import json
from pathlib import Path
import re

from core.hitl_paths import hitl_scorer_resources_path
from core.hitl_util import atomic_write_json

_REQUIRED = ("partition", "gpu_count", "cpus", "memory", "time")
_NAME = r"[A-Za-z0-9_.][A-Za-z0-9_.-]*"
_PATTERNS = {
    "partition": r"[A-Za-z0-9_.][A-Za-z0-9_.+-]*",
    "constraint": r"(?!-)[A-Za-z0-9_.&|*()\[\],-]+",
    "exclude": r"(?!-)[A-Za-z0-9_.\[\],-]+",
}


def uses_runtime_scorer(workflow: str, operation: str) -> bool:
    return workflow == "autoresearch" or operation == "construct_baseline"


def resource_value(field: str, value):
    """Normalize one input, also used for field-specific terminal retries."""
    if field in ("cpus", "gpu_count"):
        minimum = 1 if field == "cpus" else 0
        if type(value) is not int or not minimum <= value <= 2**31 - 1:
            raise ValueError(f"{field} must be a whole number from {minimum} to 2147483647.")
        return value
    if field not in _REQUIRED and (value is None or value == ""):
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text.")
    if field == "gpu_type" and value.lower() == "any":
        return None
    if field == "memory":
        if not re.fullmatch(r"[1-9][0-9]*[KMGTkmgt]", value):
            raise ValueError("Host memory must be a positive size with unit K, M, G or T, e.g. 32G.")
        return value.upper()
    if field == "time":
        match = re.fullmatch(r"(?:([0-9]+)-)?([0-9]{2,}):([0-5][0-9]):([0-5][0-9])", value)
        if (not match or not re.search("[1-9]", value)
                or (match[1] is not None and not re.fullmatch(r"[01][0-9]|2[0-3]", match[2]))):
            raise ValueError("Time per scoring job must be positive, in HH:MM:SS or D-HH:MM:SS.")
        return value
    if not re.fullmatch(_PATTERNS.get(field, _NAME), value):
        raise ValueError(f"Invalid Slurm {field}. Use a site value without spaces or extra options.")
    return value


@dataclass(frozen=True)
class ScorerResources:
    partition: str = "general"
    gpu_count: int = 1
    gpu_type: str | None = None
    cpus: int = 8
    memory: str = "32G"
    time: str = "01:00:00"
    account: str | None = None
    qos: str | None = None
    constraint: str | None = None
    exclude: str | None = None

    @classmethod
    def parse(cls, value) -> ScorerResources:
        if not isinstance(value, dict):
            raise ValueError("Native Slurm requires scoring resources. Refresh the run setup.")
        unknown = set(value) - {field.name for field in fields(cls)}
        if unknown:
            raise ValueError(f"Unknown scoring resource: {next(iter(unknown))}")
        for field in _REQUIRED:
            if field not in value:
                raise ValueError(f"Missing scoring resource: {field}")
        result = cls(**{key: resource_value(key, item) for key, item in value.items()})
        if result.gpu_count == 0 and result.gpu_type:
            raise ValueError("Clear GPU type when the GPU count is zero.")
        return result

    def to_dict(self) -> dict:
        return asdict(self)

    def arguments(self) -> tuple[str, ...]:
        options = [f"--partition={self.partition}"]
        if self.gpu_count:
            gpu = f"gpu:{self.gpu_type}" if self.gpu_type else "gpu"
            options.append(f"--gres={gpu}:{self.gpu_count}")
        options.extend((f"--cpus-per-task={self.cpus}", f"--mem={self.memory}", f"--time={self.time}"))
        for name in ("account", "qos", "constraint", "exclude"):
            value = getattr(self, name)
            if value:
                options.append(f"--{name}={value}")
        return tuple(options)

    def summary(self) -> str:
        gpu = f"{self.gpu_count} × {self.gpu_type or 'GPU'}" if self.gpu_count else "CPU only"
        return f"{self.partition} · {gpu} · {self.cpus} CPUs · {self.memory} · {self.time}"

    def save(self, workspace: Path) -> None:
        atomic_write_json(hitl_scorer_resources_path(workspace),
                          {"version": 1, "scorer_resources": self.to_dict()})

    @classmethod
    def load(cls, workspace: Path) -> ScorerResources | None:
        path = hitl_scorer_resources_path(workspace)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise ValueError("Cannot read saved scoring resources. Review the settings.") from exc
        if (not isinstance(data, dict) or type(data.get("version")) is not int
                or data["version"] != 1):
            raise ValueError("Unsupported saved scoring resources. Review the settings.")
        return cls.parse(data.get("scorer_resources"))
