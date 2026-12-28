"""Main host watchdog daemon loop."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import replace
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import signal
import sys
import time

from minner.benchmarks import BenchmarkStore
from minner.cli import cmd_set_oc_offset, cmd_switch, write_miner_env
from minner.config import AppConfig, build_miner_command, load_config, validate_live_config
from minner.controller import HostController, create_controller
from minner.earnings import (
    fetch_top_profitable_coins,
    parse_hashrate_to_hs,
    profile_to_kryptex_ticker,
    reference_hashrates_for_gpu,
)
from minner.gpu_tiers import resolve_effective_tuning, resolve_target_mem_clock_mhz
from minner.notifier import TelegramNotifier
from minner.nvml_oc import resolve_target_oc_offsets
from minner.platform_paths import default_paths_for_platform
from minner.policy import Action, MinerMode, WatchdogState, evaluate_policy
from minner.profit_switcher import evaluate_profit_switch
from minner.telegram_bot import (
    TelegramBotHandler,
    TelegramCommandPoller,
    alert_inline_markup,
    format_alert_html,
    format_telegram_status_html,
)
from minner.telemetry import (
    GpuHardwareInfo,
    TelemetryError,
    is_nonzero_hashrate,
    read_gpu_hardware_info,
    read_gpu_metrics,
    read_nvme_temps,
    read_recent_hashrate,
    read_system_uptime_seconds,
)


LOGGER = logging.getLogger("minner.watchdog")


class WatchdogRunner:
    """Polls hardware telemetry, evaluates policy, controls miner service, and alerts."""

    def __init__(
        self,
        cfg: AppConfig,
        controller: HostController,
        notifier: TelegramNotifier,
        config_path: Path | None = None,
        secrets_path: Path | None = None,
        miner_env_path: Path | None = None,
        uptime_reader: Callable[[], float | None] | None = None,
    ) -> None:
        self.cfg = cfg
        self.controller = controller
        self.notifier = notifier
        self._config_path = config_path
        self._secrets_path = secrets_path
        self._miner_env_path = miner_env_path
        self._custom_uptime_reader = uptime_reader
        self._running = True
        self._gpu_hw: GpuHardwareInfo | None = None
        self._missing_hashrate_since: float | None = None
        self._zero_hashrate_restart_timestamps: list[float] = []
        self._mining_started_at: float | None = None
        self._mining_tuning_key: tuple[str, int, str, int, int] | None = None
        self._last_benchmark_at: float | None = None
        self._last_profit_check_at: float | None = None
        self._benchmarks = BenchmarkStore(controller.state_file.parent / "benchmarks.json")
        self._last_summary_at: float | None = None
        self._bot_poller: TelegramCommandPoller | None = None

    def _reload_config_if_possible(self) -> None:
        if self._config_path and self._secrets_path:
            try:
                self.cfg = load_config(self._config_path, self._secrets_path)
                self.notifier.reconfigure(
                    bot_token=self.cfg.secrets.telegram_bot_token,
                    chat_id=self.cfg.secrets.telegram_chat_id,
                    cooldown_seconds=self.cfg.alerts.cooldown_seconds,
                )
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Config reload skipped due to error: %s", exc)

    def step(
        self,
        now_ts: float | None = None,
        uptime_seconds: float | None = None,
    ) -> WatchdogState:
        now = time.time() if now_ts is None else now_ts
        if uptime_seconds is not None:
            uptime = uptime_seconds
        elif self._custom_uptime_reader is not None:
            uptime = self._custom_uptime_reader()
        elif now_ts is None:
            uptime = read_system_uptime_seconds()
        else:
            uptime = None
        if self._gpu_hw is None:
            self._gpu_hw = read_gpu_hardware_info()

        with self.controller.state_lock():
            self._reload_config_if_possible()
            state = self.controller.load_state()
            miner_pids = self.controller.get_miner_cgroup_pids()
            gpu = None
            nvme = None
            try:
                gpu = read_gpu_metrics(miner_pids=miner_pids)
                nvme = read_nvme_temps(enabled=self.cfg.thermal.nvme_monitoring)
            except TelemetryError as exc:
                LOGGER.warning("Telemetry read failed: %s", exc)

            new_state, action, alert = evaluate_policy(
                state,
                self.cfg,
                gpu,
                nvme,
                now,
                uptime_seconds=uptime,
                hw=self._gpu_hw,
            )
            leaving_mining = state.mode == MinerMode.MINING and new_state.mode != MinerMode.MINING

            if new_state.mode == MinerMode.MINING:
                errors = validate_live_config(self.cfg)
                if errors:
                    reason = "Live config invalid: " + "; ".join(errors)
                    LOGGER.warning(reason)
                    new_state = replace(
                        new_state,
                        mode=MinerMode.PAUSED_MANUAL,
                        cooldown_since=None,
                        vram_clear_since=None,
                        soft_hot_since=None,
                        soft_cool_since=None,
                        last_reason=reason,
                        updated_at=now,
                    )
                    self._missing_hashrate_since = None
                    self._mining_started_at = None
                    self._mining_tuning_key = None
                    self.controller.stop_miner()
                    self.controller.reset_gpu_clocks(self.cfg.gpu.default_power_limit_w)
                elif action == Action.START or not self.controller.is_miner_running():
                    if self._miner_env_path is not None:
                        write_miner_env(self.cfg, self._miner_env_path)
                    eff_clk, eff_pl, _ = resolve_effective_tuning(
                        self.cfg, new_state.thermal_step_offset, self._gpu_hw
                    )
                    mem_lock = resolve_target_mem_clock_mhz(self.cfg)
                    eff_mem_mode = "low" if mem_lock is not None else "default"
                    core_off, mem_off = resolve_target_oc_offsets(
                        self.cfg,
                        thermal_step_offset=new_state.thermal_step_offset,
                        lock_mem_clock_mhz=mem_lock,
                    )
                    self.controller.apply_mining_tuning(
                        power_limit_w=eff_pl,
                        min_clock_mhz=self.cfg.gpu.min_core_clock_mhz,
                        lock_clock_mhz=eff_clk,
                        lock_mem_clock_mhz=mem_lock,
                        core_offset_mhz=core_off,
                        mem_offset_mhz=mem_off,
                    )
                    binary_path, miner_args = build_miner_command(self.cfg)
                    started = self.controller.start_miner(
                        binary_path=binary_path,
                        args=miner_args,
                    )
                    if not started:
                        self.controller.reset_gpu_clocks(self.cfg.gpu.default_power_limit_w)
                        self.notifier.send(
                            "start_failed",
                            f"❌ <b>minner — Khởi động miner thất bại</b>\n\n"
                            f"• Dịch vụ: <code>{self.cfg.miner_service}</code>\n"
                            f"• Đã tự động trả xung GPU về mặc định <code>{self.cfg.gpu.default_power_limit_w}W</code>.",
                            now_ts=now,
                        )
                    if self._missing_hashrate_since is None:
                        self._missing_hashrate_since = now
                    self._mining_started_at = now
                    self._mining_tuning_key = (
                        self.cfg.active_profile, eff_clk, eff_mem_mode, core_off, mem_off
                    )
                elif action == Action.RETUNE:
                    eff_clk, eff_pl, _ = resolve_effective_tuning(
                        self.cfg, new_state.thermal_step_offset, self._gpu_hw
                    )
                    mem_lock = resolve_target_mem_clock_mhz(self.cfg)
                    eff_mem_mode = "low" if mem_lock is not None else "default"
                    core_off, mem_off = resolve_target_oc_offsets(
                        self.cfg,
                        thermal_step_offset=new_state.thermal_step_offset,
                        lock_mem_clock_mhz=mem_lock,
                    )
                    self.controller.apply_mining_tuning(
                        power_limit_w=eff_pl,
                        min_clock_mhz=self.cfg.gpu.min_core_clock_mhz,
                        lock_clock_mhz=eff_clk,
                        lock_mem_clock_mhz=mem_lock,
                        core_offset_mhz=core_off,
                        mem_offset_mhz=mem_off,
                    )
                    # Reset warmup so pre-retune metrics never poison the new clock's EMA benchmark
                    self._mining_started_at = now
                    self._mining_tuning_key = (
                        self.cfg.active_profile, eff_clk, eff_mem_mode, core_off, mem_off
                    )
                else:
                    eff_clk, _, _ = resolve_effective_tuning(
                        self.cfg, new_state.thermal_step_offset, self._gpu_hw
                    )
                    mem_lock = resolve_target_mem_clock_mhz(self.cfg)
                    eff_mem_mode = "low" if mem_lock is not None else "default"
                    core_off, mem_off = resolve_target_oc_offsets(
                        self.cfg,
                        thermal_step_offset=new_state.thermal_step_offset,
                        lock_mem_clock_mhz=mem_lock,
                    )
                    cur_key = (self.cfg.active_profile, eff_clk, eff_mem_mode, core_off, mem_off)
                    if self._mining_started_at is None or self._mining_tuning_key != cur_key:
                        self._mining_started_at = now
                        self._mining_tuning_key = cur_key
            else:
                self._missing_hashrate_since = None
                self._mining_started_at = None
                self._mining_tuning_key = None
                if action == Action.STOP or leaving_mining or self.controller.is_miner_running():
                    self.controller.stop_miner()
                    self.controller.reset_gpu_clocks(self.cfg.gpu.default_power_limit_w)

            self.controller.save_state(new_state)

        # Auto-disable OC in config if thermal circuit breaker just locked
        if (
            new_state.mode == MinerMode.LOCKED_THERMAL
            and self.cfg.gpu.oc_offset_enabled
            and self._config_path is not None
            and self._secrets_path is not None
        ):
            cmd_set_oc_offset(
                self._config_path,
                self._secrets_path,
                self.controller,
                enabled=False,
                now_ts=now,
            )
            self._reload_config_if_possible()

        if alert is not None:
            LOGGER.warning("Alert [%s]: %s", alert.severity, alert.message)
            self.notifier.send(
                alert.event_key,
                format_alert_html(alert),
                now_ts=now,
                reply_markup=alert_inline_markup(alert.event_key),
            )

        if new_state.mode == MinerMode.MINING:
            live_hr = self._check_zero_hashrate(now)
            if action not in (Action.START, Action.RETUNE):
                self._maybe_record_benchmark(now, new_state, gpu, live_hr)
            self._check_auto_profit_switch(now, new_state, gpu, live_hr)

        self._check_periodic_summary(now)
        return new_state

    def _check_auto_profit_switch(
        self,
        now: float,
        state: WatchdogState,
        gpu: object,
        live_hr: str | None,
    ) -> None:
        pcfg = self.cfg.profitability
        if not pcfg.auto_switch_enabled or state.mode != MinerMode.MINING:
            return
        if state.thermal_step_offset < 0:
            return
        if not (self._config_path and self._secrets_path and self._miner_env_path):
            return
        if (
            self._last_profit_check_at is not None
            and (now - self._last_profit_check_at) < pcfg.check_interval_seconds
        ):
            return
        self._last_profit_check_at = now

        evaluated_profile = self.cfg.active_profile
        live_power_w = float(getattr(gpu, "power_w", 0.0) or 0.0) if gpu is not None else None
        try:
            report = fetch_top_profitable_coins(
                cfg=self.cfg,
                hw=self._gpu_hw,
                live_hashrate_str=live_hr,
                limit=max(5, len(self.cfg.profiles)),
                benchmarks=self._benchmarks.load(),
                live_power_w=live_power_w,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Auto-profit-switch check failed: %s", exc)
            return

        decision = evaluate_profit_switch(
            active_profile=evaluated_profile,
            report=report,
            cfg=self.cfg,
            last_switch_at=state.last_profit_switch_at,
            pending_profile=state.pending_switch_profile,
            pending_hits=state.pending_switch_hits,
            now_ts=now,
        )

        if decision.should_switch and decision.target_profile:
            sink: list[str] = []
            rc = cmd_switch(
                self._config_path,
                self._secrets_path,
                self._miner_env_path,
                self.controller,
                decision.target_profile,
                now_ts=now,
                sink=sink,
                expected_mode=MinerMode.MINING,
                expected_active_profile=evaluated_profile,
                require_auto_switch_enabled=True,
                reason_override=f"Auto-profit-switched: {decision.reason}",
            )
            if rc == 0:
                self._reload_config_if_possible()
                eff_clk, _, _ = resolve_effective_tuning(self.cfg, 0, self._gpu_hw)
                mem_lock = resolve_target_mem_clock_mhz(self.cfg)
                eff_mem_mode = "low" if mem_lock is not None else "default"
                core_off, mem_off = resolve_target_oc_offsets(
                    self.cfg, thermal_step_offset=0, lock_mem_clock_mhz=mem_lock
                )
                self._mining_started_at = now
                self._mining_tuning_key = (
                    decision.target_profile, eff_clk, eff_mem_mode, core_off, mem_off
                )
                self._missing_hashrate_since = now
                self.notifier.send(
                    "auto_profit_switch",
                    f"🤖 <b>minner — Tự động đổi Coin lời hơn</b>\n\n"
                    f"• Profile mới: <code>{decision.target_profile}</code>\n"
                    f"• Lý do: {decision.reason}",
                    now_ts=now,
                )
            return

        if (
            decision.pending_profile != state.pending_switch_profile
            or decision.pending_hits != state.pending_switch_hits
        ):
            with self.controller.state_lock():
                cur = self.controller.load_state()
                fresh_cfg = load_config(self._config_path, self._secrets_path)
                if (
                    cur.mode == MinerMode.MINING
                    and fresh_cfg.active_profile == evaluated_profile
                    and fresh_cfg.profitability.auto_switch_enabled
                ):
                    self.controller.save_state(
                        replace(
                            cur,
                            pending_switch_profile=decision.pending_profile,
                            pending_switch_hits=decision.pending_hits,
                            updated_at=now,
                        )
                    )

    def _maybe_record_benchmark(
        self,
        now: float,
        state: WatchdogState,
        gpu: object,
        live_hr: str | None,
    ) -> None:
        if gpu is None or self._mining_started_at is None:
            return
        if (now - self._mining_started_at) < 120.0:
            return
        if self._last_benchmark_at is not None and (now - self._last_benchmark_at) < 60.0:
            return
        power_w = float(getattr(gpu, "power_w", 0.0) or 0.0)
        hr_hs = parse_hashrate_to_hs(live_hr)
        if hr_hs is None or hr_hs <= 0.0 or power_w <= 15.0:
            return
        prof = self.cfg.profiles.get(self.cfg.active_profile)
        if prof is None:
            return
        ticker = profile_to_kryptex_ticker(prof)
        if ticker is not None:
            ref_hr = reference_hashrates_for_gpu(self._gpu_hw).get(ticker, 0.0)
            if ref_hr > 0 and not (0.1 <= (hr_hs / ref_hr) <= 10.0):
                return
        eff_clk, _, _ = resolve_effective_tuning(self.cfg, state.thermal_step_offset, self._gpu_hw)
        eff_mem_mode = "low" if resolve_target_mem_clock_mhz(self.cfg, prof) is not None else "default"
        try:
            self._benchmarks.record_sample(
                profile_name=prof.name,
                lock_clock_mhz=eff_clk,
                mem_clock_mode=eff_mem_mode,
                hashrate_hs=hr_hs,
                power_w=power_w,
                now_ts=now,
            )
            self._last_benchmark_at = now
        except OSError as exc:
            LOGGER.debug("Failed saving EMA benchmark: %s", exc)

    def _check_periodic_summary(self, now: float) -> None:
        interval = self.cfg.alerts.summary_interval_seconds
        if interval <= 0 or not self.notifier.enabled:
            return
        if self._last_summary_at is None:
            self._last_summary_at = now
            return
        if (now - self._last_summary_at) >= interval:
            report = format_telegram_status_html(
                self.cfg,
                self.controller,
                header_prefix="Báo cáo định kỳ",
            )
            if self.notifier.send(
                "periodic_summary",
                report,
                now_ts=now,
                reply_markup=alert_inline_markup("periodic_summary"),
            ):
                self._last_summary_at = now

    def _check_zero_hashrate(self, now: float) -> str | None:
        invocation_id = self.controller.get_miner_invocation_id()
        hr = read_recent_hashrate(
            self.cfg.miner_service,
            invocation_id=invocation_id,
            log_file=self.controller.log_file,
        )
        if is_nonzero_hashrate(hr):
            self._missing_hashrate_since = None
            return hr
        if self._missing_hashrate_since is None:
            self._missing_hashrate_since = now
            return hr
        if (now - self._missing_hashrate_since) < self.cfg.alerts.zero_hashrate_alert_seconds:
            return hr

        # Prune restarts older than 1 hour
        self._zero_hashrate_restart_timestamps = [
            ts for ts in self._zero_hashrate_restart_timestamps if (now - ts) <= 3600.0
        ]
        max_restarts = self.cfg.alerts.zero_hashrate_max_restarts_per_hour
        if self.cfg.alerts.zero_hashrate_auto_restart and max_restarts > 0:
            if len(self._zero_hashrate_restart_timestamps) < max_restarts:
                restarted = False
                with self.controller.state_lock():
                    cur_state = self.controller.load_state()
                    if cur_state.mode != MinerMode.MINING:
                        return hr
                    if self._miner_env_path is not None:
                        write_miner_env(self.cfg, self._miner_env_path)
                    self.controller.stop_miner()
                    eff_clk, eff_pl, _ = resolve_effective_tuning(
                        self.cfg, cur_state.thermal_step_offset, self._gpu_hw
                    )
                    mem_lock = resolve_target_mem_clock_mhz(self.cfg)
                    core_off, mem_off = resolve_target_oc_offsets(
                        self.cfg,
                        thermal_step_offset=cur_state.thermal_step_offset,
                        lock_mem_clock_mhz=mem_lock,
                    )
                    self.controller.apply_mining_tuning(
                        power_limit_w=eff_pl,
                        min_clock_mhz=self.cfg.gpu.min_core_clock_mhz,
                        lock_clock_mhz=eff_clk,
                        lock_mem_clock_mhz=mem_lock,
                        core_offset_mhz=core_off,
                        mem_offset_mhz=mem_off,
                    )
                    binary_path, miner_args = build_miner_command(self.cfg)
                    restarted = self.controller.start_miner(
                        binary_path=binary_path,
                        args=miner_args,
                    )
                    if not restarted:
                        self.controller.reset_gpu_clocks(self.cfg.gpu.default_power_limit_w)
                self._zero_hashrate_restart_timestamps.append(now)
                self._missing_hashrate_since = now
                if restarted:
                    self._mining_started_at = now
                count = len(self._zero_hashrate_restart_timestamps)
                status_line = (
                    f"• Hành động: Đã tự động khởi động lại miner (<code>{count}/{max_restarts}</code> lần/giờ)."
                    if restarted
                    else f"• Hành động: Tự động khởi động lại thất bại (<code>{count}/{max_restarts}</code> lần/giờ); đã trả xung GPU mặc định."
                )
                self.notifier.send(
                    "zero_hashrate",
                    f"⚠️ <b>minner — Cảnh báo mất Hashrate</b>\n\n"
                    f"• Không ghi nhận hashrate hợp lệ trong <code>{self.cfg.alerts.zero_hashrate_alert_seconds}s</code>\n"
                    f"• Giá trị gần nhất: <code>{hr or 'không có'}</code>\n"
                    f"{status_line}\n"
                    f"• Gửi /status để kiểm tra chi tiết.",
                    now_ts=now,
                )
                return hr

            self.notifier.send(
                "zero_hashrate",
                f"🚨 <b>minner — Mất Hashrate (hết hạn mức tự khởi động lại)</b>\n\n"
                f"• Không ghi nhận hashrate hợp lệ trong <code>{self.cfg.alerts.zero_hashrate_alert_seconds}s</code>\n"
                f"• Giá trị gần nhất: <code>{hr or 'không có'}</code>\n"
                f"• Đã dùng hết <code>{len(self._zero_hashrate_restart_timestamps)}/{max_restarts}</code> lượt tự khởi động lại trong 1 giờ.\n"
                f"• Gửi /status hoặc kiểm tra kết nối mạng/pool.",
                now_ts=now,
            )
            return hr

        self.notifier.send(
            "zero_hashrate",
            f"⚠️ <b>minner — Cảnh báo mất Hashrate</b>\n\n"
            f"• Không ghi nhận hashrate hợp lệ trong <code>{self.cfg.alerts.zero_hashrate_alert_seconds}s</code>\n"
            f"• Giá trị gần nhất: <code>{hr or 'không có'}</code>\n"
            f"• Gửi /status để kiểm tra chi tiết.",
            now_ts=now,
        )
        return hr

    def shutdown(self, reason: str = "shutdown") -> None:
        LOGGER.info("Watchdog shutting down (%s): stopping miner & resetting GPU clocks", reason)
        self._running = False
        if self._bot_poller is not None:
            self._bot_poller.stop()
        with self.controller.state_lock():
            self.controller.stop_miner()
            self.controller.reset_gpu_clocks(self.cfg.gpu.default_power_limit_w)

    def run_forever(self) -> None:
        shutdown_reason = "stopped"

        def _handle_signal(signum: int, _frame: object) -> None:
            nonlocal shutdown_reason
            shutdown_reason = f"signal {signum}"
            self._running = False

        for sig_name in ("SIGTERM", "SIGINT", "SIGBREAK"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    signal.signal(sig, _handle_signal)
                except (OSError, ValueError):
                    pass

        if self._config_path and self._secrets_path and self._miner_env_path:
            handler = TelegramBotHandler(
                config_path=self._config_path,
                secrets_path=self._secrets_path,
                miner_env_path=self._miner_env_path,
                controller=self.controller,
            )
            self._bot_poller = TelegramCommandPoller(handler=handler)
            self._bot_poller.start_background(
                lambda: (
                    self.cfg.secrets.telegram_bot_token,
                    self.cfg.secrets.telegram_chat_id,
                )
            )

        LOGGER.info(
            "Watchdog started (profile=%s, poll=%ds)",
            self.cfg.active_profile,
            self.cfg.poll_interval_seconds,
        )
        try:
            while self._running:
                try:
                    self.step()
                except Exception as exc:  # noqa: BLE001
                    LOGGER.exception("Unexpected error in watchdog step: %s", exc)
                for _ in range(self.cfg.poll_interval_seconds):
                    if not self._running:
                        break
                    time.sleep(1)
        finally:
            self.shutdown(reason=shutdown_reason)


def main(argv: list[str] | None = None) -> int:
    defaults = default_paths_for_platform()
    parser = argparse.ArgumentParser(description="minner GPU watchdog daemon (Linux + Windows)")
    parser.add_argument("--config", type=Path, default=defaults.config_file)
    parser.add_argument("--secrets", type=Path, default=defaults.secrets_file)
    parser.add_argument("--miner-env", type=Path, default=defaults.miner_env_file)
    parser.add_argument("--log-file", type=Path, default=None, help="Optional rotating log file path")
    parser.add_argument("--once", action="store_true", help="Run a single evaluation cycle and exit")
    args = parser.parse_args(argv)

    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if args.log_file is not None:
        args.log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            RotatingFileHandler(
                args.log_file,
                maxBytes=5 * 1024 * 1024,
                backupCount=2,
                encoding="utf-8",
            )
        )
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )

    cfg = load_config(args.config, args.secrets)
    controller = create_controller(cfg)
    notifier = TelegramNotifier(
        bot_token=cfg.secrets.telegram_bot_token,
        chat_id=cfg.secrets.telegram_chat_id,
        cooldown_seconds=cfg.alerts.cooldown_seconds,
    )
    runner = WatchdogRunner(
        cfg=cfg,
        controller=controller,
        notifier=notifier,
        config_path=args.config,
        secrets_path=args.secrets,
        miner_env_path=args.miner_env,
    )
    if args.once:
        runner.step()
    else:
        runner.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
