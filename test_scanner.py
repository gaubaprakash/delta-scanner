from __future__ import annotations

from io import BytesIO
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from main import ISTFormatter, _next_scan_at, parse_args
from scanner import (
    AlertStore,
    BinanceUsdMFuturesClient,
    BingXClient,
    DeltaExchangeClient,
    ExchangeScanError,
    MarketDataApiError,
    MarketCandle,
    MIN_CANDLES,
    MultiExchangeScanner,
    Product,
    Scanner,
    Signal,
    TelegramClient,
    TelegramError,
    _configured_symbols,
    _format_messages,
    _google_sheet_symbol_config,
    _macd_histogram,
    _matching_macd_setups,
    _matching_rsi_setups,
    _rsi,
    create_scanner,
    load_environment_file,
)

class BingXClientTests(unittest.TestCase):
    def test_api_requests_identify_the_scanner_user_agent(self) -> None:
        client = BingXClient("https://example.invalid")
        response = BytesIO(b'{"code":0,"data":[]}')
        with patch("scanner.urlopen", return_value=response) as urlopen_mock:
            self.assertEqual(client._get_json("/contracts", {}), {"code": 0, "data": []})

        request = urlopen_mock.call_args.args[0]
        self.assertEqual(request.get_header("User-agent"), "delta-scanner/1.0")

    def test_network_failure_falls_back_to_reader_proxy_and_reuses_it(self) -> None:
        reader_response = BytesIO(
            b'Title: BingX API\nMarkdown Content: {"code":0,"data":[]}'
        )
        client = BingXClient(
            "https://api.example.invalid",
            reader_proxy_url="https://r.jina.ai/http://api.example.invalid",
        )

        with patch(
            "scanner.urlopen",
            side_effect=[
                URLError("timed out"),
                reader_response,
                BytesIO(
                    b'Title: BingX API\nMarkdown Content: {"code":0,"data":[]}'
                ),
            ],
        ) as urlopen_mock:
            self.assertEqual(client._get_json("/contracts", {}), {"code": 0, "data": []})
            self.assertEqual(
                client._get_json("/klines", {"symbol": "BTC-USDT"}),
                {"code": 0, "data": []},
            )

        requests = [call.args[0] for call in urlopen_mock.call_args_list]
        self.assertEqual(
            [request.full_url for request in requests],
            [
                "https://api.example.invalid/contracts",
                "https://r.jina.ai/http://api.example.invalid/contracts",
                "https://r.jina.ai/http://api.example.invalid/klines?symbol=BTC-USDT",
            ],
        )
        self.assertEqual(requests[1].get_header("Accept"), "text/plain")

    def test_only_completed_candles_are_used(self) -> None:
        client = BingXClient("https://example.invalid")
        client._get_json = Mock(
            return_value={
                "code": 0,
                "data": [
                    {
                        "time": 900_000,
                        "open": "10",
                        "high": "10",
                        "low": "10",
                        "close": "10",
                        "volume": "100",
                    },
                    {
                        "time": 1_800_000,
                        "open": "11",
                        "high": "11",
                        "low": "11",
                        "close": "11",
                        "volume": "100",
                    },
                    {
                        "time": 2_700_000,
                        "open": "12",
                        "high": "12",
                        "low": "12",
                        "close": "12",
                        "volume": "100",
                    },
                ],
            }
        )

        self.assertEqual(
            client.candles("BTC-USDT", now=3599),
            [(900, 10.0), (1800, 11.0)],
        )

    def test_requests_bingx_15_minute_candles(self) -> None:
        client = BingXClient("https://example.invalid")
        calls: list[tuple[str, dict[str, object]]] = []
        now = 120 * 900 + 60

        def fake_get_json(path: str, params: dict[str, object]) -> dict[str, object]:
            calls.append((path, params))
            return {
                "code": 0,
                "data": [
                    {
                        "time": index * 900_000,
                        "open": "10",
                        "high": "10",
                        "low": "10",
                        "close": "10",
                        "volume": "100",
                    }
                    for index in range(121)
                ],
            }

        client._get_json = fake_get_json
        candles = client.candles("BTC-USDT", now=now)

        self.assertEqual(len(candles), 120)
        self.assertEqual(
            calls,
            [
                (
                    "/openApi/swap/v2/quote/klines",
                    {"symbol": "BTC-USDT", "interval": "15m", "limit": 121},
                )
            ],
        )

    def test_requests_completed_one_hour_candles(self) -> None:
        client = BingXClient("https://example.invalid", timeframe="1h")
        calls: list[tuple[str, dict[str, object]]] = []

        def fake_get_json(path: str, params: dict[str, object]) -> dict[str, object]:
            calls.append((path, params))
            return {
                "code": 0,
                "data": [
                    {
                        "time": 0,
                        "open": "10",
                        "high": "10",
                        "low": "10",
                        "close": "10",
                        "volume": "100",
                    },
                    {
                        "time": 3_600_000,
                        "open": "11",
                        "high": "11",
                        "low": "11",
                        "close": "11",
                        "volume": "100",
                    },
                    {
                        "time": 7_200_000,
                        "open": "12",
                        "high": "12",
                        "low": "12",
                        "close": "12",
                        "volume": "100",
                    },
                ],
            }

        client._get_json = fake_get_json

        self.assertEqual(client.candles("BTC-USDT", now=7199), [(0, 10.0)])
        self.assertEqual(
            calls[0][1],
            {"symbol": "BTC-USDT", "interval": "1h", "limit": 121},
        )

    def test_requests_completed_daily_candles(self) -> None:
        client = BingXClient("https://example.invalid", timeframe="1d")
        client._get_json = Mock(
            return_value={
                "code": 0,
                "data": [
                    {
                        "time": 0,
                        "open": "10",
                        "high": "10",
                        "low": "10",
                        "close": "10",
                        "volume": "100",
                    },
                    {
                        "time": 86_400_000,
                        "open": "11",
                        "high": "11",
                        "low": "11",
                        "close": "11",
                        "volume": "100",
                    },
                ],
            }
        )

        self.assertEqual(client.candles("BTC-USDT", now=172799), [(0, 10.0)])

    def test_only_active_bingx_perpetual_contracts_are_included(self) -> None:
        client = BingXClient("https://example.invalid")
        client._get_json = Mock(
            return_value={
                "code": 0,
                "data": [
                    {"symbol": "BTC-USDT", "status": 1},
                    {"symbol": "OLD-USDT", "status": 0},
                    {"symbol": "", "status": 1},
                ],
            }
        )

        with patch(
            "scanner._configured_symbols",
            return_value=set(),
        ):
            self.assertEqual(
                client.live_products(),
                [Product(symbol="BTC-USDT", contract_type="perpetual")],
            )

    def test_only_configured_bingx_symbols_are_included(self) -> None:
        client = BingXClient("https://example.invalid")
        client._get_json = Mock(
            return_value={
                "code": 0,
                "data": [
                    {"symbol": "BTC-USDT", "status": 1},
                    {"symbol": "ETH-USDT", "status": 1},
                    {"symbol": "OLD-USDT", "status": 0},
                ],
            }
        )

        with patch(
            "scanner._configured_symbols",
            return_value={"BTC-USDT", "NOT-LIVE"},
        ):
            self.assertEqual(
                client.live_products(),
                [Product(symbol="BTC-USDT", contract_type="perpetual")],
            )

    def test_hourly_bingx_symbol_list_is_independent(self) -> None:
        client = BingXClient("https://example.invalid", timeframe="1h")
        client._get_json = Mock(
            return_value={
                "code": 0,
                "data": [
                    {"symbol": "BTC-USDT", "status": 1},
                    {"symbol": "ETH-USDT", "status": 1},
                ],
            }
        )

        with patch(
            "scanner._configured_symbols",
            return_value={"ETH-USDT"},
        ):
            self.assertEqual(
                client.live_products(),
                [Product(symbol="ETH-USDT", contract_type="perpetual")],
            )


