"""Zero-dependency ctypes NVML driver interface for NVIDIA Core/Memory clock offsets (Linux & Windows)."""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

from minner.platform_paths import is_windows
from minner.telemetry import GpuHardwareInfo

if TYPE_CHECKING:
    from minner.config import AppConfig


LOGGER = logging.getLogger("minner.nvml_oc")

# Master feature switch: temporarily disabled; flip to True to re-enable NVML OC UI & execution
OC_FEATURE_ENABLED = False

SAFE_CORE_OFFSET_MIN_MHZ = -300
SAFE_CORE_OFFSET_MAX_MHZ = 350
SAFE_MEM_OFFSET_MIN_MHZ = -500
SAFE_MEM_OFFSET_MAX_MHZ = 2000

NVML_SUCCESS = 0
NVML_CLOCK_GRAPHICS = 0
NVML_CLOCK_MEM = 2
ACTIVE_PSTATES = (0, 1, 2)


class _NvmlClockOffsetV1(ctypes.Structure):
    _fields_ = [
        ("version", ctypes.c_uint),
        ("type", ctypes.c_uint),
        ("pstate", ctypes.c_uint),
        ("clockOffsetMHz", ctypes.c_int),
        ("minClockOffsetMHz", ctypes.c_int),
        ("maxClockOffsetMHz", ctypes.c_int),
    ]


NVML_CLOCK_OFFSET_V1 = ctypes.sizeof(_NvmlClockOffsetV1) | (1 << 24)


@dataclass(frozen=True)
class OcPreset:
    key: str
    icon: str
    label: str
    core_offset_mhz: int
    mem_offset_mhz: int


@dataclass(frozen=True)
class NvmlClockOffsets:
    core_offset_mhz: int
    mem_offset_mhz: int
    core_min_mhz: int
    core_max_mhz: int
    mem_min_mhz: int
    mem_max_mhz: int


RTX5060TI_OC_PRESETS: tuple[OcPreset, ...] = (
    OcPreset("mild", "🟢", "OC Nhẹ (+150 / +500)", 150, 500),
    OcPreset("balanced", "⭐", "OC Vừa (+200 / +1000)", 200, 1000),
    OcPreset("high", "🔥", "OC Cao (+225 / +1500)", 225, 1500),
)

RTX3060_OC_PRESETS: tuple[OcPreset, ...] = (
    OcPreset("mild", "🟢", "OC Nhẹ (+100 / +300)", 100, 300),
    OcPreset("balanced", "⭐", "OC Vừa (+130 / +600)", 130, 600),
    OcPreset("high", "🔥", "OC Cao (+150 / +900)", 150, 900),
)

GENERIC_OC_PRESETS: tuple[OcPreset, ...] = (
    OcPreset("mild", "🟢", "OC Nhẹ (+100 / +300)", 100, 300),
    OcPreset("balanced", "⭐", "OC Vừa (+140 / +600)", 140, 600),
    OcPreset("high", "🔥", "OC Cao (+175 / +1000)", 175, 1000),
)


def get_oc_presets_for_gpu(hw: GpuHardwareInfo | None = None) -> tuple[OcPreset, ...]:
    """Return 3 calibrated safe Core/Memory OC presets matching the detected NVIDIA GPU."""
    if hw is None:
        return RTX5060TI_OC_PRESETS
    lower = hw.name.lower()
    if "5060 ti" in lower or "5070" in lower or "5080" in lower or "5090" in lower:
        return RTX5060TI_OC_PRESETS
    if "3060" in lower and "3060 ti" not in lower:
        return RTX3060_OC_PRESETS
    return GENERIC_OC_PRESETS


def validate_oc_offsets(core_offset_mhz: int, mem_offset_mhz: int) -> list[str]:
    """Validate requested Core/Mem OC offsets against RigGuard hard safety bounds."""
    errors: list[str] = []
    if not (SAFE_CORE_OFFSET_MIN_MHZ <= core_offset_mhz <= SAFE_CORE_OFFSET_MAX_MHZ):
        errors.append(
            f"gpu.core_clock_offset_mhz={core_offset_mhz} outside safe range "
            f"[{SAFE_CORE_OFFSET_MIN_MHZ}, {SAFE_CORE_OFFSET_MAX_MHZ}] MHz"
        )
    if not (SAFE_MEM_OFFSET_MIN_MHZ <= mem_offset_mhz <= SAFE_MEM_OFFSET_MAX_MHZ):
        errors.append(
            f"gpu.mem_clock_offset_mhz={mem_offset_mhz} outside safe range "
            f"[{SAFE_MEM_OFFSET_MIN_MHZ}, {SAFE_MEM_OFFSET_MAX_MHZ}] MHz"
        )
    return errors


def is_oc_feature_enabled() -> bool:
    """Return True only when the NVML OC feature switch is enabled."""
    return bool(OC_FEATURE_ENABLED)


