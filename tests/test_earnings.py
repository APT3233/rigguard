from pathlib import Path
import tempfile
import unittest

from minner.config import load_config
from minner.earnings import (
    estimate_daily_coin_reward,
    fetch_kryptex_earnings,
    fetch_top_profitable_coins,
    parse_hashrate_to_hs,
    profile_to_kryptex_ticker,
)
from minner.telemetry import GpuHardwareInfo


REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_CONFIG = REPO_ROOT / "config" / "config.example.toml"


class TestEarnings(unittest.TestCase):
    def test_parse_hashrate_to_hs(self) -> None:
        self.assertAlmostEqual(parse_hashrate_to_hs("88.98 TH/s") or 0.0, 88.98e12, delta=1e9)
        self.assertAlmostEqual(parse_hashrate_to_hs("114.9 MH/s") or 0.0, 114.9e6, delta=1e3)
        self.assertAlmostEqual(parse_hashrate_to_hs("8.30 kH/s") or 0.0, 8300.0, delta=1.0)
        self.assertIsNone(parse_hashrate_to_hs(None))
        self.assertIsNone(parse_hashrate_to_hs("N/A"))

    def test_profile_to_kryptex_ticker_mapping(self) -> None:
        cfg = load_config(EXAMPLE_CONFIG, REPO_ROOT / "config" / "secrets.env.example")
        self.assertEqual(profile_to_kryptex_ticker(cfg.profiles["kryptex_prl_sg"]), "prl")
        self.assertEqual(profile_to_kryptex_ticker(cfg.profiles["kryptex_qtc_sg"]), "qtc")
        self.assertEqual(profile_to_kryptex_ticker(cfg.profiles["kryptex_cfx_sg"]), "cfx")
        self.assertEqual(profile_to_kryptex_ticker(cfg.profiles["kryptex_xel_sg"]), "xel")
        self.assertEqual(profile_to_kryptex_ticker(cfg.profiles["kryptex_erg_sg"]), "erg")
        self.assertEqual(profile_to_kryptex_ticker(cfg.profiles["kryptex_rvn_sg"]), "rvn")
        self.assertIsNone(profile_to_kryptex_ticker(cfg.profiles["2miners_rvn_btc"]))

    def test_estimate_daily_coin_reward_math(self) -> None:
        # 86.24 TH/s on Pearl net_hashrate 1.1204276e20, block_reward=2078.01, block_time=194, fee=0.03
        coins_per_day = estimate_daily_coin_reward(
            hashrate_hs=86.24e12,
            net_hashrate_hs=1.1204276e20,
            block_reward=2078.01,
            block_time_s=194.0,
            pool_fee=0.03,
        )
        self.assertAlmostEqual(coins_per_day, 0.691, places=2)

    def test_fetch_kryptex_earnings_aggregates_coins_and_converts_usd_vnd_btc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                EXAMPLE_CONFIG.read_text(encoding="utf-8").replace(
                    'active_profile = "kryptex_erg_sg"',
                    'active_profile = "kryptex_prl_sg"',
                ),
                encoding="utf-8",
            )
            secrets_path = Path(tmp) / "secrets.env"
            secrets_path.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            cfg = load_config(cfg_path, secrets_path)

            def fake_get_json(url: str):
                if url.endswith("/api/v1/coin/btc/price/chart"):
                    return [{"timestamp": 1, "price": 50000.0}]
                if url.endswith("/api/v1/coin/prl/price/chart"):
                    return [{"timestamp": 1, "price": 1.50}]
                if url.endswith("/api/v1/coin/erg/price/chart"):
                    return [{"timestamp": 1, "price": 0.20}]
                if url.endswith("/prl/api/v1/miner/payouts/krx9a8b7c6d/stats"):
                    return {"paid": 2.0, "unpaid": 0.5, "reward": {"week": 2.5, "month": 2.5}}
                if url.endswith("/erg/api/v1/miner/payouts/krx9a8b7c6d/stats"):
                    return {"paid": 0.0, "unpaid": 1.0, "reward": {"week": 1.0, "month": 1.0}}
                if url.endswith("/prl/api/v1/pool/info"):
                    return {
                        "net_hashrate": 1.1204276e20,
                        "block_reward": 2078.01,
                        "block_time": 194.0,
                        "fee": 0.03,
                    }
                if "/payouts/" in url:
                    return {"paid": 0.0, "unpaid": 0.0, "reward": {"week": 0.0, "month": 0.0}}
                if "/price/chart" in url:
                    return [{"timestamp": 1, "price": 1.0}]
                raise RuntimeError(f"Unexpected URL: {url}")

            summary = fetch_kryptex_earnings(
                cfg=cfg,
                live_hashrate_str="86.24 TH/s",
                usd_to_vnd=25500.0,
                http_get_json=fake_get_json,
            )
            # PRL unpaid 0.5*1.50=0.75 + ERG unpaid 1.0*0.20=0.20 => 0.95 USD
            self.assertAlmostEqual(summary.total_unpaid_usd, 0.95, places=3)
            # PRL paid 2.0*1.50=3.00 USD
            self.assertAlmostEqual(summary.total_paid_usd, 3.00, places=3)
            self.assertAlmostEqual(summary.total_week_usd, 3.95, places=3)
            self.assertAlmostEqual(summary.btc_price_usd or 0.0, 50000.0, places=1)
            self.assertIsNotNone(summary.est_daily_usd)
            assert summary.est_daily_usd is not None
            self.assertAlmostEqual(summary.est_daily_usd, 0.691 * 1.50, places=2)
            self.assertEqual(summary.active_ticker, "prl")

    def test_fetch_top_profitable_coins_ranks_top5_and_adapts_by_gpu(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                EXAMPLE_CONFIG.read_text(encoding="utf-8").replace(
                    'active_profile = "kryptex_erg_sg"',
                    'active_profile = "kryptex_prl_sg"',
                ),
                encoding="utf-8",
            )
            secrets_path = Path(tmp) / "secrets.env"
            secrets_path.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            cfg = load_config(cfg_path, secrets_path)

            # Construct pool info where QTC > PRL > CFX > XEL > RVN > ERG (6 coins -> top 5 drops ERG)
            pool_data = {
                "prl": (1.40, 1.1e20, 2000.0, 200.0, 0.03),   # ~$1.03/d
                "qtc": (50.0, 1.0e13, 100.0, 60.0, 0.03),     # ~$25.1/d (#1)
                "cfx": (0.03, 3.0e11, 1.0, 1.2, 0.03),        # ~$0.47/d (#3)
                "xel": (0.12, 1.6e7, 1.0, 15.0, 0.03),        # ~$0.35/d (#4)
                "rvn": (0.001, 4.0e11, 2500.0, 60.0, 0.03),   # ~$0.24/d (#5)
                "erg": (0.10, 6.0e11, 15.0, 120.0, 0.03),     # ~$0.018/d (#6 dropped)
            }

            def fake_get_json(url: str):
                for t, (price, net_hr, blk_rew, blk_t, fee) in pool_data.items():
                    if url.endswith(f"/api/v1/coin/{t}/price/chart"):
                        return [{"timestamp": 1, "price": price}]
                    if url.endswith(f"/{t}/api/v1/pool/info"):
                        return {
                            "net_hashrate": net_hr,
                            "block_reward": blk_rew,
                            "block_time": blk_t,
                            "fee": fee,
                        }
                raise RuntimeError(f"Unexpected URL: {url}")

            hw_5060 = GpuHardwareInfo("NVIDIA GeForce RTX 5060 Ti", 150, 180, 198, 3090, 16311)
            hw_3060 = GpuHardwareInfo("NVIDIA GeForce RTX 3060", 100, 170, 185, 2100, 12288)

            top_5060 = fetch_top_profitable_coins(
                cfg=cfg,
                hw=hw_5060,
                live_hashrate_str="96.50 TH/s",
                limit=5,
                http_get_json=fake_get_json,
            )
            self.assertEqual(len(top_5060.coins), 5)
            self.assertEqual(top_5060.coins[0].ticker, "qtc")
            self.assertEqual(top_5060.coins[0].rank, 1)
            self.assertEqual(top_5060.coins[1].ticker, "prl")
            self.assertTrue(top_5060.coins[1].is_active)
            self.assertTrue(top_5060.coins[1].is_live_hashrate)
            self.assertEqual(top_5060.coins[1].est_hashrate_str, "96.50 TH/s")
            # Strictly sorted descending by est_daily_usd and ERG (#6) dropped
            daily_vals = [c.est_daily_usd for c in top_5060.coins]
            self.assertEqual(daily_vals, sorted(daily_vals, reverse=True))
            self.assertNotIn("erg", [c.ticker for c in top_5060.coins])

            top_3060 = fetch_top_profitable_coins(
                cfg=cfg,
                hw=hw_3060,
                live_hashrate_str=None,
                limit=5,
                http_get_json=fake_get_json,
            )
            self.assertEqual(len(top_3060.coins), 5)
            # RTX 3060 should estimate lower daily USD than RTX 5060 Ti on the same coin
            self.assertLess(top_3060.coins[0].est_daily_usd, top_5060.coins[0].est_daily_usd)

            # Stale cross-coin hashrate (e.g. 94 TH/s PRL log line right after switching to ERG) must be ignored
            erg_cfg_path = Path(tmp) / "erg.toml"
            erg_cfg_path.write_text(
                EXAMPLE_CONFIG.read_text(encoding="utf-8").replace(
                    'active_profile = "kryptex_prl_sg"',
                    'active_profile = "kryptex_erg_sg"',
                ),
                encoding="utf-8",
            )
            cfg_erg = load_config(erg_cfg_path, secrets_path)
            top_stale = fetch_top_profitable_coins(
                cfg=cfg_erg,
                hw=hw_5060,
                live_hashrate_str="94.00 TH/s",
                limit=5,
                http_get_json=fake_get_json,
            )
            self.assertNotIn("erg", [c.ticker for c in top_stale.coins])

    def test_net_profit_ranking_subtracts_dev_fee_and_electricity_cost_and_uses_benchmarks(self) -> None:
        from minner.benchmarks import ProfileBenchmark
        from minner.earnings import miner_dev_fee

        self.assertEqual(miner_dev_fee("krig", "pearl", "kryptex"), 0.0)
        self.assertEqual(miner_dev_fee("rigel", "octopus", "kryptex"), 0.02)
        self.assertEqual(miner_dev_fee("rigel", "autolykos2", "kryptex"), 0.01)

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                EXAMPLE_CONFIG.read_text(encoding="utf-8").replace(
                    "electricity_cost_usd_per_kwh = 0.0",
                    "electricity_cost_usd_per_kwh = 0.12",
                ),
                encoding="utf-8",
            )
            secrets_path = Path(tmp) / "secrets.env"
            secrets_path.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            cfg = load_config(cfg_path, secrets_path)

            # Construct pool data where PRL (krig, 0% dev fee) and CFX (rigel/octopus, 2% dev fee)
            # both produce exactly $1.00/day BEFORE dev fee & electricity at benchmark hashrates
            # (with 0% pool fee for clean exact arithmetic).
            # PRL benchmark: 100 TH/s @ 90W -> gross=$1.00, power=0.09*24*0.12=$0.2592 -> net=$0.7408
            # CFX benchmark: 100 MH/s @ 150W -> after 2% dev fee gross=$0.98, power=0.15*24*0.12=$0.4320 -> net=$0.5480
            pool_data = {
                "prl": (1.0, 86400.0 * 100.0e12, 1.0, 1.0, 0.0),
                "cfx": (1.0, 86400.0 * 100.0e6, 1.0, 1.0, 0.0),
            }

            def fake_get_json(url: str):
                for t, (price, net_hr, blk_rew, blk_t, fee) in pool_data.items():
                    if url.endswith(f"/api/v1/coin/{t}/price/chart"):
                        return [{"timestamp": 1, "price": price}]
                    if url.endswith(f"/{t}/api/v1/pool/info"):
                        return {
                            "net_hashrate": net_hr,
                            "block_reward": blk_rew,
                            "block_time": blk_t,
                            "fee": fee,
                        }
                raise RuntimeError(f"Unavailable: {url}")

            benchmarks = {
                "kryptex_prl_sg@2000:default": ProfileBenchmark(
                    "kryptex_prl_sg", 2000, "default", 100.0e12, 90.0, 10, 1000.0
                ),
                "kryptex_cfx_sg@2000:default": ProfileBenchmark(
                    "kryptex_cfx_sg", 2000, "default", 100.0e6, 150.0, 10, 1000.0
                ),
            }
            hw_5060 = GpuHardwareInfo("NVIDIA GeForce RTX 5060 Ti", 150, 180, 198, 3090, 16311)
            report = fetch_top_profitable_coins(
                cfg=cfg,
                hw=hw_5060,
                live_hashrate_str=None,
                limit=5,
                http_get_json=fake_get_json,
                benchmarks=benchmarks,
            )
            self.assertEqual([c.ticker for c in report.coins], ["prl", "cfx"])
            prl, cfx = report.coins
            self.assertTrue(prl.has_measured_benchmark)
            self.assertTrue(cfx.has_measured_benchmark)
            self.assertAlmostEqual(prl.est_daily_usd, 1.00, places=3)
            self.assertAlmostEqual(prl.est_daily_power_cost_usd, 0.2592, places=3)
            self.assertAlmostEqual(prl.net_daily_usd, 0.7408, places=3)
            self.assertAlmostEqual(cfx.est_daily_usd, 0.98, places=3)
            self.assertAlmostEqual(cfx.est_daily_power_cost_usd, 0.4320, places=3)
            self.assertAlmostEqual(cfx.net_daily_usd, 0.5480, places=3)

    def test_skips_zeroed_pool_info_and_uses_default_mem_key_when_low_mem_clock_disabled(self) -> None:
        from minner.benchmarks import ProfileBenchmark

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                EXAMPLE_CONFIG.read_text(encoding="utf-8").replace(
                    "low_mem_clock_mhz = 810", "low_mem_clock_mhz = 0"
                ),
                encoding="utf-8",
            )
            secrets_path = Path(tmp) / "secrets.env"
            secrets_path.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            cfg = load_config(cfg_path, secrets_path)

            def fake_get_json(url: str):
                if url.endswith("/api/v1/coin/prl/price/chart"):
                    return [{"timestamp": 1, "price": 1.0}]
                if url.endswith("/prl/api/v1/pool/info"):
                    return {"net_hashrate": 0, "block_reward": 2000.0, "block_time": 194.0, "fee": 0.03}
                if url.endswith("/api/v1/coin/qtc/price/chart"):
                    return [{"timestamp": 1, "price": 1.0}]
                if url.endswith("/qtc/api/v1/pool/info"):
                    return {"net_hashrate": 86400.0 * 300.0e6, "block_reward": 1.0, "block_time": 1.0, "fee": 0.0}
                raise RuntimeError("unused")

            benchmarks = {
                "kryptex_qtc_sg@2000:low": ProfileBenchmark(
                    "kryptex_qtc_sg", 2000, "low", 500.0e6, 90.0, 5, 1000.0
                ),
                "kryptex_qtc_sg@2000:default": ProfileBenchmark(
                    "kryptex_qtc_sg", 2000, "default", 300.0e6, 120.0, 5, 1000.0
                ),
            }
            hw_5060 = GpuHardwareInfo("NVIDIA GeForce RTX 5060 Ti", 150, 180, 198, 3090, 16311)
            report = fetch_top_profitable_coins(
                cfg=cfg,
                hw=hw_5060,
                live_hashrate_str=None,
                limit=5,
                http_get_json=fake_get_json,
                benchmarks=benchmarks,
            )
            # PRL had net_hashrate=0 -> must be skipped and recorded in report.errors
            self.assertNotIn("prl", [c.ticker for c in report.coins])
            self.assertTrue(any("prl" in e for e in report.errors))
            # QTC with low_mem_clock_mhz=0 must match @2000:default (300 MH/s, $1.00/day), NOT @2000:low (500 MH/s)
            qtc = next(c for c in report.coins if c.ticker == "qtc")
            self.assertAlmostEqual(qtc.est_daily_usd, 1.00, places=3)


if __name__ == "__main__":
    unittest.main()
