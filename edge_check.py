"""Weekly bet filter: which of our edges are worth betting? Read-only; never edits ratings.

For every game on the week's pick sheet it compares three lines (home-relative, negative = home favored):
  ours    — picks.build_sheet (our ratings + home field)
  PFF     — the same formula with PFF's read of each roster around our QB (pff_team.py)
  market  — the ESPN consensus line on the sheet

and applies the betting rules Sean approved on 2026-12-04 ("make the decisions"):
  PLAY  our edge >= 2.5 pts, the PFF line agrees in direction by >= 1.0, and no unresolved
        starting-QB question on either team
  LEAN  our edge >= 1.5 and the PFF line doesn't disagree (PFF edge >= 0 in our direction)
  PASS  everything else; "PFF disagrees" or "QB question" says why

Why: our Tuesday numbers beat opening lines (90-60) but not closing lines (72-75), and the
Week 13 Thursday loss came from a rating PFF and EPA both disagreed with. A second opinion
plus a QB check cuts the bets most likely to be our own rating errors.

CLI:  python3 edge_check.py [--week 13] [--season 2026] [--json]
"""

import glob
import json
import os
import sys

import picks
import pff_team
import preview_page

HERE = os.path.dirname(os.path.abspath(__file__))
PLAY_EDGE, PLAY_PFF, LEAN_EDGE = 2.5, 1.0, 1.5


def _feed(week, season):
    feeds = sorted(glob.glob(os.path.join(HERE, "data", "injury_feed", f"{season}_wk{week}", "*.json")))
    return json.load(open(feeds[-1]))["records"] if feeds else []


def qb_adjust(week, season):
    """Per team: how the latest injury report changes our QB pricing.

    {abbr: dict(delta=<rating pts to add to the team total>, note=..., question=<bool>, swing=<pts if a Q QB plays/sits>)}
      - our rated QB1 Out/IR/Doubtful  -> swap to the next healthy QB in qb_depth.csv (delta applied)
      - our rated QB1 Questionable     -> question; swing = QB1 minus next QB
      - a different starter listed Questionable (a QB1 working back, e.g. Purdy) -> question; swing = his value minus ours
    """
    import csv
    norm = preview_page._norm
    status = {}
    for r in _feed(week, season):
        if r.get("position") == "QB":
            status[(r["team"], norm(r["name"]))] = (r.get("status") or "", r.get("role"))
    depth = {}
    for r in csv.DictReader(open(os.path.join(HERE, "data", "qb_depth.csv"), encoding="utf-8")):
        depth.setdefault(r["team"], []).append((int(r["string"]), r["qb_name"], float(r["value"])))
    out = {}
    for r in csv.DictReader(open(os.path.join(HERE, "data", "ratings.csv"), encoding="utf-8")):
        abbr, qb, val = preview_page._abbr(r["team"]), r["qb_name"], float(r["qb_value"])
        out_like = lambda s: any(k in s.lower() for k in ("out", "injured", "ir", "doubtful", "pup"))  # noqa: E731
        st = status.get((abbr, norm(qb)), ("", None))[0]
        backups = [d for d in sorted(depth.get(r["team"], [])) if norm(d[1]) != norm(qb)
                   and not out_like(status.get((abbr, norm(d[1])), ("", None))[0])]
        nxt = backups[0] if backups else None
        if st and out_like(st) and nxt:
            out[abbr] = dict(delta=round(nxt[2] - val, 1), question=False, swing=0,
                             note=f"{abbr}: our QB1 {qb} is {st} -> {nxt[1]} ({nxt[2]:+g}), {nxt[2] - val:+.1f} pts")
        else:
            ret = None   # a higher-valued starter working back from injury (e.g. Purdy behind Mac Jones)
            for (tm, n), (s, role) in status.items():
                if tm == abbr and role == "STARTER" and n != norm(qb) and s.lower().startswith("questionable"):
                    d = next((x for x in depth.get(r["team"], []) if norm(x[1]) == n), None)
                    if d and abs(d[2] - val) >= 1:
                        ret = d
            if ret:
                out[abbr] = dict(delta=0, question=True, swing=round(ret[2] - val, 1),
                                 note=f"{abbr}: {ret[1]} Questionable to return; if he starts, {ret[2] - val:+.1f} pts (we price {qb}"
                                      + (f", also {st})" if st else ")"))
            elif st.lower().startswith("questionable") and nxt:
                out[abbr] = dict(delta=0, question=True, swing=round(nxt[2] - val, 1),
                                 note=f"{abbr}: our QB1 {qb} Questionable; if he sits, {nxt[1]} starts ({nxt[2] - val:+.1f} pts)")
    return out


