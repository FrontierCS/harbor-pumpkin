"""A Harbor environment in which the task's Pumpkin workflow runs as one native `pumpkin run`, which owns
every sandbox, and Harbor's own trial steps map onto it:

* `PumpkinAgent.run()` calls `run_workflow()`, which starts `pumpkin run --wait --outcome` and
  returns once Pumpkin says "the work phase ended": Harbor's agent time is the agents' work.
* Harbor's default verifier then execs `tests/test.sh`; `exec()` answers it by waiting for the
  same run's final call and writing `verifier/reward.json` from what it returned. Every other
  exec (`rm -f`, `chmod`) and every transfer is a no-op, as everything is on this host.
* `stop()` cancels a run that hasn't ended, so no sandbox outlives the trial.
"""

from __future__ import annotations

import asyncio
import collections
import json
import re
import shutil
import tarfile
import time
import tomllib
from contextlib import suppress
from pathlib import Path
from typing import Any, cast

from harbor.agents.installed.base import NonZeroAgentExitCodeError
from harbor.environments.base import BaseEnvironment, ExecResult
from harbor.environments.capabilities import EnvironmentCapabilities
from harbor.environments.options import EnvironmentOptions
from harbor.models.agent.context import AgentContext
from harbor.models.agent.name import AgentName
from harbor.trial.errors import AgentTimeoutError, VerifierTimeoutError
from harbor.verifier.verifier import VerifierOutputParseError
from pydantic import Field

from harbor_pumpkin.binary import find_pumpkin
from harbor_pumpkin.outcome import Outcome, parse_outcome
from harbor_pumpkin.timeouts import HarborTimeouts, harbor_timeouts, mismatches
from harbor_pumpkin.workflow import Workflow, WorkflowConfigError

DEFAULT_CONFIG = "~/.config/pumpkin/pumpkin.toml"
# What `pumpkin run` says on its standard error, each line after "pumpkin: ".
_STARTED = re.compile(r"^pumpkin: run (\S+) (?:records into|started)\b")
_RECORDS_INTO = re.compile(r"^pumpkin: run \S+ records into (.+)$")
_FOLLOWING = re.compile(r"^pumpkin: following run (\S+), recorded in (.+): ending")
_WORK_ENDED = re.compile(r"^pumpkin:\s+[\d:]+ the work phase ended$")
_RECORD_IS = "; its record is "
# The local provider's refusal while other runs hold its cores: "... run it once they end".
_NO_ROOM = re.compile(r"run it once (?:it ends|they end)")
_RETRY_FIRST_DELAY_SEC = 5.0
_FOLLOW_GRACE_SEC = 120
_CANCEL_TIMEOUT_SEC = 600


# What users pass to `harbor run -e` and `-a`.
ENVIRONMENT_IMPORT_PATH = "harbor_pumpkin.environment:PumpkinEnvironment"
AGENT_IMPORT_PATH = "harbor_pumpkin.agent:PumpkinAgent"


class PumpkinRunError(RuntimeError):
    """A Pumpkin run failed to start, failed, or was interrupted."""


class PumpkinUsageError(ValueError):
    """The Pumpkin environment and the Pumpkin agent go together."""


class PumpkinOptions(EnvironmentOptions):
    config: str | None = Field(
        default=None, description=f"Pumpkin's configuration (default {DEFAULT_CONFIG})."
    )
    binary: str | None = Field(
        default=None,
        description="The `pumpkin` to run (default: $PUMPKIN_BIN, the workflow repository's "
        "launcher, or the pinned release).",
    )
    capacity_wait_sec: float = Field(
        default=3600.0,
        ge=0,
        description="How long to retry `pumpkin run` while the local provider has no room.",
    )


def _config_path(options: PumpkinOptions) -> Path:
    return Path(options.config or DEFAULT_CONFIG).expanduser().resolve()