class DeltaExchangeClientTests(unittest.TestCase):
    def test_requests_one_hour_candles_and_history(self) -> None:
        client = DeltaExchangeClient("https://example.invalid", timeframe="1h")
        calls: list[tuple[str, dict[str, object]]] = []
        now = 200_000
        current_candle_start = now // 3600 * 3600

        def fake_get_json(path: str, params: dict[str, object]) -> dict[str, object]:
            calls.append((path, params))
            return {
                "success": True,
                "result": [
                    {
                        "time": current_candle_start - index * 3600,
                        "open": "10",
                        "high": "10",
                        "low": "10",
                        "close": "10",
                        "volume": "100",
                    }
                    for index in range(121)
                ],
            }

        client._get_json = fake_get_json
        candles = client.candles("BTCUSD", now=now)

        self.assertEqual(len(candles), 120)
        self.assertEqual(
            calls,
            [
                (
                    "/v2/history/candles",
                    {
                        "resolution": "1h",
                        "symbol": "BTCUSD",
                        "start": now - (121 * 3600),
                        "end": now,
                    },
                )
            ],
        )

    def test_requests_daily_candles_and_history(self) -> None:
        client = DeltaExchangeClient("https://example.invalid", timeframe="1d")
        calls: list[tuple[str, dict[str, object]]] = []

        def fake_get_json(path: str, params: dict[str, object]) -> dict[str, object]:
            calls.append((path, params))
            return {"success": True, "result": []}

        client._get_json = fake_get_json
        client.candles("BTCUSD", now=2_000_000)

        self.assertEqual(
            calls[0][1],
            {
                "resolution": "1d",
                "symbol": "BTCUSD",
                "start": 2_000_000 - (121 * 86_400),
                "end": 2_000_000,
            },
        )

    def test_only_configured_live_perpetuals_are_included(self) -> None:
        client = DeltaExchangeClient("https://example.invalid")
        client._get_json = Mock(
            return_value={
                "success": True,
                "result": [
                    {
                        "symbol": "BTCUSD",
                        "contract_type": "perpetual_futures",
                        "state": "live",
                        "trading_status": "operational",
                    },
                    {
                        "symbol": "ETHUSD",
                        "contract_type": "perpetual_futures",
                        "state": "live",
                        "trading_status": "operational",
                    },
                    {
                        "symbol": "OLDUSD",
                        "contract_type": "perpetual_futures",
                        "state": "expired",
                        "trading_status": "operational",
                    },
                ],
            }
        )

        with patch(
            "scanner._configured_symbols",
            return_value={"BTCUSD", "NOTLIVE"},
        ):
            self.assertEqual(
                client.live_products(),
                [Product(symbol="BTCUSD", contract_type="perpetual")],
            )

    def test_hourly_delta_symbol_list_is_independent(self) -> None:
        client = DeltaExchangeClient("https://example.invalid", timeframe="1h")
        client._get_json = Mock(
            return_value={
                "success": True,
                "result": [
                    {
                        "symbol": "BTCUSD",
                        "contract_type": "perpetual_futures",
                        "state": "live",
                        "trading_status": "operational",
                    },
                    {
                        "symbol": "ETHUSD",
                        "contract_type": "perpetual_futures",
                        "state": "live",
                        "trading_status": "operational",
                    },
                ],
            }
        )

        with patch(
            "scanner._configured_symbols",
            return_value={"ETHUSD"},
        ):
            self.assertEqual(
                client.live_products(),
                [Product(symbol="ETHUSD", contract_type="perpetual")],
            )


