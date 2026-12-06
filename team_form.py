"""Team form from nflverse play-by-play (KB table `pbp`): the Kyle Kirms-style unit
numbers for game previews. Read-only; never edits ratings. Lane-2 WIP (testing).

Per team, season-to-date and last-N games, with league ranks (1 = best):
  Offense: EPA/play, success rate, pass EPA/dropback, rush EPA, yards/carry, rush success
  Defense: the same, allowed (rank 1 = stingiest)
  Third down: offense conversion %, defense conversion % allowed, opponents on 3rd & 10+
  Sack rate (offense taken / defense generated)
  Special teams: EPA per kick/punt/return play
  Last-N games list: opponent, score, and that opponent's season rank in the matching
  unit (opponent context: e.g. a run game's last 5 vs those opponents' run-D ranks).

Plays counted: regular season, pass or run, EPA not null, no kneels/spikes.

CLI:
    python3 team_form.py KC LAR [--season 2026] [--through-week 12] [--last 5] [--json]
"""

import json
import os
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
KB = os.path.join(HERE, "data", "nfl_kb", "nfl.sqlite")

PLAY = ("season_type='REG' AND play_type IN ('pass','run') AND epa IS NOT NULL "
        "AND COALESCE(qb_kneel,0)=0 AND COALESCE(qb_spike,0)=0")


def _con():
    return sqlite3.connect(f"file:{KB}?mode=ro", uri=True)


def _unit_rows(con, season, through, side, games_filter=""):
    """side='posteam' (offense) or 'defteam' (defense). Returns {team: metrics}."""
    q = f"""
      SELECT {side} t, COUNT(*) n, AVG(epa), AVG(success),
        AVG(CASE WHEN qb_dropback=1 THEN epa END), SUM(qb_dropback),
        AVG(CASE WHEN play_type='run' AND COALESCE(qb_scramble,0)=0 THEN epa END),
        AVG(CASE WHEN play_type='run' AND COALESCE(qb_scramble,0)=0 THEN yards_gained END),
        AVG(CASE WHEN play_type='run' AND COALESCE(qb_scramble,0)=0 THEN success END),
        SUM(CASE WHEN play_type='run' AND COALESCE(qb_scramble,0)=0 THEN 1 ELSE 0 END),
        SUM(CASE WHEN down=3 THEN 1 ELSE 0 END),
        SUM(CASE WHEN down=3 AND (yards_gained>=ydstogo OR touchdown=1) AND COALESCE(interception,0)=0 AND COALESCE(fumble_lost,0)=0 THEN 1 ELSE 0 END),
        SUM(CASE WHEN down=3 AND ydstogo>=10 THEN 1 ELSE 0 END),
        SUM(CASE WHEN down=3 AND ydstogo>=10 AND (yards_gained>=ydstogo OR touchdown=1) AND COALESCE(interception,0)=0 AND COALESCE(fumble_lost,0)=0 THEN 1 ELSE 0 END),
        AVG(CASE WHEN qb_dropback=1 THEN COALESCE(sack,0) END),
        AVG(CASE WHEN qb_dropback=1 THEN success END)
      FROM pbp WHERE season=? AND week<=? AND {PLAY} {games_filter} GROUP BY {side}"""
    out = {}
    for r in con.execute(q, (season, through)):
        t = r[0]
        if not t:
            continue
        out[t] = dict(plays=r[1], epa=r[2], success=r[3], pass_epa=r[4], dropbacks=r[5],
                      rush_epa=r[6], ypc=r[7], rush_success=r[8], rushes=r[9],
                      third_att=r[10], third_conv=(r[11] / r[10]) if r[10] else None,
                      third10_att=r[12], third10_conv=r[13], sack_rate=r[14], pass_success=r[15])
    return out


def _st(con, season, through):
    q = """SELECT posteam, AVG(epa), COUNT(*) FROM pbp WHERE season=? AND week<=? AND season_type='REG'
           AND play_type IN ('kickoff','punt','field_goal','extra_point') AND epa IS NOT NULL GROUP BY posteam"""
    kick = {r[0]: (r[1], r[2]) for r in con.execute(q, (season, through)) if r[0]}
    q2 = q.replace("posteam,", "defteam,").replace("GROUP BY posteam", "GROUP BY defteam")
    ret = {r[0]: (r[1], r[2]) for r in con.execute(q2, (season, through)) if r[0]}
    # pbp EPA on kicks is from the kicking team's view; the return team's value is the negative
    out = {}
    for t in set(kick) | set(ret):
        a, na = kick.get(t, (0, 0))
        b, nb = ret.get(t, (0, 0))
        n = na + nb
        out[t] = ((a or 0) * na - (b or 0) * nb) / n if n else None
    return out


def _rank(values, higher_is_better=True):
    items = [(t, v) for t, v in values.items() if v is not None]
    items.sort(key=lambda x: -x[1] if higher_is_better else x[1])
    return {t: i + 1 for i, (t, _) in enumerate(items)}


OFF_KEYS = [("epa", True), ("success", True), ("pass_success", True), ("pass_epa", True), ("rush_epa", True),
            ("ypc", True), ("rush_success", True), ("third_conv", True), ("sack_rate", False)]
DEF_KEYS = [("epa", False), ("success", False), ("pass_success", False), ("pass_epa", False), ("rush_epa", False),
            ("ypc", False), ("rush_success", False), ("third_conv", False), ("sack_rate", True)]


