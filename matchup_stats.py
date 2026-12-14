"""Matchup stat sheet for a game breakdown (bet-coach step 4), with a "does the data lie?" pass.

For both teams, season-to-date and last 5 games, with league ranks:
  offense/defense EPA per play, success rate (all, pass, rush, early downs), explosive play rate
  (pass 20+ yds, rush 10+ yds) and the share of EPA that comes from explosives, 3rd down,
  red-zone TD rate (per trip), turnovers (giveaways, takeaways, margin), fumbles (forced,
  recovered, lost: the luck part), special teams (net EPA per game, FG, punt/kick units),
  penalties, and QB turnover-worthy plays (PFF) vs interceptions.
Then truth checks: turnover luck, fumble-recovery luck, red-zone regression, explosive
dependence, schedule strength (opponent-adjusted EPA), and last-5 vs season divergence.

Reads the local KB (nflverse pbp) and PFF exports (data/pff/<yr>_wk<W>/passing_season.csv).
Read-only. Some fields (forced fumbles, FG results, penalties) need the 12/14/2026 pbp columns;
if the KB predates them the sheet says so instead of guessing.

CLI: python3 matchup_stats.py AWAY HOME [--season Y] [--through W]
"""

import csv
import glob
import os
import sqlite3
import sys
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, "data", "nfl_kb", "nfl.sqlite")
LG_FUMBLE_RECOVERY = 0.50       # fumbles are recovered by the defense about half the time


def con():
    return sqlite3.connect(f"file:{DB}?mode=ro", uri=True)


def cols(c):
    return {r[1] for r in c.execute("PRAGMA table_info(pbp)")}


def latest_week(c, season):
    return c.execute("SELECT MAX(week) FROM pbp WHERE season=? AND season_type='REG'", (season,)).fetchone()[0]


def team_games(c, season, through):
    out = defaultdict(list)
    for gid, wk, h, a in c.execute("SELECT game_id, week, home_team, away_team FROM games WHERE season=? AND "
                                   "game_type='REG' AND week<=? AND result IS NOT NULL ORDER BY week", (season, through)):
        out[h].append((wk, gid, a))
        out[a].append((wk, gid, h))
    return out


def unit_stats(c, season, through, games=None):
    """{team: {'off': {...}, 'def': {...}}} over scrimmage plays; games = set of game_ids per team or None."""
    have = cols(c)
    q = f"""SELECT game_id, posteam, defteam, play_type, epa, success, yards_gained, down, ydstogo,
                   interception, fumble_lost, sack, qb_dropback, yardline_100, drive, touchdown, td_team,
                   COALESCE(qb_scramble,0), {'fumble' if 'fumble' in have else 'NULL'},
                   {'fumble_forced' if 'fumble_forced' in have else 'NULL'}
            FROM pbp WHERE season=? AND week<=? AND season_type='REG' AND play_type IN ('pass','run')
            AND epa IS NOT NULL"""
    S = defaultdict(lambda: {"off": defaultdict(float), "def": defaultdict(float)})
    rz = defaultdict(lambda: {"off": defaultdict(set), "def": defaultdict(set)})
    for (gid, pt, dt, ptype, epa, succ, yds, down, togo, inte, fl, sack, db, yl, drive, td, tdt, scr,
         fum, ff) in c.execute(q, (season, through)):
        for team, side in ((pt, "off"), (dt, "def")):
            if games is not None and gid not in games.get(team, ()):
                continue
            d = S[team][side]
            d["plays"] += 1
            d["epa"] += epa
            d["succ"] += succ or 0
            is_pass = ptype == "pass" or scr
            k = "pass" if is_pass else "rush"
            d[k + "_n"] += 1
            d[k + "_succ"] += succ or 0
            d[k + "_epa"] += epa
            exp = (yds or 0) >= (20 if is_pass else 10)
            d[k + "_exp"] += exp
            if exp:
                d["exp_epa"] += epa
            if down in (1, 2):
                d["early_n"] += 1
                d["early_succ"] += succ or 0
            if down == 3:
                d["third_n"] += 1
                d["third_conv"] += (yds or 0) >= (togo or 99)
            d["int"] += inte or 0
            d["fum_lost"] += fl or 0
            d["sack"] += sack or 0
            d["db"] += db or 0
            if fum is not None:
                d["fum"] += fum or 0
            if ff is not None:
                d["ff"] += ff or 0
            if yl is not None and yl <= 20:
                rz[team][side][(gid, drive)].add(bool(td) and tdt == pt)
    for team in S:
        for side in ("off", "def"):
            trips = rz[team][side]
            S[team][side]["rz_trips"] = len(trips)
            S[team][side]["rz_td"] = sum(any(v) for v in trips.values())
    return S


