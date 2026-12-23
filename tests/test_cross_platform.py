from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from minner.cli import cmd_set_clock, cmd_switch, render_miner_env
from minner.config import load_config, validate_live_config
from minner.controller import WindowsHostController, create_controller
from minner.gpu_tiers import get_tiers_for_gpu, resolve_tier_for_clock
from minner.notifier import TelegramNotifier
from minner.platform_paths import default_paths_for_platform, is_windows
from minner.policy import MinerMode, WatchdogState
from minner.telegram_bot import TelegramBotHandler
from minner.telemetry import (
    GpuHardwareInfo,
    GpuMetrics,
    NvmeTemps,
    parse_gpu_hardware_csv,
    parse_windows_nvme_temp_output,
    read_recent_hashrate,
)
from minner.watchdog import WatchdogRunner


REPO_ROOT = Path(__file__).resolve().parent.parent
WIN_RTX3060_CONFIG = REPO_ROOT / "config" / "config.windows.rtx3060.example.toml"


class TestCrossPlatform(unittest.TestCase):
    def test_platform_paths_linux_and_windows(self) -> None:
        self.assertTrue(is_windows("win32"))
        self.assertFalse(is_windows("linux"))

        lin = default_paths_for_platform("linux")
        self.assertEqual(lin.config_file, Path("/etc/gpu-miner/config.toml"))
        self.assertEqual(lin.rigel_binary, Path("/opt/gpu-miner/rigel/rigel"))

        win = default_paths_for_platform("win32")
        self.assertIn("ProgramData", str(win.config_file))
        self.assertTrue(str(win.rigel_binary).endswith("rigel.exe"))
        self.assertTrue(str(win.krig_binary).endswith("krig-miner.exe"))
        self.assertTrue(str(win.miner_log_file).endswith("miner.log"))

    def test_parse_gpu_hardware_csv_and_rtx3060_vs_5060ti_tiers(self) -> None:
        hw_3060 = parse_gpu_hardware_csv("NVIDIA GeForce RTX 3060, 100.00, 170.00, 185.00, 2100, 12288")
        self.assertEqual(hw_3060.name, "NVIDIA GeForce RTX 3060")
        self.assertEqual(hw_3060.min_power_limit_w, 100)
        self.assertEqual(hw_3060.default_power_limit_w, 170)
        self.assertEqual(hw_3060.max_power_limit_w, 185)
        self.assertEqual(hw_3060.max_graphics_mhz, 2100)

        tiers_3060 = get_tiers_for_gpu(hw_3060)
        self.assertEqual(len(tiers_3060), 5)
        # RTX 3060 presets must stay below 2100 MHz and within [100, 185]W
        for t in tiers_3060:
            self.assertLessEqual(t.clock_mhz, 2000)
            self.assertGreaterEqual(t.power_limit_w, 100)
            self.assertLessEqual(t.power_limit_w, 185)

        hw_5060 = parse_gpu_hardware_csv("NVIDIA GeForce RTX 5060 Ti, 150.00, 180.00, 198.00, 3090, 16311")
        tiers_5060 = get_tiers_for_gpu(hw_5060)
        self.assertEqual([t.clock_mhz for t in tiers_5060], [2000, 2200, 2400, 2550, 2700])
        self.assertEqual(resolve_tier_for_clock(2700, hw_5060).power_limit_w, 160)
        self.assertEqual(resolve_tier_for_clock(1700, hw_3060).clock_mhz, 1700)

    def test_windows_rtx3060_example_config_validates_with_125w_power_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            secrets = Path(tmp) / "secrets.env"
            secrets.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=win-rtx3060\n", encoding="utf-8")
            cfg = load_config(WIN_RTX3060_CONFIG, secrets)
            errors = validate_live_config(cfg)
            self.assertEqual(errors, [])
            self.assertEqual(cfg.gpu.power_limit_w, 125)
            self.assertEqual(cfg.gpu.default_power_limit_w, 170)
            self.assertEqual(cfg.gpu.lock_core_clock_mhz, 1400)
            self.assertEqual(cfg.active_profile, "kryptex_prl_sg")

    def test_parse_windows_nvme_temp_and_read_log_file_hashrate(self) -> None:
        temps = parse_windows_nvme_temp_output("42\n51\n0\n")
        self.assertAlmostEqual(temps.composite_c, 51.0, places=1)
        self.assertIsNone(temps.sensor1_c)

        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "miner.log"
            log_file.write_text(
                "17:10:00 krig-miner v1.8.2\n"
                "17:10:30 Total: 54.82 TH/s shares: 2 accepted 0 stale 0 rejected\n",
                encoding="utf-8",
            )
            hr = read_recent_hashrate("gpu-miner.service", log_file=log_file)
            self.assertEqual(hr, "54.82 TH/s")

    def test_windows_controller_skips_linux_only_commands_and_manages_pid_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            commands: list[list[str]] = []

            def fake_runner(cmd: list[str], timeout: int = 10) -> tuple[int, str, str]:
                commands.append(cmd)
                return (0, "", "")

            state_path = Path(tmp) / "state.json"
            log_path = Path(tmp) / "miner.log"
            ctrl = WindowsHostController(
                miner_service="gpu-miner",
                state_file=state_path,
                log_file=log_path,
                runner=fake_runner,
            )

            ok = ctrl.apply_mining_tuning(
                power_limit_w=125, min_clock_mhz=210, lock_clock_mhz=1400, lock_mem_clock_mhz=810
            )
            self.assertTrue(ok)
            # Must NOT call Linux-only nvidia-modprobe or nvidia-smi -pm 1
            self.assertNotIn(["nvidia-modprobe", "-u", "-c=0"], commands)
            self.assertNotIn(["nvidia-smi", "-pm", "1"], commands)
            self.assertIn(["nvidia-smi", "-pl", "125"], commands)
            self.assertIn(["nvidia-smi", "-lgc", "210,1400"], commands)
            self.assertIn(["nvidia-smi", "-lmc", "810,810"], commands)

            commands.clear()
            ok_unlock = ctrl.apply_mining_tuning(
                power_limit_w=125, min_clock_mhz=210, lock_clock_mhz=1400, lock_mem_clock_mhz=None
            )
            self.assertTrue(ok_unlock)
            self.assertIn(["nvidia-smi", "-rmc"], commands)

            ctrl.reset_gpu_clocks(default_power_limit_w=170)
            self.assertIn(["nvidia-smi", "-rgc"], commands)
            self.assertIn(["nvidia-smi", "-rmc"], commands)
            self.assertIn(["nvidia-smi", "-pl", "170"], commands)

    def test_telegram_cards_display_dynamic_rtx3060_name_and_presets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(WIN_RTX3060_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
            secrets = Path(tmp) / "secrets.env"
            secrets.write_text(
                "MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=win-rtx3060\n"
                "TELEGRAM_BOT_TOKEN=123:WIN\nTELEGRAM_CHAT_ID=555666\n",
                encoding="utf-8",
            )
            miner_env = Path(tmp) / "miner.env"
            state_path = Path(tmp) / "state.json"
            ctrl = WindowsHostController("gpu-miner", state_path, Path(tmp) / "miner.log", runner=lambda c, t=10: (0, "", ""))
            ctrl.save_state(WatchdogState(mode=MinerMode.MINING))
            handler = TelegramBotHandler(cfg_path, secrets, miner_env, ctrl)

            hw_3060 = GpuHardwareInfo("NVIDIA GeForce RTX 3060", 100, 170, 185, 2100, 12288)
            gpu_3060 = GpuMetrics(61.0, 112.0, 1400, 10500, 12288, 9200, 1300)
            nvme = NvmeTemps(45.0, None, "windows-storage-counter")

            with (
                patch("minner.telegram_bot.read_gpu_hardware_info", return_value=hw_3060),
                patch("minner.telegram_bot.read_gpu_metrics", return_value=gpu_3060),
                patch("minner.telegram_bot.read_nvme_temps", return_value=nvme),
                patch("minner.telegram_bot.read_recent_hashrate", return_value="55.10 TH/s"),
            ):
                st = handler.handle_message(chat_id="555666", text="/status", now_ts=1000.0)
                assert st is not None
                self.assertIn("RTX 3060", st.text)
                self.assertIn("win-rtx3060", st.text)
                self.assertNotIn("RTX 5060 Ti", st.text)

                clk = handler.handle_callback(chat_id="555666", data="menu:clock", now_ts=1001.0)
                assert clk is not None
                kb = (clk.reply_markup or {}).get("inline_keyboard", [])
                cbs = {btn["callback_data"] for row in kb for btn in row}
                self.assertIn("clk:1400", cbs)
                self.assertIn("clk:1700", cbs)
                self.assertNotIn("clk:2700", cbs)

                # Clicking RTX 3060 Strong tier (1700 MHz) applies 150W PL, 76C GPU stop, 83C NVMe stop
                cb_1700 = handler.handle_callback(chat_id="555666", data="clk:1700", now_ts=1002.0)
                assert cb_1700 is not None
                cfg_1700 = load_config(cfg_path, secrets)
                self.assertEqual(cfg_1700.gpu.lock_core_clock_mhz, 1700)
                self.assertEqual(cfg_1700.gpu.power_limit_w, 150)
                self.assertEqual(cfg_1700.thermal.gpu_stop_c, 76.0)
                self.assertEqual(cfg_1700.thermal.gpu_resume_c, 64.0)
                self.assertEqual(cfg_1700.thermal.nvme_sensor1_stop_c, 83.0)
                self.assertEqual(cfg_1700.thermal.nvme_sensor1_resume_c, 78.0)

                # Clicking RTX 3060 High tier (1850 MHz) raises NVMe Sensor1 cutoff +1C to 84C (resume 79C)
                cb_1850 = handler.handle_callback(chat_id="555666", data="clk:1850", now_ts=1002.5)
                assert cb_1850 is not None
                cfg_1850 = load_config(cfg_path, secrets)
                self.assertEqual(cfg_1850.gpu.lock_core_clock_mhz, 1850)
                self.assertEqual(cfg_1850.thermal.nvme_sensor1_stop_c, 84.0)
                self.assertEqual(cfg_1850.thermal.nvme_sensor1_resume_c, 79.0)

                # Rejects RTX 5060 Ti clock (2700 MHz) on RTX 3060 (max 2100 MHz)
                rc_bad, msg_bad = cmd_set_clock(cfg_path, secrets, ctrl, 2700, now_ts=1003.0, hw=hw_3060)
                self.assertNotEqual(rc_bad, 0)
                self.assertIn("RTX 3060", msg_bad)

            self.assertIsInstance(
                create_controller(load_config(cfg_path, secrets), platform_name="win32"),
                WindowsHostController,
            )

    def test_windows_switch_render_env_and_watchdog_with_nvme_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_text = WIN_RTX3060_CONFIG.read_text(encoding="utf-8").replace(
                "nvme_monitoring = true",
                "nvme_monitoring = false",
            )
            cfg_path.write_text(cfg_text, encoding="utf-8")
            secrets = Path(tmp) / "secrets.env"
            secrets.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=win-rtx3060\n", encoding="utf-8")
            miner_env = Path(tmp) / "miner.env"
            state_path = Path(tmp) / "state.json"
            log_path = Path(tmp) / "miner.log"

            cfg = load_config(cfg_path, secrets)
            env_out = render_miner_env(cfg)
            self.assertIn("krig-miner.exe", env_out)
            self.assertIn("--coin pearl", env_out)

            started_calls: list[tuple[Path | None, list[str] | None]] = []

            class SpyWindowsController(WindowsHostController):
                def start_miner(
                    self,
                    binary_path: Path | None = None,
                    args: list[str] | None = None,
                ) -> bool:
                    started_calls.append((binary_path, args))
                    return True

                def is_miner_running(self) -> bool:
                    return bool(started_calls)

            ctrl = SpyWindowsController(
                miner_service="gpu-miner",
                state_file=state_path,
                log_file=log_path,
                runner=lambda c, t=10: (0, "", ""),
            )
            ctrl.save_state(WatchdogState(mode=MinerMode.STOPPED))

            runner = WatchdogRunner(
                cfg=cfg,
                controller=ctrl,
                notifier=TelegramNotifier("", "", 300),
                config_path=cfg_path,
                secrets_path=secrets,
                miner_env_path=miner_env,
            )
            gpu_3060 = GpuMetrics(58.0, 110.0, 1400, 1000, 12288, 0, 1000)
            with (
                patch("minner.watchdog.read_gpu_metrics", return_value=gpu_3060),
                patch("minner.watchdog.read_recent_hashrate", return_value="55.0 TH/s"),
            ):
                next_state = runner.step(now_ts=2000.0)

            self.assertEqual(next_state.mode, MinerMode.MINING)
            self.assertEqual(len(started_calls), 1)
            self.assertTrue(str(started_calls[0][0]).endswith("krig-miner.exe"))
            assert started_calls[0][1] is not None
            self.assertIn("pearl", started_calls[0][1])

            # Switching while MINING on Windows passes the new binary & args directly to start_miner
            rc = cmd_switch(cfg_path, secrets, miner_env, ctrl, "kryptex_erg_sg", now_ts=2010.0)
            self.assertEqual(rc, 0)
            self.assertEqual(len(started_calls), 2)
            self.assertTrue(str(started_calls[1][0]).endswith("rigel.exe"))
            assert started_calls[1][1] is not None
            self.assertIn("autolykos2", started_calls[1][1])

    def test_windows_notepad_utf8_bom_and_recycled_pid_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Windows Notepad UTF-8 BOM in config.toml and secrets.env loads cleanly
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                "\ufeff" + WIN_RTX3060_CONFIG.read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            secrets = Path(tmp) / "secrets.env"
            secrets.write_text(
                "\ufeffMINER_WALLET=krx9a8b7c6d\r\nWORKER_NAME=win-rtx3060\r\n"
                "TELEGRAM_BOT_TOKEN=999:WINTOK\r\nTELEGRAM_CHAT_ID=123456\r\n",
                encoding="utf-8",
            )
            cfg = load_config(cfg_path, secrets)
            self.assertEqual(cfg.secrets.miner_wallet, "krx9a8b7c6d")
            self.assertEqual(cfg.secrets.telegram_bot_token, "999:WINTOK")
            self.assertEqual(validate_live_config(cfg), [])

            # 2. Recycled PID belonging to svchost.exe is NOT treated as miner and NOT killed
            commands: list[list[str]] = []

            def tasklist_runner(cmd: list[str], timeout: int = 10) -> tuple[int, str, str]:
                commands.append(cmd)
                if cmd[0] == "tasklist":
                    return (0, '"svchost.exe","4321","Services","0","24,000 K"\r\n', "")
                return (0, "", "")

            state_path = Path(tmp) / "state.json"
            (Path(tmp) / "miner.pid").write_text("4321\n", encoding="utf-8")
            ctrl = WindowsHostController(
                miner_service="gpu-miner",
                state_file=state_path,
                log_file=Path(tmp) / "miner.log",
                runner=tasklist_runner,
            )
            self.assertFalse(ctrl.is_miner_running())
            ctrl.stop_miner()
            self.assertFalse(any(c[0] == "taskkill" for c in commands))

            # 3. Genuine krig-miner.exe PID IS recognized and stopped cleanly
            def miner_tasklist_runner(cmd: list[str], timeout: int = 10) -> tuple[int, str, str]:
                commands.append(cmd)
                if cmd[0] == "tasklist":
                    return (0, '"krig-miner.exe","8888","Services","0","580,000 K"\r\n', "")
                return (0, "", "")

            (Path(tmp) / "miner.pid").write_text("8888\n", encoding="utf-8")
            ctrl2 = WindowsHostController(
                miner_service="gpu-miner",
                state_file=state_path,
                log_file=Path(tmp) / "miner.log",
                runner=miner_tasklist_runner,
            )
            self.assertTrue(ctrl2.is_miner_running())
            ctrl2.stop_miner()
            self.assertIn(["taskkill", "/PID", "8888", "/T", "/F"], commands)

    def test_boot_uptime_parser_and_telegram_resume_bypasses_reboot_delay(self) -> None:
        from minner.telemetry import parse_proc_uptime

        self.assertAlmostEqual(parse_proc_uptime("527.77 7502.68\n") or 0.0, 527.77, places=2)
        self.assertIsNone(parse_proc_uptime("invalid"))

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(WIN_RTX3060_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
            secrets = Path(tmp) / "secrets.env"
            secrets.write_text(
                "MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=win-rtx3060\n"
                "TELEGRAM_BOT_TOKEN=123:WIN\nTELEGRAM_CHAT_ID=555666\n",
                encoding="utf-8",
            )
            miner_env = Path(tmp) / "miner.env"
            state_path = Path(tmp) / "state.json"
            ctrl = WindowsHostController(
                "gpu-miner", state_path, Path(tmp) / "miner.log", runner=lambda c, t=10: (0, "", "")
            )
            ctrl.save_state(
                WatchdogState(
                    mode=MinerMode.PAUSED_BOOT_DELAY,
                    last_reason="Waiting after reboot (12m 30s remaining)",
                    updated_at=10150.0,
                )
            )
            handler = TelegramBotHandler(cfg_path, secrets, miner_env, ctrl)
            hw_3060 = GpuHardwareInfo("NVIDIA GeForce RTX 3060", 100, 170, 185, 2100, 12288)
            gpu_3060 = GpuMetrics(40.0, 15.0, 210, 500, 12288, 0, 500)
            nvme = NvmeTemps(38.0, None, "windows-storage-counter")

            with (
                patch("minner.telegram_bot.read_gpu_hardware_info", return_value=hw_3060),
                patch("minner.telegram_bot.read_gpu_metrics", return_value=gpu_3060),
                patch("minner.telegram_bot.read_nvme_temps", return_value=nvme),
            ):
                st = handler.handle_message(chat_id="555666", text="/status", now_ts=10150.0)
                assert st is not None
                self.assertIn("CHỜ ỔN ĐỊNH SAU REBOOT", st.text)
                self.assertIn("12m 30s", st.text)

                res = handler.handle_callback(chat_id="555666", data="act:resume", now_ts=10155.0)
                assert res is not None
                saved = ctrl.load_state()
                self.assertEqual(saved.mode, MinerMode.STOPPED)
                self.assertEqual(saved.boot_delay_bypassed_at, 10155.0)

    def test_resolve_effective_tuning_steps_down_and_clamps_to_quiet_tier(self) -> None:
        from minner.gpu_tiers import can_step_down, resolve_effective_tuning, resolve_tier_index

        hw_5060 = GpuHardwareInfo("NVIDIA GeForce RTX 5060 Ti", 150, 180, 198, 3090, 16311)
        self.assertEqual(resolve_tier_index(2000, hw_5060), 0)
        self.assertEqual(resolve_tier_index(2700, hw_5060), 4)
        self.assertFalse(can_step_down(2000, 0, hw_5060))
        self.assertTrue(can_step_down(2700, 0, hw_5060))
        self.assertFalse(can_step_down(2700, -4, hw_5060))

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                (REPO_ROOT / "config" / "config.example.toml")
                .read_text(encoding="utf-8")
                .replace("lock_core_clock_mhz = 2000", "lock_core_clock_mhz = 2700")
                .replace("power_limit_w = 150", "power_limit_w = 160"),
                encoding="utf-8",
            )
            secrets = Path(tmp) / "secrets.env"
            secrets.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            cfg = load_config(cfg_path, secrets)

            clk0, pl0, t0 = resolve_effective_tuning(cfg, 0, hw_5060)
            self.assertEqual((clk0, pl0, t0.key), (2700, 160, "high"))

            clk1, pl1, t1 = resolve_effective_tuning(cfg, -1, hw_5060)
            self.assertEqual((clk1, pl1, t1.key), (2550, 150, "strong"))

            clk2, pl2, t2 = resolve_effective_tuning(cfg, -2, hw_5060)
            self.assertEqual((clk2, pl2, t2.key), (2400, 150, "balanced"))

            clk_min, pl_min, t_min = resolve_effective_tuning(cfg, -10, hw_5060)
            self.assertEqual((clk_min, pl_min, t_min.key), (2000, 150, "quiet"))

            # Custom non-tier clock preserves exact config at offset 0 and steps down cleanly at -1
            cfg_custom_path = Path(tmp) / "custom.toml"
            cfg_custom_path.write_text(
                (REPO_ROOT / "config" / "config.example.toml")
                .read_text(encoding="utf-8")
                .replace("lock_core_clock_mhz = 2000", "lock_core_clock_mhz = 2450"),
                encoding="utf-8",
            )
            cfg_custom = load_config(cfg_custom_path, secrets)
            c0, p0, _ = resolve_effective_tuning(cfg_custom, 0, hw_5060)
            self.assertEqual((c0, p0), (2450, 150))
            c1, p1, t_down = resolve_effective_tuning(cfg_custom, -1, hw_5060)
            self.assertEqual((c1, p1, t_down.key), (2200, 150, "mild"))

            # Important #7: Step-down must NEVER increase power_limit_w above user's custom lower PL
            hw_3060 = GpuHardwareInfo("NVIDIA GeForce RTX 3060", 100, 170, 185, 2100, 12288)
            cfg_3060_path = Path(tmp) / "rtx3060_low_pl.toml"
            cfg_3060_path.write_text(
                WIN_RTX3060_CONFIG.read_text(encoding="utf-8")
                .replace("lock_core_clock_mhz = 1400", "lock_core_clock_mhz = 1850")
                .replace("power_limit_w = 125", "power_limit_w = 120"),
                encoding="utf-8",
            )
            cfg_3060 = load_config(cfg_3060_path, secrets)
            clk_d, pl_d, _ = resolve_effective_tuning(cfg_3060, -1, hw_3060)
            self.assertEqual(clk_d, 1700)
            self.assertLessEqual(pl_d, 120)


if __name__ == "__main__":
    unittest.main()
