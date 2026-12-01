from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from harbor.agents.factory import AgentFactory
from harbor.environments.base import BaseEnvironment
from harbor.models.trial.config import AgentConfig

from conftest import needs_registration
from harbor_pumpkin.agent import PumpkinAgent, parse_args_option
from harbor_pumpkin.environment import (
    ENVIRONMENT_IMPORT_PATH,
    PumpkinEnvironment,
    PumpkinUsageError,
)
from harbor_pumpkin.outcome import parse_outcome
from harbor_pumpkin.tasks import main as make_tasks
from harbor_pumpkin.workflow import Workflow, WorkflowConfigError


@needs_registration
def test_harbor_makes_the_pumpkin_agent(tmp_path: Path):
    config = AgentConfig(
        name="pumpkin",
        model_name="anthropic/claude-sonnet-5-5",
        kwargs={"agent": "claude-code", "effort": "high"},
    )
    assert AgentFactory.get_agent_class_from_config(config) is PumpkinAgent
    AgentFactory.run_preflight(config)  # no model credentials needed
    agent = AgentFactory.create_agent_from_config(config, logs_dir=tmp_path)
    assert isinstance(agent, PumpkinAgent)
    assert agent.to_agent_info().name == "pumpkin:claude-code"
    plain = AgentFactory.create_agent_from_config(
        AgentConfig(name="pumpkin"), logs_dir=tmp_path
    )
    assert plain.to_agent_info().name == "pumpkin"


@needs_registration
def test_unknown_agent_options_are_refused():
    with pytest.raises(ValueError, match="Unknown option 'bogus'"):
        AgentFactory.run_preflight(AgentConfig(name="pumpkin", kwargs={"bogus": 1}))


async def test_a_pumpkin_agent_needs_a_pumpkin_environment(tmp_path: Path):
    agent = PumpkinAgent(logs_dir=tmp_path)
    environment = MagicMock(spec=BaseEnvironment)
    environment.type.return_value = "docker"
    with pytest.raises(
        PumpkinUsageError, match=f"requires -e {ENVIRONMENT_IMPORT_PATH}, not -e docker"
    ):
        await agent.setup(environment)


def test_environment_preflight_needs_a_config(tmp_path: Path):
    with pytest.raises(ValueError, match="configuration .* is missing"):
        PumpkinEnvironment.preflight({"config": str(tmp_path / "none.toml")})
    with pytest.raises(ValueError, match="Unknown option"):
        PumpkinEnvironment.preflight({"bogus": 1})


@pytest.mark.parametrize(
    "value, parsed",
    [
        ("", {}),
        ("a=1, b = x=y", {"a": "1", "b": "x=y"}),
        ('{"a": 1}', {"a": 1}),
        ({"a": True}, {"a": True}),
    ],
)
def test_args_option(value, parsed):
    assert parse_args_option(value) == parsed


def test_args_option_refuses_a_bare_word():
    with pytest.raises(ValueError):
        parse_args_option("a=1,b")


def write_toml(environment: Path, text: str) -> None:
    environment.mkdir(parents=True, exist_ok=True)
    (environment / "pumpkin.toml").write_text(text)


def test_workflow_paths_are_relative_to_environment(
    tmp_path: Path, workflow_repo: Path
):
    environment = tmp_path / "task" / "environment"
    relative = Path("../../repo/tasks/demo/task.star")
    write_toml(
        environment, f'workflow = "{relative}"\n[agents]\nccode = "claude-code"\n'
    )
    workflow = Workflow.load(environment)
    assert workflow.root == workflow_repo.resolve()
    assert workflow.agent_name("ccode") == "claude-code"
    assert workflow.agent_name("oracle") == "reference"
    assert workflow.agent_name("anything") == "anything"


