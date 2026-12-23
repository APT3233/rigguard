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
        self.assertEqual(cfg.active_profile, "kryptex_erg_sg")
        self.assertEqual(cfg.gpu.power_limit_w, 150)
        self.assertEqual(cfg.gpu.default_power_limit_w, 180)
        self.assertEqual(cfg.gpu.lock_core_clock_mhz, 2000)
        self.assertEqual(cfg.thermal.gpu_stop_c, 72.0)
        self.assertEqual(cfg.thermal.nvme_sensor1_stop_c, 83.0)
        self.assertEqual(cfg.thermal.nvme_composite_stop_c, 65.0)
        self.assertEqual(cfg.thermal.breaker_max_trips, 3)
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
                'active_profile = "kryptex_erg_sg"',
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

            # Dispatch selects krig binary for PRL and rigel binary for ERG
            raw_prl = EXAMPLE_CONFIG.read_text(encoding="utf-8").replace(
                'active_profile = "kryptex_erg_sg"',
                'active_profile = "kryptex_prl_sg"',
            )
            prl_cfg_path = Path(tmp) / "prl.toml"
            prl_cfg_path.write_text(raw_prl, encoding="utf-8")
            prl_bin, prl_cmd_args = build_miner_command(load_config(prl_cfg_path, secrets))
            self.assertEqual(str(prl_bin), "/opt/gpu-miner/krig/krig-miner")
            self.assertEqual(prl_cmd_args[:2], ["--coin", "pearl"])

            erg_bin, erg_cmd_args = build_miner_command(cfg)
            self.assertEqual(str(erg_bin), "/opt/gpu-miner/rigel/rigel")
            self.assertEqual(erg_cmd_args[:2], ["-a", "autolykos2"])


if __name__ == "__main__":
    unittest.main()
