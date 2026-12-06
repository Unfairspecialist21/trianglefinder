#!/usr/bin/env python3
"""
TriangleFinder - NSE pattern scanner (all listed NSE stocks by default).

Looks for these setups (yfinance, .NS suffix):

  ASCENDING_TRIANGLE    flat ceiling + rising floor        - on daily AND weekly candles
  SYMMETRICAL_TRIANGLE  falling ceiling + rising floor     - on daily AND weekly candles
  RISING / SIDEWAYS CHANNEL  3, 6 or 12-month channels, price at the floor or breaking above the top
  52W_HIGH_BREAKOUT     fresh 52-week high, beating the Nifty 50, with heavy volume (the "outliers")

Each triangle/channel is a breakout buy, a buy-at-support (sell near the upper line), or still forming.

For every setup it computes Buy Around / Stop Loss / Target levels, a 2-sentence
plain-English explanation, the trendline coordinates and ~1 year of real OHLCV candles,
and writes everything to data/scanner_data.json for triangle_finder.html.

Usage:
  python scripts/scan_nse.py                 # every NSE stock (~2,600; a few minutes)
  python scripts/scan_nse.py --universe nifty500
  python scripts/scan_nse.py --limit 50      # quick test on the first 50 stocks
  python scripts/scan_nse.py --symbols BEL,DLF,TIMEX
  python scripts/scan_nse.py --earnings      # also check quarterly profit growth for top outliers (slower)
"""
from __future__ import annotations

import argparse
import io
import json
import math
import sys
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "scanner_data.json"
UNIVERSE_CACHE = ROOT / "data" / "nifty500.csv"
ALL_NSE_CACHE = ROOT / "data" / "nse_equities.csv"
SECTOR_CACHE = ROOT / "data" / "sectors.json"
ALL_NSE_URL = "https://archives.nseindia.com/content/equities/EQUITY_L.csv"
PORTFOLIO = ROOT / "data" / "portfolio.json"
UNIVERSE_URLS = [
    "https://archives.nseindia.com/content/indices/ind_nifty500list.csv",
    "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv",
]
INDEX = "^NSEI"

# --- tunables -----------------------------------------------------------------
# Triangle search per timeframe (in bars of that timeframe).
TF = {
    # daily: ~6-month triangles; a swing point is the extreme of +-5 days; last touch within ~2 months
    "daily": dict(pivot_k=5, lookback=130, min_span=25, recent_anchor=45, min_gap=10, fresh=10),
    # weekly: up to ~3-year triangles (like a multi-year coil on a weekly chart); last touch within ~7 months
    "weekly": dict(pivot_k=3, lookback=156, min_span=26, recent_anchor=30, min_gap=6, fresh=3),
}
TRI_MIN_TOUCHES = 5         # at least 5 swing points must sit on the two lines combined
LINE_TOL = 0.015            # closes may poke 1.5% through a line before it's "broken"
TOUCH_TOL = 0.015           # a pivot within 1.5% of a line counts as a touch
FLAT_TOL = 0.035            # ceiling that moves <3.5% over the pattern counts as flat
NEAR_BREAKOUT = 0.05        # within 5% under the ceiling = "close to breaking out"
MAX_CHASE = 0.04            # more than 4% above the breakout line = too late to chase
TRI_MAX_CHASE = 0.08        # triangles: a clean break can run a little further before it is too late
MAX_RISK = 0.10             # skip setups whose stop is more than 10% away
MIN_RR = 1.5                # need at least 1.5x reward for the risk
TARGET_CAP = 0.15           # profit-booking rule: target no more than +15%
TARGET_FLOOR = 0.08         # and not less than +8% (not worth the trade otherwise)
MIN_PRICE = 30.0
MIN_TURNOVER_CR = 1.0       # median daily traded value, in crores (small caps welcome, but must be tradable)
SUPPORT_ZONE = 0.03         # within 3% above a floor line = "at support"
SUPPORT_MIN_TOUCHES = 3     # the floor must have held at least 3 times to count as strong support
SUPPORT_MIN_GAIN = 0.05     # a support buy needs at least 5% of room up to the ceiling
FORMING_OUT = 40            # how many still-forming triangles to export
CHANNEL_WINDOWS = (250, 125, 65)  # 12, 6 and 3-month channels (longest valid one wins)
TOP_PICKS = 5               # best buys of the day...
MAX_PER_SECTOR = 2          # ...with at most 2 per sector, counting positions already held
MAX_RUN_10D = 0.10          # up >10% in 10 days = don't chase; watchlist it until it pulls back (M&M, BLUESTARCO)
CANDLES_OUT = 260           # ~1 year of daily candles exported per setup
WEEKS_OUT = 160             # ~3 years of weekly candles for weekly setups
HISTORY_DAYS = 4 * 365      # history to download (weekly triangles need ~3 years)


# ============================================================================ data

def _fetch_csv(url: str) -> pd.DataFrame:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    df = pd.read_csv(io.StringIO(urllib.request.urlopen(req, timeout=30).read().decode("utf-8")))
    df.columns = [c.strip() for c in df.columns]
    return df


def _cached(url_list: list[str], cache: Path) -> pd.DataFrame | None:
    for url in url_list:
        try:
            df = _fetch_csv(url)
            df.to_csv(cache, index=False)
            return df
        except Exception as e:  # noqa: BLE001
            print(f"  could not fetch {url}: {e}", file=sys.stderr)
    if cache.exists():
        print(f"  using cached {cache.relative_to(ROOT)}", file=sys.stderr)
        return pd.read_csv(cache)
    return None


