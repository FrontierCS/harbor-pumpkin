"""Harbor's timeouts against the Pumpkin run's own.

Pumpkin bounds each agent's work by the run's deadline and the final call by its own timeout, so
Harbor's agent and verifier timeouts are backstops that should never fire first. Where a task
passes its workflow `deadline_seconds`, Harbor's agent timeout sets it, so
`--agent-timeout-multiplier`, `--timeout-multiplier` and a job's `override_timeout_sec` shorten
or lengthen the agents' work.
"""

from __future__ import annotations

import json
import math
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEADLINE_ARG = "deadline_seconds"
# Room for image builds and sandbox startup before the workflow's deadline counts.
STARTUP_MARGIN_SEC = 300.0


@dataclass(frozen=True)
class HarborTimeouts:
    agent_sec: float | None
    verifier_sec: float | None


def _number(value: Any) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return None


def _resolve(
    base: float | None, max_sec: Any, multiplier: Any, default_multiplier: float
) -> float | None:
    """As Harbor's `Trial._resolve_timeout_sec`: min(base, max) times the multiplier."""
    if base is None:
        return None
    factor = _number(multiplier)
    return min(base, _number(max_sec) or math.inf) * (
        default_multiplier if factor is None else factor
    )


def harbor_timeouts(trial_dir: Path, task_dir: Path) -> HarborTimeouts:
    """The agent and verifier timeouts Harbor gives this trial, from the trial's `config.json`
    and the task's `task.toml`; None where they can't be read."""
    try:
        config = json.loads((trial_dir / "config.json").read_text())
        task = tomllib.loads((task_dir / "task.toml").read_text())
    except (OSError, ValueError):
        return HarborTimeouts(None, None)
    default_multiplier = _number(config.get("timeout_multiplier")) or 1.0
    agent = config.get("agent") or {}
    verifier = config.get("verifier") or {}
    return HarborTimeouts(
        agent_sec=_resolve(
            _number(agent.get("override_timeout_sec"))
            or _number((task.get("agent") or {}).get("timeout_sec")),
            agent.get("max_timeout_sec"),
            config.get("agent_timeout_multiplier"),
            default_multiplier,
        ),
        verifier_sec=_resolve(
            _number(verifier.get("override_timeout_sec"))
            or _number((task.get("verifier") or {}).get("timeout_sec")),
            verifier.get("max_timeout_sec"),
            config.get("verifier_timeout_multiplier"),
            default_multiplier,
        ),
    )


def deadline_for(agent_timeout_sec: float) -> int:
    """The workflow deadline that Harbor's agent timeout allows, after startup."""
    deadline = math.floor(agent_timeout_sec - STARTUP_MARGIN_SEC)
    if deadline < 1:
        raise ValueError(
            f"Harbor's agent timeout of {agent_timeout_sec:.0f}s leaves no time for the "
            f"workflow's {DEADLINE_ARG} after {STARTUP_MARGIN_SEC:.0f}s for startup"
        )
    return deadline


def mismatches(ir: dict[str, Any], harbor: HarborTimeouts) -> list[str]:
    """Where Harbor would stop the trial before the run's own deadline or final call would."""
    problems = []
    deadline = _number(ir.get("deadline_seconds"))
    if (
        deadline is not None
        and harbor.agent_sec is not None
        and harbor.agent_sec < deadline + STARTUP_MARGIN_SEC
    ):
        problems.append(
            f"Harbor's agent timeout ({harbor.agent_sec:.0f}s) is shorter than the run's "
            f"deadline ({deadline:.0f}s) plus {STARTUP_MARGIN_SEC:.0f}s for startup: Harbor may "
            f"stop the trial while the agents work, and then it gets no reward. Pass the "
            f"workflow's deadline (`harbor-pumpkin-tasks --arg {DEADLINE_ARG}=...`), or raise "
            f"--agent-timeout-multiplier"
        )
    final = _number((ir.get("final") or {}).get("timeout_seconds"))
    if (
        final is not None
        and harbor.verifier_sec is not None
        and harbor.verifier_sec < final
    ):
        problems.append(
            f"Harbor's verifier timeout ({harbor.verifier_sec:.0f}s) is shorter than the "
            f"final call's timeout ({final:.0f}s): a slow judge would lose its reward. Raise "
            f"--verifier-timeout-multiplier"
        )
    return problems