def league(season, through, last=None, team_games=None):
    con = _con()
    off = _unit_rows(con, season, through, "posteam")
    dfn = _unit_rows(con, season, through, "defteam")
    st = _st(con, season, through)
    ranks = {"off": {k: _rank({t: m[k] for t, m in off.items()}, hib) for k, hib in OFF_KEYS},
             "def": {k: _rank({t: m[k] for t, m in dfn.items()}, hib) for k, hib in DEF_KEYS},
             "st": _rank(st, True)}
    con.close()
    return off, dfn, st, ranks


def last_games(season, through, team, n):
    con = _con()
    rows = con.execute(
        "SELECT game_id, week, home_team, away_team, home_score, away_score FROM games "
        "WHERE season=? AND week<=? AND game_type='REG' AND (home_team=? OR away_team=?) "
        "AND result IS NOT NULL ORDER BY week DESC LIMIT ?", (season, through, team, team, n)).fetchall()
    con.close()
    out = []
    for gid, wk, h, a, hs, as_ in rows:
        home = h == team
        opp = a if home else h
        us, them = (hs, as_) if home else (as_, hs)
        out.append(dict(game_id=gid, week=wk, opp=opp, site="vs" if home else "at",
                        score=f"{'W' if us > them else 'L' if us < them else 'T'} {us}-{them}"))
    return out


def team_report(team, season, through, last=5):
    off, dfn, st, ranks = league(season, through)
    games = last_games(season, through, team, last)
    gids = ",".join(f"'{g['game_id']}'" for g in games)
    con = _con()
    lf = f"AND game_id IN ({gids})" if gids else "AND 0"
    off_l = _unit_rows(con, season, through, "posteam", lf).get(team, {})
    def_l = _unit_rows(con, season, through, "defteam", lf).get(team, {})
    con.close()
    for g in games:  # opponent context: their season ranks in the units we face
        g["opp_def_rank"] = ranks["def"]["epa"].get(g["opp"])
        g["opp_run_def_rank"] = ranks["def"]["rush_epa"].get(g["opp"])
        g["opp_off_rank"] = ranks["off"]["epa"].get(g["opp"])
        g["opp_run_off_rank"] = ranks["off"]["rush_epa"].get(g["opp"])
    return dict(team=team, season=season, through_week=through,
                off=off.get(team), off_rank={k: ranks["off"][k].get(team) for k, _ in OFF_KEYS},
                defense=dfn.get(team), def_rank={k: ranks["def"][k].get(team) for k, _ in DEF_KEYS},
                st_epa=st.get(team), st_rank=ranks["st"].get(team),
                last_n=last, off_last=off_l, def_last=def_l, games=games)


def _pct(x):
    return "—" if x is None else f"{100 * x:.1f}%"


def _f(x, d=3):
    return "—" if x is None else f"{x:+.{d}f}" if d == 3 else f"{x:.{d}f}"


def fmt(r):
    o, d, orank, drank = r["off"] or {}, r["defense"] or {}, r["off_rank"], r["def_rank"]
    ol, dl = r["off_last"] or {}, r["def_last"] or {}
    L = [f"{r['team']}  ({r['season']} through Week {r['through_week']}; rank 1 = best of 32)"]
    rows = [("EPA/play", "epa", _f), ("Success rate", "success", _pct), ("Pass success", "pass_success", _pct),
            ("Pass EPA/dropback", "pass_epa", _f),
            ("Rush EPA/carry", "rush_epa", _f), ("Yards/carry", "ypc", lambda x: _f(x, 1)),
            ("Rush success", "rush_success", _pct), ("3rd-down conv", "third_conv", _pct),
            ("Sack rate", "sack_rate", _pct)]
    L.append(f"  {'':20} {'OFF season':>16} {'last ' + str(r['last_n']):>9}   {'DEF season':>16} {'last ' + str(r['last_n']):>9}")
    for label, k, f in rows:
        L.append(f"  {label:20} {f(o.get(k)):>10} (#{orank.get(k) or '-':>2}) {f(ol.get(k)):>9}   "
                 f"{f(d.get(k)):>10} (#{drank.get(k) or '-':>2}) {f(dl.get(k)):>9}")
    if d.get("third10_att"):
        L.append(f"  Opponents on 3rd & 10+: {d['third10_conv']}-for-{d['third10_att']}")
    L.append(f"  Special teams EPA/play: {_f(r['st_epa'])} (#{r['st_rank']})")
    L.append(f"  Last {r['last_n']}: " + "; ".join(
        f"Wk{g['week']} {g['site']} {g['opp']} {g['score']} (opp D #{g['opp_def_rank']}, run D #{g['opp_run_def_rank']}, O #{g['opp_off_rank']})"
        for g in r["games"]))
    return "\n".join(L)


def main(argv):
    teams = [a.upper() for a in argv if not a.startswith("--") and not a.isdigit()]
    opt = lambda k, d: int(argv[argv.index(k) + 1]) if k in argv else d  # noqa: E731
    season = opt("--season", 2026)
    con = _con()
    max_wk = con.execute("SELECT MAX(week) FROM pbp WHERE season=? AND season_type='REG'", (season,)).fetchone()[0]
    con.close()
    through = opt("--through-week", max_wk)
    last = opt("--last", 5)
    reps = [team_report(t, season, through, last) for t in teams]
    if "--json" in argv:
        print(json.dumps(reps, indent=1))
    else:
        print("\n\n".join(fmt(r) for r in reps))


if __name__ == "__main__":
    main(sys.argv[1:])
