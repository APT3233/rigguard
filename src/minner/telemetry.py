"""Read-only hardware and miner telemetry collectors (Linux + Windows)."""

from __future__ import annotations

from dataclasses import dataclass
import ctypes
from pathlib import Path
import re
import subprocess
import sys

from minner.platform_paths import is_windows, resolve_nvidia_smi


HASHRATE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([kMGTP]?H/s)", re.IGNORECASE)


class TelemetryError(RuntimeError):
    """Raised when required hardware telemetry cannot be read."""


@dataclass(frozen=True)
class NvmeTemps:
    composite_c: float
    sensor1_c: float | None
    hwmon_path: str


@dataclass(frozen=True)
class GpuHardwareInfo:
    name: str
    min_power_limit_w: int
    default_power_limit_w: int
    max_power_limit_w: int
    max_graphics_mhz: int
    total_vram_mib: int


@dataclass(frozen=True)
class GpuMetrics:
    temp_c: float
    power_w: float
    graphics_mhz: int
    total_vram_mib: int
    total_vram_capacity_mib: int
    miner_vram_mib: int
    external_vram_mib: int


def parse_proc_uptime(text: str) -> float | None:
    """Parse first uptime-seconds field from Linux /proc/uptime."""
    parts = text.strip().split()
    if not parts:
        return None
    try:
        val = float(parts[0])
        return val if val >= 0.0 else None
    except ValueError:
        return None


def read_system_uptime_seconds(proc_uptime_path: Path = Path("/proc/uptime")) -> float | None:
    """Return host uptime in seconds on Linux (/proc/uptime) or Windows (GetTickCount64)."""
    if is_windows() and proc_uptime_path == Path("/proc/uptime"):
        try:
            windll = getattr(ctypes, "windll", None)
            if windll is None:
                return None
            get_tick = windll.kernel32.GetTickCount64
            get_tick.restype = ctypes.c_uint64
            return float(get_tick()) / 1000.0
        except Exception:  # noqa: BLE001
            return None
    try:
        return parse_proc_uptime(proc_uptime_path.read_text(encoding="utf-8"))
    except OSError:
        return None


def parse_windows_nvme_temp_output(stdout: str) -> NvmeTemps:
    """Parse Celsius disk temperatures from PowerShell Get-StorageReliabilityCounter output."""
    temps: list[float] = []
    for raw_line in stdout.splitlines():
        token = raw_line.strip()
        if not token:
            continue
        try:
            val = float(token)
        except ValueError:
            continue
        if 1.0 <= val <= 120.0:
            temps.append(val)
    if not temps:
        raise TelemetryError("No valid NVMe/Disk SMART temperature returned by Windows storage counter")
    return NvmeTemps(
        composite_c=max(temps),
        sensor1_c=None,
        hwmon_path="windows-storage-counter",
    )


def _read_windows_nvme_temps() -> NvmeTemps:
    ps_cmd = (
        "Get-PhysicalDisk | Get-StorageReliabilityCounter | "
        "Where-Object { $_.Temperature -gt 0 } | Select-Object -ExpandProperty Temperature"
    )
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=8,
            check=True,
            creationflags=creationflags,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise TelemetryError(f"Windows disk temperature query failed: {exc}") from exc
    return parse_windows_nvme_temp_output(proc.stdout)