def run(week, season):
    sheet = picks.build_sheet(week, season)
    pff_rows, meta = pff_team.by_team(season)
    qba = qb_adjust(week, season)
    rows = []
    for g in sheet["games"]:
        if g.get("final") or g.get("locked") or g.get("my_spread") is None or g.get("market") is None:
            continue
        a, h = preview_page._abbr(g["away"]), preview_page._abbr(g["home"])
        mkt = g["market"]
        adj = qba.get(a, {}).get("delta", 0) - qba.get(h, {}).get("delta", 0)   # line is + = away favored
        ours = round(g["my_spread"] + adj, 1)
        edge = round(mkt - ours, 1)               # >0: value on the home side; <0: away side
        side = h if edge > 0 else a
        pa, ph = pff_rows.get(g["away"]), pff_rows.get(g["home"])
        pff_line = None
        if pa and ph:
            pff_line = round(ours + (ph["mine"] - pa["mine"]) - (ph["pff_total"] - pa["pff_total"]), 1)
        pff_edge = None if pff_line is None else round((mkt - pff_line) * (1 if edge > 0 else -1), 1)
        notes = [qba[t]["note"] for t in (a, h) if t in qba]
        qb_note = "; ".join(notes)
        big_q = any(qba[t]["question"] and abs(qba[t]["swing"]) >= 1.5 for t in (a, h) if t in qba)
        if abs(edge) >= PLAY_EDGE and pff_edge is not None and pff_edge >= PLAY_PFF and not big_q:
            verdict, why = "PLAY", "edge confirmed by PFF"
        elif abs(edge) >= LEAN_EDGE and (pff_edge is None or pff_edge >= 0):
            verdict, why = "LEAN", ("QB question" if big_q else "smaller edge" if abs(edge) < PLAY_EDGE else "PFF only partly agrees")
        else:
            verdict = "PASS"
            why = ("PFF disagrees" if pff_edge is not None and pff_edge < 0 and abs(edge) >= LEAN_EDGE
                   else "edge under 1.5")
        spread_for = lambda team, line_home: line_home if team == h else -line_home  # noqa: E731
        if qb_note:
            why += " | " + qb_note
        rows.append(dict(game=f"{a}@{h}", away=a, home=h, kickoff=g["kickoff"], ours=ours, ours_raw=g["my_spread"], pff=pff_line, market=mkt,
                         market_details=g.get("market_details"), edge=abs(edge), side=side,
                         bet=f"{side} {spread_for(side, mkt):+g}", pff_edge=pff_edge, qb=qb_note,
                         verdict=verdict, why=why))
    order = {"PLAY": 0, "LEAN": 1, "PASS": 2}
    rows.sort(key=lambda r: (order[r["verdict"]], -r["edge"]))
    return dict(week=week, season=season, pff=meta, games=rows)


def fmt(res):
    L = [f"Week {res['week']} edge check (ours vs PFF vs market; + = points of value on the listed side)",
         f"{'':4} {'game':9} {'bet':10} {'edge':>5} {'PFF':>5}  why"]
    for r in res["games"]:
        L.append(f"{r['verdict']:4} {r['game']:9} {r['bet']:10} {r['edge']:>5} "
                 f"{'—' if r['pff_edge'] is None else format(r['pff_edge'], '+'):>5}  {r['why']}")
    return "\n".join(L)


def main(argv):
    opt = lambda k, d: int(argv[argv.index(k) + 1]) if k in argv else d  # noqa: E731
    res = run(opt("--week", picks.current_week_year()[0]), opt("--season", 2026))
    print(json.dumps(res, indent=1) if "--json" in argv else fmt(res))


if __name__ == "__main__":
    main(sys.argv[1:])
