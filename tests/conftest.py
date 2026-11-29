from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from harbor.models.environment_type import EnvironmentType
from harbor.models.trial.config import (
    AgentConfig,
    EnvironmentConfig,
    TaskConfig,
    TrialConfig,
    VerifierConfig,
)
from harbor.models.trial.result import TrialResult
from harbor.trial.trial import Trial

from harbor_pumpkin.tasks import write_task

FAKE = Path(__file__).with_name("fake_pumpkin.py")

# Harbor releases before the `-e pumpkin` / `-a pumpkin` registration reach the same classes by
# import path, so the suite runs against either.
HARBOR_REGISTERS_PUMPKIN = hasattr(EnvironmentType, "PUMPKIN")
needs_registration = pytest.mark.skipif(
    not HARBOR_REGISTERS_PUMPKIN, reason="this Harbor does not register -e/-a pumpkin"
)
ENV_IMPORT_PATH = "harbor_pumpkin.environment:PumpkinEnvironment"
AGENT_IMPORT_PATH = "harbor_pumpkin.agent:PumpkinAgent"


def agent_config(name: str = "pumpkin", **kwargs: Any) -> AgentConfig:
    if name == "pumpkin" and not HARBOR_REGISTERS_PUMPKIN:
        return AgentConfig(import_path=AGENT_IMPORT_PATH, **kwargs)
    return AgentConfig(name=name, **kwargs)


def environment_config(**kwargs: Any) -> EnvironmentConfig:
    if HARBOR_REGISTERS_PUMPKIN:
        return EnvironmentConfig(type=EnvironmentType.PUMPKIN, **kwargs)
    return EnvironmentConfig(import_path=ENV_IMPORT_PATH, **kwargs)


@pytest.fixture
def fake_bin(tmp_path: Path) -> Path:
    path = tmp_path / "bin" / "pumpkin"
    path.parent.mkdir()
    path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n')
    path.chmod(0o755)
    return path


@pytest.fixture
def workflow_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "tasks" / "demo").mkdir(parents=True)
    (repo / "PUMPKIN.star").write_text('module(name = "demo")\n')
    (repo / "tasks" / "demo" / "task.star").write_text(
        '"""A demo workflow for the tests.\n\nMore."""\n\nload("//lib.star", "task")\n'
    )
    return repo


@pytest.fixture
def pumpkin_config(tmp_path: Path) -> Path:
    path = tmp_path / "pumpkin.toml"
    path.write_text('[docker]\ncontext = "default"\n\n[providers.local.docker]\n')
    return path


@pytest.fixture
def make_task(tmp_path: Path, workflow_repo: Path):
    def make(
        *,
        args: dict[str, Any] | None = None,
        rewards: list[str] | None = None,
        agent_timeout_sec: float = 60.0,
        verifier_timeout_sec: float = 60.0,
        name: str = "demo",
    ) -> Path:
        out = tmp_path / "dataset" / name
        write_task(
            workflow_repo / "tasks" / "demo" / "task.star",
            out,
            args=args or {},
            rewards=rewards,
            agent_timeout_sec=agent_timeout_sec,
            verifier_timeout_sec=verifier_timeout_sec,
        )
        return out

    return make


@pytest.fixture
def trial_config(tmp_path: Path, fake_bin: Path, pumpkin_config: Path):
    def config(
        task_dir: Path,
        agent: str = "pumpkin",
        *,
        model: str | None = None,
        agent_kwargs: dict[str, Any] | None = None,
        env_kwargs: dict[str, Any] | None = None,
        verifier: VerifierConfig | None = None,
    ) -> TrialConfig:
        return TrialConfig(
            task=TaskConfig(path=task_dir),
            trial_name=f"{task_dir.name}__trial",
            trials_dir=tmp_path / "trials",
            agent=agent_config(agent, model_name=model, kwargs=agent_kwargs or {}),
            environment=environment_config(
                kwargs={
                    "config": str(pumpkin_config),
                    "binary": str(fake_bin),
                    **(env_kwargs or {}),
                },
            ),
            verifier=verifier or VerifierConfig(),
        )

    return config


async def run_trial(config: TrialConfig) -> tuple[Trial, TrialResult]:
    trial = await Trial.create(config)
    return trial, await trial.run()
