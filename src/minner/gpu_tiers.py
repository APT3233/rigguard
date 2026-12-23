"""Dynamic GPU power/clock/thermal tiers for RTX 5060 Ti, RTX 3060, and generic NVIDIA GPUs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from minner.telemetry import GpuHardwareInfo

if TYPE_CHECKING:
    from minner.config import AppConfig, PoolProfile


@dataclass(frozen=True)
class GpuPowerTier:
    key: str
    icon: str
    label: str
    clock_mhz: int
    approx_watts: str
    power_limit_w: int
    gpu_stop_c: float
    gpu_resume_c: float
    nvme_sensor1_stop_c: float = 83.0
    nvme_sensor1_resume_c: float = 78.0


RTX5060TI_TIERS: tuple[GpuPowerTier, ...] = (
    GpuPowerTier("quiet", "❄️", "Siêu êm (~68W)", 2000, "~68W", 150, 70.0, 58.0, 83.0, 78.0),
    GpuPowerTier("mild", "🟢", "Dịu (~85W)", 2200, "~85W", 150, 72.0, 60.0, 83.0, 78.0),
    GpuPowerTier("balanced", "⭐", "Chuẩn 100W (~100W)", 2400, "~100W", 150, 73.0, 61.0, 83.0, 78.0),
    GpuPowerTier("strong", "🔥", "Mạnh (~115W)", 2550, "~115W", 150, 75.0, 63.0, 83.0, 78.0),
    GpuPowerTier("high", "🚀", "Cao (~130W)", 2700, "~130W", 160, 78.0, 66.0, 84.0, 79.0),
)

RTX3060_TIERS: tuple[GpuPowerTier, ...] = (
    GpuPowerTier("quiet", "❄️", "Siêu êm (~90W)", 1200, "~90W", 110, 70.0, 58.0, 83.0, 78.0),
    GpuPowerTier("mild", "🟢", "Dịu (~110W)", 1400, "~110W", 125, 72.0, 60.0, 83.0, 78.0),
    GpuPowerTier("balanced", "⭐", "Cân bằng (~125W)", 1550, "~125W", 135, 74.0, 62.0, 83.0, 78.0),
    GpuPowerTier("strong", "🔥", "Mạnh (~140W)", 1700, "~140W", 150, 76.0, 64.0, 83.0, 78.0),
    GpuPowerTier("high", "🚀", "Cao (~160W)", 1850, "~160W", 165, 79.0, 67.0, 84.0, 79.0),
)


def _round_step(val: float, step: int = 50) -> int:
    return max(step, int(round(val / step)) * step)


def _clamp(val: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, val))


def short_gpu_name(hw: GpuHardwareInfo | None) -> str:
    if hw is None or not hw.name:
        return "NVIDIA GPU"
    name = hw.name.replace("NVIDIA GeForce ", "").replace("NVIDIA ", "").strip()
    return name or hw.name


def get_tiers_for_gpu(hw: GpuHardwareInfo | None = None) -> tuple[GpuPowerTier, ...]:
    """Return calibrated 5-level power/clock/thermal tiers matching the detected NVIDIA GPU."""
    if hw is None:
        return RTX5060TI_TIERS

    lower_name = hw.name.lower()
    if "5060 ti" in lower_name:
        return RTX5060TI_TIERS
    if "3060" in lower_name and "3060 ti" not in lower_name:
        # Clamp PLs cleanly to this exact card's VBIOS range just in case of custom OEM BIOS
        return tuple(
            GpuPowerTier(
                key=t.key,
                icon=t.icon,
                label=t.label,
                clock_mhz=min(t.clock_mhz, max(1200, hw.max_graphics_mhz - 100)),
                approx_watts=t.approx_watts,
                power_limit_w=_clamp(t.power_limit_w, hw.min_power_limit_w, hw.max_power_limit_w),
                gpu_stop_c=t.gpu_stop_c,
                gpu_resume_c=t.gpu_resume_c,
                nvme_sensor1_stop_c=t.nvme_sensor1_stop_c,
                nvme_sensor1_resume_c=t.nvme_sensor1_resume_c,
            )
            for t in RTX3060_TIERS
        )

    # Generic auto-calibrated tiers for any other NVIDIA GPU (RTX 3060 Ti, 3070, 4060, 4070, 5070...)
    max_clk = max(1600, hw.max_graphics_mhz)
    min_pl = max(60, hw.min_power_limit_w)
    def_pl = max(min_pl, hw.default_power_limit_w)
    max_pl = max(def_pl, hw.max_power_limit_w)
    pl_span = max(0, def_pl - min_pl)

    specs = [
        ("quiet", "❄️", "Siêu êm", 0.62, 0.10, 70.0, 58.0, 83.0, 78.0),
        ("mild", "🟢", "Dịu", 0.70, 0.35, 72.0, 60.0, 83.0, 78.0),
        ("balanced", "⭐", "Cân bằng", 0.77, 0.55, 74.0, 62.0, 83.0, 78.0),
        ("strong", "🔥", "Mạnh", 0.83, 0.75, 76.0, 64.0, 83.0, 78.0),
        ("high", "🚀", "Cao", 0.89, 0.95, 78.0, 66.0, 84.0, 79.0),
    ]
    tiers: list[GpuPowerTier] = []
    for key, icon, title, clk_frac, pl_frac, stop_c, res_c, nvme_stop_c, nvme_res_c in specs:
        clk = _round_step(max_clk * clk_frac, 50)
        pl = _clamp(_round_step(min_pl + pl_span * pl_frac, 5), min_pl, max_pl)
        tiers.append(
            GpuPowerTier(
                key=key,
                icon=icon,
                label=f"{title} (~{pl}W)",
                clock_mhz=clk,
                approx_watts=f"~{pl}W",
                power_limit_w=pl,
                gpu_stop_c=stop_c,
                gpu_resume_c=res_c,
                nvme_sensor1_stop_c=nvme_stop_c,
                nvme_sensor1_resume_c=nvme_res_c,
            )
        )
    return tuple(tiers)


def resolve_tier_index(clock_mhz: int, hw: GpuHardwareInfo | None = None) -> int:
    """Return index (0..len-1) of the closest matching GpuPowerTier for a target core clock."""
    tiers = get_tiers_for_gpu(hw)
    for idx in range(len(tiers) - 1):
        midpoint = (tiers[idx].clock_mhz + tiers[idx + 1].clock_mhz) / 2.0
        if clock_mhz <= midpoint:
            return idx
    return len(tiers) - 1


def resolve_tier_for_clock(clock_mhz: int, hw: GpuHardwareInfo | None = None) -> GpuPowerTier:
    """Select the closest matching GpuPowerTier for a given target core clock."""
    tiers = get_tiers_for_gpu(hw)
    return tiers[resolve_tier_index(clock_mhz, hw)]


def can_step_down(
    base_clock_mhz: int,
    step_offset: int,
    hw: GpuHardwareInfo | None = None,
) -> bool:
    """Return True if at least one cooler tier exists below the current effective tier."""
    base_idx = resolve_tier_index(base_clock_mhz, hw)
    effective_idx = max(0, min(base_idx, base_idx + min(0, step_offset)))
    return effective_idx > 0


def resolve_effective_tuning(
    cfg: AppConfig,
    step_offset: int,
    hw: GpuHardwareInfo | None = None,
) -> tuple[int, int, GpuPowerTier]:
    """Resolve effective (clock_mhz, power_limit_w, tier) after applying thermal step_offset <= 0."""
    tiers = get_tiers_for_gpu(hw)
    base_idx = resolve_tier_index(cfg.gpu.lock_core_clock_mhz, hw)
    clamped_offset = min(0, step_offset)
    eff_idx = max(0, base_idx + clamped_offset)
    tier = tiers[eff_idx]
    if clamped_offset == 0:
        return cfg.gpu.lock_core_clock_mhz, cfg.gpu.power_limit_w, tier
    eff_pl = _clamp(
        min(tier.power_limit_w, cfg.gpu.power_limit_w),
        cfg.gpu.min_power_limit_w,
        cfg.gpu.max_power_limit_w,
    )
    return tier.clock_mhz, eff_pl, tier


def resolve_target_mem_clock_mhz(
    cfg: AppConfig,
    profile: PoolProfile | None = None,
) -> int | None:
    """Return locked memory clock (MHz) for core-bound profiles, or None to use default clocks."""
    prof = profile if profile is not None else cfg.profiles.get(cfg.active_profile)
    if prof is None:
        return None
    if prof.memory_clock_mode == "low" and cfg.gpu.low_mem_clock_mhz > 0:
        return cfg.gpu.low_mem_clock_mhz
    return None