def load_universe(universe: str, limit: int | None, symbols: list[str] | None) -> pd.DataFrame:
    """Returns columns Symbol, Company Name, Industry."""
    if symbols:
        return pd.DataFrame({"Symbol": symbols, "Company Name": symbols, "Industry": ""})
    n500 = _cached(UNIVERSE_URLS, UNIVERSE_CACHE)
    if universe == "nifty500":
        if n500 is None:
            sys.exit("No Nifty 500 list available.")
        df = n500[n500["Series"] == "EQ"] if "Series" in n500 else n500
        df = df[["Symbol", "Company Name", "Industry"]]
    else:
        allx = _cached([ALL_NSE_URL], ALL_NSE_CACHE)
        if allx is None:
            sys.exit("No NSE equity list available.")
        allx = allx[allx["SERIES"].isin(["EQ", "BE"])]  # BE = trade-for-trade; fine for swing trades
        df = allx.rename(columns={"SYMBOL": "Symbol", "NAME OF COMPANY": "Company Name"})[["Symbol", "Company Name"]]
        ind = dict(zip(n500["Symbol"], n500["Industry"])) if n500 is not None else {}
        df["Industry"] = df["Symbol"].map(ind).fillna("")
    return df.head(limit) if limit else df


def download(tickers: list[str], start: date, batch: int = 100) -> dict[str, pd.DataFrame]:
    import yfinance as yf

    out: dict[str, pd.DataFrame] = {}
    for i in range(0, len(tickers), batch):
        chunk = tickers[i:i + batch]
        print(f"  downloading {i + 1}-{i + len(chunk)} of {len(tickers)} ...", file=sys.stderr)
        raw = yf.download(chunk, start=start.isoformat(), interval="1d", group_by="ticker",
                          auto_adjust=True, progress=False, threads=True)
        for t in chunk:
            try:
                df = raw[t] if isinstance(raw.columns, pd.MultiIndex) else raw
                df = df[["Open", "High", "Low", "Close", "Volume"]].dropna()
                df = df[df["Volume"] > 0]
                df.index = pd.to_datetime(df.index).tz_localize(None)
                if len(df) >= 120:  # need ~6 months of history at least
                    out[t] = df
            except Exception:  # noqa: BLE001
                pass
    return out


def to_weekly(df: pd.DataFrame) -> pd.DataFrame:
    """Weekly candles, each stamped with the last real trading day of its week."""
    wk = df.resample("W-FRI").agg({"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"})
    last_day = df.index.to_series().resample("W-FRI").last()
    wk.index = last_day.reindex(wk.index).values
    return wk.dropna()


def load_sectors(symbols: list[str]) -> dict[str, str]:
    """Sector for each symbol from yfinance, cached in data/sectors.json (one slow lookup per stock, ever)."""
    from concurrent.futures import ThreadPoolExecutor

    import yfinance as yf

    cache = json.loads(SECTOR_CACHE.read_text()) if SECTOR_CACHE.exists() else {}
    missing = [s for s in set(symbols) if s not in cache]

    def look(sym):
        try:
            return sym, (yf.Ticker(f"{sym}.NS").info or {}).get("sector") or "Other"
        except Exception:  # noqa: BLE001
            return sym, None

    if missing:
        print(f"  looking up sectors for {len(missing)} stocks ...", file=sys.stderr)
        with ThreadPoolExecutor(8) as ex:
            for sym, sec in ex.map(look, missing):
                if sec:
                    cache[sym] = sec
        SECTOR_CACHE.write_text(json.dumps(cache, indent=0, sort_keys=True))
    return {s: cache.get(s, "Other") for s in symbols}


# ============================================================================ geometry

def pivots(series: np.ndarray, k: int, kind: str) -> list[int]:
    """Indices that are the highest (kind='high') / lowest ('low') point within +-k bars."""
    idx = []
    for i in range(k, len(series) - k):
        win = series[i - k:i + k + 1]
        if (kind == "high" and series[i] == win.max()) or (kind == "low" and series[i] == win.min()):
            if not idx or i - idx[-1] > 1:  # skip flat duplicates
                idx.append(i)
    return idx


class Line:
    def __init__(self, i1: int, p1: float, i2: int, p2: float):
        self.i1, self.p1, self.i2, self.p2 = i1, p1, i2, p2
        self.slope = (p2 - p1) / (i2 - i1)

    def at(self, i: float) -> float:
        return self.p1 + self.slope * (i - self.i1)


def touch_count(price: np.ndarray, ln: "Line", start: int, stop: int, sep: int) -> int:
    """
    Separate visits to a line: bars whose high (ceiling) or low (floor) comes within TOUCH_TOL of it,
    counted once per visit (bars closer together than `sep` are the same visit). Counting real bars,
    not only the sharpest swing points, matches what you see when you look at the chart.
    """
    idx = np.arange(start, stop)
    near = idx[np.abs(price[idx] - ln.at(idx)) <= ln.at(idx) * TOUCH_TOL]
    count, last = 0, -10 ** 9
    for i in near:
        if i - last >= sep:
            count += 1
        last = i
    return count


