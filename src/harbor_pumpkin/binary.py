"""Which `pumpkin` runs a task's workflow: `--ek binary`, `$PUMPKIN_BIN`, the workflow repository's
own launcher, or the pinned release, installed where Pumpkin's launcher installs it so the two
share one install (and its lock)."""

from __future__ import annotations

import hashlib
import os
import platform
import shutil
import tarfile
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path

RELEASES = "https://github.com/FrontierCS/Pumpkin/releases/download"
TARGET = "x86_64-unknown-linux-musl"
# The file beside PUMPKIN.star that runs the Pumpkin a repository pins, as FrontierCS-2's does.
LAUNCHER = "pumpkin"


@dataclass(frozen=True)
class Pin:
    tag: str
    commit: str
    sha256: str

    @property
    def url(self) -> str:
        return f"{RELEASES}/{self.tag}/pumpkin-{self.tag}-{TARGET}.tar.xz"


PINNED = Pin(
    tag="2026-11-25.1",
    commit="643d32f45d7e9e9383c2aef8661db29c57947241",
    sha256="73eacdc8ddb6c00c1cf6e43c24691fcfce0de0891e925eb73173defd678bc180",
)


class PumpkinNotFoundError(RuntimeError):
    pass


def find_pumpkin(explicit: str | None, workflow_root: Path | None) -> Path:
    for given, origin in (
        (explicit, "--ek binary"),
        (os.environ.get("PUMPKIN_BIN"), "$PUMPKIN_BIN"),
    ):
        if given:
            # Absolute: `pumpkin` runs in the workflow's repository, not Harbor's directory.
            path = Path(given).expanduser().absolute()
            if not (path.is_file() and os.access(path, os.X_OK)):
                raise PumpkinNotFoundError(
                    f"{origin} names {path}, which is no executable"
                )
            return path
    if workflow_root is not None:
        launcher = workflow_root / LAUNCHER
        if launcher.is_file() and os.access(launcher, os.X_OK):
            return launcher
    if f"{platform.system()} {platform.machine()}" != "Linux x86_64":
        raise PumpkinNotFoundError(
            f"Pumpkin runs on Linux x86_64, not {platform.system()} {platform.machine()}"
        )
    return _installed(PINNED) / "bin" / "pumpkin"


def _cache() -> Path:
    base = os.environ.get("XDG_CACHE_HOME", "")
    return (Path(base) if base.startswith("/") else Path.home() / ".cache") / "pumpkin"


def _installed(pin: Pin) -> Path:
    cache = _cache()
    entry = cache / pin.sha256
    if _checked(entry, pin):
        return entry
    (cache / "locks").mkdir(parents=True, exist_ok=True)
    # Here, not at the top: Windows has no fcntl, and Harbor imports every registered agent.
    import fcntl

    with open(cache / "locks" / pin.sha256, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if _checked(entry, pin):
            return entry
        with tempfile.TemporaryDirectory(dir=cache, prefix=".install.") as scratch:
            archive = Path(scratch) / "release.tar.xz"
            try:
                with urllib.request.urlopen(pin.url, timeout=300) as response:
                    with archive.open("wb") as out:
                        shutil.copyfileobj(response, out)
            except OSError as error:
                raise PumpkinNotFoundError(
                    f"downloading {pin.url} failed: {error}"
                ) from error
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            if digest != pin.sha256:
                raise PumpkinNotFoundError(
                    f"{pin.url} has SHA-256 {digest}, not {pin.sha256}"
                )
            stage = Path(scratch) / "install"
            with tarfile.open(archive) as release:
                release.extractall(stage, filter="data")
            if not _checked(stage, pin):
                raise PumpkinNotFoundError(
                    f"{pin.url} holds no bin/pumpkin built from {pin.commit}"
                )
            stage.rename(entry)
    return entry


def _checked(entry: Path, pin: Pin) -> bool:
    try:
        commit = (entry / "commit").read_text().split()[0]
    except (OSError, IndexError):
        return False
    return commit == pin.commit and os.access(entry / "bin" / "pumpkin", os.X_OK)
