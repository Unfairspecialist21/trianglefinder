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
def scenario(sym, rows, auto=False):
    pf = copy.deepcopy(base)
    pf["open_positions"] = [p for p in pf["open_positions"] if p["symbol"]==sym]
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
print("ALL OK" if ok else "SOME FAILED"); sys.exit(0 if ok else 1)
