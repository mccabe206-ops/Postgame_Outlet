"""Closing-line value (CLV) for every suggestion in the tracker. Read/write data/suggestions.json only.

Beating the closing price is the fastest honest signal that our bets are good: win-loss takes
hundreds of bets to mean anything, CLV shows up in dozens.

`snapshot` (run hourly by launchd com.mccabe.powerratings.clv) — for each pending suggestion whose game
hasn't kicked off, records the current Polymarket price of OUR side (and the ESPN consensus spread/total).
The last snapshot before kickoff is the close. Stored on the suggestion as:
  clv = {entry_buy, first_mid, close_mid, close_buy, price_clv (close_mid - first_mid, + = market moved our way),
         vs_entry (close_mid - entry_buy),
         espn_open, espn_close, at, n}

`report` — average CLV across bets, and per bet.

CLI:  python3 clv.py snapshot | report
"""

import math
import sys
from datetime import datetime, timezone

import generate_site
import suggestions as S

FEE = 0.095   # Polymarket taker fee ~ FEE * p * (1 - p)


def _entry_buy(s):
    """The buy price before fees. price_prob was logged fee-included: solve q + FEE*q*(1-q) = P."""
    if s.get("entry_buy"):
        return s["entry_buy"]
    P = s.get("price_prob")
    if not P:
        return None
    a, b, c = -FEE, 1 + FEE, -P
    return round((-b + math.sqrt(b * b - 4 * a * c)) / (2 * a), 3)


def _nick():
    out = {}
    for full, (a, *_rest) in generate_site.TEAM.items():
        out[{"WAS": "WSH", "LA": "LAR"}.get(a, a)] = full.split()[-1]
        out[a] = full.split()[-1]
    return out


def _espn_line(eid):
    try:
        pc = (S._fetch(eid) or {}).get("pickcenter") or []
    except Exception:  # noqa: BLE001
        return None
    if not pc:
        return None
    return {"spread": pc[0].get("spread"), "total": pc[0].get("overUnder"), "details": pc[0].get("details")}


def snapshot():
    doc = S.load()
    now = datetime.now(timezone.utc)
    nick, n = _nick(), 0
    for s in doc["suggestions"]:
        g = s.get("game") or {}
        if s.get("result") != "pending" or not g.get("kickoff") or "legs" in (s.get("grade") or {}):
            continue
        k = datetime.fromisoformat(g["kickoff"].replace("Z", "+00:00") if len(g["kickoff"]) > 17
                                   else g["kickoff"].replace("Z", ":00+00:00"))
        hrs = (k - now).total_seconds() / 3600
        if hrs <= 0 or hrs > 24 * 7:
            continue
        p = S._pm_price(s["grade"], S._pm_markets(g), nick)
        line = _espn_line(g.get("espn_id")) if g.get("espn_id") else None
        c = s.setdefault("clv", {"entry_buy": _entry_buy(s), "n": 0})
        if p and p.get("mid") is not None:
            c.setdefault("first_mid", round(p["mid"], 3))
            c["close_mid"], c["close_buy"] = round(p["mid"], 3), p.get("buy")
            # CLV = how far the market's midpoint moved toward our side since we suggested it
            # (mid-to-mid, so the bid/ask spread doesn't count against us); vs_entry includes the spread
            c["price_clv"] = round(c["close_mid"] - c["first_mid"], 3)
            if c.get("entry_buy"):
                c["vs_entry"] = round(c["close_mid"] - c["entry_buy"], 3)
        if line:
            c.setdefault("espn_open", line)
            c["espn_close"] = line
        c["at"], c["n"] = S._now(), c.get("n", 0) + 1
        n += 1
    S.save(doc)
    print(f"[{S._now()}] CLV snapshot: {n} open suggestions priced")


def report():
    doc = S.load()
    rows = [s for s in doc["suggestions"] if (s.get("clv") or {}).get("price_clv") is not None]
    if not rows:
        print("No CLV recorded yet.")
        return
    bets = [s for s in rows if s.get("size_u")]
    for s in rows:
        c = s["clv"]
        print(f"{s['week']:>2} {s['bet']:14} entry {c['entry_buy']}  close {c['close_mid']}  CLV {c['price_clv']:+.3f}"
              f"  {'(bet ' + str(s['size_u']) + 'u)' if s.get('size_u') else '(info)'}  {s.get('result')}")
    if bets:
        avg = sum(s["clv"]["price_clv"] for s in bets) / len(bets)
        beat = sum(1 for s in bets if s["clv"]["price_clv"] > 0)
        print(f"\nBets: {len(bets)}, beat the close {beat}/{len(bets)}, average CLV {avg:+.3f} "
              f"({avg * 100:+.1f} cents per $1 contract)")


if __name__ == "__main__":
    {"snapshot": snapshot, "report": report}.get((sys.argv[1:] or ["report"])[0], report)()
