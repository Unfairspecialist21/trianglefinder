#!/usr/bin/env python3
"""
TriangleFinder - paper portfolio updater.

Fetches daily NSE candles (yfinance, .NS suffix) for every open position,
replays each new trading day since the position was last processed, and
applies the trading rules:

  * Stop-loss exit   : day Low  <= stop  -> exit at stop (or at the open if it gapped below)
  * Target exit      : day High >= target -> exit at target (or at the open if it gapped above)
                       (skipped for TRAILING positions such as BEL and M&M)
  * Stop first       : if one candle touches both, we assume the stop hit first (conservative)
  * Breakeven        : once a close is >= +5% over entry, a stop below entry is raised to entry
  * Never lower stop : stops only ever ratchet up
  * Trailing stops   : suggested under the last completed weekly swing low; applied only with --auto-trail

Usage:
  python scripts/update_portfolio.py               # update + save + summary
  python scripts/update_portfolio.py --dry-run     # show what would change, don't save
  python scripts/update_portfolio.py --auto-trail  # also ratchet trailing stops to weekly swing lows
  python scripts/update_portfolio.py --summary     # just print the summary from the saved file
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORTFOLIO = ROOT / "data" / "portfolio.json"


# ----------------------------------------------------------------------------- data

def load() -> dict:
    return json.loads(PORTFOLIO.read_text())


def save(pf: dict) -> None:
    tmp = PORTFOLIO.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(pf, indent=2))
    tmp.replace(PORTFOLIO)


def fetch_daily(tickers: list[str], start: date):
    """Return {ticker: DataFrame[Open,High,Low,Close,Volume]} of daily bars from `start`."""
    import pandas as pd
    import yfinance as yf

    raw = yf.download(
        tickers, start=start.isoformat(), interval="1d", group_by="ticker",
        auto_adjust=False, progress=False, threads=True,
    )
    out = {}
    for t in tickers:
        try:
            df = raw[t] if isinstance(raw.columns, pd.MultiIndex) else raw
            df = df[["Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Close"])
            df.index = pd.to_datetime(df.index).tz_localize(None)
            out[t] = df
        except Exception:
            out[t] = None
    return out


# ----------------------------------------------------------------------------- rules

def weekly_swing_low(df) -> float | None:
    """Low of the most recent *completed* week (Mon-Fri), i.e. the floor buyers defended."""
    if df is None or df.empty:
        return None
    wk = df.resample("W-FRI").agg({"Low": "min", "Close": "last"}).dropna()
    last_bar = df.index[-1]
    # If the latest bar is mid-week, the current week isn't complete yet.
    if last_bar.weekday() != 4 and len(wk) >= 2:
        wk = wk.iloc[:-1]
    return float(wk["Low"].iloc[-1]) if len(wk) else None


def close_position(pf, pos, price, reason, day, events):
    cash = pos["qty"] * price
    rec = {
        "symbol": pos["symbol"], "yf_ticker": pos["yf_ticker"],
        "entry_price": pos["entry_price"], "exit_price": round(price, 2),
        "exit_reason": reason, "exit_date": day, "qty": pos["qty"],
        "invested": pos["invested"], "cash_returned": round(cash, 2),
        "realized_pnl": round(cash - pos["invested"], 2),
        "realized_pnl_pct": round((price / pos["entry_price"] - 1) * 100, 2),
    }
    pf["closed_positions"].append(rec)
    events.append((day, "EXIT", f"{pos['symbol']}: {reason} at {price:,.2f} "
                                f"({rec['realized_pnl']:+,.2f} / {rec['realized_pnl_pct']:+.2f}%)"))


def raise_stop(pos, new_sl, why, day, events):
    if new_sl > pos["stop_loss"] + 1e-9:  # never lower a stop
        events.append((day, "STOP_RAISED", f"{pos['symbol']}: stop {pos['stop_loss']:,.2f} -> {new_sl:,.2f} ({why})"))
        pos["stop_loss"] = round(new_sl, 2)
        return True
    return False


def fill_pending(pf: dict, events: list) -> None:
    """
    Pending orders fill at the open of the first session after they were placed, at the real opening price.
    Skipped (and removed) if the stock opens more than max_gap_pct above the planned buy price (don't chase)
    or at/below the stop.
    """
    pending = pf.get("pending_orders", [])
    if not pending:
        return
    start = min(datetime.fromisoformat(o["placed_date"]).date() for o in pending)
    data = fetch_daily([o["yf_ticker"] for o in pending], start)
    keep = []
    for o in pending:
        df = data.get(o["yf_ticker"])
        bars = df[df.index > datetime.fromisoformat(o["placed_date"])] if df is not None else None
        if bars is None or bars.empty:
            keep.append(o)  # that session hasn't happened yet
            continue
        ts, bar = bars.index[0], bars.iloc[0]
        day, opn = ts.date().isoformat(), float(bar["Open"])
        if opn > o["buy_around"] * (1 + o.get("max_gap_pct", 2.0) / 100):
            events.append((day, "SKIPPED", f"{o['symbol']}: opened {opn:,.2f}, more than {o.get('max_gap_pct', 2.0):g}% "
                                           f"above the planned {o['buy_around']:,.2f} - not chasing"))
            continue
        if opn <= o["stop_loss"]:
            events.append((day, "SKIPPED", f"{o['symbol']}: opened {opn:,.2f}, at or below its stop {o['stop_loss']:,.2f}"))
            continue
        alloc = pf["meta"]["allocation_per_trade"]
        pf["open_positions"].append({
            "symbol": o["symbol"], "yf_ticker": o["yf_ticker"], "entry_price": round(opn, 2), "entry_date": day,
            "qty": round(alloc / opn, 4), "invested": alloc, "stop_loss": o["stop_loss"], "target": o["target"],
            "stop_type": "FIXED", "target_active": True, "setup": o.get("setup", ""),
            "last_price": round(opn, 2), "last_price_date": o["placed_date"], "last_processed_date": o["placed_date"],
            "notes": o.get("notes", ""),
        })
        events.append((day, "ENTRY", f"{o['symbol']}: bought at the open, {opn:,.2f} "
                                     f"(stop {o['stop_loss']:,.2f}, target {o['target']:,.2f})"))
    pf["pending_orders"] = keep


def fill_exits(pf: dict, events: list) -> None:
    """
    Planned sells (pf["pending_exits"]) close the position at the open of the first session after they
    were placed, at the real opening price. Used to free capital from trades that are going nowhere.
    """
    pending = pf.get("pending_exits", [])
    if not pending:
        return
    by_sym = {p["symbol"]: p for p in pf["open_positions"]}
    todo = [o for o in pending if o["symbol"] in by_sym]
    if not todo:
        pf["pending_exits"] = []
        return
    start = min(datetime.fromisoformat(o["placed_date"]).date() for o in todo)
    data = fetch_daily([by_sym[o["symbol"]]["yf_ticker"] for o in todo], start)
    keep, sold = [], set()
    for o in todo:
        pos = by_sym[o["symbol"]]
        df = data.get(pos["yf_ticker"])
        bars = df[df.index > datetime.fromisoformat(o["placed_date"])] if df is not None else None
        if bars is None or bars.empty:
            keep.append(o)  # that session hasn't happened yet
            continue
        ts, bar = bars.index[0], bars.iloc[0]
        close_position(pf, pos, float(bar["Open"]), o.get("reason", "SOLD"), ts.date().isoformat(), events)
        sold.add(o["symbol"])
    pf["open_positions"] = [p for p in pf["open_positions"] if p["symbol"] not in sold]
    pf["pending_exits"] = keep


def process(pf: dict, auto_trail: bool) -> tuple[list, list]:
    """Fill pending orders, then replay new candles for every open position. Returns (events, trail_suggestions)."""
    rules = pf["meta"]["rules"]
    be_trigger = 1 + rules["breakeven_trigger_pct"] / 100
    entry_events: list = []
    fill_exits(pf, entry_events)
    fill_pending(pf, entry_events)
    opens = pf["open_positions"]
    if not opens:
        return entry_events, []

    earliest = min(datetime.fromisoformat(p["last_processed_date"]).date() for p in opens)
    data = fetch_daily([p["yf_ticker"] for p in opens], earliest - timedelta(days=21))

    events, suggestions, still_open = entry_events, [], []
    for pos in opens:
        df = data.get(pos["yf_ticker"])
        if df is None or df.empty:
            events.append((None, "WARN", f"{pos['symbol']}: no price data from yfinance - left unchanged"))
            still_open.append(pos)
            continue

        last_done = datetime.fromisoformat(pos["last_processed_date"])
        new_bars = df[df.index > last_done]
        closed = False
        for ts, bar in new_bars.iterrows():
            day = ts.date().isoformat()
            o, h, l, c = (float(bar[k]) for k in ("Open", "High", "Low", "Close"))
            sl, tgt = pos["stop_loss"], pos["target"]

            # 1) Stop-loss (checked first: conservative when a candle spans both levels)
            if l <= sl:
                close_position(pf, pos, min(o, sl), "STOP" if pos["stop_type"] != "TRAILING" else "TRAILING STOP",
                               day, events)
                closed = True
                break
            # 2) Target (not for trailing positions - they ride until the trailing stop is hit)
            if pos.get("target_active", True) and h >= tgt:
                close_position(pf, pos, max(o, tgt), "TARGET", day, events)
                closed = True
                break
            # 3) Breakeven: a close >= +5% locks the stop at entry
            if c >= pos["entry_price"] * be_trigger and pos["stop_loss"] < pos["entry_price"]:
                if raise_stop(pos, pos["entry_price"], "crossed +5%: moved to breakeven", day, events):
                    if pos["stop_type"] == "FIXED":
                        pos["stop_type"] = "BREAKEVEN"

            pos["last_price"], pos["last_price_date"] = round(c, 2), day
            pos["last_processed_date"] = day

        if closed:
            continue

        # Breakeven rule also applies to the current price, not just to new candles
        # (catches positions that were already past +5% when they were entered into the file).
        if pos["last_price"] >= pos["entry_price"] * be_trigger and pos["stop_loss"] < pos["entry_price"]:
            if raise_stop(pos, pos["entry_price"], "already above +5%: moved to breakeven",
                          pos["last_price_date"], events) and pos["stop_type"] == "FIXED":
                pos["stop_type"] = "BREAKEVEN"

        # Trailing-stop suggestion under the last completed weekly swing low.
        if pos["stop_type"] == "TRAILING":
            wl = weekly_swing_low(df)
            if wl is not None and wl > pos["stop_loss"]:
                suggestions.append((pos["symbol"], pos["stop_loss"], round(wl, 2)))
                if auto_trail:
                    raise_stop(pos, wl, "trailed under weekly swing low", pos["last_price_date"], events)

        still_open.append(pos)

    pf["open_positions"] = still_open
    return events, suggestions


# ----------------------------------------------------------------------------- report

def summary(pf: dict) -> str:
    rules = pf["meta"]["rules"]
    lo, hi = rules["extended_winner_band_pct"]
    lines = []
    W = 100
    lines.append("=" * W)
    lines.append(f" TriangleFinder paper portfolio  |  prices as of {pf['meta']['last_updated']}")
    lines.append("=" * W)
    hdr = f" {'Stock':<12}{'Entry':>10}{'Last':>10}{'Stop':>10}{'Target':>10}{'Value':>11}{'P&L':>10}{'P&L%':>8}   Note"
    lines.append(" OPEN POSITIONS")
    lines.append(hdr)
    lines.append("-" * W)
    open_val = open_inv = 0.0
    for p in sorted(pf["open_positions"], key=lambda p: p["last_price"] / p["entry_price"], reverse=True):
        val = p["qty"] * p["last_price"]
        pnl = val - p["invested"]
        pct = (p["last_price"] / p["entry_price"] - 1) * 100
        open_val += val
        open_inv += p["invested"]
        tgt = "trail" if not p.get("target_active", True) else f"{p['target']:,.0f}"
        dist_sl = (p["last_price"] / p["stop_loss"] - 1) * 100
        note = []
        if p["stop_type"] == "TRAILING":
            note.append("riding trailing stop")
        elif p["stop_type"] == "BREAKEVEN":
            note.append("risk-free (stop at entry)")
        if lo <= pct <= hi:
            note.append("extended: don't add more")
        if dist_sl < 2:
            note.append(f"only {dist_sl:.1f}% above stop")
        lines.append(f" {p['symbol']:<12}{p['entry_price']:>10,.2f}{p['last_price']:>10,.2f}{p['stop_loss']:>10,.2f}"
                     f"{tgt:>10}{val:>11,.2f}{pnl:>+10,.2f}{pct:>+7.2f}%   {'; '.join(note)}")
    lines.append("-" * W)
    o_pnl = open_val - open_inv
    lines.append(f" {'Open total':<12}{'':>40}{open_val:>11,.2f}{o_pnl:>+10,.2f}"
                 f"{(o_pnl / open_inv * 100 if open_inv else 0):>+7.2f}%")
    lines.append("")
    lines.append(" CLOSED POSITIONS")
    lines.append(f" {'Stock':<12}{'Entry':>10}{'Exit':>10}{'Reason':>16}{'Date':>12}{'Cash back':>11}{'P&L':>10}{'P&L%':>8}")
    lines.append("-" * W)
    c_cash = c_inv = 0.0
    wins = 0
    for c in pf["closed_positions"]:
        c_cash += c["cash_returned"]
        c_inv += c["invested"]
        wins += c["realized_pnl"] > 0
        lines.append(f" {c['symbol']:<12}{c['entry_price']:>10,.2f}{c['exit_price']:>10,.2f}{c['exit_reason']:>16}"
                     f"{(c['exit_date'] or '-'):>12}{c['cash_returned']:>11,.2f}{c['realized_pnl']:>+10,.2f}"
                     f"{c['realized_pnl_pct']:>+7.2f}%")
    lines.append("-" * W)
    c_pnl = c_cash - c_inv
    lines.append(f" {'Closed total':<12}{'':>48}{c_cash:>11,.2f}{c_pnl:>+10,.2f}"
                 f"{(c_pnl / c_inv * 100 if c_inv else 0):>+7.2f}%")
    lines.append("")
    deployed = open_inv + c_inv
    acct = open_val + c_cash
    n_closed = len(pf["closed_positions"])
    lines.append(f" Capital deployed : {deployed:>11,.2f}  ({len(pf['open_positions'])} open + {n_closed} closed"
                 f" x {pf['meta']['allocation_per_trade']:,.0f})")
    lines.append(f" Account value    : {acct:>11,.2f}")
    lines.append(f" Net profit       : {acct - deployed:>+11,.2f}  ({(acct / deployed - 1) * 100 if deployed else 0:+.2f}%)")
    if n_closed:
        lines.append(f" Closed win rate  : {wins}/{n_closed}")
    for o in pf.get("pending_exits", []):
        lines.append(f" Selling          : {o['symbol']} at next open ({o.get('reason', '')})")
    for o in pf.get("pending_orders", []):
        lines.append(f" Pending          : {o['symbol']} at next open (planned {o['buy_around']:,.2f}, "
                     f"skip if > +{o.get('max_gap_pct', 2.0):g}%)")
    lines.append("=" * W)
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="don't write data/portfolio.json")
    ap.add_argument("--auto-trail", action="store_true", help="apply trailing-stop raises automatically")
    ap.add_argument("--summary", action="store_true", help="print summary only, no price fetch")
    args = ap.parse_args()

    pf = load()
    if not args.summary:
        events, suggestions = process(pf, args.auto_trail)
        latest = max((p["last_price_date"] for p in pf["open_positions"] if p.get("last_price_date")),
                     default=pf["meta"]["last_updated"])
        pf["meta"]["last_updated"] = max(latest, max((c["exit_date"] or "") for c in pf["closed_positions"]))
        today = date.today().isoformat()
        for day, kind, msg in events:
            pf["log"].append({"date": day or today, "event": kind, "detail": msg})

        print()
        if events:
            print(" WHAT HAPPENED")
            for day, kind, msg in events:
                print(f"  [{day or '-'}] {kind:<12} {msg}")
        else:
            print(" No new stop or target hits since the last update.")
        if suggestions and not args.auto_trail:
            print("\n TRAILING-STOP SUGGESTIONS (re-run with --auto-trail to apply)")
            for sym, old, new in suggestions:
                print(f"  {sym}: raise stop {old:,.2f} -> {new:,.2f} (last completed week's low)")
        print()
        if args.dry_run:
            print(" --dry-run: portfolio.json NOT saved.\n")
        else:
            save(pf)
    print(summary(pf))
    return 0


if __name__ == "__main__":
    sys.exit(main())
