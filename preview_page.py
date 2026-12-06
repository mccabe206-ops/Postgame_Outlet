"""One-page visual game preview (Kyle Kirms-style breakdown). Lane-2 WIP (testing).

Pulls together, for one game:
  our line vs market (picks.py), ratings, the written preview (data/previews/<wk>/<A>-<H>.md),
  unit matchups from play-by-play (team_form.py) + PFF team grades (data/pff/team_grades_<yr>.csv),
  the starting lineups with injury status (Ourlads cache + injury_feed snapshot),
  weather (weather.py snapshot), last-5 games with opponent context, and Polymarket prices.

Writes a self-contained HTML page: output/previews/<yr>_wk<W>/<AWAY>-<HOME>.html
Contains PFF subscriber data: keep it private (local file or a private artifact).

CLI:  python3 preview_page.py CIN CLE [--week 13] [--season 2026]
      python3 preview_page.py --all [--week 13]   # every unplayed game + an index page -> output/previews/<yr>_wk<W>/site/
"""

import csv
import glob
import html
import json
import os
import re
import sys
import urllib.request

import pff_players
import picks
import team_form

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
KB_ALIAS = {"WSH": "WAS"}          # our/ESPN abbr -> nflverse abbr (2026 data uses LAR for the Rams in games + pbp)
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


OUT_RE = re.compile(r"out|doubt|reserve|^ir$|pup|suspend", re.I)
# lineup slot -> PFR snap-count positions that can fill it (for the "who actually played" check)
SLOT_GROUP = {"QB": {"QB"}, "RB": {"RB", "HB", "FB"}, "LWR": {"WR"}, "SWR": {"WR"}, "RWR": {"WR"}, "TE": {"TE"},
              "LT": {"T", "OL"}, "RT": {"T", "OL"}, "LG": {"G", "OL"}, "RG": {"G", "OL"}, "C": {"C", "OL", "G"}}
for _s in ("LDE", "RDE"):
    SLOT_GROUP[_s] = {"DE", "OLB", "LB"}          # edges
for _s in ("LDT", "RDT", "DT", "NT"):
    SLOT_GROUP[_s] = {"DT", "NT", "DL"}           # interior
for _s in ("WLB", "MLB", "SLB", "LILB", "RILB"):
    SLOT_GROUP[_s] = {"LB", "ILB"}
for _s in ("LOLB", "ROLB"):
    SLOT_GROUP[_s] = {"LB", "OLB", "DE"}
for _s in ("LCB", "RCB", "NB"):
    SLOT_GROUP[_s] = {"CB", "DB"}
for _s in ("SS", "FS"):
    SLOT_GROUP[_s] = {"S", "DB", "SS", "FS"}


def lineup(abbr, week, season):
    import player_context as pc
    dc = os.path.join(DATA, "depthcharts", f"{abbr}.json")
    depth = json.load(open(dc))["depth"] if os.path.exists(dc) else {}
    feeds = sorted(glob.glob(os.path.join(DATA, "injury_feed", f"{season}_wk{week}", "*.json")))
    inj = {}
    if feeds:
        for r in json.load(open(feeds[-1]))["records"]:
            if r.get("team") == abbr:
                inj[_norm(r["name"])] = dict(status=r.get("status") or "", practice=r.get("practice") or "",
                                             body=r.get("body_part") or "")
    snaps = pc.Season(abbr, season, week - 1)
    tx = pc.transactions(season)

    def nm_of(e):
        return e["name"].title() if e["name"].isupper() else e["name"]

    def context(name, unit, tag=""):
        role, share = snaps.week1(name, unit)
        c = dict(wk1=role, wk1_share=share, tag=tag)
        c["since"] = snaps.starter_since(name, unit)
        return c

    def slot(pos, unit):
        names = depth.get(pos) or []
        if not names:
            return None
        nm = nm_of(names[0])
        i = inj.get(_norm(nm), {})
        s = dict(pos=pos, name=nm, **i, **context(nm, unit, names[0].get("status") or ""))
        if OUT_RE.search(i.get("status") or ""):
            missed, last = snaps.missed(nm)
            s.update(missed=missed, last_played=last, ir_date=pc.ir_date(nm, abbr, season, tx),
                     last_share=snaps.last_game_share(nm) if last == (snaps.weeks or [None])[-1] else None)
            for e in names[1:]:   # next healthy player at the slot plays
                bn = nm_of(e)
                if not OUT_RE.search(inj.get(_norm(bn), {}).get("status") or ""):
                    s["backup"] = dict(name=bn, last_share=snaps.last_game_share(bn),
                                       **inj.get(_norm(bn), {}), **context(bn, unit, e.get("status") or ""))
                    break
        return s
    off = [s for s in (slot(p, "off") for p in OFF_SLOTS) if s]
    rr = ratings_row(abbr)  # our QB1 beats a stale Ourlads QB slot
    if rr and off and off[0]["pos"] == "QB" and _norm(off[0]["name"]) != _norm(rr["qb"]):
        off[0] = dict(pos="QB", name=rr["qb"], **inj.get(_norm(rr["qb"]), {}), **context(rr["qb"], "off"))
    dfn = [[s for s in (slot(p, "def") for p in g) if s] for g in DEF_GROUPS]
    # snap check: last game's share for everyone; flag a healthy listed starter who barely played
    # while someone not in this lineup took most of the snaps at that spot
    everyone = off + sum(dfn, [])
    shown = {snaps.key(x["name"]) for x in everyone} | {snaps.key(x["backup"]["name"]) for x in everyone if x.get("backup")}
    lw = snaps.weeks[-1] if snaps.weeks else None
    lastgame = [(pl, pos, max(o or 0, d or 0)) for w, pl, pos, o, d, st in snaps.rows if w == lw]
    taken = set()
    for x in everyone:
        x["lg"] = snaps.last_game_share(x["name"])
        if OUT_RE.search(x.get("status") or "") or (x["lg"] or 0) >= 0.35:
            continue
        cands = sorted((c for c in lastgame if c[1] in SLOT_GROUP.get(x["pos"], set()) and c[2] >= 0.6
                        and snaps.key(c[0]) not in shown and snaps.key(c[0]) not in taken), key=lambda c: -c[2])
        if cands:
            taken.add(snaps.key(cands[0][0]))
            x["flag"] = dict(name=cands[0][0], pos=cands[0][1], share=cands[0][2])
    return dict(off=off, defense=dfn, feed=os.path.basename(feeds[-1]) if feeds else None,
                depth_at=json.load(open(dc)).get("fetched_at") if os.path.exists(dc) else None,
                week1=snaps.weeks[0] if snaps.weeks else None, last_week=snaps.weeks[-1] if snaps.weeks else None)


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