class BinanceUsdMFuturesClientTests(unittest.TestCase):
    def test_only_configured_active_usdt_perpetuals_are_included(self) -> None:
        client = BinanceUsdMFuturesClient("https://example.invalid")
        client._get_json = Mock(
            return_value={
                "symbols": [
                    {
                        "symbol": "BTCUSDT",
                        "status": "TRADING",
                        "contractType": "PERPETUAL",
                        "quoteAsset": "USDT",
                    },
                    {
                        "symbol": "ETHUSDT",
                        "status": "TRADING",
                        "contractType": "CURRENT_QUARTER",
                        "quoteAsset": "USDT",
                    },
                    {
                        "symbol": "SOLUSDT",
                        "status": "TRADING",
                        "contractType": "PERPETUAL",
                        "quoteAsset": "USDT",
                    },
                ]
            }
        )

        with patch(
            "scanner._configured_symbols",
            return_value={"BTC-USDT", "ETH-USDT"},
        ):
            self.assertEqual(
                client.live_products(),
                [Product(symbol="BTCUSDT", contract_type="perpetual")],
            )

    def test_requests_and_filters_completed_klines(self) -> None:
        client = BinanceUsdMFuturesClient("https://example.invalid")
        client._get_json = Mock(
            return_value=[
                [
                    index * 900_000,
                    "10",
                    "11",
                    "9",
                    "10",
                    "100",
                    (index + 1) * 900_000 - 1,
                ]
                for index in range(121)
            ]
        )

        candles = client.candles("BTCUSDT", now=120 * 900 + 60)
        self.assertEqual(len(candles), 120)
        self.assertEqual(candles[0], (0, 10.0))
        self.assertEqual(candles[-1], (119 * 900, 10.0))
        client._get_json.assert_called_once_with(
            "/fapi/v1/klines",
            {"symbol": "BTCUSDT", "interval": "15m", "limit": 121},
        )