def st_stats(c, season, through):
    """Net special-teams EPA per team (kicking and returning), FG makes/attempts, blocked punts."""
    have = cols(c)
    fg = "field_goal_result" in have
    q = f"""SELECT game_id, posteam, defteam, play_type, epa, {'field_goal_result' if fg else 'NULL'}
            FROM pbp WHERE season=? AND week<=? AND season_type='REG'
            AND play_type IN ('kickoff','punt','field_goal','extra_point') AND epa IS NOT NULL"""
    S = defaultdict(lambda: defaultdict(float))
    for gid, pt, dt, ptype, epa, fgr in c.execute(q, (season, through)):
        S[pt]["net"] += epa
        S[dt]["net"] -= epa
        S[pt][ptype + "_epa"] += epa
        S[dt]["opp_" + ptype + "_epa"] -= epa
        if ptype == "field_goal" and fgr:
            S[pt]["fga"] += 1
            S[pt]["fgm"] += fgr == "made"
    return S, fg


def penalties(c, season, through):
    if "penalty_team" not in cols(c):
        return None
    out = defaultdict(lambda: [0, 0.0])
    for t, y in c.execute("SELECT penalty_team, penalty_yards FROM pbp WHERE season=? AND week<=? AND "
                          "season_type='REG' AND penalty=1 AND penalty_team IS NOT NULL", (season, through)):
        out[t][0] += 1
        out[t][1] += y or 0
    return out


def fumble_luck(c, season, through):
    """Recoveries of all fumbles in a team's games (own + opponent), vs the ~50% norm."""
    if "fumble_recovery_1_team" not in cols(c):
        return None
    out = defaultdict(lambda: [0, 0])          # [fumbles in games, recovered by this team]
    for gid, pt, dt, rec in c.execute("SELECT game_id, posteam, defteam, fumble_recovery_1_team FROM pbp WHERE "
                                      "season=? AND week<=? AND season_type='REG' AND fumble=1 AND "
                                      "fumble_recovery_1_team IS NOT NULL", (season, through)):
        for t in (pt, dt):
            out[t][0] += 1
            out[t][1] += rec == t
    return out


def pff_qbs(season):
    files = sorted(glob.glob(os.path.join(HERE, "data", "pff", f"{season}_wk*", "passing_season.csv")))
    if not files:
        return {}, None
    rows = list(csv.DictReader(open(files[-1])))
    return {r["player"]: r for r in rows}, os.path.basename(os.path.dirname(files[-1]))


def rank(vals, team, higher=True):
    order = sorted(vals, key=lambda t: vals[t], reverse=higher)
    return order.index(team) + 1 if team in order else None


def derive(d):
    p = max(d["plays"], 1)
    pn, rn = max(d["pass_n"], 1), max(d["rush_n"], 1)
    return {"epa": d["epa"] / p, "sr": d["succ"] / p, "pass_sr": d["pass_succ"] / pn, "rush_sr": d["rush_succ"] / rn,
            "early_sr": d["early_succ"] / max(d["early_n"], 1), "pass_exp": d["pass_exp"] / pn,
            "rush_exp": d["rush_exp"] / rn,
            "nonexp_epa": (d["epa"] - d["exp_epa"]) / max(d["plays"] - d["pass_exp"] - d["rush_exp"], 1),
            "third": d["third_conv"] / max(d["third_n"], 1),
            "rz_td": d["rz_td"] / d["rz_trips"] if d["rz_trips"] else None, "rz_trips": d["rz_trips"],
            "to": d["int"] + d["fum_lost"], "int": d["int"], "fum_lost": d["fum_lost"], "fum": d.get("fum", 0),
            "ff": d.get("ff", 0), "sack_rate": d["sack"] / max(d["db"], 1), "plays": d["plays"]}