_EDGE = {}


def verdict(away, home, week, season):
    import edge_check
    key = (week, season)
    if key not in _EDGE:
        try:
            _EDGE[key] = {r["game"]: r for r in edge_check.run(week, season)["games"]}
        except Exception as e:  # noqa: BLE001 — page still builds without it
            print("edge_check failed:", e, file=sys.stderr)
            _EDGE[key] = {}
    return _EDGE[key].get(f"{away}@{home}")


UNIT_LABEL = {"epa": "overall EPA", "pass_epa": "passing", "rush_epa": "rushing", "third_conv": "third downs",
              "sack_rate": "sacks"}


def _cap(s):
    return s[:1].upper() + s[1:]


def out_names(week, season):
    """{abbr: set(normalized names)} of players Out/Doubtful/IR on the latest injury feed."""
    feeds = sorted(glob.glob(os.path.join(DATA, "injury_feed", f"{season}_wk{week}", "*.json")))
    res = {}
    for r in (json.load(open(feeds[-1]))["records"] if feeds else []):
        if re.search(r"out|doubt|reserve|^ir$|pup", (r.get("status") or "").lower()):
            res.setdefault(r["team"], set()).add(_norm(r["name"]))
    return res


def quick_read(d):
    """Auto-written bullets so every page has a read, even before a hand-written preview."""
    A, H, out = d["away"], d["home"], []
    v = d.get("verdict")
    if v:
        mk = v.get("market_details") or ""
        pe = v["pff_edge"]
        pff_word = "n/a" if pe is None else "agrees" if pe >= 1 else "is neutral" if pe >= 0 else "disagrees"
        pff_num = "" if pe is None else f", {pe:+.1f}"
        out.append(f"**{v['verdict']}: {v['bet']}** ({v['edge']:.1f} pts of value vs the market {mk}; "
                   f"PFF-based line {pff_word}{pff_num}). {_cap(v['why'].split(' | ')[0])}.")
        if " | " in v["why"]:
            out.append("QB pricing: " + v["why"].split(" | ", 1)[1] + ".")
    gaps = []
    for off, dfn in ((A, H), (H, A)):
        fo, fd = d["form"][off], d["form"][dfn]
        for k, lab in UNIT_LABEL.items():
            ro, rd = fo["off_rank"].get(k), fd["def_rank"].get(k)
            if ro and rd and abs(ro - rd) >= 12:
                better = f"{off} offense (#{ro})" if ro < rd else f"{dfn} defense (#{rd})"
                worse = f"{dfn} defense (#{rd})" if ro < rd else f"{off} offense (#{ro})"
                gaps.append((abs(ro - rd), f"{_cap(lab)}: {better} has the edge over {worse}"))
    for _, s in sorted(gaps, reverse=True)[:3]:
        out.append(s + ".")
    w = d.get("weather")
    if w and w.get("flags"):
        ww = w["weather"]
        out.append(f"Weather: {ww['wind_mph']} mph wind, gusts {ww.get('gust_mph')}, {ww['precip_pct']}% precipitation, "
                   f"{ww['temp_f']}°. Flags: {', '.join(w['flags'])}.")
    tr = d.get("trench")
    if tr:
        for off, s in tr["sides"].items():
            k = s.get("key_matchup")
            if k and (k["rusher"]["grade"] or 0) >= 75 and (k["ol"]["pblk"] or 99) <= 65:
                out.append(f"Trench mismatch: {s['vs']} {k['rusher']['name']} (PFF {k['rusher']['grade']}) vs "
                           f"{off} {k['ol']['pos']} {k['ol']['name']} (pass block {k['ol']['pblk']}).")
    for t in (A, H):
        L = d["lineup"][t]
        hurt = [p for p in L["off"] + sum(L["defense"], []) if re.search(r"out|doubt|reserve|ir\b", (p.get("status") or "").lower())]
        if hurt:
            out.append(f"{t} starters out or doubtful: " + ", ".join(f"{p['pos']} {p['name']}" for p in hurt) + ".")
    return "\n".join("- " + s for s in out)


