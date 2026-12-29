from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from minner.config import load_config
from minner.controller import HostController
from minner.notifier import TelegramNotifier
from minner.policy import MinerMode, WatchdogState
from minner.telegram_bot import BotReply, TelegramBotHandler, TelegramCommandPoller
from minner.telemetry import GpuMetrics, NvmeTemps
from minner.watchdog import WatchdogRunner


REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_CONFIG = REPO_ROOT / "config" / "config.example.toml"


class FakeRunner:
    def __init__(self, active: bool = False) -> None:
        self.active = active
        self.commands: list[list[str]] = []

    def __call__(self, cmd: list[str], timeout: int = 10) -> tuple[int, str, str]:
        self.commands.append(cmd)
        if cmd[:3] == ["systemctl", "is-active", "--quiet"]:
            return (0 if self.active else 3, "", "")
        if cmd[:2] == ["systemctl", "stop"]:
            self.active = False
        elif cmd[:2] == ["systemctl", "start"]:
            self.active = True
        return (0, "", "")


class TestTelegramBot(unittest.TestCase):
    def _make_env(self, tmp: str, active: bool = False):
        cfg_path = Path(tmp) / "config.toml"
        cfg_path.write_text(EXAMPLE_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
        secrets_path = Path(tmp) / "secrets.env"
        secrets_path.write_text(
            "MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=apt3233-rtx5060ti\n"
            "TELEGRAM_BOT_TOKEN=123:TEST\nTELEGRAM_CHAT_ID=777888\n",
            encoding="utf-8",
        )
        miner_env_path = Path(tmp) / "miner.env"
        state_path = Path(tmp) / "state.json"
        fake = FakeRunner(active=active)
        ctrl = HostController("gpu-miner.service", state_path, runner=fake)
        handler = TelegramBotHandler(
            config_path=cfg_path,
            secrets_path=secrets_path,
            miner_env_path=miner_env_path,
            controller=ctrl,
        )
        return cfg_path, secrets_path, miner_env_path, ctrl, fake, handler

    def test_rejects_unauthorized_chat_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, _, ctrl, fake, handler = self._make_env(tmp, active=True)
            ctrl.save_state(WatchdogState(mode=MinerMode.MINING))
            reply = handler.handle_message(chat_id="999999", text="/pause", now_ts=1000.0)
            self.assertIsNone(reply)
            self.assertEqual(ctrl.load_state().mode, MinerMode.MINING)
            self.assertEqual(fake.commands, [])

    def test_help_and_status_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, _, ctrl, _, handler = self._make_env(tmp, active=True)
            ctrl.save_state(WatchdogState(mode=MinerMode.MINING, last_reason="Mining ok"))

            help_reply = handler.handle_message(chat_id="777888", text="/help", now_ts=1000.0)
            self.assertIsNotNone(help_reply)
            assert help_reply is not None
            for cmd in ("/status", "/pause", "/resume", "/unlock", "/switch", "/clock"):
                self.assertIn(cmd, help_reply.text)

            safe_gpu = GpuMetrics(62.0, 100.5, 2400, 15000, 16311, 13200, 1800)
            safe_nvme = NvmeTemps(47.8, 77.8, "/sys/class/hwmon/hwmon1")
            ctrl.save_state(
                WatchdogState(mode=MinerMode.MINING, last_reason="Safe <ok> & running")
            )
            with (
                patch("minner.telegram_bot.read_gpu_metrics", return_value=safe_gpu),
                patch("minner.telegram_bot.read_nvme_temps", return_value=safe_nvme),
                patch("minner.telegram_bot.read_recent_hashrate", return_value="82.50 TH/s"),
            ):
                st_reply = handler.handle_message(chat_id="777888", text="/status", now_ts=1000.0)
            assert st_reply is not None
            self.assertIsInstance(st_reply, BotReply)
            self.assertNotIn("=== minner Status ===", st_reply.text)
            self.assertIn("<b>", st_reply.text)
            self.assertIn("ĐANG ĐÀO", st_reply.text)
            self.assertIn("82.50 TH/s", st_reply.text)
            self.assertIn("100.5 W", st_reply.text)
            self.assertIn("Safe &lt;ok&gt; &amp; running", st_reply.text)
            self.assertIsNotNone(st_reply.reply_markup)

    def test_pause_resume_unlock_via_telegram(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, miner_env_path, ctrl, fake, handler = self._make_env(tmp, active=True)
            ctrl.save_state(WatchdogState(mode=MinerMode.MINING))

            r_pause = handler.handle_message(chat_id="777888", text="/pause 2h", now_ts=1000.0)
            assert r_pause is not None
            self.assertIn("2h", r_pause.text)
            st = ctrl.load_state()
            self.assertEqual(st.mode, MinerMode.PAUSED_MANUAL)
            self.assertEqual(st.manual_pause_until, 8200.0)
            self.assertIn(["nvidia-smi", "-rgc"], fake.commands)

            r_bad = handler.handle_message(chat_id="777888", text="/pause xyz", now_ts=1010.0)
            assert r_bad is not None
            self.assertIn("ERROR", r_bad.text)

            r_res = handler.handle_message(chat_id="777888", text="/resume", now_ts=1020.0)
            assert r_res is not None
            self.assertIn("OK", r_res.text)
            self.assertEqual(ctrl.load_state().mode, MinerMode.STOPPED)
            self.assertTrue(miner_env_path.exists())

            # Locked refuses /resume, cleared by /unlock
            ctrl.save_state(WatchdogState(mode=MinerMode.LOCKED_THERMAL, thermal_trip_timestamps=[1.0, 2.0, 3.0]))
            r_locked = handler.handle_message(chat_id="777888", text="/resume", now_ts=1030.0)
            assert r_locked is not None
            self.assertIn("LOCKED_THERMAL", r_locked.text)

            r_unlock = handler.handle_message(chat_id="777888", text="/unlock", now_ts=1040.0)
            assert r_unlock is not None
            self.assertIn("OK", r_unlock.text)
            self.assertEqual(ctrl.load_state().mode, MinerMode.STOPPED)
            self.assertEqual(ctrl.load_state().thermal_trip_timestamps, [])

    def test_switch_and_clock_commands_via_telegram(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path, secrets_path, _, ctrl, fake, handler = self._make_env(tmp, active=True)
            ctrl.save_state(WatchdogState(mode=MinerMode.MINING))

            # Bare /switch lists profiles as clickable inline buttons
            r_list = handler.handle_message(chat_id="777888", text="/switch", now_ts=1000.0)
            assert r_list is not None
            kb = (r_list.reply_markup or {}).get("inline_keyboard", [])
            cb_values = {btn["callback_data"] for row in kb for btn in row}
            self.assertIn("sw:kryptex_prl_sg", cb_values)
            self.assertIn("sw:kryptex_qtc_sg", cb_values)
            self.assertIn("menu:home", cb_values)

            # Valid /switch updates active_profile
            r_sw = handler.handle_message(chat_id="777888", text="/switch kryptex_prl_sg", now_ts=1010.0)
            assert r_sw is not None
            self.assertIn("kryptex_prl_sg", r_sw.text)
            self.assertEqual(load_config(cfg_path, secrets_path).active_profile, "kryptex_prl_sg")

            # Valid /clock updates lock_core_clock_mhz with 0600 perms and reapplies tuning live
            r_clk = handler.handle_message(chat_id="777888", text="/clock 2400", now_ts=1020.0)
            assert r_clk is not None
            self.assertIn("2400", r_clk.text)
            self.assertEqual(load_config(cfg_path, secrets_path).gpu.lock_core_clock_mhz, 2400)
            self.assertEqual(stat.S_IMODE(cfg_path.stat().st_mode), 0o600)
            self.assertIn(["nvidia-smi", "-lgc", "300,2400"], fake.commands)

            # Out-of-range /clock rejected
            r_bad_clk = handler.handle_message(chat_id="777888", text="/clock 9999", now_ts=1030.0)
            assert r_bad_clk is not None
            self.assertIn("ERROR", r_bad_clk.text)
            self.assertEqual(load_config(cfg_path, secrets_path).gpu.lock_core_clock_mhz, 2400)

    def test_clickable_menus_reply_keyboard_and_callback_queries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path, secrets_path, _, ctrl, fake, handler = self._make_env(tmp, active=True)
            ctrl.save_state(WatchdogState(mode=MinerMode.MINING))

            safe_gpu = GpuMetrics(62.0, 100.5, 2400, 15000, 16311, 13200, 1800)
            safe_nvme = NvmeTemps(47.8, 77.8, "/sys/class/hwmon/hwmon1")

            with (
                patch("minner.telegram_bot.read_gpu_metrics", return_value=safe_gpu),
                patch("minner.telegram_bot.read_nvme_temps", return_value=safe_nvme),
                patch("minner.telegram_bot.read_recent_hashrate", return_value="82.50 TH/s"),
            ):
                # 1. Persistent Reply Keyboard text buttons work with zero typing
                r_home = handler.handle_message(chat_id="777888", text="🎛️ Bảng điều khiển", now_ts=1000.0)
                assert r_home is not None
                self.assertIn("inline_keyboard", r_home.reply_markup or {})

                r_coins = handler.handle_message(chat_id="777888", text="🪙 Đổi Coin / Pool", now_ts=1001.0)
                assert r_coins is not None
                self.assertIn("inline_keyboard", r_coins.reply_markup or {})

                # 2. Unauthorized callback rejected
                unauth = handler.handle_callback(chat_id="999999", data="clk:2400", now_ts=1002.0)
                self.assertIsNone(unauth)

                # 3. Clickable sub-menu callbacks work end-to-end (including adaptive thermal limits!)
                cb_clk = handler.handle_callback(chat_id="777888", data="clk:2700", now_ts=1003.0)
                assert cb_clk is not None
                cfg_high = load_config(cfg_path, secrets_path)
                self.assertEqual(cfg_high.gpu.lock_core_clock_mhz, 2700)
                self.assertEqual(cfg_high.gpu.power_limit_w, 160)
                self.assertEqual(cfg_high.thermal.gpu_stop_c, 78.0)
                self.assertEqual(cfg_high.thermal.gpu_resume_c, 66.0)
                self.assertEqual(cfg_high.thermal.nvme_sensor1_stop_c, 92.0)
                self.assertEqual(cfg_high.thermal.nvme_sensor1_resume_c, 86.0)
                self.assertIn(["nvidia-smi", "-pl", "160"], fake.commands)
                self.assertIn(["nvidia-smi", "-lgc", "300,2700"], fake.commands)
                self.assertIn("2700", cb_clk.toast)
                self.assertIn("Cao", cb_clk.text)
                self.assertIn("78°C", cb_clk.text)

                # Status & Home cards display active tier flag/badge
                st_high = handler.handle_callback(chat_id="777888", data="act:status", now_ts=1003.5)
                assert st_high is not None
                self.assertIn("Mức chạy:", st_high.text)
                self.assertIn("🚀", st_high.text)
                self.assertIn("Cao", st_high.text)

                home_high = handler.handle_callback(chat_id="777888", data="menu:home", now_ts=1003.6)
                assert home_high is not None
                self.assertIn("Mức tải:", home_high.text)
                self.assertIn("🚀", home_high.text)

                # Stepping back down to 2000 restores conservative 150W & 70C stop
                cb_low = handler.handle_callback(chat_id="777888", data="clk:2000", now_ts=1003.8)
                assert cb_low is not None
                cfg_low = load_config(cfg_path, secrets_path)
                self.assertEqual(cfg_low.gpu.power_limit_w, 150)
                self.assertEqual(cfg_low.thermal.gpu_stop_c, 70.0)
                self.assertEqual(cfg_low.thermal.gpu_resume_c, 58.0)
                self.assertEqual(cfg_low.thermal.nvme_sensor1_stop_c, 90.0)
                self.assertEqual(cfg_low.thermal.nvme_sensor1_resume_c, 84.0)

                cb_sw = handler.handle_callback(chat_id="777888", data="sw:kryptex_qtc_sg", now_ts=1004.0)
                assert cb_sw is not None
                self.assertEqual(load_config(cfg_path, secrets_path).active_profile, "kryptex_qtc_sg")

                cb_pause = handler.handle_callback(chat_id="777888", data="pause:2h", now_ts=1005.0)
                assert cb_pause is not None
                self.assertEqual(ctrl.load_state().mode, MinerMode.PAUSED_MANUAL)
                self.assertEqual(ctrl.load_state().manual_pause_until, 8205.0)

                cb_safety = handler.handle_callback(chat_id="777888", data="menu:safety", now_ts=1006.0)
                assert cb_safety is not None
                self.assertIn("70°C", cb_safety.text)
                self.assertIn("90°C", cb_safety.text)

                # 4. Earnings menu via Reply button and Inline callback
                from minner.earnings import CoinEarnings, EarningsSummary

                fake_earn = EarningsSummary(
                    active_ticker="prl",
                    active_price_usd=1.435,
                    btc_price_usd=45568.0,
                    usd_to_vnd=25500.0,
                    live_hashrate_str="86.24 TH/s",
                    est_daily_coins=0.69,
                    est_daily_usd=0.99,
                    est_monthly_usd=29.70,
                    total_unpaid_usd=0.42,
                    total_paid_usd=3.15,
                    total_week_usd=3.57,
                    total_month_usd=3.57,
                    coins=[
                        CoinEarnings("prl", 0.292, 2.19, 2.482, 2.482, 1.435),
                    ],
                )
                with patch("minner.telegram_bot.fetch_kryptex_earnings", return_value=fake_earn):
                    r_earn = handler.handle_message(chat_id="777888", text="💰 Thu nhập", now_ts=1007.0)
                    assert r_earn is not None
                    self.assertIn("THỐNG KÊ THU NHẬP", r_earn.text)
                    self.assertIn("$0.42", r_earn.text)
                    self.assertIn("$29.70", r_earn.text)
                    self.assertIn("inline_keyboard", r_earn.reply_markup or {})

                    cb_earn = handler.handle_callback(chat_id="777888", data="menu:earnings", now_ts=1008.0)
                    assert cb_earn is not None
                    self.assertIn("$3.15", cb_earn.text)

                # 5. Top 5 most profitable coins menu + 1-click switch via topsw: callback
                from minner.earnings import CoinProfitability, TopCoinsReport

                fake_top = TopCoinsReport(
                    gpu_name="RTX 5060 Ti",
                    usd_to_vnd=25500.0,
                    coins=[
                        CoinProfitability(
                            rank=1,
                            profile_name="kryptex_prl_sg",
                            ticker="prl",
                            coin_name="Pearl (PRL)",
                            miner="krig",
                            algorithm="pearl",
                            price_usd=1.44,
                            est_hashrate_str="94.0 TH/s",
                            is_live_hashrate=True,
                            est_daily_coins=0.77,
                            est_daily_usd=1.11,
                            est_monthly_usd=33.30,
                            is_active=False,
                        ),
                        CoinProfitability(
                            rank=2,
                            profile_name="kryptex_qtc_sg",
                            ticker="qtc",
                            coin_name="Quantus (QTC)",
                            miner="krig",
                            algorithm="quantus",
                            price_usd=20.6,
                            est_hashrate_str="360 MH/s",
                            is_live_hashrate=False,
                            est_daily_coins=0.031,
                            est_daily_usd=0.63,
                            est_monthly_usd=18.90,
                            is_active=True,
                        ),
                        CoinProfitability(
                            rank=3,
                            profile_name="kryptex_xel_sg",
                            ticker="xel",
                            coin_name="Xelis (XEL)",
                            miner="rigel",
                            algorithm="xelishashv3",
                            price_usd=0.11,
                            est_hashrate_str="8.30 kH/s",
                            is_live_hashrate=False,
                            est_daily_coins=2.54,
                            est_daily_usd=0.28,
                            est_monthly_usd=8.40,
                            is_active=False,
                        ),
                    ],
                )
                with patch("minner.telegram_bot.fetch_top_profitable_coins", return_value=fake_top):
                    r_top = handler.handle_message(chat_id="777888", text="🏆 Top 5 Coin", now_ts=1009.0)
                    assert r_top is not None
                    self.assertIn("TOP 5 COIN", r_top.text)
                    self.assertIn("$1.11", r_top.text)
                    self.assertIn("Pearl (PRL)", r_top.text)
                    kb_top = (r_top.reply_markup or {}).get("inline_keyboard", [])
                    cb_top_vals = {btn["callback_data"] for row in kb_top for btn in row}
                    self.assertIn("topsw:kryptex_prl_sg", cb_top_vals)
                    self.assertIn("topsw:kryptex_xel_sg", cb_top_vals)
                    self.assertIn("menu:top", cb_top_vals)

                    # Clicking 1-click switch inside Top 5 updates config.toml to kryptex_xel_sg
                    cb_top_sw = handler.handle_callback(
                        chat_id="777888", data="topsw:kryptex_xel_sg", now_ts=1010.0
                    )
                    assert cb_top_sw is not None
                    self.assertEqual(load_config(cfg_path, secrets_path).active_profile, "kryptex_xel_sg")
                    self.assertIn("kryptex_xel_sg", cb_top_sw.text)

    def test_poller_handles_callback_query_edits_message_and_registers_menu_button(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, _, ctrl, _, handler = self._make_env(tmp, active=True)
            ctrl.save_state(WatchdogState(mode=MinerMode.MINING))
            calls: list[tuple[str, dict]] = []

            updates = [
                {
                    "update_id": 200,
                    "callback_query": {
                        "id": "cbq_1",
                        "from": {"id": 777888},
                        "message": {"message_id": 55, "chat": {"id": 777888}},
                        "data": "menu:clock",
                    },
                }
            ]

            def fake_api(method: str, payload: dict):
                calls.append((method, payload))
                if method == "getUpdates":
                    return {"ok": True, "result": updates}
                return {"ok": True}

            poller = TelegramCommandPoller(handler=handler, started_at=1000.0, api_caller=fake_api)
            poller.poll_once(bot_token="123:TEST", now_ts=1005.0)

            methods = [m for m, _ in calls]
            self.assertIn("setMyCommands", methods)
            self.assertIn("setChatMenuButton", methods)
            self.assertIn("answerCallbackQuery", methods)
            self.assertIn("editMessageText", methods)
            get_upd_payload = next(p for m, p in calls if m == "getUpdates")
            self.assertIn("callback_query", get_upd_payload["allowed_updates"])
            edit_payload = next(p for m, p in calls if m == "editMessageText")
            self.assertEqual(edit_payload["message_id"], 55)
            self.assertEqual(edit_payload["parse_mode"], "HTML")
            self.assertIn("inline_keyboard", edit_payload["reply_markup"])

    def test_poller_skips_stale_messages_and_advances_offset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, _, _, _, handler = self._make_env(tmp)
            sent_replies: list[tuple[str, str]] = []

            updates = [
                {
                    "update_id": 100,
                    "message": {"date": 900, "chat": {"id": 777888}, "text": "/pause"},
                },
                {
                    "update_id": 101,
                    "message": {"date": 1005, "chat": {"id": 777888}, "text": "/help@my_bot"},
                },
            ]

            def fake_api(method: str, payload: dict):
                if method == "getUpdates":
                    return {"ok": True, "result": updates}
                if method == "sendMessage":
                    sent_replies.append(
                        (str(payload["chat_id"]), str(payload["text"]), str(payload.get("parse_mode", "")))
                    )
                    return {"ok": True}
                return {"ok": True}

            poller = TelegramCommandPoller(
                handler=handler,
                started_at=1000.0,
                api_caller=fake_api,
            )
            poller.poll_once(bot_token="123:TEST", now_ts=1006.0)
            self.assertEqual(poller.offset, 102)
            # Stale update 100 (/pause at t=900) was ignored; only /help replied with HTML parse_mode!
            self.assertEqual(len(sent_replies), 1)
            self.assertIn("/status", sent_replies[0][1])
            self.assertEqual(sent_replies[0][2], "HTML")

    def test_watchdog_periodic_summary_triggers_on_interval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path, secrets_path, miner_env_path, ctrl, _, _ = self._make_env(tmp, active=True)
            ctrl.save_state(WatchdogState(mode=MinerMode.MINING))
            sent: list[str] = []

            class SpyNotifier(TelegramNotifier):
                def send(self, event_key: str, text: str, now_ts: float | None = None, **_kwargs) -> bool:
                    sent.append(event_key)
                    return True

            runner = WatchdogRunner(
                cfg=load_config(cfg_path, secrets_path),
                controller=ctrl,
                notifier=SpyNotifier("123:TEST", "777888", 300),
                config_path=cfg_path,
                secrets_path=secrets_path,
                miner_env_path=miner_env_path,
            )
            safe_gpu = GpuMetrics(60.0, 100.0, 2400, 15000, 16311, 13200, 1800)
            safe_nvme = NvmeTemps(47.8, 77.8, "/sys/class/hwmon/hwmon1")

            with (
                patch("minner.watchdog.read_gpu_metrics", return_value=safe_gpu),
                patch("minner.watchdog.read_nvme_temps", return_value=safe_nvme),
                patch("minner.watchdog.read_recent_hashrate", return_value="82.0 TH/s"),
                patch("minner.telegram_bot.read_gpu_metrics", return_value=safe_gpu),
                patch("minner.telegram_bot.read_nvme_temps", return_value=safe_nvme),
                patch("minner.telegram_bot.read_recent_hashrate", return_value="82.0 TH/s"),
            ):
                runner.step(now_ts=1000.0)
                self.assertNotIn("periodic_summary", sent)
                runner.step(now_ts=1000.0 + 21600.0)
                self.assertIn("periodic_summary", sent)

    def test_telegram_top_shows_net_profit_autoswitch_toggle_and_status_shows_step_down_mem_lock(self) -> None:
        from minner.earnings import CoinProfitability, TopCoinsReport
        from minner.telemetry import GpuHardwareInfo

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path, secrets_path, miner_env_path, ctrl, _, handler = self._make_env(tmp, active=True)
            cfg_path.write_text(
                cfg_path.read_text(encoding="utf-8")
                .replace('active_profile = "kryptex_prl_sg"', 'active_profile = "kryptex_qtc_sg"')
                .replace("lock_core_clock_mhz = 2000", "lock_core_clock_mhz = 2700")
                .replace("electricity_cost_usd_per_kwh = 0.0", "electricity_cost_usd_per_kwh = 0.12"),
                encoding="utf-8",
            )
            ctrl.save_state(WatchdogState(mode=MinerMode.MINING, thermal_step_offset=-1))
            hw_5060 = GpuHardwareInfo("NVIDIA GeForce RTX 5060 Ti", 150, 180, 198, 3090, 16311)
            gpu = GpuMetrics(71.0, 105.0, 2550, 15000, 16311, 13500, 1500)
            nvme = NvmeTemps(47.0, 76.0, "/sys/class/hwmon/hwmon1")

            fake_top = TopCoinsReport(
                gpu_name="RTX 5060 Ti",
                usd_to_vnd=25500.0,
                electricity_cost_usd_per_kwh=0.12,
                coins=[
                    CoinProfitability(
                        rank=1,
                        profile_name="kryptex_prl_sg",
                        ticker="prl",
                        coin_name="Pearl (PRL)",
                        miner="krig",
                        algorithm="pearl",
                        price_usd=1.20,
                        est_hashrate_str="94.0 TH/s",
                        is_live_hashrate=True,
                        est_daily_coins=1.0,
                        est_daily_usd=1.20,
                        est_monthly_usd=36.0,
                        is_active=True,
                        est_power_w=100.0,
                        est_daily_power_cost_usd=0.288,
                        est_daily_net_usd=0.912,
                        est_monthly_net_usd=27.36,
                    ),
                ],
            )
            with (
                patch("minner.telegram_bot.read_gpu_hardware_info", return_value=hw_5060),
                patch("minner.telegram_bot.read_gpu_metrics", return_value=gpu),
                patch("minner.telegram_bot.read_nvme_temps", return_value=nvme),
                patch("minner.telegram_bot.read_recent_hashrate", return_value="94.0 TH/s"),
                patch("minner.telegram_bot.fetch_top_profitable_coins", return_value=fake_top),
            ):
                # 1. /status renders memory lock 810 MHz and stepped-down clock 2550 MHz
                r_status = handler.handle_message(chat_id="777888", text="/status", now_ts=1000.0)
                assert r_status is not None
                self.assertIn("810 MHz", r_status.text)
                self.assertIn("2550 MHz", r_status.text)

                # 2. /top shows net profit + power cost and Auto-Switch inline toggle button
                r_top = handler.handle_message(chat_id="777888", text="/top", now_ts=1001.0)
                assert r_top is not None
                self.assertIn("$0.91", r_top.text)
                self.assertIn("$0.29", r_top.text)
                cb_vals = {
                    btn["callback_data"]
                    for row in (r_top.reply_markup or {}).get("inline_keyboard", [])
                    for btn in row
                }
                self.assertIn("act:autosw_toggle", cb_vals)

                # 3. Clicking act:autosw_toggle flips auto_switch_enabled to True in config.toml
                r_tog = handler.handle_callback(chat_id="777888", data="act:autosw_toggle", now_ts=1002.0)
                assert r_tog is not None
                self.assertTrue(load_config(cfg_path, secrets_path).profitability.auto_switch_enabled)
                self.assertIn("BẬT", r_tog.text)

    def test_telegram_oc_card_pin_keypad_lockout_presets_and_passwordless_off(self) -> None:
        from minner.nvml_oc import NvmlClockOffsets
        from minner.telemetry import GpuHardwareInfo

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path, secrets_path, miner_env_path, _, _, _ = self._make_env(tmp, active=True)
            oc_calls: list[tuple[int, int]] = []
            ctrl = HostController(
                "gpu-miner.service",
                Path(tmp) / "state.json",
                runner=lambda cmd, t=10: (0, "", ""),
                nvml_applier=lambda c, m: (oc_calls.append((c, m)) or (True, "ok")),
            )
            ctrl.save_state(WatchdogState(mode=MinerMode.MINING))
            handler = TelegramBotHandler(cfg_path, secrets_path, miner_env_path, ctrl)

            hw_5060 = GpuHardwareInfo("NVIDIA GeForce RTX 5060 Ti", 150, 180, 198, 3090, 16311)
            gpu = GpuMetrics(71.0, 138.0, 2692, 15200, 16311, 13800, 1400)
            nvme = NvmeTemps(47.0, 76.0, "/sys/class/hwmon/hwmon1")
            live_oc = NvmlClockOffsets(0, 0, -1000, 1000, -2000, 6000)

            with (
                patch("minner.telegram_bot.read_gpu_hardware_info", return_value=hw_5060),
                patch("minner.telegram_bot.read_gpu_metrics", return_value=gpu),
                patch("minner.telegram_bot.read_nvme_temps", return_value=nvme),
                patch("minner.telegram_bot.read_recent_hashrate", return_value="91.0 TH/s"),
                patch("minner.telegram_bot.read_nvml_clock_offsets", return_value=live_oc),
                patch("minner.cli.read_gpu_hardware_info", return_value=hw_5060),
            ):
                # 0. When OC_FEATURE_ENABLED is False (default): button hidden and /oc on refused
                r_home_off = handler.handle_message(chat_id="777888", text="/menu", now_ts=999.0)
                assert r_home_off is not None
                home_off_cbs = {
                    btn["callback_data"]
                    for row in (r_home_off.reply_markup or {}).get("inline_keyboard", [])
                    for btn in row
                }
                self.assertNotIn("menu:oc", home_off_cbs)
                r_oc_dis = handler.handle_message(chat_id="777888", text="/oc", now_ts=999.5)
                assert r_oc_dis is not None
                self.assertIn("tạm tắt", r_oc_dis.text.lower())
                r_help_off = handler.handle_message(chat_id="777888", text="/help", now_ts=999.6)
                assert r_help_off is not None
                self.assertNotIn("/oc", r_help_off.text)

            with (
                patch("minner.nvml_oc.OC_FEATURE_ENABLED", True),
                patch("minner.telegram_bot.read_gpu_hardware_info", return_value=hw_5060),
                patch("minner.telegram_bot.read_gpu_metrics", return_value=gpu),
                patch("minner.telegram_bot.read_nvme_temps", return_value=nvme),
                patch("minner.telegram_bot.read_recent_hashrate", return_value="91.0 TH/s"),
                patch("minner.telegram_bot.read_nvml_clock_offsets", return_value=live_oc),
                patch("minner.cli.read_gpu_hardware_info", return_value=hw_5060),
            ):
                # 1. Home menu exposes OC card button
                r_home = handler.handle_message(chat_id="777888", text="/menu", now_ts=1000.0)
                assert r_home is not None
                home_cbs = {
                    btn["callback_data"]
                    for row in (r_home.reply_markup or {}).get("inline_keyboard", [])
                    for btn in row
                }
                self.assertIn("menu:oc", home_cbs)

                # 2. Fail-closed when OC_UNLOCK_PASS is not set in secrets.env
                r_nopin = handler.handle_callback(chat_id="777888", data="menu:oc_pin", now_ts=1001.0)
                assert r_nopin is not None
                self.assertIn("OC_UNLOCK_PASS", r_nopin.text)
                self.assertFalse(load_config(cfg_path, secrets_path).gpu.oc_offset_enabled)

                # Configure passcode in secrets.env (test fixture passcode, never hardcoded in prod)
                secrets_path.write_text(
                    secrets_path.read_text(encoding="utf-8") + "OC_UNLOCK_PASS=123456\n",
                    encoding="utf-8",
                )

                # 3. Direct preset attempt while locked is rejected
                r_locked = handler.handle_callback(chat_id="777888", data="ocset:200:1000", now_ts=1002.0)
                assert r_locked is not None
                self.assertFalse(load_config(cfg_path, secrets_path).gpu.oc_offset_enabled)

                # 4. 5 wrong PIN attempts trigger 5-minute lockout
                for attempt in range(5):
                    handler.handle_callback(chat_id="777888", data="ocpin:9", now_ts=1010.0 + attempt)
                    r_bad = handler.handle_callback(chat_id="777888", data="ocpin:ok", now_ts=1010.5 + attempt)
                    assert r_bad is not None
                self.assertIn("khóa", r_bad.text.lower())

                # Even correct PIN via /oc on is rejected during 5m lockout
                r_blocked = handler.handle_message(chat_id="777888", text="/oc on 123456", now_ts=1100.0)
                assert r_blocked is not None
                self.assertFalse(load_config(cfg_path, secrets_path).gpu.oc_offset_enabled)

                # 5. After lockout expires (+300s), enter correct PIN via inline keypad (masked, never plaintext)
                r_pad = handler.handle_callback(chat_id="777888", data="menu:oc_pin", now_ts=1400.0)
                assert r_pad is not None
                for d in "123456":
                    r_digit = handler.handle_callback(chat_id="777888", data=f"ocpin:{d}", now_ts=1401.0)
                    assert r_digit is not None
                    self.assertNotIn("123456", r_digit.text)
                    self.assertIn("•", r_digit.text)
                r_ok = handler.handle_callback(chat_id="777888", data="ocpin:ok", now_ts=1402.0)
                assert r_ok is not None
                cfg_after_pin = load_config(cfg_path, secrets_path)
                self.assertTrue(cfg_after_pin.gpu.oc_offset_enabled)
                self.assertEqual((cfg_after_pin.gpu.core_clock_offset_mhz, cfg_after_pin.gpu.mem_clock_offset_mhz), (150, 500))
                self.assertEqual(oc_calls[-1], (150, 500))

                # 6. While unlocked, switch to Balanced preset (+200 / +1000) in 1 tap
                r_pre = handler.handle_callback(chat_id="777888", data="ocset:200:1000", now_ts=1410.0)
                assert r_pre is not None
                cfg_bal = load_config(cfg_path, secrets_path)
                self.assertEqual((cfg_bal.gpu.core_clock_offset_mhz, cfg_bal.gpu.mem_clock_offset_mhz), (200, 1000))
                self.assertEqual(oc_calls[-1], (200, 1000))

                # 7. Turn OFF in 1 tap even AFTER session TTL expires (no password needed for safety!)
                r_off = handler.handle_callback(chat_id="777888", data="act:oc_off", now_ts=2000.0)
                assert r_off is not None
                self.assertFalse(load_config(cfg_path, secrets_path).gpu.oc_offset_enabled)
                self.assertEqual(oc_calls[-1], (0, 0))

                # 8. Slash command /oc on <pass> 225 1500 works cleanly
                r_cmd = handler.handle_message(chat_id="777888", text="/oc on 123456 225 1500", now_ts=2010.0)
                assert r_cmd is not None
                cfg_hi = load_config(cfg_path, secrets_path)
                self.assertTrue(cfg_hi.gpu.oc_offset_enabled)
                self.assertEqual((cfg_hi.gpu.core_clock_offset_mhz, cfg_hi.gpu.mem_clock_offset_mhz), (225, 1500))
                self.assertEqual(oc_calls[-1], (225, 1500))

                # 9. Slash command /oc off turns off with no password
                r_cmd_off = handler.handle_message(chat_id="777888", text="/oc off", now_ts=2020.0)
                assert r_cmd_off is not None
                self.assertFalse(load_config(cfg_path, secrets_path).gpu.oc_offset_enabled)
                self.assertEqual(oc_calls[-1], (0, 0))

    def test_clock_and_safety_menus_and_step_alerts_reflect_active_thermal_step_down(self) -> None:
        from minner.policy import AlertEvent
        from minner.telegram_bot import format_alert_html
        from minner.telemetry import GpuHardwareInfo

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path, secrets_path, miner_env_path, ctrl, _, handler = self._make_env(tmp, active=True)
            cfg_path.write_text(
                cfg_path.read_text(encoding="utf-8")
                .replace("lock_core_clock_mhz = 2000", "lock_core_clock_mhz = 2700")
                .replace("power_limit_w = 150", "power_limit_w = 160"),
                encoding="utf-8",
            )
            # Base = 2700 MHz (High), stepped down -2 -> 2400 MHz (Balanced)
            ctrl.save_state(WatchdogState(mode=MinerMode.MINING, thermal_step_offset=-2))
            hw_5060 = GpuHardwareInfo("NVIDIA GeForce RTX 5060 Ti", 150, 180, 198, 3090, 16311)
            gpu = GpuMetrics(71.0, 100.0, 2400, 15000, 16311, 13500, 1500)
            nvme = NvmeTemps(48.0, 78.0, "/sys/class/hwmon/hwmon1")

            with (
                patch("minner.telegram_bot.read_gpu_hardware_info", return_value=hw_5060),
                patch("minner.telegram_bot.read_gpu_metrics", return_value=gpu),
                patch("minner.telegram_bot.read_nvme_temps", return_value=nvme),
                patch("minner.telegram_bot.read_recent_hashrate", return_value="85.0 TH/s"),
            ):
                # /clock menu must display both active stepped-down tier (2400 MHz) and base tier (2700 MHz)
                r_clk = handler.handle_message(chat_id="777888", text="/clock", now_ts=1000.0)
                assert r_clk is not None
                self.assertIn("hạ nhiệt bậc -2", r_clk.text)
                self.assertIn("2400 MHz", r_clk.text)
                self.assertIn("2700 MHz", r_clk.text)
                btn_by_cb = {
                    btn["callback_data"]: btn["text"]
                    for row in (r_clk.reply_markup or {}).get("inline_keyboard", [])
                    for btn in row
                }
                self.assertTrue(btn_by_cb["clk:2400"].startswith("🌡️ "))
                self.assertTrue(btn_by_cb["clk:2700"].startswith("✅ "))

                # Safety menu must also display active stepped-down tier (2400 MHz)
                r_safe = handler.handle_callback(chat_id="777888", data="menu:safety", now_ts=1001.0)
                assert r_safe is not None
                self.assertIn("hạ nhiệt bậc -2", r_safe.text)
                self.assertIn("2400 MHz", r_safe.text)

            # Alert formatting uses dedicated non-alarming titles for step-down / step-up
            down_html = format_alert_html(AlertEvent("thermal_step_down:-2", "INFO", "stepped down"))
            up_html = format_alert_html(AlertEvent("thermal_step_up:0", "INFO", "stepped up"))
            self.assertIn("🌡️", down_html)
            self.assertIn("TỰ ĐỘNG HẠ MỨC TẢI", down_html)
            self.assertIn("⚡", up_html)
            self.assertIn("TỰ ĐỘNG TĂNG MỨC TẢI", up_html)

    def test_clock_menu_and_alerts_work_seamlessly_during_thermal_pause_manual_pause_and_step_down(self) -> None:
        from minner.telegram_bot import alert_inline_markup
        from minner.telemetry import GpuHardwareInfo

        # 1. Step-down & thermal-pause alerts expose direct '⚡ Chỉnh Watt' button
        step_cbs = {
            btn["callback_data"]
            for row in alert_inline_markup("thermal_step_down:-1")["inline_keyboard"]
            for btn in row
        }
        self.assertIn("menu:clock", step_cbs)
        pause_cbs = {
            btn["callback_data"]
            for row in alert_inline_markup("paused_thermal")["inline_keyboard"]
            for btn in row
        }
        self.assertIn("menu:clock", pause_cbs)
        self.assertIn("act:resume", pause_cbs)

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path, secrets_path, miner_env_path, ctrl, _, handler = self._make_env(tmp, active=False)
            cfg_path.write_text(
                cfg_path.read_text(encoding="utf-8")
                .replace("lock_core_clock_mhz = 2000", "lock_core_clock_mhz = 2700")
                .replace("power_limit_w = 150", "power_limit_w = 160")
                .replace("gpu_stop_c = 72.0", "gpu_stop_c = 78.0")
                .replace("nvme_sensor1_stop_c = 90.0", "nvme_sensor1_stop_c = 92.0"),
                encoding="utf-8",
            )
            hw_5060 = GpuHardwareInfo("NVIDIA GeForce RTX 5060 Ti", 150, 180, 198, 3090, 16311)
            idle_gpu = GpuMetrics(45.0, 15.0, 1300, 1200, 16311, 0, 1200)
            warm_nvme = NvmeTemps(49.0, 80.0, "/sys/class/hwmon/hwmon1")

            with (
                patch("minner.telegram_bot.read_gpu_hardware_info", return_value=hw_5060),
                patch("minner.telegram_bot.read_gpu_metrics", return_value=idle_gpu),
                patch("minner.telegram_bot.read_nvme_temps", return_value=warm_nvme),
                patch("minner.telegram_bot.read_recent_hashrate", return_value=None),
                patch("minner.cli.read_gpu_hardware_info", return_value=hw_5060),
                patch("minner.cli.read_gpu_metrics", return_value=idle_gpu),
                patch("minner.cli.read_nvme_temps", return_value=warm_nvme),
            ):
                # 2. PAUSED_MANUAL: /clock displays status + 1-tap resume button; clk:2400 saves clearly & act:resume_clock starts
                ctrl.save_state(WatchdogState(mode=MinerMode.PAUSED_MANUAL, thermal_step_offset=-2))
                r_clk_man = handler.handle_callback(chat_id="777888", data="menu:clock", now_ts=1000.0)
                assert r_clk_man is not None
                self.assertIn("TẠM DỪNG THỦ CÔNG", r_clk_man.text)
                man_cbs = {
                    btn["callback_data"]
                    for row in (r_clk_man.reply_markup or {}).get("inline_keyboard", [])
                    for btn in row
                }
                self.assertIn("act:resume_clock", man_cbs)

                r_set_man = handler.handle_callback(chat_id="777888", data="clk:2400", now_ts=1001.0)
                assert r_set_man is not None
                self.assertEqual(load_config(cfg_path, secrets_path).gpu.lock_core_clock_mhz, 2400)
                self.assertIn("đã lưu", r_set_man.text.lower())
                self.assertEqual(ctrl.load_state().mode, MinerMode.PAUSED_MANUAL)
                self.assertEqual(ctrl.load_state().thermal_step_offset, 0)

                r_res_clk = handler.handle_callback(chat_id="777888", data="act:resume_clock", now_ts=1002.0)
                assert r_res_clk is not None
                self.assertEqual(ctrl.load_state().mode, MinerMode.STOPPED)
                self.assertIn("bật lại", r_res_clk.text.lower())

                # 3. PAUSED_THERMAL: lowering from 2400 -> 2000 MHz auto-resumes when temps < hard cutoff!
                ctrl.save_state(WatchdogState(mode=MinerMode.PAUSED_THERMAL, thermal_step_offset=-1))
                r_set_th = handler.handle_callback(chat_id="777888", data="clk:2000", now_ts=1010.0)
                assert r_set_th is not None
                self.assertEqual(load_config(cfg_path, secrets_path).gpu.lock_core_clock_mhz, 2000)
                self.assertEqual(ctrl.load_state().mode, MinerMode.STOPPED)
                self.assertIn("tự bật lại", r_set_th.text.lower())

                # 4. LOCKED_THERMAL: clk:2200 still saves config, preserves LOCKED_THERMAL, exposes act:unlock
                ctrl.save_state(WatchdogState(mode=MinerMode.LOCKED_THERMAL, thermal_trip_timestamps=[1.0, 2.0, 3.0]))
                r_set_lk = handler.handle_callback(chat_id="777888", data="clk:2200", now_ts=1020.0)
                assert r_set_lk is not None
                self.assertEqual(load_config(cfg_path, secrets_path).gpu.lock_core_clock_mhz, 2200)
                self.assertEqual(ctrl.load_state().mode, MinerMode.LOCKED_THERMAL)
                lk_cbs = {
                    btn["callback_data"]
                    for row in (r_set_lk.reply_markup or {}).get("inline_keyboard", [])
                    for btn in row
                }
                self.assertIn("act:unlock", lk_cbs)


if __name__ == "__main__":
    unittest.main()
