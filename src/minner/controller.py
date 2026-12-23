"""Host OS adapters for Linux (systemd) and Windows (direct child process + Task Scheduler)."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import subprocess
import threading
from typing import Iterator

from minner.config import AppConfig
from minner.nvml_oc import apply_nvml_clock_offsets
from minner.platform_paths import (
    atomic_write_private,
    exclusive_file_lock,
    is_windows,
    resolve_nvidia_smi,
)
from minner.policy import MinerMode, WatchdogState


LOGGER = logging.getLogger("minner.controller")
CommandRunner = Callable[[list[str], int], tuple[int, str, str]]
NvmlApplier = Callable[[int, int], tuple[bool, str]]
MAX_LOG_BYTES = 10 * 1024 * 1024  # 10 MiB log rotation on Windows


def default_command_runner(cmd: list[str], timeout: int = 10) -> tuple[int, str, str]:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if is_windows() else 0
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            creationflags=creationflags,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except (subprocess.TimeoutExpired, OSError) as exc:
        return (124, "", str(exc))


class HostController:
    """Linux systemd host controller (default on POSIX)."""

    def __init__(
        self,
        miner_service: str,
        state_file: Path,
        runner: CommandRunner | None = None,
        log_file: Path | None = None,
        nvml_applier: NvmlApplier | None = None,
    ) -> None:
        self.miner_service = miner_service
        self.state_file = state_file
        self.log_file = log_file
        self._lock_file = state_file.with_suffix(state_file.suffix + ".lock")
        self._thread_lock = threading.Lock()
        self._runner = runner or default_command_runner
        self._nvml_applier: NvmlApplier | None = nvml_applier
        self._use_real_nvml = nvml_applier is None and runner is None

    def _apply_oc_offsets(self, core_offset_mhz: int, mem_offset_mhz: int) -> bool:
        if self._nvml_applier is not None:
            ok, msg = self._nvml_applier(core_offset_mhz, mem_offset_mhz)
        elif self._use_real_nvml:
            ok, msg = apply_nvml_clock_offsets(core_offset_mhz, mem_offset_mhz)
        else:
            return True
        if not ok:
            if core_offset_mhz != 0 or mem_offset_mhz != 0:
                LOGGER.warning(
                    "NVML OC offset (%+d/%+d MHz) failed: %s",
                    core_offset_mhz,
                    mem_offset_mhz,
                    msg,
                )
            else:
                LOGGER.debug("NVML OC reset skipped/failed: %s", msg)
        return ok

    def _run(
        self,
        cmd: list[str],
        timeout: int = 10,
        log_failure: bool = True,
    ) -> tuple[int, str, str]:
        rc, out, err = self._runner(cmd, timeout)
        if rc != 0 and log_failure:
            LOGGER.warning("Command failed (rc=%d): %s -> %s", rc, " ".join(cmd), err.strip())
        return rc, out, err

    @contextmanager
    def state_lock(self) -> Iterator[None]:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        with self._thread_lock:
            with exclusive_file_lock(self._lock_file):
                yield

    def load_state(self) -> WatchdogState:
        if not self.state_file.exists():
            return WatchdogState(mode=MinerMode.PAUSED_MANUAL, last_reason="Initial safe paused state")
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("State root must be a JSON object")
            return WatchdogState.from_dict(raw)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            LOGGER.warning("Corrupt state file %s (%s); falling back to PAUSED_MANUAL", self.state_file, exc)
            return WatchdogState(
                mode=MinerMode.PAUSED_MANUAL,
                last_reason=f"State file unreadable ({exc}); paused safely",
            )

    def save_state(self, state: WatchdogState) -> None:
        atomic_write_private(self.state_file, json.dumps(state.to_dict(), indent=2) + "\n")

    def apply_mining_tuning(
        self,
        power_limit_w: int,
        min_clock_mhz: int,
        lock_clock_mhz: int,
        lock_mem_clock_mhz: int | None = None,
        core_offset_mhz: int = 0,
        mem_offset_mhz: int = 0,
    ) -> bool:
        self._run(["nvidia-modprobe", "-u", "-c=0"], log_failure=False)
        rc1, _, _ = self._run(["nvidia-smi", "-pm", "1"])
        rc2, _, _ = self._run(["nvidia-smi", "-pl", str(power_limit_w)])
        rc3, _, _ = self._run(["nvidia-smi", "-lgc", f"{min_clock_mhz},{lock_clock_mhz}"])
        if lock_mem_clock_mhz is not None and lock_mem_clock_mhz > 0:
            self._run(["nvidia-smi", "-lmc", f"{lock_mem_clock_mhz},{lock_mem_clock_mhz}"])
            eff_mem_offset = 0
        else:
            self._run(["nvidia-smi", "-rmc"], log_failure=False)
            eff_mem_offset = mem_offset_mhz
        self._apply_oc_offsets(core_offset_mhz, eff_mem_offset)
        return rc1 == 0 and rc2 == 0 and rc3 == 0

    def reset_gpu_clocks(self, default_power_limit_w: int = 180) -> None:
        smi = resolve_nvidia_smi()
        self._apply_oc_offsets(0, 0)
        self._run([smi, "-rgc"])
        self._run([smi, "-rmc"], log_failure=False)
        self._run([smi, "-pl", str(default_power_limit_w)])

    def is_miner_running(self) -> bool:
        rc, _, _ = self._run(
            ["systemctl", "is-active", "--quiet", self.miner_service],
            log_failure=False,
        )
        return rc == 0

    def get_miner_pid(self) -> int | None:
        rc, out, _ = self._run(
            ["systemctl", "show", "-p", "MainPID", "--value", self.miner_service],
            log_failure=False,
        )
        if rc != 0:
            return None
        try:
            pid = int(out.strip())
            return pid if pid > 0 else None
        except ValueError:
            return None

    def get_miner_cgroup_pids(self) -> set[int]:
        pids: set[int] = set()
        rc, out, _ = self._run(
            ["systemctl", "show", "-p", "ControlGroup", "--value", self.miner_service],
            log_failure=False,
        )
        cg = out.strip() if rc == 0 else ""
        if cg:
            procs_file = Path("/sys/fs/cgroup") / cg.lstrip("/") / "cgroup.procs"
            try:
                if procs_file.is_file():
                    for line in procs_file.read_text(encoding="utf-8").splitlines():
                        line = line.strip()
                        if line.isdigit():
                            pids.add(int(line))
            except OSError:
                pass
        main_pid = self.get_miner_pid()
        if main_pid is not None:
            pids.add(main_pid)
        return pids

    def get_miner_invocation_id(self) -> str | None:
        rc, out, _ = self._run(
            ["systemctl", "show", "-p", "InvocationID", "--value", self.miner_service],
            log_failure=False,
        )
        val = out.strip() if rc == 0 else ""
        return val or None

    def start_miner(
        self,
        binary_path: Path | None = None,
        args: list[str] | None = None,
    ) -> bool:
        del binary_path, args  # systemd reads EnvironmentFile=/etc/gpu-miner/miner.env
        rc, _, _ = self._run(["systemctl", "start", self.miner_service], timeout=20)
        return rc == 0

    def stop_miner(self) -> bool:
        rc, _, _ = self._run(["systemctl", "stop", self.miner_service], timeout=20)
        return rc == 0


class WindowsHostController(HostController):
    """Windows native process controller (no systemd/journalctl/nvidia-modprobe)."""

    def __init__(
        self,
        miner_service: str,
        state_file: Path,
        log_file: Path,
        runner: CommandRunner | None = None,
        nvml_applier: NvmlApplier | None = None,
    ) -> None:
        super().__init__(
            miner_service=miner_service,
            state_file=state_file,
            runner=runner,
            log_file=log_file,
            nvml_applier=nvml_applier,
        )
        self._pid_file = state_file.parent / "miner.pid"

    def apply_mining_tuning(
        self,
        power_limit_w: int,
        min_clock_mhz: int,
        lock_clock_mhz: int,
        lock_mem_clock_mhz: int | None = None,
        core_offset_mhz: int = 0,
        mem_offset_mhz: int = 0,
    ) -> bool:
        smi = resolve_nvidia_smi()
        rc1, _, _ = self._run([smi, "-pl", str(power_limit_w)])
        rc2, _, _ = self._run([smi, "-lgc", f"{min_clock_mhz},{lock_clock_mhz}"])
        if lock_mem_clock_mhz is not None and lock_mem_clock_mhz > 0:
            self._run([smi, "-lmc", f"{lock_mem_clock_mhz},{lock_mem_clock_mhz}"])
            eff_mem_offset = 0
        else:
            self._run([smi, "-rmc"], log_failure=False)
            eff_mem_offset = mem_offset_mhz
        self._apply_oc_offsets(core_offset_mhz, eff_mem_offset)
        return rc1 == 0 and rc2 == 0

    def _read_pid_file(self) -> int | None:
        if not self._pid_file.is_file():
            return None
        try:
            pid = int(self._pid_file.read_text(encoding="utf-8").strip())
            return pid if pid > 0 else None
        except (OSError, ValueError):
            return None

    def _pid_is_alive(self, pid: int) -> bool:
        rc, out, _ = self._run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            timeout=5,
            log_failure=False,
        )
        if rc != 0:
            return False
        for line in out.splitlines():
            low = line.strip().lower()
            if f'"{pid}"' in low and ("krig-miner.exe" in low or "rigel.exe" in low):
                return True
        return False

    def get_miner_pid(self) -> int | None:
        pid = self._read_pid_file()
        if pid is None:
            return None
        if self._pid_is_alive(pid):
            return pid
        return None

    def is_miner_running(self) -> bool:
        return self.get_miner_pid() is not None

    def get_miner_cgroup_pids(self) -> set[int]:
        pid = self.get_miner_pid()
        return {pid} if pid is not None else set()

    def get_miner_invocation_id(self) -> str | None:
        return None

    def _rotate_log_if_needed(self) -> None:
        if self.log_file is None:
            return
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            if self.log_file.exists() and self.log_file.stat().st_size > MAX_LOG_BYTES:
                backup = self.log_file.with_suffix(".log.1")
                if backup.exists():
                    backup.unlink(missing_ok=True)
                os.replace(self.log_file, backup)
        except OSError:
            pass

    def start_miner(
        self,
        binary_path: Path | None = None,
        args: list[str] | None = None,
    ) -> bool:
        if binary_path is None or args is None:
            LOGGER.warning("WindowsHostController.start_miner requires binary_path and args")
            return False
        if not binary_path.is_file():
            LOGGER.warning("Miner executable not found: %s", binary_path)
            return False

        self.stop_miner()
        self._rotate_log_if_needed()
        assert self.log_file is not None
        self.log_file.parent.mkdir(parents=True, exist_ok=True)

        creationflags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
        )
        try:
            log_fp = self.log_file.open("a", encoding="utf-8", errors="replace")
            try:
                proc = subprocess.Popen(
                    [str(binary_path), *args],
                    stdout=log_fp,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    cwd=str(binary_path.parent),
                    creationflags=creationflags,
                )
            finally:
                log_fp.close()
        except OSError as exc:
            LOGGER.warning("Failed to launch Windows miner %s: %s", binary_path, exc)
            return False

        atomic_write_private(self._pid_file, f"{proc.pid}\n")
        return True

    def stop_miner(self) -> bool:
        pid = self._read_pid_file()
        ok = True
        if pid is not None and self._pid_is_alive(pid):
            rc, _, _ = self._run(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=15)
            ok = rc == 0
        try:
            self._pid_file.unlink(missing_ok=True)
        except OSError:
            pass
        return ok


def create_controller(
    cfg: AppConfig,
    platform_name: str | None = None,
    runner: CommandRunner | None = None,
) -> HostController:
    """Instantiate the appropriate OS controller for Linux or Windows."""
    if is_windows(platform_name):
        return WindowsHostController(
            miner_service=cfg.miner_service,
            state_file=cfg.state_file,
            log_file=cfg.miner_log_file,
            runner=runner,
        )
    return HostController(
        miner_service=cfg.miner_service,
        state_file=cfg.state_file,
        runner=runner,
    )
