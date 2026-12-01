"""Harbor's own `Trial`, unmodified, running a fake `pumpkin` in the Pumpkin environment."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path

import pytest
from harbor.models.environment_type import EnvironmentType
from harbor.models.trial.config import EnvironmentConfig, VerifierConfig
from harbor.trial.trial import Trial

import harbor_pumpkin.environment as environment_module
from harbor_pumpkin.environment import (
    AGENT_IMPORT_PATH,
    ENVIRONMENT_IMPORT_PATH,
    PumpkinUsageError,
)
from conftest import run_trial


def record_of(trial: Trial) -> Path:
    runs = trial.paths.trial_dir / "pumpkin"
    (record,) = [p for p in runs.iterdir() if p.is_dir()]
    return record


def argv_of(trial: Trial) -> dict[str, str]:
    args = json.loads((record_of(trial) / "argv.json").read_text())["args"]
    return dict(arg.split("=", 1) for arg in args)


async def test_a_run_becomes_a_graded_trial(make_task, trial_config):
    config = trial_config(make_task(), agent_kwargs={"agent": "reference"})
    trial, result = await run_trial(config)

    assert result.exception_info is None
    assert result.verifier_result is not None
    # Numbers are rewards; a bool and a string are not.
    assert result.verifier_result.rewards == {"score": 0.75, "beats_reference": 1}
    assert result.agent_info.name == "pumpkin:reference"
    assert result.agent_info.version == "0.0.0 (fake 2026-01-01)"
    assert argv_of(trial) == {"agent": "reference"}
    paths = trial.paths
    values = json.loads((paths.verifier_dir / "result.json").read_text())
    assert values["summary"] == "fine" and values["passed"] is True
    assert (paths.verifier_dir / "pumpkin" / "out" / "result.json").is_file()
    assert (paths.agent_dir / "log" / "log.txt").read_text() == "agent log\n"
    assert (paths.artifacts_dir / "agent" / "solution.txt").read_text() == "agent\n"
    assert (record_of(trial) / "outcome.json").is_file()
    context = result.agent_result
    assert context is not None
    assert (context.n_input_tokens, context.n_output_tokens, context.cost_usd) == (
        100,
        20,
        0.5,
    )
    assert context.metadata == {"pumpkin_run_id": record_of(trial).name}
    # Harbor's agent time ends when the work phase does; the final call is the verifier's.
    assert result.agent_execution and result.verifier
    ended, judged = result.agent_execution.finished_at, result.verifier.started_at
    assert ended and judged and ended <= judged
    assert not (record_of(trial).parent / "cancelled").exists()


async def test_rewards_names_the_values_to_keep(make_task, trial_config):
    _, result = await run_trial(trial_config(make_task(rewards=["score"])))
    assert result.verifier_result and result.verifier_result.rewards == {"score": 0.75}


async def test_args_merge_in_order(make_task, trial_config):
    task = make_task(
        args={"agent": "codex", "model": "m0", "effort": "low", "x": 1, "keep": True}
    )
    config = trial_config(
        task,
        model="anthropic/claude-sonnet-5-5",
        agent_kwargs={
            "agent": "claude-code",
            "args": "x=2,y=3,keep=",
            "reasoning_effort": "high",
        },
    )
    trial, result = await run_trial(config)
    assert result.exception_info is None
    assert argv_of(trial) == {
        "agent": "claude-code",
        "model": "claude-sonnet-5-5",
        "effort": "high",
        "x": "2",
        "y": "3",
    }
    assert result.agent_info.name == "pumpkin:claude-code"


async def test_ak_overrides_win_and_aliases_apply(make_task, trial_config):
    config = trial_config(
        make_task(args={"model": "m0"}),
        "pumpkin",
        model="openai/gpt-x",
        agent_kwargs={
            "agent": "oracle",
            "model": "m9",
            "effort": "max",
            "args": {"n": 2},
        },
    )
    trial, result = await run_trial(config)
    assert argv_of(trial) == {
        "agent": "reference",
        "model": "m9",
        "effort": "max",
        "n": "2",
    }
    assert result.agent_info.name == "pumpkin:oracle"


@pytest.mark.parametrize(
    "scenario, error",
    [
        ("deadline", "AgentTimeoutError"),
        ("exited", "NonZeroAgentExitCodeError"),
        ("failed_agent", "PumpkinRunError"),
    ],
)
async def test_an_agents_end_is_its_error_and_the_reward_stays(
    scenario, error, make_task, trial_config, monkeypatch
):
    monkeypatch.setenv("FAKE_PUMPKIN", scenario)
    _, result = await run_trial(trial_config(make_task()))
    assert result.exception_info and result.exception_info.exception_type == error
    assert result.verifier_result and result.verifier_result.rewards
    assert result.verifier_result.rewards["score"] == 0.75


async def test_no_submission_has_no_reward(make_task, trial_config, monkeypatch):
    monkeypatch.setenv("FAKE_PUMPKIN", "no_submission")
    trial, result = await run_trial(trial_config(make_task()))
    assert result.exception_info
    assert result.exception_info.exception_type == "RewardFileNotFoundError"
    assert result.verifier_result is None
    assert "nothing submitted" in trial.paths.test_stdout_path.read_text()


async def test_a_final_call_timeout_is_the_verifiers(
    make_task, trial_config, monkeypatch
):
    monkeypatch.setenv("FAKE_PUMPKIN", "final_timeout")
    _, result = await run_trial(trial_config(make_task()))
    assert result.exception_info
    assert result.exception_info.exception_type == "VerifierTimeoutError"


async def test_a_failed_run_fails_the_agent(make_task, trial_config, monkeypatch):
    monkeypatch.setenv("FAKE_PUMPKIN", "failed")
    _, result = await run_trial(trial_config(make_task()))
    assert (
        result.exception_info
        and result.exception_info.exception_type == "PumpkinRunError"
    )
    assert "image failed to build" in result.exception_info.exception_message


async def test_a_refused_run_says_why(make_task, trial_config, monkeypatch):
    monkeypatch.setenv("FAKE_PUMPKIN", "refuse")
    _, result = await run_trial(trial_config(make_task()))
    assert (
        result.exception_info
        and result.exception_info.exception_type == "PumpkinRunError"
    )
    assert "declared by no `arg()` call" in result.exception_info.exception_message


async def test_each_agent_of_several_keeps_its_logs(
    make_task, trial_config, monkeypatch
):
    monkeypatch.setenv("FAKE_PUMPKIN", "multi")
    trial, result = await run_trial(trial_config(make_task()))
    assert result.exception_info is None
    for role in ("a", "b"):
        assert (
            trial.paths.agent_dir / role / "out" / "out.txt"
        ).read_text() == f"{role} out\n"
        assert (trial.paths.artifacts_dir / role / role / "solution.txt").is_file()


async def test_no_room_is_retried(make_task, trial_config, monkeypatch):
    monkeypatch.setenv("FAKE_PUMPKIN_NO_ROOM", "2")
    monkeypatch.setattr(environment_module, "_RETRY_FIRST_DELAY_SEC", 0.01)
    _, result = await run_trial(trial_config(make_task()))
    assert result.exception_info is None
    assert result.verifier_result and result.verifier_result.rewards
    assert result.verifier_result.rewards["score"] == 0.75


async def test_no_room_gives_up_after_capacity_wait(
    make_task, trial_config, monkeypatch
):
    monkeypatch.setenv("FAKE_PUMPKIN_NO_ROOM", "99")
    config = trial_config(make_task(), env_kwargs={"capacity_wait_sec": 0})
    _, result = await run_trial(config)
    assert (
        result.exception_info
        and "no room for the run" in result.exception_info.exception_message
    )


async def test_a_timeout_cancels_the_run(make_task, trial_config, monkeypatch):
    monkeypatch.setenv("FAKE_PUMPKIN", "hang")
    task = make_task(agent_timeout_sec=1, verifier_timeout_sec=1)
    trial, result = await run_trial(trial_config(task))
    assert result.exception_info
    assert result.exception_info.exception_type == "AgentTimeoutError"
    assert (record_of(trial).parent / "cancelled").read_text() == record_of(trial).name


async def test_ctrl_c_cancels_the_run(make_task, trial_config, monkeypatch):
    monkeypatch.setenv("FAKE_PUMPKIN", "hang")
    trial = await Trial.create(trial_config(make_task()))
    running = asyncio.create_task(trial.run())
    runs = trial.paths.trial_dir / "pumpkin"
    for _ in range(200):
        if runs.is_dir() and any(p.is_dir() for p in runs.iterdir()):
            break
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.3)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert (runs / "cancelled").read_text() == record_of(trial).name
    outcome = json.loads((record_of(trial) / "outcome.json").read_text())
    assert outcome["state"] == "interrupted"


async def test_disabled_verification_cancels_the_judging(
    make_task, trial_config, monkeypatch
):
    monkeypatch.setenv("FAKE_PUMPKIN_JUDGE_SEC", "30")
    config = trial_config(make_task(), verifier=VerifierConfig(disable=True))
    trial, result = await run_trial(config)
    assert result.verifier_result is None
    assert (record_of(trial).parent / "cancelled").exists()


@pytest.mark.parametrize("agent", ["claude-code", "nop", "oracle"])
async def test_harbors_own_agents_are_refused_up_front(agent, make_task, trial_config):
    with pytest.raises(
        PumpkinUsageError,
        match=re.escape(f"use -a {AGENT_IMPORT_PATH} --ak agent={agent} "),
    ):
        await Trial.create(trial_config(make_task(), agent, model="anthropic/claude-x"))


async def test_pumpkin_agents_need_pumpkin_up_front(make_task, trial_config):
    config = trial_config(make_task())
    config.environment = EnvironmentConfig(type=EnvironmentType.DOCKER)
    with pytest.raises(
        PumpkinUsageError,
        match=re.escape(f"requires -e {ENVIRONMENT_IMPORT_PATH}, not -e docker"),
    ):
        await Trial.create(config)


async def test_the_deadline_follows_harbors_agent_timeout(make_task, trial_config):
    task = make_task(args={"deadline_seconds": 1800}, agent_timeout_sec=2100)
    trial, _ = await run_trial(trial_config(task))
    assert argv_of(trial)["deadline_seconds"] == "1800"

    config = trial_config(task)
    config.trial_name, config.agent_timeout_multiplier = "halved", 0.5
    trial, result = await run_trial(config)
    assert result.exception_info is None
    assert argv_of(trial)["deadline_seconds"] == "750"  # 2100 * 0.5 - 300 for startup

    config = trial_config(task, agent_kwargs={"args": "deadline_seconds=99"})
    config.trial_name, config.agent_timeout_multiplier = "given", 0.5
    trial, _ = await run_trial(config)
    assert argv_of(trial)["deadline_seconds"] == "99"


async def test_no_deadline_arg_is_added(make_task, trial_config):
    trial, _ = await run_trial(trial_config(make_task(agent_timeout_sec=2100)))
    assert "deadline_seconds" not in argv_of(trial)


async def test_a_timeout_too_short_for_a_deadline_is_refused(make_task, trial_config):
    config = trial_config(
        make_task(args={"deadline_seconds": 1800}, agent_timeout_sec=2100)
    )
    config.agent_timeout_multiplier = 0.1
    _, result = await run_trial(config)
    assert result.exception_info
    assert "leaves no time for the workflow's deadline_seconds" in (
        result.exception_info.exception_message
    )


async def test_harbor_timeouts_shorter_than_the_runs_are_warned_of(
    make_task, trial_config, monkeypatch, caplog
):
    monkeypatch.setenv("FAKE_PUMPKIN_FINAL_SEC", "900")
    task = make_task(args={"deadline_seconds": 1800}, agent_timeout_sec=2100)
    config = trial_config(task, agent_kwargs={"args": "deadline_seconds=3000"})
    with caplog.at_level(logging.WARNING):
        _, result = await run_trial(config)
    assert result.exception_info is None
    warned = " ".join(r.getMessage() for r in caplog.records)
    assert "agent timeout (2100s) is shorter than the run's deadline (3000s)" in warned
    assert (
        "verifier timeout (60s) is shorter than the final call's timeout (900s)"
        in warned
    )


async def test_a_relative_jobs_dir_keeps_the_record_in_the_trial(
    make_task, trial_config, tmp_path, workflow_repo, monkeypatch
):
    config = trial_config(make_task())
    monkeypatch.chdir(tmp_path)
    config.trials_dir = Path("relative-trials")
    trial, result = await run_trial(config)
    assert result.exception_info is None
    assert result.verifier_result is not None
    assert (tmp_path / "relative-trials" / config.trial_name / "pumpkin").is_dir()
    assert record_of(trial).is_dir()
    assert not (workflow_repo / "relative-trials").exists()
