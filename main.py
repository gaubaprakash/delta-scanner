from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import datetime

from scanner import (
    ACTIVE_TIMEFRAMES,
    ExchangeScanError,
    IST_TIMEZONE,
    MarketDataApiError,
    TelegramError,
    TIMEFRAME_SECONDS,
    create_scanner,
    print_telegram_chat_ids,
)

INCOMPLETE_SCAN_RETRY_SECONDS = 60


def _next_scan_at(timeframe: str, now: float) -> int:
    interval = TIMEFRAME_SECONDS[timeframe]
    return ((int(now) + interval - 1) // interval) * interval


class ISTFormatter(logging.Formatter):
    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        timestamp = datetime.fromtimestamp(record.created, IST_TIMEZONE)
        if datefmt:
            return timestamp.strftime(datefmt)
        return f"{timestamp.strftime('%Y-%m-%d %H:%M:%S')},{int(record.msecs):03d}"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Scan Delta Exchange, BingX, and Binance USD-M perpetual contracts "
            "for MACD histogram reversals on completed 15-minute, hourly, "
            "and daily candles."
        )
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run selected timeframe scan(s) once and exit.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print new matches without sending Telegram messages or changing alert state.",
    )
    parser.add_argument(
        "--timeframe",
        choices=("15m", "1h", "1d", "all"),
        default="all",
        help="Timeframe to scan; defaults to 15-minute, hourly, and daily candles.",
    )
    parser.add_argument(
        "--telegram-chat-id",
        action="store_true",
        help="Print chat IDs from Telegram updates; requires TELEGRAM_BOT_TOKEN.",
    )
    return parser.parse_args()


def main() -> int:
    logging.basicConfig(level=logging.INFO)
    formatter = ISTFormatter("%(asctime)s %(levelname)s %(message)s")
    for handler in logging.getLogger().handlers:
        handler.setFormatter(formatter)
    args = parse_args()

    try:
        if args.telegram_chat_id:
            print_telegram_chat_ids()
            return 0

        timeframes = (
            ACTIVE_TIMEFRAMES
            if args.timeframe == "all"
            else (args.timeframe,)
        )
        scanner, store = create_scanner(
            dry_run=args.dry_run,
            timeframes=timeframes,
        )
        try:
            if args.once:
                try:
                    scanner.scan(set(timeframes))
                except (ExchangeScanError, MarketDataApiError, TelegramError) as exc:
                    logging.getLogger("bingx_scanner").error("Scan failed: %s", exc)
                    return 1
                return 0

            next_scans = {
                timeframe: _next_scan_at(timeframe, time.time())
                for timeframe in timeframes
            }
            while True:
                now = time.time()
                due_timeframes = {
                    timeframe
                    for timeframe, scan_at in next_scans.items()
                    if now >= scan_at
                }
                if due_timeframes:
                    try:
                        scanner.scan(due_timeframes)
                    except (ExchangeScanError, MarketDataApiError, TelegramError) as exc:
                        logging.getLogger("bingx_scanner").error("Scan failed: %s", exc)
                    completed_at = time.time()
                    incomplete_timeframes = {
                        timeframe
                        for _, timeframe in scanner.last_incomplete_pairs
                    }
                    for timeframe in due_timeframes:
                        if timeframe in incomplete_timeframes:
                            next_scans[timeframe] = (
                                completed_at + INCOMPLETE_SCAN_RETRY_SECONDS
                            )
                            continue
                        next_scans[timeframe] = _next_scan_at(
                            timeframe,
                            completed_at,
                        )

                next_scan = min(next_scans.values())
                try:
                    time.sleep(max(1, next_scan - time.time()))
                except KeyboardInterrupt:
                    return 0
        finally:
            store.close()
    except (ValueError, TelegramError) as exc:
        logging.getLogger("bingx_scanner").error("%s", exc)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
