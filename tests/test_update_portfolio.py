import sys, json, copy
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import update_portfolio as U, pandas as pd
base = json.load(open(ROOT / "data" / "portfolio.json"))
def bars(rows):  # (date, o,h,l,c)
    return pd.DataFrame([dict(Open=o,High=h,Low=l,Close=c,Volume=1) for _,o,h,l,c in rows],
                        index=pd.to_datetime([d for d,*_ in rows]))
hist = [("2026-11-27",1,1,1,1),("2026-12-04",1,1,1,1)]
# Fixed test positions (independent of the live portfolio file).
FIX = {  # symbol: (entry, stop, target, last close, stop_type)
    "EICHERMOT": (8175, 7760, 8990, 8100, "FIXED"),
    "TIMEX": (708, 655, 815, 700, "FIXED"),
    "BEL": (312, 402, 348, 420.55, "TRAILING"),
    "SUNPHARMA": (1810, 1745, 1960, 1872.4, "FIXED"),
    "DLF": (795, 752, 880, 799, "FIXED"),
}
def make_pos(sym):
    e, sl, t, c, st = FIX[sym]
    return {"symbol": sym, "yf_ticker": sym + ".NS", "entry_price": e, "qty": round(2000 / e, 4),
            "invested": 2000.0, "stop_loss": sl, "target": t, "stop_type": st,
            "target_active": st != "TRAILING", "last_price": c, "last_price_date": "2026-12-04",
            "last_processed_date": "2026-12-04"}
def scenario(sym, rows, auto=False):
    pf = copy.deepcopy(base)
    pf["closed_positions"] = []; pf["pending_exits"] = []; pf["pending_orders"] = []
    pf["open_positions"] = [make_pos(sym)]
    pos = pf["open_positions"][0]
    h = [(d, pos["last_price"],pos["last_price"],pos["last_price"],pos["last_price"]) for d,*_ in hist]
    U.fetch_daily = lambda t, s: {pos["yf_ticker"]: bars(h + rows)}
    ev, sug = U.process(pf, auto)
    return pf, ev
cases = [
 ("EICHERMOT stop hit intraday", "EICHERMOT", [("2026-12-07",8100,8150,7750,7800)], "STOP at 7,760"),
 ("EICHERMOT gap-down below stop", "EICHERMOT", [("2026-12-07",7600,7650,7500,7550)], "STOP at 7,600"),
 ("TIMEX target hit", "TIMEX", [("2026-12-07",770,820,765,810)], "TARGET at 815"),
 ("TIMEX touches both -> stop first", "TIMEX", [("2026-12-07",700,820,650,800)], "STOP at 655"),
 ("BEL far above target, no exit (trailing)", "BEL", [("2026-12-07",421,440,415,438)], None),
 ("BEL trailing stop hit", "BEL", [("2026-12-07",410,412,398,400)], "TRAILING STOP at 402"),
 ("SUNPHARMA +5% close -> breakeven", "SUNPHARMA", [("2026-12-07",1880,1905,1875,1901)], "1,745.00 -> 1,810.00"),
 ("DLF quiet day, nothing", "DLF", [("2026-12-07",800,805,790,801)], None),
]
ok = True
for name, sym, rows, expect in cases:
    pf, ev = scenario(sym, rows)
    msgs = " | ".join(m for _,_,m in ev)
    passed = (expect in msgs) if expect else (not ev and len(pf["open_positions"])==1)
    ok &= passed
    print(("PASS" if passed else "FAIL"), name, "->", msgs or "(no events)")
# idempotency: re-processing same day does nothing
pf, ev = scenario("DLF", [("2026-12-07",800,805,790,801)])
U.fetch_daily = lambda t,s: {"DLF.NS": bars([("2026-12-07",800,805,790,801)])}
ev2,_ = U.process(pf, False); print("PASS" if not ev2 and pf["open_positions"][0]["last_processed_date"]=="2026-12-07" else "FAIL", "rerun same day is a no-op")
# pending orders: fill at the next open, skip gaps > 2% or opens at/below the stop
def pend(rows):
    pf = copy.deepcopy(base); pf["open_positions"] = []; pf["closed_positions"] = []; pf["pending_exits"] = []
    pf["pending_orders"] = [{"symbol": "PWL", "yf_ticker": "PWL.NS", "buy_around": 139.08, "stop_loss": 127.59,
                             "target": 159.94, "placed_date": "2026-12-04", "max_gap_pct": 2.0}]
    U.fetch_daily = lambda t, s: {tk: bars(rows) for tk in t}
    ev, _ = U.process(pf, False)
    return pf, " | ".join(m for _, _, m in ev)
for name, rows, check in [
    ("order fills at Monday open", [("2026-12-07", 140, 142, 138, 141)],
     lambda pf, m: pf["open_positions"] and pf["open_positions"][0]["entry_price"] == 140 and not pf["pending_orders"]),
    ("order skipped on >2% gap up", [("2026-12-07", 143, 145, 142, 144)],
     lambda pf, m: not pf["open_positions"] and "not chasing" in m and not pf["pending_orders"]),
    ("order skipped when opening below stop", [("2026-12-07", 127, 128, 125, 126)],
     lambda pf, m: not pf["open_positions"] and "below its stop" in m),
    ("filled then stopped out same day", [("2026-12-07", 139, 140, 127, 128)],
     lambda pf, m: not pf["open_positions"] and "STOP at 127.59" in m),
    ("order waits if Monday not traded yet", [("2026-12-04", 139, 140, 138, 139)],
     lambda pf, m: pf["pending_orders"] and not pf["open_positions"]),
]:
    pf, msgs = pend(rows)
    passed = bool(check(pf, msgs)); ok &= passed
    print(("PASS" if passed else "FAIL"), name, "->", msgs or "(no events)")
# planned sells: close at the next open, whatever the stop or target do later that day
def sell(rows):
    pf = copy.deepcopy(base); pf["closed_positions"] = []; pf["pending_orders"] = []
    pf["open_positions"] = [make_pos("DLF")]
    pf["pending_exits"] = [{"symbol": "DLF", "reason": "SOLD: not breaking out", "placed_date": "2026-12-04"}]
    U.fetch_daily = lambda t, s: {tk: bars(hist + rows) for tk in t}
    ev, _ = U.process(pf, False)
    return pf, " | ".join(m for _, _, m in ev)
for name, rows, check in [
    ("planned sell fills at next open", [("2026-12-07", 790, 900, 700, 800)],
     lambda pf, m: not pf["open_positions"] and pf["closed_positions"][0]["exit_price"] == 790 and not pf["pending_exits"]),
    ("planned sell waits for the session", [],
     lambda pf, m: pf["open_positions"] and pf["pending_exits"]),
]:
    pf, msgs = sell(rows)
    passed = bool(check(pf, msgs)); ok &= passed
    print(("PASS" if passed else "FAIL"), name, "->", msgs or "(no events)")
print("ALL OK" if ok else "SOME FAILED"); sys.exit(0 if ok else 1)