def test_workflow_problems_are_all_said(tmp_path: Path, workflow_repo: Path):
    environment = tmp_path / "environment"
    star = workflow_repo / "tasks" / "demo" / "task.star"
    write_toml(
        environment, f'workflow = "{star}"\n[args]\nagent = "x"\nrewards = ["score"]\n'
    )
    with pytest.raises(
        WorkflowConfigError, match=r"put `rewards = \[...\]` above \[args\]"
    ):
        Workflow.load(environment)
    write_toml(environment, 'workflow = "/nowhere/task.star"\n')
    with pytest.raises(WorkflowConfigError, match="no file at"):
        Workflow.load(environment)
    with pytest.raises(WorkflowConfigError, match="is missing"):
        Workflow.load(tmp_path / "elsewhere")


def test_rewards_of(tmp_path: Path, workflow_repo: Path):
    star = workflow_repo / "tasks" / "demo" / "task.star"
    workflow = Workflow(entry=star, root=workflow_repo, rewards=["score"])
    assert workflow.rewards_of({"score": 1, "x": 2}) == {"score": 1}
    with pytest.raises(WorkflowConfigError, match="no finite number for score"):
        workflow.rewards_of({"score": float("nan")})


def test_outcome_of_a_pumpkin_before_agents():
    outcome = parse_outcome(
        '{"state": "finished", "work_end": {"kind": "deadline"}, "new_field": 1,'
        ' "verdict": {"kind": "returned", "result": {"values": []},'
        ' "submission": {"payload": {"digest": "sha256:ab", "size": 1}, "finalized": false}}}'
    )
    (agent,) = outcome.agent_outcomes()
    assert agent.work_end and agent.work_end.kind == "deadline"
    assert agent.submission and agent.submission.payload.digest == "sha256:ab"


def test_tasks_cli(tmp_path: Path, workflow_repo: Path):
    out = tmp_path / "out"
    make_tasks(
        [str(workflow_repo), str(out), "--arg", "deadline_seconds=1800", "--arg", "agent=codex",
         "--reward", "score"]
    )  # fmt: skip
    task = out / "demo"
    config = tomllib.loads((task / "task.toml").read_text())
    assert config["task"] == {
        "name": "pumpkin/demo",
        "description": "A demo workflow for the tests.",
    }
    assert config["agent"]["timeout_sec"] == 2100.0
    assert config["environment"]["network_mode"] == "no-network"
    workflow = Workflow.load(task / "environment")
    assert workflow.args == {"deadline_seconds": 1800, "agent": "codex"}
    assert workflow.rewards == ["score"]
    assert (task / "tests" / "test.sh").stat().st_mode & 0o111
    # Harbor loads it as a task.
    from harbor.models.task.task import Task

    assert Task(task).name == "pumpkin/demo"


def test_tasks_cli_timeouts_are_backstops(tmp_path: Path, workflow_repo: Path):
    out = tmp_path / "out"
    make_tasks([str(workflow_repo), str(out)])
    config = tomllib.loads((out / "demo" / "task.toml").read_text())
    # No deadline given: the workflow's own bounds the work; Harbor's only backs it up.
    assert config["agent"]["timeout_sec"] == 24 * 3600.0
    assert config["verifier"]["timeout_sec"] == 6 * 3600.0


@pytest.mark.parametrize("name", ["harbor-pumpkin-tasks", "pumpkin-harbor-tasks"])
def test_tasks_cli_is_installed(tmp_path: Path, workflow_repo: Path, name: str):
    script = Path(sys.executable).with_name(name)
    done = subprocess.run(
        [script, workflow_repo, tmp_path / "o", "demo"], capture_output=True
    )
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "o" / "demo" / "environment" / "pumpkin.toml").is_file()


def test_imports_without_unix_only_modules():
    # Harbor's Windows CI imports every registered agent and environment.
    code = (
        "import sys\n"
        "for name in ('fcntl', 'termios', 'pwd', 'grp', 'resource'):\n"
        "    sys.modules[name] = None\n"
        "import harbor_pumpkin.agent, harbor_pumpkin.environment, harbor_pumpkin.tasks\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