def read_nvme_temps(
    hwmon_root: Path = Path("/sys/class/hwmon"),
    *,
    enabled: bool = True,
) -> NvmeTemps:
    """Read NVMe temperatures from Linux hwmon or Windows StorageReliabilityCounter."""
    if not enabled:
        return NvmeTemps(composite_c=0.0, sensor1_c=None, hwmon_path="disabled")

    if is_windows() and hwmon_root == Path("/sys/class/hwmon"):
        return _read_windows_nvme_temps()

    if not hwmon_root.exists():
        raise TelemetryError(f"hwmon root does not exist: {hwmon_root}")

    try:
        entries = sorted(hwmon_root.glob("hwmon*"))
    except OSError as exc:
        raise TelemetryError(f"Failed listing hwmon root {hwmon_root}: {exc}") from exc

    for entry in entries:
        name_file = entry / "name"
        try:
            if not name_file.is_file():
                continue
            if name_file.read_text(encoding="utf-8").strip() != "nvme":
                continue

            labeled: dict[str, float] = {}
            fallback_temp1: float | None = None
            for input_file in sorted(entry.glob("temp*_input")):
                raw_val = input_file.read_text(encoding="utf-8").strip()
                if not raw_val:
                    continue
                temp_c = int(raw_val) / 1000.0
                prefix = input_file.name.removesuffix("_input")
                label_file = entry / f"{prefix}_label"
                label = (
                    label_file.read_text(encoding="utf-8").strip()
                    if label_file.is_file()
                    else prefix
                )
                labeled[label.lower()] = temp_c
                if prefix == "temp1":
                    fallback_temp1 = temp_c
        except (OSError, ValueError) as exc:
            raise TelemetryError(f"Failed reading NVMe hwmon at {entry}: {exc}") from exc

        composite = labeled.get("composite", fallback_temp1)
        if composite is None:
            raise TelemetryError(f"NVMe hwmon at {entry} has no readable Composite temperature")
        sensor1 = labeled.get("sensor 1")
        return NvmeTemps(composite_c=composite, sensor1_c=sensor1, hwmon_path=str(entry))

    raise TelemetryError(f"No hwmon device with name 'nvme' found under {hwmon_root}")


def parse_gpu_hardware_csv(line: str) -> GpuHardwareInfo:
    """Parse nvidia-smi --query-gpu=name,power.min_limit,power.default_limit,power.max_limit,clocks.max.graphics,memory.total."""
    parts = [p.strip() for p in line.strip().split(",")]
    if len(parts) < 6:
        raise TelemetryError(f"Unexpected nvidia-smi hardware info output: {line!r}")
    try:
        name = parts[0]
        min_pl = int(round(float(parts[1])))
        def_pl = int(round(float(parts[2])))
        max_pl = int(round(float(parts[3])))
        max_clk = int(round(float(parts[4])))
        vram_mib = int(round(float(parts[5])))
    except ValueError as exc:
        raise TelemetryError(f"Non-numeric hardware info value in {line!r}") from exc
    return GpuHardwareInfo(
        name=name,
        min_power_limit_w=min_pl,
        default_power_limit_w=def_pl,
        max_power_limit_w=max_pl,
        max_graphics_mhz=max_clk,
        total_vram_mib=vram_mib,
    )