def best_line(piv: list[int], price: np.ndarray, close: np.ndarray, n: int, side: str,
              recent_anchor: int = 45, min_gap: int = 10, free_end: int = 3, sep: int = 3,
              ok=None) -> tuple[Line, int] | None:
    """
    Pick the line through two pivots that the price visits most often.
    side='upper' -> a flat or falling ceiling that closes stay below;
    side='lower' -> a rising floor that closes stay above.
    Closes may cross the line in the last `free_end` bars (that is the breakout), and a couple of
    one-off closes through it earlier are forgiven: real triangles often have a false breakout.
    """
    best, best_key = None, None
    for a_pos in range(len(piv)):
        for b_pos in range(a_pos + 1, len(piv)):
            a, b = piv[a_pos], piv[b_pos]
            if b - a < min_gap or (n - 1) - b > recent_anchor:
                continue
            ln = Line(a, price[a], b, price[b])
            if side == "lower" and ln.slope <= 0:
                continue
            if ok is not None and not ok(ln):
                continue
            if side == "upper" and (ln.at(n - 1) - ln.p1) / ln.p1 > FLAT_TOL:
                continue  # a ceiling that is still rising by today is a channel, not a triangle
            seg = np.arange(a, max(a + 1, n - free_end))
            vals = ln.at(seg)
            if np.any(vals <= 0):
                continue
            if side == "upper":
                bad = close[seg] > vals * (1 + LINE_TOL)
            else:
                bad = close[seg] < vals * (1 - LINE_TOL)
            if bad.sum() > max(2, len(seg) // 40):
                continue
            touches = touch_count(price, ln, a, n - free_end, sep)
            key = (touches, b - a)
            if best_key is None or key > best_key:
                best, best_key = (ln, touches), key
    return best


# ============================================================================ patterns

def dstr(df: pd.DataFrame, i: int) -> str:
    return df.index[min(i, len(df) - 1)].date().isoformat()


def month(df: pd.DataFrame, i: int) -> str:
    return df.index[i].strftime("%B")


def rupees(x: float) -> str:
    return f"₹{x:,.0f}" if x >= 100 else f"₹{x:,.2f}"


def levels_ok(buy: float, sl: float, tgt: float) -> bool:
    risk = (buy - sl) / buy
    return 0.01 < risk <= MAX_RISK and (tgt - buy) / (buy - sl) >= MIN_RR


def cap_target(buy: float, raw_target: float) -> float:
    return float(np.clip(raw_target, buy * (1 + TARGET_FLOOR), buy * (1 + TARGET_CAP)))


def support_target(buy: float, resistance: float) -> float | None:
    """Sell just under the upper line, capped at +15%; None if there isn't enough room to be worth it."""
    tgt = min(resistance * 0.99, buy * (1 + TARGET_CAP))
    return tgt if tgt / buy - 1 >= SUPPORT_MIN_GAIN else None


def find_triangle(df: pd.DataFrame, tf: str = "daily") -> dict | None:
    """df is daily candles; with tf='weekly' the search runs on weekly candles."""
    P = TF[tf]
    if tf == "weekly":
        df = to_weekly(df)
        if len(df) < 60:
            return None
    sub = df.iloc[-P["lookback"]:]
    off = len(df) - len(sub)
    hi, lo, cl = sub["High"].values, sub["Low"].values, sub["Close"].values
    n = len(sub)
    ph, pl = pivots(hi, P["pivot_k"], "high"), pivots(lo, P["pivot_k"], "low")
    fresh = P["fresh"]
    up = best_line(ph, hi, cl, n, "upper", P["recent_anchor"], P["min_gap"], fresh, P["pivot_k"])
    if not up:
        return None
    # the floor must still be under the ceiling today (the two lines meet in the future)
    dn = best_line(pl, lo, cl, n, "lower", P["recent_anchor"], P["min_gap"], 3, P["pivot_k"],
                   ok=lambda ln: ln.at(n - 1) * 1.02 < up[0].at(n - 1) and ln.slope > up[0].slope
                   and ln.i1 >= up[0].i1 - 2 * P["min_gap"])  # and starts with the pattern, not long before
    if not dn:
        return None
    (U, u_t), (L, l_t) = up, dn
    start = min(U.i1, L.i1)
    span = (n - 1) - start
    if span < P["min_span"] or L.slope <= 0 or u_t + l_t < TRI_MIN_TOUCHES:
        return None

    last = n - 1
    u_now, l_now = U.at(last), L.at(last)
    if u_now <= l_now * 1.02:  # lines already crossed / no room left
        return None
    ceiling_move = (U.at(last) - U.at(U.i1)) / U.at(U.i1)
    if abs(ceiling_move) <= FLAT_TOL:
        kind = "ASCENDING_TRIANGLE"
    elif U.slope < 0:
        kind = "SYMMETRICAL_TRIANGLE"
    else:
        return None  # rising ceiling = a rising wedge/channel, not what we trade here

    # Lines must be converging and the apex not long past.
    if U.slope - L.slope >= 0:
        return None
    apex = U.i1 + (L.at(U.i1) - U.p1) / (U.slope - L.slope)
    if apex < last:
        return None

    close = cl[-1]
    if close < l_now * (1 - LINE_TOL):
        return None  # broke down through the floor
    above = close / u_now - 1
    if above > TRI_MAX_CHASE:
        return None  # already ran away; don't chase
    lookback_bars = range(2, fresh + 1)  # broke out within ~2 weeks
    broke_recently = above > 0 and any(cl[-j] <= U.at(last - j + 1) for j in lookback_bars)
    if above > 0 and not broke_recently:
        return None  # broke out a while ago; stale

    first_month = sub.index[start].strftime("%B %Y" if tf == "weekly" else "%B")
    ceiling_txt, floor_txt = rupees(u_now), rupees(l_now)
    if kind == "ASCENDING_TRIANGLE":
        s1 = (f"Sellers have capped the price near {ceiling_txt} since {first_month}, "
              f"but buyers keep stepping in at higher prices on every dip, squeezing it into a narrowing triangle.")
    else:
        s1 = (f"Since {first_month} each rally has stopped a little lower and each dip has been bought a little higher, "
              f"so the price is coiling into a tighter and tighter triangle.")
    lines = [
        {"label": "Ceiling", "role": "resistance",
         "points": [{"date": dstr(df, off + U.i1), "price": round(U.p1, 2)},
                    {"date": dstr(df, off + last), "price": round(u_now, 2)}]},
        {"label": "Rising floor", "role": "support",
         "points": [{"date": dstr(df, off + L.i1), "price": round(L.p1, 2)},
                    {"date": dstr(df, off + last), "price": round(l_now, 2)}]},
    ]
    base = {"pattern": kind, "touches": u_t + l_t, "trendlines": lines, "timeframe": tf,
            "breakout_above": round(u_now, 2), "support_at": round(l_now, 2)}

    # 1) At or near the breakout line: buy the breakout.
    if above > 0 or -above <= NEAR_BREAKOUT:
        height = U.at(start) - L.at(start)
        if above > 0:
            status, buy = "BREAKING_OUT", close
        else:
            status, buy = "NEAR_BREAKOUT", u_now * 1.005
        # Stop a few % back under the breakout line (or the floor, if that's closer) - a breakout that
        # falls well back into the triangle has failed.
        sl = max(l_now * 0.99, u_now * 0.94)
        if (buy - sl) / buy > MAX_RISK:
            sl = u_now * 0.97  # ran a little past the line: the old ceiling is now the floor
        tgt = cap_target(buy, buy + height)
        if sl < buy and levels_ok(buy, sl, tgt):
            if status == "BREAKING_OUT":
                s2 = (f"It has just pushed out of the top of the triangle; buy around {rupees(buy)}, "
                      f"exit if it falls back below {rupees(sl)}, and book profit near {rupees(tgt)}.")
            else:
                s2 = (f"A close above {ceiling_txt} would show the sellers are exhausted; buy around {rupees(buy)}, "
                      f"exit below {rupees(sl)}, and book profit near {rupees(tgt)}.")
            return {**base, "status": status, "buy_around": buy, "stop_loss": sl, "target": tgt,
                    "explanation": f"{s1} {s2}"}

    # 2) Sitting on a well-tested floor: buy at support, sell just under the ceiling.
    if close / l_now - 1 <= SUPPORT_ZONE and l_t >= SUPPORT_MIN_TOUCHES:
        buy, sl = close, l_now * 0.98
        tgt = support_target(buy, u_now)
        if tgt and levels_ok(buy, sl, tgt):
            s2 = (f"It has pulled back to the rising floor near {floor_txt}, where buyers have stepped in {l_t} times; "
                  f"buy around {rupees(buy)}, exit if it closes below {rupees(sl)}, and sell near the ceiling at {rupees(tgt)}.")
            return {**base, "status": "AT_SUPPORT", "buy_around": buy, "stop_loss": sl, "target": tgt,
                    "explanation": f"{s1} {s2}"}

    # 3) Somewhere in the middle: nothing to do yet, but worth watching.
    s2 = (f"Nothing to do yet: it becomes a buy on a close above {ceiling_txt}, "
          f"or if it dips back to the floor near {floor_txt}.")
    return {**base, "status": "FORMING", "buy_around": None, "stop_loss": None, "target": None,
            "explanation": f"{s1} {s2}"}


RECENT_BARS = 10  # the channel is drawn from the bars before the last 2 weeks, then extended to today


def _channel_fit(df: pd.DataFrame, win: int) -> dict | None:
    """
    A rising or sideways price channel over the last `win` days, or None.
    The lines are fitted on the bars *before* the last 2 weeks and extended forward, so a fresh
    breakout doesn't drag the channel top up with it.
    """
    sub = df.iloc[-win:]
    n = len(sub)
    if n < win:
        return None
    m = n - RECENT_BARS
    x = np.arange(n)
    cl, hi, lo = sub["Close"].values, sub["High"].values, sub["Low"].values
    slope, icpt = np.polyfit(x[:m], cl[:m], 1)
    fit = slope * x + icpt
    if fit[0] <= 0:
        return None
    gain = fit[m - 1] / fit[0] - 1
    if gain < -0.03:
        return None  # falling channels: not our trade
    sideways = gain < 0.08
    if not sideways:
        ss_tot = float(((cl[:m] - cl[:m].mean()) ** 2).sum())
        r2 = 1 - float(((cl[:m] - fit[:m]) ** 2).sum()) / ss_tot if ss_tot else 0
        if r2 < 0.6:
            return None  # too ragged to call a channel
    up_off = float(np.percentile(hi[:m] - fit[:m], 97))
    lo_off = float(np.percentile(lo[:m] - fit[:m], 3))
    top, bot = fit[-1] + up_off, fit[-1] + lo_off
    width = (top - bot) / fit[-1]
    if bot <= 0 or width > 0.35 or width < 0.06:
        return None
    # A real channel has been tested on both sides at least twice.
    k = 3 if win <= 65 else 5
    ph = [i for i in pivots(hi, k, "high") if i < m]
    pl = [i for i in pivots(lo, k, "low") if i < m]
    t_top = sum(1 for i in ph if abs(hi[i] - (fit[i] + up_off)) / (fit[i] + up_off) <= 0.025)
    t_bot = sum(1 for i in pl if abs(lo[i] - (fit[i] + lo_off)) / (fit[i] + lo_off) <= 0.025)
    if t_top < 2 or t_bot < 2:
        return None
    return dict(win=n, fit=fit, up_off=up_off, lo_off=lo_off, top=top, bot=bot, gain=gain,
                sideways=sideways, t_top=t_top, t_bot=t_bot)


def find_channel(df: pd.DataFrame) -> dict | None:
    """Longest valid 12/6/3-month channel; buy at its floor or on a fresh break above its top."""
    for win in CHANNEL_WINDOWS:
        ch = _channel_fit(df, win)
        if not ch:
            continue
        cl = df["Close"].values
        close, top, bot, fit = cl[-1], ch["top"], ch["bot"], ch["fit"]
        n, off = ch["win"], len(df) - ch["win"]
        months = {250: 12, 125: 6, 65: 3}[win]
        kind = "SIDEWAYS_CHANNEL" if ch["sideways"] else "RISING_CHANNEL"
        label = f"{'Sideways' if ch['sideways'] else 'Rising'} Channel ({months} months)"
        pos = (close - bot) / (top - bot)
        fresh = any(cl[-j] <= fit[-j] + ch["up_off"] for j in range(2, 11))  # broke out within ~2 weeks
        if close > top and close / top - 1 <= MAX_CHASE and fresh:
            status, buy = "BREAKING_OUT", close
            sl = max(bot, top * 0.94) * 0.99  # back under the old channel top = failed breakout
            tgt = cap_target(buy, buy + (top - bot))
            s2 = (f"It is now pushing above the top of that channel; "
                  f"buy around {rupees(buy)}, exit below {rupees(sl)}, and book profit near {rupees(tgt)}.")
        elif 0 <= pos <= 0.30:
            status, buy = "AT_SUPPORT", close
            sl = bot * 0.97
            tgt = support_target(buy, top)
            if not tgt:
                continue
            s2 = (f"It is now resting near the bottom of that channel, where buyers have stepped in {ch['t_bot']} times; "
                  f"buy around {rupees(buy)}, exit below {rupees(sl)}, and sell near the top at {rupees(tgt)}.")
        else:
            continue
        if not levels_ok(buy, sl, tgt):
            continue
        if ch["sideways"]:
            s1 = (f"For the past {months} months this stock has bounced between about {rupees(bot)} and {rupees(top)}, "
                  f"with buyers defending the bottom and sellers the top.")
        else:
            s1 = (f"For the past {months} months this stock has climbed steadily inside a rising channel, "
                  f"gaining about {ch['gain'] * 100:.0f}% along the way.")
        return {
            "pattern": kind, "pattern_label": label, "status": status, "timeframe": "daily",
            "buy_around": buy, "stop_loss": sl, "target": tgt,
            "explanation": f"{s1} {s2}", "touches": ch["t_top"] + ch["t_bot"],
            "trendlines": [
                {"label": "Channel top", "role": "resistance",
                 "points": [{"date": dstr(df, off), "price": round(fit[0] + ch["up_off"], 2)},
                            {"date": dstr(df, off + n - 1), "price": round(top, 2)}]},
                {"label": "Channel floor", "role": "support",
                 "points": [{"date": dstr(df, off), "price": round(fit[0] + ch["lo_off"], 2)},
                            {"date": dstr(df, off + n - 1), "price": round(bot, 2)}]},
            ],
        }
    return None


def strength(df: pd.DataFrame, idx: pd.Series) -> dict:
    """Plain numbers used for outlier detection and ranking."""
    c = df["Close"]
    v = df["Volume"]
    al = idx.reindex(df.index).ffill()

    def ret(s, d):
        return float(s.iloc[-1] / s.iloc[-d - 1] - 1) if len(s) > d else float("nan")

    # The ceiling to beat: the highest price of the year *before* the last 5 sessions.
    prior_52w_high = float(df["High"].iloc[-255:-5].max())
    return {
        "ret_3m": ret(c, 63), "ret_6m": ret(c, 126), "run_10d": ret(c, 10),
        "beats_nifty_3m": ret(c, 63) - ret(al, 63),
        "beats_nifty_6m": ret(c, 126) - ret(al, 126),
        "high_52w": float(df["High"].iloc[-250:].max()),
        "prior_52w_high": prior_52w_high,
        "pct_from_52w_high": float(c.iloc[-1] / df["High"].iloc[-250:].max() - 1),
        "vol_ratio": float(v.iloc[-20:].mean() / v.iloc[-100:].mean()),
        "vol_today_ratio": float(v.iloc[-1] / v.iloc[-50:].mean()),
        "turnover_cr": float((c * v).iloc[-20:].median() / 1e7),
    }


def find_outlier(df: pd.DataFrame, st: dict) -> dict | None:
    close = float(df["Close"].iloc[-1])
    # Fresh 52-week high: closed at/above the prior year's high in the last 5 sessions, not too far above it.
    recent_closes = df["Close"].iloc[-5:]
    if not (recent_closes >= st["prior_52w_high"] * 0.995).any():
        return None
    if close < st["prior_52w_high"] * 0.98:
        return None  # slipped back under the old high: a failed breakout
    if st["beats_nifty_3m"] < 0.10 or st["beats_nifty_6m"] < 0.0:
        return None
    if st["vol_ratio"] < 1.2 and st["vol_today_ratio"] < 1.5:
        return None
    if close / st["prior_52w_high"] - 1 > MAX_CHASE * 2:
        return None  # already ran >8% past the old high
    lo = df["Low"].values
    pl = pivots(lo[-60:], 3, "low")
    swing_low = float(lo[-60:][pl[-1]]) if pl else float(df["Low"].iloc[-20:].min())
    buy = close
    sl = max(swing_low, st["prior_52w_high"] * 0.93) * 0.99
    if sl >= buy:
        sl = buy * 0.93
    tgt = cap_target(buy, buy * (1 + TARGET_CAP))
    if not levels_ok(buy, sl, tgt):
        return None
    s1 = (f"This stock just hit a fresh 52-week high and has beaten the Nifty 50 by "
          f"{st['beats_nifty_3m'] * 100:.0f}% over the last three months, with far more shares changing hands than usual.")
    s2 = (f"Stocks that lead the market like this often keep leading; "
          f"buy around {rupees(buy)}, exit below {rupees(sl)}, and book profit near {rupees(tgt)}.")
    n = len(df)
    window = df["High"].values[-255:-5]
    first_touch = int(np.argmax(window >= st["prior_52w_high"] * 0.999)) + n - 255
    return {
        "pattern": "52W_HIGH_BREAKOUT", "status": "BREAKING_OUT", "buy_around": buy, "stop_loss": sl,
        "target": tgt, "explanation": f"{s1} {s2}", "touches": 0,
        "trendlines": [
            {"label": "Old 52-week high", "role": "resistance",
             "points": [{"date": dstr(df, first_touch), "price": round(st["prior_52w_high"], 2)},
                        {"date": dstr(df, n - 1), "price": round(st["prior_52w_high"], 2)}]},
        ],
    }


# ============================================================================ main

PATTERN_LABEL = {
    "ASCENDING_TRIANGLE": "Ascending Triangle",
    "SYMMETRICAL_TRIANGLE": "Symmetrical Triangle",
    "RISING_CHANNEL": "Rising Channel",
    "SIDEWAYS_CHANNEL": "Sideways Channel",
    "52W_HIGH_BREAKOUT": "52-Week High Breakout",
}


def label_of(hit: dict) -> str:
    lab = hit.get("pattern_label") or PATTERN_LABEL[hit["pattern"]]
    return lab + (" (weekly chart)" if hit.get("timeframe") == "weekly" else "")
STATUS_LABEL = {
    "BREAKING_OUT": "Breaking out now",
    "NEAR_BREAKOUT": "Close to breaking out",
    "AT_SUPPORT": "Buying at support",
    "FORMING": "Still forming",
}


def candles_json(df: pd.DataFrame, tf: str = "daily") -> list[dict]:
    if tf == "weekly":
        df, n = to_weekly(df), WEEKS_OUT
    else:
        n = CANDLES_OUT
    # compact rows: [date, open, high, low, close, volume]
    return [[pd.Timestamp(ix).date().isoformat(), round(float(r.Open), 2), round(float(r.High), 2),
             round(float(r.Low), 2), round(float(r.Close), 2), int(r.Volume)]
            for ix, r in df.iloc[-n:].iterrows()]


def market_mood(idx_df: pd.DataFrame) -> dict:
    c = idx_df["Close"]
    last = float(c.iloc[-1])
    sma50 = float(c.iloc[-50:].mean())
    ch20 = float(c.iloc[-1] / c.iloc[-21] - 1)
    if last > sma50 and ch20 > 0.02:
        mood, text = "RISING", "The Nifty 50 is in a healthy uptrend, so breakouts have the wind at their back."
    elif last < sma50 and ch20 < -0.02:
        mood, text = "FALLING", ("The Nifty 50 is falling, so only take the very strongest setups "
                                 "and respect every stop loss.")
    else:
        mood, text = "CHOPPY", ("The Nifty 50 is moving sideways, so focus on stocks making fresh highs "
                                "on their own strength.")
    return {"nifty_close": round(last, 2), "nifty_change_1m_pct": round(ch20 * 100, 2),
            "mood": mood, "text": text}


def earnings_growth(ticker: str) -> float | None:
    """Latest quarter's net profit vs the same quarter a year ago (None if unavailable)."""
    import yfinance as yf

    try:
        q = yf.Ticker(ticker).quarterly_income_stmt
        row = q.loc["Net Income"].dropna()
        if len(row) >= 5 and row.iloc[4] > 0:
            return float(row.iloc[0] / row.iloc[4] - 1)
    except Exception:  # noqa: BLE001
        pass
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--universe", choices=["all", "nifty500"], default="all", help="all NSE stocks (default) or Nifty 500")
    ap.add_argument("--limit", type=int, help="scan only the first N stocks")
    ap.add_argument("--symbols", help="comma-separated NSE symbols to scan instead")
    ap.add_argument("--top", type=int, default=0, help="max setups to export (default: all)")
    ap.add_argument("--earnings", action="store_true", help="check profit growth for top 15 outliers")
    args = ap.parse_args()

    uni = load_universe(args.universe, args.limit, args.symbols.split(",") if args.symbols else None)
    meta = {r["Symbol"]: (r["Company Name"], r["Industry"]) for _, r in uni.iterrows()}
    tickers = [f"{s}.NS" for s in meta]
    start = date.today() - timedelta(days=HISTORY_DAYS)

    print(f"Scanning {len(tickers)} stocks ...", file=sys.stderr)
    data = download(tickers + [INDEX], start)
    if INDEX not in data:
        sys.exit("Could not download the Nifty 50 index (^NSEI).")
    idx = data.pop(INDEX)
    pf = json.loads(PORTFOLIO.read_text()) if PORTFOLIO.exists() else {"open_positions": [], "pending_orders": []}
    owned = {p["symbol"] for p in pf["open_positions"]} | {o["symbol"] for o in pf.get("pending_orders", [])}

    setups, watchlist, forming, scanned, skipped_liquidity = [], [], [], 0, 0
    for t, df in data.items():
        sym = t[:-3]
        scanned += 1
        try:
            st = strength(df, idx["Close"])
            if df["Close"].iloc[-1] < MIN_PRICE or st["turnover_cr"] < MIN_TURNOVER_CR:
                skipped_liquidity += 1
                continue
            wtri = find_triangle(df, "weekly") if len(df) >= 300 else None
            dtri = find_triangle(df, "daily")
            tradable = lambda h: h if h and h["status"] != "FORMING" else None  # noqa: E731
            hit = tradable(wtri) or tradable(dtri) or find_outlier(df, st) or find_channel(df)
            if not hit:
                if wtri or dtri:
                    forming.append((sym, df, st, wtri or dtri))
                continue
        except Exception as e:  # noqa: BLE001
            print(f"  {sym}: {e}", file=sys.stderr)
            continue
        tf = hit.get("timeframe", "daily")
        if hit["status"] in ("BREAKING_OUT", "NEAR_BREAKOUT") and st["run_10d"] > MAX_RUN_10D:
            lines = [t for t in hit["trendlines"] if t["role"] == "resistance"]
            wait = lines[0]["points"][-1]["price"] if lines else hit["buy_around"]
            last = float(df["Close"].iloc[-1])
            if last > wait:
                why = (f"Up {st['run_10d'] * 100:.0f}% in the last two weeks, too fast to chase. "
                       f"Consider it if it pulls back to around {rupees(wait)}.")
            else:
                why = (f"Up {st['run_10d'] * 100:.0f}% in two weeks, then slipped back under {rupees(wait)}. "
                       f"Consider it only if it closes back above {rupees(wait)}.")
            watchlist.append({
                "symbol": sym, "name": meta.get(sym, (sym, ""))[0], "pattern_label": label_of(hit),
                "last_close": round(last, 2), "wait_for": round(wait, 2),
                "run_10d_pct": round(st["run_10d"] * 100, 1),
                "beats_nifty_3m_pct": round(st["beats_nifty_3m"] * 100, 1),
                "why": why,
            })
            continue

        near_high = st["pct_from_52w_high"] >= -0.03
        tags = []
        if tf == "weekly":
            tags.append("Weekly-chart pattern")
        if near_high:
            tags.append("At/near 52-week high")
        if st["beats_nifty_3m"] >= 0.10:
            tags.append("Beating the Nifty")
        if st["vol_ratio"] >= 1.3:
            tags.append("Heavy buying volume")
        if sym in owned:
            tags.append("Already in your portfolio - don't add more")

        # Ranking only (nothing is filtered out by these): strength vs the Nifty, new highs, volume,
        # pattern quality, bigger (weekly) patterns, and fresh breakouts.
        score = (
            max(0.0, st["beats_nifty_3m"]) * 100 * 0.5
            + max(0.0, st["beats_nifty_6m"]) * 100 * 0.2
            + (15 if near_high else 0)
            + min(st["vol_ratio"], 3) * 5
            + hit["touches"] * 2
            + (10 if hit["status"] == "BREAKING_OUT" else 6 if hit["status"] == "AT_SUPPORT" else 0)
            + (8 if hit["pattern"] == "52W_HIGH_BREAKOUT" else 0)
            + (8 if tf == "weekly" else 0)
            - (25 if sym in owned else 0)
        )

        name, industry = meta.get(sym, (sym, ""))
        buy, sl, tgt = hit["buy_around"], hit["stop_loss"], hit["target"]
        setups.append({
            "symbol": sym, "kite_symbol": f"NSE:{sym}", "name": name, "industry": industry,
            "pattern": hit["pattern"], "pattern_label": label_of(hit), "timeframe": tf,
            "status": hit["status"], "status_label": STATUS_LABEL[hit["status"]],
            "last_close": round(float(df["Close"].iloc[-1]), 2),
            "buy_around": round(buy, 2), "stop_loss": round(sl, 2), "target": round(tgt, 2),
            "risk_pct": round((buy - sl) / buy * 100, 1), "reward_pct": round((tgt - buy) / buy * 100, 1),
            "qty_for_2000": round(2000 / buy, 4),
            "explanation": hit["explanation"],
            "tags": tags,
            "beats_nifty_3m_pct": round(st["beats_nifty_3m"] * 100, 1),
            "high_52w": round(st["high_52w"], 2),
            "volume_vs_usual": round(st["vol_ratio"], 2),
            "already_owned": sym in owned,
            "score": round(score, 1),
            "trendlines": hit["trendlines"],
            "candles": candles_json(df, tf),
        })

    setups.sort(key=lambda s: s["score"], reverse=True)
    if args.top:
        setups = setups[: args.top]

    forming = [f for f in forming if float(f[1]["Close"].iloc[-1]) < f[3]["breakout_above"]]  # still below the ceiling
    forming.sort(key=lambda f: (f[3]["timeframe"] == "weekly", f[2]["beats_nifty_3m"]), reverse=True)
    forming_out = []
    for sym, df, st, tri in forming[:FORMING_OUT]:
        close = float(df["Close"].iloc[-1])
        forming_out.append({
            "symbol": sym, "kite_symbol": f"NSE:{sym}", "name": meta.get(sym, (sym, ""))[0],
            "industry": meta.get(sym, (sym, ""))[1],
            "pattern": tri["pattern"], "pattern_label": label_of(tri), "timeframe": tri["timeframe"],
            "status": "FORMING", "status_label": STATUS_LABEL["FORMING"],
            "last_close": round(close, 2), "breakout_above": tri["breakout_above"], "support_at": tri["support_at"],
            "to_breakout_pct": round((tri["breakout_above"] / close - 1) * 100, 1),
            "explanation": tri["explanation"], "tags": [], "already_owned": sym in owned,
            "beats_nifty_3m_pct": round(st["beats_nifty_3m"] * 100, 1),
            "trendlines": tri["trendlines"], "candles": candles_json(df, tri["timeframe"]),
        })

    # Sectors (yfinance, cached) for everything we show or hold, then today's top picks:
    # best-scoring buyable setups, at most MAX_PER_SECTOR per sector including what's already held.
    held = [p["symbol"] for p in pf["open_positions"]] + [o["symbol"] for o in pf.get("pending_orders", [])]
    sectors = load_sectors([s["symbol"] for s in setups] + [f["symbol"] for f in forming_out] + held)
    for item in setups + forming_out:
        item["sector"] = sectors.get(item["symbol"], "Other")
    per_sector: dict[str, int] = {}
    for h in held:
        per_sector[sectors.get(h, "Other")] = per_sector.get(sectors.get(h, "Other"), 0) + 1
    top_picks = []
    for s_ in setups:
        if len(top_picks) >= TOP_PICKS:
            break
        sec = s_["sector"]
        if s_["already_owned"] or s_["status"] not in ("BREAKING_OUT", "AT_SUPPORT"):
            continue
        if sec != "Other" and per_sector.get(sec, 0) >= MAX_PER_SECTOR:
            continue
        per_sector[sec] = per_sector.get(sec, 0) + 1
        s_["top_pick"] = True
        s_["tags"].insert(0, "Top pick today")
        top_picks.append(s_["symbol"])

    if args.earnings:
        for s_ in [s_ for s_ in setups if s_["pattern"] == "52W_HIGH_BREAKOUT"][:15]:
            g = earnings_growth(f"{s_['symbol']}.NS")
            if g is not None:
                s_["profit_growth_yoy_pct"] = round(g * 100, 1)
                if g >= 0.20:
                    s_["tags"].append("Profits growing fast")

    as_of = max(df.index[-1] for df in data.values()).date().isoformat() if data else None
    universe_name = "Custom list" if args.symbols else ("All NSE stocks" if args.universe == "all" else "Nifty 500")
    out = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "as_of": as_of,
        "universe": universe_name,
        "scanned": scanned,
        "skipped_illiquid": skipped_liquidity,
        "market": market_mood(idx),
        "top_picks": top_picks,
        "setups": setups,
        "forming": forming_out,
        "watchlist": sorted(watchlist, key=lambda w: -w["beats_nifty_3m_pct"]),
    }
    OUT.write_text(json.dumps(out, separators=(",", ":")))

    print(f"\nScanned {scanned} stocks (as of {as_of}); {skipped_liquidity} skipped as too thinly traded. "
          f"{out['market']['text']}")
    print(f"Found {len(setups)} setups -> {OUT.relative_to(ROOT)}\n")
    print(f" {'Stock':<12}{'Pattern':<36}{'Status':<22}{'Buy':>9}{'Stop':>9}{'Target':>9}{'Risk':>6}{'Gain':>6}  Sector")
    for s_ in setups:
        print(f" {s_['symbol']:<12}{s_['pattern_label'][:35]:<36}{s_['status_label']:<22}{s_['buy_around']:>9,.1f}"
              f"{s_['stop_loss']:>9,.1f}{s_['target']:>9,.1f}{s_['risk_pct']:>5.1f}%{s_['reward_pct']:>5.1f}%"
              f"  {s_['sector']}{'  <- TOP PICK' if s_.get('top_pick') else ''}{'  (owned)' if s_['already_owned'] else ''}")
    if out["watchlist"]:
        print(f"\n Watchlist - ran too fast; wait for a pullback ({len(out['watchlist'])}):")
        for w in out["watchlist"]:
            print(f"  {w['symbol']:<12} up {w['run_10d_pct']:.0f}% in 10 days, now {w['last_close']:,.1f}; wait for ~{w['wait_for']:,.1f}")
    print(f"\n Still forming (not ready yet): {len(out['forming'])} triangles exported.")
    print(f" Top picks today (max {MAX_PER_SECTOR} per sector incl. holdings): {', '.join(top_picks) or 'none'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
