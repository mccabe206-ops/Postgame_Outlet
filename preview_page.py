"""One-page visual game preview (Kyle Kirms-style breakdown). Lane-2 WIP (testing).

Pulls together, for one game:
  our line vs market (picks.py), ratings, the written preview (data/previews/<wk>/<A>-<H>.md),
  unit matchups from play-by-play (team_form.py) + PFF team grades (data/pff/team_grades_<yr>.csv),
  the starting lineups with injury status (Ourlads cache + injury_feed snapshot),
  weather (weather.py snapshot), last-5 games with opponent context, and Polymarket prices.

Writes a self-contained HTML page: output/previews/<yr>_wk<W>/<AWAY>-<HOME>.html
Contains PFF subscriber data: keep it private (local file or a private artifact).

CLI:  python3 preview_page.py CIN CLE [--week 13] [--season 2026]
"""

import csv
import glob
import html
import json
import os
import re
import sys
import urllib.request

import picks
import team_form

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
KB_ALIAS = {"WSH": "WAS", "LAR": "LA"}          # our/ESPN abbr -> nflverse pbp abbr
PFF_ALIAS = {"WAS": "WSH", "LA": "LAR"}
PM_ALIAS = {"LAR": "la", "WSH": "was"}

COLORS = {"ARI": "#97233F", "ATL": "#A71930", "BAL": "#241773", "BUF": "#00338D", "CAR": "#0085CA",
          "CHI": "#C83803", "CIN": "#FB4F14", "CLE": "#311D00", "DAL": "#041E42", "DEN": "#FB4F14",
          "DET": "#0076B6", "GB": "#203731", "HOU": "#03202F", "IND": "#002C5F", "JAX": "#006778",
          "KC": "#E31837", "LV": "#4B4B4B", "LAC": "#0080C6", "LAR": "#003594", "MIA": "#008E97",
          "MIN": "#4F2683", "NE": "#002244", "NO": "#9F8958", "NYG": "#0B2265", "NYJ": "#125740",
          "PHI": "#004C54", "PIT": "#C99A00", "SF": "#AA0000", "SEA": "#002244", "TB": "#D50A0A",
          "TEN": "#4B92DB", "WSH": "#5A1414"}

OFF_SLOTS = ["QB", "RB", "LWR", "SWR", "RWR", "TE", "LT", "LG", "C", "RG", "RT"]
DEF_GROUPS = [["LDE", "LDT", "DT", "NT", "RDT", "RDE"], ["WLB", "MLB", "SLB", "LILB", "RILB", "LOLB", "ROLB"],
              ["LCB", "RCB", "NB", "SS", "FS"]]


def _abbr(full):
    import generate_site
    a = generate_site.TEAM[full][0]
    return {"WAS": "WSH", "LA": "LAR"}.get(a, a)


def ratings_row(abbr):
    for r in csv.DictReader(open(os.path.join(DATA, "ratings.csv"), encoding="utf-8")):
        if _abbr(r["team"]) == abbr:
            q, o, d = float(r["qb_value"]), float(r["off_value"]), float(r["def_value"])
            return dict(team=r["team"], qb=r["qb_name"], qb_v=q, off=o, df=d, total=round(q + o + d, 1))


def pff(abbr, season):
    path = os.path.join(DATA, "pff", f"team_grades_{season}.csv")
    if not os.path.exists(path):
        return None
    rows = list(csv.DictReader(open(path)))
    keys = ["over", "off", "pass", "pblk", "recv", "run", "rblk", "def", "rdef", "tack", "prsh", "cov", "spec"]
    ranks = {k: {r["team"]: i + 1 for i, r in enumerate(sorted(rows, key=lambda r: -float(r[k])))} for k in keys}
    me = next((r for r in rows if r["team"] == PFF_ALIAS.get(abbr, abbr)), None)
    if not me:
        return None
    return {k: dict(v=float(me[k]), rank=ranks[k][me["team"]]) for k in keys} | {"pulled_at": me["pulled_at"], "record": me["record"]}


def lineup(abbr, week, season):
    dc = os.path.join(DATA, "depthcharts", f"{abbr}.json")
    depth = json.load(open(dc))["depth"] if os.path.exists(dc) else {}
    feeds = sorted(glob.glob(os.path.join(DATA, "injury_feed", f"{season}_wk{week}", "*.json")))
    inj = {}
    if feeds:
        for r in json.load(open(feeds[-1]))["records"]:
            if r.get("team") == abbr:
                inj[_norm(r["name"])] = dict(status=r.get("status") or "", practice=r.get("practice") or "",
                                             body=r.get("body_part") or "")

    def slot(pos):
        names = depth.get(pos) or []
        if not names:
            return None
        nm = names[0]["name"].title() if names[0]["name"].isupper() else names[0]["name"]
        i = inj.get(_norm(nm), {})
        return dict(pos=pos, name=nm, **i)
    off = [s for s in (slot(p) for p in OFF_SLOTS) if s]
    rr = ratings_row(abbr)  # our QB1 beats a stale Ourlads QB slot
    if rr and off and off[0]["pos"] == "QB" and _norm(off[0]["name"]) != _norm(rr["qb"]):
        off[0] = dict(pos="QB", name=rr["qb"], **inj.get(_norm(rr["qb"]), {}))
    dfn = [[s for s in (slot(p) for p in g) if s] for g in DEF_GROUPS]
    return dict(off=off, defense=dfn, feed=os.path.basename(feeds[-1]) if feeds else None,
                depth_at=json.load(open(dc)).get("fetched_at") if os.path.exists(dc) else None)


