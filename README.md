# Delta Exchange, BingX, and Binance multi-timeframe signal scanner

This standalone Python service scans configured Delta Exchange, BingX, and Binance USD-M Futures perpetual contracts using completed **15-minute, 1-hour, and daily candles**. It retains the existing RSI/MACD/EMA50 alerts and adds a separate MA/ST/VWAP strategy, so either strategy can alert independently:

- Existing long/short setups: RSI > 70 with bullish MACD and close > EMA50, or RSI < 30 with bearish MACD and close < EMA50.
- Added MA/ST/VWAP setups: EMA(9/26/50), SuperTrend(10,3) and SuperTrend(20,5), UTC-session VWAP, RSI(14), MACD(12,26,9), and PVT confirmation for pullback and breakout entries.

The added strategy sends alert-only trade plans. It does not place or manage orders. Each entry alert calculates a signal-close entry, initial stop, per-unit risk, and TP1; it also includes the requested partial-exit and trailing guidance. Fees, slippage, position sizing, fills, and live exit monitoring are not calculated or managed.

Session VWAP uses HLC3 weighted by candle volume and resets at UTC midnight. On daily scans, VWAP is computed from the daily candles available to that scan.

- **Mode A pullback:** Requires the same non-neutral regime on the current and previous completed candles. Longs must hold above ST10 and EMA50, close back above EMA9 with EMA9 > EMA26, and confirm with RSI, rising MACD histogram, and PVT > EMA(PVT,10). Shorts use the mirrored conditions.
- **Mode B breakout:** Requires a close crossing ST10, EMA9/26 crossing within the last three candles, MACD/RSI/PVT confirmation, and the directional ST10 flip. It can trigger from neutral conditions if these breakout confirmations pass.
- **Risk plan:** Initial stop is beyond the more conservative of ST10 and the five-candle swing, with a 0.15 × ATR(14) buffer. TP1 is 1.5R, or ST20 for a countertrend breakout when that target is on the profitable side. The alert recommends taking 50% at TP1, moving the stop to breakeven plus fees, and trailing the rest on ST10 candle closes. It also states the RSI/EMA cross exit condition.

Only new signal alerts are sent, grouped by exchange and timeframe. No-match notices and their diagnostic explanations are not sent. Incomplete exchange/timeframe scans are retried every 60 seconds until complete, without repeating already completed pairs. The workflow scans 15-minute candles at 02, 17, 32, and 47 minutes past each UTC hour, hourly candles at 02 minutes past each UTC hour, and daily candles at 00:02 UTC (05:32 IST). A signal is sent once while the condition remains true for that exchange, symbol, and timeframe; it can alert again if the condition first becomes false and later true again. Alert state is stored separately for each exchange, timeframe, and setup.

The scanner uses the exchanges' public market-data endpoints and does not place trades or require an API key:

- [Delta Exchange API documentation](https://docs.delta.exchange/)
- [BingX API documentation](https://bingx-api.github.io/docs/)
- [Binance USD-M Futures API documentation](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api)

BingX requests use the official endpoint first. If the direct network request fails,
the scanner retries through the configured Jina Reader relay and uses that route for
the rest of that client session. This relay receives only public market-data requests;
set `BINGX_READER_PROXY_URL` to an empty value to disable it, or change it to a
compatible Jina Reader URL when using a different BingX API base URL.

`BINANCE_ENABLED` defaults to `true` for local scans. The GitHub Actions workflow sets
it to `false` because GitHub-hosted runners receive HTTP 451 from Binance USD-M Futures;
those runs scan Delta Exchange and BingX. Set it to `true` only where Binance's official
endpoint is accessible.

## Requirements

- Python 3.10 or newer.
- A Telegram bot token and the destination chat ID.
- Network access to Delta Exchange, BingX, Binance, and Telegram.

No third-party Python packages are needed.

## Telegram setup

1. Create a bot with Telegram's `@BotFather` and copy its token.
2. In Telegram, open the bot and send `/start`.
3. Copy `.env.example` to `.env` in this folder:

   ```powershell
   Copy-Item .env.example .env
   ```

4. Put the new bot token in `.env` as `TELEGRAM_BOT_TOKEN`. Set `TELEGRAM_CHAT_ID` to your destination chat ID. The `.env` file is ignored by Git and should stay private.
5. To look up chat IDs, run this command after setting the bot token in `.env`:

   ```powershell
   python main.py --telegram-chat-id
   ```

   Send `/start` to your bot first if it reports no chats.

Keep the bot token private. If it has been shared, revoke it with `@BotFather`, generate a new token, and update `.env`.

## Choose symbols

The scanner reads symbol lists from the `Symbol_Database` tab in the public Google Sheet:

- https://docs.google.com/spreadsheets/d/17UN3-QGibe42Uin-UuehGyQFj2qw9AiIBxa9dF3oqxE/edit

The Google Sheet is mandatory for symbol selection. Use `NAME=comma,separated,symbols` rows,
or the `Record_ID`, `Exchange`, `Timeframe`, `Symbol`, `Is_Active`, and `Source_Key` table
columns. Lists are refreshed every 30 seconds; a missing list fails closed and scans no
contracts for that exchange/timeframe. Local `.env` symbol lists are not used.

Binance scans USD-M USDT perpetuals. Sheet symbols such as `BTC-USDT` are normalized to
Binance's `BTCUSDT` format. Only active symbols Binance lists as trading USDT perpetuals are
scanned; indices and commodities unsupported by Binance USD-M Futures are skipped.
Binance rows can be controlled independently with `Exchange=BINANCE`, `Timeframe=15M`, `1H`,
or `1D`, and the matching `BINANCE_15M_SYMBOLS`, `BINANCE_1H_SYMBOLS`, or
`BINANCE_1D_SYMBOLS` source key.

To use another sheet, set `GOOGLE_SHEET_CSV_URL` in `.env` to its public CSV export URL.
The scanner logs the symbols checked and warns if a configured symbol is not an active
perpetual contract.

## Run

Run a continuous hourly scan (the default):

```powershell
python main.py
```

To scan all enabled timeframes continuously:

```powershell
python main.py --timeframe all
```

## GitHub Actions automation

The `Delta scanner` workflow runs 15-minute scans at 02, 17, 32, and 47 minutes past each UTC hour, hourly scans at 02 minutes past each UTC hour, and daily scans at 00:02 UTC (05:32 IST). GitHub Actions scheduled runs can be delayed. Add `TELEGRAM_BOT_TOKEN`
and `TELEGRAM_CHAT_ID` as repository secrets under **Settings → Secrets and variables
→ Actions**. You can also start a scan manually from the repository's **Actions** tab.

Run all enabled timeframes once:

```powershell
python main.py --once
```

Run one timeframe:

```powershell
python main.py --once --timeframe 15m
python main.py --once --timeframe 1h
python main.py --once --timeframe 1d
```

Preview signals without Telegram or changing the saved alert state:

```powershell
python main.py --once --dry-run
```

Run the local tests:

```powershell
python -m unittest -v
```

## Notes

- The scanner covers crypto perpetual futures, not NSE-listed stocks. Product availability comes from both exchanges' APIs.
- The added strategy calculates SuperTrend with ATR periods 10 and 20 and multipliers 3 and 5, plus ATR(14) for the stop buffer. It uses PVT based on close-to-close change and candle volume.
- The scanner requests 121 candles to account for a potentially in-progress candle, then uses up to 120 completed candles per product and timeframe. Products with fewer than 50 completed candles are skipped with a warning.
- Missing/failed candle requests are logged; alert state for those products is retained rather than reset.
- This is a technical-indicator alert, not investment advice or an instruction to trade.
