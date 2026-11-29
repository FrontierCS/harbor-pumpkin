"""A run's `outcome.json` (Pumpkin's docs/record.md), read leniently so a newer Pumpkin's still
parses: unknown fields are ignored and every `kind` is kept as a string. It reads both the
one-agent form (`work_end` beside the verdict) and the form since 2026-11-22 (`agents[]`)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore")


class ExitStatus(_Model):
    code: int | None = None
    signal: int | str | None = None


class WorkEnd(_Model):
    kind: str  # deadline | finalized | agent_exited | agent_failed
    status: ExitStatus | None = None
    reason: str | None = None


class PayloadRef(_Model):
    digest: str
    size: int = 0


class Submission(_Model):
    payload: PayloadRef
    finalized: bool = False


class ResultValue(_Model):
    name: str
    value: Any = None


class CallResult(_Model):
    values: list[ResultValue] = Field(default_factory=list)


class Failure(_Model):
    kind: str  # timeout | error
    reason: str | None = None


class Verdict(_Model):
    kind: str  # returned | no_result | no_submission
    result: CallResult | None = None
    failure: Failure | None = None
    submission: Submission | None = None


class AgentOutcome(_Model):
    role: str = "agent"
    work_end: WorkEnd | None = None
    submission: Submission | None = None


class Tokens(_Model):
    input: int = 0
    output: int = 0
    cached: int = 0


class Usage(_Model):
    tokens: Tokens = Field(default_factory=Tokens)
    usd: float | None = None


class Outcome(_Model):
    state: str  # finished | failed | interrupted
    reason: str | None = None
    signal: Any = None
    usage: Usage | None = None
    verdict: Verdict | None = None
    agents: list[AgentOutcome] = Field(default_factory=list)
    work_end: WorkEnd | None = None  # a Pumpkin before `agents`

    def agent_outcomes(self) -> list[AgentOutcome]:
        if self.agents or self.state != "finished":
            return self.agents
        submission = self.verdict.submission if self.verdict else None
        return [AgentOutcome(work_end=self.work_end, submission=submission)]


def parse_outcome(text: str) -> Outcome:
    return Outcome.model_validate_json(text)