def _norm(n):
    return re.sub(r"[^a-z]", "", (n or "").lower().replace(" jr", "").replace(" sr", "").replace(" iii", "").replace(" ii", ""))


def weather(away, home, week, season):
    snaps = sorted(glob.glob(os.path.join(DATA, "weather", f"{season}_wk{week}", "*.json")))
    if not snaps:
        return None
    for g in json.load(open(snaps[-1]))["games"]:
        if g["home"] in (home, KB_ALIAS.get(home)) and g["away"] in (away, KB_ALIAS.get(away)):
            return g | {"pulled_at": os.path.basename(snaps[-1])[:15]}
    return None


def preview_md(away, home, week, season):
    p = os.path.join(DATA, "previews", f"{season}_wk{week}", f"{away}-{home}.md")
    if not os.path.exists(p):
        return {}
    text = open(p, encoding="utf-8").read().split("---", 2)[-1]
    out = {}
    for block in re.split(r"(?m)^## ", text)[1:]:
        head, _, body = block.partition("\n")
        body = re.sub(r"<!--.*?-->", "", body, flags=re.S).strip()
        if body:
            out[head.strip()] = body
    return out


def polymarket(away, home, kickoff_utc):
    slug = f"nfl-{PM_ALIAS.get(away, away.lower())}-{PM_ALIAS.get(home, home.lower())}-{kickoff_utc[:10]}"
    try:
        req = urllib.request.Request(f"https://gamma-api.polymarket.com/events?slug={slug}",
                                     headers={"User-Agent": "Mozilla/5.0"})
        ev = json.load(urllib.request.urlopen(req, timeout=20))
    except Exception:
        return None
    if not ev:
        return None
    rows = []
    for m in ev[0].get("markets", []):
        q = m.get("question") or ""
        if m.get("closed") or not m.get("active") or re.search(r"1H|1Q|2Q|3Q|4Q|Team Total", q):
            continue
        try:
            o = json.loads(m["outcomes"])
            ask, bid, liq = float(m.get("bestAsk") or 0), float(m.get("bestBid") or 0), float(m.get("liquidity") or 0)
        except Exception:
            continue
        if liq < 20000 or not (0.2 < ask < 0.8):
            continue
        rows.append(dict(q=q, a=o[0], a_buy=ask, b=o[1], b_buy=round(1 - bid, 3), liq=round(liq)))
    # keep the moneyline plus the 2 spreads and 2 totals closest to a coin flip
    pick = [r for r in rows if "Spread" not in r["q"] and "O/U" not in r["q"]]
    for kind in ("Spread", "O/U"):
        pick += sorted((r for r in rows if kind in r["q"]), key=lambda r: abs(r["a_buy"] - 0.5))[:2]
    return dict(slug=slug, rows=pick)


def build(away, home, week, season):
    sheet = picks.build_sheet(week, season)
    g = next(x for x in sheet["games"] if _abbr(x["home"]) == home and _abbr(x["away"]) == away)
    through = week - 1
    form = {t: team_form.team_report(KB_ALIAS.get(t, t), season, through, 5) for t in (away, home)}
    return dict(
        away=away, home=home, week=week, season=season, game=g,
        ratings={t: ratings_row(t) for t in (away, home)},
        form=form, pff={t: pff(t, season) for t in (away, home)},
        lineup={t: lineup(t, week, season) for t in (away, home)},
        weather=weather(away, home, week, season), md=preview_md(away, home, week, season),
        market=polymarket(away, home, g["kickoff"]),
        colors={t: COLORS.get(t, "#333") for t in (away, home)},
    )


def render(d):
    tpl = open(os.path.join(HERE, "templates", "preview_page.html"), encoding="utf-8").read()
    payload = json.dumps(d, default=str).replace("</", "<\\/")
    title = f"{d['away']} at {d['home']}, Week {d['week']}"
    return tpl.replace("__TITLE__", html.escape(title)).replace("__DATA__", payload)


def main(argv):
    teams = [a.upper() for a in argv if not a.startswith("--") and not a.isdigit()]
    opt = lambda k, dft: int(argv[argv.index(k) + 1]) if k in argv else dft  # noqa: E731
    season = opt("--season", 2026)
    week = opt("--week", picks.current_week_year()[0])
    away, home = teams
    d = build(away, home, week, season)
    out_dir = os.path.join(HERE, "output", "previews", f"{season}_wk{week}")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{away}-{home}.html")
    open(path, "w", encoding="utf-8").write(render(d))
    print(path)


if __name__ == "__main__":
    main(sys.argv[1:])
