"""`harbor-pumpkin-tasks`: a Harbor dataset of a Pumpkin workflow repository's tasks, one Harbor
task per `tasks/<name>/task.star`, each of which Harbor runs as one native `pumpkin run`."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

from harbor_pumpkin.timeouts import DEADLINE_ARG, STARTUP_MARGIN_SEC
from harbor_pumpkin.workflow import FILE_NAME

# Harbor's timeouts are backstops: Pumpkin bounds the agents' work by the run's deadline and the
# final call by its own timeout. Without a given deadline the workflow's default holds (5 hours
# in FrontierCS-2), and FrontierCS-2's slowest judges take 4 hours.
DEFAULT_AGENT_TIMEOUT_SEC = 24 * 3600.0
DEFAULT_VERIFIER_TIMEOUT_SEC = 6 * 3600.0
TEST_SH = """#!/bin/sh
# Rewards come from the Pumpkin workflow's final call; the Pumpkin environment answers
# this script.
exit 0
"""


def _toml(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml(item) for item in value) + "]"
    return json.dumps(str(value))  # a JSON string is a TOML basic string


def _key(name: str) -> str:
    return name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else json.dumps(name)


def _scalar(text: str) -> Any:
    for parse in (int, float):
        try:
            return parse(text)
        except ValueError:
            pass
    return {"true": True, "false": False}.get(text, text)


def _summary(star: Path) -> str:
    """The first line of the `.star` file's leading docstring, if it has one."""
    match = re.match(r'\s*(?:#[^\n]*\n\s*)*"""\s*(.*?)"""', star.read_text(), re.S)
    return (
        match.group(1).strip().splitlines()[0]
        if match and match.group(1).strip()
        else ""
    )


def write_task(
    star: Path,
    out: Path,
    *,
    args: dict[str, Any],
    rewards: list[str] | None,
    agent_timeout_sec: float,
    verifier_timeout_sec: float,
) -> None:
    name = star.parent.name
    summary = _summary(star) or f"The Pumpkin workflow {name}."
    (out / "environment").mkdir(parents=True, exist_ok=True)
    (out / "tests").mkdir(exist_ok=True)
    (out / "task.toml").write_text(
        'schema_version = "1.4"\n\n'
        f"[task]\nname = {_toml(f'pumpkin/{name}')}\ndescription = {_toml(summary)}\n\n"
        f"[agent]\ntimeout_sec = {_toml(agent_timeout_sec)}\n\n"
        '[environment]\nnetwork_mode = "no-network"\n\n'
        f"[verifier]\ntimeout_sec = {_toml(verifier_timeout_sec)}\n"
    )
    readme = star.parent / "README.md"
    (out / "instruction.md").write_text(
        readme.read_text() if readme.is_file() else f"# {name}\n\n{summary}\n"
    )
    lines = [f"workflow = {_toml(str(star.resolve()))}"]
    if rewards is not None:
        lines.append(f"rewards = {_toml(rewards)}")
    if args:  # a table last: keys after it would be its own
        lines += ["", "[args]", *(f"{_key(k)} = {_toml(v)}" for k, v in args.items())]
    (out / "environment" / FILE_NAME).write_text("\n".join(lines) + "\n")
    test = out / "tests" / "test.sh"
    test.write_text(TEST_SH)
    test.chmod(0o755)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="harbor-pumpkin-tasks", description=__doc__)
    parser.add_argument("workflow_repo", type=Path, help="holds tasks/*/task.star")
    parser.add_argument("out_dir", type=Path, help="the Harbor dataset to write")
    parser.add_argument("tasks", nargs="*", help="task names (default: all)")
    parser.add_argument("--arg", action="append", default=[], metavar="KEY=VALUE")
    parser.add_argument("--reward", action="append", metavar="KEY")
    parser.add_argument("--agent-timeout-sec", type=float, default=None)
    parser.add_argument(
        "--verifier-timeout-sec", type=float, default=DEFAULT_VERIFIER_TIMEOUT_SEC
    )
    options = parser.parse_args(argv)

    args: dict[str, Any] = {}
    for pair in options.arg:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            parser.error(f"--arg {pair!r} is not KEY=VALUE")
        args[key] = _scalar(value)
    agent_timeout = options.agent_timeout_sec
    if agent_timeout is None:
        deadline = args.get(DEADLINE_ARG)
        agent_timeout = (
            float(deadline) + STARTUP_MARGIN_SEC
            if isinstance(deadline, int | float)
            else DEFAULT_AGENT_TIMEOUT_SEC
        )
    tasks_dir = options.workflow_repo / "tasks"
    names = options.tasks or sorted(
        p.parent.name for p in tasks_dir.glob("*/task.star")
    )
    if not names:
        parser.error(f"no tasks/*/task.star in {options.workflow_repo}")
    for name in names:
        star = tasks_dir / name / "task.star"
        if not star.is_file():
            parser.error(f"no {star}")
        write_task(
            star,
            options.out_dir / name,
            args=args,
            rewards=options.reward,
            agent_timeout_sec=agent_timeout,
            verifier_timeout_sec=options.verifier_timeout_sec,
        )
    print(f"wrote {len(names)} task(s) to {options.out_dir}")


if __name__ == "__main__":
    main()
