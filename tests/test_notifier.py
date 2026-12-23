from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from minner.config import load_config
from minner.controller import HostController, default_command_runner
from minner.notifier import TelegramNotifier
from minner.policy import MinerMode, WatchdogState
from minner.telemetry import GpuMetrics, NvmeTemps
from minner.watchdog import WatchdogRunner


REPO_ROOT = Path(__file__).resolve().parent.parent
CFG = load_config(
    REPO_ROOT / "config" / "config.example.toml",
    REPO_ROOT / "config" / "secrets.env.example",
)


class FakeRunner:
    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    def __call__(self, cmd: list[str], timeout: int = 10) -> tuple[int, str, str]:
        self.commands.append(cmd)
        if cmd[:3] == ["systemctl", "is-active", "--quiet"]:
            return (0, "", "")
        if cmd[:2] == ["systemctl", "show"]:
            return (0, "12345\n", "")
        return (0, "", "")


class TestNotifierAndController(unittest.TestCase):
    def test_telegram_notifier_is_noop_when_unconfigured(self) -> None:
        sent: list[str] = []
        notifier = TelegramNotifier(
            bot_token="",
            chat_id="",
            cooldown_seconds=300,
            transport=lambda url, payload: sent.append(url),
        )
        ok = notifier.send("paused_thermal", "hot!", now_ts=1000.0)
        self.assertFalse(ok)
        self.assertEqual(sent, [])

    def test_telegram_notifier_enforces_per_event_cooldown_and_swallows_errors(self) -> None:
        sent: list[tuple[str, bytes]] = []
        notifier = TelegramNotifier(
            bot_token="123:ABC",
            chat_id="999",
            cooldown_seconds=300,
            transport=lambda url, payload: sent.append((url, payload)),
        )
        self.assertTrue(notifier.send("paused_thermal", "hot 1", now_ts=1000.0))
        self.assertFalse(notifier.send("paused_thermal", "hot 2", now_ts=1200.0))
        self.assertTrue(notifier.send("locked_thermal", "locked", now_ts=1200.0))
        self.assertTrue(notifier.send("paused_thermal", "hot 3", now_ts=1301.0))
        self.assertEqual(len(sent), 3)

        def failing_transport(url: str, payload: bytes) -> None:
            raise OSError("network down")

        bad_notifier = TelegramNotifier("123:ABC", "999", 300, transport=failing_transport)
        self.assertFalse(bad_notifier.send("paused_thermal", "test", now_ts=2000.0))

    def test_host_controller_tuning_reset_and_atomic_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            fake = FakeRunner()
            ctrl = HostController(
                miner_service="gpu-miner.service",
                state_file=state_path,
                runner=fake,
            )

            ctrl.apply_mining_tuning(power_limit_w=150, min_clock_mhz=300, lock_clock_mhz=2000)
            self.assertIn(["nvidia-smi", "-pm", "1"], fake.commands)
            self.assertIn(["nvidia-smi", "-pl", "150"], fake.commands)
            self.assertIn(["nvidia-smi", "-lgc", "300,2000"], fake.commands)

            ctrl.reset_gpu_clocks(default_power_limit_w=180)
            self.assertIn(["nvidia-smi", "-rgc"], fake.commands)
            self.assertIn(["nvidia-smi", "-rmc"], fake.commands)
            self.assertIn(["nvidia-smi", "-pl", "180"], fake.commands)

            state = WatchdogState(
                mode=MinerMode.PAUSED_THERMAL,
                thermal_trip_timestamps=[100.0, 200.0],
                last_reason="hot",
                updated_at=200.0,
            )
            ctrl.save_state(state)
            loaded = ctrl.load_state()
            self.assertEqual(loaded.mode, MinerMode.PAUSED_THERMAL)
            self.assertEqual(loaded.thermal_trip_timestamps, [100.0, 200.0])

    def test_host_controller_locks_and_resets_memory_clock_and_tolerates_unsupported_lmc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            fake = FakeRunner()
            ctrl = HostController("gpu-miner.service", state_path, runner=fake)

            ok = ctrl.apply_mining_tuning(
                power_limit_w=150, min_clock_mhz=300, lock_clock_mhz=2000, lock_mem_clock_mhz=810
            )
            self.assertTrue(ok)
            self.assertIn(["nvidia-smi", "-lmc", "810,810"], fake.commands)

            fake.commands.clear()
            ok2 = ctrl.apply_mining_tuning(
                power_limit_w=150, min_clock_mhz=300, lock_clock_mhz=2000, lock_mem_clock_mhz=None
            )
            self.assertTrue(ok2)
            self.assertIn(["nvidia-smi", "-rmc"], fake.commands)
            self.assertFalse(any("-lmc" in c for c in fake.commands))

            # Unsupported -lmc (rc=1) must remain non-fatal when -pm/-pl/-lgc succeed (RF1)
            def lmc_fail_runner(cmd: list[str], timeout: int = 10) -> tuple[int, str, str]:
                if "-lmc" in cmd:
                    return (1, "", "Setting memory clocks is not supported")
                return (0, "", "")

            ctrl_fail = HostController("gpu-miner.service", state_path, runner=lmc_fail_runner)
            self.assertTrue(
                ctrl_fail.apply_mining_tuning(
                    power_limit_w=150, min_clock_mhz=300, lock_clock_mhz=2000, lock_mem_clock_mhz=810
                )
            )

    def test_watchdog_shutdown_always_stops_miner_and_resets_clocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake = FakeRunner()
            ctrl = HostController(
                miner_service="gpu-miner.service",
                state_file=Path(tmp) / "state.json",
                runner=fake,
            )
            notifier = TelegramNotifier("", "", 300)
            runner = WatchdogRunner(cfg=CFG, controller=ctrl, notifier=notifier)
            runner.shutdown(reason="SIGTERM")

            self.assertIn(["systemctl", "stop", "gpu-miner.service"], fake.commands)
            self.assertIn(["nvidia-smi", "-rgc"], fake.commands)
            self.assertIn(["nvidia-smi", "-pl", "180"], fake.commands)

    def test_default_command_runner_catches_oserror_and_timeout(self) -> None:
        rc, _, err = default_command_runner(["/nonexistent/binary/minner_test"])
        self.assertNotEqual(rc, 0)
        self.assertTrue(len(err) > 0)

    def test_is_miner_running_inactive_does_not_log_warning(self) -> None:
        def inactive_runner(cmd: list[str], timeout: int = 10) -> tuple[int, str, str]:
            return (3, "", "")

        with tempfile.TemporaryDirectory() as tmp:
            ctrl = HostController("gpu-miner.service", Path(tmp) / "state.json", runner=inactive_runner)
            with self.assertNoLogs("minner.controller", level="WARNING"):
                self.assertFalse(ctrl.is_miner_running())

    def test_watchdog_step_reloads_notifier_writes_miner_env_and_resets_clocks_on_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                (REPO_ROOT / "config" / "config.example.toml").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            secrets_path = Path(tmp) / "secrets.env"
            secrets_path.write_text(
                "MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n"
                "TELEGRAM_BOT_TOKEN=tok:123\nTELEGRAM_CHAT_ID=456\n",
                encoding="utf-8",
            )
            miner_env_path = Path(tmp) / "miner.env"
            miner_env_path.write_text("RIGEL_ARGS=-u krxXXXXXX\n", encoding="utf-8")
            state_path = Path(tmp) / "state.json"

            sent_alerts: list[str] = []
            commands: list[list[str]] = []

            def fail_start_runner(cmd: list[str], timeout: int = 10) -> tuple[int, str, str]:
                commands.append(cmd)
                if cmd[:3] == ["systemctl", "is-active", "--quiet"]:
                    return (3, "", "")
                if cmd[:2] == ["systemctl", "start"]:
                    return (1, "", "failed")
                return (0, "", "")

            ctrl = HostController("gpu-miner.service", state_path, runner=fail_start_runner)
            ctrl.save_state(WatchdogState(mode=MinerMode.STOPPED))
            notifier = TelegramNotifier("", "", 300, transport=lambda u, p: sent_alerts.append(u))
            runner = WatchdogRunner(
                cfg=CFG,
                controller=ctrl,
                notifier=notifier,
                config_path=cfg_path,
                secrets_path=secrets_path,
                miner_env_path=miner_env_path,
            )

            safe_gpu = GpuMetrics(50.0, 100.0, 2000, 1500, 16311, 0, 1500)
            safe_nvme = NvmeTemps(46.0, 76.0, "/sys/class/hwmon/hwmon1")

            with (
                patch("minner.watchdog.read_gpu_metrics", return_value=safe_gpu),
                patch("minner.watchdog.read_nvme_temps", return_value=safe_nvme),
                patch("minner.watchdog.read_recent_hashrate", return_value="0.0 MH/s"),
            ):
                runner.step(now_ts=1000.0)

            # 1. Stale miner.env was regenerated with real wallet before start_miner
            self.assertIn("krx9a8b7c6d", miner_env_path.read_text(encoding="utf-8"))
            self.assertNotIn("krxXXXXXX", miner_env_path.read_text(encoding="utf-8"))
            # 2. Notifier reloaded credentials from secrets.env and sent start_failed alert
            self.assertTrue(notifier.enabled)
            self.assertEqual(len(sent_alerts), 1)
            # 3. Failed start_miner rolled back locked GPU clocks immediately
            self.assertIn(["nvidia-smi", "-rgc"], commands)
            self.assertIn(["nvidia-smi", "-pl", "180"], commands)

    def test_watchdog_zero_hashrate_alerts_on_zero_string_and_crash_loop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sent_keys: list[str] = []
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                (REPO_ROOT / "config" / "config.example.toml").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            secrets_path = Path(tmp) / "secrets.env"
            secrets_path.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            miner_env_path = Path(tmp) / "miner.env"
            state_path = Path(tmp) / "state.json"

            # Simulate crash-loop: is-active returns 3, start returns 0
            def crash_loop_runner(cmd: list[str], timeout: int = 10) -> tuple[int, str, str]:
                if cmd[:3] == ["systemctl", "is-active", "--quiet"]:
                    return (3, "", "")
                return (0, "", "")

            ctrl = HostController("gpu-miner.service", state_path, runner=crash_loop_runner)
            ctrl.save_state(WatchdogState(mode=MinerMode.MINING))

            class SpyNotifier(TelegramNotifier):
                def send(self, event_key: str, text: str, now_ts: float | None = None) -> bool:
                    sent_keys.append(event_key)
                    return True

            runner = WatchdogRunner(
                cfg=load_config(cfg_path, secrets_path),
                controller=ctrl,
                notifier=SpyNotifier("t", "c", 300),
                config_path=cfg_path,
                secrets_path=secrets_path,
                miner_env_path=miner_env_path,
            )

            safe_gpu = GpuMetrics(50.0, 100.0, 2000, 1500, 16311, 0, 1500)
            safe_nvme = NvmeTemps(46.0, 76.0, "/sys/class/hwmon/hwmon1")

            with (
                patch("minner.watchdog.read_gpu_metrics", return_value=safe_gpu),
                patch("minner.watchdog.read_nvme_temps", return_value=safe_nvme),
                patch("minner.watchdog.read_recent_hashrate", return_value="0.0 MH/s"),
            ):
                runner.step(now_ts=1000.0)
                runner.step(now_ts=1200.0)
                runner.step(now_ts=1305.0)

            self.assertIn("zero_hashrate", sent_keys)

    def test_zero_hashrate_auto_restarts_miner_and_respects_hourly_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sent_messages: list[tuple[str, str]] = []
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                (REPO_ROOT / "config" / "config.example.toml").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            secrets_path = Path(tmp) / "secrets.env"
            secrets_path.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            miner_env_path = Path(tmp) / "miner.env"
            state_path = Path(tmp) / "state.json"

            commands: list[list[str]] = []

            def active_runner(cmd: list[str], timeout: int = 10) -> tuple[int, str, str]:
                commands.append(cmd)
                return (0, "", "")

            ctrl = HostController("gpu-miner.service", state_path, runner=active_runner)
            ctrl.save_state(WatchdogState(mode=MinerMode.MINING))

            class SpyNotifier(TelegramNotifier):
                def send(self, event_key: str, text: str, now_ts: float | None = None, **_kw: object) -> bool:
                    sent_messages.append((event_key, text))
                    return True

            runner = WatchdogRunner(
                cfg=load_config(cfg_path, secrets_path),
                controller=ctrl,
                notifier=SpyNotifier("t", "c", 0),
                config_path=cfg_path,
                secrets_path=secrets_path,
                miner_env_path=miner_env_path,
            )
            safe_gpu = GpuMetrics(50.0, 100.0, 2000, 1500, 16311, 0, 1500)
            safe_nvme = NvmeTemps(46.0, 76.0, "/sys/class/hwmon/hwmon1")

            with (
                patch("minner.watchdog.read_gpu_metrics", return_value=safe_gpu),
                patch("minner.watchdog.read_nvme_temps", return_value=safe_nvme),
                patch("minner.watchdog.read_recent_hashrate", return_value="0.0 TH/s"),
            ):
                # Trigger 3 stalls spaced >300s apart within 1 hour -> exactly 3 restarts
                runner.step(now_ts=1000.0)
                runner.step(now_ts=1305.0)
                runner.step(now_ts=1610.0)
                runner.step(now_ts=1915.0)
                # 4th stall within same 1h window -> MUST NOT restart again (RF4)
                runner.step(now_ts=2220.0)

            stop_count = commands.count(["systemctl", "stop", "gpu-miner.service"])
            start_count = commands.count(["systemctl", "start", "gpu-miner.service"])
            self.assertEqual(stop_count, 3)
            self.assertEqual(start_count, 3)
            self.assertTrue(any("khởi động lại" in msg.lower() for _, msg in sent_messages))
            self.assertTrue(any("3/3" in msg for _, msg in sent_messages))

    def test_zero_hashrate_auto_restart_disabled_alerts_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sent_keys: list[str] = []
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                (REPO_ROOT / "config" / "config.example.toml")
                .read_text(encoding="utf-8")
                .replace("zero_hashrate_auto_restart = true", "zero_hashrate_auto_restart = false"),
                encoding="utf-8",
            )
            secrets_path = Path(tmp) / "secrets.env"
            secrets_path.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            miner_env_path = Path(tmp) / "miner.env"
            state_path = Path(tmp) / "state.json"

            commands: list[list[str]] = []
            ctrl = HostController(
                "gpu-miner.service",
                state_path,
                runner=lambda cmd, t=10: (commands.append(cmd) or (0, "", "")),
            )
            ctrl.save_state(WatchdogState(mode=MinerMode.MINING))

            class SpyNotifier(TelegramNotifier):
                def send(self, event_key: str, text: str, now_ts: float | None = None, **_kw: object) -> bool:
                    sent_keys.append(event_key)
                    return True

            runner = WatchdogRunner(
                cfg=load_config(cfg_path, secrets_path),
                controller=ctrl,
                notifier=SpyNotifier("t", "c", 0),
                config_path=cfg_path,
                secrets_path=secrets_path,
                miner_env_path=miner_env_path,
            )
            safe_gpu = GpuMetrics(50.0, 100.0, 2000, 1500, 16311, 0, 1500)
            safe_nvme = NvmeTemps(46.0, 76.0, "/sys/class/hwmon/hwmon1")

            with (
                patch("minner.watchdog.read_gpu_metrics", return_value=safe_gpu),
                patch("minner.watchdog.read_nvme_temps", return_value=safe_nvme),
                patch("minner.watchdog.read_recent_hashrate", return_value="0.0 TH/s"),
            ):
                runner.step(now_ts=1000.0)
                runner.step(now_ts=1305.0)

            self.assertIn("zero_hashrate", sent_keys)
            self.assertNotIn(["systemctl", "stop", "gpu-miner.service"], commands)

    def test_watchdog_executes_action_retune_live_without_restarting_miner(self) -> None:
        from minner.telemetry import GpuHardwareInfo

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                (REPO_ROOT / "config" / "config.example.toml")
                .read_text(encoding="utf-8")
                .replace("lock_core_clock_mhz = 2000", "lock_core_clock_mhz = 2700")
                .replace("power_limit_w = 150", "power_limit_w = 160")
                .replace("gpu_stop_c = 72.0", "gpu_stop_c = 78.0")
                .replace("gpu_resume_c = 60.0", "gpu_resume_c = 66.0"),
                encoding="utf-8",
            )
            secrets_path = Path(tmp) / "secrets.env"
            secrets_path.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            miner_env_path = Path(tmp) / "miner.env"
            state_path = Path(tmp) / "state.json"

            commands: list[list[str]] = []

            def active_runner(cmd: list[str], timeout: int = 10) -> tuple[int, str, str]:
                commands.append(cmd)
                return (0, "", "")

            ctrl = HostController("gpu-miner.service", state_path, runner=active_runner)
            ctrl.save_state(WatchdogState(mode=MinerMode.MINING))
            runner = WatchdogRunner(
                cfg=load_config(cfg_path, secrets_path),
                controller=ctrl,
                notifier=TelegramNotifier("", "", 300),
                config_path=cfg_path,
                secrets_path=secrets_path,
                miner_env_path=miner_env_path,
            )

            hw_5060 = GpuHardwareInfo("NVIDIA GeForce RTX 5060 Ti", 150, 180, 198, 3090, 16311)
            warm_gpu = GpuMetrics(76.5, 130.0, 2700, 1500, 16311, 0, 1500)
            safe_nvme = NvmeTemps(48.0, 76.0, "/sys/class/hwmon/hwmon1")

            with (
                patch("minner.watchdog.read_gpu_hardware_info", return_value=hw_5060),
                patch("minner.watchdog.read_gpu_metrics", return_value=warm_gpu),
                patch("minner.watchdog.read_nvme_temps", return_value=safe_nvme),
                patch("minner.watchdog.read_recent_hashrate", return_value="94.0 TH/s"),
            ):
                runner.step(now_ts=1000.0)
                runner.step(now_ts=1025.0)

            self.assertEqual(ctrl.load_state().thermal_step_offset, -1)
            self.assertIn(["nvidia-smi", "-lgc", "300,2550"], commands)
            self.assertIn(["nvidia-smi", "-pl", "150"], commands)
            self.assertIn(["nvidia-smi", "-rmc"], commands)
            self.assertFalse(any("-lmc" in c for c in commands))
            self.assertNotIn(["systemctl", "stop", "gpu-miner.service"], commands)
            self.assertNotIn(["systemctl", "start", "gpu-miner.service"], commands)

    def test_watchdog_auto_profit_switch_only_runs_while_mining_and_notifies(self) -> None:
        from minner.earnings import CoinProfitability, TopCoinsReport
        from minner.telemetry import GpuHardwareInfo

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                (REPO_ROOT / "config" / "config.example.toml")
                .read_text(encoding="utf-8")
                .replace("auto_switch_enabled = false", "auto_switch_enabled = true")
                .replace("check_interval_seconds = 1800", "check_interval_seconds = 60"),
                encoding="utf-8",
            )
            secrets_path = Path(tmp) / "secrets.env"
            secrets_path.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            miner_env_path = Path(tmp) / "miner.env"
            state_path = Path(tmp) / "state.json"

            sent_keys: list[str] = []

            class SpyNotifier(TelegramNotifier):
                def send(self, event_key: str, text: str, now_ts: float | None = None, **_kw: object) -> bool:
                    sent_keys.append(event_key)
                    return True

            ctrl = HostController("gpu-miner.service", state_path, runner=FakeRunner())
            # 1. While PAUSED_MANUAL -> must NEVER auto-switch
            ctrl.save_state(WatchdogState(mode=MinerMode.PAUSED_MANUAL))
            runner = WatchdogRunner(
                cfg=load_config(cfg_path, secrets_path),
                controller=ctrl,
                notifier=SpyNotifier("t", "c", 0),
                config_path=cfg_path,
                secrets_path=secrets_path,
                miner_env_path=miner_env_path,
            )

            hw_5060 = GpuHardwareInfo("NVIDIA GeForce RTX 5060 Ti", 150, 180, 198, 3090, 16311)
            safe_gpu = GpuMetrics(55.0, 100.0, 2000, 1500, 16311, 0, 1500)
            safe_nvme = NvmeTemps(46.0, 75.0, "/sys/class/hwmon/hwmon1")

            fake_report = TopCoinsReport(
                gpu_name="RTX 5060 Ti",
                usd_to_vnd=25500.0,
                coins=[
                    CoinProfitability(
                        1, "kryptex_qtc_sg", "qtc", "Quantus (QTC)", "krig", "quantus",
                        2.0, "360 MH/s", False, 1.0, 2.0, 60.0, False,
                        est_daily_net_usd=2.0, est_monthly_net_usd=60.0,
                    ),
                    CoinProfitability(
                        2, "kryptex_prl_sg", "prl", "Pearl (PRL)", "krig", "pearl",
                        1.0, "94 TH/s", True, 1.0, 1.0, 30.0, True,
                        est_daily_net_usd=1.0, est_monthly_net_usd=30.0,
                    ),
                ],
            )

            with (
                patch("minner.watchdog.read_gpu_hardware_info", return_value=hw_5060),
                patch("minner.watchdog.read_gpu_metrics", return_value=safe_gpu),
                patch("minner.watchdog.read_nvme_temps", return_value=safe_nvme),
                patch("minner.watchdog.read_recent_hashrate", return_value="94.0 TH/s"),
                patch("minner.watchdog.fetch_top_profitable_coins", return_value=fake_report),
            ):
                runner.step(now_ts=10000.0)
                runner.step(now_ts=10100.0)
                self.assertEqual(load_config(cfg_path, secrets_path).active_profile, "kryptex_prl_sg")

                # 2. Switch to MINING -> check #1 sets pending_hits=1; check #2 (>=60s later) executes switch!
                ctrl.save_state(WatchdogState(mode=MinerMode.MINING))
                runner.step(now_ts=10200.0)
                self.assertEqual(load_config(cfg_path, secrets_path).active_profile, "kryptex_prl_sg")
                self.assertEqual(ctrl.load_state().pending_switch_hits, 1)

                runner.step(now_ts=10270.0)
                self.assertEqual(load_config(cfg_path, secrets_path).active_profile, "kryptex_qtc_sg")
                self.assertEqual(ctrl.load_state().last_profit_switch_at, 10270.0)
                self.assertEqual(ctrl.load_state().pending_switch_hits, 0)
                self.assertIn("auto_profit_switch", sent_keys)

    def test_auto_profit_switch_aborts_atomically_if_paused_or_disabled_during_api_fetch(self) -> None:
        from minner.cli import cmd_set_auto_switch
        from minner.earnings import CoinProfitability, TopCoinsReport
        from minner.telemetry import GpuHardwareInfo

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                (REPO_ROOT / "config" / "config.example.toml")
                .read_text(encoding="utf-8")
                .replace("auto_switch_enabled = false", "auto_switch_enabled = true")
                .replace("check_interval_seconds = 1800", "check_interval_seconds = 60")
                .replace("confirm_checks = 2", "confirm_checks = 1"),
                encoding="utf-8",
            )
            secrets_path = Path(tmp) / "secrets.env"
            secrets_path.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            miner_env_path = Path(tmp) / "miner.env"
            state_path = Path(tmp) / "state.json"

            sent_keys: list[str] = []

            class SpyNotifier(TelegramNotifier):
                def send(self, event_key: str, text: str, now_ts: float | None = None, **_kw: object) -> bool:
                    sent_keys.append(event_key)
                    return True

            ctrl = HostController("gpu-miner.service", state_path, runner=FakeRunner())
            ctrl.save_state(WatchdogState(mode=MinerMode.MINING))
            runner = WatchdogRunner(
                cfg=load_config(cfg_path, secrets_path),
                controller=ctrl,
                notifier=SpyNotifier("t", "c", 0),
                config_path=cfg_path,
                secrets_path=secrets_path,
                miner_env_path=miner_env_path,
            )
            hw_5060 = GpuHardwareInfo("NVIDIA GeForce RTX 5060 Ti", 150, 180, 198, 3090, 16311)
            safe_gpu = GpuMetrics(55.0, 100.0, 2000, 1500, 16311, 0, 1500)
            safe_nvme = NvmeTemps(46.0, 75.0, "/sys/class/hwmon/hwmon1")

            fake_report = TopCoinsReport(
                gpu_name="RTX 5060 Ti",
                usd_to_vnd=25500.0,
                coins=[
                    CoinProfitability(
                        1, "kryptex_qtc_sg", "qtc", "Quantus (QTC)", "krig", "quantus",
                        2.0, "360 MH/s", False, 1.0, 2.0, 60.0, False,
                        est_daily_net_usd=2.0, est_monthly_net_usd=60.0,
                    ),
                    CoinProfitability(
                        2, "kryptex_prl_sg", "prl", "Pearl (PRL)", "krig", "pearl",
                        1.0, "94 TH/s", True, 1.0, 1.0, 30.0, True,
                        est_daily_net_usd=1.0, est_monthly_net_usd=30.0,
                    ),
                ],
            )

            # Simulate operator disabling auto-switch concurrently DURING the Kryptex HTTP API fetch
            def racing_fetch(*_a, **_kw):
                cmd_set_auto_switch(cfg_path, secrets_path, enabled=False)
                return fake_report

            with (
                patch("minner.watchdog.read_gpu_hardware_info", return_value=hw_5060),
                patch("minner.watchdog.read_gpu_metrics", return_value=safe_gpu),
                patch("minner.watchdog.read_nvme_temps", return_value=safe_nvme),
                patch("minner.watchdog.read_recent_hashrate", return_value="94.0 TH/s"),
                patch("minner.watchdog.fetch_top_profitable_coins", side_effect=racing_fetch),
            ):
                runner.step(now_ts=10000.0)

            self.assertEqual(load_config(cfg_path, secrets_path).active_profile, "kryptex_prl_sg")
            self.assertNotIn("auto_profit_switch", sent_keys)

    def test_zero_hashrate_aborts_without_burning_budget_when_paused_before_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sent_messages: list[tuple[str, str]] = []
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                (REPO_ROOT / "config" / "config.example.toml").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            secrets_path = Path(tmp) / "secrets.env"
            secrets_path.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            ctrl = HostController("gpu-miner.service", Path(tmp) / "state.json", runner=FakeRunner())
            ctrl.save_state(WatchdogState(mode=MinerMode.PAUSED_MANUAL))

            class SpyNotifier(TelegramNotifier):
                def send(self, event_key: str, text: str, now_ts: float | None = None, **_kw: object) -> bool:
                    sent_messages.append((event_key, text))
                    return True

            runner = WatchdogRunner(
                cfg=load_config(cfg_path, secrets_path),
                controller=ctrl,
                notifier=SpyNotifier("t", "c", 0),
                config_path=cfg_path,
                secrets_path=secrets_path,
                miner_env_path=Path(tmp) / "miner.env",
            )
            runner._missing_hashrate_since = 1000.0
            with patch("minner.watchdog.read_recent_hashrate", return_value="0.0 TH/s"):
                runner._check_zero_hashrate(1305.0)

            self.assertEqual(runner._zero_hashrate_restart_timestamps, [])
            self.assertEqual(sent_messages, [])

    def test_benchmark_not_poisoned_by_retune_and_autoswitch_skips_while_stepped_down(self) -> None:
        from minner.benchmarks import BenchmarkStore
        from minner.telemetry import GpuHardwareInfo

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                (REPO_ROOT / "config" / "config.example.toml")
                .read_text(encoding="utf-8")
                .replace("lock_core_clock_mhz = 2000", "lock_core_clock_mhz = 2700")
                .replace("power_limit_w = 150", "power_limit_w = 160")
                .replace("gpu_stop_c = 72.0", "gpu_stop_c = 78.0")
                .replace("gpu_resume_c = 60.0", "gpu_resume_c = 66.0")
                .replace("auto_switch_enabled = false", "auto_switch_enabled = true")
                .replace("check_interval_seconds = 1800", "check_interval_seconds = 60"),
                encoding="utf-8",
            )
            secrets_path = Path(tmp) / "secrets.env"
            secrets_path.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            state_path = Path(tmp) / "state.json"
            ctrl = HostController("gpu-miner.service", state_path, runner=FakeRunner())
            ctrl.save_state(WatchdogState(mode=MinerMode.MINING))
            runner = WatchdogRunner(
                cfg=load_config(cfg_path, secrets_path),
                controller=ctrl,
                notifier=TelegramNotifier("", "", 0),
                config_path=cfg_path,
                secrets_path=secrets_path,
                miner_env_path=Path(tmp) / "miner.env",
            )
            hw_5060 = GpuHardwareInfo("NVIDIA GeForce RTX 5060 Ti", 150, 180, 198, 3090, 16311)
            warm_gpu = GpuMetrics(76.5, 130.0, 2700, 1500, 16311, 0, 1500)
            safe_nvme = NvmeTemps(48.0, 76.0, "/sys/class/hwmon/hwmon1")

            fetch_calls = 0

            def spy_fetch(*_a, **_kw):
                from minner.earnings import TopCoinsReport

                nonlocal fetch_calls
                fetch_calls += 1
                return TopCoinsReport(gpu_name="RTX 5060 Ti", usd_to_vnd=25500.0, coins=[])

            with (
                patch("minner.watchdog.read_gpu_hardware_info", return_value=hw_5060),
                patch("minner.watchdog.read_gpu_metrics", return_value=warm_gpu),
                patch("minner.watchdog.read_nvme_temps", return_value=safe_nvme),
                patch("minner.watchdog.read_recent_hashrate", return_value="95.0 TH/s"),
                patch("minner.watchdog.fetch_top_profitable_coins", side_effect=spy_fetch),
            ):
                # Warm up > 120s at 2700 MHz, then trigger soft step-down to 2550 MHz
                runner.step(now_ts=1000.0)
                runner._mining_started_at = 800.0  # already warmed up at 2700 MHz
                runner._last_profit_check_at = 1000.0
                runner.step(now_ts=1025.0)  # triggers RETUNE -> offset=-1 (2550 MHz)
                bms = BenchmarkStore(state_path.parent / "benchmarks.json").load()
                # Old 2700 MHz (130W / 95 TH/s) reading must NOT be written under 2550 MHz key!
                self.assertNotIn("kryptex_prl_sg@2550:default", bms)
                # While stepped down (offset=-1), auto-profit-switch must skip API evaluation
                fetch_calls = 0
                runner.step(now_ts=1200.0)
                self.assertEqual(fetch_calls, 0)

    def test_controller_applies_and_resets_nvml_oc_offsets_and_blocks_mem_oc_with_low_mem_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            oc_calls: list[tuple[int, int]] = []
            ctrl = HostController(
                "gpu-miner.service",
                Path(tmp) / "state.json",
                runner=FakeRunner(),
                nvml_applier=lambda c, m: (oc_calls.append((c, m)) or (True, "ok")),
            )
            ok = ctrl.apply_mining_tuning(
                150, 300, 2700, lock_mem_clock_mhz=None, core_offset_mhz=200, mem_offset_mhz=1000
            )
            self.assertTrue(ok)
            self.assertEqual(oc_calls[-1], (200, 1000))

            # When low mem clock (810 MHz) is active, mem_offset_mhz must be forced to 0
            ctrl.apply_mining_tuning(
                150, 300, 2700, lock_mem_clock_mhz=810, core_offset_mhz=200, mem_offset_mhz=1000
            )
            self.assertEqual(oc_calls[-1], (200, 0))

            # reset_gpu_clocks ALWAYS resets NVML offsets to (0, 0)
            ctrl.reset_gpu_clocks(default_power_limit_w=180)
            self.assertEqual(oc_calls[-1], (0, 0))

            # Non-fatal if NVML fails
            ctrl_fail = HostController(
                "gpu-miner.service",
                Path(tmp) / "state2.json",
                runner=FakeRunner(),
                nvml_applier=lambda c, m: (False, "Not supported"),
            )
            self.assertTrue(
                ctrl_fail.apply_mining_tuning(
                    150, 300, 2700, core_offset_mhz=150, mem_offset_mhz=500
                )
            )

    def test_watchdog_drops_oc_on_thermal_step_down_and_auto_disables_on_locked_thermal(self) -> None:
        from minner.telemetry import GpuHardwareInfo

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                (REPO_ROOT / "config" / "config.example.toml")
                .read_text(encoding="utf-8")
                .replace("lock_core_clock_mhz = 2000", "lock_core_clock_mhz = 2700")
                .replace("power_limit_w = 150", "power_limit_w = 160")
                .replace("gpu_stop_c = 72.0", "gpu_stop_c = 78.0")
                .replace("gpu_resume_c = 60.0", "gpu_resume_c = 66.0")
                .replace("oc_offset_enabled = false", "oc_offset_enabled = true")
                .replace("core_clock_offset_mhz = 0", "core_clock_offset_mhz = 200")
                .replace("mem_clock_offset_mhz = 0", "mem_clock_offset_mhz = 1000"),
                encoding="utf-8",
            )
            secrets_path = Path(tmp) / "secrets.env"
            secrets_path.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            state_path = Path(tmp) / "state.json"

            oc_calls: list[tuple[int, int]] = []
            ctrl = HostController(
                "gpu-miner.service",
                state_path,
                runner=FakeRunner(),
                nvml_applier=lambda c, m: (oc_calls.append((c, m)) or (True, "ok")),
            )
            ctrl.save_state(WatchdogState(mode=MinerMode.MINING))
            runner = WatchdogRunner(
                cfg=load_config(cfg_path, secrets_path),
                controller=ctrl,
                notifier=TelegramNotifier("", "", 0),
                config_path=cfg_path,
                secrets_path=secrets_path,
                miner_env_path=Path(tmp) / "miner.env",
            )
            hw_5060 = GpuHardwareInfo("NVIDIA GeForce RTX 5060 Ti", 150, 180, 198, 3090, 16311)
            warm_gpu = GpuMetrics(76.5, 140.0, 2700, 1500, 16311, 0, 1500)
            hot_gpu = GpuMetrics(79.0, 145.0, 2700, 1500, 16311, 0, 1500)
            safe_nvme = NvmeTemps(48.0, 76.0, "/sys/class/hwmon/hwmon1")

            with (
                patch("minner.nvml_oc.OC_FEATURE_ENABLED", True),
                patch("minner.watchdog.read_gpu_hardware_info", return_value=hw_5060),
                patch("minner.watchdog.read_gpu_metrics", return_value=warm_gpu),
                patch("minner.watchdog.read_nvme_temps", return_value=safe_nvme),
                patch("minner.watchdog.read_recent_hashrate", return_value="95.0 TH/s"),
            ):
                runner.step(now_ts=1000.0)
                runner.step(now_ts=1025.0)
            # Soft step-down dropped NVML OC offsets to (0, 0) live
            self.assertEqual(oc_calls[-1], (0, 0))

            # 3rd thermal trip -> LOCKED_THERMAL must auto-disable oc_offset_enabled in config.toml
            ctrl.save_state(
                WatchdogState(mode=MinerMode.MINING, thermal_trip_timestamps=[1000.0, 1100.0])
            )
            with (
                patch("minner.nvml_oc.OC_FEATURE_ENABLED", True),
                patch("minner.watchdog.read_gpu_hardware_info", return_value=hw_5060),
                patch("minner.watchdog.read_gpu_metrics", return_value=hot_gpu),
                patch("minner.watchdog.read_nvme_temps", return_value=safe_nvme),
                patch("minner.watchdog.read_recent_hashrate", return_value="95.0 TH/s"),
            ):
                runner.step(now_ts=1200.0)
            self.assertEqual(ctrl.load_state().mode, MinerMode.LOCKED_THERMAL)
            self.assertFalse(load_config(cfg_path, secrets_path).gpu.oc_offset_enabled)
            self.assertEqual(oc_calls[-1], (0, 0))

    def test_consecutive_thermal_step_downs_each_deliver_telegram_alert_within_cooldown(self) -> None:
        import json
        from minner.telemetry import GpuHardwareInfo

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                (REPO_ROOT / "config" / "config.example.toml")
                .read_text(encoding="utf-8")
                .replace("lock_core_clock_mhz = 2000", "lock_core_clock_mhz = 2700")
                .replace("power_limit_w = 150", "power_limit_w = 160")
                .replace("gpu_stop_c = 72.0", "gpu_stop_c = 78.0")
                .replace("gpu_resume_c = 60.0", "gpu_resume_c = 66.0"),
                encoding="utf-8",
            )
            secrets_path = Path(tmp) / "secrets.env"
            secrets_path.write_text(
                "MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n"
                "TELEGRAM_BOT_TOKEN=123:TEST\nTELEGRAM_CHAT_ID=777888\n",
                encoding="utf-8",
            )
            ctrl = HostController("gpu-miner.service", Path(tmp) / "state.json", runner=FakeRunner())
            ctrl.save_state(WatchdogState(mode=MinerMode.MINING))

            sent_texts: list[str] = []

            def fake_transport(_url: str, payload: bytes) -> None:
                sent_texts.append(json.loads(payload.decode("utf-8"))["text"])

            notifier = TelegramNotifier("123:TEST", "777888", cooldown_seconds=300, transport=fake_transport)
            runner = WatchdogRunner(
                cfg=load_config(cfg_path, secrets_path),
                controller=ctrl,
                notifier=notifier,
                config_path=cfg_path,
                secrets_path=secrets_path,
                miner_env_path=Path(tmp) / "miner.env",
            )
            hw_5060 = GpuHardwareInfo("NVIDIA GeForce RTX 5060 Ti", 150, 180, 198, 3090, 16311)
            warm_gpu = GpuMetrics(76.5, 130.0, 2700, 1500, 16311, 0, 1500)
            safe_nvme = NvmeTemps(48.0, 76.0, "/sys/class/hwmon/hwmon1")

            with (
                patch("minner.watchdog.read_gpu_hardware_info", return_value=hw_5060),
                patch("minner.watchdog.read_gpu_metrics", return_value=warm_gpu),
                patch("minner.watchdog.read_nvme_temps", return_value=safe_nvme),
                patch("minner.watchdog.read_recent_hashrate", return_value="94.0 TH/s"),
            ):
                # Step-down #1: 2700 -> 2550 MHz at t=1025
                runner.step(now_ts=1000.0)
                runner.step(now_ts=1025.0)
                # Step-down #2: 2550 -> 2400 MHz at t=1060 (only 35s later, well inside 300s cooldown!)
                runner.step(now_ts=1035.0)
                runner.step(now_ts=1060.0)

            self.assertEqual(len(sent_texts), 2)
            self.assertIn("2550 MHz", sent_texts[0])
            self.assertIn("2400 MHz", sent_texts[1])


if __name__ == "__main__":
    unittest.main()
