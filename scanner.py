from __future__ import annotations

import csv
import io
import json
import logging
import math
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

LOGGER = logging.getLogger("bingx_scanner")
INTERVAL_SECONDS = 15 * 60
CANDLE_COUNT = 120
CANDLE_REQUEST_COUNT = CANDLE_COUNT + 1
MIN_CANDLES = 50
MACD_FAST_PERIOD = 12
MACD_SLOW_PERIOD = 26
MACD_SIGNAL_PERIOD = 9
RSI_PERIOD = 14
DEFAULT_BINGX_READER_PROXY_URL = "https://r.jina.ai/http://open-api.bingx.com"
IST_TIMEZONE = timezone(timedelta(hours=5, minutes=30), name="IST")
TIMEFRAME_SECONDS = {
    "15m": INTERVAL_SECONDS,
    "1h": 60 * 60,
    "1d": 24 * 60 * 60,
}
TIMEFRAME_LABELS = {"15m": "15-minute", "1h": "1-hour", "1d": "daily"}
ACTIVE_TIMEFRAMES = ("15m", "1h", "1d")
TIMEFRAME_SYMBOL_ENV = {
    ("delta", "15m"): "DELTA_15M_SYMBOLS",
    ("delta", "1h"): "DELTA_1H_SYMBOLS",
    ("delta", "1d"): "DELTA_1D_SYMBOLS",
    ("bingx", "15m"): "BINGX_15M_SYMBOLS",
    ("bingx", "1h"): "BINGX_1H_SYMBOLS",
    ("bingx", "1d"): "BINGX_1D_SYMBOLS",
    ("binance", "15m"): "BINANCE_15M_SYMBOLS",
    ("binance", "1h"): "BINANCE_1H_SYMBOLS",
    ("binance", "1d"): "BINANCE_1D_SYMBOLS",
}
GOOGLE_SHEET_CSV_URL_DEFAULT = (
    "https://docs.google.com/spreadsheets/d/"
    "17UN3-QGibe42Uin-UuehGyQFj2qw9AiIBxa9dF3oqxE/"
    "gviz/tq?tqx=out:csv&sheet=Symbol_Database"
)
_sheet_symbol_cache: dict[str, tuple[float, dict[str, set[str]]]] = {}


def _normalized_header(value: str) -> str:
    return value.strip().lower().replace(" ", "_").replace("-", "_")


def _is_active(value: str) -> bool:
    return value.strip().lower() in {"true", "yes", "1", "active", "checked", "y"}


def _google_sheet_symbol_config() -> dict[str, set[str]]:
    now = time.time()
    url = os.environ.get(
        "GOOGLE_SHEET_CSV_URL",
        GOOGLE_SHEET_CSV_URL_DEFAULT,
    ).strip()

    cached = _sheet_symbol_cache.get("symbols")
    if cached and now - cached[0] < 30:
        return cached[1]

    request = Request(url, headers={"User-Agent": "delta-scanner/1.0"})
    try:
        with urlopen(request, timeout=15) as response:
            text = response.read().decode("utf-8-sig")
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        LOGGER.warning("Could not refresh symbols from Google Sheet: %s", exc)
        return {}

    config: dict[str, set[str]] = {}
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        _sheet_symbol_cache["symbols"] = (now, config)
        return config
    

    first_row = [cell.strip() for cell in rows[0]]
    env_names = set(TIMEFRAME_SYMBOL_ENV.values())

    if len(first_row) == 1 and "=" in first_row[0]:
        for row in rows:
            if not row or "=" not in row[0]:
                continue
            name, value = row[0].split("=", 1)
            name = name.strip()
            if name in env_names:
                config[name] = {
                    symbol.strip().upper()
                    for symbol in value.split(",")
                    if symbol.strip()
                }
    elif any(header.lower().replace("_", " ").replace("-", " ") in {
        "source key", "exchange", "timeframe", "symbol"
    } for header in first_row):
        headers = {_normalized_header(header): index for index, header in enumerate(first_row)}
        source_key_index = headers.get("source_key")
        exchange_index = headers.get("exchange")
        timeframe_index = headers.get("timeframe")
        symbol_index = headers.get("symbol")
        active_index = headers.get("is_active")

        for row in rows[1:]:
            if active_index is not None and active_index < len(row) and not _is_active(row[active_index]):
                continue

            source_key = (
                row[source_key_index].strip()
                if source_key_index is not None and source_key_index < len(row)
                else ""
            )
            if not source_key and exchange_index is not None and timeframe_index is not None:
                exchange = row[exchange_index].strip().upper() if exchange_index < len(row) else ""
                timeframe = row[timeframe_index].strip().lower() if timeframe_index < len(row) else ""
                exchange_name = (
                    "DELTA" if exchange.startswith("DELTA")
                    else "BINGX" if exchange.startswith("BINGX")
                    else "BINANCE" if exchange.startswith("BINANCE")
                    else ""
                )
                if exchange_name and timeframe in {"15m", "1h", "1d"}:
                    source_key = f"{exchange_name}_{timeframe.replace('m', 'M').replace('h', 'H').replace('d', 'D')}_SYMBOLS"

            if source_key not in env_names or symbol_index is None or symbol_index >= len(row):
                continue
            symbol = row[symbol_index].strip()
            if symbol:
                config.setdefault(source_key, set()).add(symbol.upper())

    _sheet_symbol_cache["symbols"] = (now, config)
    return config


