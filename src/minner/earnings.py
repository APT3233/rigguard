"""Live Kryptex Pool earnings, balance, and USD/VND/BTC estimation via public JSON API."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import json
import logging
import re
from typing import Any
from urllib.parse import quote
import urllib.request

from minner.benchmarks import ProfileBenchmark, lookup_benchmark
from minner.config import AppConfig, PoolProfile
from minner.gpu_tiers import resolve_target_mem_clock_mhz, resolve_tier_for_clock, short_gpu_name
from minner.telemetry import GpuHardwareInfo


LOGGER = logging.getLogger("minner.earnings")
KRYPTEX_API_BASE = "https://pool.kryptex.com"
DEFAULT_USD_TO_VND = 25500.0

RIGEL_DEV_FEES: dict[str, float] = {
    "octopus": 0.02,
    "autolykos2": 0.01,
    "kawpow": 0.01,
    "xelishashv3": 0.01,
    "ethash": 0.007,
    "etchash": 0.007,
}
MINER_DEV_FEES: dict[str, dict[str, float]] = {
    "krig": {"kryptex": 0.0, "default": 0.03},
    "rigel": RIGEL_DEV_FEES,
}


def miner_dev_fee(miner: str, algorithm: str, pool_type: str = "kryptex") -> float:
    """Return effective miner developer fee fraction (e.g. 0.0 for KRig on Kryptex, 0.02 for Rigel Octopus)."""
    m = miner.strip().lower()
    if m == "krig":
        return 0.0 if pool_type.strip().lower() == "kryptex" else 0.03
    if m == "rigel":
        return RIGEL_DEV_FEES.get(algorithm.strip().lower(), 0.01)
    return 0.0

COIN_TO_KRYPTEX_TICKER: dict[str, str] = {
    "pearl": "prl",
    "prl": "prl",
    "quantus": "qtc",
    "qtc": "qtc",
    "conflux": "cfx",
    "cfx": "cfx",
    "ergo": "erg",
    "erg": "erg",
    "ravencoin": "rvn",
    "rvn": "rvn",
    "xelis": "xel",
    "xel": "xel",
}

UNIT_MULTIPLIERS: dict[str, float] = {
    "h/s": 1.0,
    "kh/s": 1e3,
    "mh/s": 1e6,
    "gh/s": 1e9,
    "th/s": 1e12,
    "ph/s": 1e15,
}

COIN_DISPLAY_NAMES: dict[str, str] = {
    "prl": "Pearl (PRL)",
    "qtc": "Quantus (QTC)",
    "cfx": "Conflux (CFX)",
    "xel": "Xelis (XEL)",
    "rvn": "Ravencoin (RVN)",
    "erg": "Ergo (ERG)",
}

# Calibrated reference hashrates (H/s) for ranking Kryptex Pool GPU coins per GPU family.
RTX5060TI_REFERENCE_HASHRATES: dict[str, float] = {
    "prl": 94.0e12,
    "qtc": 360.0e6,
    "cfx": 68.0e6,
    "xel": 8.30e3,
    "rvn": 28.0e6,
    "erg": 105.0e6,
}

RTX3060_REFERENCE_HASHRATES: dict[str, float] = {
    "prl": 55.0e12,
    "qtc": 220.0e6,
    "cfx": 36.0e6,
    "xel": 6.00e3,
    "rvn": 22.0e6,
    "erg": 95.0e6,
}

HASHRATE_PARSE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([kMGTP]?H/s)", re.IGNORECASE)


@dataclass(frozen=True)
class CoinEarnings:
    ticker: str
    unpaid_coins: float
    paid_coins: float
    week_coins: float
    month_coins: float
    price_usd: float

    @property
    def unpaid_usd(self) -> float:
        return self.unpaid_coins * self.price_usd

    @property
    def paid_usd(self) -> float:
        return self.paid_coins * self.price_usd

    @property
    def week_usd(self) -> float:
        return self.week_coins * self.price_usd

    @property
    def month_usd(self) -> float:
        return self.month_coins * self.price_usd

    @property
    def total_coins(self) -> float:
        return self.unpaid_coins + self.paid_coins

    @property
    def total_usd(self) -> float:
        return self.unpaid_usd + self.paid_usd


@dataclass(frozen=True)
class EarningsSummary:
    active_ticker: str | None
    active_price_usd: float | None
    btc_price_usd: float | None
    usd_to_vnd: float
    live_hashrate_str: str | None
    est_daily_coins: float | None
    est_daily_usd: float | None
    est_monthly_usd: float | None
    total_unpaid_usd: float
    total_paid_usd: float
    total_week_usd: float
    total_month_usd: float
    coins: list[CoinEarnings] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def total_all_usd(self) -> float:
        return self.total_unpaid_usd + self.total_paid_usd


@dataclass(frozen=True)
class CoinProfitability:
    rank: int
    profile_name: str
    ticker: str
    coin_name: str
    miner: str
    algorithm: str
    price_usd: float
    est_hashrate_str: str
    is_live_hashrate: bool
    est_daily_coins: float
    est_daily_usd: float
    est_monthly_usd: float
    is_active: bool
    dev_fee: float = 0.0
    est_power_w: float = 0.0
    est_daily_power_cost_usd: float = 0.0
    est_daily_net_usd: float | None = None
    est_monthly_net_usd: float | None = None
    has_measured_benchmark: bool = False

    @property
    def net_daily_usd(self) -> float:
        return self.est_daily_usd if self.est_daily_net_usd is None else self.est_daily_net_usd

    @property
    def net_monthly_usd(self) -> float:
        return self.est_monthly_usd if self.est_monthly_net_usd is None else self.est_monthly_net_usd


@dataclass(frozen=True)
class TopCoinsReport:
    gpu_name: str
    usd_to_vnd: float
    coins: list[CoinProfitability] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    electricity_cost_usd_per_kwh: float = 0.0


def format_hashrate_hs(hashrate_hs: float) -> str:
    """Format raw H/s into a human-readable string like '94.0 TH/s' or '8.30 kH/s'."""
    for threshold, suffix in (
        (1e15, "PH/s"),
        (1e12, "TH/s"),
        (1e9, "GH/s"),
        (1e6, "MH/s"),
        (1e3, "kH/s"),
    ):
        if hashrate_hs >= threshold:
            val = hashrate_hs / threshold
            return f"{val:.1f} {suffix}" if val >= 100 else f"{val:.2f} {suffix}"
    return f"{hashrate_hs:.1f} H/s"


def reference_hashrates_for_gpu(hw: GpuHardwareInfo | None) -> dict[str, float]:
    """Return calibrated per-coin reference hashrates (H/s) matching the detected NVIDIA GPU."""
    if hw is None:
        return dict(RTX5060TI_REFERENCE_HASHRATES)
    lower = hw.name.lower()
    if "5060 ti" in lower:
        return dict(RTX5060TI_REFERENCE_HASHRATES)
    if "3060" in lower and "3060 ti" not in lower:
        return dict(RTX3060_REFERENCE_HASHRATES)
    # Generic NVIDIA GPU fallback scaled smoothly by TDP relative to RTX 5060 Ti (180W)
    scale = max(0.35, min(3.0, hw.default_power_limit_w / 180.0))
    return {t: hr * scale for t, hr in RTX5060TI_REFERENCE_HASHRATES.items()}


def format_vnd(usd_amount: float, usd_to_vnd: float = DEFAULT_USD_TO_VND) -> str:
    vnd = int(round(usd_amount * usd_to_vnd))
    return f"{vnd:,}đ".replace(",", ".")


def parse_hashrate_to_hs(hashrate_str: str | None) -> float | None:
    if not hashrate_str:
        return None
    match = HASHRATE_PARSE_RE.search(hashrate_str)
    if not match:
        return None
    try:
        value = float(match.group(1))
    except ValueError:
        return None
    mult = UNIT_MULTIPLIERS.get(match.group(2).lower())
    if mult is None or value <= 0.0:
        return None
    return value * mult


def profile_to_kryptex_ticker(profile: PoolProfile | None) -> str | None:
    if profile is None or profile.pool_type != "kryptex":
        return None
    key = (profile.coin or profile.algorithm).strip().lower()
    return COIN_TO_KRYPTEX_TICKER.get(key)


def estimate_daily_coin_reward(
    hashrate_hs: float,
    net_hashrate_hs: float,
    block_reward: float,
    block_time_s: float,
    pool_fee: float,
    dev_fee: float = 0.0,
) -> float:
    if hashrate_hs <= 0 or net_hashrate_hs <= 0 or block_reward <= 0 or block_time_s <= 0:
        return 0.0
    blocks_per_day = 86400.0 / block_time_s
    daily_emission = blocks_per_day * block_reward
    pool_factor = max(0.0, 1.0 - max(0.0, pool_fee))
    dev_factor = max(0.0, 1.0 - max(0.0, dev_fee))
    return (hashrate_hs / net_hashrate_hs) * daily_emission * pool_factor * dev_factor


def _estimate_profile_power_w(
    cfg: AppConfig,
    hw: GpuHardwareInfo | None,
    profile: PoolProfile,
) -> float:
    tier = resolve_tier_for_clock(cfg.gpu.lock_core_clock_mhz, hw)
    digits = re.search(r"(\d+(?:\.\d+)?)", tier.approx_watts)
    base_w = float(digits.group(1)) if digits else float(cfg.gpu.power_limit_w)
    if profile.memory_clock_mode == "low" and cfg.gpu.low_mem_clock_mhz > 0:
        return round(base_w * 0.88, 1)
    return base_w


def _default_get_json(url: str, timeout: int = 8) -> Any:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "minner/0.1", "Accept": "application/json"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _latest_price_from_chart(chart_data: Any) -> float | None:
    if isinstance(chart_data, list) and chart_data:
        last = chart_data[-1]
        if isinstance(last, dict) and last.get("price") is not None:
            try:
                return float(last["price"])
            except (TypeError, ValueError):
                return None
    return None


def fetch_kryptex_earnings(
    cfg: AppConfig,
    live_hashrate_str: str | None = None,
    usd_to_vnd: float = DEFAULT_USD_TO_VND,
    http_get_json: Callable[[str], Any] | None = None,
) -> EarningsSummary:
    """Query Kryptex Pool public API for wallet stats, live coin prices, and estimated income."""
    getter = http_get_json or _default_get_json
    wallet = cfg.secrets.miner_wallet.strip()
    active_prof = cfg.profiles.get(cfg.active_profile)
    active_ticker = profile_to_kryptex_ticker(active_prof)

    tickers: list[str] = []
    for prof in cfg.profiles.values():
        t = profile_to_kryptex_ticker(prof)
        if t and t not in tickers:
            tickers.append(t)

    encoded_wallet = quote(wallet, safe="")
    errors: list[str] = []

    def _safe_get(label: str, url: str) -> Any:
        try:
            return getter(url)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{label}: {exc}")
            LOGGER.debug("Kryptex API fetch failed (%s): %s", label, exc)
            return None

    # Fetch all endpoints concurrently for snappy Telegram response
    tasks: dict[str, str] = {
        "btc_price": f"{KRYPTEX_API_BASE}/api/v1/coin/btc/price/chart",
    }
    for t in tickers:
        tasks[f"price:{t}"] = f"{KRYPTEX_API_BASE}/api/v1/coin/{t}/price/chart"
        if wallet:
            tasks[f"stats:{t}"] = f"{KRYPTEX_API_BASE}/{t}/api/v1/miner/payouts/{encoded_wallet}/stats"
    if active_ticker:
        tasks["active_pool_info"] = f"{KRYPTEX_API_BASE}/{active_ticker}/api/v1/pool/info"

    results: dict[str, Any] = {}
    if http_get_json is not None:
        # Deterministic sequential execution in unit tests
        for key, url in tasks.items():
            results[key] = _safe_get(key, url)
    else:
        with ThreadPoolExecutor(max_workers=min(8, max(1, len(tasks)))) as pool:
            futs = {key: pool.submit(_safe_get, key, url) for key, url in tasks.items()}
            for key, fut in futs.items():
                results[key] = fut.result()

    btc_price = _latest_price_from_chart(results.get("btc_price"))
    coin_rows: list[CoinEarnings] = []
    prices: dict[str, float] = {}

    for t in tickers:
        price = _latest_price_from_chart(results.get(f"price:{t}"))
        if price is not None:
            prices[t] = price
        stats = results.get(f"stats:{t}")
        if isinstance(stats, dict):
            reward = stats.get("reward") if isinstance(stats.get("reward"), dict) else {}
            coin_rows.append(
                CoinEarnings(
                    ticker=t,
                    unpaid_coins=float(stats.get("unpaid", 0.0) or 0.0),
                    paid_coins=float(stats.get("paid", 0.0) or 0.0),
                    week_coins=float(reward.get("week", 0.0) or 0.0),
                    month_coins=float(reward.get("month", 0.0) or 0.0),
                    price_usd=prices.get(t, 0.0),
                )
            )

    total_unpaid_usd = sum(c.unpaid_usd for c in coin_rows)
    total_paid_usd = sum(c.paid_usd for c in coin_rows)
    total_week_usd = sum(c.week_usd for c in coin_rows)
    total_month_usd = sum(c.month_usd for c in coin_rows)

    active_price = prices.get(active_ticker) if active_ticker else None
    est_daily_coins: float | None = None
    est_daily_usd: float | None = None
    est_monthly_usd: float | None = None

    hr_hs = parse_hashrate_to_hs(live_hashrate_str)
    pool_info = results.get("active_pool_info")
    if hr_hs is not None and isinstance(pool_info, dict):
        try:
            net_hr = float(pool_info.get("net_hashrate", 0.0) or 0.0)
            blk_reward = float(pool_info.get("block_reward", 0.0) or 0.0)
            blk_time = float(pool_info.get("block_time", 0.0) or 0.0)
            fee = float(pool_info.get("fee", 0.03) or 0.0)
            dev_fee = (
                miner_dev_fee(active_prof.miner, active_prof.algorithm, active_prof.pool_type)
                if active_prof is not None
                else 0.0
            )
            daily_c = estimate_daily_coin_reward(
                hr_hs, net_hr, blk_reward, blk_time, fee, dev_fee=dev_fee
            )
            if daily_c > 0:
                est_daily_coins = daily_c
                if active_price is not None:
                    est_daily_usd = daily_c * active_price
                    est_monthly_usd = est_daily_usd * 30.0
        except (TypeError, ValueError):
            pass

    return EarningsSummary(
        active_ticker=active_ticker,
        active_price_usd=active_price,
        btc_price_usd=btc_price,
        usd_to_vnd=usd_to_vnd,
        live_hashrate_str=live_hashrate_str,
        est_daily_coins=est_daily_coins,
        est_daily_usd=est_daily_usd,
        est_monthly_usd=est_monthly_usd,
        total_unpaid_usd=total_unpaid_usd,
        total_paid_usd=total_paid_usd,
        total_week_usd=total_week_usd,
        total_month_usd=total_month_usd,
        coins=coin_rows,
        errors=errors,
    )


def fetch_top_profitable_coins(
    cfg: AppConfig,
    hw: GpuHardwareInfo | None = None,
    live_hashrate_str: str | None = None,
    limit: int = 5,
    usd_to_vnd: float | None = None,
    http_get_json: Callable[[str], Any] | None = None,
    benchmarks: dict[str, ProfileBenchmark] | None = None,
    live_power_w: float | None = None,
) -> TopCoinsReport:
    """Fetch live Kryptex Pool prices & difficulty and rank the top N coins by net daily profit."""
    getter = http_get_json or _default_get_json
    ref_hashrates = reference_hashrates_for_gpu(hw)
    fx_vnd = cfg.profitability.usd_to_vnd if usd_to_vnd is None else usd_to_vnd
    elec_rate = max(0.0, cfg.profitability.electricity_cost_usd_per_kwh)

    # Map each unique Kryptex ticker to a configured profile (prefer active_profile if present)
    ticker_profiles: dict[str, PoolProfile] = {}
    active_prof = cfg.profiles.get(cfg.active_profile)
    active_ticker = profile_to_kryptex_ticker(active_prof)
    if active_prof is not None and active_ticker is not None:
        ticker_profiles[active_ticker] = active_prof
    for prof in cfg.profiles.values():
        t = profile_to_kryptex_ticker(prof)
        if t and t not in ticker_profiles:
            ticker_profiles[t] = prof

    errors: list[str] = []

    def _safe_get(label: str, url: str) -> Any:
        try:
            return getter(url)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{label}: {exc}")
            LOGGER.debug("Kryptex top-coins fetch failed (%s): %s", label, exc)
            return None

    tasks: dict[str, str] = {}
    for t in ticker_profiles:
        tasks[f"price:{t}"] = f"{KRYPTEX_API_BASE}/api/v1/coin/{t}/price/chart"
        tasks[f"info:{t}"] = f"{KRYPTEX_API_BASE}/{t}/api/v1/pool/info"

    results: dict[str, Any] = {}
    if http_get_json is not None:
        for key, url in tasks.items():
            results[key] = _safe_get(key, url)
    elif tasks:
        with ThreadPoolExecutor(max_workers=min(8, len(tasks))) as pool:
            futs = {key: pool.submit(_safe_get, key, url) for key, url in tasks.items()}
            for key, fut in futs.items():
                results[key] = fut.result()

    live_hr_hs = parse_hashrate_to_hs(live_hashrate_str)
    scored: list[CoinProfitability] = []

    for t, prof in ticker_profiles.items():
        price = _latest_price_from_chart(results.get(f"price:{t}"))
        pool_info = results.get(f"info:{t}")
        if price is None or price <= 0.0 or not isinstance(pool_info, dict):
            if price is not None and price <= 0.0:
                errors.append(f"price:{t}: non-positive price {price}")
            continue

        is_active = prof.name == cfg.active_profile
        ref_hr = ref_hashrates.get(t, 0.0)
        eff_mem_mode = "low" if resolve_target_mem_clock_mhz(cfg, prof) is not None else "default"
        bm = lookup_benchmark(
            benchmarks,
            profile_name=prof.name,
            lock_clock_mhz=cfg.gpu.lock_core_clock_mhz,
            mem_clock_mode=eff_mem_mode,
        )
        is_live = False
        has_bm = bm is not None
        if (
            is_active
            and live_hr_hs is not None
            and live_hashrate_str
            and (ref_hr <= 0 or (0.1 <= (live_hr_hs / ref_hr) <= 10.0))
        ):
            hr_hs = live_hr_hs
            hr_display = live_hashrate_str
            is_live = True
        elif bm is not None and bm.hashrate_hs > 0:
            hr_hs = bm.hashrate_hs
            hr_display = format_hashrate_hs(hr_hs)
        else:
            hr_hs = ref_hr
            hr_display = format_hashrate_hs(hr_hs) if hr_hs > 0 else "N/A"
        if hr_hs <= 0:
            continue

        if is_active and live_power_w is not None and live_power_w > 15.0:
            est_power_w = float(live_power_w)
        elif bm is not None and bm.power_w > 15.0:
            est_power_w = bm.power_w
        else:
            est_power_w = _estimate_profile_power_w(cfg, hw, prof)

        try:
            net_hr = float(pool_info.get("net_hashrate", 0.0) or 0.0)
            blk_reward = float(pool_info.get("block_reward", 0.0) or 0.0)
            blk_time = float(pool_info.get("block_time", 0.0) or 0.0)
            raw_fee = pool_info.get("fee")
            fee = 0.03 if raw_fee is None else float(raw_fee)
        except (TypeError, ValueError):
            errors.append(f"info:{t}: invalid numeric pool_info")
            continue

        dev_fee = miner_dev_fee(prof.miner, prof.algorithm, prof.pool_type)
        daily_coins = estimate_daily_coin_reward(
            hr_hs, net_hr, blk_reward, blk_time, fee, dev_fee=dev_fee
        )
        if daily_coins <= 0.0:
            errors.append(f"info:{t}: zero/invalid emission fields")
            continue
        daily_usd = daily_coins * price
        monthly_usd = daily_usd * 30.0
        daily_power_cost = (est_power_w / 1000.0) * 24.0 * elec_rate
        daily_net = daily_usd - daily_power_cost
        monthly_net = daily_net * 30.0
        scored.append(
            CoinProfitability(
                rank=0,
                profile_name=prof.name,
                ticker=t,
                coin_name=COIN_DISPLAY_NAMES.get(t, t.upper()),
                miner=prof.miner,
                algorithm=prof.algorithm,
                price_usd=price,
                est_hashrate_str=hr_display,
                is_live_hashrate=is_live,
                est_daily_coins=daily_coins,
                est_daily_usd=daily_usd,
                est_monthly_usd=monthly_usd,
                is_active=is_active,
                dev_fee=dev_fee,
                est_power_w=est_power_w,
                est_daily_power_cost_usd=daily_power_cost,
                est_daily_net_usd=daily_net,
                est_monthly_net_usd=monthly_net,
                has_measured_benchmark=has_bm,
            )
        )

    scored.sort(key=lambda item: item.net_daily_usd, reverse=True)
    ranked = [
        CoinProfitability(
            rank=idx + 1,
            profile_name=item.profile_name,
            ticker=item.ticker,
            coin_name=item.coin_name,
            miner=item.miner,
            algorithm=item.algorithm,
            price_usd=item.price_usd,
            est_hashrate_str=item.est_hashrate_str,
            is_live_hashrate=item.is_live_hashrate,
            est_daily_coins=item.est_daily_coins,
            est_daily_usd=item.est_daily_usd,
            est_monthly_usd=item.est_monthly_usd,
            is_active=item.is_active,
            dev_fee=item.dev_fee,
            est_power_w=item.est_power_w,
            est_daily_power_cost_usd=item.est_daily_power_cost_usd,
            est_daily_net_usd=item.est_daily_net_usd,
            est_monthly_net_usd=item.est_monthly_net_usd,
            has_measured_benchmark=item.has_measured_benchmark,
        )
        for idx, item in enumerate(scored[: max(1, limit)])
    ]
    return TopCoinsReport(
        gpu_name=short_gpu_name(hw),
        usd_to_vnd=fx_vnd,
        coins=ranked,
        errors=errors,
        electricity_cost_usd_per_kwh=elec_rate,
    )
