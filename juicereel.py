"""JuiceReel reader: Sean's betting history + the public leaderboards (read-only).

JuiceReel's site uses a public JSON API (no login needed for public profiles):
    /api/bets/<userId>/settled?page=N     settled bets, 10 per page, newest first
    /api/bets/<userId>/open               open bets (if the profile shares them)
    /api/analytics/<userId>?dateRange=1Y  profile summary
Everything is saved under data/juicereel/ (gitignored: private betting history).
Low volume: one request every ~2s, and incremental (stops once pages bring nothing new).
JuiceReel returned 403 after a fast ~113-page pull on 2026-12-14, so never pull the full
history quickly, and stop on a 403 rather than retrying. Never places, edits or syncs bets.

CLI:
    python3 juicereel.py pull [USER]            # fetch all settled bets -> data/juicereel/<user>_settled.json
    python3 juicereel.py report [USER]          # where the money is won and lost
    python3 juicereel.py open USER              # someone's open bets (e.g. a top bettor)
    python3 juicereel.py raw PATH               # GET any /api/... path (for exploring)
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "data", "juicereel")
BASE = "https://www.juicereel.com"
UA = {"User-Agent": "Mozilla/5.0 (Macintosh) pgo-research", "Accept": "application/json"}
DEFAULT_USER = "McCabe206"


def _get(path, accept_json=True):
    req = urllib.request.Request(BASE + path, headers=UA if accept_json else {"User-Agent": UA["User-Agent"]})
    data = urllib.request.urlopen(req, timeout=30).read()
    return json.loads(data) if accept_json else data.decode("utf-8", "replace")


def user_id(username):
    """Profile page embeds the numeric id the API needs."""
    cache = os.path.join(OUT, "user_ids.json")
    ids = json.load(open(cache)) if os.path.exists(cache) else {}
    if username in ids:
        return ids[username]
    html = _get(f"/users/{username}", accept_json=False)
    m = re.search(r'/api/(?:bets|analytics|calendarStats)/(\d+)', html) or \
        re.search(r'\\?"userId\\?":\s*(\d+)', html)
    if not m:
        raise SystemExit(f"could not find a user id on /users/{username}")
    ids[username] = int(m.group(1))
    os.makedirs(OUT, exist_ok=True)
    json.dump(ids, open(cache, "w"), indent=1)
    return ids[username]


def _leg(s):
    desc = s.get("scrapeDescription") or s.get("description") or ""
    league = desc.split(" | ")[0].strip() if " | " in desc else ""
    return {"type": s.get("subbetType"), "desc": desc, "position": s.get("position"), "value": s.get("value"),
            "odds": s.get("vig"), "live": bool(s.get("wasLiveBet")), "start": s.get("startDate"),
            "league": league, "league_id": s.get("leagueId"), "sport_id": s.get("sportId"), "metric": s.get("metric"), "player": bool(s.get("playerId") or s.get("scrapedPlayerId")),
            "result": {1: "Won", 2: "Lost", 3: "Push"}.get(s.get("resultStatusId"), s.get("resultStatusId"))}


LEAGUES = {1119: "NFL"}     # filled from descriptions at report time; seed the one we know


def league_names(bets):
    """leagueId -> name, learned from legs whose description starts with 'NFL | ...'."""
    names = dict(LEAGUES)
    for b in bets:
        for l in b["legs"]:
            if l.get("league") and l.get("league_id") and l["league_id"] not in names:
                names[l["league_id"]] = l["league"]
    return names


def compact(b):
    return {"id": b["id"], "placed": b.get("datePlaced"), "risk": b.get("irisk"), "to_win": b.get("iwin"),
            "net": b.get("netResult"), "result": b.get("result"), "odds": b.get("vig"), "legs_n": b.get("numTeam"),
            "bet_type": b.get("betTypeId"), "clv_pct": b.get("clvPct"), "site": b.get("siteId"),
            "legs": [_leg(s) for s in b.get("Subbets") or []]}


def pull(username=DEFAULT_USER, pause=2.0):
    uid = user_id(username)
    os.makedirs(OUT, exist_ok=True)
    path = os.path.join(OUT, f"{username}_settled.json")
    have = {b["id"]: b for b in json.load(open(path))} if os.path.exists(path) else {}
    page, new = 0, 0
    while True:
        try:
            d = _get(f"/api/bets/{uid}/settled?page={page}")["data"]["bets"]
        except urllib.error.HTTPError as e:
            if e.code in (403, 429):
                print(f"JuiceReel refused page {page} ({e.code}); keeping what we have. Do not retry today.",
                      file=sys.stderr)
                break
            raise
        rows = d["data"]["rows"]
        fresh = [compact(b) for b in rows if b["id"] not in have]
        for b in fresh:
            have[b["id"]] = b
        new += len(fresh)
        if not rows or page + 1 >= d.get("totalPages", 0) or (have and not fresh and page > 2):
            break   # incremental: stop once a few pages bring nothing new
        page += 1
        time.sleep(pause)
    bets = sorted(have.values(), key=lambda b: b["placed"] or "", reverse=True)
    if bets:
        json.dump(bets, open(path, "w"))
    return path, len(bets), new


def _market(b):
    if b["legs_n"] and b["legs_n"] > 1:
        return f'parlay {min(b["legs_n"], 6)}{"+" if b["legs_n"] >= 6 else ""} legs'
    leg = (b["legs"] or [{}])[0]
    t = (leg.get("type") or "?").lower()
    if leg.get("player") or "prop" in t:
        return "player prop"
    return {"spread": "spread", "moneyline": "moneyline", "total": "total", "teamtotal": "team total"}.get(
        t.replace(" ", "").replace("_", ""), t)


def _odds_bucket(o):
    if o is None:
        return "?"
    if o <= -200: return "-200 or shorter"
    if o < -115: return "-199 to -116"
    if o <= 115: return "-115 to +115"
    if o <= 200: return "+116 to +200"
    if o <= 500: return "+201 to +500"
    return "+501 or longer"


def _row(label, bs):
    n = len(bs)
    risk = sum(b["risk"] or 0 for b in bs)
    net = sum(b["net"] or 0 for b in bs)
    w = sum(b["result"] == "Won" for b in bs)
    l = sum(b["result"] == "Lost" for b in bs)
    return f'{label:34}{n:>5}{f"{w}-{l}":>10}{risk:>10.0f}{net:>+10.0f}{(net / risk * 100 if risk else 0):>+8.1f}%'


def report(username=DEFAULT_USER, since=None):
    bets = json.load(open(os.path.join(OUT, f"{username}_settled.json")))
    if since:
        bets = [b for b in bets if (b["placed"] or "") >= since]
    names = league_names(bets)
    head = f'{"":34}{"bets":>5}{"W-L":>10}{"risked":>10}{"net $":>10}{"ROI":>9}'
    groups = {
        "by year": lambda b: (b["placed"] or "")[:4],
        "straight vs parlay": lambda b: "parlay" if (b["legs_n"] or 1) > 1 else "straight",
        "market": _market,
        "league (straights)": lambda b: (names.get((b["legs"] or [{}])[0].get("league_id"))
                                         or (b["legs"] or [{}])[0].get("league") or "?") if (b["legs_n"] or 1) == 1 else None,
        "NFL straights by market": lambda b: _market(b) if (b["legs_n"] or 1) == 1 and
        names.get((b["legs"] or [{}])[0].get("league_id")) == "NFL" else None,
        "odds (straights)": lambda b: _odds_bucket(b["odds"]) if (b["legs_n"] or 1) == 1 else None,
        "live vs pregame (straights)": lambda b: ("live" if (b["legs"] or [{}])[0].get("live") else "pregame")
        if (b["legs_n"] or 1) == 1 else None,
        "stake size": lambda b: "$0-10" if (b["risk"] or 0) <= 10 else "$10-25" if b["risk"] <= 25
        else "$25-50" if b["risk"] <= 50 else "$50-100" if b["risk"] <= 100 else "$100+",
        "day of week": lambda b: datetime.strptime(b["placed"][:10], "%Y-%m-%d").strftime("%a") if b["placed"] else "?",
    }
    out = [f"{username}: {len(bets)} settled bets" + (f" since {since}" if since else ""), _row("ALL", bets)]
    for name, key in groups.items():
        g = defaultdict(list)
        for b in bets:
            k = key(b)
            if k is not None:
                g[k].append(b)
        out += ["", f"-- {name}", head]
        for k in sorted(g, key=lambda k: -len(g[k])):
            out.append(_row(str(k), g[k]))
    clv = [b["clv_pct"] for b in bets if b.get("clv_pct") is not None]
    if clv:
        out += ["", f"CLV: {len(clv)} bets with CLV, avg {sum(clv) / len(clv):+.2f}%, "
                    f"beat close on {sum(c > 0 for c in clv)}/{len(clv)}"]
    return "\n".join(out)


def open_bets(username):
    uid = user_id(username)
    return _get(f"/api/bets/{uid}/open")


def main(argv):
    if not argv:
        print(__doc__)
        return 1
    cmd, rest = argv[0], argv[1:]
    if cmd == "pull":
        path, n, new = pull(rest[0] if rest else DEFAULT_USER)
        print(f"{path}: {n} bets ({new} new)")
    elif cmd == "report":
        since = next((a.split("=", 1)[1] for a in rest if a.startswith("--since=")), None)
        user = next((a for a in rest if not a.startswith("--")), DEFAULT_USER)
        print(report(user, since))
    elif cmd == "open":
        print(json.dumps(open_bets(rest[0]), indent=1)[:20000])
    elif cmd == "raw":
        print(json.dumps(_get(rest[0]), indent=1)[:20000])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
