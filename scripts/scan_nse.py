#!/usr/bin/env python3
"""
TriangleFinder - Nifty 500 pattern scanner.

Looks for four kinds of setups on daily NSE candles (yfinance, .NS suffix):

  ASCENDING_TRIANGLE    flat ceiling + rising floor (buyers getting more eager)
  SYMMETRICAL_TRIANGLE  falling ceiling + rising floor (price coiling tighter)
  YEARLY_CHANNEL        a 1-year rising channel, price near its floor or breaking above it
  52W_HIGH_BREAKOUT     fresh 52-week high, beating the Nifty 50, with heavy volume (the "outliers")

For every setup it computes Buy Around / Stop Loss / Target levels, a 2-sentence
plain-English explanation, the trendline coordinates and ~1 year of real OHLCV candles,
and writes everything to data/scanner_data.json for triangle_finder.html.

Usage:
  python scripts/scan_nse.py                 # full Nifty 500 scan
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
PORTFOLIO = ROOT / "data" / "portfolio.json"
UNIVERSE_URLS = [
    "https://archives.nseindia.com/content/indices/ind_nifty500list.csv",
    "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv",
]
INDEX = "^NSEI"

# --- tunables -----------------------------------------------------------------
PIVOT_K = 5                 # a swing high/low must be the extreme of +-5 days
TRI_LOOKBACK = 130          # triangles are searched in the last ~6 months
TRI_MIN_SPAN = 25           # a triangle must span at least ~5 weeks
TRI_MIN_TOUCHES = 5         # at least 5 swing points must sit on the two lines combined
TRI_RECENT_ANCHOR = 45      # the last touch of each line must be within ~2 months
LINE_TOL = 0.015            # closes may poke 1.5% through a line before it's "broken"
TOUCH_TOL = 0.015           # a pivot within 1.5% of a line counts as a touch
FLAT_TOL = 0.035            # ceiling that moves <3.5% over the pattern counts as flat
NEAR_BREAKOUT = 0.05        # within 5% under the ceiling = "close to breaking out"
MAX_CHASE = 0.04            # more than 4% above the breakout line = too late to chase
MAX_RISK = 0.10             # skip setups whose stop is more than 10% away
MIN_RR = 1.5                # need at least 1.5x reward for the risk
TARGET_CAP = 0.15           # profit-booking rule: target no more than +15%
TARGET_FLOOR = 0.08         # and not less than +8% (not worth the trade otherwise)
MIN_PRICE = 30.0
MIN_TURNOVER_CR = 5.0       # median daily traded value, in crores
SUPPORT_ZONE = 0.03         # within 3% above a floor line = "at support"
SUPPORT_MIN_TOUCHES = 3     # the floor must have held at least 3 times to count as strong support
SUPPORT_MIN_GAIN = 0.05     # a support buy needs at least 5% of room up to the ceiling
FORMING_OUT = 25            # how many still-forming triangles to export
MAX_RUN_10D = 0.10          # up >10% in 10 days = don't chase; watchlist it until it pulls back (M&M, BLUESTARCO)
CANDLES_OUT = 260           # ~1 year of candles exported per setup


# ============================================================================ data

def load_universe(limit: int | None, symbols: list[str] | None) -> pd.DataFrame:
    if symbols:
        return pd.DataFrame({"Symbol": symbols, "Company Name": symbols, "Industry": ""})
    df = None
    for url in UNIVERSE_URLS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            txt = urllib.request.urlopen(req, timeout=30).read().decode("utf-8")
            df = pd.read_csv(io.StringIO(txt))
            df.to_csv(UNIVERSE_CACHE, index=False)
            break
        except Exception as e:  # noqa: BLE001
            print(f"  could not fetch {url}: {e}", file=sys.stderr)
    if df is None:
        if not UNIVERSE_CACHE.exists():
            sys.exit("No Nifty 500 list available (network failed and no cached data/nifty500.csv).")
        print("  using cached data/nifty500.csv", file=sys.stderr)
        df = pd.read_csv(UNIVERSE_CACHE)
    df = df[df.get("Series", "EQ") == "EQ"] if "Series" in df else df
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
                if len(df) >= 200:
                    out[t] = df
            except Exception:  # noqa: BLE001
                pass
    return out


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


def best_line(piv: list[int], price: np.ndarray, close: np.ndarray, n: int, side: str) -> tuple[Line, int] | None:
    """
    Pick the line through two pivots that the most other pivots touch, without
    closes cutting through it between its first anchor and (n - 3).
    side='upper' -> a flat or falling ceiling that closes stay below;
    side='lower' -> a rising floor that closes stay above.
    """
    best, best_key = None, None
    for a_pos in range(len(piv)):
        for b_pos in range(a_pos + 1, len(piv)):
            a, b = piv[a_pos], piv[b_pos]
            if b - a < 10 or (n - 1) - b > TRI_RECENT_ANCHOR:
                continue
            ln = Line(a, price[a], b, price[b])
            if side == "lower" and ln.slope <= 0:
                continue
            if side == "upper" and (ln.at(b) - ln.p1) / ln.p1 > FLAT_TOL:
                continue
            seg = np.arange(a, max(a + 1, n - 3))
            vals = ln.at(seg)
            if np.any(vals <= 0):
                continue
            if side == "upper" and np.any(close[seg] > vals * (1 + LINE_TOL)):
                continue
            if side == "lower" and np.any(close[seg] < vals * (1 - LINE_TOL)):
                continue
            touches = sum(1 for p in piv if p >= a and abs(price[p] - ln.at(p)) / ln.at(p) <= TOUCH_TOL)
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


def find_triangle(df: pd.DataFrame) -> dict | None:
    sub = df.iloc[-TRI_LOOKBACK:]
    off = len(df) - len(sub)
    hi, lo, cl = sub["High"].values, sub["Low"].values, sub["Close"].values
    n = len(sub)
    ph, pl = pivots(hi, PIVOT_K, "high"), pivots(lo, PIVOT_K, "low")
    up = best_line(ph, hi, cl, n, "upper")
    dn = best_line(pl, lo, cl, n, "lower")
    if not up or not dn:
        return None
    (U, u_t), (L, l_t) = up, dn
    start = min(U.i1, L.i1)
    span = (n - 1) - start
    if span < TRI_MIN_SPAN or L.slope <= 0 or u_t + l_t < TRI_MIN_TOUCHES:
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
    if above > MAX_CHASE:
        return None  # already ran away; don't chase
    broke_recently = above > 0 and any(cl[-j] <= U.at(last - j + 1) for j in range(2, 6))
    if above > 0 and not broke_recently:
        return None  # broke out a while ago; stale

    first_month = month(sub, start)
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
    base = {"pattern": kind, "touches": u_t + l_t, "trendlines": lines,
            "breakout_above": round(u_now, 2), "support_at": round(l_now, 2)}

    # 1) At or near the breakout line: buy the breakout.
    if above > 0 or -above <= NEAR_BREAKOUT:
        height = U.at(start) - L.at(start)
        if above > 0:
            status, buy = "BREAKING_OUT", close
        else:
            status, buy = "NEAR_BREAKOUT", u_now * 1.005
        sl = l_now * 0.99  # just under today's rising floor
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


def find_channel(df: pd.DataFrame) -> dict | None:
    sub = df.iloc[-250:]
    off = len(df) - len(sub)
    n = len(sub)
    x = np.arange(n)
    cl, hi, lo = sub["Close"].values, sub["High"].values, sub["Low"].values
    slope, icpt = np.polyfit(x, cl, 1)
    fit = slope * x + icpt
    if fit[0] <= 0 or slope <= 0:
        return None
    ss_res = float(((cl - fit) ** 2).sum())
    ss_tot = float(((cl - cl.mean()) ** 2).sum())
    r2 = 1 - ss_res / ss_tot if ss_tot else 0
    yearly_gain = fit[-1] / fit[0] - 1
    if r2 < 0.75 or yearly_gain < 0.15:
        return None
    up_off = float(np.percentile(hi - fit, 97))
    lo_off = float(np.percentile(lo - fit, 3))
    top, bot = fit[-1] + up_off, fit[-1] + lo_off
    width = (top - bot) / fit[-1]
    if width > 0.40 or bot <= 0:
        return None

    close = cl[-1]
    pos = (close - bot) / (top - bot)
    if close > top and close / top - 1 <= MAX_CHASE:
        status, buy = "BREAKING_OUT", close
        sl = max(bot, fit[-1]) * 0.98
        tgt = cap_target(buy, buy * (1 + TARGET_CAP))
        s2 = (f"It is now pushing above the top of that channel, a sign the trend is speeding up; "
              f"buy around {rupees(buy)}, exit below {rupees(sl)}, and book profit near {rupees(tgt)}.")
    elif 0 <= pos <= 0.30:
        status, buy = "AT_SUPPORT", close
        sl = bot * 0.97
        tgt = support_target(buy, top)
        if not tgt:
            return None
        s2 = (f"It is now resting near the bottom of that channel, where buyers have stepped in before; "
              f"buy around {rupees(buy)}, exit below {rupees(sl)}, and sell near the top of the channel at {rupees(tgt)}.")
    else:
        return None
    if not levels_ok(buy, sl, tgt):
        return None
    s1 = (f"For the past year this stock has climbed steadily inside a rising channel, "
          f"gaining about {yearly_gain * 100:.0f}% along the way.")
    return {
        "pattern": "YEARLY_CHANNEL", "status": status, "buy_around": buy, "stop_loss": sl, "target": tgt,
        "explanation": f"{s1} {s2}", "touches": 0, "channel_fit": round(r2, 2),
        "trendlines": [
            {"label": "Channel top", "role": "resistance",
             "points": [{"date": dstr(df, off), "price": round(fit[0] + up_off, 2)},
                        {"date": dstr(df, off + n - 1), "price": round(top, 2)}]},
            {"label": "Channel floor", "role": "support",
             "points": [{"date": dstr(df, off), "price": round(fit[0] + lo_off, 2)},
                        {"date": dstr(df, off + n - 1), "price": round(bot, 2)}]},
        ],
    }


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
    "YEARLY_CHANNEL": "Yearly Channel",
    "52W_HIGH_BREAKOUT": "52-Week High Breakout",
}
STATUS_LABEL = {
    "BREAKING_OUT": "Breaking out now",
    "NEAR_BREAKOUT": "Close to breaking out",
    "AT_SUPPORT": "Buying at support",
    "FORMING": "Still forming",
}


def candles_json(df: pd.DataFrame) -> list[dict]:
    return [{"d": ix.date().isoformat(), "o": round(float(r.Open), 2), "h": round(float(r.High), 2),
             "l": round(float(r.Low), 2), "c": round(float(r.Close), 2), "v": int(r.Volume)}
            for ix, r in df.iloc[-CANDLES_OUT:].iterrows()]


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
    ap.add_argument("--limit", type=int, help="scan only the first N Nifty 500 stocks")
    ap.add_argument("--symbols", help="comma-separated NSE symbols to scan instead of the Nifty 500")
    ap.add_argument("--top", type=int, default=60, help="max setups to export (default 60)")
    ap.add_argument("--earnings", action="store_true", help="check profit growth for top 15 outliers")
    args = ap.parse_args()

    uni = load_universe(args.limit, args.symbols.split(",") if args.symbols else None)
    meta = {r["Symbol"]: (r.get("Company Name", r["Symbol"]), r.get("Industry", "")) for _, r in uni.iterrows()}
    tickers = [f"{s}.NS" for s in meta]
    start = date.today() - timedelta(days=420)

    print(f"Scanning {len(tickers)} stocks ...", file=sys.stderr)
    data = download(tickers + [INDEX], start)
    if INDEX not in data:
        sys.exit("Could not download the Nifty 50 index (^NSEI).")
    idx = data.pop(INDEX)
    owned = set()
    if PORTFOLIO.exists():
        owned = {p["symbol"] for p in json.loads(PORTFOLIO.read_text())["open_positions"]}

    setups, watchlist, forming, scanned, skipped_liquidity = [], [], [], 0, 0
    for t, df in data.items():
        sym = t[:-3]
        scanned += 1
        try:
            st = strength(df, idx["Close"])
            if df["Close"].iloc[-1] < MIN_PRICE or st["turnover_cr"] < MIN_TURNOVER_CR:
                skipped_liquidity += 1
                continue
            tri = find_triangle(df)
            hit = (tri if tri and tri["status"] != "FORMING" else None) or find_outlier(df, st) or find_channel(df)
            if not hit and tri:
                forming.append((sym, df, st, tri))
                continue
        except Exception as e:  # noqa: BLE001
            print(f"  {sym}: {e}", file=sys.stderr)
            continue
        if not hit:
            continue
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
                "symbol": sym, "name": meta.get(sym, (sym, ""))[0], "pattern_label": PATTERN_LABEL[hit["pattern"]],
                "last_close": round(last, 2), "wait_for": round(wait, 2),
                "run_10d_pct": round(st["run_10d"] * 100, 1),
                "beats_nifty_3m_pct": round(st["beats_nifty_3m"] * 100, 1),
                "why": why,
            })
            continue

        near_high = st["pct_from_52w_high"] >= -0.03
        tags = []
        if near_high:
            tags.append("At/near 52-week high")
        if st["beats_nifty_3m"] >= 0.10:
            tags.append("Beating the Nifty")
        if st["vol_ratio"] >= 1.3:
            tags.append("Heavy buying volume")
        if sym in owned:
            tags.append("Already in your portfolio - don't add more")

        # Ranking: outlier strength first (the user's edge), then pattern quality and fresh breakouts.
        score = (
            max(0.0, st["beats_nifty_3m"]) * 100 * 0.5
            + max(0.0, st["beats_nifty_6m"]) * 100 * 0.2
            + (15 if near_high else 0)
            + min(st["vol_ratio"], 3) * 5
            + hit["touches"] * 2
            + (10 if hit["status"] == "BREAKING_OUT" else 6 if hit["status"] == "AT_SUPPORT" else 0)
            + (8 if hit["pattern"] == "52W_HIGH_BREAKOUT" else 0)
            - (25 if sym in owned else 0)
        )

        name, industry = meta.get(sym, (sym, ""))
        buy, sl, tgt = hit["buy_around"], hit["stop_loss"], hit["target"]
        setups.append({
            "symbol": sym, "kite_symbol": f"NSE:{sym}", "name": name, "industry": industry,
            "pattern": hit["pattern"], "pattern_label": PATTERN_LABEL[hit["pattern"]],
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
            "candles": candles_json(df),
        })

    setups.sort(key=lambda s: s["score"], reverse=True)
    setups = setups[: args.top]

    forming.sort(key=lambda f: f[2]["beats_nifty_3m"], reverse=True)
    forming_out = []
    forming = [f for f in forming if float(f[1]["Close"].iloc[-1]) < f[3]["breakout_above"]]  # still below the ceiling
    for sym, df, st, tri in forming[:FORMING_OUT]:
        close = float(df["Close"].iloc[-1])
        forming_out.append({
            "symbol": sym, "kite_symbol": f"NSE:{sym}", "name": meta.get(sym, (sym, ""))[0],
            "industry": meta.get(sym, (sym, ""))[1],
            "pattern": tri["pattern"], "pattern_label": PATTERN_LABEL[tri["pattern"]],
            "status": "FORMING", "status_label": STATUS_LABEL["FORMING"],
            "last_close": round(close, 2), "breakout_above": tri["breakout_above"], "support_at": tri["support_at"],
            "to_breakout_pct": round((tri["breakout_above"] / close - 1) * 100, 1),
            "explanation": tri["explanation"], "tags": [], "already_owned": sym in owned,
            "beats_nifty_3m_pct": round(st["beats_nifty_3m"] * 100, 1),
            "trendlines": tri["trendlines"], "candles": candles_json(df),
        })

    if args.earnings:
        for s in [s for s in setups if s["pattern"] == "52W_HIGH_BREAKOUT"][:15]:
            g = earnings_growth(f"{s['symbol']}.NS")
            if g is not None:
                s["profit_growth_yoy_pct"] = round(g * 100, 1)
                if g >= 0.20:
                    s["tags"].append("Profits growing fast")

    as_of = max(df.index[-1] for df in data.values()).date().isoformat() if data else None
    out = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "as_of": as_of,
        "universe": "Custom list" if args.symbols else "Nifty 500",
        "scanned": scanned,
        "skipped_illiquid": skipped_liquidity,
        "market": market_mood(idx),
        "nifty_candles": [
            {"d": ix.date().isoformat(), "c": round(float(r.Close), 2)} for ix, r in idx.iloc[-CANDLES_OUT:].iterrows()
        ],
        "setups": setups,
        "forming": forming_out,
        "watchlist": sorted(watchlist, key=lambda w: -w["beats_nifty_3m_pct"]),
    }
    OUT.write_text(json.dumps(out, separators=(",", ":")))

    print(f"\nScanned {scanned} stocks (as of {as_of}). {out['market']['text']}")
    print(f"Found {len(setups)} setups -> {OUT.relative_to(ROOT)}\n")
    print(f" {'Stock':<12}{'Pattern':<24}{'Status':<24}{'Buy':>9}{'Stop':>9}{'Target':>9}{'Risk':>7}{'Gain':>7}  Beats Nifty")
    for s in setups:
        print(f" {s['symbol']:<12}{s['pattern_label']:<24}{s['status_label']:<24}{s['buy_around']:>9,.1f}"
              f"{s['stop_loss']:>9,.1f}{s['target']:>9,.1f}{s['risk_pct']:>6.1f}%{s['reward_pct']:>6.1f}%"
              f"  {s['beats_nifty_3m_pct']:+.0f}%{'  (owned)' if s['already_owned'] else ''}")
    if out["watchlist"]:
        print(f"\n Watchlist - strong but ran too fast; wait for a pullback ({len(out['watchlist'])}):")
        for w in out["watchlist"]:
            print(f"  {w['symbol']:<12} up {w['run_10d_pct']:.0f}% in 10 days, now {w['last_close']:,.1f}; wait for ~{w['wait_for']:,.1f}")
    print(f"\n Still forming (not ready yet): {len(out['forming'])} triangles exported.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
