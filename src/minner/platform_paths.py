"""Cross-platform path defaults, file locking, and atomic writes (Linux + Windows)."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import sys
import threading
import time
from typing import Iterator


@dataclass(frozen=True)
class PlatformDefaults:
    config_file: Path
    secrets_file: Path
    miner_env_file: Path
    state_file: Path
    miner_log_file: Path
    rigel_binary: Path
    krig_binary: Path
    miner_service: str


def is_windows(platform_name: str | None = None) -> bool:
    plat = sys.platform if platform_name is None else platform_name
    return plat.startswith("win")


def resolve_nvidia_smi() -> str:
    """Return executable path for nvidia-smi on Linux or Windows (handles SYSTEM PATH edge cases)."""
    if not is_windows():
        return "nvidia-smi"
    found = shutil.which("nvidia-smi")
    if found:
        return found
    for candidate in (
        Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "nvidia-smi.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        / "NVIDIA Corporation"
        / "NVSMI"
        / "nvidia-smi.exe",
    ):
        if candidate.is_file():
            return str(candidate)
    return "nvidia-smi"


def default_paths_for_platform(platform_name: str | None = None) -> PlatformDefaults:
    if is_windows(platform_name):
        base = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "gpu-miner"
        return PlatformDefaults(
            config_file=base / "config" / "config.toml",
            secrets_file=base / "config" / "secrets.env",
            miner_env_file=base / "config" / "miner.env",
            state_file=base / "state" / "state.json",
            miner_log_file=base / "logs" / "miner.log",
            rigel_binary=base / "bin" / "rigel" / "rigel.exe",
            krig_binary=base / "bin" / "krig" / "krig-miner.exe",
            miner_service="gpu-miner",
        )
    return PlatformDefaults(
        config_file=Path("/etc/gpu-miner/config.toml"),
        secrets_file=Path("/etc/gpu-miner/secrets.env"),
        miner_env_file=Path("/etc/gpu-miner/miner.env"),
        state_file=Path("/var/lib/gpu-miner/state.json"),
        miner_log_file=Path("/var/log/gpu-miner/miner.log"),
        rigel_binary=Path("/opt/gpu-miner/rigel/rigel"),
        krig_binary=Path("/opt/gpu-miner/krig/krig-miner"),
        miner_service="gpu-miner.service",
    )


@contextmanager
def exclusive_file_lock(lock_file: Path) -> Iterator[None]:
    """Acquire a cross-process exclusive file lock using fcntl (POSIX) or msvcrt (Windows)."""
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    if is_windows():
        import msvcrt  # type: ignore[import-not-found]

        with lock_file.open("a+b") as fp:
            fp.seek(0)
            if fp.tell() == 0 and lock_file.stat().st_size == 0:
                fp.write(b"0")
                fp.flush()
            fp.seek(0)
            msvcrt.locking(fp.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        with lock_file.open("a+", encoding="utf-8") as fp:
            fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fp.fileno(), fcntl.LOCK_UN)


def atomic_write_private(path: Path, content: str) -> None:
    """Atomically write UTF-8 text with 0600 mode on POSIX (ACLs managed via icacls on Windows)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        if is_windows():
            tmp.write_text(content, encoding="utf-8")
            for attempt in range(5):
                try:
                    os.replace(tmp, path)
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.05)
        else:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                fp.write(content)
            os.replace(tmp, path)
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise
