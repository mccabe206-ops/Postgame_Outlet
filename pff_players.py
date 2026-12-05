"""PFF player-level matchups for game previews: the trenches and the QB under pressure.

Reads the weekly PFF exports saved in data/pff/<season>_wk<W>/ (gitignored: PFF subscriber
data, never publish or commit):
  offense_blocking.csv  PFF's own CSV export (comma): OL pass/run block grades, pressures allowed
  pass_rush_top4.csv    top-4 pass rushers per team by rush snaps (pipe-delimited)
  qb_pressure.csv       QBs with 40+ pressured dropbacks: clean vs pressured splits (pipe-delimited)

Uses the newest week folder at or before the game week, so last week's pull still works.

CLI:  python3 pff_players.py CIN CLE [--week 13] [--season 2026]
"""

import csv
import glob
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PFF_DIR = os.path.join(HERE, "data", "pff")
# our abbreviation -> PFF player-table team code
CODE = {"ARI": "ARZ", "BAL": "BLT", "CLE": "CLV", "HOU": "HST", "LAR": "LA", "WSH": "WAS"}


def folder(season, week):
    best = None
    for d in glob.glob(os.path.join(PFF_DIR, f"{season}_wk*")):
        m = re.search(r"_wk(\d+)$", d)
        if m and int(m.group(1)) <= week and (best is None or int(m.group(1)) > best[0]):
            best = (int(m.group(1)), d)
    return best[1] if best else None


def _rows(path, delim):
    if not os.path.exists(path):
        return []
    return list(csv.DictReader(open(path, encoding="utf-8"), delimiter=delim))


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def offensive_line(team, d, n=5):
    code = CODE.get(team, team)
    ol = [r for r in _rows(os.path.join(d, "offense_blocking.csv"), ",")
          if r["team_name"] == code and r["position"] in ("T", "G", "C")]
    ol.sort(key=lambda r: -(_f(r["snap_counts_offense"]) or 0))
    out = []
    for r in ol[:n]:
        pb = _f(r["snap_counts_pass_block"]) or 0
        pr = _f(r["pressures_allowed"]) or 0
        out.append(dict(name=r["player"], pos=r["position"], pblk=_f(r["grades_pass_block"]),
                        rblk=_f(r["grades_run_block"]), pressures=int(pr), sacks=int(_f(r["sacks_allowed"]) or 0),
                        press_rate=round(100 * pr / pb, 1) if pb else None, snaps=int(_f(r["snap_counts_offense"]) or 0)))
    return out


def pass_rush(team, d):
    code = CODE.get(team, team)
    return [dict(name=r["player"], pos=r["pos"], grade=_f(r["grade"]), pressures=int(_f(r["pressures"]) or 0),
                 win_rate=_f(r["win_rate"]), sacks=int(_f(r["sacks"]) or 0))
            for r in _rows(os.path.join(d, "pass_rush_top4.csv"), "|") if r["team"] == code]


def qb(team, name, d):
    code = CODE.get(team, team)
    rows = [r for r in _rows(os.path.join(d, "qb_pressure.csv"), "|") if r["team_name"] == code]
    me = next((r for r in rows if r["player"].lower() == (name or "").lower()), None)
    if not me:
        return dict(name=name, missing=True)
    return dict(name=me["player"], press_pct=_f(me["pressure_dropbacks_percent"]),
                clean_grade=_f(me["no_pressure_grades_pass"]), press_grade=_f(me["pressure_grades_pass"]),
                clean_rating=_f(me["no_pressure_qb_rating"]), press_rating=_f(me["pressure_qb_rating"]),
                p2s=_f(me["pressure_pressure_to_sack_rate"]), press_ttt=_f(me["pressure_avg_time_to_throw"]),
                press_twp=_f(me["pressure_twp_rate"]))


def _league_qb_ranks(d):
    rows = _rows(os.path.join(d, "qb_pressure.csv"), "|")
    keyed = [(r["player"], _f(r["pressure_grades_pass"])) for r in rows]
    keyed = sorted([k for k in keyed if k[1] is not None], key=lambda k: -k[1])
    return {n: i + 1 for i, (n, _) in enumerate(keyed)}, len(keyed)


def matchup(away, home, qbs, season, week, out=None, norm=None):
    """qbs = {team: our QB1 name}. Returns None if no PFF pull exists."""
    d = folder(season, week)
    if not d:
        return None
    ranks, n = _league_qb_ranks(d)
    res = dict(source=os.path.basename(d), qb_pool=n, sides={})
    for off, dfn in ((away, home), (home, away)):
        q = qb(off, qbs.get(off), d)
        if not q.get("missing"):
            q["press_rank"] = ranks.get(q["name"])
        ol, rush = offensive_line(off, d, 8), pass_rush(dfn, d)
        if out and norm:   # drop players ruled out this week; keep the 5 healthy linemen with the most snaps
            ol = [r for r in ol if norm(r["name"]) not in out.get(off, set())]
            rush = [r for r in rush if norm(r["name"]) not in out.get(dfn, set())]
        ol = ol[:5]
        weak = min(ol, key=lambda r: r["pblk"] or 99) if ol else None
        best = max(rush, key=lambda r: r["grade"] or 0) if rush else None
        res["sides"][off] = dict(qb=q, ol=ol, rush=rush, vs=dfn,
                                 key_matchup=dict(ol=weak, rusher=best) if weak and best else None)
    return res


def main(argv):
    teams = [a.upper() for a in argv if not a.startswith("--") and not a.isdigit()]
    opt = lambda k, dft: int(argv[argv.index(k) + 1]) if k in argv else dft  # noqa: E731
    import preview_page
    season, week = opt("--season", 2026), opt("--week", 13)
    away, home = teams
    m = matchup(away, home, {t: preview_page.ratings_row(t)["qb"] for t in teams}, season, week)
    if not m:
        print("no PFF pull found")
        return
    for t, s in m["sides"].items():
        q = s["qb"]
        print(f"\n{t} offense vs {s['vs']} pass rush  (PFF {m['source']})")
        if q.get("missing"):
            print(f"  QB {q['name']}: fewer than 40 pressured dropbacks, no split")
        else:
            print(f"  QB {q['name']}: pressured {q['press_pct']}% of dropbacks; grade {q['clean_grade']} clean -> "
                  f"{q['press_grade']} pressured (#{q['press_rank']} of {m['qb_pool']}); pressure-to-sack {q['p2s']}%")
        for r in s["ol"]:
            print(f"  {r['pos']:2} {r['name']:24} pass block {r['pblk']}  run block {r['rblk']}  pressures {r['pressures']} ({r['press_rate']}%)")
        for r in s["rush"]:
            print(f"  vs {r['pos']} {r['name']:21} grade {r['grade']}  pressures {r['pressures']}  win {r['win_rate']}%  sacks {r['sacks']}")


if __name__ == "__main__":
    main(sys.argv[1:])
