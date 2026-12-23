"""Pure hysteresis-guarded net-profit auto-switcher for Kryptex GPU profiles."""

from __future__ import annotations

from dataclasses import dataclass, replace

from minner.config import AppConfig, validate_live_config
from minner.earnings import CoinProfitability, TopCoinsReport


@dataclass(frozen=True)
class ProfitSwitchDecision:
    should_switch: bool
    target_profile: str | None
    pending_profile: str | None
    pending_hits: int
    reason: str
    gain_percent: float = 0.0


def _is_eligible_candidate(coin: CoinProfitability, cfg: AppConfig) -> bool:
    prof = cfg.profiles.get(coin.profile_name)
    if prof is None or prof.pool_type != "kryptex":
        return False
    allowed = cfg.profitability.allowed_profiles
    if allowed and coin.profile_name not in allowed:
        return False
    candidate_cfg = replace(cfg, active_profile=prof.name)
    if validate_live_config(candidate_cfg):
        return False
    return True


def evaluate_profit_switch(
    active_profile: str,
    report: TopCoinsReport,
    cfg: AppConfig,
    *,
    last_switch_at: float | None,
    pending_profile: str | None,
    pending_hits: int,
    now_ts: float,
) -> ProfitSwitchDecision:
    """Evaluate whether mining should switch to a more profitable coin with hysteresis guardrails."""
    pcfg = cfg.profitability
    if not pcfg.auto_switch_enabled:
        return ProfitSwitchDecision(False, None, None, 0, "Auto-profit-switch is disabled")

    if not report.coins:
        return ProfitSwitchDecision(False, None, pending_profile, pending_hits, "No profitability data")

    if report.errors:
        return ProfitSwitchDecision(
            False,
            None,
            pending_profile,
            pending_hits,
            f"Incomplete API data ({len(report.errors)} error(s)); skipping switch evaluation",
        )

    if last_switch_at is not None and (now_ts - last_switch_at) < pcfg.min_dwell_seconds:
        remaining = int(pcfg.min_dwell_seconds - (now_ts - last_switch_at))
        return ProfitSwitchDecision(
            False,
            None,
            None,
            0,
            f"Minimum dwell time active ({remaining}s remaining)",
        )

    active_coin = next((c for c in report.coins if c.profile_name == active_profile), None)
    if active_coin is None:
        return ProfitSwitchDecision(
            False,
            None,
            pending_profile,
            pending_hits,
            f"Active profile '{active_profile}' missing from live profitability report",
        )
    if active_coin.est_daily_usd <= 0.0 or active_coin.est_daily_coins <= 0.0:
        return ProfitSwitchDecision(
            False,
            None,
            pending_profile,
            pending_hits,
            f"Active profile '{active_profile}' has zero/invalid gross revenue; refusing switch",
        )

    eligible = [c for c in report.coins if _is_eligible_candidate(c, cfg)]
    if not eligible:
        return ProfitSwitchDecision(False, None, None, 0, "No eligible candidate profiles")

    eligible.sort(key=lambda c: c.net_daily_usd, reverse=True)
    best = eligible[0]
    if best.profile_name == active_profile:
        return ProfitSwitchDecision(
            False, None, None, 0, f"Active profile '{active_profile}' is already #1"
        )

    best_net = best.net_daily_usd
    active_net = active_coin.net_daily_usd
    if best_net < pcfg.min_net_profit_usd_per_day:
        return ProfitSwitchDecision(
            False,
            None,
            None,
            0,
            f"Top candidate '{best.profile_name}' (${best_net:.2f}/day) below floor "
            f"${pcfg.min_net_profit_usd_per_day:.2f}/day",
        )

    if active_net > 0.0:
        gain_pct = ((best_net - active_net) / active_net) * 100.0
    else:
        gain_pct = 100.0 if best_net > active_net else 0.0

    if gain_pct < pcfg.min_gain_percent:
        return ProfitSwitchDecision(
            False,
            None,
            None,
            0,
            f"Candidate '{best.profile_name}' gain +{gain_pct:.1f}% < threshold {pcfg.min_gain_percent:.1f}%",
            gain_percent=gain_pct,
        )

    next_hits = (pending_hits + 1) if pending_profile == best.profile_name else 1
    if next_hits < pcfg.confirm_checks:
        return ProfitSwitchDecision(
            False,
            None,
            best.profile_name,
            next_hits,
            f"Confirming '{best.profile_name}' (+{gain_pct:.1f}% net, {next_hits}/{pcfg.confirm_checks})",
            gain_percent=gain_pct,
        )

    return ProfitSwitchDecision(
        True,
        best.profile_name,
        None,
        0,
        f"Confirmed switch to '{best.profile_name}' (+{gain_pct:.1f}% net: "
        f"${active_net:.2f} -> ${best_net:.2f}/day)",
        gain_percent=gain_pct,
    )
