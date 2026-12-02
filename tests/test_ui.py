import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from kiwoom_auto_trader.kiwoom_api import KiwoomAccountInfo
from kiwoom_auto_trader.models import (
    BalanceSummary,
    Candle,
    Holding,
    MarketSessionStatus,
    RealTimeQuote,
    TradingBaseline,
    WatchlistQuote,
)
from kiwoom_auto_trader.price_triggers import OneShotPriceTriggerBook
from kiwoom_auto_trader.service import ServiceSnapshot
from kiwoom_auto_trader.strategy_profile_schema import new_profile
from kiwoom_auto_trader.ui import (
    KiwoomRestLoginDialog,
    StrategySettingsPanel,
    TraderApp,
    _account_access_confirmed,
    _account_password_input_allowed,
    _account_password_session_ready,
    _automatic_trade_readiness,
    _baseline_validation_message,
    _parse_money_input,
    _parse_order_quantity,
    _percentage_input_allowed,
    _market_session_text,
    _regular_market_is_open,
)


class UiHelperTests(unittest.TestCase):
    def test_dashboard_shows_configured_and_held_symbols_without_orders(self):
        profiles = [new_profile(index) for index in range(3)]
        profiles[0].update(symbol="005930", symbol_name="삼성전자")
        service = SimpleNamespace(
            watchlist_rows=MagicMock(return_value=[]),
            watchlist_quotes={"005930": WatchlistQuote(
                symbol="005930", name="삼성전자", current_price=100,
                open_price=98, change=3,
            )},
            storage=SimpleNamespace(trading_baseline=MagicMock(return_value=None)),
            balance_summary=BalanceSummary(account="test", holdings=(
                Holding("005930", "삼성전자", 2, 90, 100, 20, 11.1),
            )),
        )
        app = SimpleNamespace(
            dashboard_watch_table=MagicMock(), dashboard_hold_table=MagicMock(),
            dashboard_capital_entry=MagicMock(),
            dashboard_profile_vars=[MagicMock() for _ in range(3)],
            service=service, _strategy_profiles=profiles, _active_strategy_profile=0,
            _selected_dashboard_symbol=lambda: "",
            _selected_trading_baseline=lambda: None,
        )
        app.dashboard_watch_table.get_children.return_value = ()
        app.dashboard_hold_table.get_children.return_value = ()

        TraderApp._refresh_dashboard(app)

        watch_row = app.dashboard_watch_table.insert.call_args.kwargs["values"]
        holding_row = app.dashboard_hold_table.insert.call_args.kwargs["values"]
        self.assertEqual(watch_row[:2], (1, "삼성전자"))
        self.assertEqual(watch_row[2], "기본설정 1번")
        self.assertEqual(watch_row[4], "매수허용")
        self.assertEqual(holding_row[:2], (1, "삼성전자"))
        self.assertEqual(holding_row[3], "2")

    def test_connection_badge_distinguishes_live_from_mock(self):
        for mode, label, color in (
            ("실거래", "ON 실거래 연결됨", "#b32626"),
            ("모의투자", "ON 모의투자 연결됨", "#16833a"),
        ):
            with self.subTest(mode=mode):
                app = SimpleNamespace(
                    service=SimpleNamespace(account_info=SimpleNamespace(server_type=mode)),
                    connection_state_var=MagicMock(), connection_badge=MagicMock(),
                    connection_light=MagicMock(), _connection_light_id=1,
                )
                TraderApp._update_connection_badge(app, True, "REST API")
                app.connection_state_var.set.assert_called_once_with(label)
                self.assertEqual(app.connection_badge.configure.call_args.kwargs["bg"], color)

    def test_profile_trading_ready_rejects_duplicate_or_missing_symbols(self):
        first = new_profile(0)
        second = new_profile(1)
        for profile in (first, second):
            profile["pdf"]["enabled"] = True
            profile["symbol"] = "005930"
            profile["symbol_name"] = "삼성전자"
        app = SimpleNamespace(
            _strategy_profiles=[first, second],
            service=SimpleNamespace(account_info=KiwoomAccountInfo(True, ["1234567890"], server_type="모의투자")),
            _account_connection_confirmed=lambda _info: True,
            _account_for_api=lambda: "1234567890",
            _operating_capital=lambda: 1000000,
            _real_trading_account=lambda: False,
        )
        settings = TraderApp._active_pdf_profile_settings(app)
        self.assertFalse(TraderApp._profile_trading_ready(app, settings))
        second["symbol"] = "000660"
        second["symbol_name"] = "SK하이닉스"
        settings = TraderApp._active_pdf_profile_settings(app)
        self.assertTrue(TraderApp._profile_trading_ready(app, settings))

    def test_monitor_shows_configured_symbol_without_watchlist_registration(self):
        table = MagicMock()
        table.get_children.return_value = []
        holdings_table = MagicMock()
        holdings_table.get_children.return_value = []
        app = SimpleNamespace(
            monitor_table=table,
            monitor_holdings_table=holdings_table,
            symbol_var=SimpleNamespace(get=lambda: "000000"),
            symbol_name_var=SimpleNamespace(get=lambda: ""),
            connection_state_var=SimpleNamespace(get=lambda: "연결됨"),
            monitor_title_var=MagicMock(),
            service=SimpleNamespace(watchlist_rows=lambda: [], watchlist_quotes={}, balance_summary=None),
            _strategy_settings_panel=None,
            _strategy_profiles=[{"symbol": "005930", "symbol_name": "삼성전자"}],
            _monitor_decisions={"005930": "SELL 3주 계획 · 주문 안 함"},
        )

        TraderApp._refresh_monitor(app)

        self.assertEqual(table.insert.call_args.kwargs["values"][0:2], ("005930", "삼성전자"))
        self.assertEqual(table.insert.call_args.kwargs["values"][-1], "SELL 3주 계획 · 주문 안 함")

    def test_monitor_skips_strategy_when_balance_refresh_fails(self):
        service = SimpleNamespace(
            account_info=KiwoomAccountInfo(True, ["1234567890"]),
            request_balance=MagicMock(return_value=None),
            refresh_watchlist_quotes=MagicMock(),
            evaluate_watch_symbols=MagicMock(),
        )
        app = SimpleNamespace(
            _strategy_settings_panel=None,
            _strategy_profiles=[{"symbol": "005930", "dmi_period": 14}],
            service=service,
            _account_for_api=lambda: "1234567890",
            _account_password_for_order=lambda: "1234",
            _refresh_monitor=MagicMock(),
        )

        TraderApp._evaluate_monitor_profiles(app)

        self.assertEqual(app._monitor_decisions, {"005930": "잔고 조회 실패 · 주문 불가"})
        service.evaluate_watch_symbols.assert_not_called()
        service.refresh_watchlist_quotes.assert_not_called()

    def test_settings_summary_does_not_claim_automatic_trading_for_unimplemented_rules(self):
        profile = new_profile(1)
        profile["symbol"] = "005930"
        profile["symbol_name"] = "삼성전자"
        app = SimpleNamespace(
            symbol_var=SimpleNamespace(get=lambda: "005930"),
            symbol_name_var=SimpleNamespace(get=lambda: "삼성전자"),
            capital_var=SimpleNamespace(get=lambda: "1000000"),
            dmi_period_var=SimpleNamespace(get=lambda: "14"),
            service=SimpleNamespace(account_info=KiwoomAccountInfo(False, [])),
            _active_strategy_profile=0,
        )
        panel = SimpleNamespace(
            parent_app=app, selected=0, mode_summary=MagicMock(), summary=MagicMock(),
            active_symbol_status=MagicMock(), _refresh_profile_state_table=MagicMock(),
            selected_profile_label=MagicMock(), _collect_profiles=lambda: ([profile], []),
            check_title=MagicMock(), check_label=MagicMock(), check_detail=MagicMock(),
            status=MagicMock(),
        )

        StrategySettingsPanel.update_summary(panel)

        panel.check_title.set.assert_called_with("● 미구현 조건으로 자동운용 불가능합니다")
        self.assertIn("X04_breakoutCooldown", panel.check_detail.set.call_args.args[0])

    def test_realtime_price_tick_updates_only_for_a_new_trade(self):
        quote = RealTimeQuote(
            symbol="012200",
            current_price=4_080,
            volume=3,
            timestamp="20260721143001",
        )
        service = SimpleNamespace(
            running=False,
            real_time_symbol="012200",
            refresh_real_time_quote=MagicMock(return_value=quote),
        )
        app = SimpleNamespace(
            service=service,
            _price_refresh_after_id="pending",
            _last_realtime_display_key=None,
            _update_current_price_display=MagicMock(),
            _process_one_shot_price_triggers=MagicMock(return_value=False),
            _update_watchlist_live_row=MagicMock(),
            _schedule_realtime_price_refresh=MagicMock(),
        )

        TraderApp._realtime_price_tick(app)
        TraderApp._realtime_price_tick(app)

        self.assertEqual(service.refresh_real_time_quote.call_count, 2)
        app._update_current_price_display.assert_called_once_with()
        app._process_one_shot_price_triggers.assert_called_once_with()
        app._update_watchlist_live_row.assert_called_once_with()
        self.assertEqual(app._schedule_realtime_price_refresh.call_count, 2)

    def test_automatic_trade_readiness_is_independent_of_market_hours(self):
        ready, missing = _automatic_trade_readiness(
            account_ready=True,
            symbol_ready=True,
            quantity_ready=True,
            baseline_ready=True,
            authorization_ready=True,
            automation_configured=True,
        )

        self.assertTrue(ready)
        self.assertEqual(missing, ())

        ready, missing = _automatic_trade_readiness(
            account_ready=True,
            symbol_ready=False,
            quantity_ready=False,
            baseline_ready=True,
            authorization_ready=True,
            automation_configured=True,
        )

        self.assertFalse(ready)
        self.assertEqual(missing, ("종목 세팅", "주문 수량"))

    def test_marks_openapi_account_connected_only_after_password_verification(self):
        self.assertFalse(_account_access_confirmed(True, "OpenAPI+", "12345678", False))
        self.assertTrue(_account_access_confirmed(True, "OpenAPI+", "12345678", True))
        self.assertTrue(_account_access_confirmed(True, "REST API", "12345678", False))
        self.assertFalse(_account_access_confirmed(False, "REST API", "12345678", True))

    def test_accepts_numeric_percentage_during_entry(self):
        self.assertTrue(_percentage_input_allowed(""))
        self.assertTrue(_percentage_input_allowed("3"))
        self.assertTrue(_percentage_input_allowed("3.5"))
        self.assertTrue(_percentage_input_allowed("0."))
        self.assertFalse(_percentage_input_allowed("3%"))
        self.assertFalse(_percentage_input_allowed("1.2.3"))

    def test_parses_non_negative_integer_order_quantity(self):
        self.assertEqual(_parse_order_quantity(""), 0)
        self.assertEqual(_parse_order_quantity("0"), 0)
        self.assertEqual(_parse_order_quantity("25"), 25)
        self.assertEqual(_parse_order_quantity("2.5"), 0)
        self.assertEqual(_parse_order_quantity("-1"), 0)

    def test_accepts_only_up_to_eight_password_digits_during_entry(self):
        self.assertTrue(_account_password_input_allowed(""))
        self.assertTrue(_account_password_input_allowed("1234"))
        self.assertTrue(_account_password_input_allowed("12345678"))
        self.assertFalse(_account_password_input_allowed("123456789"))
        self.assertFalse(_account_password_input_allowed("12ab"))

    def test_password_session_requires_matching_openapi_account(self):
        self.assertTrue(
            _account_password_session_ready("OpenAPI+", "12345678", "12345678", "1234")
        )
        self.assertFalse(
            _account_password_session_ready("OpenAPI+", "12345678", "87654321", "1234")
        )
        self.assertFalse(
            _account_password_session_ready("OpenAPI+", "12345678", "12345678", "12ab")
        )
        self.assertTrue(_account_password_session_ready("REST API", "12345678", "", ""))

    def test_password_setting_keeps_verified_value_in_process_session(self):
        class Variable:
            def __init__(self, value=""):
                self.value = value

            def get(self):
                return self.value

            def set(self, value):
                self.value = value

        balance = BalanceSummary(account="12345678", deposit=1_000_000)
        request_balance = MagicMock(return_value=balance)
        app = SimpleNamespace(
            _require_live_connection=lambda: True,
            service=SimpleNamespace(
                account_info=SimpleNamespace(connection_method="OpenAPI+"),
                request_balance=request_balance,
            ),
            account_password_var=Variable("1234"),
            account_password_status_var=Variable("미확인"),
            account_password_entry=MagicMock(),
            account_password_button=MagicMock(),
            _account_access_verified=False,
            _session_password_account="",
            _suppress_password_trace=False,
            _update_connection_badge=MagicMock(),
            status_text=Variable(),
            update_idletasks=MagicMock(),
            _account_for_api=lambda: "12345678",
            _refresh=MagicMock(),
            _show_account_info_window=MagicMock(),
        )

        def clear_session(status="미확인", clear_entry=True):
            app._session_password_account = ""
            app._account_access_verified = False
            if clear_entry:
                app.account_password_var.set("")
            app.account_password_status_var.set(status)

        app._clear_account_password_session = clear_session

        TraderApp._set_account_password(app)

        request_balance.assert_called_once_with("12345678", "1234")
        self.assertEqual(app.account_password_var.get(), "1234")
        self.assertEqual(app._session_password_account, "12345678")
        self.assertEqual(app.account_password_status_var.get(), "확인됨")
        self.assertTrue(app._account_access_verified)

    def test_password_controls_activate_only_after_account_number_loads(self):
        class Variable:
            def __init__(self, value=""):
                self.value = value

            def get(self):
                return self.value

            def set(self, value):
                self.value = value

        selected_account = {"value": ""}
        entry = MagicMock()
        button = MagicMock()
        app = SimpleNamespace(
            account_password_var=Variable(""),
            account_password_status_var=Variable("미확인"),
            account_password_entry=entry,
            account_password_button=button,
            _account_access_verified=False,
            _session_password_account="",
            _account_for_api=lambda: selected_account["value"],
            _password_session_ready=lambda: False,
        )

        def clear_session(status="미확인", clear_entry=True):
            app._account_access_verified = False
            app._session_password_account = ""
            if clear_entry:
                app.account_password_var.set("")
            app.account_password_status_var.set(status)

        app._clear_account_password_session = clear_session
        info = SimpleNamespace(connected=True, connection_method="OpenAPI+")

        TraderApp._sync_account_password_controls(app, info)

        entry.configure.assert_called_with(state="disabled")
        button.configure.assert_called_with(state="disabled", text="비밀번호 세팅")
        self.assertEqual(app.account_password_status_var.get(), "계좌 대기")

        entry.reset_mock()
        button.reset_mock()
        selected_account["value"] = "12345678"
        TraderApp._sync_account_password_controls(app, info)

        entry.configure.assert_called_with(state="normal")
        button.configure.assert_called_with(state="normal", text="비밀번호 세팅")

    def test_editing_verified_password_immediately_locks_orders(self):
        class Variable:
            def __init__(self, value=""):
                self.value = value

            def get(self):
                return self.value

            def set(self, value):
                self.value = value

        app = SimpleNamespace(
            _suppress_password_trace=False,
            account_password_var=Variable("5678"),
            account_password_status_var=Variable("확인됨"),
            _session_password_account="12345678",
            _account_access_verified=True,
            _update_connection_badge=MagicMock(),
            _update_trade_buttons=MagicMock(),
        )

        TraderApp._on_account_password_changed(app)

        self.assertEqual(app._session_password_account, "")
        self.assertFalse(app._account_access_verified)
        self.assertEqual(app.account_password_status_var.get(), "입력 중")
        app._update_connection_badge.assert_called_once_with(False)
        app._update_trade_buttons.assert_called_once_with()

    def test_parses_comma_formatted_operating_capital(self):
        self.assertEqual(_parse_money_input("1,000,000"), 1_000_000)
        self.assertEqual(_parse_money_input("잘못된 금액"), 0)

    def test_validates_fixed_capital_against_price_and_account_funds(self):
        self.assertEqual(_baseline_validation_message(500_000, 72_000, 1_000_000), "")
        self.assertIn(
            "주문가능금액보다 작아야",
            _baseline_validation_message(1_000_000, 72_000, 1_000_000),
        )
        self.assertIn("1주 가격", _baseline_validation_message(70_000, 72_000, 1_000_000))
        self.assertIn("현재가", _baseline_validation_message(500_000, 0, 1_000_000))

    def test_reads_single_line_key_file_without_persisting_path(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "account_appkey.txt"
            path.write_text("test-key-value\n", encoding="utf-8")

            value = KiwoomRestLoginDialog._read_key_file(path)

        self.assertEqual(value, "test-key-value")

    def test_rejects_multiline_key_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "account_secretkey.txt"
            path.write_text("first\nsecond\n", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "형식"):
                KiwoomRestLoginDialog._read_key_file(path)

    def test_reads_matching_key_pair_from_download_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            downloads = Path(directory)
            (downloads / "account_appkey.txt").write_text("test-app-key\n", encoding="utf-8")
            (downloads / "account_secretkey.txt").write_text(
                "test-secret-key\n",
                encoding="utf-8",
            )

            key_pair = KiwoomRestLoginDialog._read_latest_key_pair(downloads)

        self.assertEqual(key_pair, ("test-app-key", "test-secret-key"))

    def test_does_not_pair_keys_with_different_prefixes(self):
        with tempfile.TemporaryDirectory() as directory:
            downloads = Path(directory)
            (downloads / "first_appkey.txt").write_text("test-app-key\n", encoding="utf-8")
            (downloads / "second_secretkey.txt").write_text(
                "test-secret-key\n",
                encoding="utf-8",
            )

            key_pair = KiwoomRestLoginDialog._read_latest_key_pair(downloads)

        self.assertIsNone(key_pair)

    def test_labels_live_rest_account_as_session_approved_order_capable(self):
        info = KiwoomAccountInfo(
            True,
            ["1234567890"],
            server_type="실거래",
            connection_method="REST API",
        )

        label = TraderApp._account_capability_label(info)

        self.assertIn("실주문", label)
        self.assertIn("세션 승인", label)
        self.assertNotIn("주문 잠금", label)

    def test_recognizes_only_official_regular_market_open_code(self):
        opened = MarketSessionStatus("3", event_time="090000")
        waiting = MarketSessionStatus("0", event_time="085900")

        self.assertTrue(_regular_market_is_open(opened))
        self.assertFalse(_regular_market_is_open(waiting))
        self.assertFalse(_regular_market_is_open(None))

    def test_market_status_identifies_0b_trade_confirmation_and_stale_wait(self):
        status = MarketSessionStatus(
            "3",
            event_time="132014",
            source="키움 REST 주식체결(0B) 장구분 2",
        )

        self.assertEqual(
            _market_session_text(status, True),
            "정규장 장중(실시간 체결 확인)",
        )
        self.assertEqual(
            _market_session_text(status, False),
            "장중 실시간 체결 갱신 대기",
        )
        self.assertEqual(
            _market_session_text(None, False, True),
            "실시간 등록 완료·다음 체결 대기",
        )

    def test_live_rest_price_setting_arms_session_without_mock_connection(self):
        class Variable:
            def __init__(self, value=""):
                self.value = value

            def get(self):
                return self.value

            def set(self, value):
                self.value = value

        account_info = SimpleNamespace(connection_method="REST API", server_type="실거래")
        service = SimpleNamespace(
            account_info=account_info,
            real_time_symbol="005930",
            storage=SimpleNamespace(log=MagicMock()),
        )
        app = SimpleNamespace(
            service=service,
            symbol_var=Variable("005930"),
            buy_percent_var=Variable(""),
            sell_percent_var=Variable("0.2"),
            allow_real_order_var=Variable(False),
            price_triggers=OneShotPriceTriggerBook(),
            _real_order_session_armed=False,
            _require_live_connection=lambda: True,
            _selected_symbol_ready=lambda: True,
            _account_connection_confirmed=lambda _info: True,
            _password_session_ready=lambda: True,
            _selected_trading_baseline=lambda: TradingBaseline(
                "005930",
                1_000_000,
                70_000,
                "2026-07-19",
            ),
            _order_quantity=lambda: 2,
            _account_for_api=lambda: "12345678",
            _real_order_session_ready=lambda: False,
            _update_price_trigger_status=MagicMock(),
            _refresh=MagicMock(),
            _clear_real_order_authorization=MagicMock(),
        )

        with patch("kiwoom_auto_trader.ui.messagebox.askyesno", return_value=True):
            TraderApp._arm_price_trigger(app, "SELL")

        trigger = app.price_triggers.get("SELL")
        self.assertIsNotNone(trigger)
        self.assertTrue(trigger.allow_real_order)
        self.assertEqual(trigger.account, "12345678")
        self.assertEqual(trigger.target_price, 69_860)
        self.assertTrue(app._real_order_session_armed)
        self.assertTrue(app.allow_real_order_var.get())
        service.storage.log.assert_any_call(
            "WARN",
            "주문",
            "1234-5678 실거래 자동주문 세션을 가격 조건 설정과 함께 승인했습니다.",
        )

    def test_live_price_setting_waits_without_being_consumed_before_market_open(self):
        triggers = OneShotPriceTriggerBook()
        triggers.arm(
            "BUY",
            "005930",
            70_000,
            0.2,
            2,
            allow_real_order=True,
            account="12345678",
        )
        app = SimpleNamespace(
            _processing_price_triggers=False,
            _real_trading_account=lambda: True,
            _regular_market_open=lambda: False,
            price_triggers=triggers,
        )

        processed = TraderApp._process_one_shot_price_triggers(app)

        self.assertFalse(processed)
        self.assertIsNotNone(triggers.get("BUY"))

    def test_open_market_crossed_targets_send_automatic_buy_and_sell(self):
        class Variable:
            def __init__(self, value=""):
                self.value = value

            def get(self):
                return self.value

            def set(self, value):
                self.value = value

        for side, current_price in (("BUY", 4_165), ("SELL", 4_125)):
            with self.subTest(side=side):
                triggers = OneShotPriceTriggerBook()
                triggers.arm(
                    side,
                    "012200",
                    4_130,
                    0.02 if side == "BUY" else 0.1,
                    2,
                    allow_real_order=True,
                    account="12345678",
                )
                service = SimpleNamespace(
                    account_info=SimpleNamespace(
                        connection_method="REST API",
                        server_type="실거래",
                    ),
                    storage=SimpleNamespace(log=MagicMock()),
                    configure=MagicMock(),
                    current_price=0,
                    send_kiwoom_order=MagicMock(return_value="주문 접수 완료"),
                )
                app = SimpleNamespace(
                    service=service,
                    _processing_price_triggers=False,
                    _real_trading_account=lambda: True,
                    _regular_market_open=lambda: True,
                    _selected_current_price=lambda: current_price,
                    price_triggers=triggers,
                    symbol_var=Variable("012200"),
                    buy_percent_var=Variable("0.02"),
                    sell_percent_var=Variable("0.1"),
                    _update_price_trigger_status=MagicMock(),
                    _account_connection_confirmed=lambda _info: True,
                    _account_for_api=lambda: "12345678",
                    _real_order_session_ready=lambda: True,
                    _operating_capital=lambda: 70_000,
                    _settings=lambda: None,
                    _account_password_for_order=lambda: "",
                    _handle_order_account_verification=MagicMock(),
                )

                processed = TraderApp._process_one_shot_price_triggers(app)

                self.assertTrue(processed)
                self.assertIsNone(triggers.get(side))
                service.send_kiwoom_order.assert_called_once_with(
                    account="12345678",
                    side=side,
                    quantity=2,
                    allow_real_order=True,
                    account_password="",
                )

    def test_main_status_hides_internal_mock_state_and_account_details(self):
        snapshot = ServiceSnapshot(
            connection="MOCK_CONNECTED",
            running=False,
            symbol="002880",
            symbol_name="디와이아이",
            pattern="NONE",
            price=1_234,
            quantity=0,
            average_price=0,
            decision=None,
            account_info=KiwoomAccountInfo(
                True,
                ["1234567890"],
                server_type="실거래",
                message="연결 완료 1234-5678",
                connection_method="REST API",
            ),
            last_api_message="계좌 1234-5678 조회 완료",
        )

        status = TraderApp._format_main_status(snapshot)

        self.assertIn("REST API 연결됨(실거래)", status)
        self.assertIn("종목 002880 디와이아이", status)
        self.assertNotIn("MOCK_CONNECTED", status)
        self.assertNotIn("내부 테스트", status)
        self.assertNotIn("1234-5678", status)

    def test_orders_api_candles_chronologically_for_the_main_chart(self):
        candles = [
            Candle(110, 90, 100, 98, timestamp="20260711120600"),
            Candle(108, 88, 96, 95, timestamp="20260711120000"),
            Candle(109, 89, 98, 96, timestamp="20260711120300"),
        ]

        ordered = TraderApp._chronological_candles(candles)

        self.assertEqual(
            [candle.timestamp for candle in ordered],
            ["20260711120000", "20260711120300", "20260711120600"],
        )

    def test_formats_watchlist_price_fields_and_direction(self):
        quote = WatchlistQuote(
            symbol="005930",
            name="삼성전자",
            current_price=72000,
            change=500,
            change_rate=0.7,
            volume=123456,
        )

        values = TraderApp._watchlist_values(quote)

        self.assertEqual(values[3:], ("72,000", "+500", "+0.70%", "123,456"))
        self.assertEqual(TraderApp._watchlist_tag(quote), "up")


if __name__ == "__main__":
    unittest.main()
