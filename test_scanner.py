from __future__ import annotations

from io import BytesIO
import logging
import math
import random
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from indicators import Indicators, calculate_indicators, matching_setups
from main import ISTFormatter, _next_scan_at, parse_args
from scanner import (
    AlertStore,
    BinanceUsdMFuturesClient,
    BingXClient,
    DeltaExchangeClient,
    ExchangeScanError,
    MarketDataApiError,
    MIN_CANDLES,
    MultiExchangeScanner,
    Product,
    ProductScan,
    Scanner,
    Signal,
    TelegramClient,
    TelegramError,
    _configured_symbols,
    _format_messages,
    _google_sheet_symbol_config,
    _no_match_reason,
    create_scanner,
    load_environment_file,
)
from strategy import MarketCandle, TradePlan, _session_vwap, evaluate_strategy


class IndicatorTests(unittest.TestCase):
    def test_constant_prices_have_neutral_rsi_and_flat_macd(self) -> None:
        result = calculate_indicators([100.0] * 60)
        self.assertEqual(result.rsi, 50.0)
        self.assertEqual(result.macd, 0.0)
        self.assertEqual(result.macd_signal, 0.0)
        self.assertEqual(result.ema50, 100.0)
        self.assertEqual(result.close, 100.0)

    def test_rsi_handles_uninterrupted_moves(self) -> None:
        rising = calculate_indicators([float(value) for value in range(1, 61)])
        falling = calculate_indicators([float(value) for value in range(61, 1, -1)])
        self.assertEqual(rising.rsi, 100.0)
        self.assertEqual(falling.rsi, 0.0)

    def test_indicator_calculation_requires_enough_positive_closes(self) -> None:
        with self.assertRaises(ValueError):
            calculate_indicators([100.0] * (MIN_CANDLES - 1))
        with self.assertRaises(ValueError):
            calculate_indicators([100.0] * 49 + [0.0])

    def test_indicator_calculation_rejects_non_finite_closes(self) -> None:
        for invalid_close in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(invalid_close=invalid_close):
                with self.assertRaisesRegex(ValueError, "finite and positive"):
                    calculate_indicators([100.0] * 49 + [invalid_close])

    def test_signal_combinations_are_independent_and_strict(self) -> None:
        overbought = Indicators(rsi=71, macd=2, macd_signal=1, close=101, ema50=100)
        oversold = Indicators(rsi=29, macd=-2, macd_signal=-1, close=99, ema50=100)
        boundary = Indicators(rsi=70, macd=2, macd_signal=1, close=101, ema50=100)
        below_ema = Indicators(rsi=71, macd=2, macd_signal=1, close=99, ema50=100)
        above_ema = Indicators(rsi=29, macd=-2, macd_signal=-1, close=101, ema50=100)
        on_ema = Indicators(rsi=71, macd=2, macd_signal=1, close=100, ema50=100)

        self.assertEqual(
            matching_setups(overbought),
            {"overbought_bullish": True, "oversold_bearish": False},
        )
        self.assertEqual(
            matching_setups(oversold),
            {"overbought_bullish": False, "oversold_bearish": True},
        )
        self.assertFalse(matching_setups(boundary)["overbought_bullish"])
        self.assertFalse(matching_setups(below_ema)["overbought_bullish"])
        self.assertFalse(matching_setups(above_ema)["oversold_bearish"])
        self.assertFalse(matching_setups(on_ema)["overbought_bullish"])

    def test_no_match_reason_lists_each_failed_check_with_values(self) -> None:
        indicators = Indicators(50, 1, 2, 100, 99)
        scan = ProductScan(
            Product("TESTUSD", "perpetual"),
            900,
            indicators,
            matching_setups(indicators),
        )

        self.assertEqual(
            _no_match_reason([scan]),
            "Checked 1 completed symbol; none met the existing RSI/MACD setup or "
            "any MA/ST/VWAP setup. "
            "TESTUSD: bullish blocked by RSI 50 is not > 70, MACD 1 is not > "
            "signal 2; bearish blocked by RSI 50 is not < 30, Close 100 is not "
            "< EMA50 99",
        )