class PumpkinEnvironment(BaseEnvironment):
    options_model = PumpkinOptions

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.workflow: Workflow
        self.binary: Path | None = None
        self.run_id: str | None = None
        self.agent_started = False
        self._controller = False
        self._process: asyncio.subprocess.Process | None = None
        self._follow: asyncio.Task[None] | None = None
        self._started = asyncio.Event()
        self._work_ended = asyncio.Event()
        self._lines: collections.deque[str] = collections.deque(maxlen=400)
        self._stdout = b""
        self._record_said: Path | None = None
        self._record_dir: Path | None = None
        self._outcome: Outcome | None = None
        self._context: AgentContext | None = None
        self._agent_error_raised = False
        self._deferred: Exception | None = None
        super().__init__(*args, **kwargs)

    @staticmethod
    def type() -> str:
        return "pumpkin"

    @property
    def capabilities(self) -> EnvironmentCapabilities:
        # Pumpkin, not Harbor, decides each sandbox's network: no route out but its model's.
        return EnvironmentCapabilities(disable_internet=True, mounted=True)

    @property
    def _options(self) -> PumpkinOptions:
        return cast(PumpkinOptions, self.options)

    @property
    def runs_dir(self) -> Path:
        # Absolute: `pumpkin` runs in the workflow's repository, not Harbor's directory.
        return (self.trial_paths.trial_dir / "pumpkin").absolute()

    def harbor_timeouts(self) -> HarborTimeouts:
        return harbor_timeouts(self.trial_paths.trial_dir, self.environment_dir.parent)

    def is_path_mounted(self, environment_path: Any, host_path: Path) -> bool:
        # Everything Harbor would copy out of a sandbox is already on this host, in the record.
        return True

    def _validate_definition(self) -> None:
        # Before Harbor checks the network policy, which an installed agent would widen.
        agent = trial_lock(self.trial_paths.trial_dir).get("agent", {}).get("name")
        if agent in AgentName.values() and agent != "pumpkin":
            raise PumpkinUsageError(_misuse(agent))
        self.workflow = Workflow.load(self.environment_dir)

    @classmethod
    def preflight(cls, kwargs: dict[str, Any] | None = None) -> None:
        options = cast(PumpkinOptions, cls.parse_options(kwargs))
        config = _config_path(options)
        if not config.is_file():
            raise ValueError(
                f"Pumpkin's configuration {config} is missing: write one "
                "(`pumpkin help config`) or pass --ek config=<path>"
            )

    async def start(self, force_build: bool) -> None:
        config = _config_path(self._options)
        try:
            table = tomllib.loads(config.read_text())
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ValueError(f"Pumpkin's configuration {config}: {exc}") from exc
        # A controller's `run` takes no `--runs`; `run --wait` copies the record here at the end.
        self._controller = "controller" in table or "controllers" in table
        self.binary = await asyncio.to_thread(
            find_pumpkin, self._options.binary, self.workflow.root
        )
        self.runs_dir.mkdir(parents=True, exist_ok=True)

    async def pumpkin_version(self) -> str:
        if self.binary is None:
            return "unknown"
        process = await asyncio.create_subprocess_exec(
            str(self.binary), "--version", stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        out, _ = await process.communicate()
        return (
            out.decode(errors="replace").strip().removeprefix("pumpkin ") or "unknown"
        )

    # The agent's part.

    async def run_workflow(self, args: dict[str, str], context: AgentContext) -> None:
        """Starts the run and returns once its work phase has ended."""
        self.agent_started = True
        self._context = context
        await self._start(
            [part for k, v in args.items() for part in ("--arg", f"{k}={v}")]
        )
        self._warn_of_harbor_timeouts()
        await _first(self._work_ended.wait(), self._follow)
        if self._work_ended.is_set():
            return
        # The run ended, or `pumpkin` stopped following it, before its work phase did.
        outcome = await self._conclude()
        error = _run_error(outcome) or _agent_error(outcome)
        if error is not None:
            self._agent_error_raised = True
            raise error

    async def _start(self, cli: list[str]) -> None:
        if self.binary is None:
            raise PumpkinRunError("the environment has not started")
        command = [
            str(self.binary),
            "run",
            "--config",
            str(_config_path(self._options)),
        ]
        if not self._controller:
            command += ["--runs", str(self.runs_dir)]
        command += ["--wait", "--outcome", *cli, str(self.workflow.entry)]
        give_up = time.monotonic() + self._options.capacity_wait_sec
        delay = _RETRY_FIRST_DELAY_SEC
        while True:
            self._lines.clear()
            self._follow = asyncio.create_task(self._follow_run(command))
            await _first(self._started.wait(), self._follow)
            if self.run_id is not None:
                return
            tail = self._tail()
            if not _NO_ROOM.search(tail):
                raise PumpkinRunError(f"`pumpkin run` started no run:\n{tail}")
            if time.monotonic() + delay > give_up:
                raise PumpkinRunError(
                    f"no room for the run within {self._options.capacity_wait_sec:.0f}s:\n{tail}"
                )
            self.logger.info(
                "Waiting for room on Pumpkin's provider: %s", self._lines[-1]
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)

    async def _follow_run(self, command: list[str]) -> None:
        log = self.runs_dir / "run.log"
        with log.open("a") as out:
            out.write("$ " + " ".join(command) + "\n")
        process = self._process = await asyncio.create_subprocess_exec(
            *command, cwd=self.workflow.root,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )  # fmt: skip
        if process.stdout is None or process.stderr is None:
            raise PumpkinRunError("`pumpkin run` has no output pipes")
        stderr = process.stderr

        async def read_stderr() -> None:
            with log.open("a") as out:
                while line := await stderr.readline():
                    text = line.decode(errors="replace").rstrip("\n")
                    out.write(text + "\n")
                    out.flush()
                    self._observe(text)

        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(read_stderr())
                stdout = group.create_task(process.stdout.read())
            self._stdout = stdout.result()
            await process.wait()
        except asyncio.CancelledError:
            with suppress(ProcessLookupError):
                process.terminate()
            raise

    def _observe(self, text: str) -> None:
        self._lines.append(text)
        if (
            match := _STARTED.match(text) or _FOLLOWING.match(text)
        ) and self.run_id is None:
            self.run_id = match.group(1)
            if self._context is not None:
                self._context.metadata = {
                    **(self._context.metadata or {}), "pumpkin_run_id": self.run_id
                }  # fmt: skip
            self._started.set()
        if match := _RECORDS_INTO.match(text):
            self._record_dir = Path(match.group(1).strip())
        if _WORK_ENDED.match(text):
            self._work_ended.set()
        if text.startswith("pumpkin: run ") and _RECORD_IS in text:
            self._record_said = Path(text.rpartition(_RECORD_IS)[2].strip())

    def _warn_of_harbor_timeouts(self) -> None:
        """Says where Harbor would stop the trial before the run itself would."""
        if self._record_dir is None:
            return
        try:
            ir = json.loads((self._record_dir / "ir.json").read_text())
        except (OSError, ValueError):
            return
        for problem in mismatches(ir, self.harbor_timeouts()):
            self.logger.warning(problem)

    def _tail(self, lines: int = 30) -> str:
        return "\n".join(list(self._lines)[-lines:])

    # The verifier's part.

    async def exec(
        self,
        command: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
        user: str | int | None = None,
    ) -> ExecResult:
        if not self.agent_started:
            agent = trial_lock(self.trial_paths.trial_dir).get("agent", {}).get("name")
            raise PumpkinUsageError(_misuse(agent or "<agent>"))
        if not command.lstrip().startswith(("chmod ", "rm ")) and re.search(
            r"\btest\.(sh|bat)\b", command
        ):
            return await self._grade()
        return ExecResult(return_code=0)

    async def _grade(self) -> ExecResult:
        """Waits for the run's final call and writes its values as Harbor's rewards."""
        outcome = await self._conclude()
        verifier_dir = self.trial_paths.verifier_dir
        verifier_dir.mkdir(parents=True, exist_ok=True)

        def say(reason: str) -> None:
            self.trial_paths.test_stdout_path.write_text(
                f"{self._tail()}\n\n{reason}\n"
            )

        if (error := _run_error(outcome)) is not None:
            say(str(error))
            raise error
        if not self._agent_error_raised:
            # Known only now that the run has ended; Harbor records it from `stop()`, after it
            # has kept the reward.
            self._deferred = _agent_error(outcome)
        verdict = outcome.verdict
        if verdict is None or verdict.kind == "no_submission":
            ends = ", ".join(
                f"{a.role}: {a.work_end.kind}"
                for a in outcome.agent_outcomes()
                if a.work_end
            )
            say(f"No reward: the agents' work ended ({ends}) with nothing submitted.")
            return ExecResult(return_code=1)
        if verdict.kind != "returned" or verdict.result is None:
            failure = verdict.failure
            say(
                f"No reward: the final call returned no result ({failure or verdict.kind})."
            )
            if failure is not None and failure.kind == "timeout":
                raise VerifierTimeoutError("the workflow's final call timed out")
            return ExecResult(return_code=1)
        values = {value.name: value.value for value in verdict.result.values}
        (verifier_dir / "result.json").write_text(json.dumps(values, indent=2))
        try:
            rewards = self.workflow.rewards_of(values)
        except WorkflowConfigError as exc:
            say(f"No reward: {exc}")
            raise VerifierOutputParseError(str(exc)) from exc
        if not rewards:
            say("No reward: the final call returned no number.")
            raise VerifierOutputParseError("the final call returned no number")
        self.trial_paths.reward_json_path.write_text(json.dumps(rewards, indent=2))
        say(f"Rewards: {json.dumps(rewards)}")
        return ExecResult(return_code=0, stdout=json.dumps(rewards))

    async def _conclude(self) -> Outcome:
        """The run's outcome, once it has ended; copies its record's parts into the trial."""
        if self._outcome is not None:
            return self._outcome
        if self._follow is None or self.run_id is None:
            raise PumpkinRunError("no Pumpkin run was started")
        await asyncio.shield(self._follow)
        record = await asyncio.to_thread(self._record)
        text = self._stdout.decode(errors="replace")
        if "{" in text:
            text = text[text.index("{") :]
        elif record is not None and (record / "outcome.json").is_file():
            text = (record / "outcome.json").read_text()
        else:
            raise PumpkinRunError(f"run {self.run_id} has no outcome:\n{self._tail()}")
        outcome = self._outcome = parse_outcome(text)
        if record is not None:
            await asyncio.to_thread(self._collect, record, outcome)
        if self._context is not None and outcome.usage is not None:
            tokens = outcome.usage.tokens
            self._context.n_input_tokens = tokens.input
            self._context.n_cache_tokens = tokens.cached
            self._context.n_output_tokens = tokens.output
            self._context.cost_usd = outcome.usage.usd
        return outcome

    def _record(self) -> Path | None:
        """The run's record, in `<trial>/pumpkin/<id>`, copied there from where a controller's
        run left it."""
        if self.run_id is None:
            return None
        own = self.runs_dir / self.run_id
        if (
            not own.is_dir()
            and self._record_said is not None
            and self._record_said.is_dir()
        ):
            shutil.copytree(self._record_said, own, symlinks=True)
        return own if own.is_dir() else None

    def _collect(self, record: Path, outcome: Outcome) -> None:
        paths = self.trial_paths
        agents = record / "agents"
        roles = (
            {p.name: p for p in sorted(agents.iterdir()) if p.is_dir()}
            if agents.is_dir()
            else {"agent": record / "agent"}
        )
        for role, source in roles.items():
            target = paths.agent_dir if len(roles) == 1 else paths.agent_dir / role
            for part in ("log", "out"):
                if (source / part).is_dir():
                    shutil.copytree(source / part, target / part, dirs_exist_ok=True)
        submitted = [
            (a.role, a.submission) for a in outcome.agent_outcomes() if a.submission
        ]
        for role, submission in submitted:
            target = (
                paths.artifacts_dir
                if len(submitted) == 1
                else paths.artifacts_dir / role
            )
            _unpack(record, submission.payload.digest, target)
        if (job := _final_job(record)) is not None:
            for part in ("out", "log"):
                if (job / part).is_dir():
                    shutil.copytree(
                        job / part,
                        paths.verifier_dir / "pumpkin" / part,
                        dirs_exist_ok=True,
                    )

    # Teardown.

    async def stop(self, delete: bool) -> None:
        if self._outcome is None:
            await self._cancel()
        follow = self._follow
        if follow is not None and not follow.done():
            try:
                await asyncio.wait_for(asyncio.shield(follow), _FOLLOW_GRACE_SEC)
            except TimeoutError:
                follow.cancel()
        if (
            self._outcome is None
            and follow is not None
            and follow.done()
            and self.run_id
        ):
            with suppress(Exception):
                await self._conclude()  # keep what the stopped run left
        if self._deferred is not None:
            error, self._deferred = self._deferred, None
            raise error

    async def _cancel(self) -> None:
        if self.binary is None:
            return
        run_ids = [self.run_id] if self.run_id else []
        if not run_ids and not self._controller and self.runs_dir.is_dir():
            run_ids = [p.name for p in self.runs_dir.iterdir() if p.is_dir()]
        if not run_ids:
            # Before its run started, `pumpkin run`'s driver ends with it.
            if self._process is not None and self._process.returncode is None:
                with suppress(ProcessLookupError):
                    self._process.terminate()
            return
        runs = [] if self._controller else ["--runs", str(self.runs_dir)]
        for run_id in run_ids:
            if (
                not self._controller
                and (self.runs_dir / run_id / "outcome.json").exists()
            ):
                continue
            with (self.runs_dir / "cancel.log").open("a") as log:
                # A session of its own, so that a second Ctrl-C doesn't stop the cleanup.
                process = await asyncio.create_subprocess_exec(
                    str(self.binary), "cancel", *runs, run_id, cwd=self.workflow.root,
                    stdout=log, stderr=log, start_new_session=True,
                )  # fmt: skip
                try:
                    await asyncio.wait_for(process.wait(), _CANCEL_TIMEOUT_SEC)
                except TimeoutError:
                    self.logger.warning(
                        "`pumpkin cancel %s` did not end in time", run_id
                    )

    # Nothing moves in or out of a sandbox: Pumpkin's record is on this host.

    async def upload_file(self, source_path: Path | str, target_path: str) -> None:
        pass

    async def upload_dir(self, source_dir: Path | str, target_dir: str) -> None:
        pass

    async def download_file(self, source_path: str, target_path: Path | str) -> None:
        pass

    async def download_dir(self, source_dir: str, target_dir: Path | str) -> None:
        pass


def trial_lock(trial_dir: Path) -> dict[str, Any]:
    """The trial's `lock.json`, which Harbor writes before it makes the agent and environment."""
    try:
        return json.loads((trial_dir / "lock.json").read_text())
    except (OSError, ValueError):
        return {}


def _misuse(agent: str) -> str:
    return (
        f"-e {ENVIRONMENT_IMPORT_PATH} runs native Pumpkin workflows; use "
        f"-a {AGENT_IMPORT_PATH} --ak agent={agent} (without --ak agent for "
        f"environment/pumpkin.toml's agent) instead of -a {agent}"
    )


async def _first(waited: Any, task: asyncio.Task[None] | None) -> None:
    """Waits for `waited` or for `task` to end, whichever comes first; cancelling the wait leaves
    `task` running."""
    waiter = asyncio.ensure_future(waited)
    try:
        await asyncio.wait(
            {waiter, *([task] if task else [])}, return_when=asyncio.FIRST_COMPLETED
        )
    finally:
        waiter.cancel()


def _run_error(outcome: Outcome) -> PumpkinRunError | None:
    if outcome.state == "failed":
        return PumpkinRunError(f"the Pumpkin run failed: {outcome.reason}")
    if outcome.state != "finished":
        return PumpkinRunError(
            f"the Pumpkin run ended {outcome.state} ({outcome.signal})"
        )
    return None


def _agent_error(outcome: Outcome) -> Exception | None:
    for agent in outcome.agent_outcomes():
        end = agent.work_end
        if end is None:
            continue
        if end.kind == "deadline":
            return AgentTimeoutError(
                f"{agent.role}: the work phase reached its deadline"
            )
        if end.kind == "agent_failed":
            return PumpkinRunError(f"{agent.role}'s sandbox failed: {end.reason}")
        status = end.status
        if end.kind == "agent_exited" and status and (status.code or status.signal):
            how = f"status {status.code}" if status.code else f"signal {status.signal}"
            return NonZeroAgentExitCodeError(f"{agent.role} exited with {how}")
    return None


def _final_job(record: Path) -> Path | None:
    """The final call's job: `log.jsonl`'s `start_final_call` names it among train calls'."""
    log = record / "log.jsonl"
    if not log.is_file():
        return None
    for line in log.read_text().splitlines():
        with suppress(ValueError):
            for action in json.loads(line).get("actions") or []:
                if action.get("kind") == "start_final_call" and "job" in action:
                    job = record / "jobs" / str(action["job"])
                    return job if job.is_dir() else None
    return None


def _unpack(record: Path, digest: str, target: Path) -> None:
    """A submission's payload, unpacked if it is a tar (by tarfile's `data` filter, as the
    agent made it), else copied as `submission`."""
    payload = record / "payloads" / digest.removeprefix("sha256:")
    if not payload.is_file():
        return
    target.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(payload) as archive:
            archive.extractall(target, filter="data")
    except tarfile.TarError:
        shutil.copyfile(payload, target / "submission")
