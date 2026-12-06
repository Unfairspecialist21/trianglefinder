# TriangleFinder — NSE swing trading (paper portfolio)

## Non-negotiable rules
- **Plain-English UI only.** No RSI, MACD, Bollinger Bands or other oscillators/jargon anywhere a user can see.
  Show only: pattern trendlines (Ascending Triangle, Symmetrical Triangle, Yearly Channel, 52-week-high breakout),
  Buy Around / Stop Loss / Target lines, and a 2-sentence plain-English explanation.
- **Position size:** fixed ₹2,000 paper allocation per trade (fractional qty = 2000 / entry).
- **Stops are sacred:** exit when day Low <= stop. Never lower a stop.
- **Breakeven:** once a trade is >= +5% above entry, move its stop to the entry price.
- **Extended winners (+15% to +35%):** never add more. Trail the stop under weekly swing lows instead (BEL, M&M).
- **Profit booking:** book the full position at the +12% to +15% target, unless it's a TRAILING position.
- **Outlier focus:** rank stocks at fresh 52-week highs that beat the Nifty 50 on strong volume highest,
  even when the Nifty is choppy or red.
- **No real orders.** Kite Connect integration must start read-only / paper; placing real orders needs the
  user's explicit go-ahead.

## Layout
- `data/portfolio.json` — source of truth for open/closed paper trades + event log.
  `stop_type`: FIXED | BREAKEVEN | TRAILING. TRAILING positions have `target_active: false`.
- `data/scanner_data.json` — scanner output (setups, levels, trendlines, ~1y of candles each).
- `data/nifty500.csv` — cached Nifty 500 constituents (refreshed by each scan).
- `scripts/update_portfolio.py` — replays new daily candles per position; stop checked before target;
  gap-aware fills (exit at the open if it gapped through a level). `--dry-run`, `--auto-trail`, `--summary`.
- `scripts/scan_nse.py` — Nifty 500 scan. `--symbols A,B`, `--limit N`, `--top N`, `--earnings`.
- `scripts/embed_snapshot.py` — embeds a snapshot into `triangle_finder.html` for file:// use.
- `triangle_finder.html` — dashboard (Pattern Setups / 52-Week High Leaders / My Portfolio). Loads the JSON
  over HTTP; falls back to the embedded snapshot.
- `run_daily.sh` — the end-of-day routine (update → scan → embed).
- `tests/test_update_portfolio.py` — rule tests with synthetic candles (no network).

## Conventions
- Symbols are NSE trading symbols (as Kite uses them); yfinance ticker = SYMBOL + ".NS".
- Known renames from the old app: PEARLGLOBAL → PGIL, SHUKRA → SHUKRAPHAR.
- Yahoo data can lag or have gaps; when it's missing, leave the position unchanged and warn.