def _ema(values: list[float], period: int) -> list[float | None]:
    result: list[float | None] = [None] * len(values)
    if len(values) < period:
        return result

    current = sum(values[:period]) / period
    result[period - 1] = current
    multiplier = 2 / (period + 1)
    for index in range(period, len(values)):
        current += (values[index] - current) * multiplier
        result[index] = current
    return result


def _macd_histogram(closes: list[float]) -> list[float | None]:
    fast = _ema(closes, MACD_FAST_PERIOD)
    slow = _ema(closes, MACD_SLOW_PERIOD)
    macd_values = [
        fast_value - slow_value
        if fast_value is not None and slow_value is not None
        else None
        for fast_value, slow_value in zip(fast, slow)
    ]
    first_valid = next(
        (index for index, value in enumerate(macd_values) if value is not None),
        len(macd_values),
    )
    signal_values = _ema(
        [value for value in macd_values if value is not None],
        MACD_SIGNAL_PERIOD,
    )
    histogram: list[float | None] = [None] * len(closes)
    for offset, signal in enumerate(signal_values):
        index = first_valid + offset
        macd = macd_values[index]
        if macd is not None and signal is not None:
            histogram[index] = macd - signal
    return histogram


def _rsi(closes: list[float]) -> float:
    if len(closes) <= RSI_PERIOD:
        raise ValueError(f"At least {RSI_PERIOD + 1} closes are required for RSI")

    changes = [
        current - previous
        for previous, current in zip(closes, closes[1:])
    ]
    average_gain = sum(max(change, 0.0) for change in changes[:RSI_PERIOD]) / RSI_PERIOD
    average_loss = sum(max(-change, 0.0) for change in changes[:RSI_PERIOD]) / RSI_PERIOD
    for change in changes[RSI_PERIOD:]:
        average_gain = (
            average_gain * (RSI_PERIOD - 1) + max(change, 0.0)
        ) / RSI_PERIOD
        average_loss = (
            average_loss * (RSI_PERIOD - 1) + max(-change, 0.0)
        ) / RSI_PERIOD

    if average_gain == 0 and average_loss == 0:
        return 50.0
    if average_loss == 0:
        return 100.0
    if average_gain == 0:
        return 0.0
    relative_strength = average_gain / average_loss
    return 100 - 100 / (1 + relative_strength)


def _matching_macd_setups(
    histogram: list[float | None],
) -> dict[str, bool]:
    recent = histogram[-3:]
    if len(recent) < 3 or any(value is None for value in recent):
        return {"macd_bullish": False, "macd_bearish": False}
    current, previous, two_back = (float(value) for value in reversed(recent))
    return {
        "macd_bullish": (
            current > previous
            and previous < two_back
        ),
        "macd_bearish": (
            current < previous
            and previous > two_back
        ),
    }


def _matching_rsi_setups(rsi: float) -> dict[str, bool]:
    return {
        "rsi_sell": rsi > 70,
        "rsi_buy": rsi < 30,
    }


def _configured_symbols(
    exchange: str,
    timeframe: str,
    legacy_name: str,
) -> set[str] | None:
    variable = TIMEFRAME_SYMBOL_ENV[(exchange, timeframe)]
    sheet_config = _google_sheet_symbol_config()
    if variable in sheet_config:
        return sheet_config[variable]

    if exchange == "binance":
        bingx_variable = TIMEFRAME_SYMBOL_ENV[("bingx", timeframe)]
        bingx_symbols = sheet_config.get(bingx_variable, set())
        mapped_symbols = {
            symbol.replace("-", "")
            for symbol in bingx_symbols
            if symbol.endswith("-USDT") and symbol.count("-") == 1
        }
        if mapped_symbols:
            return mapped_symbols

    LOGGER.warning(
        "Google Sheet did not provide an active list for %s; no contracts will be scanned",
        variable,
    )
    return None


class MarketDataApiError(RuntimeError):
    pass


class TelegramError(RuntimeError):
    pass


def load_environment_file(path: Path | None = None) -> None:
    env_path = path or Path(__file__).with_name(".env")
    if not env_path.exists():
        return

    for line_number, raw_line in enumerate(
        env_path.read_text(encoding="utf-8").splitlines(),
        start=1,
    ):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ValueError(f"Invalid .env entry on line {line_number}")

        name, value = line.split("=", 1)
        name = name.strip()
        value = value.strip()
        if not name or not name.replace("_", "").isalnum():
            raise ValueError(f"Invalid .env variable name on line {line_number}")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        os.environ.setdefault(name, value)


@dataclass(frozen=True)
class Product:
    symbol: str
    contract_type: str


@dataclass(frozen=True)
class MarketCandle:
    timestamp: int
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class ProductScan:
    product: Product
    candle_time: int
    histogram: tuple[float, ...]
    rsi: float
    matches: dict[str, bool]


@dataclass(frozen=True)
class Signal:
    product: Product
    setup: str
    candle_time: int
    histogram: float
    rsi: float
    exchange: str
    timeframe: str


def _market_candle(
    exchange: str,
    symbol: str,
    timestamp: int,
    values: tuple[Any, Any, Any, Any, Any],
) -> MarketCandle:
    try:
        open_price, high, low, close, volume = (
            float(value) for value in values
        )
    except (OverflowError, TypeError, ValueError) as exc:
        raise MarketDataApiError(
            f"{exchange} returned a malformed candle for {symbol}"
        ) from exc
    prices = (open_price, high, low, close)
    if (
        not all(math.isfinite(value) for value in (*prices, volume))
        or min(prices) <= 0
        or high < max(open_price, close, low)
        or low > min(open_price, close, high)
        or volume < 0
    ):
        raise MarketDataApiError(
            f"{exchange} returned an invalid OHLCV candle for {symbol}"
        )
    return MarketCandle(timestamp, open_price, high, low, close, volume)