class GoogleSheetConfigurationTests(unittest.TestCase):
    def test_binance_database_rows_parse_only_when_active(self) -> None:
        sheet_csv = (
            "Record_ID,Exchange,Timeframe,Symbol,Is_Active,Source_Key\n"
            "SYM-058,BINANCE,15M,BTC-USDT,TRUE,BINANCE_15M_SYMBOLS\n"
            "SYM-059,BINANCE,15M,ETH-USDT,FALSE,BINANCE_15M_SYMBOLS\n"
        )
        with patch(
            "scanner._sheet_symbol_cache",
            {},
        ), patch.dict(
            "os.environ",
            {"GOOGLE_SHEET_CSV_URL": "https://example.invalid/sheet.csv"},
        ), patch(
            "scanner.urlopen",
            return_value=BytesIO(sheet_csv.encode("utf-8")),
        ):
            self.assertEqual(
                _google_sheet_symbol_config(),
                {"BINANCE_15M_SYMBOLS": {"BTC-USDT"}},
            )

    def test_missing_sheet_value_fail_closes_instead_of_using_env_or_all_symbols(self) -> None:
        with patch.dict(
            "os.environ",
            {
                "GOOGLE_SHEET_CSV_URL": "https://example.invalid/sheet.csv",
                "DELTA_1H_SYMBOLS": "BTCUSD",
            },
        ), patch(
            "scanner._google_sheet_symbol_config",
            return_value={},
        ):
            self.assertIsNone(
                _configured_symbols("delta", "1h", "DELTA_SYMBOLS")
            )

    def test_sheet_config_overrides_matching_environment_fallback(self) -> None:
        sheet_config = {"DELTA_1H_SYMBOLS": {"ETHUSD", "SOLUSD"}}
        with patch.dict(
            "os.environ",
            {"DELTA_1H_SYMBOLS": "BTCUSD"},
        ), patch(
            "scanner._google_sheet_symbol_config",
            return_value=sheet_config,
        ):
            self.assertEqual(
                _configured_symbols("delta", "1h", "DELTA_SYMBOLS"),
                {"ETHUSD", "SOLUSD"},
            )

    def test_binance_symbols_are_mapped_from_sheet_bingx_usdt_pairs(self) -> None:
        sheet_config = {
            "BINGX_15M_SYMBOLS": {
                "BTC-USDT",
                "ETH-USDT",
                "NIFTY 50",
                "OIL BRENT",
            }
        }
        with patch(
            "scanner._google_sheet_symbol_config",
            return_value=sheet_config,
        ):
            self.assertEqual(
                _configured_symbols("binance", "15m", "BINANCE_SYMBOLS"),
                {"BTCUSDT", "ETHUSDT"},
            )

    def test_explicit_binance_sheet_symbols_override_bingx_mapping(self) -> None:
        sheet_config = {
            "BINANCE_1H_SYMBOLS": {"SOLUSDT"},
            "BINGX_1H_SYMBOLS": {"BTC-USDT"},
        }
        with patch(
            "scanner._google_sheet_symbol_config",
            return_value=sheet_config,
        ):
            self.assertEqual(
                _configured_symbols("binance", "1h", "BINANCE_SYMBOLS"),
                {"SOLUSDT"},
            )

    def test_legacy_environment_symbols_are_not_used(self) -> None:
        with patch.dict(
            "os.environ",
            {"DELTA_1H_SYMBOLS": "ETHUSD,SOLUSD"},
        ), patch(
            "scanner._google_sheet_symbol_config",
            return_value={},
        ):
            self.assertIsNone(
                _configured_symbols("delta", "1h", "DELTA_SYMBOLS")
            )


