"""Configuration loader and validator for minner (Linux + Windows)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import tomllib

from minner.nvml_oc import validate_oc_offsets
from minner.platform_paths import default_paths_for_platform


PLACEHOLDER_WALLETS_LOWER = {
    "",
    "krxxxxxxx",
    "your_wallet",
    "your_btc_wallet",
    "replace_me",
}

VBIOS_MIN_POWER_LIMIT_W = 150
VBIOS_MAX_POWER_LIMIT_W = 198
WORKER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
SAFE_ARG_RE = re.compile(r"^[^\s\\'\";`$|&<>()\x00-\x1f]+$")
SAFE_PATH_RE = re.compile(r"^[^\r\n\x00'\";`$|&<>()]+$")
SUPPORTED_MINERS = {"rigel", "krig"}
# Pearl allocates ~15 GB VRAM and is memory-bandwidth-bound; only pure core-bound algos default to low VRAM clock.
CORE_BOUND_ALGORITHMS = {"quantus"}
VALID_MEMORY_CLOCK_MODES = {"default", "low"}
DEFAULT_LOW_MEM_CLOCK_MHZ = 810
RIGEL_COIN_ALGOS = {
    "autolykos2": {"erg"},
    "kawpow": {"rvn", "quai", "xna", "neox"},
    "ethash": {"ethw", "octa", "xpb"},
}
DEFAULT_KRIG_VERSION = "1.8.2"
DEFAULT_KRIG_SHA256 = "7a104c3dba3a41b9787fc43413f0cedaae78dab4284ab856633821161634c01d"
DEFAULT_BOOT_DELAY_SECONDS = 900


@dataclass(frozen=True)
class GpuConfig:
    power_limit_w: int
    default_power_limit_w: int
    lock_core_clock_mhz: int
    min_core_clock_mhz: int
    vram_pause_threshold_mib: int
    vram_resume_threshold_mib: int
    vram_resume_hold_seconds: int
    min_power_limit_w: int = VBIOS_MIN_POWER_LIMIT_W
    max_power_limit_w: int = VBIOS_MAX_POWER_LIMIT_W
    low_mem_clock_mhz: int = DEFAULT_LOW_MEM_CLOCK_MHZ
    oc_offset_enabled: bool = False
    core_clock_offset_mhz: int = 0
    mem_clock_offset_mhz: int = 0


@dataclass(frozen=True)
class ThermalConfig:
    gpu_stop_c: float
    gpu_resume_c: float
    nvme_sensor1_stop_c: float
    nvme_sensor1_resume_c: float
    nvme_composite_stop_c: float
    nvme_composite_resume_c: float
    cooldown_seconds: int
    breaker_max_trips: int
    breaker_window_seconds: int
    max_telemetry_errors: int
    nvme_monitoring: bool = True
    dynamic_throttle_enabled: bool = True
    soft_throttle_margin_c: float = 2.0
    soft_throttle_hold_seconds: int = 20
    step_up_margin_c: float = 8.0
    step_up_hold_seconds: int = 600


@dataclass(frozen=True)
class AlertsConfig:
    cooldown_seconds: int
    zero_hashrate_alert_seconds: int
    summary_interval_seconds: int = 21600
    zero_hashrate_auto_restart: bool = True
    zero_hashrate_max_restarts_per_hour: int = 3


@dataclass(frozen=True)
class ProfitabilityConfig:
    electricity_cost_usd_per_kwh: float = 0.0
    usd_to_vnd: float = 25500.0
    auto_switch_enabled: bool = False
    check_interval_seconds: int = 1800
    min_gain_percent: float = 12.0
    confirm_checks: int = 2
    min_dwell_seconds: int = 3600
    min_net_profit_usd_per_day: float = 0.0
    allowed_profiles: tuple[str, ...] = ()


@dataclass(frozen=True)
class PoolProfile:
    name: str
    pool_type: str
    algorithm: str
    coin: str
    url: str
    password: str
    description: str
    miner: str = "rigel"
    failover_urls: tuple[str, ...] = ()
    memory_clock_mode: str = "default"


@dataclass(frozen=True)
class SecretsConfig:
    miner_wallet: str
    worker_name: str
    telegram_bot_token: str
    telegram_chat_id: str
    oc_unlock_pass: str = ""


@dataclass(frozen=True)
class AppConfig:
    active_profile: str
    poll_interval_seconds: int
    state_file: Path
    miner_log_file: Path
    miner_service: str
    rigel_binary: Path
    rigel_version: str
    rigel_sha256: str
    krig_binary: Path
    krig_version: str
    krig_sha256: str
    gpu: GpuConfig
    thermal: ThermalConfig
    alerts: AlertsConfig
    profiles: dict[str, PoolProfile]
    secrets: SecretsConfig
    boot_delay_seconds: int = DEFAULT_BOOT_DELAY_SECONDS
    profitability: ProfitabilityConfig = ProfitabilityConfig()

    @property
    def current_profile(self) -> PoolProfile:
        return self.profiles[self.active_profile]


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a KEY=VALUE env file ignoring blank lines and # comments."""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        values[key] = val
    return values