def resolve_target_oc_offsets(
    cfg: AppConfig,
    *,
    thermal_step_offset: int = 0,
    lock_mem_clock_mhz: int | None = None,
) -> tuple[int, int]:
    """Resolve effective (core_offset_mhz, mem_offset_mhz) honoring master switch, thermal safety, and VRAM locks."""
    if not is_oc_feature_enabled() or not cfg.gpu.oc_offset_enabled or thermal_step_offset < 0:
        return (0, 0)
    core_off = cfg.gpu.core_clock_offset_mhz
    mem_off = 0 if (lock_mem_clock_mhz is not None and lock_mem_clock_mhz > 0) else cfg.gpu.mem_clock_offset_mhz
    return (core_off, mem_off)


def _load_nvml_library() -> ctypes.CDLL | None:
    candidates: list[str]
    if is_windows():
        program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
        sys_root = os.environ.get("SystemRoot", r"C:\Windows")
        candidates = [
            "nvml.dll",
            str(Path(sys_root) / "System32" / "nvml.dll"),
            str(Path(program_files) / "NVIDIA Corporation" / "NVSMI" / "nvml.dll"),
        ]
    else:
        candidates = [
            "libnvidia-ml.so.1",
            "libnvidia-ml.so",
            "/usr/lib/x86_64-linux-gnu/libnvidia-ml.so.1",
        ]
    for path in candidates:
        try:
            return ctypes.CDLL(path)
        except OSError:
            continue
    return None


def _nvml_err(lib: ctypes.CDLL, rc: int) -> str:
    if hasattr(lib, "nvmlErrorString"):
        try:
            lib.nvmlErrorString.restype = ctypes.c_char_p
            lib.nvmlErrorString.argtypes = [ctypes.c_int]
            raw = lib.nvmlErrorString(rc)
            if raw:
                return raw.decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    return f"NVML error {rc}"


def read_nvml_clock_offsets(gpu_index: int = 0) -> NvmlClockOffsets | None:
    """Best-effort read of current Core/Mem clock offsets and driver min/max limits via NVML."""
    lib = _load_nvml_library()
    if lib is None or not hasattr(lib, "nvmlInit_v2"):
        return None
    if lib.nvmlInit_v2() != NVML_SUCCESS:
        return None
    try:
        handle = ctypes.c_void_p()
        if lib.nvmlDeviceGetHandleByIndex_v2(gpu_index, ctypes.byref(handle)) != NVML_SUCCESS:
            return None

        if hasattr(lib, "nvmlDeviceGetClockOffsets"):
            for pstate in (1, 0, 2):
                g_info = _NvmlClockOffsetV1(
                    version=NVML_CLOCK_OFFSET_V1, type=NVML_CLOCK_GRAPHICS, pstate=pstate
                )
                m_info = _NvmlClockOffsetV1(
                    version=NVML_CLOCK_OFFSET_V1, type=NVML_CLOCK_MEM, pstate=pstate
                )
                rc_g = lib.nvmlDeviceGetClockOffsets(handle, ctypes.byref(g_info))
                rc_m = lib.nvmlDeviceGetClockOffsets(handle, ctypes.byref(m_info))
                if rc_g == NVML_SUCCESS and rc_m == NVML_SUCCESS:
                    return NvmlClockOffsets(
                        core_offset_mhz=g_info.clockOffsetMHz,
                        mem_offset_mhz=m_info.clockOffsetMHz,
                        core_min_mhz=g_info.minClockOffsetMHz,
                        core_max_mhz=g_info.maxClockOffsetMHz,
                        mem_min_mhz=m_info.minClockOffsetMHz,
                        mem_max_mhz=m_info.maxClockOffsetMHz,
                    )

        if hasattr(lib, "nvmlDeviceGetGpcClkVfOffset") and hasattr(lib, "nvmlDeviceGetMemClkVfOffset"):
            g_val, m_val = ctypes.c_int(), ctypes.c_int()
            if (
                lib.nvmlDeviceGetGpcClkVfOffset(handle, ctypes.byref(g_val)) == NVML_SUCCESS
                and lib.nvmlDeviceGetMemClkVfOffset(handle, ctypes.byref(m_val)) == NVML_SUCCESS
            ):
                return NvmlClockOffsets(
                    core_offset_mhz=g_val.value,
                    mem_offset_mhz=m_val.value,
                    core_min_mhz=SAFE_CORE_OFFSET_MIN_MHZ,
                    core_max_mhz=SAFE_CORE_OFFSET_MAX_MHZ,
                    mem_min_mhz=SAFE_MEM_OFFSET_MIN_MHZ,
                    mem_max_mhz=SAFE_MEM_OFFSET_MAX_MHZ,
                )
        return None
    finally:
        if hasattr(lib, "nvmlShutdown"):
            lib.nvmlShutdown()


