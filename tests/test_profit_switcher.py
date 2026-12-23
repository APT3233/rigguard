from pathlib import Path
import tempfile
import unittest

from minner.config import load_config
from minner.earnings import CoinProfitability, TopCoinsReport
from minner.profit_switcher import evaluate_profit_switch


REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_CONFIG = REPO_ROOT / "config" / "config.example.toml"


def _coin(
    rank: int,
    profile_name: str,
    ticker: str,
    net_daily: float,
    *,
    is_active: bool = False,
) -> CoinProfitability:
    return CoinProfitability(
        rank=rank,
        profile_name=profile_name,
        ticker=ticker,
        coin_name=ticker.upper(),
        miner="krig" if ticker in ("prl", "qtc") else "rigel",
        algorithm="pearl" if ticker == "prl" else ticker,
        price_usd=1.0,
        est_hashrate_str="90 TH/s",
        is_live_hashrate=is_active,
        est_daily_coins=net_daily,
        est_daily_usd=net_daily,
        est_monthly_usd=net_daily * 30.0,
        is_active=is_active,
        est_daily_net_usd=net_daily,
        est_monthly_net_usd=net_daily * 30.0,
    )


def _load_cfg(replacements: dict[str, str] | None = None):
    with tempfile.TemporaryDirectory() as tmp:
        raw = EXAMPLE_CONFIG.read_text(encoding="utf-8")
        for old, new in (replacements or {}).items():
            raw = raw.replace(old, new)
        cfg_path = Path(tmp) / "config.toml"
        cfg_path.write_text(raw, encoding="utf-8")
        sec_path = Path(tmp) / "secrets.env"
        sec_path.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
        return load_config(cfg_path, sec_path)