def read_gpu_hardware_info() -> GpuHardwareInfo | None:
    """Best-effort detection of GPU model, VBIOS power limits, and max clock via nvidia-smi."""
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if is_windows() else 0
    try:
        proc = subprocess.run(
            [
                resolve_nvidia_smi(),
                "--query-gpu=name,power.min_limit,power.default_limit,power.max_limit,clocks.max.graphics,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
            creationflags=creationflags,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    first_line = next((ln for ln in proc.stdout.splitlines() if ln.strip()), "")
    if not first_line:
        return None
    try:
        return parse_gpu_hardware_csv(first_line)
    except TelemetryError:
        return None


def parse_gpu_query_csv(line: str) -> tuple[float, float, int, int, int]:
    """Parse one CSV line from nvidia-smi --query-gpu=... --format=csv,noheader,nounits."""
    parts = [p.strip() for p in line.strip().split(",")]
    if len(parts) < 5:
        raise TelemetryError(f"Unexpected nvidia-smi GPU query output: {line!r}")
    try:
        temp_c = float(parts[0])
        power_w = float(parts[1])
        graphics_mhz = int(float(parts[2]))
        vram_used_mib = int(float(parts[3]))
        vram_total_mib = int(float(parts[4]))
    except ValueError as exc:
        raise TelemetryError(f"Non-numeric nvidia-smi value in {line!r}") from exc
    return temp_c, power_w, graphics_mhz, vram_used_mib, vram_total_mib


def parse_compute_apps_csv(
    text: str,
    required_pids: set[int] | None = None,
) -> list[tuple[int, int]]:
    """Parse CSV output from nvidia-smi --query-compute-apps=pid,used_memory."""
    apps: list[tuple[int, int]] = []
    req = required_pids or set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        try:
            used_mib = int(float(parts[1]))
        except ValueError as exc:
            if pid in req:
                raise TelemetryError(
                    f"Non-numeric VRAM reading for miner PID {pid}: {parts[1]!r}"
                ) from exc
            continue
        apps.append((pid, used_mib))
    return apps


def compute_external_vram_mib(
    total_vram_mib: int,
    compute_apps: list[tuple[int, int]],
    miner_pid: int | None = None,
    miner_pids: set[int] | None = None,
) -> tuple[int, int]:
    """Return (miner_vram_mib, external_vram_mib) excluding all miner PIDs."""
    pids: set[int] = set(miner_pids) if miner_pids else set()
    if miner_pid is not None and miner_pid > 0:
        pids.add(miner_pid)
    miner_vram = sum(used for pid, used in compute_apps if pid in pids) if pids else 0
    external_vram = max(0, total_vram_mib - miner_vram)
    return miner_vram, external_vram


def read_gpu_metrics(
    miner_pid: int | None = None,
    miner_pids: set[int] | None = None,
) -> GpuMetrics:
    """Query live GPU metrics from nvidia-smi (Linux & Windows)."""
    pids: set[int] = set(miner_pids) if miner_pids else set()
    if miner_pid is not None and miner_pid > 0:
        pids.add(miner_pid)

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if is_windows() else 0
    try:
        smi = resolve_nvidia_smi()
        gpu_proc = subprocess.run(
            [
                smi,
                "--query-gpu=temperature.gpu,power.draw,clocks.current.graphics,memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
            creationflags=creationflags,
        )
        apps_proc = subprocess.run(
            [
                smi,
                "--query-compute-apps=pid,used_memory",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
            creationflags=creationflags,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise TelemetryError(f"nvidia-smi execution failed: {exc}") from exc

    first_line = next((ln for ln in gpu_proc.stdout.splitlines() if ln.strip()), "")
    temp_c, power_w, graphics_mhz, total_vram, cap_vram = parse_gpu_query_csv(first_line)
    apps = parse_compute_apps_csv(apps_proc.stdout, required_pids=pids)
    miner_vram, external_vram = compute_external_vram_mib(
        total_vram, apps, miner_pids=pids
    )
    return GpuMetrics(
        temp_c=temp_c,
        power_w=power_w,
        graphics_mhz=graphics_mhz,
        total_vram_mib=total_vram,
        total_vram_capacity_mib=cap_vram,
        miner_vram_mib=miner_vram,
        external_vram_mib=external_vram,
    )


def parse_rigel_hashrate(journal_lines: list[str]) -> str | None:
    """Extract the most recent hashrate reading from Rigel or KRig log lines."""
    for line in reversed(journal_lines):
        match = HASHRATE_RE.search(line)
        if match:
            return f"{match.group(1)} {match.group(2)}"
    return None


def is_nonzero_hashrate(hashrate: str | None) -> bool:
    """Return True only when hashrate string parses to a positive float > 0."""
    if not hashrate:
        return False
    match = HASHRATE_RE.search(hashrate)
    if not match:
        return False
    try:
        return float(match.group(1)) > 0.0
    except ValueError:
        return False


def _read_tail_lines(path: Path, max_lines: int = 40) -> list[str]:
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return text.splitlines()[-max_lines:]


def read_recent_hashrate(
    service_name: str,
    invocation_id: str | None = None,
    lines: int = 40,
    log_file: Path | None = None,
) -> str | None:
    """Read recent miner hashrate from log_file (Windows/file mode) or systemd-journald (Linux)."""
    if log_file is not None or is_windows():
        if log_file is None:
            return None
        return parse_rigel_hashrate(_read_tail_lines(log_file, max_lines=lines))

    cmd = ["journalctl", "-u", service_name, "-n", str(lines), "--no-pager", "-o", "cat"]
    if invocation_id:
        cmd.append(f"_SYSTEMD_INVOCATION_ID={invocation_id}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return parse_rigel_hashrate(proc.stdout.splitlines())