class StrategyTests(unittest.TestCase):
    def test_session_vwap_resets_at_utc_midnight(self) -> None:
        candles = [
            MarketCandle(86_300, 12, 12, 12, 12, 2),
            MarketCandle(86_400, 18, 18, 18, 18, 1),
            MarketCandle(90_000, 24, 24, 24, 24, 3),
        ]

        self.assertEqual(_session_vwap(candles), [12, 18, 22.5])

    def test_flat_market_does_not_create_new_strategy_signals(self) -> None:
        candles = [
            MarketCandle(index * 86_400, 100, 100, 100, 100, 10)
            for index in range(60)
        ]

        self.assertEqual(evaluate_strategy(candles).matches, {})

    def test_confirmed_supertrend_breakout_creates_a_breakout_plan(self) -> None:
        closes = [
            500 * (1 - 0.0005 * index + 0.006 * math.sin(index * 0.65))
            for index in range(119)
        ]
        closes.append(closes[-1] * 1.04)
        candles = []
        for index, close in enumerate(closes):
            previous_close = closes[index - 1] if index else close
            candles.append(
                MarketCandle(
                    1_764_000_000 + index * 900,
                    previous_close,
                    max(previous_close, close) * 1.003,
                    min(previous_close, close) * 0.997,
                    close,
                    1000 if index == 119 else 200,
                )
            )

        result = evaluate_strategy(candles)

        plan = result.matches["ma_st_vwap_breakout_long"]
        self.assertEqual(plan.mode, "breakout")
        self.assertEqual(plan.side, "LONG")
        self.assertAlmostEqual(
            plan.take_profit_1,
            plan.entry + 1.5 * plan.risk_per_unit,
        )

    def test_pullback_signal_has_a_valid_stop_and_one_and_a_half_r_target(self) -> None:
        rng = random.Random(12)
        level = rng.uniform(50, 1000)
        drift = rng.uniform(0.0004, 0.003)
        amplitude = rng.uniform(0.001, 0.02)
        phase = rng.random() * 6.28
        closes = [
            level
            * (
                1
                + drift * index
                + amplitude
                * math.sin(index * rng.uniform(0.25, 1.0) + phase)
            )
            for index in range(120)
        ]
        candles = []
        for index, close in enumerate(closes):
            previous_close = closes[index - 1] if index else close
            candles.append(
                MarketCandle(
                    1_764_000_000 + index * 900,
                    previous_close,
                    max(previous_close, close) * 1.002,
                    min(previous_close, close) * 0.998,
                    close,
                    rng.uniform(100, 1000),
                )
            )
        last = candles[-1]
        candles[-1] = MarketCandle(
            last.timestamp,
            last.open,
            max(last.high, last.close * 1.001),
            min(last.low, last.close * 0.99),
            last.close,
            last.volume,
        )

        result = evaluate_strategy(candles)

        plan = result.matches["ma_st_vwap_pullback_long"]
        self.assertEqual(plan.side, "LONG")
        self.assertGreater(plan.entry, plan.stop_loss)
        self.assertAlmostEqual(
            plan.take_profit_1,
            plan.entry + 1.5 * plan.risk_per_unit,
        )

        class FakeMarketData:
            def live_products(self) -> list[Product]:
                return [Product("BTCUSD", "perpetual")]

            def ohlcv_candles(self, symbol: str, now: int) -> list[MarketCandle]:
                self.assert_request(symbol, now)
                return candles

            @staticmethod
            def assert_request(symbol: str, now: int) -> None:
                if symbol != "BTCUSD" or now <= 0:
                    raise AssertionError("Unexpected product or candle request time")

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
            try:
                signals = scanner.scan(defer_notifications=True)
                pullback = [
                    signal
                    for signal in signals
                    if signal.setup == "ma_st_vwap_pullback_long"
                ]
                self.assertEqual(len(pullback), 1)
                self.assertIsNotNone(pullback[0].plan)
            finally:
                store.close()

    def test_bearish_pullback_produces_a_mirrored_short_trade_plan(self) -> None:
        rng = random.Random(4)
        level = rng.uniform(100, 1000)
        drift = rng.uniform(0.0004, 0.003)
        amplitude = rng.uniform(0.001, 0.02)
        phase = rng.random() * 6.28
        closes = [
            level
            * (
                1
                - drift * index
                + amplitude
                * math.sin(index * rng.uniform(0.25, 1.0) + phase)
            )
            for index in range(120)
        ]
        candles = []
        for index, close in enumerate(closes):
            previous_close = closes[index - 1] if index else close
            candles.append(
                MarketCandle(
                    1_764_000_000 + index * 900,
                    previous_close,
                    max(previous_close, close) * 1.002,
                    min(previous_close, close) * 0.998,
                    close,
                    rng.uniform(100, 1000),
                )
            )
        last = candles[-1]
        candles[-1] = MarketCandle(
            last.timestamp,
            last.open,
            max(last.high, last.close * 1.01),
            min(last.low, last.close * 0.999),
            last.close,
            last.volume,
        )

        result = evaluate_strategy(candles)

        plan = result.matches["ma_st_vwap_pullback_short"]
        self.assertEqual(plan.side, "SHORT")
        self.assertGreater(plan.stop_loss, plan.entry)
        self.assertAlmostEqual(
            plan.take_profit_1,
            plan.entry - 1.5 * plan.risk_per_unit,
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
        self.assertEqual(_next_scan_at("1h", 3600), 3600)
        self.assertEqual(_next_scan_at("1h", 3660), 7200)
        self.assertEqual(_next_scan_at("1d", 86400), 86400)

    def test_15m_scanning_is_disabled_and_default_is_hourly_and_daily(self) -> None:
        with (
            patch("scanner.load_environment_file"),
            patch.dict("os.environ", {"BINANCE_ENABLED": "false"}, clear=True),
        ):
            with self.assertRaisesRegex(ValueError, "handled by delta-scanner-15m"):
                create_scanner(dry_run=True, timeframes=("15m",))

        with (
            patch("scanner.load_environment_file"),
            patch("scanner.AlertStore"),
            patch.dict("os.environ", {"BINANCE_ENABLED": "false"}, clear=True),
        ):
            scanner, stores = create_scanner(dry_run=True)
        try:
            self.assertEqual(
                {item.timeframe for item in scanner.scanners},
                {"1h", "1d"},
            )
        finally:
            stores.close()

    def test_cli_rejects_15m_timeframe(self) -> None:
        with patch("sys.argv", ["main.py", "--timeframe", "15m"]):
            with self.assertRaises(SystemExit):
                parse_args()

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
            self.assertFalse(store.is_active("BTC-USDT", "overbought_bullish"))

            signal = Signal(
                product=Product("BTC-USDT", "perpetual"),
                setup="overbought_bullish",
                candle_time=900,
                indicators=Indicators(75, 2, 1, 101, 100),
            )
            strategy_signal = Signal(
                product=signal.product,
                setup="ma_st_vwap_pullback_long",
                candle_time=900,
                indicators=signal.indicators,
            )
            store.set_active([signal, strategy_signal])
            self.assertTrue(store.is_active("BTC-USDT", "overbought_bullish"))
            self.assertTrue(
                store.is_active("BTC-USDT", "ma_st_vwap_pullback_long")
            )
            store.close()

            reopened = AlertStore(path)
            self.assertTrue(reopened.is_active("BTC-USDT", "overbought_bullish"))
            self.assertTrue(
                reopened.is_active("BTC-USDT", "ma_st_vwap_pullback_long")
            )
            reopened.set_inactive("BTC-USDT", "overbought_bullish")
            self.assertFalse(reopened.is_active("BTC-USDT", "overbought_bullish"))
            self.assertTrue(
                reopened.is_active("BTC-USDT", "ma_st_vwap_pullback_long")
            )
            reopened.close()

    def test_strategy_alert_includes_trade_plan_and_exit_guidance(self) -> None:
        signal = Signal(
            product=Product("BTC-USDT", "perpetual"),
            setup="ma_st_vwap_pullback_long",
            candle_time=900,
            indicators=Indicators(60, 2, 1, 101, 100),
            plan=TradePlan(
                side="LONG",
                mode="pullback",
                entry=101,
                stop_loss=99,
                risk_per_unit=2,
                take_profit_1=104,
                ema9=100,
                ema26=98,
                ema50=95,
                supertrend10=95,
                supertrend20=92,
                session_vwap=99,
                atr14=4,
                rsi=60,
                macd=2,
                macd_signal=1,
                pvt=10,
                pvt_ema10=9,
            ),
        )

        message = _format_messages([signal])[0][0]

        self.assertIn("MA/ST/VWAP pullback LONG", message)
        self.assertIn("Entry 101 | SL 99 (2 risk/unit) | TP1 104", message)
        self.assertIn("breakeven plus fees", message)
        self.assertIn("RSI > 75 and EMA9 crosses below EMA26", message)

    def test_telegram_messages_stay_below_limit_and_keep_signal_batches(self) -> None:
        signals = [
            Signal(
                product=Product(f"PRODUCT{index}", "perpetual"),
                setup="overbought_bullish",
                candle_time=900,
                indicators=Indicators(75, 2, 1, 101, 100),
            )
            for index in range(40)
        ]

        messages = _format_messages(signals)

        self.assertGreater(len(messages), 1)
        self.assertTrue(all(len(message) <= 3500 for message, _ in messages))
        self.assertTrue(
            all(
                message.startswith(
                    "DS | Delta Exchange | 15-minute signals (completed candle)\n\n"
                )
                for message, _ in messages
            )
        )
        self.assertEqual(sum(len(batch) for _, batch in messages), len(signals))

    def test_messages_are_grouped_by_exchange_and_timeframe(self) -> None:
        signals = [
            Signal(
                product=Product("BULLUSD", "perpetual"),
                setup="overbought_bullish",
                candle_time=900,
                indicators=Indicators(75, 2, 1, 101, 100),
            ),
            Signal(
                product=Product("BEARUSD", "perpetual"),
                setup="oversold_bearish",
                candle_time=900,
                indicators=Indicators(25, -2, -1, 99, 100),
            ),
            Signal(
                product=Product("BINGX-BULL", "perpetual"),
                setup="overbought_bullish",
                candle_time=900,
                indicators=Indicators(75, 2, 1, 101, 100),
                exchange="BingX",
            ),
        ]

        messages = _format_messages(signals)

        self.assertEqual(len(messages), 2)
        self.assertTrue(
            messages[0][0].startswith(
                "DS | Delta Exchange | 15-minute signals (completed candle)"
            )
        )
        self.assertIn("BULLUSD: RSI > 70 and bullish MACD", messages[0][0])
        self.assertIn("BEARUSD: RSI < 30 and bearish MACD", messages[0][0])
        self.assertIn("Candle close: 1970-01-01 06:00 IST", messages[0][0])
        self.assertTrue(
            messages[1][0].startswith(
                "DS | BingX | 15-minute signals (completed candle)"
            )
        )
        self.assertIn("BINGX-BULL: RSI > 70 and bullish MACD", messages[1][0])
        self.assertNotIn("BEARUSD", messages[1][0])

    def test_daily_message_shows_candle_close_time(self) -> None:
        signal = Signal(
            product=Product("BTC-USDT", "perpetual"),
            setup="overbought_bullish",
            candle_time=0,
            indicators=Indicators(75, 2, 1, 101, 100),
            timeframe="1d",
        )

        message = _format_messages([signal])[0][0]

        self.assertIn("Candle close: 1970-01-02 05:30 IST", message)

    def test_signals_are_grouped_by_exchange_and_timeframe(self) -> None:
        signals = [
            Signal(
                Product("BTCUSD", "perpetual"),
                "overbought_bullish",
                900,
                Indicators(75, 2, 1, 101, 100),
                timeframe="15m",
            ),
            Signal(
                Product("XRPUSDT", "perpetual"),
                "oversold_bearish",
                900,
                Indicators(25, -2, -1, 99, 100),
                exchange="Binance USD-M Futures",
                timeframe="15m",
            ),
            Signal(
                Product("ETH-USDT", "perpetual"),
                "overbought_bullish",
                3600,
                Indicators(75, 2, 1, 101, 100),
                exchange="BingX",
                timeframe="1h",
            ),
            Signal(
                Product("SOLUSD", "perpetual"),
                "oversold_bearish",
                86400,
                Indicators(25, -2, -1, 99, 100),
                timeframe="1d",
            ),
        ]

        messages = _format_messages(signals)

        self.assertEqual(len(messages), 4)
        self.assertTrue(messages[0][0].startswith("DS | Delta Exchange | 15-minute"))
        self.assertTrue(messages[1][0].startswith("DS | Binance USD-M Futures | 15-minute"))
        self.assertIn("XRPUSDT:", messages[1][0])
        self.assertTrue(messages[2][0].startswith("DS | BingX | 1-hour"))
        self.assertIn("ETH-USDT:", messages[2][0])
        self.assertTrue(messages[3][0].startswith("DS | Delta Exchange | daily"))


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

    def test_sends_exchange_and_timeframe_grouped_messages(self) -> None:
        class FakeTelegram:
            def __init__(self) -> None:
                self.messages: list[str] = []

            def send(self, message: str) -> None:
                self.messages.append(message)

        class FakeStore:
            def __init__(self) -> None:
                self.active: list[Signal] = []

            def set_active(self, signals: list[Signal]) -> None:
                self.active.extend(signals)

        class FakeScanner:
            def __init__(
                self,
                exchange: str,
                telegram: FakeTelegram,
                signal: Signal,
            ) -> None:
                self.exchange = exchange
                self.timeframe = signal.timeframe
                self.telegram = telegram
                self.dry_run = False
                self.store = FakeStore()
                self.signal = signal
                self.last_scan_complete = False
                self.last_scan_matched = False
                self.last_no_match_reason = ""

            def scan(self, defer_notifications: bool = False) -> list[Signal]:
                if not defer_notifications:
                    raise AssertionError("signals should be collected before sending")
                self.last_scan_complete = True
                self.last_scan_matched = True
                self.last_no_match_reason = ""
                return [self.signal]

        telegram = FakeTelegram()
        delta_signal = Signal(
            Product("BTCUSD", "perpetual"),
            "overbought_bullish",
            900,
            Indicators(75, 2, 1, 101, 100),
            "Delta Exchange",
        )
        bingx_signal = Signal(
            Product("ETH-USDT", "perpetual"),
            "oversold_bearish",
            900,
            Indicators(25, -2, -1, 99, 100),
            "BingX",
        )
        scanners = [
            FakeScanner("Delta Exchange", telegram, delta_signal),
            FakeScanner("BingX", telegram, bingx_signal),
        ]

        MultiExchangeScanner(scanners).scan()

        self.assertEqual(len(telegram.messages), 2)
        self.assertTrue(telegram.messages[0].startswith("DS | Delta Exchange | 15-minute"))
        self.assertIn("BTCUSD:", telegram.messages[0])
        self.assertIn("bullish", telegram.messages[0])
        self.assertTrue(telegram.messages[1].startswith("DS | BingX | 15-minute"))
        self.assertIn("ETH-USDT:", telegram.messages[1])
        self.assertIn("bearish", telegram.messages[1])
        self.assertEqual(scanners[0].store.active, [delta_signal])
        self.assertEqual(scanners[1].store.active, [bingx_signal])

    def test_no_match_diagnostics_are_not_sent(self) -> None:
        class FakeTelegram:
            def __init__(self) -> None:
                self.messages: list[str] = []

            def send(self, message: str) -> None:
                self.messages.append(message)

        class FakeScanner:
            def __init__(self, exchange: str, timeframe: str, telegram: FakeTelegram) -> None:
                self.exchange = exchange
                self.timeframe = timeframe
                self.telegram = telegram
                self.dry_run = False
                self.store = None
                self.last_scan_complete = False
                self.last_scan_matched = False
                self.last_no_match_reason = ""

            def scan(self, defer_notifications: bool = False) -> list[Signal]:
                if not defer_notifications:
                    raise AssertionError("signals should be collected before sending")
                self.last_scan_complete = True
                self.last_no_match_reason = "Checked 1 completed symbol; RSI was not extreme."
                return []

        telegram = FakeTelegram()
        scanners = [
            FakeScanner(exchange, timeframe, telegram)
            for timeframe in ("15m", "1h", "1d")
            for exchange in ("Delta Exchange", "BingX")
        ]

        MultiExchangeScanner(scanners).scan()

        self.assertEqual(telegram.messages, [])


class ScannerTests(unittest.TestCase):
    def test_complete_no_match_scan_records_symbol_specific_reasons(self) -> None:
        class FakeMarketData:
            def live_products(self) -> list[Product]:
                return [Product("FLATUSD", "perpetual")]

            def ohlcv_candles(self, symbol: str, now: int) -> list[MarketCandle]:
                if symbol != "FLATUSD" or now <= 0:
                    raise AssertionError("Unexpected product or candle request time")
                return [
                    MarketCandle(index * 900, 100, 100, 100, 100, 100)
                    for index in range(MIN_CANDLES)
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

            try:
                self.assertEqual(scanner.scan(defer_notifications=True), [])
                self.assertTrue(scanner.last_scan_complete)
                self.assertFalse(scanner.last_scan_matched)
                self.assertEqual(
                    scanner.last_no_match_reason,
                    "Checked 1 completed symbol; none met the existing RSI/MACD "
                    "setup or any MA/ST/VWAP setup. FLATUSD: bullish blocked by RSI "
                    "50 is not > 70, MACD 0 "
                    "is not > signal 0, Close 100 is not > EMA50 100; bearish "
                    "blocked by RSI 50 is not < 30, MACD 0 is not < signal 0, "
                    "Close 100 is not < EMA50 100",
                )
            finally:
                store.close()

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

    def test_alert_is_once_per_qualifying_episode(self) -> None:
        class FakeBingX:
            def live_products(self) -> list[Product]:
                return [Product("BTC-USDT", "perpetual")]

        class FakeTelegram:
            def __init__(self) -> None:
                self.messages: list[str] = []

            def send(self, message: str) -> None:
                self.messages.append(message)

        class FakeScanner(Scanner):
            result: ProductScan

            def _scan_product(self, product: Product, now: int) -> ProductScan:
                self.assert_scan_matches_requested_product(product, now)
                return self.result

            def assert_scan_matches_requested_product(
                self,
                product: Product,
                now: int,
            ) -> None:
                if product != self.result.product or now <= 0:
                    raise AssertionError("Unexpected product or scan time")

        with tempfile.TemporaryDirectory() as directory:
            store = AlertStore(Path(directory) / "state.sqlite3")
            telegram = FakeTelegram()
            scanner = FakeScanner(FakeBingX(), store, telegram)
            product = Product("BTC-USDT", "perpetual")
            indicators = Indicators(75, 2, 1, 101, 100)

            scanner.result = ProductScan(
                product, 900, indicators,
                {"overbought_bullish": True, "oversold_bearish": False},
            )
            scanner.scan()
            scanner.scan()
            self.assertEqual(len(telegram.messages), 1)

            scanner.result = ProductScan(
                product, 1800, indicators,
                {"overbought_bullish": False, "oversold_bearish": False},
            )
            scanner.scan()
            self.assertEqual(len(telegram.messages), 1)

            scanner.result = ProductScan(
                product, 2700, indicators,
                {"overbought_bullish": True, "oversold_bearish": False},
            )
            scanner.scan()
            self.assertEqual(len(telegram.messages), 2)
            store.close()


if __name__ == "__main__":
    unittest.main()
