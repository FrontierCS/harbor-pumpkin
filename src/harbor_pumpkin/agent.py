"""The Harbor agent of a Pumpkin task: whatever the task's Pumpkin workflow runs, chosen by its
`agent` arg (`--ak agent=<name>`); Harbor's own agents can't run in the Pumpkin environment.

A workflow's `--arg`s, later winning:
1. the `.star` file's defaults (nothing is passed);
2. `[args]` of the task's `environment/pumpkin.toml`;
3. `model`: `-m <provider>/<model>` without its provider;
4. `--ak args=k1=v1,k2=v2` (or a JSON object);
5. `--ak agent=`, `--ak model=` and `--ak effort=` (or Harbor's `--effort`).
An arg whose value ends up empty is not passed, so the workflow's default holds.

Where the task's [args] set `deadline_seconds`, Harbor's agent timeout (after its multipliers)
less the startup margin replaces it, unless `--ak args` sets it.
"""

from __future__ import annotations

import json
from typing import Any, cast

from harbor.agents.base import BaseAgent
from harbor.agents.capabilities import AgentCapabilities
from harbor.agents.options import AgentOptions
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.trial.result import AgentInfo
from pydantic import Field

from harbor_pumpkin.environment import (
    AGENT_IMPORT_PATH,
    ENVIRONMENT_IMPORT_PATH,
    PumpkinEnvironment,
    PumpkinUsageError,
    trial_lock,
)
from harbor_pumpkin.timeouts import DEADLINE_ARG, deadline_for
from harbor_pumpkin.workflow import Workflow, arg_text

NAME = "pumpkin"


class PumpkinAgentOptions(AgentOptions):
    agent: str | None = Field(
        default=None,
        description="The workflow's `agent` arg, through the task's [agents] aliases.",
    )
    model: str | None = Field(
        default=None,
        description="The workflow's `model` arg (default: -m without provider/).",
    )
    effort: str | None = Field(default=None, description="The workflow's `effort` arg.")
    args: str | dict[str, Any] = Field(
        default="",
        description='More workflow args: "k1=v1,k2=v2", or a JSON object.',
    )


def parse_args_option(value: str | dict[str, Any]) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    text = value.strip()
    if text.startswith("{"):
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise ValueError(f"args: {value!r} is not a JSON object")
        return parsed
    pairs = [pair for pair in text.split(",") if pair.strip()]
    if any("=" not in pair for pair in pairs):
        raise ValueError(f'args: {value!r} is not "k1=v1,k2=v2"')
    return {k.strip(): v.strip() for k, _, v in (pair.partition("=") for pair in pairs)}


class PumpkinAgent(BaseAgent):
    options_model = PumpkinAgentOptions
    capabilities = AgentCapabilities(reasoning_effort=True)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._version: str | None = None
        parse_args_option(self._options.args)  # fail at construction, not mid-trial
        # Harbor makes the agent before the environment, whose own checks would speak first.
        environment = trial_lock(self.logs_dir.parent).get("environment", {})
        kind = environment.get("type")
        if kind and kind != NAME and not environment.get("import_path"):
            raise PumpkinUsageError(_wrong_environment(kind))

    @property
    def _options(self) -> PumpkinAgentOptions:
        return cast(PumpkinAgentOptions, self.options)

    @staticmethod
    def name() -> str:
        return NAME

    def version(self) -> str | None:
        return self._version

    def to_agent_info(self) -> AgentInfo:
        info = super().to_agent_info()
        # Tells apart the agents of one job, which Harbor all knows as `pumpkin`.
        chosen = self._options.agent
        info.name = f"{NAME}:{chosen}" if chosen else NAME
        return info

    async def set_web_tools_disabled(
        self, disabled: bool, environment: BaseEnvironment
    ) -> None:
        # The workflow, not Harbor, decides each sandbox's network.
        return

    async def setup(self, environment: BaseEnvironment) -> None:
        _require_pumpkin(environment)
        self._version = await cast(PumpkinEnvironment, environment).pumpkin_version()

    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        _require_pumpkin(environment)
        env = cast(PumpkinEnvironment, environment)
        args = self.workflow_args(env.workflow, env.harbor_timeouts().agent_sec)
        await env.run_workflow(args, context)

    def workflow_args(
        self, workflow: Workflow, agent_timeout_sec: float | None = None
    ) -> dict[str, str]:
        options = self._options
        merged: dict[str, Any] = dict(workflow.args)
        if DEADLINE_ARG in merged and agent_timeout_sec is not None:
            merged[DEADLINE_ARG] = deadline_for(agent_timeout_sec)
        if self.model_name:
            merged["model"] = self.model_name.partition("/")[2] or self.model_name
        merged.update(parse_args_option(options.args))
        if options.agent:
            merged["agent"] = workflow.agent_name(options.agent)
        if options.model:
            merged["model"] = options.model
        if options.effort or options.reasoning_effort:
            merged["effort"] = options.effort or options.reasoning_effort
        texts = {name: arg_text(value) for name, value in merged.items()}
        return {name: text for name, text in texts.items() if text is not None}


def _wrong_environment(kind: str) -> str:
    return (
        f"-a {AGENT_IMPORT_PATH} requires -e {ENVIRONMENT_IMPORT_PATH}, not -e {kind}: the "
        "Pumpkin workflow runs its own sandboxes"
    )


def _require_pumpkin(environment: BaseEnvironment) -> None:
    if not isinstance(environment, PumpkinEnvironment):
        raise PumpkinUsageError(_wrong_environment(environment.type()))
