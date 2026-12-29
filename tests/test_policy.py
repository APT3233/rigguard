from pathlib import Path
import unittest

from minner.config import load_config
from minner.policy import (
    Action,
    MinerMode,
    WatchdogState,
    evaluate_policy,
)
from minner.telemetry import GpuMetrics, NvmeTemps


REPO_ROOT = Path(__file__).resolve().parent.parent
CFG = load_config(
    REPO_ROOT / "config" / "config.example.toml",
    REPO_ROOT / "config" / "secrets.env.example",
)


def make_gpu(temp_c: float = 55.0, ext_vram: int = 1700, miner_vram: int = 4000) -> GpuMetrics:
    return GpuMetrics(
        temp_c=temp_c,
        power_w=108.0,
        graphics_mhz=2000,
        total_vram_mib=ext_vram + miner_vram,
        total_vram_capacity_mib=16311,
        miner_vram_mib=miner_vram,
        external_vram_mib=ext_vram,
    )


def make_nvme(composite_c: float = 48.0, sensor1_c: float = 77.0) -> NvmeTemps:
    return NvmeTemps(composite_c=composite_c, sensor1_c=sensor1_c, hwmon_path="/sys/class/hwmon/hwmon1")


class TestPolicy(unittest.TestCase):
    def test_starts_mining_from_stopped_when_safe(self) -> None:
        state = WatchdogState(mode=MinerMode.STOPPED)
        new_state, action, alert = evaluate_policy(state, CFG, make_gpu(), make_nvme(), now_ts=1000.0)
        self.assertEqual(new_state.mode, MinerMode.MINING)
        self.assertEqual(action, Action.START)
        self.assertIsNone(alert)

    def test_thermal_cutoff_on_gpu_temp(self) -> None:
        state = WatchdogState(mode=MinerMode.MINING)
        new_state, action, alert = evaluate_policy(
            state, CFG, make_gpu(temp_c=72.0), make_nvme(), now_ts=1000.0
        )
        self.assertEqual(new_state.mode, MinerMode.PAUSED_THERMAL)
        self.assertEqual(action, Action.STOP)
        self.assertIsNotNone(alert)
        self.assertEqual(len(new_state.thermal_trip_timestamps), 1)

    def test_thermal_cutoff_on_nvme_sensor1_and_composite(self) -> None:
        state = WatchdogState(mode=MinerMode.MINING)
        # 84.8C NVMe Sensor 1 with normal Composite 50C must stay MINING without tripping
        s_ok, a_ok, _ = evaluate_policy(state, CFG, make_gpu(), make_nvme(sensor1_c=84.8), now_ts=1000.0)
        self.assertEqual(s_ok.mode, MinerMode.MINING)
        self.assertEqual(a_ok, Action.NOOP)
        self.assertIsNone(s_ok.soft_hot_since)

        s1, a1, _ = evaluate_policy(state, CFG, make_gpu(), make_nvme(sensor1_c=90.0), now_ts=1000.0)
        self.assertEqual(s1.mode, MinerMode.PAUSED_THERMAL)
        self.assertEqual(a1, Action.STOP)

        s2, a2, _ = evaluate_policy(state, CFG, make_gpu(), make_nvme(composite_c=65.0), now_ts=1000.0)
        self.assertEqual(s2.mode, MinerMode.PAUSED_THERMAL)
        self.assertEqual(a2, Action.STOP)

    def test_thermal_cooldown_requires_full_300s_below_resume_thresholds(self) -> None:
        state = WatchdogState(mode=MinerMode.MINING)
        state, _, _ = evaluate_policy(state, CFG, make_gpu(), make_nvme(sensor1_c=90.5), now_ts=1000.0)
        self.assertEqual(state.mode, MinerMode.PAUSED_THERMAL)

        # Still too warm (sensor1=85 > 84) -> cooldown does not start
        state, action, _ = evaluate_policy(state, CFG, make_gpu(temp_c=55.0), make_nvme(sensor1_c=85.0), now_ts=1100.0)
        self.assertEqual(state.mode, MinerMode.PAUSED_THERMAL)
        self.assertEqual(action, Action.NOOP)
        self.assertIsNone(state.cooldown_since)

        # Drops to safe resume levels at t=1200 -> starts 300s cooldown
        state, action, _ = evaluate_policy(state, CFG, make_gpu(temp_c=58.0), make_nvme(sensor1_c=83.5, composite_c=55.0), now_ts=1200.0)
        self.assertEqual(state.mode, MinerMode.PAUSED_THERMAL)
        self.assertEqual(state.cooldown_since, 1200.0)

        # At 299s -> still waiting
        state, action, _ = evaluate_policy(state, CFG, make_gpu(temp_c=58.0), make_nvme(sensor1_c=83.5, composite_c=55.0), now_ts=1499.0)
        self.assertEqual(state.mode, MinerMode.PAUSED_THERMAL)
        self.assertEqual(action, Action.NOOP)

        # At 300s -> resumes
        state, action, _ = evaluate_policy(state, CFG, make_gpu(temp_c=58.0), make_nvme(sensor1_c=83.5, composite_c=55.0), now_ts=1500.0)
        self.assertEqual(state.mode, MinerMode.MINING)
        self.assertEqual(action, Action.START)

    def test_circuit_breaker_locks_permanently_on_third_trip_within_1h(self) -> None:
        state = WatchdogState(mode=MinerMode.MINING, thermal_trip_timestamps=[100.0, 900.0])
        state, action, alert = evaluate_policy(state, CFG, make_gpu(), make_nvme(sensor1_c=91.0), now_ts=2000.0)
        self.assertEqual(state.mode, MinerMode.LOCKED_THERMAL)
        self.assertEqual(action, Action.STOP)
        self.assertIsNotNone(alert)
        assert alert is not None
        self.assertEqual(alert.event_key, "locked_thermal")

        # Even 1 hour later when completely cool, stays locked until manual unlock
        state, action, _ = evaluate_policy(state, CFG, make_gpu(temp_c=40.0), make_nvme(sensor1_c=60.0, composite_c=40.0), now_ts=5600.0)
        self.assertEqual(state.mode, MinerMode.LOCKED_THERMAL)
        self.assertEqual(action, Action.NOOP)

    def test_old_thermal_trips_outside_1h_window_are_pruned(self) -> None:
        state = WatchdogState(mode=MinerMode.MINING, thermal_trip_timestamps=[100.0, 200.0])
        # now=4000 -> both old trips > 3600s old, pruned -> only 1 trip now
        state, action, _ = evaluate_policy(state, CFG, make_gpu(), make_nvme(sensor1_c=91.0), now_ts=4000.0)
        self.assertEqual(state.mode, MinerMode.PAUSED_THERMAL)
        self.assertEqual(len(state.thermal_trip_timestamps), 1)
        self.assertEqual(action, Action.STOP)

    def test_vram_auto_pause_and_60s_hysteresis_resume(self) -> None:
        state = WatchdogState(mode=MinerMode.MINING)
        # External VRAM spikes above 3584 MiB (e.g. Ollama/AI app)
        state, action, _ = evaluate_policy(state, CFG, make_gpu(ext_vram=4100), make_nvme(), now_ts=1000.0)
        self.assertEqual(state.mode, MinerMode.PAUSED_GPU_BUSY)
        self.assertEqual(action, Action.STOP)

        # Drops to 2800 (still > 2560 resume threshold) -> remains paused
        state, action, _ = evaluate_policy(state, CFG, make_gpu(ext_vram=2800, miner_vram=0), make_nvme(), now_ts=1050.0)
        self.assertEqual(state.mode, MinerMode.PAUSED_GPU_BUSY)
        self.assertIsNone(state.vram_clear_since)

        # Drops to 1800 (<= 2560) at t=1100 -> starts 60s hold
        state, action, _ = evaluate_policy(state, CFG, make_gpu(ext_vram=1800, miner_vram=0), make_nvme(), now_ts=1100.0)
        self.assertEqual(state.mode, MinerMode.PAUSED_GPU_BUSY)
        self.assertEqual(state.vram_clear_since, 1100.0)

        # At t=1159 -> still paused
        state, action, _ = evaluate_policy(state, CFG, make_gpu(ext_vram=1800, miner_vram=0), make_nvme(), now_ts=1159.0)
        self.assertEqual(state.mode, MinerMode.PAUSED_GPU_BUSY)

        # At t=1160 -> resumes mining
        state, action, _ = evaluate_policy(state, CFG, make_gpu(ext_vram=1800, miner_vram=0), make_nvme(), now_ts=1160.0)
        self.assertEqual(state.mode, MinerMode.MINING)
        self.assertEqual(action, Action.START)

    def test_manual_pause_indefinite_and_timed_expiry(self) -> None:
        indef = WatchdogState(mode=MinerMode.PAUSED_MANUAL, manual_pause_until=None)
        s1, a1, _ = evaluate_policy(indef, CFG, make_gpu(), make_nvme(), now_ts=2000.0)
        self.assertEqual(s1.mode, MinerMode.PAUSED_MANUAL)
        self.assertEqual(a1, Action.NOOP)

        timed = WatchdogState(mode=MinerMode.PAUSED_MANUAL, manual_pause_until=2500.0)
        s2, a2, _ = evaluate_policy(timed, CFG, make_gpu(), make_nvme(), now_ts=2499.0)
        self.assertEqual(s2.mode, MinerMode.PAUSED_MANUAL)
        self.assertEqual(a2, Action.NOOP)

        s3, a3, _ = evaluate_policy(s2, CFG, make_gpu(), make_nvme(), now_ts=2500.0)
        self.assertEqual(s3.mode, MinerMode.MINING)
        self.assertEqual(a3, Action.START)

    def test_telemetry_failure_fails_safe_after_three_errors(self) -> None:
        state = WatchdogState(mode=MinerMode.MINING)
        for idx in range(2):
            state, action, _ = evaluate_policy(state, CFG, None, None, now_ts=1000.0 + idx * 10)
            self.assertEqual(state.mode, MinerMode.MINING)
            self.assertEqual(action, Action.NOOP)

        state, action, alert = evaluate_policy(state, CFG, None, None, now_ts=1020.0)
        self.assertEqual(state.mode, MinerMode.PAUSED_TELEMETRY_ERR)
        self.assertEqual(action, Action.STOP)
        self.assertIsNotNone(alert)

        # Recovers once telemetry succeeds again
        state, action, _ = evaluate_policy(state, CFG, make_gpu(), make_nvme(), now_ts=1040.0)
        self.assertEqual(state.mode, MinerMode.MINING)
        self.assertEqual(action, Action.START)
        self.assertEqual(state.consecutive_telemetry_errors, 0)

    def test_telemetry_error_during_thermal_pause_does_not_bypass_cooldown(self) -> None:
        # Enter PAUSED_THERMAL on GPU >= 72C
        state = WatchdogState(mode=MinerMode.MINING)
        state, _, _ = evaluate_policy(state, CFG, make_gpu(temp_c=74.0), make_nvme(), now_ts=1000.0)
        self.assertEqual(state.mode, MinerMode.PAUSED_THERMAL)

        # Hit 3 telemetry errors while still in PAUSED_THERMAL
        for i in range(3):
            state, _, _ = evaluate_policy(state, CFG, None, None, now_ts=1010.0 + i * 10)
        self.assertEqual(state.mode, MinerMode.PAUSED_TELEMETRY_ERR)

        # Telemetry recovers, GPU is 68C (below 72C stop, but ABOVE 60C resume!)
        state, action, _ = evaluate_policy(
            state, CFG, make_gpu(temp_c=68.0), make_nvme(sensor1_c=77.0, composite_c=50.0), now_ts=1050.0
        )
        self.assertNotEqual(state.mode, MinerMode.MINING)
        self.assertEqual(state.mode, MinerMode.PAUSED_THERMAL)
        self.assertEqual(action, Action.NOOP)

    def test_reboot_delay_waits_15m_then_auto_starts_while_respecting_manual_pause_and_lock(self) -> None:
        self.assertEqual(CFG.boot_delay_seconds, 900)

        # 1. Machine was MINING before reboot; 2 minutes after boot (uptime=120s) -> waits in PAUSED_BOOT_DELAY
        state = WatchdogState(mode=MinerMode.MINING)
        s1, a1, alert1 = evaluate_policy(
            state, CFG, make_gpu(), make_nvme(), now_ts=10120.0, uptime_seconds=120.0
        )
        self.assertEqual(s1.mode, MinerMode.PAUSED_BOOT_DELAY)
        self.assertEqual(a1, Action.STOP)
        self.assertIsNone(alert1)
        self.assertIn("13m", s1.last_reason)

        # Still waiting at 14m59s (899s), even if telemetry isn't ready yet right after boot
        s2, a2, _ = evaluate_policy(
            s1, CFG, None, None, now_ts=10899.0, uptime_seconds=899.0
        )
        self.assertEqual(s2.mode, MinerMode.PAUSED_BOOT_DELAY)
        self.assertEqual(a2, Action.NOOP)
        self.assertEqual(s2.consecutive_telemetry_errors, 0)

        # At exactly 15m (900s) -> automatically starts mining cleanly!
        s3, a3, _ = evaluate_policy(
            s2, CFG, make_gpu(), make_nvme(), now_ts=10900.0, uptime_seconds=900.0
        )
        self.assertEqual(s3.mode, MinerMode.MINING)
        self.assertEqual(a3, Action.START)

        # 2. Respects PAUSED_MANUAL & LOCKED_THERMAL both during and after 15m boot delay
        manual = WatchdogState(mode=MinerMode.PAUSED_MANUAL, manual_pause_until=None)
        m1, ma1, _ = evaluate_policy(manual, CFG, make_gpu(), make_nvme(), now_ts=10120.0, uptime_seconds=120.0)
        self.assertEqual(m1.mode, MinerMode.PAUSED_MANUAL)
        self.assertEqual(ma1, Action.NOOP)
        m2, ma2, _ = evaluate_policy(m1, CFG, make_gpu(), make_nvme(), now_ts=11000.0, uptime_seconds=1000.0)
        self.assertEqual(m2.mode, MinerMode.PAUSED_MANUAL)
        self.assertEqual(ma2, Action.NOOP)

        locked = WatchdogState(mode=MinerMode.LOCKED_THERMAL, thermal_trip_timestamps=[1.0, 2.0, 3.0])
        l1, la1, _ = evaluate_policy(locked, CFG, make_gpu(), make_nvme(), now_ts=11000.0, uptime_seconds=1000.0)
        self.assertEqual(l1.mode, MinerMode.LOCKED_THERMAL)
        self.assertEqual(la1, Action.NOOP)

    def test_reboot_delay_bypass_persists_within_boot_and_resets_on_next_reboot(self) -> None:
        # Boot #1 started at t=10000; operator bypassed at t=10120 (uptime=120s)
        bypassed = WatchdogState(mode=MinerMode.STOPPED, boot_delay_bypassed_at=10120.0)
        s1, a1, _ = evaluate_policy(
            bypassed, CFG, make_gpu(), make_nvme(), now_ts=10130.0, uptime_seconds=130.0
        )
        self.assertEqual(s1.mode, MinerMode.MINING)
        self.assertEqual(a1, Action.START)
        self.assertEqual(s1.boot_delay_bypassed_at, 10120.0)

        # Still within Boot #1 (uptime=200s < 900s) -> stays MINING!
        s2, a2, _ = evaluate_policy(
            s1, CFG, make_gpu(), make_nvme(), now_ts=10200.0, uptime_seconds=200.0
        )
        self.assertEqual(s2.mode, MinerMode.MINING)
        self.assertEqual(a2, Action.NOOP)

        # Boot #2 happens at t=10500 (now=10560, uptime=60s -> new boot_ts=10500 > old bypass 10120)
        s3, a3, _ = evaluate_policy(
            s2, CFG, make_gpu(), make_nvme(), now_ts=10560.0, uptime_seconds=60.0
        )
        self.assertEqual(s3.mode, MinerMode.PAUSED_BOOT_DELAY)
        self.assertEqual(a3, Action.STOP)

    def _make_high_tier_cfg(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "high.toml"
            cfg_path.write_text(
                (REPO_ROOT / "config" / "config.example.toml")
                .read_text(encoding="utf-8")
                .replace("lock_core_clock_mhz = 2000", "lock_core_clock_mhz = 2700")
                .replace("power_limit_w = 150", "power_limit_w = 160")
                .replace("gpu_stop_c = 72.0", "gpu_stop_c = 78.0")
                .replace("gpu_resume_c = 60.0", "gpu_resume_c = 66.0"),
                encoding="utf-8",
            )
            return load_config(cfg_path, REPO_ROOT / "config" / "secrets.env.example")

    def test_dynamic_soft_step_down_holds_20s_then_emits_retune_without_stopping_miner(self) -> None:
        from minner.telemetry import GpuHardwareInfo

        high_cfg = self._make_high_tier_cfg()
        hw_5060 = GpuHardwareInfo("NVIDIA GeForce RTX 5060 Ti", 150, 180, 198, 3090, 16311)
        state = WatchdogState(mode=MinerMode.MINING)

        # Warm at 76.5C (>= 78 - 2) -> starts 20s soft-hot hold, no retune yet
        s1, a1, alert1 = evaluate_policy(
            state, high_cfg, make_gpu(temp_c=76.5), make_nvme(), now_ts=1000.0, hw=hw_5060
        )
        self.assertEqual(s1.mode, MinerMode.MINING)
        self.assertEqual(a1, Action.NOOP)
        self.assertIsNone(alert1)
        self.assertEqual(s1.thermal_step_offset, 0)
        self.assertEqual(s1.soft_hot_since, 1000.0)

        # Held 20s -> emits Action.RETUNE with thermal_step_offset=-1, keeps MINING
        s2, a2, alert2 = evaluate_policy(
            s1, high_cfg, make_gpu(temp_c=76.5), make_nvme(), now_ts=1020.0, hw=hw_5060
        )
        self.assertEqual(s2.mode, MinerMode.MINING)
        self.assertEqual(a2, Action.RETUNE)
        self.assertEqual(s2.thermal_step_offset, -1)
        self.assertIsNone(s2.soft_hot_since)
        self.assertEqual(s2.last_step_change_at, 1020.0)
        self.assertIsNotNone(alert2)
        assert alert2 is not None
        self.assertEqual(alert2.event_key, "thermal_step_down:-1")

        # RF3: Still 76.0C (< configured 78.0C ceiling) -> stays MINING, must NOT hard-trip PAUSED_THERMAL
        s3, a3, _ = evaluate_policy(
            s2, high_cfg, make_gpu(temp_c=76.0), make_nvme(), now_ts=1030.0, hw=hw_5060
        )
        self.assertEqual(s3.mode, MinerMode.MINING)
        self.assertEqual(a3, Action.NOOP)

        # Second consecutive step-down emits a distinct event_key so Telegram cooldown won't suppress it
        s4, a4, alert4 = evaluate_policy(
            s3, high_cfg, make_gpu(temp_c=76.5), make_nvme(), now_ts=1050.0, hw=hw_5060
        )
        self.assertEqual(a4, Action.RETUNE)
        self.assertEqual(s4.thermal_step_offset, -2)
        self.assertIsNotNone(alert4)
        assert alert4 is not None
        self.assertEqual(alert4.event_key, "thermal_step_down:-2")

    def test_hard_thermal_breach_always_preempts_soft_throttle(self) -> None:
        from minner.telemetry import GpuHardwareInfo

        high_cfg = self._make_high_tier_cfg()
        hw_5060 = GpuHardwareInfo("NVIDIA GeForce RTX 5060 Ti", 150, 180, 198, 3090, 16311)
        state = WatchdogState(mode=MinerMode.MINING)

        s1, a1, alert1 = evaluate_policy(
            state, high_cfg, make_gpu(temp_c=78.0), make_nvme(), now_ts=1000.0, hw=hw_5060
        )
        self.assertEqual(s1.mode, MinerMode.PAUSED_THERMAL)
        self.assertEqual(a1, Action.STOP)
        self.assertEqual(s1.thermal_step_offset, -1)
        self.assertIsNotNone(alert1)

    def test_dynamic_step_up_after_600s_cool_stability(self) -> None:
        from minner.telemetry import GpuHardwareInfo

        high_cfg = self._make_high_tier_cfg()
        hw_5060 = GpuHardwareInfo("NVIDIA GeForce RTX 5060 Ti", 150, 180, 198, 3090, 16311)
        state = WatchdogState(mode=MinerMode.MINING, thermal_step_offset=-1)

        # Cool <= 78 - 8 = 70C at t=2000 -> starts hold
        s1, a1, _ = evaluate_policy(
            state, high_cfg, make_gpu(temp_c=69.5), make_nvme(), now_ts=2000.0, hw=hw_5060
        )
        self.assertEqual(a1, Action.NOOP)
        self.assertEqual(s1.soft_cool_since, 2000.0)

        # Brief warmth resets hold
        s2, a2, _ = evaluate_policy(
            s1, high_cfg, make_gpu(temp_c=71.0), make_nvme(), now_ts=2300.0, hw=hw_5060
        )
        self.assertEqual(a2, Action.NOOP)
        self.assertIsNone(s2.soft_cool_since)

        # Cool again at t=2400 -> held 599s still NOOP -> at 600s emits RETUNE back to offset 0
        s3, _, _ = evaluate_policy(
            s2, high_cfg, make_gpu(temp_c=69.0), make_nvme(), now_ts=2400.0, hw=hw_5060
        )
        s4, a4, _ = evaluate_policy(
            s3, high_cfg, make_gpu(temp_c=69.0), make_nvme(), now_ts=2999.0, hw=hw_5060
        )
        self.assertEqual(a4, Action.NOOP)
        self.assertEqual(s4.thermal_step_offset, -1)

        s5, a5, alert5 = evaluate_policy(
            s4, high_cfg, make_gpu(temp_c=69.0), make_nvme(), now_ts=3000.0, hw=hw_5060
        )
        self.assertEqual(s5.mode, MinerMode.MINING)
        self.assertEqual(a5, Action.RETUNE)
        self.assertEqual(s5.thermal_step_offset, 0)
        self.assertIsNotNone(alert5)
        assert alert5 is not None
        self.assertEqual(alert5.event_key, "thermal_step_up:0")

    def test_manual_clock_set_gives_90s_soft_grace_while_preserving_immediate_hard_cutoff(self) -> None:
        from minner.telemetry import GpuHardwareInfo

        high_cfg = self._make_high_tier_cfg()
        hw_5060 = GpuHardwareInfo("NVIDIA GeForce RTX 5060 Ti", 150, 180, 198, 3090, 16311)
        state = WatchdogState(mode=MinerMode.MINING, manual_clock_set_at=1000.0)

        # Within 90s grace after manual clock set: warm 76.5C (>= soft 76.0C, < hard 78.0C) must NOT step down
        s1, a1, alert1 = evaluate_policy(
            state, high_cfg, make_gpu(temp_c=76.5), make_nvme(), now_ts=1020.0, hw=hw_5060
        )
        self.assertEqual(a1, Action.NOOP)
        self.assertEqual(s1.thermal_step_offset, 0)
        self.assertIsNone(s1.soft_hot_since)
        self.assertIsNone(alert1)
        self.assertEqual(s1.manual_clock_set_at, 1000.0)

        s2, a2, _ = evaluate_policy(
            s1, high_cfg, make_gpu(temp_c=76.5), make_nvme(), now_ts=1089.0, hw=hw_5060
        )
        self.assertEqual(a2, Action.NOOP)
        self.assertEqual(s2.thermal_step_offset, 0)

        # Hard thermal breach (>= 78.0C) MUST still stop immediately even inside grace window!
        s_hard, a_hard, alert_hard = evaluate_policy(
            s1, high_cfg, make_gpu(temp_c=78.0), make_nvme(), now_ts=1030.0, hw=hw_5060
        )
        self.assertEqual(s_hard.mode, MinerMode.PAUSED_THERMAL)
        self.assertEqual(a_hard, Action.STOP)
        self.assertIsNotNone(alert_hard)

        # After 90s grace expires (t=1090 -> hold 20s -> t=1110), soft step-down works normally again
        s3, a3, _ = evaluate_policy(
            s2, high_cfg, make_gpu(temp_c=76.5), make_nvme(), now_ts=1090.0, hw=hw_5060
        )
        self.assertEqual(a3, Action.NOOP)
        self.assertEqual(s3.soft_hot_since, 1090.0)
        s4, a4, alert4 = evaluate_policy(
            s3, high_cfg, make_gpu(temp_c=76.5), make_nvme(), now_ts=1110.0, hw=hw_5060
        )
        self.assertEqual(a4, Action.RETUNE)
        self.assertEqual(s4.thermal_step_offset, -1)
        self.assertIsNotNone(alert4)


if __name__ == "__main__":
    unittest.main()