METRICS = [  # key, label, higher_is_better_for_offense
    ("epa", "EPA/play", True), ("sr", "Success rate", True), ("pass_sr", "Pass success", True),
    ("rush_sr", "Rush success", True), ("early_sr", "Early-down success", True),
    ("pass_exp", "Explosive pass rate (20+)", True), ("rush_exp", "Explosive rush rate (10+)", True),
    ("third", "3rd-down conversion", True), ("rz_td", "Red-zone TD rate", True),
    ("sack_rate", "Sack rate", False)]


def sheet(away, home, season=None, through=None):
    c = con()
    season = season or c.execute("SELECT MAX(season) FROM pbp").fetchone()[0]
    through = through or latest_week(c, season)
    tg = team_games(c, season, through)
    full = {t: {s: derive(v) for s, v in u.items()} for t, u in unit_stats(c, season, through).items()}
    last5 = {t: {gid for _, gid, _ in g[-5:]} for t, g in tg.items()}
    recent = {t: {s: derive(v) for s, v in u.items()} for t, u in unit_stats(c, season, through, last5).items()}
    st, has_fg = st_stats(c, season, through)
    pen = penalties(c, season, through)
    fl = fumble_luck(c, season, through)
    qbs, pff_wk = pff_qbs(season)
    ng = {t: len(g) for t, g in tg.items()}
    out = [f"MATCHUP SHEET {away} @ {home}: {season} through Week {through} (ranks of 32; defense ranks: 1 = best)"]

    def line(label, key, team, side, fmt="{:.3f}", higher=True):
        vals = {t: full[t][side][key] for t in full if full[t][side][key] is not None}
        v, r5 = full[team][side][key], recent.get(team, {}).get(side, {}).get(key)
        if v is None:
            return f"  {label:28} n/a"
        best_high = higher if side == "off" else not higher
        rk = rank(vals, team, best_high)
        rec = (" | last5 " + fmt.format(r5)) if r5 is not None else ""
        return f"  {label:28} {fmt.format(v)} (#{rk}){rec}"

    for off, deff in ((away, home), (home, away)):
        out += ["", f"== {off} OFFENSE vs {deff} DEFENSE"]
        for key, label, hi in METRICS:
            fmt = "{:.3f}" if key == "epa" else "{:.1%}"
            out.append(f"{line(label, key, off, 'off', fmt, hi):58}|{line(label, key, deff, 'def', fmt, hi)[30:]}")
        out.append(line("EPA/play without explosives", "nonexp_epa", off, "off", "{:.3f}") + "   (shows how the"
                   " offense does when it can't hit big plays)")
    out += ["", "== TURNOVERS (season)"]
    for t in (away, home):
        o, d = full[t]["off"], full[t]["def"]
        line_ = (f"  {t}: giveaways {o['to']:.0f} (INT {o['int']:.0f}, fumbles lost {o['fum_lost']:.0f}) | takeaways "
                 f"{d['to']:.0f} (INT {d['int']:.0f}, fumbles rec {d['fum_lost']:.0f}) | margin {d['to'] - o['to']:+.0f} "
                 f"in {ng.get(t, 0)} games")
        if d["ff"]:
            line_ += f" | forced fumbles {d['ff']:.0f}"
        out.append(line_)
        if fl:
            n, r = fl[t]
            if n:
                out.append(f"     fumble recoveries in their games: {r}/{n} = {r / n:.0%} (norm ~50%)")
    if not fl:
        out.append("  (forced fumbles / recovery luck need the 12/14 pbp rebuild: run kb_build.py --sources pbp)")
    out += ["", "== SPECIAL TEAMS (net EPA, + = helps the team)"]
    stv = {t: st[t]["net"] / max(ng.get(t, 1), 1) for t in st if t in ng}
    for t in (away, home):
        s = st[t]
        x = f"  {t}: net {stv[t]:+.2f}/game (#{rank(stv, t)}) | punting {s['punt_epa']:+.1f} | kickoffs " \
            f"{s['opp_kickoff_epa']:+.1f} | FG/XP {s['field_goal_epa'] + s['extra_point_epa']:+.1f} | " \
            f"returns {s['kickoff_epa'] + s['opp_punt_epa']:+.1f}"
        if has_fg and s["fga"]:
            x += f" | FG {s['fgm']:.0f}/{s['fga']:.0f}"
        out.append(x)
    if pen:
        out += ["", "== PENALTIES"]
        pv = {t: pen[t][1] / max(ng.get(t, 1), 1) for t in pen if t in ng}
        for t in (away, home):
            out.append(f"  {t}: {pen[t][0]} accepted, {pv[t]:.0f} yds/game (#{rank(pv, t, False)} fewest)")
    if qbs:
        out += ["", f"== QB TURNOVER-WORTHY PLAYS (PFF, {pff_wk})"]
        allr = [r for r in qbs.values() if int(r["dropbacks"]) >= 150]
        lg_twp = sum(float(r["twp_rate"]) * int(r["dropbacks"]) / 100 for r in allr)
        lg_int = sum(int(r["interceptions"]) for r in allr)
        conv = lg_int / lg_twp if lg_twp else 0.5
        for r in qbs.values():
            if r["team_name"] in (away, home):
                twp = float(r["twp_rate"]) * int(r["dropbacks"]) / 100
                exp = twp * conv
                out.append(f"  {r['player']} ({r['team_name']}): TWP rate {r['twp_rate']}% (~{twp:.0f} TWPs), "
                           f"INTs {r['interceptions']} vs ~{exp:.1f} expected ({int(r['interceptions']) - exp:+.1f})"
                           f" | big-time throw rate {r['btt_rate']}%")
    # ---- truth checks -------------------------------------------------------------------
    out += ["", "== DOES THE DATA LIE? (automatic checks)"]
    flags = []
    for t in (away, home):
        o, d = full[t]["off"], full[t]["def"]
        margin = d["to"] - o["to"]
        if abs(margin) >= 6:
            flags.append(f"{t} turnover margin {margin:+.0f}: margin barely carries week to week; expect it to "
                         f"drift toward 0, so results may overstate ({'+' if margin > 0 else '-'}) this team.")
        if fl and fl[t][0] >= 8 and abs(fl[t][1] / fl[t][0] - LG_FUMBLE_RECOVERY) >= 0.15:
            flags.append(f"{t} recovered {fl[t][1]}/{fl[t][0]} fumbles: that's luck, not skill.")
        for side, who in (("off", "offense"), ("def", "defense")):
            u = full[t][side]
            if u["rz_td"] is not None and u["rz_trips"] >= 15 and (u["rz_td"] >= 0.70 or u["rz_td"] <= 0.45):
                flags.append(f"{t} {who} red-zone TD rate {u['rz_td']:.0%} on {u['rz_trips']} trips: extreme, "
                             f"tends to regress toward ~57%.")
            r5 = recent.get(t, {}).get(side)
            if r5 and abs(r5["epa"] - u["epa"]) >= 0.08:
                flags.append(f"{t} {who} last 5 EPA/play {r5['epa']:+.3f} vs season {u['epa']:+.3f}: real change "
                             f"(QB/injury/scheme) or schedule? Check who they played.")
        ex_rank = rank({x: full[x]["off"]["pass_exp"] + full[x]["off"]["rush_exp"] for x in full}, t)
        ne_rank = rank({x: full[x]["off"]["nonexp_epa"] for x in full}, t)
        if ex_rank - ne_rank <= -10:
            flags.append(f"{t} offense ranks #{ex_rank} in explosive rate but #{ne_rank} on non-explosive plays: "
                         f"it leans on big plays, which weather and good safeties take away.")
    # schedule: average defensive EPA allowed by opponents faced (and offense faced)
    for t in (away, home):
        opps = [o for _, _, o in tg.get(t, [])]
        od = sum(full[o]["def"]["epa"] for o in opps if o in full) / max(len(opps), 1)
        oo = sum(full[o]["off"]["epa"] for o in opps if o in full) / max(len(opps), 1)
        flags.append(f"{t} schedule: opponents' defenses averaged {od:+.3f} EPA/play allowed, opponents' "
                     f"offenses {oo:+.3f}. Opp-adjusted: offense {full[t]['off']['epa'] - od:+.3f}, "
                     f"defense {full[t]['def']['epa'] - oo:+.3f} (lower is better).")
    out += ["  - " + f for f in flags]
    return "\n".join(out)


if __name__ == "__main__":
    a = [x for x in sys.argv[1:] if not x.startswith("--")]
    opt = lambda k: int(sys.argv[sys.argv.index(k) + 1]) if k in sys.argv else None  # noqa: E731
    print(sheet(a[0].upper(), a[1].upper(), opt("--season"), opt("--through")))
