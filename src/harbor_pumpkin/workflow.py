"""A task's `environment/pumpkin.toml`: the Pumpkin workflow that is the whole trial.

workflow = "../../FrontierCS-2/tasks/binary_fuse_filter/task.star"  # or absolute
rewards = ["score", "beats_reference"]  # final call values that are Harbor rewards
[args]                                   # default `pumpkin run --arg k=v`
agent = "claude-code"
[agents]                                 # optional: `--ak agent=<name>` aliases
oracle = "reference"
"""

from __future__ import annotations

import math
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

FILE_NAME = "pumpkin.toml"
# Harbor's names that mean the same thing in every workflow; a task's [agents] adds more.
BUILTIN_ALIASES = {"oracle": "reference"}

Scalar = str | int | float | bool


class WorkflowConfigError(ValueError):
    pass


def arg_text(value: Scalar | None) -> str | None:
    """How `value` is passed as `--arg k=<text>`; None (or "") passes nothing, keeping the
    workflow's own default."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float | str):
        return str(value)
    raise WorkflowConfigError(
        f"a workflow arg is a string, number or boolean, not {value!r}"
    )


@dataclass(frozen=True)
class Workflow:
    entry: Path
    """The `.star` file that `pumpkin run` takes."""
    root: Path
    """The directory of the nearest PUMPKIN.star above it, the `//` of its labels."""
    args: dict[str, Scalar] = field(default_factory=dict)
    agents: dict[str, str] = field(default_factory=dict)
    rewards: list[str] | None = None

    @classmethod
    def load(cls, environment_dir: Path) -> Workflow:
        path = environment_dir / FILE_NAME
        if not path.is_file():
            raise WorkflowConfigError(
                f"{path} is missing: an -e pumpkin task names its Pumpkin workflow there "
                "(harbor-pumpkin-tasks writes it)"
            )
        try:
            table = tomllib.loads(path.read_text())
        except tomllib.TOMLDecodeError as exc:
            raise WorkflowConfigError(f"{path}: {exc}") from exc
        problems: list[str] = []
        workflow = table.get("workflow")
        entry = root = None
        if not isinstance(workflow, str) or not workflow:
            problems.append("`workflow` must name the task's .star file")
        else:
            entry = (environment_dir / Path(workflow).expanduser()).resolve()
            root = next(
                (p for p in entry.parents if (p / "PUMPKIN.star").is_file()), None
            )
            if not entry.is_file():
                problems.append(f"`workflow`: no file at {entry}")
            elif root is None:
                problems.append(f"`workflow`: no PUMPKIN.star above {entry}")
        args = table.get("args", {})
        if not isinstance(args, dict):
            problems.append("[args] must be a table")
            args = {}
        for name, value in args.items():
            if not isinstance(value, Scalar):
                hint = (
                    " (put `rewards = [...]` above [args])" if name == "rewards" else ""
                )
                problems.append(
                    f"args.{name} must be a string, number or boolean{hint}"
                )
        agents = table.get("agents", {})
        if not isinstance(agents, dict) or not all(
            isinstance(v, str) for v in agents.values()
        ):
            problems.append("[agents] must map names to strings")
            agents = {}
        rewards = table.get("rewards")
        if rewards is not None and not (
            isinstance(rewards, list) and all(isinstance(r, str) for r in rewards)
        ):
            problems.append("`rewards` must be a list of value names")
        if problems or entry is None or root is None:
            raise WorkflowConfigError(f"{path}:\n  " + "\n  ".join(problems))
        return cls(entry=entry, root=root, args=args, agents=agents, rewards=rewards)

    def agent_name(self, name: str) -> str:
        """The workflow's `agent` arg for Harbor's `--ak agent=<name>`: the task's alias, a
        built-in one, or the name itself."""
        return self.agents.get(name) or BUILTIN_ALIASES.get(name) or name

    def rewards_of(self, values: dict[str, Any]) -> dict[str, float | int]:
        """Harbor's rewards: the final call's values that `rewards` names, or every finite
        number it returned."""
        numeric = {
            name: value
            for name, value in values.items()
            if isinstance(value, int | float)
            and not isinstance(value, bool)
            and math.isfinite(value)
        }
        if self.rewards is None:
            return numeric
        missing = [name for name in self.rewards if name not in numeric]
        if missing:
            raise WorkflowConfigError(
                f"the final call returned no finite number for {', '.join(missing)}; "
                f"it returned {', '.join(values) or 'nothing'}"
            )
        return {name: numeric[name] for name in self.rewards}
