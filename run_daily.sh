#!/usr/bin/env bash
# End-of-day routine: run after the NSE close (3:30 PM IST); yfinance has the day's candle by ~4:30 PM IST.
set -euo pipefail
cd "$(dirname "$0")"
python3 scripts/update_portfolio.py "$@"   # exits on stop/target hits, breakeven moves, P&L summary
python3 scripts/scan_nse.py                # Nifty 500 scan -> data/scanner_data.json
python3 scripts/embed_snapshot.py          # keep triangle_finder.html working when opened from disk