class BingXClient:
    def __init__(
        self,
        base_url: str,
        timeout: int = 20,
        timeframe: str = "15m",
        reader_proxy_url: str | None = None,
    ) -> None:
        if timeframe not in TIMEFRAME_SECONDS:
            raise ValueError(f"Unsupported timeframe: {timeframe}")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.timeframe = timeframe
        self.interval_seconds = TIMEFRAME_SECONDS[timeframe]
        self.reader_proxy_url = reader_proxy_url.rstrip("/") if reader_proxy_url else None
        self._reader_proxy_active = False

    def _read_url(self, url: str, via_reader_proxy: bool = False) -> bytes:
        request = Request(
            url,
            headers={
                "Accept": "text/plain" if via_reader_proxy else "application/json",
                "User-Agent": "delta-scanner/1.0",
            },
        )
        with urlopen(request, timeout=self.timeout) as response:
            return response.read()

    def _get_json(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        query = urlencode(params)
        query_string = f"?{query}" if query else ""
        direct_url = f"{self.base_url}{path}{query_string}"
        reader_url = (
            f"{self.reader_proxy_url}{path}{query_string}"
            if self.reader_proxy_url
            else None
        )
        via_reader_proxy = self._reader_proxy_active

        try:
            if via_reader_proxy and reader_url is not None:
                try:
                    body = self._read_url(reader_url, via_reader_proxy=True)
                except (HTTPError, URLError, TimeoutError, OSError) as proxy_exc:
                    try:
                        body = self._read_url(direct_url)
                    except HTTPError as direct_exc:
                        raise MarketDataApiError(
                            f"BingX reader proxy and direct API requests failed for "
                            f"{path}: proxy HTTP {proxy_exc.code}; direct HTTP "
                            f"{direct_exc.code}"
                        ) from direct_exc
                    except (URLError, TimeoutError, OSError) as direct_exc:
                        raise MarketDataApiError(
                            f"BingX reader proxy and direct API requests failed for "
                            f"{path}: {proxy_exc}; {direct_exc}"
                        ) from direct_exc
                    self._reader_proxy_active = False
                    via_reader_proxy = False
            else:
                via_reader_proxy = False
                try:
                    body = self._read_url(direct_url)
                except HTTPError as exc:
                    raise MarketDataApiError(
                        f"BingX API returned HTTP {exc.code} for {path}"
                    ) from exc
                except (URLError, TimeoutError, OSError) as direct_exc:
                    if reader_url is None:
                        raise MarketDataApiError(
                            f"BingX API request failed for {path}: {direct_exc}"
                        ) from direct_exc
                    try:
                        body = self._read_url(reader_url, via_reader_proxy=True)
                    except HTTPError as proxy_exc:
                        raise MarketDataApiError(
                            f"BingX direct request failed for {path}: {direct_exc}; "
                            f"reader proxy returned HTTP {proxy_exc.code}"
                        ) from proxy_exc
                    except (URLError, TimeoutError, OSError) as proxy_exc:
                        raise MarketDataApiError(
                            f"BingX direct and reader proxy requests failed for "
                            f"{path}: {direct_exc}; {proxy_exc}"
                        ) from proxy_exc
                    self._reader_proxy_active = True
                    via_reader_proxy = True
        except HTTPError as exc:
            raise MarketDataApiError(f"BingX API returned HTTP {exc.code} for {path}") from exc

        try:
            response_text = body.decode("utf-8")
            if via_reader_proxy:
                marker = "Markdown Content:"
                _, found, response_text = response_text.partition(marker)
                if not found:
                    raise MarketDataApiError(
                        f"BingX reader proxy returned an unrecognized response for {path}"
                    )
                response_text = response_text.strip()
            payload = json.loads(response_text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MarketDataApiError(f"BingX API returned invalid JSON for {path}") from exc
        if not isinstance(payload, dict) or payload.get("code") != 0:
            code = payload.get("code") if isinstance(payload, dict) else None
            message = payload.get("msg") if isinstance(payload, dict) else None
            raise MarketDataApiError(
                f"BingX API reported failure for {path}: code={code}, message={message}"
            )
        return payload

    def live_products(self) -> list[Product]:
        payload = self._get_json("/openApi/swap/v2/quote/contracts", {})
        rows = payload.get("data")
        if not isinstance(rows, list):
            raise MarketDataApiError("BingX contract response did not contain a data list")

        configured_symbols = _configured_symbols("bingx", self.timeframe, "BINGX_SYMBOLS")
        if configured_symbols is None:
            return []
        products = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            symbol = row.get("symbol")
            if (
                row.get("status") == 1
                and isinstance(symbol, str)
                and symbol
                and (not configured_symbols or symbol.upper() in configured_symbols)
            ):
                products.append(Product(symbol=symbol, contract_type="perpetual"))
        if configured_symbols:
            live_symbols = {product.symbol.upper() for product in products}
            unavailable_symbols = configured_symbols - live_symbols
            if unavailable_symbols:
                LOGGER.warning(
                    "Configured BingX symbols are not active perpetuals: %s",
                    ", ".join(sorted(unavailable_symbols)),
                )
        return products

    def candles(self, symbol: str, now: int) -> list[tuple[int, float]]:
        return [
            (candle.timestamp, candle.close)
            for candle in self.ohlcv_candles(symbol, now)
        ]

    def ohlcv_candles(self, symbol: str, now: int) -> list[MarketCandle]:
        payload = self._get_json(
            "/openApi/swap/v2/quote/klines",
            {
                "symbol": symbol,
                "interval": self.timeframe,
                "limit": CANDLE_REQUEST_COUNT,
            },
        )
        rows = payload.get("data")
        if not isinstance(rows, list):
            raise MarketDataApiError(
                f"BingX candle response for {symbol} did not contain a data list"
            )

        candles: dict[int, MarketCandle] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                candle_time_ms = int(row["time"])
                candle = _market_candle(
                    "BingX",
                    symbol,
                    candle_time_ms // 1000,
                    (
                        row["open"],
                        row["high"],
                        row["low"],
                        row["close"],
                        row["volume"],
                    ),
                )
            except (KeyError, OverflowError, TypeError, ValueError) as exc:
                raise MarketDataApiError(
                    f"BingX returned a malformed candle for {symbol}"
                ) from exc
            if (
                candle_time_ms + self.interval_seconds * 1000 <= now * 1000
            ):
                candles[candle.timestamp] = candle

        return sorted(candles.values(), key=lambda candle: candle.timestamp)[
            -CANDLE_COUNT:
        ]


class DeltaExchangeClient:
    def __init__(
        self,
        base_url: str,
        timeout: int = 20,
        timeframe: str = "15m",
    ) -> None:
        if timeframe not in TIMEFRAME_SECONDS:
            raise ValueError(f"Unsupported timeframe: {timeframe}")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.timeframe = timeframe
        self.interval_seconds = TIMEFRAME_SECONDS[timeframe]

    def _get_json(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        if params:
            url += f"?{urlencode(params)}"
        request = Request(url, headers={"Accept": "application/json"})
        try:
            with urlopen(request, timeout=self.timeout) as response:
                body = response.read()
        except HTTPError as exc:
            raise MarketDataApiError(f"Delta Exchange API returned HTTP {exc.code} for {path}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise MarketDataApiError(f"Delta Exchange API request failed for {path}: {exc}") from exc

        try:
            payload = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MarketDataApiError(f"Delta Exchange API returned invalid JSON for {path}") from exc
        if not isinstance(payload, dict) or payload.get("success") is not True:
            error = payload.get("error") if isinstance(payload, dict) else None
            raise MarketDataApiError(
                f"Delta Exchange API reported failure for {path}: {error}"
            )
        return payload

    def live_products(self) -> list[Product]:
        payload = self._get_json("/v2/products", {})
        rows = payload.get("result")
        if not isinstance(rows, list):
            raise MarketDataApiError("Delta Exchange product response did not contain a result list")

        configured_symbols = _configured_symbols("delta", self.timeframe, "DELTA_SYMBOLS")
        if configured_symbols is None:
            return []
        products = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            symbol = row.get("symbol")
            if (
                isinstance(symbol, str)
                and symbol
                and (not configured_symbols or symbol.upper() in configured_symbols)
                and row.get("contract_type") == "perpetual_futures"
                and row.get("state") == "live"
                and row.get("trading_status") == "operational"
            ):
                products.append(Product(symbol=symbol, contract_type="perpetual"))
        if configured_symbols:
            live_symbols = {product.symbol.upper() for product in products}
            unavailable_symbols = configured_symbols - live_symbols
            if unavailable_symbols:
                LOGGER.warning(
                    "Configured Delta symbols are not live perpetuals: %s",
                    ", ".join(sorted(unavailable_symbols)),
                )
        return products

    def candles(self, symbol: str, now: int) -> list[tuple[int, float]]:
        return [
            (candle.timestamp, candle.close)
            for candle in self.ohlcv_candles(symbol, now)
        ]

    def ohlcv_candles(self, symbol: str, now: int) -> list[MarketCandle]:
        start = now - (CANDLE_REQUEST_COUNT * self.interval_seconds)
        payload = self._get_json(
            "/v2/history/candles",
            {
                "resolution": self.timeframe,
                "symbol": symbol,
                "start": start,
                "end": now,
            },
        )
        rows = payload.get("result")
        if not isinstance(rows, list):
            raise MarketDataApiError(
                f"Delta Exchange candle response for {symbol} did not contain a result list"
            )

        candles: dict[int, MarketCandle] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                candle_time = int(row["time"])
                candle = _market_candle(
                    "Delta Exchange",
                    symbol,
                    candle_time,
                    (
                        row["open"],
                        row["high"],
                        row["low"],
                        row["close"],
                        row["volume"],
                    ),
                )
            except (KeyError, OverflowError, TypeError, ValueError) as exc:
                raise MarketDataApiError(
                    f"Delta Exchange returned a malformed candle for {symbol}"
                ) from exc
            if candle_time + self.interval_seconds <= now:
                candles[candle_time] = candle

        return sorted(candles.values(), key=lambda candle: candle.timestamp)[
            -CANDLE_COUNT:
        ]


class BinanceUsdMFuturesClient:
    def __init__(
        self,
        base_url: str,
        timeout: int = 20,
        timeframe: str = "15m",
    ) -> None:
        if timeframe not in TIMEFRAME_SECONDS:
            raise ValueError(f"Unsupported timeframe: {timeframe}")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.timeframe = timeframe
        self.interval_seconds = TIMEFRAME_SECONDS[timeframe]

    def _get_json(self, path: str, params: dict[str, Any]) -> Any:
        url = f"{self.base_url}{path}"
        if params:
            url += f"?{urlencode(params)}"
        request = Request(
            url,
            headers={
                "Accept": "application/json",
                "User-Agent": "delta-scanner/1.0",
            },
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                body = response.read()
        except HTTPError as exc:
            raise MarketDataApiError(
                f"Binance USD-M API returned HTTP {exc.code} for {path}"
            ) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise MarketDataApiError(
                f"Binance USD-M API request failed for {path}: {exc}"
            ) from exc

        try:
            return json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MarketDataApiError(
                f"Binance USD-M API returned invalid JSON for {path}"
            ) from exc

    def live_products(self) -> list[Product]:
        payload = self._get_json("/fapi/v1/exchangeInfo", {})
        rows = payload.get("symbols") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise MarketDataApiError(
                "Binance USD-M exchange info did not contain a symbols list"
            )

        configured_symbols = _configured_symbols(
            "binance",
            self.timeframe,
            "BINANCE_SYMBOLS",
        )
        if configured_symbols is None:
            return []
        configured_symbols = {
            symbol.replace("-", "")
            for symbol in configured_symbols
        }

        products = [
            Product(symbol=row["symbol"], contract_type="perpetual")
            for row in rows
            if isinstance(row, dict)
            and isinstance(row.get("symbol"), str)
            and row["symbol"].upper() in configured_symbols
            and row.get("status") == "TRADING"
            and row.get("contractType") == "PERPETUAL"
            and row.get("quoteAsset") == "USDT"
        ]
        live_symbols = {product.symbol.upper() for product in products}
        unavailable_symbols = configured_symbols - live_symbols
        if unavailable_symbols:
            LOGGER.warning(
                "Configured Binance USD-M symbols are not active USDT perpetuals: %s",
                ", ".join(sorted(unavailable_symbols)),
            )
        return products

    def candles(self, symbol: str, now: int) -> list[tuple[int, float]]:
        return [
            (candle.timestamp, candle.close)
            for candle in self.ohlcv_candles(symbol, now)
        ]

    def ohlcv_candles(self, symbol: str, now: int) -> list[MarketCandle]:
        rows = self._get_json(
            "/fapi/v1/klines",
            {
                "symbol": symbol,
                "interval": self.timeframe,
                "limit": CANDLE_REQUEST_COUNT,
            },
        )
        if not isinstance(rows, list):
            raise MarketDataApiError(
                f"Binance USD-M candle response for {symbol} was not a list"
            )

        candles: dict[int, MarketCandle] = {}
        for row in rows:
            if not isinstance(row, list) or len(row) < 7:
                raise MarketDataApiError(
                    f"Binance USD-M returned a malformed candle for {symbol}"
                )
            try:
                open_time_ms = int(row[0])
                close_time_ms = int(row[6])
                candle = _market_candle(
                    "Binance USD-M Futures",
                    symbol,
                    open_time_ms // 1000,
                    (row[1], row[2], row[3], row[4], row[5]),
                )
            except (OverflowError, TypeError, ValueError) as exc:
                raise MarketDataApiError(
                    f"Binance USD-M returned a malformed candle for {symbol}"
                ) from exc
            if close_time_ms < now * 1000:
                candles[candle.timestamp] = candle

        return sorted(candles.values(), key=lambda candle: candle.timestamp)[
            -CANDLE_COUNT:
        ]


class TelegramClient:
    def __init__(self, bot_token: str, chat_id: str, timeout: int = 20) -> None:
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.timeout = timeout

    def _request(self, method: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"https://api.telegram.org/bot{self.bot_token}/{method}"
        body = None if data is None else json.dumps(data).encode("utf-8")
        request = Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"} if body else {},
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read())
        except HTTPError as exc:
            try:
                error_payload = json.loads(exc.read())
            except (UnicodeDecodeError, json.JSONDecodeError):
                error_payload = {}
            description = (
                error_payload.get("description")
                if isinstance(error_payload, dict)
                else None
            )
            detail = f": {description}" if isinstance(description, str) else ""
            raise TelegramError(
                f"Telegram {method} returned HTTP {exc.code}{detail}"
            ) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise TelegramError(
                f"Telegram {method} request failed ({type(exc).__name__})"
            ) from exc
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TelegramError(f"Telegram {method} returned invalid JSON") from exc

        if not isinstance(payload, dict) or payload.get("ok") is not True:
            description = payload.get("description", "unknown Telegram API error")
            raise TelegramError(f"Telegram {method} failed: {description}")
        return payload

    def send(self, message: str) -> None:
        payload = self._request(
            "sendMessage",
            {"chat_id": self.chat_id, "text": message, "disable_web_page_preview": True},
        )
        result = payload.get("result")
        if not isinstance(result, dict):
            raise TelegramError("Telegram sendMessage response omitted message details")
        chat = result.get("chat")
        message_id = result.get("message_id")
        chat_id = chat.get("id") if isinstance(chat, dict) else None
        if not isinstance(message_id, int) or not isinstance(chat_id, int):
            raise TelegramError("Telegram sendMessage response omitted message or chat ID")
        LOGGER.info(
            "Telegram accepted message_id=%d for chat_id=%d",
            message_id,
            chat_id,
        )

    def print_chat_ids(self) -> None:
        payload = self._request("getUpdates")
        updates = payload.get("result")
        if not isinstance(updates, list):
            raise TelegramError("Telegram getUpdates response omitted update details")
        chat_ids: set[str] = set()
        update_fields = (
            "message",
            "edited_message",
            "channel_post",
            "edited_channel_post",
            "my_chat_member",
            "chat_member",
        )
        for update in updates:
            if not isinstance(update, dict):
                continue
            for field_name in update_fields:
                event = update.get(field_name)
                chat = event.get("chat") if isinstance(event, dict) else None
                if isinstance(chat, dict) and "id" in chat:
                    chat_ids.add(str(chat["id"]))

        if not chat_ids:
            print(
                "No chat updates found. Send a new message or /start@YourBotUsername "
                "in the group, then run this command again."
            )
            return
        print("Telegram chat IDs:")
        for chat_id in sorted(chat_ids):
            print(chat_id)


class AlertStore:
    def __init__(self, database_path: Path) -> None:
        self.connection = sqlite3.connect(database_path)
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS active_alerts (
                symbol TEXT NOT NULL,
                setup TEXT NOT NULL,
                active INTEGER NOT NULL,
                PRIMARY KEY (symbol, setup)
            )
            """
        )
        self.connection.commit()

    def is_active(self, symbol: str, setup: str) -> bool:
        row = self.connection.execute(
            "SELECT active FROM active_alerts WHERE symbol = ? AND setup = ?",
            (symbol, setup),
        ).fetchone()
        return row is not None and row[0] == 1

    def set_inactive(self, symbol: str, setup: str) -> None:
        with self.connection:
            self.connection.execute(
                """
                INSERT INTO active_alerts (symbol, setup, active)
                VALUES (?, ?, 0)
                ON CONFLICT(symbol, setup) DO UPDATE SET active = 0
                """,
                (symbol, setup),
            )

    def set_active(self, symbol: str, setup: str) -> None:
        with self.connection:
            self.connection.execute(
                """
                INSERT INTO active_alerts (symbol, setup, active)
                VALUES (?, ?, 1)
                ON CONFLICT(symbol, setup) DO UPDATE SET active = 1
                """,
                (symbol, setup),
            )

    def close(self) -> None:
        self.connection.close()


def _format_messages(
    signals: list[Signal],
) -> list[tuple[str, list[Signal]]]:
    messages: list[tuple[str, list[Signal]]] = []
    for timeframe in ("15m", "1h", "1d"):
        for exchange in (
            "Delta Exchange",
            "BingX",
            "Binance USD-M Futures",
        ):
            matching = sorted(
                (
                    signal
                    for signal in signals
                    if signal.timeframe == timeframe and signal.exchange == exchange
                ),
                key=lambda signal: signal.product.symbol,
            )
            if not matching:
                continue
            macd_signals = [
                signal for signal in matching
                if signal.setup.startswith("macd_")
            ]
            if macd_signals:
                header = (
                    f"DS | {exchange} | {TIMEFRAME_LABELS[timeframe]} "
                    "MACD histogram signals"
                )
                current = header
                batch: list[Signal] = []
                for signal in macd_signals:
                    direction = (
                        "BULLISH"
                        if signal.setup == "macd_bullish"
                        else "BEARISH"
                    )
                    candle_at = datetime.fromtimestamp(
                        signal.candle_time + TIMEFRAME_SECONDS[timeframe],
                        IST_TIMEZONE,
                    ).strftime("%Y-%m-%d %H:%M IST")
                    entry = (
                        f"{signal.product.symbol}: MACD histogram {direction}\n"
                        f"Histogram: {signal.histogram:.8g}\n"
                        f"RSI(14): {signal.rsi:.2f}\n"
                        f"Candle close: {candle_at}"
                    )
                    if len(current) + len(entry) + 2 > 3500 and batch:
                        messages.append((current, batch))
                        current = header
                        batch = []
                    current += f"\n\n{entry}"
                    batch.append(signal)
                if batch:
                    messages.append((current, batch))

            for setup, direction in (
                ("rsi_sell", "Sell Signal"),
                ("rsi_buy", "Buy Signal"),
            ):
                rsi_signals = [
                    signal for signal in matching if signal.setup == setup
                ]
                if not rsi_signals:
                    continue
                header = (
                    f"DS | {exchange} | {TIMEFRAME_LABELS[timeframe]} RSI "
                    f"{direction}"
                )
                current = header
                batch = []
                for signal in rsi_signals:
                    candle_at = datetime.fromtimestamp(
                        signal.candle_time + TIMEFRAME_SECONDS[timeframe],
                        IST_TIMEZONE,
                    ).strftime("%Y-%m-%d %H:%M IST")
                    entry = (
                        f"{signal.product.symbol}: {direction}\n"
                        f"RSI(14): {signal.rsi:.2f}\n"
                        f"Candle close: {candle_at}"
                    )
                    if len(current) + len(entry) + 2 > 3500 and batch:
                        messages.append((current, batch))
                        current = header
                        batch = []
                    current += f"\n\n{entry}"
                    batch.append(signal)
                if batch:
                    messages.append((current, batch))
    return messages


def _no_match_reason(scans: list[ProductScan]) -> str:
    return (
        f"No MACD histogram reversal or RSI threshold signal among "
        f"{len(scans)} completed symbols."
    )


class Scanner:
    def __init__(
        self,
        market_data: BingXClient | DeltaExchangeClient | BinanceUsdMFuturesClient,
        store: AlertStore,
        telegram: TelegramClient | None,
        dry_run: bool = False,
        exchange: str = "Delta Exchange",
        timeframe: str = "15m",
    ) -> None:
        if timeframe not in TIMEFRAME_SECONDS:
            raise ValueError(f"Unsupported timeframe: {timeframe}")
        self.market_data = market_data
        self.store = store
        self.telegram = telegram
        self.dry_run = dry_run
        self.exchange = exchange
        self.timeframe = timeframe
        self.last_scan_complete = False
        self.last_scan_matched = False
        self.last_no_match_reason = ""

    def _scan_product(self, product: Product, now: int) -> ProductScan | None:
        candles = self.market_data.ohlcv_candles(product.symbol, now)
        if len(candles) < MIN_CANDLES:
            LOGGER.warning(
                "%s %s %s skipped: received %d completed candles; need at least %d",
                self.exchange,
                self.timeframe,
                product.symbol,
                len(candles),
                MIN_CANDLES,
            )
            return None

        closes = [candle.close for candle in candles]
        histogram = _macd_histogram(closes)
        rsi = _rsi(closes)
        latest = histogram[-5:]
        if len(latest) < 5 or any(value is None for value in latest):
            LOGGER.warning(
                "%s %s %s skipped: insufficient completed candles for MACD histogram",
                self.exchange,
                self.timeframe,
                product.symbol,
            )
            return None
        return ProductScan(
            product=product,
            candle_time=candles[-1].timestamp,
            histogram=tuple(float(value) for value in latest),
            rsi=rsi,
            matches={
                **_matching_macd_setups(histogram),
                **_matching_rsi_setups(rsi),
            },
        )

    def scan(self, defer_notifications: bool = False) -> list[Signal]:
        self.last_scan_complete = False
        self.last_scan_matched = False
        self.last_no_match_reason = ""
        products = self.market_data.live_products()
        if not products:
            LOGGER.warning(
                "%s %s returned no live perpetual contracts",
                self.exchange,
                self.timeframe,
            )
            return []

        LOGGER.info(
            "%s %s: checking %d live perpetual contracts: %s",
            self.exchange,
            self.timeframe,
            len(products),
            ", ".join(sorted(product.symbol for product in products)),
        )

        now = int(time.time())
        scans: list[ProductScan] = []
        failures = 0
        skipped = 0
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = {
                executor.submit(self._scan_product, product, now): product
                for product in products
            }
            for future in as_completed(futures):
                product = futures[future]
                try:
                    result = future.result()
                except MarketDataApiError as exc:
                    failures += 1
                    LOGGER.warning(
                        "%s %s candle scan failed: %s",
                        self.exchange,
                        product.symbol,
                        exc,
                    )
                    continue
                if result is not None:
                    scans.append(result)
                else:
                    skipped += 1

        if failures:
            LOGGER.warning(
                "%s %s: %d of %d contract candle requests failed; existing alerts "
                "for those products were left unchanged",
                self.exchange,
                self.timeframe,
                failures,
                len(products),
            )

        self.last_scan_matched = any(
            matched
            for result in scans
            for matched in result.matches.values()
        )
        self.last_scan_complete = failures == 0 and skipped == 0
        if self.last_scan_complete and not self.last_scan_matched:
            self.last_no_match_reason = _no_match_reason(scans)

        new_signals: list[Signal] = []
        for result in scans:
            for setup, matched in result.matches.items():
                if not matched:
                    self.store.set_inactive(result.product.symbol, setup)
                elif not self.store.is_active(result.product.symbol, setup):
                    new_signals.append(
                        Signal(
                            product=result.product,
                            setup=setup,
                            candle_time=result.candle_time,
                            histogram=result.histogram[-1],
                            rsi=result.rsi,
                            exchange=self.exchange,
                            timeframe=self.timeframe,
                        )
                    )

        if not new_signals:
            LOGGER.info(
                "%s %s scan complete: %d contracts checked, no new signals",
                self.exchange,
                self.timeframe,
                len(scans),
            )
            return []
        if defer_notifications:
            return new_signals
        if self.dry_run:
            print("\n\n".join(message for message, _ in _format_messages(new_signals)))
            LOGGER.info(
                "Dry run: %d new signals; no alerts or state changes",
                len(new_signals),
            )
            return new_signals
        if self.telegram is None:
            raise TelegramError("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID to send alerts")

        messages = _format_messages(new_signals)
        for message, batch in messages:
            self.telegram.send(message)
            for signal in batch:
                self.store.set_active(signal.product.symbol, signal.setup)
        LOGGER.info(
            "%s %s scan complete: %d contracts checked, sent %d signals",
            self.exchange,
            self.timeframe,
            len(scans),
            len(new_signals),
        )
        return new_signals


class ExchangeScanError(RuntimeError):
    pass


class MultiExchangeScanner:
    def __init__(self, scanners: list[Scanner]) -> None:
        self.scanners = scanners
        self.pending_pairs: set[tuple[str, str]] = set()
        self.last_incomplete_pairs: set[tuple[str, str]] = set()

    def scan(self, timeframes: set[str] | None = None) -> None:
        failures: list[str] = []
        new_signals: list[Signal] = []
        candidates = [
            scanner
            for scanner in self.scanners
            if timeframes is None or scanner.timeframe in timeframes
        ]
        pending_timeframes = {
            timeframe for _, timeframe in self.pending_pairs
        }
        selected_scanners = [
            scanner
            for scanner in candidates
            if scanner.timeframe not in pending_timeframes
            or (scanner.exchange, scanner.timeframe) in self.pending_pairs
        ]
        for scanner in selected_scanners:
            try:
                new_signals.extend(scanner.scan(defer_notifications=True))
            except (MarketDataApiError, TelegramError) as exc:
                failures.append(f"{scanner.exchange} {scanner.timeframe}: {exc}")
            if not scanner.last_scan_complete:
                LOGGER.warning(
                    "%s %s scan incomplete; queued for retry",
                    scanner.exchange,
                    scanner.timeframe,
                )

        selected_pairs = {
            (scanner.exchange, scanner.timeframe) for scanner in selected_scanners
        }
        self.pending_pairs.difference_update(selected_pairs)
        self.pending_pairs.update(
            (scanner.exchange, scanner.timeframe)
            for scanner in selected_scanners
            if not scanner.last_scan_complete
        )
        self.last_incomplete_pairs = set(self.pending_pairs)
        if new_signals:
            messages = _format_messages(new_signals)
            if selected_scanners[0].dry_run:
                print("\n\n".join(message for message, _ in messages))
                LOGGER.info(
                    "Dry run: %d new signals; no alerts or state changes",
                    len(new_signals),
                )
            else:
                telegram = selected_scanners[0].telegram
                if telegram is None:
                    raise TelegramError(
                        "Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID to send alerts"
                    )
                for message, batch in messages:
                    telegram.send(message)
                    for signal in batch:
                        matching_scanner = next(
                            scanner
                            for scanner in selected_scanners
                            if scanner.exchange == signal.exchange
                            and scanner.timeframe == signal.timeframe
                        )
                        matching_scanner.store.set_active(
                            signal.product.symbol,
                            signal.setup,
                        )
                LOGGER.info(
                    "Combined scan complete: sent %d signals in %d messages",
                    len(new_signals),
                    len(messages),
                )
        if failures:
            raise ExchangeScanError(
                "One or more exchange scans failed: " + "; ".join(failures)
            )

class AlertStoreCollection:
    def __init__(self, stores: list[AlertStore]) -> None:
        self.stores = stores

    def close(self) -> None:
        for store in self.stores:
            store.close()


def telegram_client_from_environment() -> TelegramClient:
    load_environment_file()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise TelegramError(
            "Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID; see README.md for setup"
        )
    return TelegramClient(token, chat_id)


def print_telegram_chat_ids() -> None:
    load_environment_file()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise TelegramError("Set TELEGRAM_BOT_TOKEN before requesting Telegram chat IDs")
    TelegramClient(token, "").print_chat_ids()


def create_scanner(
    dry_run: bool = False,
    timeframes: tuple[str, ...] | None = None,
) -> tuple[MultiExchangeScanner, AlertStoreCollection]:
    load_environment_file()
    telegram = None if dry_run else telegram_client_from_environment()
    selected_timeframes = timeframes or ACTIVE_TIMEFRAMES
    if any(timeframe not in TIMEFRAME_SECONDS for timeframe in selected_timeframes):
        raise ValueError(f"Unsupported timeframe in {selected_timeframes}")
    delta_base_url = os.environ.get(
        "DELTA_API_BASE_URL",
        "https://api.india.delta.exchange",
    ).strip()
    bingx_base_url = os.environ.get(
        "BINGX_API_BASE_URL",
        "https://open-api.bingx.com",
    ).strip()
    bingx_reader_proxy_url = os.environ.get(
        "BINGX_READER_PROXY_URL",
        DEFAULT_BINGX_READER_PROXY_URL,
    ).strip()
    binance_base_url = os.environ.get(
        "BINANCE_API_BASE_URL",
        "https://fapi.binance.com",
    ).strip()
    binance_enabled_setting = os.environ.get("BINANCE_ENABLED", "true").strip().lower()
    if binance_enabled_setting not in {"true", "false"}:
        raise ValueError("BINANCE_ENABLED must be true or false")
    binance_enabled = binance_enabled_setting == "true"
    if not delta_base_url.startswith("https://"):
        raise ValueError("DELTA_API_BASE_URL must use HTTPS")
    if not bingx_base_url.startswith("https://"):
        raise ValueError("BINGX_API_BASE_URL must use HTTPS")
    if bingx_reader_proxy_url and not bingx_reader_proxy_url.startswith("https://"):
        raise ValueError("BINGX_READER_PROXY_URL must use HTTPS")
    if not binance_base_url.startswith("https://"):
        raise ValueError("BINANCE_API_BASE_URL must use HTTPS")

    directory = Path(__file__).parent
    state_paths = {
        "15m": {
            "Delta Exchange": "delta_scanner_state.sqlite3",
            "BingX": "bingx_scanner_state.sqlite3",
            "Binance USD-M Futures": "binance_futures_scanner_state.sqlite3",
        },
        "1h": {
            "Delta Exchange": "delta_scanner_1h_state.sqlite3",
            "BingX": "bingx_scanner_1h_state.sqlite3",
            "Binance USD-M Futures": "binance_futures_scanner_1h_state.sqlite3",
        },
        "1d": {
            "Delta Exchange": "delta_scanner_1d_state.sqlite3",
            "BingX": "bingx_scanner_1d_state.sqlite3",
            "Binance USD-M Futures": "binance_futures_scanner_1d_state.sqlite3",
        },
    }
    stores: list[AlertStore] = []
    scanners: list[Scanner] = []
    for timeframe in selected_timeframes:
        for exchange, base_url, client_type in (
            ("Delta Exchange", delta_base_url, DeltaExchangeClient),
            ("BingX", bingx_base_url, BingXClient),
            ("Binance USD-M Futures", binance_base_url, BinanceUsdMFuturesClient),
        ):
            if exchange == "Binance USD-M Futures" and not binance_enabled:
                continue
            store = AlertStore(directory / state_paths[timeframe][exchange])
            stores.append(store)
            market_data = (
                BingXClient(
                    base_url,
                    timeframe=timeframe,
                    reader_proxy_url=bingx_reader_proxy_url or None,
                )
                if client_type is BingXClient
                else client_type(base_url, timeframe=timeframe)
            )
            scanners.append(
                Scanner(
                    market_data,
                    store,
                    telegram,
                    dry_run,
                    exchange,
                    timeframe,
                )
            )
    return MultiExchangeScanner(scanners), AlertStoreCollection(stores)
