"""Interactive 100%-clickable Telegram Bot (Menu button + Reply Keyboard + Inline Sub-menus)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import hmac
import html
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any
import urllib.error
import urllib.request

from minner.benchmarks import BenchmarkStore
from minner.cli import (
    SAFE_CLOCK_MAX_MHZ,
    SAFE_CLOCK_MIN_MHZ,
    cmd_pause,
    cmd_resume,
    cmd_set_auto_switch,
    cmd_set_clock,
    cmd_set_oc_offset,
    cmd_switch,
    cmd_unlock,
)
from minner.config import AppConfig, load_config
from minner.controller import HostController, WindowsHostController
from minner.earnings import (
    EarningsSummary,
    TopCoinsReport,
    fetch_kryptex_earnings,
    fetch_top_profitable_coins,
    format_vnd,
)
from minner.gpu_tiers import (
    get_tiers_for_gpu,
    resolve_effective_tuning,
    resolve_target_mem_clock_mhz,
    resolve_tier_for_clock,
    short_gpu_name,
)
from minner.nvml_oc import (
    get_oc_presets_for_gpu,
    is_oc_feature_enabled,
    read_nvml_clock_offsets,
    resolve_target_oc_offsets,
)
from minner.platform_paths import is_windows
from minner.policy import AlertEvent, MinerMode
from minner.telemetry import (
    TelemetryError,
    read_gpu_hardware_info,
    read_gpu_metrics,
    read_nvme_temps,
    read_recent_hashrate,
)


LOGGER = logging.getLogger("minner.telegram_bot")

OC_MAX_PIN_FAILS = 5
OC_LOCKOUT_SECONDS = 300.0
OC_UNLOCK_TTL_SECONDS = 300.0
OC_PIN_MAX_LEN = 16

BOT_COMMANDS = [
    {"command": "start", "description": "🏠 Mở bảng điều khiển & bàn phím nhanh"},
    {"command": "menu", "description": "🎛️ Bảng điều khiển chính"},
    {"command": "status", "description": "📊 Trạng thái, hashrate & nhiệt độ"},
    {"command": "earnings", "description": "💰 Thu nhập & Số dư hiện tại"},
    {"command": "top", "description": "🏆 Top 5 Coin đào lời nhất & Đổi nhanh"},
    {"command": "switch", "description": "🪙 Chọn Coin / Pool đào"},
    {"command": "clock", "description": "⚡ Chọn mức Watt & xung GPU"},
    {"command": "oc", "description": "🔥 Ép xung NVML Core/Mem (có mật khẩu)"},
    {"command": "pause", "description": "⏸️ Tạm dừng / Hẹn giờ dừng"},
    {"command": "resume", "description": "▶️ Tiếp tục đào"},
    {"command": "unlock", "description": "🛡️ An toàn & Mở khóa cầu dao nhiệt"},
    {"command": "help", "description": "❓ Hướng dẫn nhanh"},
]

MAIN_REPLY_KEYBOARD: dict[str, Any] = {
    "keyboard": [
        [{"text": "📊 Trạng thái"}, {"text": "💰 Thu nhập"}],
        [{"text": "🏆 Top 5 Coin"}, {"text": "⚡ Chỉnh Watt"}],
        [{"text": "⏸️ Tạm dừng"}, {"text": "▶️ Tiếp tục"}, {"text": "🎛️ Menu"}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}

REPLY_BUTTON_ROUTES: dict[str, str] = {
    "📊 trạng thái": "/status",
    "💰 thu nhập": "/earnings",
    "🏆 top 5 coin": "/top",
    "🏆 top 5": "/top",
    "🎛️ menu": "/menu",
    "🎛️ bảng điều khiển": "/menu",
    "🪙 đổi coin": "/switch",
    "🪙 đổi coin / pool": "/switch",
    "⚡ chỉnh watt": "/clock",
    "⚡ chỉnh watt / xung": "/clock",
    "🔥 ép xung oc": "/oc",
    "🔥 ép xung": "/oc",
    "⏸️ tạm dừng": "/pause",
    "▶️ tiếp tục": "/resume",
}

MODE_BADGES: dict[MinerMode, tuple[str, str]] = {
    MinerMode.MINING: ("🟢", "ĐANG ĐÀO"),
    MinerMode.PAUSED_MANUAL: ("⏸️", "TẠM DỪNG THỦ CÔNG"),
    MinerMode.PAUSED_BOOT_DELAY: ("⏳", "CHỜ ỔN ĐỊNH SAU REBOOT"),
    MinerMode.PAUSED_GPU_BUSY: ("🎮", "NHƯỜNG GPU (VRAM BẬN)"),
    MinerMode.PAUSED_THERMAL: ("🌡️", "TẠM DỪNG QUÁ NHIỆT"),
    MinerMode.LOCKED_THERMAL: ("🔴", "KHÓA MẠCH NHIỆT (CẦN MỞ KHÓA)"),
    MinerMode.PAUSED_TELEMETRY_ERR: ("⚠️", "LỖI ĐỌC CẢM BIẾN"),
    MinerMode.STOPPED: ("⚪", "ĐÃ DỪNG"),
}

COIN_LABELS: dict[str, str] = {
    "pearl": "Pearl (PRL)",
    "quantus": "Quantus (QTC)",
    "cfx": "Conflux (CFX)",
    "xel": "Xelis (XEL)",
    "erg": "Ergo (ERG)",
    "rvn": "Ravencoin (RVN)",
}

PROFILE_BADGES: dict[str, str] = {
    "kryptex_prl_sg": "Pearl (PRL) · KRig (0% phí)",
    "kryptex_qtc_sg": "Quantus (QTC) · KRig (0% phí)",
    "kryptex_cfx_sg": "Conflux (CFX) · Octopus",
    "kryptex_xel_sg": "Xelis (XEL) · XelisHashV3",
    "kryptex_erg_sg": "Ergo (ERG) · Siêu mát",
    "kryptex_rvn_sg": "Ravencoin (RVN) · KawPow",
    "2miners_rvn_btc": "Ravencoin (RVN) · 2Miners BTC",
}

RANK_MEDALS: tuple[str, ...] = ("🥇", "🥈", "🥉", "4️⃣", "5️⃣")


@dataclass(frozen=True)
class BotReply:
    text: str
    reply_markup: dict[str, Any] | None = None
    toast: str = ""
    send_reply_keyboard: bool = False


def _esc(val: object) -> str:
    return html.escape(str(val), quote=False)


def _temp_badge(temp_c: float, stop_c: float, warn_margin_c: float = 4.0) -> str:
    if temp_c >= stop_c:
        return "🔴"
    if temp_c >= (stop_c - warn_margin_c):
        return "🟡"
    return "🟢"


def alert_inline_markup(event_key: str) -> dict[str, Any]:
    rows: list[list[dict[str, str]]] = [
        [
            {"text": "📊 Xem chi tiết", "callback_data": "act:status"},
            {"text": "🎛️ Bảng điều khiển", "callback_data": "menu:home"},
        ]
    ]
    if event_key == "locked_thermal":
        rows.insert(
            0,
            [
                {"text": "🔓 Mở khóa cầu dao nhiệt", "callback_data": "act:unlock"},
                {"text": "⚡ Chỉnh Watt", "callback_data": "menu:clock"},
            ],
        )
    elif event_key == "paused_thermal":
        rows.insert(
            0,
            [
                {"text": "⚡ Chỉnh Watt", "callback_data": "menu:clock"},
                {"text": "▶️ Tiếp tục đào", "callback_data": "act:resume"},
            ],
        )
    elif event_key.startswith("thermal_step_down"):
        rows.insert(0, [{"text": "⚡ Chỉnh Watt", "callback_data": "menu:clock"}])
    return {"inline_keyboard": rows}


def format_alert_html(alert: AlertEvent) -> str:
    if alert.event_key == "locked_thermal":
        icon, title = "🚨", "KHÓA MẠCH NHIỆT"
    elif alert.event_key.startswith("thermal_step_down"):
        icon, title = "🌡️", "TỰ ĐỘNG HẠ MỨC TẢI"
    elif alert.event_key.startswith("thermal_step_up"):
        icon, title = "⚡", "TỰ ĐỘNG TĂNG MỨC TẢI"
    elif alert.severity == "CRITICAL":
        icon, title = "🚨", "CẢNH BÁO NGHIÊM TRỌNG"
    elif alert.severity == "INFO":
        icon, title = "ℹ️", "THÔNG BÁO HỆ THỐNG"
    else:
        icon, title = "⚠️", "CẢNH BÁO HỆ THỐNG"
    return (
        f"{icon} <b>minner — {title}</b>\n\n"
        f"• Mức độ: <code>{_esc(alert.severity)}</code>\n"
        f"• Chi tiết: {_esc(alert.message)}"
    )


def _read_snapshot(cfg: AppConfig, controller: HostController) -> dict[str, Any]:
    state = controller.load_state()
    miner_active = controller.is_miner_running()
    miner_pids = controller.get_miner_cgroup_pids() if miner_active else set()
    now = time.time()
    recent_trips = [
        t for t in state.thermal_trip_timestamps if (now - t) <= cfg.thermal.breaker_window_seconds
    ]

    hw = read_gpu_hardware_info()

    try:
        gpu = read_gpu_metrics(miner_pids=miner_pids)
        gpu_err = ""
    except TelemetryError as exc:
        gpu = None
        gpu_err = str(exc)

    try:
        nvme = read_nvme_temps(enabled=cfg.thermal.nvme_monitoring)
        nvme_err = ""
    except TelemetryError as exc:
        nvme = None
        nvme_err = str(exc)

    invocation_id = controller.get_miner_invocation_id() if miner_active else None
    hashrate = (
        read_recent_hashrate(
            cfg.miner_service,
            invocation_id=invocation_id,
            log_file=controller.log_file,
        )
        if miner_active
        else None
    )
    return {
        "hw": hw,
        "state": state,
        "miner_active": miner_active,
        "recent_trips": recent_trips,
        "gpu": gpu,
        "gpu_err": gpu_err,
        "nvme": nvme,
        "nvme_err": nvme_err,
        "hashrate": hashrate,
        "profile": cfg.profiles.get(cfg.active_profile),
    }


def format_telegram_status_html(
    cfg: AppConfig,
    controller: HostController,
    header_prefix: str | None = None,
) -> str:
    """Format live miner, GPU, NVMe, and safety metrics as a clean Telegram HTML card."""
    snap = _read_snapshot(cfg, controller)
    state = snap["state"]
    miner_active = snap["miner_active"]
    recent_trips = snap["recent_trips"]
    gpu = snap["gpu"]
    nvme = snap["nvme"]
    prof = snap["profile"]

    hw = snap["hw"]
    gpu_name = short_gpu_name(hw)
    worker = cfg.secrets.worker_name.strip()
    machine_tag = f"{gpu_name} ({worker})" if worker else gpu_name
    badge, mode_label = MODE_BADGES.get(state.mode, ("⚪", state.mode.value))
    title_line = f"{badge} <b>{_esc(machine_tag)} — {mode_label}</b>"
    if header_prefix:
        title_line = f"📊 <b>{_esc(header_prefix)}</b>\n{title_line}"

    lines = [title_line, ""]

    lines.append("⛏️ <b>Tốc độ &amp; Pool</b>")
    if prof is not None:
        coin_key = (prof.coin or prof.algorithm).lower()
        coin_label = COIN_LABELS.get(coin_key, coin_key.upper())
        lines.append(f"• Coin: <b>{_esc(coin_label)}</b> · <code>{_esc(prof.name)}</code>")
        svc_txt = "đang chạy" if miner_active else "đã dừng"
        lines.append(
            f"• Miner: <code>{_esc(prof.miner)}</code> (<code>{_esc(prof.algorithm)}</code>) · <b>{svc_txt}</b>"
        )
    else:
        lines.append(f"• Profile: ❌ Không hợp lệ (<code>{_esc(cfg.active_profile)}</code>)")
    lines.append(f"• Hashrate: <b>{_esc(snap['hashrate'] or 'Đang khởi động...')}</b>")
    lines.append("")

    vram_gb = round(hw.total_vram_mib / 1024) if hw is not None and hw.total_vram_mib > 0 else 0
    vram_tag = f" {vram_gb}GB" if vram_gb > 0 else ""
    lines.append(f"⚡ <b>GPU ({_esc(gpu_name)}{vram_tag})</b>")
    tier = resolve_tier_for_clock(cfg.gpu.lock_core_clock_mhz, hw)
    eff_clk, eff_pl, eff_tier = resolve_effective_tuning(cfg, state.thermal_step_offset, hw)
    mem_lock = resolve_target_mem_clock_mhz(cfg, prof)
    mem_tag = f" · VRAM <code>{mem_lock} MHz</code>" if mem_lock is not None else ""
    if state.thermal_step_offset < 0:
        lines.append(
            f"• Mức chạy: {eff_tier.icon} <b>{_esc(eff_tier.label)}</b> "
            f"<i>(hạ nhiệt bậc {state.thermal_step_offset}: {eff_clk} MHz / PL {eff_pl}W; gốc {cfg.gpu.lock_core_clock_mhz} MHz)</i>{mem_tag}"
        )
    else:
        lines.append(
            f"• Mức chạy: {tier.icon} <b>{_esc(tier.label)}</b> · "
            f"<i>khóa {cfg.gpu.lock_core_clock_mhz} MHz / PL {cfg.gpu.power_limit_w}W</i>{mem_tag}"
        )
    if is_oc_feature_enabled() and cfg.gpu.oc_offset_enabled:
        oc_core, oc_mem = resolve_target_oc_offsets(
            cfg, thermal_step_offset=state.thermal_step_offset, lock_mem_clock_mhz=mem_lock
        )
        oc_note = " <i>(tạm về 0 do hạ nhiệt)</i>" if state.thermal_step_offset < 0 else ""
        lines.append(
            f"• Ép xung NVML: 🔥 <b>BẬT</b> · Core <code>{oc_core:+d} MHz</code> / Mem <code>{oc_mem:+d} MHz</code>{oc_note}"
        )
    if gpu is not None:
        g_icon = _temp_badge(gpu.temp_c, cfg.thermal.gpu_stop_c, warn_margin_c=5.0)
        tot_gb = gpu.total_vram_mib / 1024.0
        cap_gb = gpu.total_vram_capacity_mib / 1024.0
        ext_gb = gpu.external_vram_mib / 1024.0
        lim_gb = cfg.gpu.vram_pause_threshold_mib / 1024.0
        lines.append(
            f"• Nhiệt độ: {g_icon} <b>{gpu.temp_c:.1f}°C</b> "
            f"<i>(tự ngắt ≥ {cfg.thermal.gpu_stop_c:.0f}°C)</i>"
        )
        lines.append(
            f"• Công suất: <b>{gpu.power_w:.1f} W</b> · "
            f"Xung thực: <code>{gpu.graphics_mhz} MHz</code>"
        )
        lines.append(
            f"• VRAM: <code>{tot_gb:.1f} / {cap_gb:.1f} GB</code> "
            f"<i>(ngoài miner: {ext_gb:.1f} / {lim_gb:.1f} GB)</i>"
        )
    else:
        lines.append(f"• ❌ Lỗi đọc GPU: <code>{_esc(snap['gpu_err'])}</code>")
    lines.append("")

    lines.append("💾 <b>Ổ cứng NVMe</b>")
    if not cfg.thermal.nvme_monitoring:
        lines.append("• <i>Giám sát NVMe đang tắt (nvme_monitoring = false)</i>")
    elif nvme is not None:
        c_icon = _temp_badge(nvme.composite_c, cfg.thermal.nvme_composite_stop_c, warn_margin_c=5.0)
        lines.append(
            f"• Composite: {c_icon} <b>{nvme.composite_c:.1f}°C</b> "
            f"<i>(ngắt ≥ {cfg.thermal.nvme_composite_stop_c:.0f}°C)</i>"
        )
        if nvme.sensor1_c is not None:
            s_icon = _temp_badge(nvme.sensor1_c, cfg.thermal.nvme_sensor1_stop_c, warn_margin_c=3.0)
            lines.append(
                f"• Sensor 1: {s_icon} <b>{nvme.sensor1_c:.1f}°C</b> "
                f"<i>(ngắt ≥ {cfg.thermal.nvme_sensor1_stop_c:.0f}°C)</i>"
            )
    else:
        lines.append(f"• ❌ Lỗi đọc NVMe: <code>{_esc(snap['nvme_err'])}</code>")
    lines.append("")

    lines.append("🛡️ <b>An toàn &amp; Trạng thái</b>")
    trip_icon = (
        "🟢"
        if len(recent_trips) == 0
        else ("🟡" if len(recent_trips) < cfg.thermal.breaker_max_trips else "🔴")
    )
    lines.append(
        f"• Cắt nhiệt (1h): {trip_icon} <code>{len(recent_trips)} / {cfg.thermal.breaker_max_trips}</code>"
    )
    if state.manual_pause_until is not None:
        dt = datetime.fromtimestamp(state.manual_pause_until, tz=timezone.utc).astimezone()
        lines.append(f"• Tự chạy lại lúc: <code>{dt.strftime('%H:%M %d/%m/%Y')}</code>")
    if state.mode == MinerMode.PAUSED_BOOT_DELAY:
        lines.append(
            f"• Tự đào lại sau reboot: <i>đủ {cfg.boot_delay_seconds // 60} phút (bấm ▶️ Tiếp tục để chạy ngay)</i>"
        )
    if state.last_reason:
        lines.append(f"• Ghi chú: <i>{_esc(state.last_reason)}</i>")

    return "\n".join(lines)


def _home_menu_reply(
    cfg: AppConfig,
    controller: HostController,
    banner: str | None = None,
    toast: str = "",
    send_reply_keyboard: bool = False,
) -> BotReply:
    snap = _read_snapshot(cfg, controller)
    state = snap["state"]
    gpu = snap["gpu"]
    nvme = snap["nvme"]
    prof = snap["profile"]
    badge, mode_label = MODE_BADGES.get(state.mode, ("⚪", state.mode.value))

    coin_lbl = "N/A"
    if prof is not None:
        ck = (prof.coin or prof.algorithm).lower()
        coin_lbl = COIN_LABELS.get(ck, ck.upper())

    hw = snap["hw"]
    gpu_name = short_gpu_name(hw)
    worker = cfg.secrets.worker_name.strip()
    machine_tag = f"{gpu_name} ({worker})" if worker else gpu_name
    lines: list[str] = []
    if banner:
        lines.append(banner)
        lines.append("")
    tier = resolve_tier_for_clock(cfg.gpu.lock_core_clock_mhz, hw)
    eff_clk, _, _ = resolve_effective_tuning(cfg, state.thermal_step_offset, hw)
    mem_lock = resolve_target_mem_clock_mhz(cfg, prof)
    step_badge = f" → hạ bậc <code>{eff_clk} MHz</code>" if state.thermal_step_offset < 0 else ""
    mem_badge = f" · VRAM <code>{mem_lock} MHz</code>" if mem_lock is not None else ""
    lines.append(f"🎛️ <b>BẢNG ĐIỀU KHIỂN — {_esc(machine_tag)}</b>")
    lines.append(f"• Trạng thái: {badge} <b>{mode_label}</b>")
    if state.mode == MinerMode.PAUSED_BOOT_DELAY and state.last_reason:
        lines.append(
            f"• Đếm ngược: <i>{_esc(state.last_reason)} (bấm ▶️ Tiếp tục để chạy ngay)</i>"
        )
    lines.append(
        f"• Mức tải: {tier.icon} <b>{_esc(tier.label)}</b> · "
        f"<code>{cfg.gpu.lock_core_clock_mhz} MHz</code>{step_badge}{mem_badge} "
        f"<i>(ngắt GPU ≥ {cfg.thermal.gpu_stop_c:.0f}°C)</i>"
    )
    lines.append(f"• Coin: <b>{_esc(coin_lbl)}</b> · Hashrate: <b>{_esc(snap['hashrate'] or 'N/A')}</b>")
    if is_oc_feature_enabled() and cfg.gpu.oc_offset_enabled:
        oc_core, oc_mem = resolve_target_oc_offsets(
            cfg, thermal_step_offset=state.thermal_step_offset, lock_mem_clock_mhz=mem_lock
        )
        lines.append(f"• OC NVML: 🔥 <code>{oc_core:+d} / {oc_mem:+d} MHz</code>")
    if gpu is not None:
        g_icon = _temp_badge(gpu.temp_c, cfg.thermal.gpu_stop_c, warn_margin_c=5.0)
        lines.append(
            f"• GPU: {g_icon} <b>{gpu.temp_c:.0f}°C</b> · <b>{gpu.power_w:.0f} W</b> · <code>{gpu.graphics_mhz} MHz</code>"
        )
    if cfg.thermal.nvme_monitoring and nvme is not None:
        if nvme.sensor1_c is not None:
            s_icon = _temp_badge(nvme.sensor1_c, cfg.thermal.nvme_sensor1_stop_c, warn_margin_c=3.0)
            lines.append(
                f"• NVMe: Comp <b>{nvme.composite_c:.0f}°C</b> · S1 {s_icon} <b>{nvme.sensor1_c:.0f}°C</b>"
            )
        else:
            c_icon = _temp_badge(nvme.composite_c, cfg.thermal.nvme_composite_stop_c, warn_margin_c=5.0)
            lines.append(f"• NVMe: {c_icon} <b>{nvme.composite_c:.0f}°C</b>")
    lines.append("\n<i>Chọn chức năng bên dưới (không cần gõ lệnh):</i>")

    home_rows = [
        [
            {"text": "📊 Xem chi tiết", "callback_data": "act:status"},
            {"text": "💰 Thu nhập & Số dư", "callback_data": "menu:earnings"},
        ],
        [
            {"text": "🏆 Top 5 Coin lời nhất", "callback_data": "menu:top"},
            {"text": "🪙 Tất cả Coin / Pool", "callback_data": "menu:coins"},
        ],
    ]
    if is_oc_feature_enabled():
        home_rows.extend(
            [
                [
                    {"text": "⚡ Chỉnh Watt / Xung", "callback_data": "menu:clock"},
                    {"text": "🔥 Ép xung OC", "callback_data": "menu:oc"},
                ],
                [
                    {"text": "⏸️ Tạm dừng / Hẹn giờ", "callback_data": "menu:pause"},
                    {"text": "▶️ Tiếp tục đào", "callback_data": "act:resume"},
                ],
                [
                    {"text": "🛡️ An toàn & Mở khóa", "callback_data": "menu:safety"},
                    {"text": "🔄 Làm mới", "callback_data": "menu:home"},
                ],
            ]
        )
    else:
        home_rows.extend(
            [
                [
                    {"text": "⚡ Chỉnh Watt / Xung", "callback_data": "menu:clock"},
                    {"text": "⏸️ Tạm dừng / Hẹn giờ", "callback_data": "menu:pause"},
                ],
                [
                    {"text": "▶️ Tiếp tục đào", "callback_data": "act:resume"},
                    {"text": "🛡️ An toàn & Mở khóa", "callback_data": "menu:safety"},
                ],
                [
                    {"text": "🔄 Làm mới", "callback_data": "menu:home"},
                ],
            ]
        )
    markup = {"inline_keyboard": home_rows}
    return BotReply(
        text="\n".join(lines),
        reply_markup=markup,
        toast=toast,
        send_reply_keyboard=send_reply_keyboard,
    )


def _status_reply(cfg: AppConfig, controller: HostController, toast: str = "") -> BotReply:
    markup = {
        "inline_keyboard": [
            [
                {"text": "🔄 Làm mới", "callback_data": "act:status"},
                {"text": "💰 Thu nhập", "callback_data": "menu:earnings"},
            ],
            [
                {"text": "⚡ Chỉnh Watt", "callback_data": "menu:clock"},
                {"text": "⬅️ Menu chính", "callback_data": "menu:home"},
            ],
        ]
    }
    return BotReply(
        text=format_telegram_status_html(cfg, controller),
        reply_markup=markup,
        toast=toast,
    )


def format_earnings_html(summary: EarningsSummary) -> str:
    lines = ["💰 <b>THỐNG KÊ THU NHẬP — KRYPTEX POOL</b>", ""]

    lines.append("💵 <b>Số dư &amp; Tổng đã đào (tất cả coin)</b>")
    lines.append(
        f"• Chờ trả trên pool (Unpaid): <b>${summary.total_unpaid_usd:.2f}</b> "
        f"<i>(~{format_vnd(summary.total_unpaid_usd, summary.usd_to_vnd)})</i>"
    )
    lines.append(
        f"• Đã chuyển về ví (Paid): <b>${summary.total_paid_usd:.2f}</b> "
        f"<i>(~{format_vnd(summary.total_paid_usd, summary.usd_to_vnd)})</i>"
    )
    lines.append(
        f"• Tổng 7 ngày: <b>${summary.total_week_usd:.2f}</b> "
        f"<i>(~{format_vnd(summary.total_week_usd, summary.usd_to_vnd)})</i>"
    )
    lines.append(
        f"• Tổng 30 ngày: <b>${summary.total_month_usd:.2f}</b> "
        f"<i>(~{format_vnd(summary.total_month_usd, summary.usd_to_vnd)})</i>"
    )
    if summary.btc_price_usd and summary.btc_price_usd > 0:
        btc_total = summary.total_all_usd / summary.btc_price_usd
        lines.append(
            f"• Quy đổi BTC: <code>~{btc_total:.8f} BTC</code> "
            f"<i>(BTC ≈ ${summary.btc_price_usd:,.0f})</i>"
        )
    lines.append("")

    ticker_lbl = (summary.active_ticker or "N/A").upper()
    hr_lbl = summary.live_hashrate_str or "N/A"
    lines.append(f"📈 <b>Ước tính hiện tại ({_esc(ticker_lbl)} · {_esc(hr_lbl)})</b>")
    if summary.est_daily_usd is not None and summary.est_monthly_usd is not None:
        lines.append(
            f"• Mỗi ngày: <b>${summary.est_daily_usd:.2f} / ngày</b> "
            f"<i>(~{format_vnd(summary.est_daily_usd, summary.usd_to_vnd)})</i>"
        )
        lines.append(
            f"• Mỗi tháng: <b>${summary.est_monthly_usd:.2f} / tháng</b> "
            f"<i>(~{format_vnd(summary.est_monthly_usd, summary.usd_to_vnd)})</i>"
        )
        if summary.est_daily_coins is not None and summary.active_price_usd is not None:
            lines.append(
                f"• Sản lượng: <code>~{summary.est_daily_coins:.4f} {ticker_lbl}/ngày</code> "
                f"<i>(1 {ticker_lbl} = ${summary.active_price_usd:.4f})</i>"
            )
    else:
        lines.append("• <i>Chưa đủ dữ liệu hashrate/pool để ước tính (đợi miner ổn định vài phút).</i>")

    active_coins = [c for c in summary.coins if c.total_coins > 0 or c.week_coins > 0]
    if active_coins:
        lines.append("")
        lines.append("🪙 <b>Chi tiết coin có phát sinh</b>")
        for c in active_coins:
            lines.append(
                f"• <b>{c.ticker.upper()}</b>: unpaid <code>{c.unpaid_coins:.4f}</code> · "
                f"paid <code>{c.paid_coins:.4f}</code> <i>(${c.total_usd:.2f})</i>"
            )

    lines.append(
        "\n<i>Lưu ý: Tiền Paid trên Kryptex Pool tự cộng sang số dư BTC trên tài khoản kryptex.com.</i>"
    )
    return "\n".join(lines)


def _earnings_menu_reply(
    cfg: AppConfig,
    controller: HostController,
    toast: str = "",
) -> BotReply:
    miner_active = controller.is_miner_running()
    invocation_id = controller.get_miner_invocation_id() if miner_active else None
    live_hr = (
        read_recent_hashrate(
            cfg.miner_service,
            invocation_id=invocation_id,
            log_file=controller.log_file,
        )
        if miner_active
        else None
    )
    summary = fetch_kryptex_earnings(cfg=cfg, live_hashrate_str=live_hr)
    markup = {
        "inline_keyboard": [
            [
                {"text": "🔄 Cập nhật số tiền", "callback_data": "menu:earnings"},
                {"text": "🏆 Top 5 Coin lời nhất", "callback_data": "menu:top"},
            ],
            [
                {"text": "📊 Trạng thái máy", "callback_data": "act:status"},
                {"text": "⬅️ Menu chính", "callback_data": "menu:home"},
            ],
        ]
    }
    return BotReply(text=format_earnings_html(summary), reply_markup=markup, toast=toast)


def format_top_coins_html(
    report: TopCoinsReport,
    cfg: AppConfig,
    notice: str | None = None,
) -> str:
    worker = cfg.secrets.worker_name.strip()
    machine_tag = f"{report.gpu_name} ({worker})" if worker else report.gpu_name
    lines: list[str] = []
    if notice:
        lines.append(notice)
        lines.append("")
    lines.append(f"🏆 <b>TOP 5 COIN ĐÀO LỜI NHẤT — {_esc(machine_tag)}</b>")
    elec = report.electricity_cost_usd_per_kwh
    elec_desc = f"giá điện ${elec:.3f}/kWh" if elec > 0 else "điện 0đ, đã trừ phí miner"
    asw_badge = "🟢 BẬT" if cfg.profitability.auto_switch_enabled else "⚪ TẮT"
    lines.append(
        f"<i>Xếp hạng trực tiếp theo lợi nhuận ròng Kryptex Pool ({elec_desc}) · Auto-Switch: <b>{asw_badge}</b></i>"
    )
    lines.append("")

    if not report.coins:
        lines.append("❌ <i>Không lấy được bảng giá từ Kryptex Pool lúc này. Thử bấm Làm mới sau vài giây.</i>")
    else:
        for coin in report.coins:
            medal = RANK_MEDALS[coin.rank - 1] if 1 <= coin.rank <= len(RANK_MEDALS) else f"#{coin.rank}"
            active_tag = " ✅ <b>[ĐANG ĐÀO]</b>" if coin.is_active else ""
            hr_tag = "đo thực" if coin.is_live_hashrate else ("benchmark" if coin.has_measured_benchmark else "ước tính")
            lines.append(f"{medal} <b>{_esc(coin.coin_name)}</b>{active_tag}")
            if elec > 0:
                lines.append(
                    f"   • Ròng: <b>${coin.net_daily_usd:.2f}/ngày</b> "
                    f"<i>(gộp ${coin.est_daily_usd:.2f} − điện ${coin.est_daily_power_cost_usd:.2f})</i> · "
                    f"<b>${coin.net_monthly_usd:.2f}/tháng</b> "
                    f"<i>(~{format_vnd(coin.net_monthly_usd, report.usd_to_vnd)})</i>"
                )
            else:
                lines.append(
                    f"   • <b>${coin.net_daily_usd:.2f}/ngày</b> · "
                    f"<b>${coin.net_monthly_usd:.2f}/tháng</b> "
                    f"<i>(~{format_vnd(coin.net_monthly_usd, report.usd_to_vnd)})</i>"
                )
            lines.append(
                f"   • Tốc độ: <code>{_esc(coin.est_hashrate_str)}</code> ({hr_tag}) · "
                f"<code>{_esc(coin.miner)}</code>"
            )

    lines.append("\n<i>Bấm thẳng vào 1 coin bên dưới để chuyển máy đào ngay lập tức:</i>")
    return "\n".join(lines)


def _top_coins_menu_reply(
    cfg: AppConfig,
    controller: HostController,
    notice: str | None = None,
    toast: str = "",
) -> BotReply:
    hw = read_gpu_hardware_info()
    miner_active = controller.is_miner_running()
    invocation_id = controller.get_miner_invocation_id() if miner_active else None
    live_hr = (
        read_recent_hashrate(
            cfg.miner_service,
            invocation_id=invocation_id,
            log_file=controller.log_file,
        )
        if miner_active
        else None
    )
    live_power_w = None
    if miner_active:
        try:
            live_power_w = read_gpu_metrics().power_w
        except TelemetryError:
            live_power_w = None
    bms = BenchmarkStore(cfg.state_file.parent / "benchmarks.json").load()
    report = fetch_top_profitable_coins(
        cfg=cfg,
        hw=hw,
        live_hashrate_str=live_hr,
        limit=5,
        benchmarks=bms,
        live_power_w=live_power_w,
    )
    rows: list[list[dict[str, str]]] = []
    for coin in report.coins:
        medal = RANK_MEDALS[coin.rank - 1] if 1 <= coin.rank <= len(RANK_MEDALS) else f"#{coin.rank}"
        mark = "✅ " if coin.is_active else ""
        btn_text = f"{mark}{medal} {coin.coin_name} · ${coin.net_daily_usd:.2f}/ngày"
        rows.append([{"text": btn_text, "callback_data": f"topsw:{coin.profile_name}"}])
    asw_btn = (
        "🤖 Auto-Switch: ĐANG BẬT (bấm để tắt)"
        if cfg.profitability.auto_switch_enabled
        else "🤖 Auto-Switch: ĐANG TẮT (bấm để bật)"
    )
    rows.append([{"text": asw_btn, "callback_data": "act:autosw_toggle"}])
    rows.append(
        [
            {"text": "🔄 Cập nhật Top 5", "callback_data": "menu:top"},
            {"text": "🪙 Tất cả Pool", "callback_data": "menu:coins"},
        ]
    )
    rows.append(
        [
            {"text": "📊 Trạng thái", "callback_data": "act:status"},
            {"text": "⬅️ Menu chính", "callback_data": "menu:home"},
        ]
    )
    return BotReply(
        text=format_top_coins_html(report, cfg, notice=notice),
        reply_markup={"inline_keyboard": rows},
        toast=toast,
    )


def _coins_menu_reply(cfg: AppConfig, notice: str | None = None, toast: str = "") -> BotReply:
    lines: list[str] = []
    if notice:
        lines.append(notice)
        lines.append("")
    lines.append("🪙 <b>CHỌN COIN / POOL ĐÀO</b>")
    lines.append(f"• Đang chạy: <code>{_esc(cfg.active_profile)}</code>")
    lines.append("\n<i>Bấm vào 1 coin bên dưới để chuyển ngay lập tức:</i>")

    rows: list[list[dict[str, str]]] = []
    for name, prof in cfg.profiles.items():
        prefix = "✅ " if name == cfg.active_profile else "🪙 "
        label = PROFILE_BADGES.get(name, f"{name} ({prof.algorithm})")
        rows.append([{"text": f"{prefix}{label}", "callback_data": f"sw:{name}"}])
    rows.append(
        [
            {"text": "🏆 Top 5 Coin lời nhất", "callback_data": "menu:top"},
            {"text": "⬅️ Quay lại Menu chính", "callback_data": "menu:home"},
        ]
    )
    return BotReply(text="\n".join(lines), reply_markup={"inline_keyboard": rows}, toast=toast)


def _clock_menu_reply(
    cfg: AppConfig,
    controller: HostController,
    notice: str | None = None,
    toast: str = "",
) -> BotReply:
    snap = _read_snapshot(cfg, controller)
    state = snap["state"]
    hw = snap["hw"]
    gpu = snap["gpu"]
    gpu_name = short_gpu_name(hw)
    tiers = get_tiers_for_gpu(hw)
    tier = resolve_tier_for_clock(cfg.gpu.lock_core_clock_mhz, hw)
    eff_clk, eff_pl, eff_tier = resolve_effective_tuning(cfg, state.thermal_step_offset, hw)
    lines: list[str] = []
    if notice:
        lines.append(notice)
        lines.append("")
    badge, mode_label = MODE_BADGES.get(state.mode, ("⚪", state.mode.value))
    lines.append(f"⚡ <b>CHỌN MỨC CÔNG SUẤT &amp; XUNG GPU ({_esc(gpu_name)})</b>")
    lines.append(f"• Trạng thái: {badge} <b>{mode_label}</b>")
    if state.mode != MinerMode.MINING and state.last_reason:
        lines.append(f"• Ghi chú: <i>{_esc(state.last_reason)}</i>")
    if state.thermal_step_offset < 0:
        lines.append(
            f"• Mức đang chạy (hạ nhiệt bậc {state.thermal_step_offset}): "
            f"{eff_tier.icon} <b>{_esc(eff_tier.label)}</b> · "
            f"<code>{eff_clk} MHz</code> / PL <code>{eff_pl}W</code>"
        )
        lines.append(
            f"• Mức gốc đã chọn: {tier.icon} <b>{_esc(tier.label)}</b> · "
            f"<code>{cfg.gpu.lock_core_clock_mhz} MHz</code> / PL <code>{cfg.gpu.power_limit_w}W</code>"
        )
    else:
        lines.append(
            f"• Mức hiện tại: {tier.icon} <b>{_esc(tier.label)}</b> · "
            f"<code>{cfg.gpu.lock_core_clock_mhz} MHz</code> / PL <code>{cfg.gpu.power_limit_w}W</code>"
        )
    nvme_note = (
        f" · SSD NVMe ≥ {cfg.thermal.nvme_sensor1_stop_c:.0f}°C"
        if cfg.thermal.nvme_monitoring
        else ""
    )
    lines.append(
        f"• Ngưỡng tự ngắt linh hoạt: GPU <b>≥ {cfg.thermal.gpu_stop_c:.0f}°C</b> "
        f"<i>(chạy lại ≤ {cfg.thermal.gpu_resume_c:.0f}°C{nvme_note})</i>"
    )
    if gpu is not None:
        lines.append(
            f"• Đo thực tế: <b>{gpu.power_w:.1f} W</b> · <b>{gpu.temp_c:.0f}°C</b> · <code>{gpu.graphics_mhz} MHz</code>"
        )
    lines.append("\n<i>Chọn mức bên dưới — xung, PL và ngưỡng nhiệt tự điều chỉnh theo mức:</i>")

    rows: list[list[dict[str, str]]] = []
    for t in tiers:
        if state.thermal_step_offset < 0 and eff_clk == t.clock_mhz and cfg.gpu.lock_core_clock_mhz != t.clock_mhz:
            mark = "🌡️ "
        elif cfg.gpu.lock_core_clock_mhz == t.clock_mhz:
            mark = "✅ "
        else:
            mark = ""
        ssd_part = (
            f" · SSD {t.nvme_sensor1_stop_c:.0f}°C"
            if t.nvme_sensor1_stop_c > tiers[0].nvme_sensor1_stop_c
            else ""
        )
        btn_label = f"{mark}{t.icon} {t.label} · {t.clock_mhz} MHz (GPU {t.gpu_stop_c:.0f}°C{ssd_part})"
        rows.append([{"text": btn_label, "callback_data": f"clk:{t.clock_mhz}"}])
    if state.mode == MinerMode.LOCKED_THERMAL:
        rows.append([{"text": "🔓 Mở khóa cầu dao nhiệt", "callback_data": "act:unlock"}])
    elif state.mode in (
        MinerMode.PAUSED_MANUAL,
        MinerMode.PAUSED_THERMAL,
        MinerMode.PAUSED_BOOT_DELAY,
        MinerMode.PAUSED_GPU_BUSY,
        MinerMode.PAUSED_TELEMETRY_ERR,
    ):
        rows.append([{"text": "▶️ Bật đào ngay với mức này", "callback_data": "act:resume_clock"}])
    if is_oc_feature_enabled():
        rows.append(
            [
                {"text": "🔄 Đo lại Watt thực tế", "callback_data": "menu:clock"},
                {"text": "🔥 Ép xung OC", "callback_data": "menu:oc"},
            ]
        )
        rows.append([{"text": "⬅️ Menu chính", "callback_data": "menu:home"}])
    else:
        rows.append(
            [
                {"text": "🔄 Đo lại Watt thực tế", "callback_data": "menu:clock"},
                {"text": "⬅️ Menu chính", "callback_data": "menu:home"},
            ]
        )
    return BotReply(text="\n".join(lines), reply_markup={"inline_keyboard": rows}, toast=toast)


def _oc_menu_reply(
    cfg: AppConfig,
    controller: HostController,
    *,
    unlocked: bool,
    notice: str | None = None,
    toast: str = "",
) -> BotReply:
    snap = _read_snapshot(cfg, controller)
    hw = snap["hw"]
    gpu = snap["gpu"]
    state = snap["state"]
    prof = snap["profile"]
    gpu_name = short_gpu_name(hw)
    presets = get_oc_presets_for_gpu(hw)
    live_oc = read_nvml_clock_offsets()
    mem_lock = resolve_target_mem_clock_mhz(cfg, prof)
    eff_core, eff_mem = resolve_target_oc_offsets(
        cfg, thermal_step_offset=state.thermal_step_offset, lock_mem_clock_mhz=mem_lock
    )

    lines: list[str] = []
    if notice:
        lines.append(notice)
        lines.append("")
    oc_badge = "🔥 <b>ĐANG BẬT</b>" if cfg.gpu.oc_offset_enabled else "⚪ <b>ĐANG TẮT</b>"
    lines.append(f"🔥 <b>ÉP XUNG NVML CORE / MEMORY — {_esc(gpu_name)}</b>")
    lines.append(f"• Trạng thái: {oc_badge}")
    lines.append(
        f"• Cấu hình: Core <code>{cfg.gpu.core_clock_offset_mhz:+d} MHz</code> · "
        f"Mem <code>{cfg.gpu.mem_clock_offset_mhz:+d} MHz</code>"
    )
    if live_oc is not None:
        lines.append(
            f"• NVML thực tế: Core <code>{live_oc.core_offset_mhz:+d} MHz</code> · "
            f"Mem <code>{live_oc.mem_offset_mhz:+d} MHz</code>"
        )
    if cfg.gpu.oc_offset_enabled and (eff_core != cfg.gpu.core_clock_offset_mhz or eff_mem != cfg.gpu.mem_clock_offset_mhz):
        lines.append(
            f"• Áp dụng thực: Core <code>{eff_core:+d} MHz</code> · Mem <code>{eff_mem:+d} MHz</code> "
            "<i>(tự điều chỉnh theo nhiệt/VRAM lock)</i>"
        )
    if gpu is not None:
        lines.append(
            f"• Đo thực: <b>{gpu.temp_c:.0f}°C</b> · <b>{gpu.power_w:.1f}W</b> · "
            f"Hashrate: <b>{_esc(snap['hashrate'] or 'N/A')}</b>"
        )
    lines.append(
        "\n<i>An toàn: Pause, nhường VRAM, hạ nhiệt hoặc LOCKED_THERMAL sẽ tự trả offset về 0/0 MHz. "
        "Tắt OC không cần mật khẩu; bật OC cần nhập PIN.</i>"
    )

    rows: list[list[dict[str, str]]] = []
    if cfg.gpu.oc_offset_enabled:
        rows.append([{"text": "🛑 Tắt OC ngay (trả 0 / 0 MHz)", "callback_data": "act:oc_off"}])

    if unlocked:
        for p in presets:
            active_mark = (
                "✅ "
                if cfg.gpu.oc_offset_enabled
                and cfg.gpu.core_clock_offset_mhz == p.core_offset_mhz
                and cfg.gpu.mem_clock_offset_mhz == p.mem_offset_mhz
                else ""
            )
            rows.append(
                [
                    {
                        "text": f"{active_mark}{p.icon} {p.label}",
                        "callback_data": f"ocset:{p.core_offset_mhz}:{p.mem_offset_mhz}",
                    }
                ]
            )
        rows.append([{"text": "🔒 Khóa lại phiên OC", "callback_data": "act:oc_lock"}])
    else:
        btn_txt = "🔐 Nhập PIN để đổi mức OC" if cfg.gpu.oc_offset_enabled else "🔐 Nhập PIN để Bật OC"
        rows.append([{"text": btn_txt, "callback_data": "menu:oc_pin"}])

    rows.append(
        [
            {"text": "🔄 Làm mới", "callback_data": "menu:oc"},
            {"text": "⬅️ Menu chính", "callback_data": "menu:home"},
        ]
    )
    return BotReply(text="\n".join(lines), reply_markup={"inline_keyboard": rows}, toast=toast)


def _oc_pin_pad_reply(
    buffer_len: int,
    notice: str | None = None,
    toast: str = "",
) -> BotReply:
    masked = " ".join(["•"] * buffer_len) if buffer_len > 0 else "<i>(chưa nhập)</i>"
    lines: list[str] = []
    if notice:
        lines.append(notice)
        lines.append("")
    lines.append("🔐 <b>NHẬP MẬT KHẨU MỞ KHÓA ÉP XUNG OC</b>")
    lines.append(f"• Mã PIN: <code>{masked}</code>" if buffer_len > 0 else f"• Mã PIN: {masked}")
    lines.append("\n<i>Bấm các phím số bên dưới (không lộ mật khẩu trong lịch sử chat):</i>")

    markup = {
        "inline_keyboard": [
            [
                {"text": "1", "callback_data": "ocpin:1"},
                {"text": "2", "callback_data": "ocpin:2"},
                {"text": "3", "callback_data": "ocpin:3"},
            ],
            [
                {"text": "4", "callback_data": "ocpin:4"},
                {"text": "5", "callback_data": "ocpin:5"},
                {"text": "6", "callback_data": "ocpin:6"},
            ],
            [
                {"text": "7", "callback_data": "ocpin:7"},
                {"text": "8", "callback_data": "ocpin:8"},
                {"text": "9", "callback_data": "ocpin:9"},
            ],
            [
                {"text": "⌫ Xóa", "callback_data": "ocpin:del"},
                {"text": "0", "callback_data": "ocpin:0"},
                {"text": "🧹 Nhập lại", "callback_data": "ocpin:clr"},
            ],
            [
                {"text": "✅ Xác nhận", "callback_data": "ocpin:ok"},
                {"text": "❌ Hủy", "callback_data": "menu:oc"},
            ],
        ]
    }
    return BotReply(text="\n".join(lines), reply_markup=markup, toast=toast)


def _pause_menu_reply(
    cfg: AppConfig,
    controller: HostController,
    notice: str | None = None,
    toast: str = "",
) -> BotReply:
    state = controller.load_state()
    badge, mode_label = MODE_BADGES.get(state.mode, ("⚪", state.mode.value))
    lines: list[str] = []
    if notice:
        lines.append(notice)
        lines.append("")
    lines.append("⏸️ <b>TẠM DỪNG &amp; HẸN GIỜ ĐÀO</b>")
    lines.append(f"• Trạng thái hiện tại: {badge} <b>{mode_label}</b>")
    lines.append(f"• Khi dừng, GPU tự trả về mặc định <code>{cfg.gpu.default_power_limit_w}W</code> (mở khóa xung).")
    lines.append("\n<i>Chọn thời gian tạm dừng:</i>")

    markup = {
        "inline_keyboard": [
            [
                {"text": "⏱️ 30 phút", "callback_data": "pause:30m"},
                {"text": "⏱️ 1 giờ", "callback_data": "pause:1h"},
            ],
            [
                {"text": "⏱️ 2 giờ", "callback_data": "pause:2h"},
                {"text": "⏱️ 4 giờ", "callback_data": "pause:4h"},
            ],
            [
                {"text": "🌙 8 giờ", "callback_data": "pause:8h"},
                {"text": "🛑 Dừng hẳn", "callback_data": "pause:forever"},
            ],
            [
                {"text": "▶️ Tiếp tục đào ngay", "callback_data": "act:resume"},
                {"text": "⬅️ Menu chính", "callback_data": "menu:home"},
            ],
        ]
    }
    return BotReply(text="\n".join(lines), reply_markup=markup, toast=toast)


def _safety_menu_reply(
    cfg: AppConfig,
    controller: HostController,
    notice: str | None = None,
    toast: str = "",
) -> BotReply:
    snap = _read_snapshot(cfg, controller)
    state = snap["state"]
    recent_trips = snap["recent_trips"]
    badge, mode_label = MODE_BADGES.get(state.mode, ("⚪", state.mode.value))

    hw = snap["hw"]
    lines: list[str] = []
    if notice:
        lines.append(notice)
        lines.append("")
    tier = resolve_tier_for_clock(cfg.gpu.lock_core_clock_mhz, hw)
    eff_clk, eff_pl, eff_tier = resolve_effective_tuning(cfg, state.thermal_step_offset, hw)
    lines.append("🛡️ <b>NGƯỠNG BẢO VỆ &amp; CẦU DAO NHIỆT</b>")
    lines.append(f"• Trạng thái: {badge} <b>{mode_label}</b>")
    if state.mode == MinerMode.PAUSED_BOOT_DELAY and state.last_reason:
        lines.append(
            f"• Đếm ngược: <i>{_esc(state.last_reason)} (bấm ▶️ Tiếp tục để chạy ngay)</i>"
        )
    if state.thermal_step_offset < 0:
        lines.append(
            f"• Mức tải hiện tại: {eff_tier.icon} <b>{_esc(eff_tier.label)}</b> "
            f"<i>(hạ nhiệt bậc {state.thermal_step_offset}: {eff_clk} MHz / PL {eff_pl}W; gốc {cfg.gpu.lock_core_clock_mhz} MHz)</i>"
        )
    else:
        lines.append(
            f"• Mức tải hiện tại: {tier.icon} <b>{_esc(tier.label)}</b> · "
            f"<code>{cfg.gpu.lock_core_clock_mhz} MHz</code> / PL <code>{cfg.gpu.power_limit_w}W</code>"
        )
    lines.append(
        f"• Cắt nhiệt (1h): <code>{len(recent_trips)} / {cfg.thermal.breaker_max_trips}</code>"
    )
    lines.append("")
    lines.append(
        f"• GPU: ngắt ≥ <b>{cfg.thermal.gpu_stop_c:.0f}°C</b> · chạy lại ≤ <code>{cfg.thermal.gpu_resume_c:.0f}°C</code>"
    )
    if cfg.thermal.nvme_monitoring:
        lines.append(
            f"• NVMe S1: ngắt ≥ <b>{cfg.thermal.nvme_sensor1_stop_c:.0f}°C</b> · chạy lại ≤ <code>{cfg.thermal.nvme_sensor1_resume_c:.0f}°C</code>"
        )
        lines.append(
            f"• NVMe Comp: ngắt ≥ <b>{cfg.thermal.nvme_composite_stop_c:.0f}°C</b> · chạy lại ≤ <code>{cfg.thermal.nvme_composite_resume_c:.0f}°C</code>"
        )
    else:
        lines.append("• NVMe: <i>đã tắt (nvme_monitoring = false)</i>")
    lines.append(
        f"• Auto-pause VRAM ngoài: &gt; <code>{cfg.gpu.vram_pause_threshold_mib / 1024:.1f} GB</code> · hồi ≤ <code>{cfg.gpu.vram_resume_threshold_mib / 1024:.1f} GB</code>"
    )
    isolation_txt = (
        "Windows Firewall LAN-Block · ACL"
        if isinstance(controller, WindowsHostController) or is_windows()
        else "1536M RAM / 0 Swap"
    )
    lines.append(
        f"• Chờ sau reboot: <code>{cfg.boot_delay_seconds // 60} phút ({cfg.boot_delay_seconds}s)</code> · "
        f"Chờ nguội: <code>{cfg.thermal.cooldown_seconds}s</code> · Cô lập: <code>{isolation_txt}</code>"
    )

    markup = {
        "inline_keyboard": [
            [{"text": "🔓 Mở khóa cầu dao nhiệt (LOCKED_THERMAL)", "callback_data": "act:unlock"}],
            [
                {"text": "🔄 Làm mới", "callback_data": "menu:safety"},
                {"text": "⬅️ Menu chính", "callback_data": "menu:home"},
            ],
        ]
    }
    return BotReply(text="\n".join(lines), reply_markup=markup, toast=toast)


def _format_clock_change_feedback(
    new_cfg: AppConfig,
    hw: Any,
    mhz: int,
    prev_mode: MinerMode,
    new_mode: MinerMode,
) -> tuple[str, str]:
    t_new = resolve_tier_for_clock(mhz, hw)
    ssd_notice = (
        f" · ngắt SSD <b>≥ {t_new.nvme_sensor1_stop_c:.0f}°C</b>"
        if new_cfg.thermal.nvme_monitoring
        else ""
    )
    spec = (
        f"{t_new.icon} <b>{_esc(t_new.label)}</b> "
        f"(<code>{mhz} MHz</code> · PL <code>{new_cfg.gpu.power_limit_w}W</code> · "
        f"ngắt GPU <b>≥ {t_new.gpu_stop_c:.0f}°C</b>{ssd_notice})"
    )
    if new_mode == MinerMode.MINING:
        return (
            f"⚡ <b>OK — Đã chuyển &amp; áp dụng trực tiếp sang</b> {spec}.",
            f"{t_new.icon} {mhz} MHz (áp dụng ngay)",
        )
    if prev_mode == MinerMode.PAUSED_THERMAL and new_mode == MinerMode.STOPPED:
        return (
            f"⚡ <b>OK — Đã hạ xuống</b> {spec} <b>&amp; tự bật lại máy đào</b> (chạy trong vài giây).",
            f"{t_new.icon} {mhz} MHz · Tự bật lại đào",
        )
    if new_mode == MinerMode.LOCKED_THERMAL:
        return (
            f"⚡ <b>OK — Đã lưu mức</b> {spec}.\n"
            f"<i>Máy đang KHÓA MẠCH NHIỆT — bấm 🔓 Mở khóa bên dưới để chạy lại.</i>",
            f"Đã lưu {mhz} MHz (đang khóa nhiệt)",
        )
    if new_mode == MinerMode.PAUSED_THERMAL:
        return (
            f"⚡ <b>OK — Đã lưu mức</b> {spec}.\n"
            f"<i>Máy đang tạm dừng quá nhiệt — chờ nguội hoặc bấm ▶️ Bật đào ngay bên dưới.</i>",
            f"Đã lưu {mhz} MHz (đang chờ nguội)",
        )
    _, mode_label = MODE_BADGES.get(new_mode, ("⚪", new_mode.value))
    return (
        f"⚡ <b>OK — Đã lưu mức</b> {spec}.\n"
        f"<i>Máy đang {mode_label.lower()} — bấm ▶️ Bật đào ngay bên dưới để chạy với mức mới.</i>",
        f"Đã lưu {mhz} MHz (đang tạm dừng)",
    )


def _default_api_caller(
    bot_token: str,
    method: str,
    payload: dict[str, Any],
    timeout: int = 25,
) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{bot_token}/{method}"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
        if exc.code == 400 and "message is not modified" in body.lower():
            return {"ok": True, "not_modified": True}
        raise RuntimeError(f"Telegram API {method} HTTP {exc.code}: {body}") from exc


class TelegramBotHandler:
    """Authorizes and dispatches Telegram slash commands, Reply Keyboard buttons, and Inline callbacks."""

    def __init__(
        self,
        config_path: Path,
        secrets_path: Path,
        miner_env_path: Path,
        controller: HostController,
    ) -> None:
        self.config_path = config_path
        self.secrets_path = secrets_path
        self.miner_env_path = miner_env_path
        self.controller = controller
        self._oc_pin_buffer: str = ""
        self._oc_fail_count: int = 0
        self._oc_lockout_until: float = 0.0
        self._oc_unlocked_until: float = 0.0

    def _is_oc_unlocked(self, now: float) -> bool:
        return now < self._oc_unlocked_until

    def _verify_oc_pass(self, cfg: AppConfig, entered: str, now: float) -> tuple[bool, str]:
        expected = cfg.secrets.oc_unlock_pass.strip()
        if not expected:
            return (
                False,
                "Chưa cấu hình <code>OC_UNLOCK_PASS</code> trong <code>secrets.env</code>. "
                "Hãy thêm <code>OC_UNLOCK_PASS=...</code> rồi thử lại.",
            )
        if now < self._oc_lockout_until:
            rem = max(1, int(self._oc_lockout_until - now))
            mins, secs = divmod(rem, 60)
            return (
                False,
                f"Đã bị khóa nhập mật khẩu OC do sai quá {OC_MAX_PIN_FAILS} lần "
                f"(thử lại sau <code>{mins}m {secs:02d}s</code>).",
            )
        if hmac.compare_digest(entered.strip(), expected):
            self._oc_fail_count = 0
            self._oc_unlocked_until = now + OC_UNLOCK_TTL_SECONDS
            return True, ""
        self._oc_fail_count += 1
        if self._oc_fail_count >= OC_MAX_PIN_FAILS:
            self._oc_fail_count = 0
            self._oc_lockout_until = now + OC_LOCKOUT_SECONDS
            return (
                False,
                f"Sai mật khẩu {OC_MAX_PIN_FAILS} lần liên tiếp — đã tạm khóa mở OC trong 5 phút.",
            )
        left = OC_MAX_PIN_FAILS - self._oc_fail_count
        return False, f"Sai mật khẩu OC (còn <code>{left}</code> lần thử trước khi khóa 5 phút)."

    def _run_to_result(self, fn: Callable[[list[str]], int]) -> tuple[int, str]:
        lines: list[str] = []
        rc = fn(lines)
        return rc, "\n".join(lines).strip()

    def _is_authorized(self, cfg: AppConfig, chat_id: str | int) -> bool:
        allowed = cfg.secrets.telegram_chat_id.strip()
        incoming = str(chat_id).strip()
        if not allowed or incoming != allowed:
            LOGGER.warning("Ignored unauthorized Telegram interaction from chat_id=%s", incoming)
            return False
        return True

    def handle_message(
        self,
        chat_id: str | int,
        text: str,
        now_ts: float | None = None,
    ) -> BotReply | None:
        cfg = load_config(self.config_path, self.secrets_path)
        if not self._is_authorized(cfg, chat_id):
            return None

        raw = text.strip()
        mapped = REPLY_BUTTON_ROUTES.get(raw.lower())
        if mapped is not None:
            raw = mapped

        if not raw.startswith("/"):
            return None

        parts = raw.split()
        cmd_token = parts[0].split("@", 1)[0].lower()
        args = parts[1:]
        now = time.time() if now_ts is None else now_ts

        if cmd_token == "/start":
            return _home_menu_reply(
                cfg,
                self.controller,
                banner="👋 <b>Chào mừng tới minner Bot!</b> Bàn phím nhanh bên dưới và menu nút bấm đã sẵn sàng.",
                send_reply_keyboard=True,
            )

        if cmd_token == "/menu":
            return _home_menu_reply(cfg, self.controller)

        if cmd_token == "/help":
            oc_help_line = (
                "• /oc — Bật/tắt ép xung NVML Core/Mem (cần PIN khi bật; tắt 1 chạm)\n"
                if is_oc_feature_enabled()
                else ""
            )
            return BotReply(
                text=(
                    "🤖 <b>minner Bot — Hướng dẫn nhanh</b>\n\n"
                    "Bạn có thể bấm <b>100% bằng nút</b> ở bàn phím dưới hoặc bấm nút <b>Menu</b> góc trái:\n\n"
                    "• /menu — Mở bảng điều khiển chính\n"
                    "• /status — Xem hashrate, điện, nhiệt GPU/NVMe\n"
                    "• /earnings — Xem số dư &amp; thu nhập USD/VND/BTC\n"
                    "• /top — Xem Top 5 coin đào lời nhất &amp; bấm đổi ngay\n"
                    "• /switch — Chọn Coin / Pool đào\n"
                    "• /clock — Chọn mức Watt &amp; xung GPU\n"
                    f"{oc_help_line}"
                    "• /pause — Tạm dừng / hẹn giờ dừng (VD: <code>/pause 2h</code>)\n"
                    "• /resume — Tiếp tục đào\n"
                    "• /unlock — Xem ngưỡng an toàn &amp; mở khóa nhiệt"
                ),
                reply_markup={
                    "inline_keyboard": [
                        [{"text": "🎛️ Mở Bảng điều khiển chính", "callback_data": "menu:home"}]
                    ]
                },
            )

        if cmd_token in ("/status", "/report"):
            return _status_reply(cfg, self.controller)

        if cmd_token in ("/earnings", "/balance", "/money"):
            return _earnings_menu_reply(cfg, self.controller)

        if cmd_token in ("/top", "/top5", "/rank", "/best"):
            return _top_coins_menu_reply(cfg, self.controller)

        if cmd_token == "/pause":
            if not args:
                return _pause_menu_reply(cfg, self.controller)
            duration = args[0]
            rc, out = self._run_to_result(
                lambda sink: cmd_pause(cfg, self.controller, duration=duration, now_ts=now, sink=sink)
            )
            if rc != 0:
                return _pause_menu_reply(
                    cfg,
                    self.controller,
                    notice=f"❌ <b>ERROR:</b> <code>{_esc(out)}</code>",
                )
            return _pause_menu_reply(
                cfg,
                self.controller,
                notice=f"⏸️ <b>OK — Đã tạm dừng đào trong {_esc(duration)}</b> (GPU trả về {cfg.gpu.default_power_limit_w}W).",
            )

        if cmd_token == "/resume":
            rc, out = self._run_to_result(
                lambda sink: cmd_resume(
                    cfg, self.controller, miner_env_path=self.miner_env_path, now_ts=now, sink=sink
                )
            )
            if rc != 0:
                return _home_menu_reply(
                    cfg,
                    self.controller,
                    banner=f"⛔ <b>Không thể tiếp tục đào</b>\n<code>{_esc(out)}</code>",
                )
            return _home_menu_reply(
                cfg,
                self.controller,
                banner=f"▶️ <b>OK — Đã bật lại máy đào</b> (<code>{_esc(cfg.active_profile)}</code>).",
            )

        if cmd_token == "/unlock":
            rc, out = self._run_to_result(
                lambda sink: cmd_unlock(
                    cfg, self.controller, miner_env_path=self.miner_env_path, now_ts=now, sink=sink
                )
            )
            if rc != 0:
                return _safety_menu_reply(
                    cfg,
                    self.controller,
                    notice=f"❌ <b>Không thể mở khóa:</b> <code>{_esc(out)}</code>",
                )
            return _safety_menu_reply(
                cfg,
                self.controller,
                notice="🔓 <b>OK — Đã mở khóa cầu dao nhiệt</b> (bộ đếm cắt nhiệt về 0/3).",
            )

        if cmd_token == "/switch":
            if not args:
                return _coins_menu_reply(cfg)
            rc, out = self._run_to_result(
                lambda sink: cmd_switch(
                    self.config_path,
                    self.secrets_path,
                    self.miner_env_path,
                    self.controller,
                    args[0],
                    now_ts=now,
                    sink=sink,
                )
            )
            new_cfg = load_config(self.config_path, self.secrets_path)
            if rc != 0:
                return _coins_menu_reply(
                    new_cfg,
                    notice=f"❌ <b>Đổi profile thất bại:</b> <code>{_esc(out)}</code>",
                )
            return _coins_menu_reply(
                new_cfg,
                notice=f"🔄 <b>OK — Đã chuyển sang <code>{_esc(args[0])}</code></b>.",
            )

        if cmd_token == "/clock":
            if not args:
                return _clock_menu_reply(cfg, self.controller)
            try:
                mhz = int(args[0])
            except ValueError:
                return _clock_menu_reply(
                    cfg,
                    self.controller,
                    notice=f"❌ <b>ERROR:</b> Giá trị không hợp lệ <code>{_esc(args[0])}</code> (phạm vi {SAFE_CLOCK_MIN_MHZ}–{SAFE_CLOCK_MAX_MHZ} MHz).",
                )
            prev_mode = self.controller.load_state().mode
            hw = read_gpu_hardware_info()
            rc, msg = cmd_set_clock(
                self.config_path,
                self.secrets_path,
                self.controller,
                mhz,
                now_ts=now,
                hw=hw,
                miner_env_path=self.miner_env_path,
            )
            new_cfg = load_config(self.config_path, self.secrets_path)
            if rc != 0:
                return _clock_menu_reply(
                    new_cfg,
                    self.controller,
                    notice=f"❌ <b>ERROR:</b> <code>{_esc(msg)}</code>",
                )
            new_mode = self.controller.load_state().mode
            notice, _ = _format_clock_change_feedback(new_cfg, hw, mhz, prev_mode, new_mode)
            return _clock_menu_reply(new_cfg, self.controller, notice=notice)

        if cmd_token == "/oc":
            if args and args[0].lower() == "off":
                self._oc_pin_buffer = ""
                rc, msg = cmd_set_oc_offset(
                    self.config_path, self.secrets_path, self.controller, enabled=False, now_ts=now
                )
                new_cfg = load_config(self.config_path, self.secrets_path)
                notice = (
                    "🛑 <b>OK — Đã tắt ép xung NVML (trả 0 / 0 MHz).</b>"
                    if rc == 0
                    else f"❌ <b>ERROR:</b> <code>{_esc(msg)}</code>"
                )
                if not is_oc_feature_enabled():
                    return _home_menu_reply(new_cfg, self.controller, banner=notice)
                return _oc_menu_reply(
                    new_cfg, self.controller, unlocked=self._is_oc_unlocked(now), notice=notice
                )
            if not is_oc_feature_enabled():
                return _home_menu_reply(
                    cfg,
                    self.controller,
                    banner="⛔ <b>Tính năng ép xung NVML OC hiện đang tạm tắt (disabled).</b>",
                )
            if not args:
                return _oc_menu_reply(cfg, self.controller, unlocked=self._is_oc_unlocked(now))
            sub_cmd = args[0].lower()
            if sub_cmd == "on":
                if len(args) < 2:
                    return _oc_menu_reply(
                        cfg,
                        self.controller,
                        unlocked=self._is_oc_unlocked(now),
                        notice="🔐 Hãy bấm nút <b>Nhập PIN để Bật OC</b> hoặc gõ <code>/oc on &lt;pass&gt; [core] [mem]</code>.",
                    )
                ok_pass, err_html = self._verify_oc_pass(cfg, args[1], now)
                if not ok_pass:
                    return _oc_menu_reply(
                        cfg, self.controller, unlocked=False, notice=f"⛔ {err_html}"
                    )
                hw = read_gpu_hardware_info()
                default_preset = get_oc_presets_for_gpu(hw)[0]
                target_core = cfg.gpu.core_clock_offset_mhz
                target_mem = cfg.gpu.mem_clock_offset_mhz
                if len(args) >= 4:
                    try:
                        target_core = int(args[2])
                        target_mem = int(args[3])
                    except ValueError:
                        return _oc_menu_reply(
                            cfg,
                            self.controller,
                            unlocked=True,
                            notice="❌ <b>ERROR:</b> Cú pháp đúng: <code>/oc on &lt;pass&gt; 200 1000</code>",
                        )
                elif target_core == 0 and target_mem == 0:
                    target_core = default_preset.core_offset_mhz
                    target_mem = default_preset.mem_offset_mhz
                rc, msg = cmd_set_oc_offset(
                    self.config_path,
                    self.secrets_path,
                    self.controller,
                    enabled=True,
                    core_offset_mhz=target_core,
                    mem_offset_mhz=target_mem,
                    now_ts=now,
                )
                new_cfg = load_config(self.config_path, self.secrets_path)
                notice = (
                    f"🔥 <b>OK — Đã bật OC NVML: Core <code>{target_core:+d} MHz</code> / Mem <code>{target_mem:+d} MHz</code></b>."
                    if rc == 0
                    else f"❌ <b>ERROR:</b> <code>{_esc(msg)}</code>"
                )
                return _oc_menu_reply(new_cfg, self.controller, unlocked=True, notice=notice)
            return _oc_menu_reply(
                cfg,
                self.controller,
                unlocked=self._is_oc_unlocked(now),
                notice="ℹ️ Dùng <code>/oc</code>, <code>/oc off</code> hoặc bấm nút bên dưới.",
            )

        return _home_menu_reply(
            cfg,
            self.controller,
            banner=f"❓ Lệnh không nhận diện: <code>{_esc(cmd_token)}</code>. Hãy bấm chọn từ menu bên dưới:",
        )

    def handle_callback(
        self,
        chat_id: str | int,
        data: str,
        now_ts: float | None = None,
    ) -> BotReply | None:
        cfg = load_config(self.config_path, self.secrets_path)
        if not self._is_authorized(cfg, chat_id):
            return None

        now = time.time() if now_ts is None else now_ts
        cb = data.strip()

        if cb == "menu:home":
            self._oc_pin_buffer = ""
            return _home_menu_reply(cfg, self.controller, toast="Đã cập nhật bảng điều khiển")

        if cb == "act:oc_off":
            self._oc_pin_buffer = ""
            rc, msg = cmd_set_oc_offset(
                self.config_path, self.secrets_path, self.controller, enabled=False, now_ts=now
            )
            new_cfg = load_config(self.config_path, self.secrets_path)
            notice = (
                "🛑 <b>OK — Đã tắt ép xung NVML (trả 0 / 0 MHz ngay lập tức).</b>"
                if rc == 0
                else f"❌ <b>ERROR:</b> <code>{_esc(msg)}</code>"
            )
            if not is_oc_feature_enabled():
                return _home_menu_reply(
                    new_cfg, self.controller, banner=notice, toast="Đã tắt OC (0/0 MHz)"
                )
            return _oc_menu_reply(
                new_cfg,
                self.controller,
                unlocked=self._is_oc_unlocked(now),
                notice=notice,
                toast="Đã tắt OC (0/0 MHz)" if rc == 0 else "Lỗi tắt OC",
            )

        if (
            cb in ("menu:oc", "menu:oc_pin", "act:oc_lock")
            or cb.startswith("ocpin:")
            or cb.startswith("ocset:")
        ) and not is_oc_feature_enabled():
            self._oc_pin_buffer = ""
            return _home_menu_reply(
                cfg,
                self.controller,
                banner="⛔ <b>Tính năng ép xung NVML OC hiện đang tạm tắt (disabled).</b>",
                toast="Tính năng OC đang tạm tắt",
            )

        if cb == "menu:oc":
            self._oc_pin_buffer = ""
            return _oc_menu_reply(
                cfg, self.controller, unlocked=self._is_oc_unlocked(now), toast="Ép xung NVML Core/Mem"
            )

        if cb == "menu:oc_pin":
            self._oc_pin_buffer = ""
            if not cfg.secrets.oc_unlock_pass.strip():
                return _oc_menu_reply(
                    cfg,
                    self.controller,
                    unlocked=False,
                    notice=(
                        "⛔ Chưa cấu hình <code>OC_UNLOCK_PASS</code> trong <code>secrets.env</code>. "
                        "Hãy thêm <code>OC_UNLOCK_PASS=...</code> để bật tính năng ép xung."
                    ),
                    toast="Chưa cấu hình OC_UNLOCK_PASS",
                )
            if now < self._oc_lockout_until:
                rem = max(1, int(self._oc_lockout_until - now))
                mins, secs = divmod(rem, 60)
                return _oc_menu_reply(
                    cfg,
                    self.controller,
                    unlocked=False,
                    notice=f"⛔ Đang khóa nhập PIN OC ({mins}m {secs:02d}s còn lại).",
                    toast="Đang khóa nhập PIN",
                )
            return _oc_pin_pad_reply(0, toast="Nhập PIN mở khóa OC")

        if cb == "act:oc_lock":
            self._oc_pin_buffer = ""
            self._oc_unlocked_until = 0.0
            return _oc_menu_reply(
                cfg,
                self.controller,
                unlocked=False,
                notice="🔒 <b>Đã khóa lại phiên chỉnh OC.</b>",
                toast="Đã khóa phiên OC",
            )

        if cb.startswith("ocpin:"):
            key = cb.split(":", 1)[1]
            if not cfg.secrets.oc_unlock_pass.strip():
                self._oc_pin_buffer = ""
                return _oc_menu_reply(
                    cfg,
                    self.controller,
                    unlocked=False,
                    notice="⛔ Chưa cấu hình <code>OC_UNLOCK_PASS</code> trong <code>secrets.env</code>.",
                    toast="Chưa cấu hình OC_UNLOCK_PASS",
                )
            if now < self._oc_lockout_until:
                self._oc_pin_buffer = ""
                rem = max(1, int(self._oc_lockout_until - now))
                mins, secs = divmod(rem, 60)
                return _oc_menu_reply(
                    cfg,
                    self.controller,
                    unlocked=False,
                    notice=f"⛔ Đang khóa nhập PIN OC ({mins}m {secs:02d}s còn lại).",
                    toast="Đang khóa nhập PIN",
                )
            if key == "del":
                self._oc_pin_buffer = self._oc_pin_buffer[:-1]
                return _oc_pin_pad_reply(len(self._oc_pin_buffer))
            if key == "clr":
                self._oc_pin_buffer = ""
                return _oc_pin_pad_reply(0, toast="Đã xóa PIN đang nhập")
            if key in "0123456789" and len(key) == 1:
                if len(self._oc_pin_buffer) < OC_PIN_MAX_LEN:
                    self._oc_pin_buffer += key
                return _oc_pin_pad_reply(len(self._oc_pin_buffer))
            if key == "ok":
                entered = self._oc_pin_buffer
                self._oc_pin_buffer = ""
                ok_pass, err_html = self._verify_oc_pass(cfg, entered, now)
                if not ok_pass:
                    if now < self._oc_lockout_until:
                        return _oc_menu_reply(
                            cfg,
                            self.controller,
                            unlocked=False,
                            notice=f"⛔ {err_html}",
                            toast="Đã khóa nhập PIN 5 phút",
                        )
                    return _oc_pin_pad_reply(0, notice=f"❌ {err_html}", toast="Sai mật khẩu OC")
                hw = read_gpu_hardware_info()
                default_preset = get_oc_presets_for_gpu(hw)[0]
                target_core = cfg.gpu.core_clock_offset_mhz
                target_mem = cfg.gpu.mem_clock_offset_mhz
                if target_core == 0 and target_mem == 0:
                    target_core = default_preset.core_offset_mhz
                    target_mem = default_preset.mem_offset_mhz
                rc, msg = cmd_set_oc_offset(
                    self.config_path,
                    self.secrets_path,
                    self.controller,
                    enabled=True,
                    core_offset_mhz=target_core,
                    mem_offset_mhz=target_mem,
                    now_ts=now,
                )
                new_cfg = load_config(self.config_path, self.secrets_path)
                notice = (
                    f"🔓🔥 <b>Mở khóa thành công — Đã bật OC NVML "
                    f"(Core <code>{target_core:+d}</code> / Mem <code>{target_mem:+d} MHz</code>).</b>"
                    if rc == 0
                    else f"❌ <b>ERROR:</b> <code>{_esc(msg)}</code>"
                )
                return _oc_menu_reply(
                    new_cfg,
                    self.controller,
                    unlocked=True,
                    notice=notice,
                    toast="Đã bật OC NVML" if rc == 0 else "Lỗi bật OC",
                )
            return _oc_pin_pad_reply(len(self._oc_pin_buffer))

        if cb.startswith("ocset:"):
            if not self._is_oc_unlocked(now):
                return _oc_menu_reply(
                    cfg,
                    self.controller,
                    unlocked=False,
                    notice="🔐 Phiên OC đang khóa hoặc đã hết hạn 5 phút. Bấm <b>Nhập PIN</b> để mở khóa lại.",
                    toast="Cần nhập PIN để bật/đổi OC",
                )
            parts = cb.split(":")
            if len(parts) != 3:
                return _oc_menu_reply(cfg, self.controller, unlocked=True, toast="Preset không hợp lệ")
            try:
                core_mhz = int(parts[1])
                mem_mhz = int(parts[2])
            except ValueError:
                return _oc_menu_reply(cfg, self.controller, unlocked=True, toast="Preset không hợp lệ")
            rc, msg = cmd_set_oc_offset(
                self.config_path,
                self.secrets_path,
                self.controller,
                enabled=True,
                core_offset_mhz=core_mhz,
                mem_offset_mhz=mem_mhz,
                now_ts=now,
            )
            new_cfg = load_config(self.config_path, self.secrets_path)
            notice = (
                f"🔥 <b>OK — Đã áp dụng OC NVML: Core <code>{core_mhz:+d} MHz</code> / Mem <code>{mem_mhz:+d} MHz</code></b>."
                if rc == 0
                else f"❌ <b>ERROR:</b> <code>{_esc(msg)}</code>"
            )
            return _oc_menu_reply(
                new_cfg,
                self.controller,
                unlocked=True,
                notice=notice,
                toast=f"OC {core_mhz:+d}/{mem_mhz:+d} MHz" if rc == 0 else "Lỗi áp dụng OC",
            )

        if cb == "menu:coins":
            return _coins_menu_reply(cfg, toast="Chọn Coin / Pool")

        if cb == "menu:clock":
            return _clock_menu_reply(cfg, self.controller, toast="Chọn mức Watt / Xung")

        if cb == "menu:pause":
            return _pause_menu_reply(cfg, self.controller, toast="Chọn thời gian tạm dừng")

        if cb == "menu:safety":
            return _safety_menu_reply(cfg, self.controller, toast="Ngưỡng bảo vệ & Cầu dao nhiệt")

        if cb == "menu:earnings":
            return _earnings_menu_reply(cfg, self.controller, toast="Đã cập nhật thống kê thu nhập")

        if cb == "menu:top":
            return _top_coins_menu_reply(cfg, self.controller, toast="Đã cập nhật bảng Top 5 Coin")

        if cb == "act:status":
            return _status_reply(cfg, self.controller, toast="Đã làm mới trạng thái")

        if cb == "act:autosw_toggle":
            new_enabled = not cfg.profitability.auto_switch_enabled
            rc, msg = cmd_set_auto_switch(
                self.config_path, self.secrets_path, enabled=new_enabled, controller=self.controller
            )
            new_cfg = load_config(self.config_path, self.secrets_path)
            if rc != 0:
                return _top_coins_menu_reply(
                    new_cfg,
                    self.controller,
                    notice=f"❌ <b>Không thể đổi Auto-Switch:</b> <code>{_esc(msg)}</code>",
                    toast="Lỗi cập nhật cấu hình",
                )
            state_txt = "BẬT" if new_cfg.profitability.auto_switch_enabled else "TẮT"
            return _top_coins_menu_reply(
                new_cfg,
                self.controller,
                notice=f"🤖 <b>Auto-Profit-Switch: ĐÃ {state_txt}</b>",
                toast=f"Đã {state_txt.lower()} Auto-Profit-Switch",
            )

        if cb == "act:resume_clock":
            rc, out = self._run_to_result(
                lambda sink: cmd_resume(
                    cfg, self.controller, miner_env_path=self.miner_env_path, now_ts=now, sink=sink
                )
            )
            if rc != 0:
                return _clock_menu_reply(
                    cfg,
                    self.controller,
                    notice=f"⛔ <b>Không thể bật lại máy đào:</b> <code>{_esc(out)}</code>",
                    toast="Không thể bật lại (kiểm tra khóa nhiệt)",
                )
            return _clock_menu_reply(
                cfg,
                self.controller,
                notice=(
                    f"▶️ <b>OK — Đã bật lại máy đào</b> với mức "
                    f"<code>{cfg.gpu.lock_core_clock_mhz} MHz</code> / PL <code>{cfg.gpu.power_limit_w}W</code> "
                    f"(chạy trong vài giây)."
                ),
                toast="Đã bật lại máy đào",
            )

        if cb == "act:resume":
            rc, out = self._run_to_result(
                lambda sink: cmd_resume(
                    cfg, self.controller, miner_env_path=self.miner_env_path, now_ts=now, sink=sink
                )
            )
            if rc != 0:
                return _home_menu_reply(
                    cfg,
                    self.controller,
                    banner=f"⛔ <b>Không thể tiếp tục đào</b>\n<code>{_esc(out)}</code>",
                    toast="Không thể tiếp tục (kiểm tra khóa nhiệt)",
                )
            return _home_menu_reply(
                cfg,
                self.controller,
                banner=f"▶️ <b>OK — Đã bật lại máy đào</b> (<code>{_esc(cfg.active_profile)}</code>).",
                toast="Đã bật lại máy đào",
            )

        if cb == "act:unlock":
            rc, out = self._run_to_result(
                lambda sink: cmd_unlock(
                    cfg, self.controller, miner_env_path=self.miner_env_path, now_ts=now, sink=sink
                )
            )
            if rc != 0:
                return _safety_menu_reply(
                    cfg,
                    self.controller,
                    notice=f"❌ <b>Không thể mở khóa:</b> <code>{_esc(out)}</code>",
                    toast="Mở khóa thất bại",
                )
            return _safety_menu_reply(
                cfg,
                self.controller,
                notice="🔓 <b>OK — Đã mở khóa cầu dao nhiệt</b> (bộ đếm cắt nhiệt về 0/3).",
                toast="Đã mở khóa cầu dao nhiệt",
            )

        if cb.startswith("pause:"):
            raw_dur = cb.split(":", 1)[1]
            duration = None if raw_dur == "forever" else raw_dur
            rc, out = self._run_to_result(
                lambda sink: cmd_pause(cfg, self.controller, duration=duration, now_ts=now, sink=sink)
            )
            if rc != 0:
                return _pause_menu_reply(
                    cfg,
                    self.controller,
                    notice=f"❌ <b>Lỗi tạm dừng:</b> <code>{_esc(out)}</code>",
                    toast="Lỗi tạm dừng",
                )
            label = f"trong {duration}" if duration else "vô thời hạn"
            return _pause_menu_reply(
                cfg,
                self.controller,
                notice=f"⏸️ <b>OK — Đã tạm dừng {label}</b> (GPU đã trả về {cfg.gpu.default_power_limit_w}W).",
                toast=f"Đã tạm dừng {label}",
            )

        if cb.startswith("topsw:"):
            profile_name = cb.split(":", 1)[1]
            rc, out = self._run_to_result(
                lambda sink: cmd_switch(
                    self.config_path,
                    self.secrets_path,
                    self.miner_env_path,
                    self.controller,
                    profile_name,
                    now_ts=now,
                    sink=sink,
                )
            )
            new_cfg = load_config(self.config_path, self.secrets_path)
            if rc != 0:
                return _top_coins_menu_reply(
                    new_cfg,
                    self.controller,
                    notice=f"❌ <b>Đổi coin thất bại:</b> <code>{_esc(out)}</code>",
                    toast="Đổi coin thất bại",
                )
            return _top_coins_menu_reply(
                new_cfg,
                self.controller,
                notice=f"🔄 <b>OK — Đã chuyển sang <code>{_esc(profile_name)}</code></b>.",
                toast=f"Đã chuyển sang {profile_name}",
            )

        if cb.startswith("sw:"):
            profile_name = cb.split(":", 1)[1]
            rc, out = self._run_to_result(
                lambda sink: cmd_switch(
                    self.config_path,
                    self.secrets_path,
                    self.miner_env_path,
                    self.controller,
                    profile_name,
                    now_ts=now,
                    sink=sink,
                )
            )
            new_cfg = load_config(self.config_path, self.secrets_path)
            if rc != 0:
                return _coins_menu_reply(
                    new_cfg,
                    notice=f"❌ <b>Đổi coin thất bại:</b> <code>{_esc(out)}</code>",
                    toast="Đổi coin thất bại",
                )
            return _coins_menu_reply(
                new_cfg,
                notice=f"🔄 <b>OK — Đã chuyển sang <code>{_esc(profile_name)}</code></b>.",
                toast=f"Đã chuyển sang {profile_name}",
            )

        if cb.startswith("clk:"):
            raw_mhz = cb.split(":", 1)[1]
            try:
                mhz = int(raw_mhz)
            except ValueError:
                return _clock_menu_reply(cfg, self.controller, notice="❌ Giá trị xung không hợp lệ.", toast="Lỗi xung")
            prev_mode = self.controller.load_state().mode
            hw = read_gpu_hardware_info()
            rc, msg = cmd_set_clock(
                self.config_path,
                self.secrets_path,
                self.controller,
                mhz,
                now_ts=now,
                hw=hw,
                miner_env_path=self.miner_env_path,
            )
            new_cfg = load_config(self.config_path, self.secrets_path)
            if rc != 0:
                return _clock_menu_reply(
                    new_cfg,
                    self.controller,
                    notice=f"❌ <b>Lỗi chỉnh xung:</b> <code>{_esc(msg)}</code>",
                    toast="Chỉnh xung thất bại",
                )
            new_mode = self.controller.load_state().mode
            notice, toast = _format_clock_change_feedback(new_cfg, hw, mhz, prev_mode, new_mode)
            return _clock_menu_reply(new_cfg, self.controller, notice=notice, toast=toast)

        return _home_menu_reply(cfg, self.controller, toast="Nút không hợp lệ")


class TelegramCommandPoller:
    """Long-polling Telegram loop supporting messages, Reply Keyboards, and Inline callback queries."""

    def __init__(
        self,
        handler: TelegramBotHandler,
        started_at: float | None = None,
        api_caller: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        poll_timeout_seconds: int = 15,
    ) -> None:
        self.handler = handler
        self.started_at = time.time() if started_at is None else started_at
        self._custom_api_caller = api_caller
        self._poll_timeout = poll_timeout_seconds
        self.offset: int = 0
        self._registered_token: str = ""
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def _call(self, bot_token: str, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self._custom_api_caller is not None:
            return self._custom_api_caller(method, payload)
        http_timeout = self._poll_timeout + 10 if method == "getUpdates" else 10
        return _default_api_caller(bot_token, method, payload, timeout=http_timeout)

    def ensure_commands_registered(self, bot_token: str) -> None:
        if not bot_token or bot_token == self._registered_token:
            return
        try:
            cmds = [c for c in BOT_COMMANDS if is_oc_feature_enabled() or c["command"] != "oc"]
            self._call(bot_token, "setMyCommands", {"commands": cmds})
            self._call(bot_token, "setChatMenuButton", {"menu_button": {"type": "commands"}})
            self._registered_token = bot_token
            LOGGER.info("Registered %d Telegram bot menu commands & menu button", len(cmds))
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Failed to register Telegram bot commands: %s", exc)

    def _send_reply(self, bot_token: str, chat_id: str | int, reply: BotReply) -> None:
        if reply.send_reply_keyboard:
            # First attach persistent bottom keyboard cleanly, then send inline control panel
            self._call(
                bot_token,
                "sendMessage",
                {
                    "chat_id": str(chat_id),
                    "text": "⌨️ <i>Bàn phím bấm nhanh đã được ghim ở bên dưới.</i>",
                    "parse_mode": "HTML",
                    "reply_markup": MAIN_REPLY_KEYBOARD,
                },
            )
        payload: dict[str, Any] = {
            "chat_id": str(chat_id),
            "text": reply.text[:4000],
            "parse_mode": "HTML",
        }
        if reply.reply_markup is not None:
            payload["reply_markup"] = reply.reply_markup
        self._call(bot_token, "sendMessage", payload)

    def poll_once(self, bot_token: str, now_ts: float | None = None) -> None:
        if not bot_token:
            return
        self.ensure_commands_registered(bot_token)
        payload: dict[str, Any] = {
            "timeout": self._poll_timeout,
            "allowed_updates": ["message", "callback_query"],
        }
        if self.offset > 0:
            payload["offset"] = self.offset

        resp = self._call(bot_token, "getUpdates", payload)
        if not isinstance(resp, dict) or not resp.get("ok"):
            return

        for upd in resp.get("result", []):
            update_id = int(upd.get("update_id", 0))
            if update_id >= self.offset:
                self.offset = update_id + 1

            cbq = upd.get("callback_query")
            if isinstance(cbq, dict):
                cb_id = cbq.get("id")
                cb_data = cbq.get("data", "")
                cb_msg = cbq.get("message") or {}
                cb_chat = cb_msg.get("chat") or {}
                chat_id = cb_chat.get("id")
                msg_id = cb_msg.get("message_id")
                from_id = (cbq.get("from") or {}).get("id")
                if chat_id is None or (from_id is not None and str(from_id) != str(chat_id)):
                    continue

                reply = self.handler.handle_callback(
                    chat_id=chat_id,
                    data=str(cb_data),
                    now_ts=now_ts,
                )
                if reply is None:
                    continue
                if cb_id:
                    self._call(
                        bot_token,
                        "answerCallbackQuery",
                        {"callback_query_id": str(cb_id), "text": reply.toast[:180]},
                    )
                if msg_id is not None:
                    edit_payload: dict[str, Any] = {
                        "chat_id": str(chat_id),
                        "message_id": int(msg_id),
                        "text": reply.text[:4000],
                        "parse_mode": "HTML",
                    }
                    if reply.reply_markup is not None:
                        edit_payload["reply_markup"] = reply.reply_markup
                    self._call(bot_token, "editMessageText", edit_payload)
                else:
                    self._send_reply(bot_token, chat_id, reply)
                continue

            msg = upd.get("message")
            if not isinstance(msg, dict):
                continue
            msg_date = float(msg.get("date", 0))
            if msg_date < (self.started_at - 5):
                continue
            text = msg.get("text")
            chat = msg.get("chat") or {}
            chat_id = chat.get("id")
            if not isinstance(text, str) or chat_id is None:
                continue

            reply = self.handler.handle_message(chat_id=chat_id, text=text, now_ts=now_ts)
            if reply is not None:
                self._send_reply(bot_token, chat_id, reply)

    def _run_loop(self, get_credentials: Callable[[], tuple[str, str]]) -> None:
        backoff = 2
        while not self._stop_event.is_set():
            token, chat_id = get_credentials()
            if not token or not chat_id:
                self._stop_event.wait(5)
                continue
            try:
                self.poll_once(token)
                backoff = 2
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Telegram poll error (retrying in %ds): %s", backoff, exc)
                self._stop_event.wait(backoff)
                backoff = min(backoff * 2, 15)

    def start_background(self, get_credentials: Callable[[], tuple[str, str]]) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            args=(get_credentials,),
            name="minner-telegram-poller",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