def apply_nvml_clock_offsets(
    core_offset_mhz: int,
    mem_offset_mhz: int,
    gpu_index: int = 0,
) -> tuple[bool, str]:
    """Apply NVIDIA Core/Mem clock offsets via NVML across active P-states (P0/P1/P2) with VF fallback."""
    errs = validate_oc_offsets(core_offset_mhz, mem_offset_mhz)
    if errs:
        return False, "; ".join(errs)

    lib = _load_nvml_library()
    if lib is None or not hasattr(lib, "nvmlInit_v2"):
        return False, "NVML library not found"
    rc_init = lib.nvmlInit_v2()
    if rc_init != NVML_SUCCESS:
        return False, f"nvmlInit failed: {_nvml_err(lib, rc_init)}"

    try:
        handle = ctypes.c_void_p()
        rc_h = lib.nvmlDeviceGetHandleByIndex_v2(gpu_index, ctypes.byref(handle))
        if rc_h != NVML_SUCCESS:
            return False, f"nvmlDeviceGetHandleByIndex failed: {_nvml_err(lib, rc_h)}"

        # Modern API (Driver 555+, Blackwell/Ada/Ampere): set across active compute P-states P0, P1, P2
        if hasattr(lib, "nvmlDeviceSetClockOffsets") and hasattr(lib, "nvmlDeviceGetClockOffsets"):
            applied_any = False
            last_err = ""
            for pstate in ACTIVE_PSTATES:
                g_probe = _NvmlClockOffsetV1(
                    version=NVML_CLOCK_OFFSET_V1, type=NVML_CLOCK_GRAPHICS, pstate=pstate
                )
                m_probe = _NvmlClockOffsetV1(
                    version=NVML_CLOCK_OFFSET_V1, type=NVML_CLOCK_MEM, pstate=pstate
                )
                rc_gp = lib.nvmlDeviceGetClockOffsets(handle, ctypes.byref(g_probe))
                rc_mp = lib.nvmlDeviceGetClockOffsets(handle, ctypes.byref(m_probe))
                if rc_gp != NVML_SUCCESS or rc_mp != NVML_SUCCESS:
                    continue
                g_clamped = max(g_probe.minClockOffsetMHz, min(g_probe.maxClockOffsetMHz, core_offset_mhz))
                m_clamped = max(m_probe.minClockOffsetMHz, min(m_probe.maxClockOffsetMHz, mem_offset_mhz))
                g_req = _NvmlClockOffsetV1(
                    version=NVML_CLOCK_OFFSET_V1,
                    type=NVML_CLOCK_GRAPHICS,
                    pstate=pstate,
                    clockOffsetMHz=g_clamped,
                )
                m_req = _NvmlClockOffsetV1(
                    version=NVML_CLOCK_OFFSET_V1,
                    type=NVML_CLOCK_MEM,
                    pstate=pstate,
                    clockOffsetMHz=m_clamped,
                )
                rc_gs = lib.nvmlDeviceSetClockOffsets(handle, ctypes.byref(g_req))
                rc_ms = lib.nvmlDeviceSetClockOffsets(handle, ctypes.byref(m_req))
                if rc_gs == NVML_SUCCESS and rc_ms == NVML_SUCCESS:
                    applied_any = True
                else:
                    last_err = (
                        f"P{pstate} core={_nvml_err(lib, rc_gs)}, mem={_nvml_err(lib, rc_ms)}"
                    )
            if applied_any:
                return True, f"NVML ClockOffsets applied (Core {core_offset_mhz:+d} MHz, Mem {mem_offset_mhz:+d} MHz)"
            if last_err:
                LOGGER.debug("nvmlDeviceSetClockOffsets failed (%s); trying VF offset fallback", last_err)

        # Fallback API for older drivers (R535–R550)
        if hasattr(lib, "nvmlDeviceSetGpcClkVfOffset") and hasattr(lib, "nvmlDeviceSetMemClkVfOffset"):
            rc_g = lib.nvmlDeviceSetGpcClkVfOffset(handle, ctypes.c_int(core_offset_mhz))
            rc_m = lib.nvmlDeviceSetMemClkVfOffset(handle, ctypes.c_int(mem_offset_mhz))
            if rc_g == NVML_SUCCESS and rc_m == NVML_SUCCESS:
                return True, f"NVML VFOffset applied (Core {core_offset_mhz:+d} MHz, Mem {mem_offset_mhz:+d} MHz)"
            return False, f"NVML VFOffset failed: core={_nvml_err(lib, rc_g)}, mem={_nvml_err(lib, rc_m)}"

        return False, "NVML clock offset API unavailable on this driver"
    finally:
        if hasattr(lib, "nvmlShutdown"):
            lib.nvmlShutdown()


def reset_nvml_clock_offsets(gpu_index: int = 0) -> bool:
    """Reset NVML Core & Memory clock offsets back to 0 MHz."""
    ok, _ = apply_nvml_clock_offsets(0, 0, gpu_index=gpu_index)
    return ok
