#!/usr/bin/env python3
"""
Copy a trimmed snapshot of data/scanner_data.json and data/portfolio.json into
triangle_finder.html, so the page still shows real setups when it is opened
directly from disk (browsers block fetch() on file:// URLs).
"""
import json
import re
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = ROOT / "triangle_finder.html"
PER_TAB = 10  # setups kept per tab in the snapshot

scan = json.loads((ROOT / "data" / "scanner_data.json").read_text())
pf = json.loads((ROOT / "data" / "portfolio.json").read_text())
pats = [s for s in scan["setups"] if s["pattern"] != "52W_HIGH_BREAKOUT"][:PER_TAB]
outs = [s for s in scan["setups"] if s["pattern"] == "52W_HIGH_BREAKOUT"][:PER_TAB]
scan = {**scan, "setups": pats + outs, "forming": scan.get("forming", [])[:PER_TAB]}
scan.pop("nifty_candles", None)
snap = {"saved_at": datetime.now().strftime("%d %b %Y %H:%M"), "scan": scan, "portfolio": pf}

blob = json.dumps(snap, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/")
html = HTML.read_text()
pat = re.compile(r'(<script id="snapshot" type="application/json">)(.*?)(</script>)', re.S)
if not pat.search(html):
    raise SystemExit("snapshot <script> block not found in triangle_finder.html")
HTML.write_text(pat.sub(lambda m: m.group(1) + blob + m.group(3), html, count=1))
print(f"Embedded snapshot: {len(pats)} pattern setups, {len(outs)} leaders, "
      f"{len(pf['open_positions'])} open positions -> {HTML.name} ({len(blob) // 1024} KB)")