class TestProfitSwitcher(unittest.TestCase):
    def test_requires_gain_threshold_and_consecutive_confirm_checks(self) -> None:
        cfg = _load_cfg({"auto_switch_enabled = false": "auto_switch_enabled = true"})

        # Only +8% better (< 12% min_gain_percent) -> no switch, streak 0
        rep_small = TopCoinsReport(
            gpu_name="RTX 5060 Ti",
            usd_to_vnd=25500.0,
            coins=[
                _coin(1, "kryptex_qtc_sg", "qtc", 1.08),
                _coin(2, "kryptex_prl_sg", "prl", 1.00, is_active=True),
            ],
        )
        d0 = evaluate_profit_switch(
            "kryptex_prl_sg",
            rep_small,
            cfg,
            last_switch_at=None,
            pending_profile=None,
            pending_hits=0,
            now_ts=10000.0,
        )
        self.assertFalse(d0.should_switch)
        self.assertEqual(d0.pending_hits, 0)
        self.assertIsNone(d0.pending_profile)

        # +20% better on check #1 -> confirm_checks=2 so pending_hits=1, no switch yet
        rep_big = TopCoinsReport(
            gpu_name="RTX 5060 Ti",
            usd_to_vnd=25500.0,
            coins=[
                _coin(1, "kryptex_qtc_sg", "qtc", 1.20),
                _coin(2, "kryptex_prl_sg", "prl", 1.00, is_active=True),
            ],
        )
        d1 = evaluate_profit_switch(
            "kryptex_prl_sg",
            rep_big,
            cfg,
            last_switch_at=None,
            pending_profile=None,
            pending_hits=0,
            now_ts=10000.0,
        )
        self.assertFalse(d1.should_switch)
        self.assertEqual(d1.pending_profile, "kryptex_qtc_sg")
        self.assertEqual(d1.pending_hits, 1)

        # If next check flips to a different coin (cfx), streak resets to 1 for cfx
        rep_flip = TopCoinsReport(
            gpu_name="RTX 5060 Ti",
            usd_to_vnd=25500.0,
            coins=[
                _coin(1, "kryptex_cfx_sg", "cfx", 1.25),
                _coin(2, "kryptex_prl_sg", "prl", 1.00, is_active=True),
            ],
        )
        d_flip = evaluate_profit_switch(
            "kryptex_prl_sg",
            rep_flip,
            cfg,
            last_switch_at=None,
            pending_profile=d1.pending_profile,
            pending_hits=d1.pending_hits,
            now_ts=11800.0,
        )
        self.assertFalse(d_flip.should_switch)
        self.assertEqual(d_flip.pending_profile, "kryptex_cfx_sg")
        self.assertEqual(d_flip.pending_hits, 1)

        # Consecutive win #2 for cfx -> should_switch=True!
        d2 = evaluate_profit_switch(
            "kryptex_prl_sg",
            rep_flip,
            cfg,
            last_switch_at=None,
            pending_profile=d_flip.pending_profile,
            pending_hits=d_flip.pending_hits,
            now_ts=13600.0,
        )
        self.assertTrue(d2.should_switch)
        self.assertEqual(d2.target_profile, "kryptex_cfx_sg")
        self.assertEqual(d2.pending_hits, 0)
        self.assertIsNone(d2.pending_profile)

    def test_enforces_min_dwell_seconds_allowed_profiles_profit_floor_and_non_kryptex_safety(self) -> None:
        cfg = _load_cfg(
            {
                "auto_switch_enabled = false": "auto_switch_enabled = true",
                "min_net_profit_usd_per_day = 0.0": "min_net_profit_usd_per_day = 0.50",
                "allowed_profiles = []": 'allowed_profiles = ["kryptex_prl_sg", "kryptex_qtc_sg"]',
            }
        )

        # 1. Within min_dwell_seconds (3600s) -> refuses switch
        rep = TopCoinsReport(
            gpu_name="RTX 5060 Ti",
            usd_to_vnd=25500.0,
            coins=[
                _coin(1, "kryptex_qtc_sg", "qtc", 2.00),
                _coin(2, "kryptex_prl_sg", "prl", 1.00, is_active=True),
            ],
        )
        d_dwell = evaluate_profit_switch(
            "kryptex_prl_sg",
            rep,
            cfg,
            last_switch_at=10000.0,
            pending_profile="kryptex_qtc_sg",
            pending_hits=1,
            now_ts=12000.0,
        )
        self.assertFalse(d_dwell.should_switch)

        # 2. Candidate outside allowed_profiles (cfx) -> ignored even if #1
        rep_disallowed = TopCoinsReport(
            gpu_name="RTX 5060 Ti",
            usd_to_vnd=25500.0,
            coins=[
                _coin(1, "kryptex_cfx_sg", "cfx", 3.00),
                _coin(2, "kryptex_prl_sg", "prl", 1.00, is_active=True),
            ],
        )
        d_allow = evaluate_profit_switch(
            "kryptex_prl_sg",
            rep_disallowed,
            cfg,
            last_switch_at=None,
            pending_profile="kryptex_cfx_sg",
            pending_hits=1,
            now_ts=20000.0,
        )
        self.assertFalse(d_allow.should_switch)

        # 3. Candidate below min_net_profit_usd_per_day (0.50) -> refuses switch
        rep_low = TopCoinsReport(
            gpu_name="RTX 5060 Ti",
            usd_to_vnd=25500.0,
            coins=[
                _coin(1, "kryptex_qtc_sg", "qtc", 0.40),
                _coin(2, "kryptex_prl_sg", "prl", 0.20, is_active=True),
            ],
        )
        d_floor = evaluate_profit_switch(
            "kryptex_prl_sg",
            rep_low,
            cfg,
            last_switch_at=None,
            pending_profile="kryptex_qtc_sg",
            pending_hits=1,
            now_ts=20000.0,
        )
        self.assertFalse(d_floor.should_switch)

        # 4. Non-kryptex or unknown profile (2miners_rvn_btc with krx wallet) -> ignored
        cfg_all = _load_cfg({"auto_switch_enabled = false": "auto_switch_enabled = true"})
        rep_2m = TopCoinsReport(
            gpu_name="RTX 5060 Ti",
            usd_to_vnd=25500.0,
            coins=[
                _coin(1, "2miners_rvn_btc", "rvn", 5.00),
                _coin(2, "kryptex_prl_sg", "prl", 1.00, is_active=True),
            ],
        )
        d_2m = evaluate_profit_switch(
            "kryptex_prl_sg",
            rep_2m,
            cfg_all,
            last_switch_at=None,
            pending_profile="2miners_rvn_btc",
            pending_hits=1,
            now_ts=20000.0,
        )
        self.assertFalse(d_2m.should_switch)

    def test_refuses_switch_on_partial_api_errors_or_zeroed_active_coin(self) -> None:
        cfg = _load_cfg({"auto_switch_enabled = false": "auto_switch_enabled = true"})

        # 1. Partial API outage (report.errors non-empty) must NEVER advance streak or switch
        rep_partial = TopCoinsReport(
            gpu_name="RTX 5060 Ti",
            usd_to_vnd=25500.0,
            coins=[
                _coin(1, "kryptex_qtc_sg", "qtc", 2.00),
                _coin(2, "kryptex_prl_sg", "prl", 1.00, is_active=True),
            ],
            errors=["info:cfx: timed out"],
        )
        d_err = evaluate_profit_switch(
            "kryptex_prl_sg",
            rep_partial,
            cfg,
            last_switch_at=None,
            pending_profile="kryptex_qtc_sg",
            pending_hits=1,
            now_ts=20000.0,
        )
        self.assertFalse(d_err.should_switch)
        self.assertEqual(d_err.pending_hits, 1)

        # 2. Zeroed active gross revenue ($0.00) must NOT synthesize a +100% gain switch
        rep_zero = TopCoinsReport(
            gpu_name="RTX 5060 Ti",
            usd_to_vnd=25500.0,
            coins=[
                _coin(1, "kryptex_qtc_sg", "qtc", 1.00),
                _coin(2, "kryptex_prl_sg", "prl", 0.00, is_active=True),
            ],
        )
        d_zero = evaluate_profit_switch(
            "kryptex_prl_sg",
            rep_zero,
            cfg,
            last_switch_at=None,
            pending_profile="kryptex_qtc_sg",
            pending_hits=1,
            now_ts=20000.0,
        )
        self.assertFalse(d_zero.should_switch)


if __name__ == "__main__":
    unittest.main()
