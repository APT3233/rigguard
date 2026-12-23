from pathlib import Path
import tempfile
import unittest

from minner.config import (
    AppConfig,
    build_krig_args,
    build_miner_command,
    build_rigel_args,
    load_config,
    validate_live_config,
)


REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_CONFIG = REPO_ROOT / "config" / "config.example.toml"
EXAMPLE_SECRETS = REPO_ROOT / "config" / "secrets.env.example"


class TestConfig(unittest.TestCase):
    def test_loads_example_config_and_profiles(self) -> None:
        cfg = load_config(EXAMPLE_CONFIG, EXAMPLE_SECRETS)
        self.assertIsInstance(cfg, AppConfig)
        self.assertEqual(cfg.active_profile, "kryptex_prl_sg")
        self.assertEqual(cfg.gpu.power_limit_w, 150)
        self.assertEqual(cfg.gpu.default_power_limit_w, 180)
        self.assertEqual(cfg.gpu.lock_core_clock_mhz, 2000)
        self.assertEqual(cfg.gpu.low_mem_clock_mhz, 810)
        self.assertEqual(cfg.thermal.gpu_stop_c, 72.0)
        self.assertEqual(cfg.thermal.nvme_sensor1_stop_c, 83.0)
        self.assertEqual(cfg.thermal.nvme_composite_stop_c, 65.0)
        self.assertEqual(cfg.thermal.breaker_max_trips, 3)
        self.assertTrue(cfg.thermal.dynamic_throttle_enabled)
        self.assertTrue(cfg.alerts.zero_hashrate_auto_restart)
        self.assertEqual(cfg.alerts.zero_hashrate_max_restarts_per_hour, 3)
        self.assertEqual(cfg.profitability.electricity_cost_usd_per_kwh, 0.0)
        self.assertFalse(cfg.profitability.auto_switch_enabled)
        self.assertIn("kryptex_prl_sg", cfg.profiles)
        self.assertIn("kryptex_qtc_sg", cfg.profiles)
        self.assertIn("kryptex_erg_sg", cfg.profiles)
        self.assertIn("kryptex_cfx_sg", cfg.profiles)
        self.assertIn("kryptex_rvn_sg", cfg.profiles)
        self.assertIn("2miners_rvn_btc", cfg.profiles)
        self.assertEqual(cfg.profiles["kryptex_prl_sg"].miner, "krig")
        self.assertEqual(cfg.profiles["kryptex_qtc_sg"].miner, "krig")
        self.assertEqual(cfg.profiles["kryptex_erg_sg"].miner, "rigel")

    def test_rejects_placeholder_wallet_in_live_validation(self) -> None:
        cfg = load_config(EXAMPLE_CONFIG, EXAMPLE_SECRETS)
        errors = validate_live_config(cfg)
        self.assertTrue(
            any("MINER_WALLET" in err for err in errors),
            f"Expected MINER_WALLET placeholder error, got: {errors}",
        )

    def test_accepts_valid_kryptex_wallet_and_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            secrets = Path(tmp) / "secrets.env"
            secrets.write_text(
                "MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=apt3233-rtx5060ti\n",
                encoding="utf-8",
            )
            cfg = load_config(EXAMPLE_CONFIG, secrets)
            errors = validate_live_config(cfg)
            self.assertEqual(errors, [])

    def test_rejects_power_limit_below_vbios_min_150w(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            raw = EXAMPLE_CONFIG.read_text(encoding="utf-8").replace(
                "power_limit_w = 150", "power_limit_w = 120"
            )
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(raw, encoding="utf-8")
            secrets = Path(tmp) / "secrets.env"
            secrets.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")

            cfg = load_config(cfg_path, secrets)
            errors = validate_live_config(cfg)
            self.assertTrue(
                any("power_limit_w" in err for err in errors),
                f"Expected power_limit_w error, got: {errors}",
            )

    def test_rejects_resume_threshold_gte_stop_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            raw = EXAMPLE_CONFIG.read_text(encoding="utf-8").replace(
                "nvme_sensor1_resume_c = 78.0", "nvme_sensor1_resume_c = 83.0"
            )
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(raw, encoding="utf-8")
            secrets = Path(tmp) / "secrets.env"
            secrets.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")

            cfg = load_config(cfg_path, secrets)
            errors = validate_live_config(cfg)
            self.assertTrue(
                any("nvme_sensor1_resume_c" in err for err in errors),
                f"Expected nvme_sensor1_resume_c error, got: {errors}",
            )

    def test_build_rigel_args_has_no_api_and_correct_user_format(self) -> None:
        cfg = load_config(EXAMPLE_CONFIG, EXAMPLE_SECRETS)
        erg_args = build_rigel_args(
            cfg.profiles["kryptex_erg_sg"], wallet="krx9a8b7c6d", worker="apt3233-rtx5060ti"
        )
        self.assertIn("-a", erg_args)
        self.assertIn("autolykos2", erg_args)
        self.assertIn("--coin", erg_args)
        self.assertIn("erg", erg_args)
        self.assertIn("-o", erg_args)
        self.assertIn("stratum+tcp://erg-sg.kryptex.network:7021", erg_args)
        self.assertIn("-u", erg_args)
        self.assertIn("krx9a8b7c6d", erg_args)
        self.assertIn("-w", erg_args)
        self.assertIn("apt3233-rtx5060ti", erg_args)
        self.assertIn("--no-watchdog", erg_args)
        self.assertIn("--no-colour", erg_args)
        self.assertIn("--stats-interval", erg_args)
        self.assertNotIn("--log-interval", erg_args)
        self.assertNotIn("--api-bind", erg_args)

        rvn_args = build_rigel_args(
            cfg.profiles["kryptex_rvn_sg"], wallet="krx9a8b7c6d", worker="rig1"
        )
        self.assertIn("--coin", rvn_args)
        self.assertIn("rvn", rvn_args)

        cfx_args = build_rigel_args(
            cfg.profiles["kryptex_cfx_sg"], wallet="krx9a8b7c6d", worker="rig1"
        )
        self.assertNotIn("--coin", cfx_args)

    def test_validate_live_config_rejects_bad_wallet_chars_pool_mismatch_and_limits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Case-insensitive placeholder & backslash/whitespace rejected
            for bad_wallet in ("your_wallet", "krx123\\bad", "krx123 bad"):
                secrets = Path(tmp) / "secrets.env"
                secrets.write_text(
                    f"MINER_WALLET={bad_wallet}\nWORKER_NAME=rig1\n", encoding="utf-8"
                )
                cfg = load_config(EXAMPLE_CONFIG, secrets)
                errors = validate_live_config(cfg)
                self.assertTrue(
                    any("MINER_WALLET" in e for e in errors),
                    f"Expected wallet error for {bad_wallet!r}, got {errors}",
                )

            # Kryptex username rejected on 2miners_btc profile
            raw_2m = EXAMPLE_CONFIG.read_text(encoding="utf-8").replace(
                'active_profile = "kryptex_prl_sg"',
                'active_profile = "2miners_rvn_btc"',
            )
            cfg_2m = Path(tmp) / "config_2m.toml"
            cfg_2m.write_text(raw_2m, encoding="utf-8")
            secrets_krx = Path(tmp) / "secrets_krx.env"
            secrets_krx.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            errors_2m = validate_live_config(load_config(cfg_2m, secrets_krx))
            self.assertTrue(any("2miners_btc" in e for e in errors_2m), f"Got: {errors_2m}")

            # Invalid default_power_limit_w & poll_interval_seconds
            raw_bad = (
                EXAMPLE_CONFIG.read_text(encoding="utf-8")
                .replace("default_power_limit_w = 180", "default_power_limit_w = 100")
                .replace("poll_interval_seconds = 10", "poll_interval_seconds = 0")
            )
            cfg_bad = Path(tmp) / "config_bad.toml"
            cfg_bad.write_text(raw_bad, encoding="utf-8")
            errors_bad = validate_live_config(load_config(cfg_bad, secrets_krx))
            self.assertTrue(any("default_power_limit_w" in e for e in errors_bad))
            self.assertTrue(any("poll_interval_seconds" in e for e in errors_bad))

    def test_build_krig_args_and_multi_miner_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            secrets = Path(tmp) / "secrets.env"
            secrets.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=apt3233-rtx5060ti\n", encoding="utf-8")
            cfg = load_config(EXAMPLE_CONFIG, secrets)

            prl_args = build_krig_args(
                cfg.profiles["kryptex_prl_sg"], wallet="krx9a8b7c6d", worker="apt3233-rtx5060ti"
            )
            self.assertEqual(prl_args[:2], ["--coin", "pearl"])
            self.assertIn("--url", prl_args)
            self.assertIn("stratum+ssl://prl-sg.kryptex.network:8048", prl_args)
            self.assertIn("--user", prl_args)
            self.assertIn("krx9a8b7c6d/apt3233-rtx5060ti", prl_args)
            self.assertIn("--no-rocm", prl_args)
            self.assertIn("--no-intel", prl_args)
            self.assertIn("--no-tui", prl_args)
            self.assertNotIn("--api-port", prl_args)

            qtc_args = build_krig_args(
                cfg.profiles["kryptex_qtc_sg"], wallet="krx9a8b7c6d", worker="apt3233-rtx5060ti"
            )
            self.assertEqual(qtc_args[:2], ["--coin", "quantus"])
            self.assertIn("stratum+ssl://qtc-sg.kryptex.network:8049", qtc_args)

            # Dispatch selects krig binary for PRL (default) and rigel binary for ERG
            prl_bin, prl_cmd_args = build_miner_command(cfg)
            self.assertEqual(str(prl_bin), "/opt/gpu-miner/krig/krig-miner")
            self.assertEqual(prl_cmd_args[:2], ["--coin", "pearl"])

            raw_erg = EXAMPLE_CONFIG.read_text(encoding="utf-8").replace(
                'active_profile = "kryptex_prl_sg"',
                'active_profile = "kryptex_erg_sg"',
            )
            erg_cfg_path = Path(tmp) / "erg.toml"
            erg_cfg_path.write_text(raw_erg, encoding="utf-8")
            erg_bin, erg_cmd_args = build_miner_command(load_config(erg_cfg_path, secrets))
            self.assertEqual(str(erg_bin), "/opt/gpu-miner/rigel/rigel")
            self.assertEqual(erg_cmd_args[:2], ["-a", "autolykos2"])

    def test_failover_urls_and_memory_clock_mode_in_args_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            secrets = Path(tmp) / "secrets.env"
            secrets.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            cfg = load_config(EXAMPLE_CONFIG, secrets)

            prl_prof = cfg.profiles["kryptex_prl_sg"]
            self.assertEqual(prl_prof.memory_clock_mode, "default")
            self.assertEqual(cfg.profiles["kryptex_qtc_sg"].memory_clock_mode, "low")
            self.assertIn("stratum+ssl://prl-eu.kryptex.network:8048", prl_prof.failover_urls)
            self.assertIn("stratum+ssl://prl-us.kryptex.network:8048", prl_prof.failover_urls)
            prl_args = build_krig_args(prl_prof, wallet="krx9a8b7c6d", worker="rig1")
            self.assertEqual(prl_args.count("--url"), 3)
            self.assertIn("stratum+ssl://prl-eu.kryptex.network:8048", prl_args)
            self.assertIn("stratum+ssl://prl-us.kryptex.network:8048", prl_args)

            rvn2m_prof = cfg.profiles["2miners_rvn_btc"]
            self.assertEqual(rvn2m_prof.memory_clock_mode, "default")
            rvn2m_args = build_rigel_args(rvn2m_prof, wallet="bc1qexampleaddr", worker="rig1")
            self.assertEqual(rvn2m_args.count("-o"), 3)
            self.assertIn("stratum+tcp://asia-rvn.2miners.com:6060", rvn2m_args)
            self.assertIn("stratum+tcp://us-rvn.2miners.com:6060", rvn2m_args)

            # Unsafe failover URL and invalid memory_clock_mode/low_mem_clock_mhz rejected
            bad_cfg_path = Path(tmp) / "bad.toml"
            bad_text = (
                EXAMPLE_CONFIG.read_text(encoding="utf-8")
                .replace("low_mem_clock_mhz = 810", "low_mem_clock_mhz = 200")
                .replace(
                    'stratum+ssl://prl-eu.kryptex.network:8048',
                    'stratum+ssl://prl-eu.kryptex.network:8048;rm -rf /',
                )
            )
            bad_cfg_path.write_text(bad_text, encoding="utf-8")
            errors = validate_live_config(load_config(bad_cfg_path, secrets))
            self.assertTrue(any("low_mem_clock_mhz" in e for e in errors), f"Got: {errors}")
            self.assertTrue(any("failover" in e.lower() for e in errors), f"Got: {errors}")

    def test_legacy_config_without_new_sections_loads_with_safe_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            legacy_cfg = Path(tmp) / "legacy.toml"
            legacy_cfg.write_text(
                '[general]\nactive_profile = "kryptex_prl_sg"\npoll_interval_seconds = 10\n'
                'rigel_version = "1.23.2"\n'
                'rigel_sha256 = "eae492ffb64aeb4ab4ba7e66631567984a31d5adb1ef547bda6601aee1793f0d"\n\n'
                '[gpu]\npower_limit_w = 150\ndefault_power_limit_w = 180\nlock_core_clock_mhz = 2000\n'
                'min_core_clock_mhz = 300\nvram_pause_threshold_mib = 3584\n'
                'vram_resume_threshold_mib = 2560\nvram_resume_hold_seconds = 60\n\n'
                '[thermal]\ngpu_stop_c = 72.0\ngpu_resume_c = 60.0\nnvme_sensor1_stop_c = 83.0\n'
                'nvme_sensor1_resume_c = 78.0\nnvme_composite_stop_c = 65.0\n'
                'nvme_composite_resume_c = 58.0\ncooldown_seconds = 300\nbreaker_max_trips = 3\n'
                'breaker_window_seconds = 3600\nmax_telemetry_errors = 3\n\n'
                '[alerts]\ncooldown_seconds = 300\nzero_hashrate_alert_seconds = 300\n\n'
                '[profiles.kryptex_prl_sg]\nminer = "krig"\npool_type = "kryptex"\n'
                'algorithm = "pearl"\ncoin = "pearl"\n'
                'url = "stratum+ssl://prl-sg.kryptex.network:8048"\npassword = "x"\n\n'
                '[profiles.kryptex_qtc_sg]\nminer = "krig"\npool_type = "kryptex"\n'
                'algorithm = "quantus"\ncoin = "quantus"\n'
                'url = "stratum+ssl://qtc-sg.kryptex.network:8049"\npassword = "x"\n',
                encoding="utf-8",
            )
            secrets = Path(tmp) / "secrets.env"
            secrets.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            cfg = load_config(legacy_cfg, secrets)
            self.assertEqual(cfg.gpu.low_mem_clock_mhz, 810)
            self.assertEqual(cfg.profiles["kryptex_prl_sg"].memory_clock_mode, "default")
            self.assertEqual(cfg.profiles["kryptex_qtc_sg"].memory_clock_mode, "low")
            self.assertEqual(cfg.profiles["kryptex_prl_sg"].failover_urls, ())
            self.assertTrue(cfg.thermal.dynamic_throttle_enabled)
            self.assertTrue(cfg.alerts.zero_hashrate_auto_restart)
            self.assertFalse(cfg.profitability.auto_switch_enabled)
            self.assertFalse(cfg.gpu.oc_offset_enabled)
            self.assertEqual(cfg.gpu.core_clock_offset_mhz, 0)
            self.assertEqual(cfg.gpu.mem_clock_offset_mhz, 0)
            self.assertEqual(cfg.secrets.oc_unlock_pass, "")
            self.assertEqual(validate_live_config(cfg), [])

    def test_parses_oc_unlock_pass_and_rejects_unsafe_oc_offsets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            secrets = Path(tmp) / "secrets.env"
            secrets.write_text(
                "MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\nOC_UNLOCK_PASS=987654\n",
                encoding="utf-8",
            )
            cfg_ok = load_config(EXAMPLE_CONFIG, secrets)
            self.assertEqual(cfg_ok.secrets.oc_unlock_pass, "987654")
            self.assertEqual(validate_live_config(cfg_ok), [])

            bad_cfg_path = Path(tmp) / "bad_oc.toml"
            bad_cfg_path.write_text(
                EXAMPLE_CONFIG.read_text(encoding="utf-8")
                .replace("core_clock_offset_mhz = 0", "core_clock_offset_mhz = 600")
                .replace("mem_clock_offset_mhz = 0", "mem_clock_offset_mhz = 4000"),
                encoding="utf-8",
            )
            errs = validate_live_config(load_config(bad_cfg_path, secrets))
            self.assertTrue(any("core_clock_offset_mhz" in e for e in errs), f"Got: {errs}")
            self.assertTrue(any("mem_clock_offset_mhz" in e for e in errs), f"Got: {errs}")


if __name__ == "__main__":
    unittest.main()