class EnvironmentFileTests(unittest.TestCase):
    def test_loads_values_without_overriding_existing_environment(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text(
                "# scanner secrets\n"
                "SCANNER_TEST_VALUE='from-file'\n"
                "SCANNER_EXISTING_VALUE=file-value\n",
                encoding="utf-8",
            )
            previous_test_value = os.environ.get("SCANNER_TEST_VALUE")
            previous_existing_value = os.environ.get("SCANNER_EXISTING_VALUE")
            os.environ["SCANNER_EXISTING_VALUE"] = "from-environment"
            os.environ.pop("SCANNER_TEST_VALUE", None)
            try:
                load_environment_file(path)
                self.assertEqual(os.environ["SCANNER_TEST_VALUE"], "from-file")
                self.assertEqual(
                    os.environ["SCANNER_EXISTING_VALUE"],
                    "from-environment",
                )
            finally:
                if previous_test_value is None:
                    os.environ.pop("SCANNER_TEST_VALUE", None)
                else:
                    os.environ["SCANNER_TEST_VALUE"] = previous_test_value
                if previous_existing_value is None:
                    os.environ.pop("SCANNER_EXISTING_VALUE", None)
                else:
                    os.environ["SCANNER_EXISTING_VALUE"] = previous_existing_value

    def test_rejects_malformed_entries(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text("not-an-assignment\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_environment_file(path)


class ScannerCreationTests(unittest.TestCase):
    def test_cli_defaults_to_hourly_and_daily_timeframes(self) -> None:
        with patch("sys.argv", ["main.py"]):
            self.assertEqual(parse_args().timeframe, "all")

    def test_next_scan_is_at_candle_close(self) -> None:
        self.assertEqual(_next_scan_at("15m", 900), 900)
        self.assertEqual(_next_scan_at("15m", 960), 1800)
        self.assertEqual(_next_scan_at("1h", 3600), 3600)
        self.assertEqual(_next_scan_at("1h", 3660), 7200)
        self.assertEqual(_next_scan_at("1d", 86400), 86400)

    def test_15m_scanning_is_enabled_and_default_includes_all_timeframes(self) -> None:
        with (
            patch("scanner.load_environment_file"),
            patch("scanner.AlertStore"),
            patch.dict("os.environ", {"BINANCE_ENABLED": "false"}, clear=True),
        ):
            scanner, stores = create_scanner(dry_run=True, timeframes=("15m",))
        try:
            self.assertEqual(
                {item.timeframe for item in scanner.scanners},
                {"15m"},
            )
        finally:
            stores.close()

    def test_default_scanner_includes_15m_hourly_and_daily(self) -> None:
        with (
            patch("scanner.load_environment_file"),
            patch("scanner.AlertStore"),
            patch.dict("os.environ", {"BINANCE_ENABLED": "false"}, clear=True),
        ):
            scanner, stores = create_scanner(dry_run=True)
        try:
            self.assertEqual(
                {item.timeframe for item in scanner.scanners},
                {"15m", "1h", "1d"},
            )
        finally:
            stores.close()

    def test_binance_is_enabled_by_default_and_can_be_disabled(self) -> None:
        for setting, expected_exchanges in (
            (None, ["Delta Exchange", "BingX", "Binance USD-M Futures"]),
            ("false", ["Delta Exchange", "BingX"]),
        ):
            with self.subTest(setting=setting):
                environment = (
                    {} if setting is None else {"BINANCE_ENABLED": setting}
                )
                with (
                    patch("scanner.load_environment_file"),
                    patch("scanner.AlertStore"),
                    patch.dict("os.environ", environment, clear=True),
                ):
                    scanner, stores = create_scanner(
                        dry_run=True,
                        timeframes=("1h",),
                    )
                try:
                    self.assertEqual(
                        [item.exchange for item in scanner.scanners],
                        expected_exchanges,
                    )
                finally:
                    stores.close()

    def test_rejects_invalid_binance_enabled_setting(self) -> None:
        with (
            patch("scanner.load_environment_file"),
            patch.dict("os.environ", {"BINANCE_ENABLED": "sometimes"}, clear=True),
        ):
            with self.assertRaisesRegex(ValueError, "BINANCE_ENABLED must be true or false"):
                create_scanner(dry_run=True, timeframes=("1h",))


class AlertStoreTests(unittest.TestCase):
    def test_telegram_send_logs_api_confirmed_chat_and_message_ids(self) -> None:
        client = TelegramClient("token", "-123")
        with patch.object(
            client,
            "_request",
            return_value={
                "ok": True,
                "result": {
                    "message_id": 456,
                    "chat": {"id": -123},
                },
            },
        ) as request:
            with self.assertLogs("bingx_scanner", level="INFO") as logs:
                client.send("test")

        request.assert_called_once_with(
            "sendMessage",
            {
                "chat_id": "-123",
                "text": "test",
                "disable_web_page_preview": True,
            },
        )
        self.assertIn("message_id=456 for chat_id=-123", logs.output[0])

    def test_telegram_http_errors_include_api_description(self) -> None:
        error = HTTPError(
            "https://api.telegram.org/botTOKEN/sendMessage",
            400,
            "Bad Request",
            None,
            BytesIO(b'{"ok":false,"description":"Bad Request: chat not found"}'),
        )
        with patch("scanner.urlopen", side_effect=error):
            with self.assertRaisesRegex(TelegramError, "chat not found"):
                TelegramClient("token", "chat").send("test")

    def test_telegram_chat_id_lookup_includes_group_membership_updates(self) -> None:
        client = TelegramClient("token", "")
        with patch.object(
            client,
            "_request",
            return_value={
                "ok": True,
                "result": [
                    {"my_chat_member": {"chat": {"id": -123, "type": "group"}}}
                ],
            },
        ):
            with patch("builtins.print") as print_output:
                client.print_chat_ids()

        print_output.assert_any_call("Telegram chat IDs:")
        print_output.assert_any_call("-123")

    def test_telegram_chat_id_lookup_rejects_malformed_update_list(self) -> None:
        client = TelegramClient("token", "")
        with patch.object(client, "_request", return_value={"ok": True, "result": None}):
            with self.assertRaisesRegex(TelegramError, "omitted update details"):
                client.print_chat_ids()

    def test_log_timestamps_are_formatted_in_ist(self) -> None:
        record = logging.LogRecord("test", logging.INFO, "", 0, "test", (), None)
        record.created = 0
        record.msecs = 0

        self.assertEqual(
            ISTFormatter("%(asctime)s").formatTime(record),
            "1970-01-01 05:30:00,000",
        )

    def test_signal_state_persists_and_can_reset(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite3"
            store = AlertStore(path)
            self.assertFalse(store.is_active("BTC-USDT", "macd_bullish"))
            store.set_active("BTC-USDT", "macd_bullish")
            self.assertTrue(store.is_active("BTC-USDT", "macd_bullish"))
            store.close()

            reopened = AlertStore(path)
            self.assertTrue(reopened.is_active("BTC-USDT", "macd_bullish"))
            reopened.set_inactive("BTC-USDT", "macd_bullish")
            self.assertFalse(reopened.is_active("BTC-USDT", "macd_bullish"))
            reopened.close()







class MultiExchangeScannerTests(unittest.TestCase):
    def test_scans_every_exchange_even_if_one_fails(self) -> None:
        called: list[str] = []

        class FakeScanner:
            def __init__(self, exchange: str, should_fail: bool) -> None:
                self.exchange = exchange
                self.timeframe = "15m"
                self.should_fail = should_fail
                self.last_scan_complete = False
                self.last_scan_matched = False
                self.last_no_match_reason = ""

            def scan(self, defer_notifications: bool = False) -> list[Signal]:
                called.append(self.exchange)
                if not defer_notifications:
                    raise AssertionError("signals should be collected before sending")
                if self.should_fail:
                    raise MarketDataApiError("unavailable")
                self.last_scan_complete = True
                self.last_scan_matched = True
                self.last_no_match_reason = ""
                return []

        scanner = MultiExchangeScanner(
            [FakeScanner("Delta Exchange", True), FakeScanner("BingX", False)]
        )

        with self.assertRaisesRegex(
            ExchangeScanError,
            "Delta Exchange 15m: unavailable",
        ):
            scanner.scan()

        self.assertEqual(called, ["Delta Exchange", "BingX"])
        self.assertEqual(
            scanner.last_incomplete_pairs,
            {("Delta Exchange", "15m")},
        )

    def test_retries_only_incomplete_exchange_timeframes(self) -> None:
        called: list[str] = []

        class FakeScanner:
            def __init__(self, exchange: str, should_fail: bool) -> None:
                self.exchange = exchange
                self.timeframe = "15m"
                self.should_fail = should_fail
                self.last_scan_complete = False
                self.last_scan_matched = False
                self.last_no_match_reason = ""

            def scan(self, defer_notifications: bool = False) -> list[Signal]:
                if not defer_notifications:
                    raise AssertionError("signals should be collected before sending")
                called.append(self.exchange)
                if self.should_fail:
                    raise MarketDataApiError("temporarily unavailable")
                self.last_scan_complete = True
                self.last_scan_matched = True
                return []

        delta = FakeScanner("Delta Exchange", True)
        bingx = FakeScanner("BingX", False)
        scanner = MultiExchangeScanner([delta, bingx])

        with self.assertRaises(ExchangeScanError):
            scanner.scan()

        self.assertEqual(
            scanner.last_incomplete_pairs,
            {("Delta Exchange", "15m")},
        )
        delta.should_fail = False
        scanner.scan({"15m"})

        self.assertEqual(called, ["Delta Exchange", "BingX", "Delta Exchange"])
        self.assertEqual(scanner.last_incomplete_pairs, set())




class ScannerTests(unittest.TestCase):

    def test_short_candle_history_logs_product_and_timeframe(self) -> None:
        class FakeMarketData:
            def live_products(self) -> list[Product]:
                return [Product("THINUSD", "perpetual")]

            def ohlcv_candles(self, symbol: str, now: int) -> list[MarketCandle]:
                if symbol != "THINUSD" or now <= 0:
                    raise AssertionError("Unexpected product or candle request time")
                return [
                    MarketCandle(index * 900, 100, 100, 100, 100, 100)
                    for index in range(MIN_CANDLES - 1)
                ]

        with tempfile.TemporaryDirectory() as directory:
            store = AlertStore(Path(directory) / "state.sqlite3")
            scanner = Scanner(
                FakeMarketData(),
                store,
                None,
                dry_run=True,
                exchange="Delta Exchange",
                timeframe="15m",
            )

            with self.assertLogs("bingx_scanner", level="WARNING") as captured:
                self.assertEqual(scanner.scan(defer_notifications=True), [])

            self.assertIn("Delta Exchange 15m THINUSD skipped", captured.output[0])
            store.close()

    def test_scanner_sends_and_deduplicates_rsi_alert_without_macd_reversal(self) -> None:
        product = Product("TESTUSD", "perpetual")
        candles = [
            MarketCandle(index * 900, 100, 100, 100, 100, 1)
            for index in range(MIN_CANDLES)
        ]

        class FakeMarketData:
            def live_products(self) -> list[Product]:
                return [product]

            def ohlcv_candles(self, symbol: str, now: int) -> list[MarketCandle]:
                return candles

        class FakeStore:
            def __init__(self) -> None:
                self.active: set[tuple[str, str]] = set()

            def is_active(self, symbol: str, setup: str) -> bool:
                return (symbol, setup) in self.active

            def set_inactive(self, symbol: str, setup: str) -> None:
                self.active.discard((symbol, setup))

            def set_active(self, symbol: str, setup: str) -> None:
                self.active.add((symbol, setup))

        store = FakeStore()
        telegram = Mock()
        scanner = Scanner(
            FakeMarketData(),
            store,
            telegram,
            exchange="Delta Exchange",
            timeframe="15m",
        )
        histogram = [None] * 45 + [0.1, 0.25, 0.5, 0.5, 0.5]
        with patch("scanner._macd_histogram", return_value=histogram), patch(
            "scanner._rsi",
            return_value=75,
        ):
            first = scanner.scan()
            second = scanner.scan()

        self.assertEqual(len(first), 1)
        self.assertEqual(first[0].setup, "rsi_sell")
        self.assertEqual(second, [])
        telegram.send.assert_called_once()
        self.assertIn("RSI Sell Signal", telegram.send.call_args.args[0])
        self.assertIn("RSI(14): 75.00", telegram.send.call_args.args[0])


class MacdAlertTests(unittest.TestCase):
    def test_bearish_histogram_reversal_uses_latest_three_values(self) -> None:
        self.assertEqual(
            _matching_macd_setups([0.1, 0.25, 0.5, 1.0, 0.75]),
            {"macd_bullish": False, "macd_bearish": True},
        )

    def test_bullish_histogram_reversal_uses_latest_three_values(self) -> None:
        self.assertEqual(
            _matching_macd_setups([1.0, 0.75, 0.5, 0.0, 0.25]),
            {"macd_bullish": True, "macd_bearish": False},
        )

    def test_three_values_are_sufficient_for_a_reversal(self) -> None:
        self.assertEqual(
            _matching_macd_setups([0.5, 0.0, 0.25]),
            {"macd_bullish": True, "macd_bearish": False},
        )
        self.assertEqual(
            _matching_macd_setups([0.5, 1.0, 0.75]),
            {"macd_bullish": False, "macd_bearish": True},
        )

    def test_rsi_does_not_filter_macd_reversals(self) -> None:
        self.assertEqual(
            _matching_macd_setups([0.5, 0.0, 0.25]),
            {"macd_bullish": True, "macd_bearish": False},
        )
        self.assertEqual(
            _matching_macd_setups([0.5, 1.0, 0.75]),
            {"macd_bullish": False, "macd_bearish": True},
        )

    def test_rsi_uses_wilder_smoothing_and_handles_flat_prices(self) -> None:
        self.assertEqual(_rsi([100.0] * 60), 50)
        self.assertEqual(_rsi([float(value) for value in range(1, 61)]), 100)
        self.assertEqual(_rsi([float(value) for value in range(61, 1, -1)]), 0)

    def test_equal_or_insufficient_histogram_values_do_not_signal(self) -> None:
        self.assertEqual(
            _matching_macd_setups([0.5, 1.0, 1.0]),
            {"macd_bullish": False, "macd_bearish": False},
        )
        self.assertEqual(
            _matching_macd_setups([0.0, 1.0, 0.5, 0.25]),
            {"macd_bullish": False, "macd_bearish": False},
        )

    def test_histogram_requires_signal_ema_warmup_and_is_flat_for_constant_price(self) -> None:
        histogram = _macd_histogram([100.0] * 60)
        self.assertTrue(all(value == 0 for value in histogram[33:]))
        self.assertTrue(all(value is None for value in histogram[:33]))

    def test_format_messages_include_direction_and_timeframe(self) -> None:
        message = _format_messages([
            Signal(
                Product("TESTUSD", "perpetual"),
                "macd_bullish",
                0,
                0.125,
                42.37,
                "Delta Exchange",
                "15m",
            )
        ])[0][0]
        self.assertIn("15-minute MACD histogram signals", message)
        self.assertIn("MACD histogram BULLISH", message)
        self.assertIn("Histogram: 0.125", message)
        self.assertIn("RSI(14): 42.37", message)


class RsiAlertTests(unittest.TestCase):
    def test_rsi_thresholds_are_strict_and_direction_specific(self) -> None:
        self.assertEqual(
            _matching_rsi_setups(70),
            {"rsi_sell": False, "rsi_buy": False},
        )
        self.assertEqual(
            _matching_rsi_setups(70.01),
            {"rsi_sell": True, "rsi_buy": False},
        )
        self.assertEqual(
            _matching_rsi_setups(30),
            {"rsi_sell": False, "rsi_buy": False},
        )
        self.assertEqual(
            _matching_rsi_setups(29.99),
            {"rsi_sell": False, "rsi_buy": True},
        )

    def test_rsi_alerts_are_grouped_as_buy_and_sell_messages(self) -> None:
        messages = _format_messages([
            Signal(
                Product("SELLUSD", "perpetual"),
                "rsi_sell",
                0,
                0.0,
                72.5,
                "Delta Exchange",
                "15m",
            ),
            Signal(
                Product("BUYUSD", "perpetual"),
                "rsi_buy",
                0,
                0.0,
                27.5,
                "Delta Exchange",
                "15m",
            ),
        ])
        sell_message = next(message for message, _ in messages if "Sell Signal" in message)
        buy_message = next(message for message, _ in messages if "Buy Signal" in message)

        self.assertIn("15-minute RSI Sell Signal", sell_message)
        self.assertIn("SELLUSD: Sell Signal", sell_message)
        self.assertIn("RSI(14): 72.50", sell_message)
        self.assertIn("15-minute RSI Buy Signal", buy_message)
        self.assertIn("BUYUSD: Buy Signal", buy_message)
        self.assertIn("RSI(14): 27.50", buy_message)


if __name__ == "__main__":
    unittest.main()