def build(away, home, week, season):
    sheet = picks.build_sheet(week, season)
    g = next(x for x in sheet["games"] if _abbr(x["home"]) == home and _abbr(x["away"]) == away)
    through = week - 1
    form = {t: team_form.team_report(KB_ALIAS.get(t, t), season, through, 5) for t in (away, home)}
    d = dict(
        away=away, home=home, week=week, season=season, game=g,
        ratings={t: ratings_row(t) for t in (away, home)},
        form=form, pff={t: pff(t, season) for t in (away, home)},
        lineup={t: lineup(t, week, season) for t in (away, home)},
        weather=weather(away, home, week, season), md=preview_md(away, home, week, season),
        market=polymarket(away, home, g["kickoff"]),
        trench=pff_players.matchup(away, home, {t: ratings_row(t)["qb"] for t in (away, home)}, season, week,
                                   out=out_names(week, season), norm=_norm),
        colors={t: COLORS.get(t, "#333") for t in (away, home)},
        verdict=verdict(away, home, week, season),
    )
    d["md"] = {"The quick read": quick_read(d), **d["md"]}
    return d


SKELETON = '<!doctype html>\n<html lang="en"><meta charset="utf-8">\n<meta name="viewport" content="width=device-width, initial-scale=1">\n'


def render(d, standalone=False):
    tpl = open(os.path.join(HERE, "templates", "preview_page.html"), encoding="utf-8").read()
    payload = json.dumps(d, default=str).replace("</", "<\\/")
    title = f"{d['away']} at {d['home']}, Week {d['week']}"
    back = (f'<a href="index.html" style="font-size:14px;color:var(--mute)">← All Week {d["week"]} games</a>'
            if standalone else "")
    page = tpl.replace("__TITLE__", html.escape(title)).replace("__DATA__", payload).replace("__BACK__", back)
    return SKELETON + page if standalone else page


def render_index(week, season, games):
    """Week board: every game's verdict, linking to its page. games = list of (away, home, build dict)."""
    tpl = open(os.path.join(HERE, "templates", "preview_index.html"), encoding="utf-8").read()
    rows = []
    for a, h, d in games:
        v, w = d.get("verdict") or {}, (d.get("weather") or {})
        ww = w.get("weather") or {}
        rows.append(dict(away=a, home=h, file=f"{a}-{h}.html", kickoff=d["game"]["kickoff"],
                         ours=v.get("ours", d["game"]["my_spread"]), pff=v.get("pff"), market=d["game"].get("market_details"),
                         verdict=v.get("verdict"), bet=v.get("bet"), edge=v.get("edge"), pff_edge=v.get("pff_edge"),
                         why=v.get("why"), wx=(f"{ww.get('wind_mph')} mph, {ww.get('precip_pct')}% precip"
                                               if w.get("flags") else ""),
                         colors=d["colors"]))
    payload = json.dumps(dict(week=week, season=season, games=rows), default=str).replace("</", "<\\/")
    return tpl.replace("__TITLE__", f"Week {week} board").replace("__DATA__", payload)


def build_week(week, season):
    """Every not-yet-played game: standalone pages + index.html, in output/previews/<yr>_wk<W>/site/."""
    out_dir = os.path.join(HERE, "output", "previews", f"{season}_wk{week}", "site")
    os.makedirs(out_dir, exist_ok=True)
    games = []
    for g in picks.build_sheet(week, season)["games"]:
        if g.get("final") or g.get("locked"):
            continue
        a, h = _abbr(g["away"]), _abbr(g["home"])
        d = build(a, h, week, season)
        open(os.path.join(out_dir, f"{a}-{h}.html"), "w", encoding="utf-8").write(render(d, standalone=True))
        games.append((a, h, d))
        print("built", a, h, file=sys.stderr)
    open(os.path.join(out_dir, "index.html"), "w", encoding="utf-8").write(render_index(week, season, games))
    return out_dir


def main(argv):
    teams = [a.upper() for a in argv if not a.startswith("--") and not a.isdigit()]
    opt = lambda k, dft: int(argv[argv.index(k) + 1]) if k in argv else dft  # noqa: E731
    season = opt("--season", 2026)
    week = opt("--week", picks.current_week_year()[0])
    if "--all" in argv:
        print(build_week(week, season))
        return
    away, home = teams
    d = build(away, home, week, season)
    out_dir = os.path.join(HERE, "output", "previews", f"{season}_wk{week}")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{away}-{home}.html")
    open(path, "w", encoding="utf-8").write(render(d))
    print(path)


if __name__ == "__main__":
    main(sys.argv[1:])
