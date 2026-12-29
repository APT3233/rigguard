"""Pure functional state machine for thermal safety, circuit breaker, and VRAM auto-pause."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any

from minner.config import AppConfig
from minner.gpu_tiers import can_step_down, resolve_effective_tuning
from minner.telemetry import GpuHardwareInfo, GpuMetrics, NvmeTemps


MANUAL_CLOCK_SOFT_GRACE_SECONDS = 90.0


class MinerMode(str, Enum):
    STOPPED = "STOPPED"
    MINING = "MINING"
    PAUSED_MANUAL = "PAUSED_MANUAL"
    PAUSED_BOOT_DELAY = "PAUSED_BOOT_DELAY"
    PAUSED_GPU_BUSY = "PAUSED_GPU_BUSY"
    PAUSED_THERMAL = "PAUSED_THERMAL"
    LOCKED_THERMAL = "LOCKED_THERMAL"
    PAUSED_TELEMETRY_ERR = "PAUSED_TELEMETRY_ERR"


class Action(str, Enum):
    NOOP = "NOOP"
    START = "START"
    STOP = "STOP"
    RETUNE = "RETUNE"


@dataclass(frozen=True)
class AlertEvent:
    event_key: str
    severity: str
    message: str


@dataclass(frozen=True)
class WatchdogState:
    mode: MinerMode = MinerMode.PAUSED_MANUAL
    thermal_trip_timestamps: list[float] = field(default_factory=list)
    cooldown_since: float | None = None
    vram_clear_since: float | None = None
    manual_pause_until: float | None = None
    consecutive_telemetry_errors: int = 0
    boot_delay_bypassed_at: float | None = None
    thermal_step_offset: int = 0
    soft_hot_since: float | None = None
    soft_cool_since: float | None = None
    last_step_change_at: float | None = None
    manual_clock_set_at: float | None = None
    last_profit_switch_at: float | None = None
    pending_switch_profile: str | None = None
    pending_switch_hits: int = 0
    last_reason: str = "Initial safe paused state"
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode.value,
            "thermal_trip_timestamps": list(self.thermal_trip_timestamps),
            "cooldown_since": self.cooldown_since,
            "vram_clear_since": self.vram_clear_since,
            "manual_pause_until": self.manual_pause_until,
            "consecutive_telemetry_errors": self.consecutive_telemetry_errors,
            "boot_delay_bypassed_at": self.boot_delay_bypassed_at,
            "thermal_step_offset": self.thermal_step_offset,
            "soft_hot_since": self.soft_hot_since,
            "soft_cool_since": self.soft_cool_since,
            "last_step_change_at": self.last_step_change_at,
            "manual_clock_set_at": self.manual_clock_set_at,
            "last_profit_switch_at": self.last_profit_switch_at,
            "pending_switch_profile": self.pending_switch_profile,
            "pending_switch_hits": self.pending_switch_hits,
            "last_reason": self.last_reason,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WatchdogState:
        return cls(
            mode=MinerMode(data.get("mode", MinerMode.PAUSED_MANUAL.value)),
            thermal_trip_timestamps=[float(x) for x in data.get("thermal_trip_timestamps", [])],
            cooldown_since=(
                float(data["cooldown_since"]) if data.get("cooldown_since") is not None else None
            ),
            vram_clear_since=(
                float(data["vram_clear_since"])
                if data.get("vram_clear_since") is not None
                else None
            ),
            manual_pause_until=(
                float(data["manual_pause_until"])
                if data.get("manual_pause_until") is not None
                else None
            ),
            consecutive_telemetry_errors=int(data.get("consecutive_telemetry_errors", 0)),
            boot_delay_bypassed_at=(
                float(data["boot_delay_bypassed_at"])
                if data.get("boot_delay_bypassed_at") is not None
                else None
            ),
            thermal_step_offset=min(0, int(data.get("thermal_step_offset", 0))),
            soft_hot_since=(
                float(data["soft_hot_since"]) if data.get("soft_hot_since") is not None else None
            ),
            soft_cool_since=(
                float(data["soft_cool_since"]) if data.get("soft_cool_since") is not None else None
            ),
            last_step_change_at=(
                float(data["last_step_change_at"])
                if data.get("last_step_change_at") is not None
                else None
            ),
            manual_clock_set_at=(
                float(data["manual_clock_set_at"])
                if data.get("manual_clock_set_at") is not None
                else None
            ),
            last_profit_switch_at=(
                float(data["last_profit_switch_at"])
                if data.get("last_profit_switch_at") is not None
                else None
            ),
            pending_switch_profile=(
                str(data["pending_switch_profile"])
                if data.get("pending_switch_profile") is not None
                else None
            ),
            pending_switch_hits=max(0, int(data.get("pending_switch_hits", 0))),
            last_reason=str(data.get("last_reason", "")),
            updated_at=float(data.get("updated_at", 0.0)),
        )


def _thermal_breach_reason(cfg: AppConfig, gpu: GpuMetrics, nvme: NvmeTemps) -> str | None:
    reasons: list[str] = []
    if gpu.temp_c >= cfg.thermal.gpu_stop_c:
        reasons.append(f"GPU {gpu.temp_c:.1f}C >= {cfg.thermal.gpu_stop_c:.1f}C")
    if nvme.sensor1_c is not None and nvme.sensor1_c >= cfg.thermal.nvme_sensor1_stop_c:
        reasons.append(
            f"NVMe Sensor 1 {nvme.sensor1_c:.1f}C >= {cfg.thermal.nvme_sensor1_stop_c:.1f}C"
        )
    if nvme.composite_c >= cfg.thermal.nvme_composite_stop_c:
        reasons.append(
            f"NVMe Composite {nvme.composite_c:.1f}C >= {cfg.thermal.nvme_composite_stop_c:.1f}C"
        )
    return "; ".join(reasons) if reasons else None


thermal_breach_reason = _thermal_breach_reason


def _thermal_resume_safe(cfg: AppConfig, gpu: GpuMetrics, nvme: NvmeTemps) -> bool:
    gpu_ok = gpu.temp_c <= cfg.thermal.gpu_resume_c
    comp_ok = nvme.composite_c <= cfg.thermal.nvme_composite_resume_c
    s1_ok = nvme.sensor1_c is None or nvme.sensor1_c <= cfg.thermal.nvme_sensor1_resume_c
    return gpu_ok and comp_ok and s1_ok


def _soft_hot_reason(cfg: AppConfig, gpu: GpuMetrics, nvme: NvmeTemps) -> str | None:
    gpu_soft = cfg.thermal.gpu_stop_c - cfg.thermal.soft_throttle_margin_c
    if gpu.temp_c >= gpu_soft:
        return f"GPU {gpu.temp_c:.1f}C >= soft limit {gpu_soft:.1f}C"
    if (
        cfg.thermal.nvme_monitoring
        and nvme.sensor1_c is not None
        and nvme.sensor1_c >= (cfg.thermal.nvme_sensor1_stop_c - cfg.thermal.soft_throttle_margin_c)
    ):
        nvme_soft = cfg.thermal.nvme_sensor1_stop_c - cfg.thermal.soft_throttle_margin_c
        return (
            f"NVMe Sensor 1 {nvme.sensor1_c:.1f}C >= soft limit "
            f"{nvme_soft:.1f}C"
        )
    return None


def _soft_cool_safe(cfg: AppConfig, gpu: GpuMetrics, nvme: NvmeTemps) -> bool:
    gpu_cool_limit = cfg.thermal.gpu_stop_c - cfg.thermal.step_up_margin_c
    if gpu.temp_c > gpu_cool_limit:
        return False
    if not cfg.thermal.nvme_monitoring:
        return True
    comp_ok = nvme.composite_c <= cfg.thermal.nvme_composite_resume_c
    s1_ok = nvme.sensor1_c is None or nvme.sensor1_c <= cfg.thermal.nvme_sensor1_resume_c
    return comp_ok and s1_ok


def evaluate_policy(
    state: WatchdogState,
    cfg: AppConfig,
    gpu: GpuMetrics | None,
    nvme: NvmeTemps | None,
    now_ts: float,
    uptime_seconds: float | None = None,
    hw: GpuHardwareInfo | None = None,
) -> tuple[WatchdogState, Action, AlertEvent | None]:
    """Compute next WatchdogState, OS action, and optional alert purely from inputs."""
    next_state, action, alert = _evaluate_policy_core(
        state, cfg, gpu, nvme, now_ts, uptime_seconds=uptime_seconds, hw=hw
    )
    next_state = replace(
        next_state,
        manual_clock_set_at=state.manual_clock_set_at,
        last_profit_switch_at=state.last_profit_switch_at,
        pending_switch_profile=state.pending_switch_profile,
        pending_switch_hits=state.pending_switch_hits,
    )
    return next_state, action, alert


def _evaluate_policy_core(
    state: WatchdogState,
    cfg: AppConfig,
    gpu: GpuMetrics | None,
    nvme: NvmeTemps | None,
    now_ts: float,
    uptime_seconds: float | None = None,
    hw: GpuHardwareInfo | None = None,
) -> tuple[WatchdogState, Action, AlertEvent | None]:
    bypass_ts = state.boot_delay_bypassed_at
    step_offset = min(0, state.thermal_step_offset)
    last_step_at = state.last_step_change_at

    # 1. Circuit breaker lock can only be cleared by explicit operator `minner unlock`.
    if state.mode == MinerMode.LOCKED_THERMAL:
        return (
            WatchdogState(
                mode=MinerMode.LOCKED_THERMAL,
                thermal_trip_timestamps=state.thermal_trip_timestamps,
                boot_delay_bypassed_at=bypass_ts,
                thermal_step_offset=step_offset,
                last_step_change_at=last_step_at,
                last_reason=state.last_reason,
                updated_at=now_ts,
            ),
            Action.NOOP,
            None,
        )

    # 2. Manual pause (indefinite or until expiry timestamp).
    if state.mode == MinerMode.PAUSED_MANUAL:
        if state.manual_pause_until is None or now_ts < state.manual_pause_until:
            return (
                WatchdogState(
                    mode=MinerMode.PAUSED_MANUAL,
                    thermal_trip_timestamps=state.thermal_trip_timestamps,
                    manual_pause_until=state.manual_pause_until,
                    boot_delay_bypassed_at=bypass_ts,
                    thermal_step_offset=step_offset,
                    last_step_change_at=last_step_at,
                    last_reason=state.last_reason,
                    updated_at=now_ts,
                ),
                Action.NOOP,
                None,
            )

    # 2.5. Post-reboot stabilization delay (default 15m = 900s) unless bypassed for this boot.
    if (
        cfg.boot_delay_seconds > 0
        and uptime_seconds is not None
        and uptime_seconds < cfg.boot_delay_seconds
    ):
        boot_ts = now_ts - uptime_seconds
        bypassed = bypass_ts is not None and bypass_ts >= (boot_ts - 10.0)
        if not bypassed:
            remaining = max(0, int(cfg.boot_delay_seconds - uptime_seconds))
            mins, secs = divmod(remaining, 60)
            action = Action.STOP if state.mode == MinerMode.MINING else Action.NOOP
            return (
                WatchdogState(
                    mode=MinerMode.PAUSED_BOOT_DELAY,
                    thermal_trip_timestamps=state.thermal_trip_timestamps,
                    cooldown_since=state.cooldown_since,
                    vram_clear_since=state.vram_clear_since,
                    manual_pause_until=None,
                    consecutive_telemetry_errors=0,
                    boot_delay_bypassed_at=bypass_ts,
                    thermal_step_offset=step_offset,
                    last_step_change_at=last_step_at,
                    last_reason=f"Waiting after reboot ({mins}m {secs:02d}s remaining)",
                    updated_at=now_ts,
                ),
                action,
                None,
            )

    # 3. Telemetry failure fail-safe.
    if gpu is None or nvme is None:
        errs = state.consecutive_telemetry_errors + 1
        if errs >= cfg.thermal.max_telemetry_errors:
            was_err = state.mode == MinerMode.PAUSED_TELEMETRY_ERR
            reason = f"Telemetry unavailable for {errs} consecutive polls"
            alert = (
                None
                if was_err
                else AlertEvent(
                    event_key="telemetry_error",
                    severity="WARNING",
                    message=f"[minner] Stopped miner safely: {reason}",
                )
            )
            return (
                WatchdogState(
                    mode=MinerMode.PAUSED_TELEMETRY_ERR,
                    thermal_trip_timestamps=state.thermal_trip_timestamps,
                    consecutive_telemetry_errors=errs,
                    boot_delay_bypassed_at=bypass_ts,
                    thermal_step_offset=step_offset,
                    last_step_change_at=last_step_at,
                    last_reason=reason,
                    updated_at=now_ts,
                ),
                Action.NOOP if was_err else Action.STOP,
                alert,
            )
        return (
            WatchdogState(
                mode=state.mode,
                thermal_trip_timestamps=state.thermal_trip_timestamps,
                cooldown_since=state.cooldown_since,
                vram_clear_since=state.vram_clear_since,
                manual_pause_until=state.manual_pause_until,
                consecutive_telemetry_errors=errs,
                boot_delay_bypassed_at=bypass_ts,
                thermal_step_offset=step_offset,
                soft_hot_since=state.soft_hot_since,
                soft_cool_since=state.soft_cool_since,
                last_step_change_at=last_step_at,
                last_reason=f"Transient telemetry error ({errs}/{cfg.thermal.max_telemetry_errors})",
                updated_at=now_ts,
            ),
            Action.NOOP,
            None,
        )

    # 4. Prune thermal trips outside rolling window.
    window_start = now_ts - cfg.thermal.breaker_window_seconds
    trips = [t for t in state.thermal_trip_timestamps if t >= window_start]

    # 5. Hard thermal breach check (always preempts soft throttling).
    breach = _thermal_breach_reason(cfg, gpu, nvme)
    if breach is not None:
        if state.mode == MinerMode.MINING:
            trips.append(now_ts)
            next_offset = (
                step_offset - 1
                if cfg.thermal.dynamic_throttle_enabled
                and can_step_down(cfg.gpu.lock_core_clock_mhz, step_offset, hw)
                else step_offset
            )
            if len(trips) >= cfg.thermal.breaker_max_trips:
                reason = (
                    f"Thermal circuit breaker tripped ({len(trips)}x in "
                    f"{cfg.thermal.breaker_window_seconds}s): {breach}"
                )
                return (
                    WatchdogState(
                        mode=MinerMode.LOCKED_THERMAL,
                        thermal_trip_timestamps=trips,
                        boot_delay_bypassed_at=bypass_ts,
                        thermal_step_offset=next_offset,
                        last_step_change_at=now_ts if next_offset != step_offset else last_step_at,
                        last_reason=reason,
                        updated_at=now_ts,
                    ),
                    Action.STOP,
                    AlertEvent(
                        event_key="locked_thermal",
                        severity="CRITICAL",
                        message=f"[minner] LOCKED_THERMAL! {reason}. Inspect cooling then run `minner unlock`.",
                    ),
                )
            reason = f"Thermal cutoff ({len(trips)}/{cfg.thermal.breaker_max_trips} in 1h): {breach}"
            return (
                WatchdogState(
                    mode=MinerMode.PAUSED_THERMAL,
                    thermal_trip_timestamps=trips,
                    cooldown_since=None,
                    boot_delay_bypassed_at=bypass_ts,
                    thermal_step_offset=next_offset,
                    last_step_change_at=now_ts if next_offset != step_offset else last_step_at,
                    last_reason=reason,
                    updated_at=now_ts,
                ),
                Action.STOP,
                AlertEvent(
                    event_key="paused_thermal",
                    severity="WARNING",
                    message=f"[minner] Paused due to heat: {reason}",
                ),
            )
        return (
            WatchdogState(
                mode=MinerMode.PAUSED_THERMAL,
                thermal_trip_timestamps=trips,
                cooldown_since=None,
                boot_delay_bypassed_at=bypass_ts,
                thermal_step_offset=step_offset,
                last_step_change_at=last_step_at,
                last_reason=f"Waiting for safe temperature: {breach}",
                updated_at=now_ts,
            ),
            Action.NOOP,
            None,
        )

    # 6. Thermal cooldown hysteresis when recovering from PAUSED_THERMAL or PAUSED_TELEMETRY_ERR.
    if state.mode in (MinerMode.PAUSED_THERMAL, MinerMode.PAUSED_TELEMETRY_ERR):
        if not _thermal_resume_safe(cfg, gpu, nvme):
            return (
                WatchdogState(
                    mode=MinerMode.PAUSED_THERMAL,
                    thermal_trip_timestamps=trips,
                    cooldown_since=None,
                    boot_delay_bypassed_at=bypass_ts,
                    thermal_step_offset=step_offset,
                    last_step_change_at=last_step_at,
                    last_reason=(
                        f"Cooling down (GPU={gpu.temp_c:.1f}C, "
                        f"NVMe S1={nvme.sensor1_c}C, Comp={nvme.composite_c:.1f}C)"
                    ),
                    updated_at=now_ts,
                ),
                Action.NOOP,
                None,
            )
        if state.mode == MinerMode.PAUSED_THERMAL:
            since = state.cooldown_since if state.cooldown_since is not None else now_ts
            elapsed = now_ts - since
            if elapsed < cfg.thermal.cooldown_seconds:
                remaining = int(cfg.thermal.cooldown_seconds - elapsed)
                return (
                    WatchdogState(
                        mode=MinerMode.PAUSED_THERMAL,
                        thermal_trip_timestamps=trips,
                        cooldown_since=since,
                        boot_delay_bypassed_at=bypass_ts,
                        thermal_step_offset=step_offset,
                        last_step_change_at=last_step_at,
                        last_reason=f"Thermal cooldown holding ({remaining}s remaining)",
                        updated_at=now_ts,
                    ),
                    Action.NOOP,
                    None,
                )

    # 7. External GPU VRAM auto-pause (desktop/AI/gaming coexistence).
    if gpu.external_vram_mib > cfg.gpu.vram_pause_threshold_mib:
        reason = (
            f"External GPU VRAM busy ({gpu.external_vram_mib} MiB > "
            f"{cfg.gpu.vram_pause_threshold_mib} MiB)"
        )
        action = Action.STOP if state.mode == MinerMode.MINING else Action.NOOP
        return (
            WatchdogState(
                mode=MinerMode.PAUSED_GPU_BUSY,
                thermal_trip_timestamps=trips,
                vram_clear_since=None,
                boot_delay_bypassed_at=bypass_ts,
                thermal_step_offset=step_offset,
                last_step_change_at=last_step_at,
                last_reason=reason,
                updated_at=now_ts,
            ),
            action,
            None,
        )

    if state.mode == MinerMode.PAUSED_GPU_BUSY:
        if gpu.external_vram_mib > cfg.gpu.vram_resume_threshold_mib:
            return (
                WatchdogState(
                    mode=MinerMode.PAUSED_GPU_BUSY,
                    thermal_trip_timestamps=trips,
                    vram_clear_since=None,
                    boot_delay_bypassed_at=bypass_ts,
                    thermal_step_offset=step_offset,
                    last_step_change_at=last_step_at,
                    last_reason=(
                        f"Waiting for external VRAM <= {cfg.gpu.vram_resume_threshold_mib} MiB "
                        f"(current: {gpu.external_vram_mib} MiB)"
                    ),
                    updated_at=now_ts,
                ),
                Action.NOOP,
                None,
            )
        since = state.vram_clear_since if state.vram_clear_since is not None else now_ts
        elapsed = now_ts - since
        if elapsed < cfg.gpu.vram_resume_hold_seconds:
            remaining = int(cfg.gpu.vram_resume_hold_seconds - elapsed)
            return (
                WatchdogState(
                    mode=MinerMode.PAUSED_GPU_BUSY,
                    thermal_trip_timestamps=trips,
                    vram_clear_since=since,
                    boot_delay_bypassed_at=bypass_ts,
                    thermal_step_offset=step_offset,
                    last_step_change_at=last_step_at,
                    last_reason=f"External VRAM clear; resuming in {remaining}s",
                    updated_at=now_ts,
                ),
                Action.NOOP,
                None,
            )

    # 8. All checks passed -> mine (with optional dynamic thermal step-down / step-up).
    if state.mode == MinerMode.MINING:
        if cfg.thermal.dynamic_throttle_enabled:
            in_manual_grace = (
                state.manual_clock_set_at is not None
                and 0.0 <= (now_ts - state.manual_clock_set_at) < MANUAL_CLOCK_SOFT_GRACE_SECONDS
            )
            hot_reason = None if in_manual_grace else _soft_hot_reason(cfg, gpu, nvme)
            if hot_reason is not None and can_step_down(cfg.gpu.lock_core_clock_mhz, step_offset, hw):
                hot_since = state.soft_hot_since if state.soft_hot_since is not None else now_ts
                if (now_ts - hot_since) >= cfg.thermal.soft_throttle_hold_seconds:
                    new_offset = step_offset - 1
                    eff_clk, eff_pl, eff_tier = resolve_effective_tuning(cfg, new_offset, hw)
                    reason = (
                        f"Dynamic thermal step-down to {eff_tier.label} ({eff_clk} MHz / {eff_pl}W): "
                        f"{hot_reason}"
                    )
                    return (
                        WatchdogState(
                            mode=MinerMode.MINING,
                            thermal_trip_timestamps=trips,
                            boot_delay_bypassed_at=bypass_ts,
                            thermal_step_offset=new_offset,
                            soft_hot_since=None,
                            soft_cool_since=None,
                            last_step_change_at=now_ts,
                            last_reason=reason,
                            updated_at=now_ts,
                        ),
                        Action.RETUNE,
                        AlertEvent(
                            event_key=f"thermal_step_down:{new_offset}",
                            severity="INFO",
                            message=f"[minner] Soft-throttled live (0s downtime): {reason}",
                        ),
                    )
                return (
                    WatchdogState(
                        mode=MinerMode.MINING,
                        thermal_trip_timestamps=trips,
                        boot_delay_bypassed_at=bypass_ts,
                        thermal_step_offset=step_offset,
                        soft_hot_since=hot_since,
                        soft_cool_since=None,
                        last_step_change_at=last_step_at,
                        last_reason=f"Approaching thermal ceiling ({hot_reason}); holding before step-down",
                        updated_at=now_ts,
                    ),
                    Action.NOOP,
                    None,
                )

            if step_offset < 0 and _soft_cool_safe(cfg, gpu, nvme):
                cool_since = state.soft_cool_since if state.soft_cool_since is not None else now_ts
                if (now_ts - cool_since) >= cfg.thermal.step_up_hold_seconds:
                    new_offset = step_offset + 1
                    eff_clk, eff_pl, eff_tier = resolve_effective_tuning(cfg, new_offset, hw)
                    reason = (
                        f"Dynamic thermal step-up to {eff_tier.label} ({eff_clk} MHz / {eff_pl}W) "
                        f"after cool stability (GPU {gpu.temp_c:.1f}C)"
                    )
                    return (
                        WatchdogState(
                            mode=MinerMode.MINING,
                            thermal_trip_timestamps=trips,
                            boot_delay_bypassed_at=bypass_ts,
                            thermal_step_offset=new_offset,
                            soft_hot_since=None,
                            soft_cool_since=None,
                            last_step_change_at=now_ts,
                            last_reason=reason,
                            updated_at=now_ts,
                        ),
                        Action.RETUNE,
                        AlertEvent(
                            event_key=f"thermal_step_up:{new_offset}",
                            severity="INFO",
                            message=f"[minner] Stepped clock back up live: {reason}",
                        ),
                    )
                return (
                    WatchdogState(
                        mode=MinerMode.MINING,
                        thermal_trip_timestamps=trips,
                        boot_delay_bypassed_at=bypass_ts,
                        thermal_step_offset=step_offset,
                        soft_hot_since=None,
                        soft_cool_since=cool_since,
                        last_step_change_at=last_step_at,
                        last_reason="Mining normally (stepped down; cooling stable before step-up)",
                        updated_at=now_ts,
                    ),
                    Action.NOOP,
                    None,
                )

        return (
            WatchdogState(
                mode=MinerMode.MINING,
                thermal_trip_timestamps=trips,
                boot_delay_bypassed_at=bypass_ts,
                thermal_step_offset=step_offset,
                soft_hot_since=None,
                soft_cool_since=None,
                last_step_change_at=last_step_at,
                last_reason="Mining normally within thermal and VRAM limits",
                updated_at=now_ts,
            ),
            Action.NOOP,
            None,
        )

    return (
        WatchdogState(
            mode=MinerMode.MINING,
            thermal_trip_timestamps=trips,
            boot_delay_bypassed_at=bypass_ts,
            thermal_step_offset=step_offset,
            soft_hot_since=None,
            soft_cool_since=None,
            last_step_change_at=last_step_at,
            last_reason="Started/resumed mining cleanly",
            updated_at=now_ts,
        ),
        Action.START,
        None,
    )
