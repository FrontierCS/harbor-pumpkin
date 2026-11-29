"""A stand-in for `pumpkin`: `--version`, `run --wait --outcome` and `cancel`, printing what the
real one prints on its standard error and writing a record like its own.

`FAKE_PUMPKIN` picks the scenario: ok (default), deadline, exited, failed_agent, no_submission,
final_timeout, failed, multi, hang, refuse; `FAKE_PUMPKIN_NO_ROOM=<n>` refuses the first n runs
for want of room; `FAKE_PUMPKIN_JUDGE_SEC` is how long the final call takes."""

from __future__ import annotations

import io
import json
import os
import signal
import sys
import tarfile
import time
from pathlib import Path


def say(message: str) -> None:
    sys.stderr.write(f"pumpkin: {message}\n")
    sys.stderr.flush()


def tar_bytes(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def write_payload(record: Path, files: dict[str, str], name: str) -> dict:
    data = tar_bytes(files)
    hexdigest = name.ljust(64, "0")
    (record / "payloads").mkdir(parents=True, exist_ok=True)
    (record / "payloads" / hexdigest).write_bytes(data)
    return {
        "payload": {"digest": f"sha256:{hexdigest}", "size": len(data)},
        "finalized": True,
    }


def run(argv: list[str]) -> int:
    flags: dict[str, str] = {}
    args: list[str] = []
    entry = ""
    rest = iter(argv)
    for word in rest:
        if word in ("--config", "--runs"):
            flags[word] = next(rest)
        elif word == "--arg":
            args.append(next(rest))
        elif word in ("--wait", "--outcome"):
            flags[word] = "1"
        else:
            entry = word
    scenario = os.environ.get("FAKE_PUMPKIN", "ok")
    runs = Path(flags.get("--runs", Path.cwd() / ".pumpkin" / "runs"))
    counter = runs / ".attempts"
    runs.mkdir(parents=True, exist_ok=True)
    attempts = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(attempts))
    if attempts <= int(os.environ.get("FAKE_PUMPKIN_NO_ROOM", "0")):
        say(
            "reserving on provider `local`: the run's roles need 2 whole cores at once, to hold "
            "their CPUs (`agent` 2), and run 20260101-000000-aaaaaaaa holds 4 of the 4 that this "
            "machine gives sandboxes: run it once it ends, or give its roles fewer CPUs"
        )
        return 1
    if scenario == "refuse":
        say(f"{entry}: arg `bogus` is declared by no `arg()` call")
        return 1
    run_id = f"20260101-000000-{attempts:08x}"
    record = runs / run_id
    record.mkdir()
    (record / "argv.json").write_text(
        json.dumps({"args": args, "entry": entry, "cwd": os.getcwd()})
    )
    (record / "driver.pid").write_text(str(os.getpid()))
    given = dict(arg.split("=", 1) for arg in args)
    (record / "ir.json").write_text(
        json.dumps({
            "deadline_seconds": int(given.get("deadline_seconds", "60")),
            "final": {"timeout_seconds": int(os.environ.get("FAKE_PUMPKIN_FINAL_SEC", "30"))},
        })
    )  # fmt: skip
    say(f"run {run_id} records into {record}")
    say(f"run {run_id} started")
    say(
        f"following run {run_id}, recorded in {record}: ending `pumpkin run` does not stop it"
    )
    roles = ["a", "b"] if scenario == "multi" else ["agent"]
    for role in roles:
        say(f"   0:01 {role} started on local/cpu2")
        for part in ("log", "out"):
            (record / "agents" / role / part).mkdir(parents=True)
            (record / "agents" / role / part / f"{part}.txt").write_text(
                f"{role} {part}\n"
            )

    if scenario == "failed":
        outcome = {"state": "failed", "reason": "the agent's image failed to build"}
        return finish(
            record,
            run_id,
            outcome,
            flags,
            "failed: the agent's image failed to build",
            1,
        )
    if scenario == "hang":
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        while not (record / "outcome.json").exists():
            time.sleep(0.05)
        return 1

    time.sleep(0.2)
    say("   0:02 the work phase ended")
    say("   0:02 final call job 1 asked on local/cpu2")
    judged = time.monotonic() + float(os.environ.get("FAKE_PUMPKIN_JUDGE_SEC", "0.3"))
    while time.monotonic() < judged:
        if (
            record / "outcome.json"
        ).exists():  # cancelled: the follower sees the run end
            say(f"run {run_id} was interrupted; its record is {record}")
            return 1
        time.sleep(0.05)
    work_end = {
        "deadline": {"kind": "deadline"},
        "exited": {"kind": "agent_exited", "status": {"code": 1}},
        "failed_agent": {"kind": "agent_failed", "reason": "the sandbox was lost"},
    }.get(scenario, {"kind": "agent_exited", "status": {"code": 0}})
    agents = []
    for role in roles:
        submission = (
            None
            if scenario == "no_submission"
            else write_payload(record, {f"{role}/solution.txt": f"{role}\n"}, role)
        )
        agents.append({"role": role, "work_end": work_end, "submission": submission})
    if scenario == "no_submission":
        verdict = {"kind": "no_submission"}
    elif scenario == "final_timeout":
        verdict = {"kind": "no_result", "failure": {"kind": "timeout"}}
    else:
        values = [
            {"name": "score", "value": 0.75},
            {"name": "beats_reference", "value": 1},
            {"name": "summary", "value": "fine"},
            {"name": "passed", "value": True},
        ]
        verdict = {"kind": "returned", "result": {"values": values}}
        (record / "jobs" / "1" / "out").mkdir(parents=True)
        (record / "jobs" / "1" / "out" / "result.json").write_text("{}")
        (record / "jobs" / "1" / "log").mkdir()
        (record / "log.jsonl").write_text(
            json.dumps({"actions": [{"kind": "start_final_call", "job": 1}], "seq": 0})
            + "\n"
        )
    outcome = {
        "state": "finished",
        "agents": agents,
        "verdict": verdict,
        "usage": {"tokens": {"input": 100, "output": 20, "cached": 40}, "usd": 0.5},
    }
    returned = verdict["kind"] == "returned"
    how = (
        "finished with a result (score=0.75)"
        if returned
        else "finished without a result"
    )
    return finish(record, run_id, outcome, flags, how, 0 if returned else 3)


def finish(
    record: Path, run_id: str, outcome: dict, flags: dict, how: str, code: int
) -> int:
    text = json.dumps(outcome)
    (record / "outcome.json").write_text(text)
    say(f"run {run_id} {how}; its record is {record}")
    if "--outcome" in flags:
        sys.stdout.write(text + "\n")
    return code


def cancel(argv: list[str]) -> int:
    runs = (
        Path(argv[argv.index("--runs") + 1])
        if "--runs" in argv
        else Path(".pumpkin/runs")
    )
    record = runs / argv[-1]
    (record.parent / "cancelled").write_text(argv[-1])
    if record.is_dir() and not (record / "outcome.json").exists():
        (record / "outcome.json").write_text(
            json.dumps({"state": "interrupted", "signal": 15})
        )
    print(f"pumpkin: run {argv[-1]} was interrupted", file=sys.stderr)
    return 0


def main() -> int:
    argv = sys.argv[1:]
    if argv == ["--version"]:
        print("pumpkin 0.0.0 (fake 2026-01-01)")
        return 0
    if argv and argv[0] == "run":
        return run(argv[1:])
    if argv and argv[0] == "cancel":
        return cancel(argv[1:])
    print(f"fake pumpkin: unsupported {argv}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