def load_config(config_path: Path, secrets_path: Path) -> AppConfig:
    """Load TOML configuration and secrets.env into an immutable AppConfig."""
    defaults = default_paths_for_platform()
    raw = tomllib.loads(config_path.read_text(encoding="utf-8-sig"))
    general = raw["general"]
    gpu_raw = raw["gpu"]
    thermal_raw = raw["thermal"]
    alerts_raw = raw["alerts"]
    prof_raw = raw.get("profitability", {})
    profiles_raw = raw["profiles"]

    profiles: dict[str, PoolProfile] = {}
    for name, pdata in profiles_raw.items():
        algo = str(pdata["algorithm"])
        raw_failovers = pdata.get("failover_urls", [])
        failovers = (
            tuple(str(u).strip() for u in raw_failovers if str(u).strip())
            if isinstance(raw_failovers, list)
            else ()
        )
        default_mem_mode = "low" if algo.strip().lower() in CORE_BOUND_ALGORITHMS else "default"
        mem_mode = str(pdata.get("memory_clock_mode", default_mem_mode)).strip().lower()
        profiles[name] = PoolProfile(
            name=name,
            miner=str(pdata.get("miner", "rigel")).strip().lower(),
            pool_type=str(pdata["pool_type"]),
            algorithm=algo,
            coin=str(pdata.get("coin", "")),
            url=str(pdata["url"]),
            password=str(pdata.get("password", "x")),
            description=str(pdata.get("description", "")),
            failover_urls=failovers,
            memory_clock_mode=mem_mode,
        )

    raw_allowed = prof_raw.get("allowed_profiles", [])
    allowed_profiles = (
        tuple(str(p).strip() for p in raw_allowed if str(p).strip())
        if isinstance(raw_allowed, list)
        else ()
    )

    env = parse_env_file(secrets_path)
    secrets = SecretsConfig(
        miner_wallet=env.get("MINER_WALLET", "").strip(),
        worker_name=env.get("WORKER_NAME", "gpu-worker").strip(),
        telegram_bot_token=env.get("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=env.get("TELEGRAM_CHAT_ID", "").strip(),
        oc_unlock_pass=env.get("OC_UNLOCK_PASS", "").strip(),
    )

    return AppConfig(
        active_profile=str(general["active_profile"]),
        poll_interval_seconds=int(general["poll_interval_seconds"]),
        boot_delay_seconds=int(general.get("boot_delay_seconds", DEFAULT_BOOT_DELAY_SECONDS)),
        state_file=Path(str(general.get("state_file", defaults.state_file))),
        miner_log_file=Path(str(general.get("miner_log_file", defaults.miner_log_file))),
        miner_service=str(general.get("miner_service", defaults.miner_service)),
        rigel_binary=Path(str(general.get("rigel_binary", defaults.rigel_binary))),
        rigel_version=str(general["rigel_version"]),
        rigel_sha256=str(general["rigel_sha256"]),
        krig_binary=Path(str(general.get("krig_binary", defaults.krig_binary))),
        krig_version=str(general.get("krig_version", DEFAULT_KRIG_VERSION)),
        krig_sha256=str(general.get("krig_sha256", DEFAULT_KRIG_SHA256)),
        gpu=GpuConfig(
            power_limit_w=int(gpu_raw["power_limit_w"]),
            default_power_limit_w=int(gpu_raw["default_power_limit_w"]),
            min_power_limit_w=int(gpu_raw.get("min_power_limit_w", VBIOS_MIN_POWER_LIMIT_W)),
            max_power_limit_w=int(gpu_raw.get("max_power_limit_w", VBIOS_MAX_POWER_LIMIT_W)),
            lock_core_clock_mhz=int(gpu_raw["lock_core_clock_mhz"]),
            min_core_clock_mhz=int(gpu_raw["min_core_clock_mhz"]),
            vram_pause_threshold_mib=int(gpu_raw["vram_pause_threshold_mib"]),
            vram_resume_threshold_mib=int(gpu_raw["vram_resume_threshold_mib"]),
            vram_resume_hold_seconds=int(gpu_raw["vram_resume_hold_seconds"]),
            low_mem_clock_mhz=int(gpu_raw.get("low_mem_clock_mhz", DEFAULT_LOW_MEM_CLOCK_MHZ)),
            oc_offset_enabled=bool(gpu_raw.get("oc_offset_enabled", False)),
            core_clock_offset_mhz=int(gpu_raw.get("core_clock_offset_mhz", 0)),
            mem_clock_offset_mhz=int(gpu_raw.get("mem_clock_offset_mhz", 0)),
        ),
        thermal=ThermalConfig(
            gpu_stop_c=float(thermal_raw["gpu_stop_c"]),
            gpu_resume_c=float(thermal_raw["gpu_resume_c"]),
            nvme_sensor1_stop_c=float(thermal_raw["nvme_sensor1_stop_c"]),
            nvme_sensor1_resume_c=float(thermal_raw["nvme_sensor1_resume_c"]),
            nvme_composite_stop_c=float(thermal_raw["nvme_composite_stop_c"]),
            nvme_composite_resume_c=float(thermal_raw["nvme_composite_resume_c"]),
            cooldown_seconds=int(thermal_raw["cooldown_seconds"]),
            breaker_max_trips=int(thermal_raw["breaker_max_trips"]),
            breaker_window_seconds=int(thermal_raw["breaker_window_seconds"]),
            max_telemetry_errors=int(thermal_raw["max_telemetry_errors"]),
            nvme_monitoring=bool(thermal_raw.get("nvme_monitoring", True)),
            dynamic_throttle_enabled=bool(thermal_raw.get("dynamic_throttle_enabled", True)),
            soft_throttle_margin_c=float(thermal_raw.get("soft_throttle_margin_c", 2.0)),
            soft_throttle_hold_seconds=int(thermal_raw.get("soft_throttle_hold_seconds", 20)),
            step_up_margin_c=float(thermal_raw.get("step_up_margin_c", 8.0)),
            step_up_hold_seconds=int(thermal_raw.get("step_up_hold_seconds", 600)),
        ),
        alerts=AlertsConfig(
            cooldown_seconds=int(alerts_raw["cooldown_seconds"]),
            zero_hashrate_alert_seconds=int(alerts_raw["zero_hashrate_alert_seconds"]),
            summary_interval_seconds=int(alerts_raw.get("summary_interval_seconds", 21600)),
            zero_hashrate_auto_restart=bool(alerts_raw.get("zero_hashrate_auto_restart", True)),
            zero_hashrate_max_restarts_per_hour=int(
                alerts_raw.get("zero_hashrate_max_restarts_per_hour", 3)
            ),
        ),
        profitability=ProfitabilityConfig(
            electricity_cost_usd_per_kwh=float(prof_raw.get("electricity_cost_usd_per_kwh", 0.0)),
            usd_to_vnd=float(prof_raw.get("usd_to_vnd", 25500.0)),
            auto_switch_enabled=bool(prof_raw.get("auto_switch_enabled", False)),
            check_interval_seconds=int(prof_raw.get("check_interval_seconds", 1800)),
            min_gain_percent=float(prof_raw.get("min_gain_percent", 12.0)),
            confirm_checks=int(prof_raw.get("confirm_checks", 2)),
            min_dwell_seconds=int(prof_raw.get("min_dwell_seconds", 3600)),
            min_net_profit_usd_per_day=float(prof_raw.get("min_net_profit_usd_per_day", 0.0)),
            allowed_profiles=allowed_profiles,
        ),
        profiles=profiles,
        secrets=secrets,
    )


def validate_live_config(cfg: AppConfig) -> list[str]:
    """Validate configuration before permitting live mining."""
    errors: list[str] = []

    profile = cfg.profiles.get(cfg.active_profile)
    if profile is None:
        errors.append(f"active_profile '{cfg.active_profile}' not found in [profiles]")
    elif profile.miner not in SUPPORTED_MINERS:
        errors.append(
            f"Profile '{profile.name}' miner={profile.miner!r} not in {sorted(SUPPORTED_MINERS)}"
        )

    wallet = cfg.secrets.miner_wallet
    if wallet.lower() in PLACEHOLDER_WALLETS_LOWER or "xxxx" in wallet.lower():
        errors.append(
            "MINER_WALLET is empty or still set to a placeholder; edit secrets.env before starting"
        )
    elif not SAFE_ARG_RE.match(wallet):
        errors.append(
            "MINER_WALLET contains disallowed characters (whitespace, backslash, or quotes)"
        )
    elif profile is not None and profile.pool_type == "2miners_btc" and wallet.lower().startswith("krx"):
        errors.append(
            "Profile pool_type '2miners_btc' requires a BTC address, not a Kryptex 'krx...' username"
        )

    if profile is not None:
        if not SAFE_ARG_RE.match(profile.url):
            errors.append(f"Profile '{profile.name}' url contains disallowed characters")
        for f_url in profile.failover_urls:
            if not SAFE_ARG_RE.match(f_url):
                errors.append(
                    f"Profile '{profile.name}' failover_urls entry contains disallowed characters"
                )
        if profile.memory_clock_mode not in VALID_MEMORY_CLOCK_MODES:
            errors.append(
                f"Profile '{profile.name}' memory_clock_mode={profile.memory_clock_mode!r} "
                f"not in {sorted(VALID_MEMORY_CLOCK_MODES)}"
            )
        if profile.password and not SAFE_ARG_RE.match(profile.password):
            errors.append(f"Profile '{profile.name}' password contains disallowed characters")

    if not WORKER_NAME_RE.match(cfg.secrets.worker_name):
        errors.append(
            f"WORKER_NAME '{cfg.secrets.worker_name}' must be 1-32 alphanumeric/'_'/'-' chars"
        )

    if cfg.poll_interval_seconds < 1:
        errors.append("general.poll_interval_seconds must be >= 1")
    if cfg.boot_delay_seconds < 0:
        errors.append("general.boot_delay_seconds must be >= 0")

    lo_pl = cfg.gpu.min_power_limit_w
    hi_pl = cfg.gpu.max_power_limit_w
    if lo_pl < 40 or hi_pl < lo_pl or hi_pl > 700:
        errors.append(f"gpu power limit range [{lo_pl}, {hi_pl}] is invalid")
    if not (lo_pl <= cfg.gpu.power_limit_w <= hi_pl):
        errors.append(f"gpu.power_limit_w={cfg.gpu.power_limit_w} outside configured VBIOS range [{lo_pl}, {hi_pl}]")
    if not (lo_pl <= cfg.gpu.default_power_limit_w <= hi_pl):
        errors.append(
            f"gpu.default_power_limit_w={cfg.gpu.default_power_limit_w} outside configured VBIOS range [{lo_pl}, {hi_pl}]"
        )

    if cfg.gpu.lock_core_clock_mhz <= cfg.gpu.min_core_clock_mhz:
        errors.append("gpu.lock_core_clock_mhz must be greater than gpu.min_core_clock_mhz")

    if cfg.gpu.low_mem_clock_mhz != 0 and not (400 <= cfg.gpu.low_mem_clock_mhz <= 3000):
        errors.append("gpu.low_mem_clock_mhz must be 0 (disabled) or within [400, 3000] MHz")

    errors.extend(validate_oc_offsets(cfg.gpu.core_clock_offset_mhz, cfg.gpu.mem_clock_offset_mhz))

    if cfg.gpu.vram_resume_threshold_mib >= cfg.gpu.vram_pause_threshold_mib:
        errors.append(
            "gpu.vram_resume_threshold_mib must be strictly less than gpu.vram_pause_threshold_mib"
        )

    if cfg.thermal.gpu_resume_c >= cfg.thermal.gpu_stop_c:
        errors.append("thermal.gpu_resume_c must be strictly less than thermal.gpu_stop_c")

    if cfg.thermal.nvme_sensor1_resume_c >= cfg.thermal.nvme_sensor1_stop_c:
        errors.append(
            "thermal.nvme_sensor1_resume_c must be strictly less than thermal.nvme_sensor1_stop_c"
        )

    if cfg.thermal.nvme_composite_resume_c >= cfg.thermal.nvme_composite_stop_c:
        errors.append(
            "thermal.nvme_composite_resume_c must be strictly less than thermal.nvme_composite_stop_c"
        )

    if cfg.thermal.cooldown_seconds < 0:
        errors.append("thermal.cooldown_seconds must be >= 0")

    if cfg.thermal.breaker_max_trips < 1:
        errors.append("thermal.breaker_max_trips must be >= 1")

    if cfg.thermal.max_telemetry_errors < 1:
        errors.append("thermal.max_telemetry_errors must be >= 1")

    if cfg.thermal.soft_throttle_margin_c < 0.0:
        errors.append("thermal.soft_throttle_margin_c must be >= 0")
    if cfg.thermal.soft_throttle_hold_seconds < 0:
        errors.append("thermal.soft_throttle_hold_seconds must be >= 0")
    if cfg.thermal.step_up_margin_c <= cfg.thermal.soft_throttle_margin_c:
        errors.append("thermal.step_up_margin_c must be strictly greater than thermal.soft_throttle_margin_c")
    if cfg.thermal.step_up_hold_seconds < 0:
        errors.append("thermal.step_up_hold_seconds must be >= 0")

    if cfg.alerts.zero_hashrate_max_restarts_per_hour < 0:
        errors.append("alerts.zero_hashrate_max_restarts_per_hour must be >= 0")

    if cfg.profitability.electricity_cost_usd_per_kwh < 0.0:
        errors.append("profitability.electricity_cost_usd_per_kwh must be >= 0")
    if cfg.profitability.usd_to_vnd <= 0.0:
        errors.append("profitability.usd_to_vnd must be > 0")
    if cfg.profitability.check_interval_seconds < 60:
        errors.append("profitability.check_interval_seconds must be >= 60")
    if cfg.profitability.min_gain_percent < 0.0:
        errors.append("profitability.min_gain_percent must be >= 0")
    if cfg.profitability.confirm_checks < 1:
        errors.append("profitability.confirm_checks must be >= 1")
    if cfg.profitability.min_dwell_seconds < 0:
        errors.append("profitability.min_dwell_seconds must be >= 0")

    return errors


def build_rigel_args(profile: PoolProfile, wallet: str, worker: str) -> list[str]:
    """Build hardened Rigel 1.23.2 CLI args (no HTTP API port, host watchdog owns restarts)."""
    args = ["-a", profile.algorithm]
    supported_coins = RIGEL_COIN_ALGOS.get(profile.algorithm.lower(), set())
    if profile.coin and profile.coin.lower() in supported_coins:
        args.extend(["--coin", profile.coin.lower()])
    args.extend(["-o", profile.url])
    for failover in profile.failover_urls:
        args.extend(["-o", failover])
    args.extend(
        [
            "-u",
            wallet,
            "-w",
            worker,
            "--no-watchdog",
            "--no-tui",
            "--no-colour",
            "--stats-interval",
            "30",
        ]
    )
    if profile.password:
        args.extend(["-p", profile.password])
    return args


def build_krig_args(profile: PoolProfile, wallet: str, worker: str) -> list[str]:
    """Build hardened KRig v1.8.2 CLI args (Pearl/Quantus, 0% fee on Kryptex Pool, no API port)."""
    coin = (profile.coin or profile.algorithm or "pearl").strip().lower()
    args = [
        "--coin",
        coin,
        "--url",
        profile.url,
    ]
    for failover in profile.failover_urls:
        args.extend(["--url", failover])
    args.extend(
        [
            "--user",
            f"{wallet}/{worker}",
            "--no-rocm",
            "--no-intel",
            "--no-tui",
        ]
    )
    if profile.password:
        args.extend(["--password", profile.password])
    return args


def build_miner_command(cfg: AppConfig) -> tuple[Path, list[str]]:
    """Return (binary_path, cli_args) for the active profile's configured miner backend."""
    profile = cfg.current_profile
    if profile.miner == "krig":
        return (
            cfg.krig_binary,
            build_krig_args(profile, cfg.secrets.miner_wallet, cfg.secrets.worker_name),
        )
    if profile.miner == "rigel":
        return (
            cfg.rigel_binary,
            build_rigel_args(profile, cfg.secrets.miner_wallet, cfg.secrets.worker_name),
        )
    raise ValueError(f"Unsupported miner backend: {profile.miner!r}")
