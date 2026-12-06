# TriangleFinder

Plain-English NSE swing-trading screener + ₹2,000-per-trade paper portfolio.

```bash
pip install -r requirements.txt
./run_daily.sh                       # after 4:30 PM IST on trading days
python3 -m http.server 8000          # then open http://localhost:8000/triangle_finder.html
```

Opening `triangle_finder.html` directly also works; it shows the snapshot saved by the last run.

| Command | What it does |
|---|---|
| `python3 scripts/update_portfolio.py` | Fetch latest prices, apply stop/target/breakeven rules, save, print P&L |
| `python3 scripts/update_portfolio.py --dry-run` | Same, but don't save |
| `python3 scripts/update_portfolio.py --auto-trail` | Also raise BEL/M&M-style trailing stops to last week's low |
| `python3 scripts/scan_nse.py` | Scan the Nifty 500 for triangles, channels and 52-week-high leaders |
| `python3 tests/test_update_portfolio.py` | Check the exit rules against synthetic candles |

See `CLAUDE.md` for the trading rules this code enforces.
