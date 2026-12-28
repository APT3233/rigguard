from pathlib import Path
import stat
import tempfile
import unittest

from minner.cli import (
    cmd_check_config,
    cmd_pause,
    cmd_resume,
    cmd_status,
    cmd_switch,
    cmd_unlock,
    parse_duration_seconds,
    render_miner_env,
    render_miner_service_unit,
    sync_missing_profiles,
    write_miner_env,
)
from minner.config import load_config
from minner.controller import HostController
from minner.policy import MinerMode, WatchdogState


REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_CONFIG = REPO_ROOT / "config" / "config.example.toml"
EXAMPLE_SECRETS = REPO_ROOT / "config" / "secrets.env.example"
MINER_UNIT_TMPL = REPO_ROOT / "systemd" / "gpu-miner.service.tmpl"
WATCHDOG_UNIT_TMPL = REPO_ROOT / "systemd" / "gpu-miner-watchdog.service.tmpl"


class FakeRunner:
    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    def __call__(self, cmd: list[str], timeout: int = 10) -> tuple[int, str, str]:
        self.commands.append(cmd)
        return (0, "", "")


class TestCliAndSystemd(unittest.TestCase):
    def test_parse_duration_seconds(self) -> None:
        self.assertEqual(parse_duration_seconds("30m"), 1800)
        self.assertEqual(parse_duration_seconds("2h"), 7200)
        self.assertEqual(parse_duration_seconds("90s"), 90)
        with self.assertRaises(ValueError):
            parse_duration_seconds("abc")

    def test_miner_service_unit_contains_all_hardening_and_dns_allow(self) -> None:
        rendered = render_miner_service_unit(
            template_path=MINER_UNIT_TMPL,
            launcher_binary="/opt/gpu-miner/run-miner.sh",
            miner_env_path="/etc/gpu-miner/miner.env",
        )
        required_directives = [
            "User=gpu-miner",
            "Group=gpu-miner",
            "ExecStart=/opt/gpu-miner/run-miner.sh",
            "ProtectHome=true",
            "ProtectSystem=strict",
            "PrivateTmp=true",
            "NoNewPrivileges=true",
            "CapabilityBoundingSet=",
            "MemoryMax=1536M",
            "MemorySwapMax=0",
            "CPUQuota=100%",
            "Nice=0",
            "DevicePolicy=closed",
            "DeviceAllow=/dev/nvidia0 rw",
            "DeviceAllow=/dev/nvidiactl rw",
            "DeviceAllow=/dev/nvidia-uvm rw",
            "DeviceAllow=/dev/nvidia-uvm-tools rw",
            "DeviceAllow=/dev/nvidia-modeset rw",
            "IPAddressDeny=localhost 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 169.254.0.0/16 fc00::/7 fe80::/10",
            "IPAddressAllow=127.0.0.53/32 127.0.0.54/32",
            "Environment=CUDA_CACHE_PATH=/tmp/nv-cache",
        ]
        for line in required_directives:
            self.assertIn(line, rendered, f"Missing security directive: {line}")

        wd_text = WATCHDOG_UNIT_TMPL.read_text(encoding="utf-8")
        self.assertIn("--miner-env /etc/gpu-miner/miner.env", wd_text)
        self.assertIn("ProtectSystem=strict", wd_text)

    def test_render_miner_env_excludes_telegram_secrets_and_api_bind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            secrets = Path(tmp) / "secrets.env"
            secrets.write_text(
                "MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n"
                "TELEGRAM_BOT_TOKEN=secret_token_123\nTELEGRAM_CHAT_ID=777\n",
                encoding="utf-8",
            )
            cfg = load_config(EXAMPLE_CONFIG, secrets)
            prl_env = render_miner_env(cfg)
            self.assertIn("MINER_BIN=/opt/gpu-miner/krig/krig-miner", prl_env)
            self.assertIn("MINER_ARGS=", prl_env)
            self.assertIn("--coin pearl", prl_env)
            self.assertIn("stratum+ssl://prl-sg.kryptex.network:8048", prl_env)
            self.assertIn("stratum+ssl://prl-eu.kryptex.network:8048", prl_env)
            self.assertIn("krx9a8b7c6d/rig1", prl_env)
            self.assertNotIn("secret_token_123", prl_env)
            self.assertNotIn("--api-bind", prl_env)
            self.assertNotIn("--api-port", prl_env)

            # Rigel profile renders rigel binary and autolykos2 args
            erg_cfg_path = Path(tmp) / "erg.toml"
            erg_cfg_path.write_text(
                EXAMPLE_CONFIG.read_text(encoding="utf-8").replace(
                    'active_profile = "kryptex_prl_sg"',
                    'active_profile = "kryptex_erg_sg"',
                ),
                encoding="utf-8",
            )
            env_text = render_miner_env(load_config(erg_cfg_path, secrets))
            self.assertIn("MINER_BIN=/opt/gpu-miner/rigel/rigel", env_text)
            self.assertIn("krx9a8b7c6d", env_text)
            self.assertNotIn("secret_token_123", env_text)
            self.assertNotIn("--api-bind", env_text)
            self.assertNotIn("--api-port", env_text)

    def test_sync_missing_profiles_preserves_user_settings_and_adds_prl_qtc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old_cfg = Path(tmp) / "config.toml"
            old_text = (
                '[general]\nactive_profile = "kryptex_erg_sg"\npoll_interval_seconds = 10\n'
                'state_file = "/var/lib/gpu-miner/state.json"\nminer_service = "gpu-miner.service"\n'
                'rigel_binary = "/opt/gpu-miner/rigel/rigel"\nrigel_version = "1.23.2"\n'
                'rigel_sha256 = "eae492ffb64aeb4ab4ba7e66631567984a31d5adb1ef547bda6601aee1793f0d"\n\n'
                '[gpu]\npower_limit_w = 155\ndefault_power_limit_w = 180\nlock_core_clock_mhz = 1900\n'
                'min_core_clock_mhz = 300\nvram_pause_threshold_mib = 3584\n'
                'vram_resume_threshold_mib = 2560\nvram_resume_hold_seconds = 60\n\n'
                '[thermal]\ngpu_stop_c = 72.0\ngpu_resume_c = 60.0\nnvme_sensor1_stop_c = 83.0\n'
                'nvme_sensor1_resume_c = 78.0\nnvme_composite_stop_c = 65.0\n'
                'nvme_composite_resume_c = 58.0\ncooldown_seconds = 300\nbreaker_max_trips = 3\n'
                'breaker_window_seconds = 3600\nmax_telemetry_errors = 3\n\n'
                '[alerts]\ncooldown_seconds = 300\nzero_hashrate_alert_seconds = 300\n\n'
                '[profiles.kryptex_erg_sg]\npool_type = "kryptex"\nalgorithm = "autolykos2"\n'
                'coin = "erg"\nurl = "stratum+tcp://erg-sg.kryptex.network:7021"\npassword = "x"\n'
                'description = "User custom ERG"\n'
            )
            old_cfg.write_text(old_text, encoding="utf-8")
            added = sync_missing_profiles(old_cfg, EXAMPLE_CONFIG)
            self.assertIn("kryptex_prl_sg", added)
            self.assertIn("kryptex_qtc_sg", added)
            self.assertNotIn("kryptex_erg_sg", added)

            secrets = Path(tmp) / "secrets.env"
            secrets.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            merged = load_config(old_cfg, secrets)
            self.assertEqual(merged.gpu.power_limit_w, 155)
            self.assertEqual(merged.gpu.lock_core_clock_mhz, 1900)
            self.assertEqual(merged.profiles["kryptex_erg_sg"].description, "User custom ERG")
            self.assertEqual(merged.profiles["kryptex_prl_sg"].miner, "krig")
            self.assertEqual(merged.profiles["kryptex_prl_sg"].memory_clock_mode, "default")
            self.assertIn("stratum+ssl://prl-eu.kryptex.network:8048", merged.profiles["kryptex_prl_sg"].failover_urls)
            self.assertEqual(merged.profiles["kryptex_qtc_sg"].miner, "krig")
            self.assertEqual(merged.profiles["kryptex_qtc_sg"].memory_clock_mode, "low")
            self.assertEqual(stat.S_IMODE(old_cfg.stat().st_mode), 0o600)

    def test_cli_pause_resume_unlock_and_switch_flows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(EXAMPLE_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
            secrets_path = Path(tmp) / "secrets.env"
            secrets_path.write_text(
                "MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=apt3233-rtx5060ti\n",
                encoding="utf-8",
            )
            miner_env_path = Path(tmp) / "miner.env"
            state_path = Path(tmp) / "state.json"

            cfg = load_config(cfg_path, secrets_path)
            fake = FakeRunner()
            ctrl = HostController("gpu-miner.service", state_path, runner=fake)

            # Pause with duration
            rc = cmd_pause(cfg, ctrl, duration="1h", now_ts=1000.0)
            self.assertEqual(rc, 0)
            st = ctrl.load_state()
            self.assertEqual(st.mode, MinerMode.PAUSED_MANUAL)
            self.assertEqual(st.manual_pause_until, 4600.0)
            self.assertIn(["nvidia-smi", "-rgc"], fake.commands)

            # Resume succeeds when valid wallet & not locked
            rc = cmd_resume(cfg, ctrl, miner_env_path=miner_env_path, now_ts=1100.0)
            self.assertEqual(rc, 0)
            self.assertEqual(ctrl.load_state().mode, MinerMode.STOPPED)
            self.assertTrue(miner_env_path.exists())

            # Resume REFUSES when LOCKED_THERMAL
            ctrl.save_state(
                WatchdogState(
                    mode=MinerMode.LOCKED_THERMAL,
                    thermal_trip_timestamps=[100.0, 200.0, 300.0],
                    last_reason="tripped 3x",
                )
            )
            rc_locked = cmd_resume(cfg, ctrl, miner_env_path=miner_env_path, now_ts=1200.0)
            self.assertNotEqual(rc_locked, 0)
            self.assertEqual(ctrl.load_state().mode, MinerMode.LOCKED_THERMAL)

            # Unlock clears circuit breaker and refreshes miner.env
            rc_unlock = cmd_unlock(cfg, ctrl, miner_env_path=miner_env_path, now_ts=1300.0)
            self.assertEqual(rc_unlock, 0)
            unlocked = ctrl.load_state()
            self.assertEqual(unlocked.mode, MinerMode.STOPPED)
            self.assertEqual(unlocked.thermal_trip_timestamps, [])

            # Switch updates config.toml active_profile and miner.env
            rc_sw = cmd_switch(cfg_path, secrets_path, miner_env_path, ctrl, "kryptex_rvn_sg")
            self.assertEqual(rc_sw, 0)
            updated_cfg = load_config(cfg_path, secrets_path)
            self.assertEqual(updated_cfg.active_profile, "kryptex_rvn_sg")
            self.assertIn("rvn-sg.kryptex.network:7031", miner_env_path.read_text(encoding="utf-8"))
            self.assertEqual(stat.S_IMODE(miner_env_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(cfg_path.stat().st_mode), 0o600)

    def test_cmd_switch_does_not_start_when_paused_or_locked_and_handles_single_quotes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                EXAMPLE_CONFIG.read_text(encoding="utf-8").replace(
                    'active_profile = "kryptex_prl_sg"',
                    "active_profile = 'kryptex_prl_sg'",
                ),
                encoding="utf-8",
            )
            secrets_path = Path(tmp) / "secrets.env"
            secrets_path.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            miner_env_path = Path(tmp) / "miner.env"
            fake = FakeRunner()
            ctrl = HostController("gpu-miner.service", Path(tmp) / "state.json", runner=fake)
            ctrl.save_state(WatchdogState(mode=MinerMode.LOCKED_THERMAL, last_reason="hot 3x"))

            rc = cmd_switch(cfg_path, secrets_path, miner_env_path, ctrl, "kryptex_cfx_sg")
            self.assertEqual(rc, 0)
            self.assertNotIn(["systemctl", "start", "gpu-miner.service"], fake.commands)
            self.assertEqual(ctrl.load_state().mode, MinerMode.LOCKED_THERMAL)
            self.assertEqual(load_config(cfg_path, secrets_path).active_profile, "kryptex_cfx_sg")

    def test_cmd_unlock_refuses_placeholder_wallet_and_write_miner_env_rejects_backslash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_cfg = load_config(EXAMPLE_CONFIG, EXAMPLE_SECRETS)
            ctrl = HostController("gpu-miner.service", Path(tmp) / "state.json", runner=FakeRunner())
            ctrl.save_state(WatchdogState(mode=MinerMode.LOCKED_THERMAL))
            rc = cmd_unlock(bad_cfg, ctrl, miner_env_path=Path(tmp) / "miner.env", now_ts=1000.0)
            self.assertNotEqual(rc, 0)
            self.assertEqual(ctrl.load_state().mode, MinerMode.LOCKED_THERMAL)

            secrets = Path(tmp) / "secrets_bs.env"
            secrets.write_text("MINER_WALLET=krx123\\evil\nWORKER_NAME=rig1\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                write_miner_env(load_config(EXAMPLE_CONFIG, secrets), Path(tmp) / "miner.env")

    def test_status_and_check_config_handle_invalid_active_profile_without_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                EXAMPLE_CONFIG.read_text(encoding="utf-8").replace(
                    'active_profile = "kryptex_prl_sg"',
                    'active_profile = "does_not_exist"',
                ),
                encoding="utf-8",
            )
            cfg = load_config(cfg_path, EXAMPLE_SECRETS)
            ctrl = HostController("gpu-miner.service", Path(tmp) / "state.json", runner=FakeRunner())
            self.assertNotEqual(cmd_check_config(cfg), 0)
            self.assertEqual(cmd_status(cfg, ctrl), 0)

    def test_cmd_switch_prl_to_cfx_unlocks_memory_clock_and_back_relocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(EXAMPLE_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
            secrets_path = Path(tmp) / "secrets.env"
            secrets_path.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            miner_env_path = Path(tmp) / "miner.env"
            fake = FakeRunner()
            ctrl = HostController("gpu-miner.service", Path(tmp) / "state.json", runner=fake)
            ctrl.save_state(WatchdogState(mode=MinerMode.MINING))

            # Switch PRL (default mem, 15GB VRAM) -> QTC (low mem 810): MUST lock mem clock (-lmc 810,810)
            rc1 = cmd_switch(cfg_path, secrets_path, miner_env_path, ctrl, "kryptex_qtc_sg")
            self.assertEqual(rc1, 0)
            self.assertIn(["nvidia-smi", "-lmc", "810,810"], fake.commands)

            # Switch QTC -> PRL: MUST unlock mem clock (-rmc) so Pearl keeps full GDDR7 bandwidth
            fake.commands.clear()
            rc2 = cmd_switch(cfg_path, secrets_path, miner_env_path, ctrl, "kryptex_prl_sg")
            self.assertEqual(rc2, 0)
            self.assertIn(["nvidia-smi", "-rmc"], fake.commands)
            self.assertFalse(any("-lmc" in c for c in fake.commands))

    def test_cli_auto_switch_toggles_config_atomically_and_status_shows_mem_lock_and_step_down(self) -> None:
        from unittest.mock import patch
        from minner.cli import cmd_set_auto_switch, format_status_report
        from minner.telemetry import GpuHardwareInfo, GpuMetrics, NvmeTemps

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                EXAMPLE_CONFIG.read_text(encoding="utf-8")
                .replace("lock_core_clock_mhz = 2000", "lock_core_clock_mhz = 2700"),
                encoding="utf-8",
            )
            secrets_path = Path(tmp) / "secrets.env"
            secrets_path.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")

            rc_on, msg_on = cmd_set_auto_switch(cfg_path, secrets_path, enabled=True)
            self.assertEqual(rc_on, 0)
            self.assertIn("enabled", msg_on.lower())
            self.assertTrue(load_config(cfg_path, secrets_path).profitability.auto_switch_enabled)
            self.assertEqual(stat.S_IMODE(cfg_path.stat().st_mode), 0o600)

            rc_off, _ = cmd_set_auto_switch(cfg_path, secrets_path, enabled=False)
            self.assertEqual(rc_off, 0)
            self.assertFalse(load_config(cfg_path, secrets_path).profitability.auto_switch_enabled)

            # Legacy config without [profitability] section -> appends cleanly
            legacy_path = Path(tmp) / "legacy.toml"
            legacy_path.write_text(
                EXAMPLE_CONFIG.read_text(encoding="utf-8").split("[profitability]")[0]
                + "[profiles.kryptex_prl_sg]\n"
                + EXAMPLE_CONFIG.read_text(encoding="utf-8").split("[profiles.kryptex_prl_sg]\n")[1],
                encoding="utf-8",
            )
            rc_leg, _ = cmd_set_auto_switch(legacy_path, secrets_path, enabled=True)
            self.assertEqual(rc_leg, 0)
            self.assertTrue(load_config(legacy_path, secrets_path).profitability.auto_switch_enabled)

            # format_status_report displays active 810 MHz memory lock (on QTC) and stepped-down clock
            qtc_cfg_path = Path(tmp) / "qtc.toml"
            qtc_cfg_path.write_text(
                cfg_path.read_text(encoding="utf-8").replace(
                    'active_profile = "kryptex_prl_sg"', 'active_profile = "kryptex_qtc_sg"'
                ),
                encoding="utf-8",
            )
            ctrl = HostController("gpu-miner.service", Path(tmp) / "state.json", runner=FakeRunner())
            ctrl.save_state(WatchdogState(mode=MinerMode.MINING, thermal_step_offset=-1))
            cfg = load_config(qtc_cfg_path, secrets_path)
            hw_5060 = GpuHardwareInfo("NVIDIA GeForce RTX 5060 Ti", 150, 180, 198, 3090, 16311)
            gpu = GpuMetrics(71.0, 110.0, 2550, 1500, 16311, 0, 1500)
            nvme = NvmeTemps(48.0, 76.0, "/sys/class/hwmon/hwmon1")
            with (
                patch("minner.cli.read_gpu_hardware_info", return_value=hw_5060),
                patch("minner.cli.read_gpu_metrics", return_value=gpu),
                patch("minner.cli.read_nvme_temps", return_value=nvme),
                patch("minner.cli.read_recent_hashrate", return_value="91.0 TH/s"),
            ):
                txt = format_status_report(cfg, ctrl)
            self.assertIn("810 MHz", txt)
            self.assertIn("2550 MHz", txt)
            self.assertIn("step -1", txt)

    def test_cmd_set_auto_switch_handles_commented_header_eof_and_clears_pending_hits(self) -> None:
        from minner.cli import cmd_set_auto_switch

        with tempfile.TemporaryDirectory() as tmp:
            secrets_path = Path(tmp) / "secrets.env"
            secrets_path.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            ctrl = HostController("gpu-miner.service", Path(tmp) / "state.json", runner=FakeRunner())
            ctrl.save_state(
                WatchdogState(
                    mode=MinerMode.MINING,
                    pending_switch_profile="kryptex_qtc_sg",
                    pending_switch_hits=1,
                    last_profit_switch_at=5000.0,
                )
            )
            # Commented [profitability] header without auto_switch_enabled at EOF
            base = EXAMPLE_CONFIG.read_text(encoding="utf-8").split("[profitability]")[0]
            profs = "[profiles.kryptex_prl_sg]\n" + EXAMPLE_CONFIG.read_text(encoding="utf-8").split(
                "[profiles.kryptex_prl_sg]\n"
            )[1]
            cfg_path = Path(tmp) / "commented.toml"
            cfg_path.write_text(base + profs + "\n[profitability] # custom comment", encoding="utf-8")

            rc_on, _ = cmd_set_auto_switch(cfg_path, secrets_path, enabled=True, controller=ctrl)
            self.assertEqual(rc_on, 0)
            self.assertTrue(load_config(cfg_path, secrets_path).profitability.auto_switch_enabled)

            rc_off, _ = cmd_set_auto_switch(cfg_path, secrets_path, enabled=False, controller=ctrl)
            self.assertEqual(rc_off, 0)
            self.assertFalse(load_config(cfg_path, secrets_path).profitability.auto_switch_enabled)
            st = ctrl.load_state()
            self.assertIsNone(st.pending_switch_profile)
            self.assertEqual(st.pending_switch_hits, 0)
            self.assertEqual(st.last_profit_switch_at, 5000.0)

    def test_cli_state_mutations_preserve_last_profit_switch_at_and_switch_updates_dwell(self) -> None:
        from unittest.mock import patch
        from minner.cli import cmd_set_clock
        from minner.telemetry import GpuHardwareInfo

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(EXAMPLE_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
            secrets_path = Path(tmp) / "secrets.env"
            secrets_path.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            miner_env_path = Path(tmp) / "miner.env"
            ctrl = HostController("gpu-miner.service", Path(tmp) / "state.json", runner=FakeRunner())
            ctrl.save_state(
                WatchdogState(mode=MinerMode.MINING, last_profit_switch_at=9000.0)
            )
            cfg = load_config(cfg_path, secrets_path)
            hw_5060 = GpuHardwareInfo("NVIDIA GeForce RTX 5060 Ti", 150, 180, 198, 3090, 16311)

            # cmd_set_clock, cmd_pause, cmd_resume, cmd_unlock must preserve last_profit_switch_at
            rc, _ = cmd_set_clock(cfg_path, secrets_path, ctrl, 2400, now_ts=9100.0, hw=hw_5060)
            self.assertEqual(rc, 0)
            self.assertEqual(ctrl.load_state().last_profit_switch_at, 9000.0)

            self.assertEqual(cmd_pause(cfg, ctrl, now_ts=9200.0), 0)
            self.assertEqual(ctrl.load_state().last_profit_switch_at, 9000.0)

            self.assertEqual(cmd_resume(cfg, ctrl, miner_env_path=miner_env_path, now_ts=9300.0), 0)
            self.assertEqual(ctrl.load_state().last_profit_switch_at, 9000.0)

            self.assertEqual(cmd_unlock(cfg, ctrl, miner_env_path=miner_env_path, now_ts=9400.0), 0)
            self.assertEqual(ctrl.load_state().last_profit_switch_at, 9000.0)

            # Manual cmd_switch updates last_profit_switch_at so auto-switcher honors dwell time
            self.assertEqual(
                cmd_switch(cfg_path, secrets_path, miner_env_path, ctrl, "kryptex_qtc_sg", now_ts=9500.0),
                0,
            )
            self.assertEqual(ctrl.load_state().last_profit_switch_at, 9500.0)

    def test_uninstall_scripts_reset_memory_clocks(self) -> None:
        sh_text = (REPO_ROOT / "scripts" / "uninstall.sh").read_text(encoding="utf-8")
        ps_text = (REPO_ROOT / "scripts" / "uninstall.ps1").read_text(encoding="utf-8")
        self.assertIn("nvidia-smi -rmc", sh_text)
        self.assertIn("-rmc", ps_text)

    def test_cmd_set_oc_offset_updates_config_applies_live_and_handles_legacy_toml(self) -> None:
        from unittest.mock import patch
        from minner.cli import cmd_set_oc_offset, format_status_report
        from minner.telemetry import GpuHardwareInfo, GpuMetrics, NvmeTemps

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(EXAMPLE_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
            secrets_path = Path(tmp) / "secrets.env"
            secrets_path.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")

            oc_calls: list[tuple[int, int]] = []
            ctrl = HostController(
                "gpu-miner.service",
                Path(tmp) / "state.json",
                runner=FakeRunner(),
                nvml_applier=lambda c, m: (oc_calls.append((c, m)) or (True, "ok")),
            )
            ctrl.save_state(WatchdogState(mode=MinerMode.MINING))

            # Default: OC feature is temporarily disabled -> refuses enabling OC
            rc_dis, msg_dis = cmd_set_oc_offset(
                cfg_path, secrets_path, ctrl, enabled=True, core_offset_mhz=150, mem_offset_mhz=500
            )
            self.assertNotEqual(rc_dis, 0)
            self.assertIn("disabled", msg_dis.lower())
            self.assertFalse(load_config(cfg_path, secrets_path).gpu.oc_offset_enabled)

            with patch("minner.nvml_oc.OC_FEATURE_ENABLED", True):
                # Unsafe offset rejected without modifying config
                rc_bad, _ = cmd_set_oc_offset(
                    cfg_path, secrets_path, ctrl, enabled=True, core_offset_mhz=999, mem_offset_mhz=500
                )
                self.assertNotEqual(rc_bad, 0)
                self.assertFalse(load_config(cfg_path, secrets_path).gpu.oc_offset_enabled)

                # Enable OC (+200 / +1000) -> writes config 0600 and applies live immediately
                rc_on, msg_on = cmd_set_oc_offset(
                    cfg_path, secrets_path, ctrl, enabled=True, core_offset_mhz=200, mem_offset_mhz=1000
                )
                self.assertEqual(rc_on, 0)
                self.assertIn("+200", msg_on)
                self.assertIn("+1000", msg_on)
                cfg_on = load_config(cfg_path, secrets_path)
                self.assertTrue(cfg_on.gpu.oc_offset_enabled)
                self.assertEqual((cfg_on.gpu.core_clock_offset_mhz, cfg_on.gpu.mem_clock_offset_mhz), (200, 1000))
                self.assertEqual(stat.S_IMODE(cfg_path.stat().st_mode), 0o600)
                self.assertEqual(oc_calls[-1], (200, 1000))

                # Status report displays active OC offsets
                hw_5060 = GpuHardwareInfo("NVIDIA GeForce RTX 5060 Ti", 150, 180, 198, 3090, 16311)
                gpu = GpuMetrics(70.0, 138.0, 2700, 15000, 16311, 13500, 1500)
                nvme = NvmeTemps(48.0, 76.0, "/sys/class/hwmon/hwmon1")
                with (
                    patch("minner.cli.read_gpu_hardware_info", return_value=hw_5060),
                    patch("minner.cli.read_gpu_metrics", return_value=gpu),
                    patch("minner.cli.read_nvme_temps", return_value=nvme),
                    patch("minner.cli.read_recent_hashrate", return_value="98.0 TH/s"),
                ):
                    txt = format_status_report(cfg_on, ctrl)
                self.assertIn("OC +200/+1000 MHz", txt)

                # Disable OC -> resets live offsets back to (0, 0) immediately
                rc_off, _ = cmd_set_oc_offset(cfg_path, secrets_path, ctrl, enabled=False)
                self.assertEqual(rc_off, 0)
                self.assertFalse(load_config(cfg_path, secrets_path).gpu.oc_offset_enabled)
                self.assertEqual(oc_calls[-1], (0, 0))

                # Legacy config without oc_offset_* keys under [gpu] -> inserts cleanly
                legacy_path = Path(tmp) / "legacy.toml"
                legacy_text = (
                    EXAMPLE_CONFIG.read_text(encoding="utf-8")
                    .replace("oc_offset_enabled = false\n", "")
                    .replace("core_clock_offset_mhz = 0\n", "")
                    .replace("mem_clock_offset_mhz = 0\n", "")
                )
                legacy_path.write_text(legacy_text, encoding="utf-8")
                rc_leg, _ = cmd_set_oc_offset(
                    legacy_path, secrets_path, ctrl, enabled=True, core_offset_mhz=150, mem_offset_mhz=500
                )
                self.assertEqual(rc_leg, 0)
                cfg_leg = load_config(legacy_path, secrets_path)
                self.assertTrue(cfg_leg.gpu.oc_offset_enabled)
                self.assertEqual((cfg_leg.gpu.core_clock_offset_mhz, cfg_leg.gpu.mem_clock_offset_mhz), (150, 500))

    def test_cmd_set_clock_works_while_paused_auto_resumes_cooler_thermal_pause_and_resume_resets_step_offset(self) -> None:
        from unittest.mock import patch

        from minner.cli import cmd_set_clock
        from minner.telemetry import GpuHardwareInfo, GpuMetrics, NvmeTemps

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                EXAMPLE_CONFIG.read_text(encoding="utf-8")
                .replace("lock_core_clock_mhz = 2000", "lock_core_clock_mhz = 2700")
                .replace("power_limit_w = 150", "power_limit_w = 160")
                .replace("gpu_stop_c = 72.0", "gpu_stop_c = 78.0")
                .replace("gpu_resume_c = 60.0", "gpu_resume_c = 66.0")
                .replace("nvme_sensor1_stop_c = 83.0", "nvme_sensor1_stop_c = 84.0")
                .replace("nvme_sensor1_resume_c = 78.0", "nvme_sensor1_resume_c = 79.0"),
                encoding="utf-8",
            )
            secrets_path = Path(tmp) / "secrets.env"
            secrets_path.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            miner_env_path = Path(tmp) / "miner.env"
            ctrl = HostController("gpu-miner.service", Path(tmp) / "state.json", runner=FakeRunner())
            hw_5060 = GpuHardwareInfo("NVIDIA GeForce RTX 5060 Ti", 150, 180, 198, 3090, 16311)

            # 1. PAUSED_THERMAL + lowering tier (2700 -> 2000) when temps are below hard cutoff -> auto-resumes!
            ctrl.save_state(
                WatchdogState(
                    mode=MinerMode.PAUSED_THERMAL,
                    thermal_step_offset=-2,
                    cooldown_since=1000.0,
                )
            )
            cool_enough_gpu = GpuMetrics(45.0, 16.0, 1300, 1200, 16311, 0, 1200)
            safe_nvme = NvmeTemps(49.0, 80.5, "/sys/class/hwmon/hwmon1")  # < 83C hard stop, > 78C resume
            with (
                patch("minner.cli.read_gpu_metrics", return_value=cool_enough_gpu),
                patch("minner.cli.read_nvme_temps", return_value=safe_nvme),
            ):
                rc1, msg1 = cmd_set_clock(
                    cfg_path,
                    secrets_path,
                    ctrl,
                    2000,
                    now_ts=1100.0,
                    hw=hw_5060,
                    miner_env_path=miner_env_path,
                )
            self.assertEqual(rc1, 0)
            self.assertIn("resuming", msg1.lower())
            st1 = ctrl.load_state()
            self.assertEqual(st1.mode, MinerMode.STOPPED)
            self.assertEqual(st1.thermal_step_offset, 0)
            self.assertEqual(st1.manual_clock_set_at, 1100.0)
            self.assertIsNone(st1.cooldown_since)
            self.assertTrue(miner_env_path.is_file())

            # 2. PAUSED_THERMAL + lowering tier (2700 -> 2000) while STILL >= hard cutoff (84.5C) -> stays PAUSED_THERMAL
            cfg_path.write_text(
                cfg_path.read_text(encoding="utf-8").replace("lock_core_clock_mhz = 2000", "lock_core_clock_mhz = 2700"),
                encoding="utf-8",
            )
            ctrl.save_state(WatchdogState(mode=MinerMode.PAUSED_THERMAL, thermal_step_offset=-1))
            still_hot_nvme = NvmeTemps(52.0, 84.5, "/sys/class/hwmon/hwmon1")
            with (
                patch("minner.cli.read_gpu_metrics", return_value=cool_enough_gpu),
                patch("minner.cli.read_nvme_temps", return_value=still_hot_nvme),
            ):
                rc2, _ = cmd_set_clock(
                    cfg_path, secrets_path, ctrl, 2000, now_ts=1200.0, hw=hw_5060, miner_env_path=miner_env_path
                )
            self.assertEqual(rc2, 0)
            self.assertEqual(load_config(cfg_path, secrets_path).gpu.lock_core_clock_mhz, 2000)
            self.assertEqual(ctrl.load_state().mode, MinerMode.PAUSED_THERMAL)
            self.assertEqual(ctrl.load_state().thermal_step_offset, 0)

            # 3. PAUSED_THERMAL + raising tier (2000 -> 2700) must NOT auto-bypass thermal cooldown
            with (
                patch("minner.cli.read_gpu_metrics", return_value=cool_enough_gpu),
                patch("minner.cli.read_nvme_temps", return_value=safe_nvme),
            ):
                rc3, _ = cmd_set_clock(
                    cfg_path, secrets_path, ctrl, 2700, now_ts=1300.0, hw=hw_5060, miner_env_path=miner_env_path
                )
            self.assertEqual(rc3, 0)
            self.assertEqual(load_config(cfg_path, secrets_path).gpu.lock_core_clock_mhz, 2700)
            self.assertEqual(ctrl.load_state().mode, MinerMode.PAUSED_THERMAL)

            # 4. PAUSED_MANUAL + cmd_set_clock saves config & resets step_offset while staying PAUSED_MANUAL;
            #    then cmd_resume also resets any residual thermal_step_offset back to 0!
            ctrl.save_state(WatchdogState(mode=MinerMode.PAUSED_MANUAL, thermal_step_offset=-3))
            rc4, _ = cmd_set_clock(cfg_path, secrets_path, ctrl, 2400, now_ts=1400.0, hw=hw_5060)
            self.assertEqual(rc4, 0)
            self.assertEqual(load_config(cfg_path, secrets_path).gpu.lock_core_clock_mhz, 2400)
            self.assertEqual(ctrl.load_state().mode, MinerMode.PAUSED_MANUAL)
            self.assertEqual(ctrl.load_state().thermal_step_offset, 0)
            self.assertEqual(ctrl.load_state().manual_clock_set_at, 1400.0)

            ctrl.save_state(WatchdogState(mode=MinerMode.PAUSED_THERMAL, thermal_step_offset=-3))
            cfg_now = load_config(cfg_path, secrets_path)
            self.assertEqual(cmd_resume(cfg_now, ctrl, miner_env_path=miner_env_path, now_ts=1500.0), 0)
            st_res = ctrl.load_state()
            self.assertEqual(st_res.mode, MinerMode.STOPPED)
            self.assertEqual(st_res.thermal_step_offset, 0)
            self.assertEqual(st_res.manual_clock_set_at, 1500.0)


if __name__ == "__main__":
    unittest.main()
