"""Probability pricing — how much of each injury belongs in our number.

For every starter / effective starter on the latest injury_feed snapshot:
    role   -> value      (data/player_values.csv: defaults by role + per-player overrides)
    status -> p_out      (availability.py base rates; long-term IR/PUP = already in ratings)
    in the number = p_out x value

Calls already baked into the ratings (priced_injuries rows "in <TEAM> Off/Def") are
netted out so nothing is counted twice: the adjustment is (p_out - baked) x value,
which can hand value BACK when a priced-out player becomes likely to play.

Proposes only. Never edits ratings.csv. A change that moves our line past rounding
is listed as needing Sean's call.

CLI:
    python3 pricing.py week [N] [--year Y]   # proposed injury layer for every game
"""

import argparse
import csv
import os
import re
import sqlite3
import sys
from collections import defaultdict

import availability
import injury_feed as F

HERE = os.path.dirname(os.path.abspath(__file__))
VALUES_CSV = os.path.join(HERE, "data", "player_values.csv")
LONG_TERM = {"injured reserve", "ir", "pup", "nfi", "suspended", "sus", "na"}
EDGE_POS = {"DE", "LDE", "RDE", "LOLB", "ROLB", "ED"}
DT_POS = {"DT", "NT", "LDT", "RDT"}
LB_POS = {"WLB", "MLB", "SLB", "LILB", "RILB", "LB"}
CB_POS = {"LCB", "RCB", "NB", "CB"}
S_POS = {"SS", "FS", "S"}
OL_POS = {"LT", "LG", "C", "RG", "RT"}
WR_POS = {"LWR", "RWR", "SWR", "WR"}
UNIT = {"WR": "WR", "LT": "OL", "OL": "OL", "EDGE": "DL", "DT": "DL", "LB1": "LB", "LB": "LB",
        "CB": "DB", "S": "DB"}
MIN_P = 0.05     # below this chance of missing, nothing goes in the number


def load_values(path=VALUES_CSV):
    defaults, players, rules = {}, {}, {}
    with open(path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            v = float(r["value"])
            if r["kind"] == "default":
                defaults[r["key"]] = v
            elif r["kind"] == "player":
                team, name = r["key"].split("|", 1)
                players[(team, F.norm(name))] = (v, r.get("note", ""))
            elif r["kind"] == "rule":
                rules[r["key"]] = v
    return defaults, players, rules


def usage(year, db_path=None):
    """{(team, norm name): {"targets": n, "def_pct": x}} for this season, from the KB."""
    import kb
    out = defaultdict(dict)
    con = sqlite3.connect(db_path or kb.DB_PATH)
    try:
        for name, team, tg in con.execute(
                "SELECT player_display_name, team, SUM(targets) FROM player_week "
                "WHERE season=? GROUP BY 1, 2", (year,)):
            out[(team, F.norm(name))]["targets"] = tg or 0
        for name, team, d in con.execute(
                "SELECT player, team, AVG(defense_pct) FROM snap_counts "
                "WHERE season=? AND game_type='REG' GROUP BY 1, 2", (year,)):
            out[(team, F.norm(name))]["def_pct"] = d or 0
    except sqlite3.Error:
        pass
    finally:
        con.close()
    return out


def role_key(rec, team_recs_by_pos, use):
    """Role used to look up a default value, e.g. 'WR1', 'LT', 'EDGE'."""
    if rec["role"] == "EFFECTIVE":
        return "EFFECTIVE"
    d = rec.get("depth") or {}
    pos = (d.get("pos") or rec.get("position") or "").upper()
    team = rec["team"]
    if pos == "QB":
        return "QB"
    if pos in OL_POS:
        return "LT" if pos == "LT" else "OL"
    if pos in WR_POS or rec.get("position") == "WR":
        # WR rank by this season's targets among the team's starting receivers
        mine = use.get((team, F.norm(rec["name"])), {}).get("targets", 0)
        better = sum(1 for n in team_recs_by_pos.get("WR", ())
                     if use.get((team, n), {}).get("targets", 0) > mine)
        return f"WR{min(better + 1, 3)}"
    if pos == "TE":
        return "TE1"
    if pos in ("RB", "FB"):
        return "RB1"
    if pos in EDGE_POS:
        return "EDGE"
    if pos in DT_POS:
        return "DT"
    if pos in LB_POS:
        mine = use.get((team, F.norm(rec["name"])), {}).get("def_pct", 0)
        top = max([use.get((team, n), {}).get("def_pct", 0) for n in team_recs_by_pos.get("LB", ())] + [0])
        return "LB1" if mine and mine >= top else "LB"
    if pos in CB_POS:
        return "CB"
    if pos in S_POS:
        return "S"
    return None


def p_out_of(rec, model):
    """(p_out, reason) from the feed record. Long-term statuses return (None, ...)
    — those are already in the ratings."""
    st = (rec.get("status") or "").strip()
    if st.lower() in LONG_TERM:
        return None, f"{st}: long-term, already in the ratings"
    status = {"questionable": "Questionable", "doubtful": "Doubtful", "out": "Out"}.get(st.lower(), "None")
    prac = rec.get("practice") or ""
    prac = ("DNP" if prac.startswith("Did Not") else "Limited" if prac.startswith("Limited")
            else "Full" if prac.startswith("Full") else None)
    if status == "None" and prac in (None, "Full"):
        return 0.0, "healthy"
    group = availability.GROUP.get((rec.get("position") or "").upper(), "other")
    p, why = model.p_plays(status, prac, group, rec.get("body_part"))
    if p is None:
        return None, why
    return 1.0 - p, why


_BAKED_RE = re.compile(r"\bin [A-Z]{2,3} (Off|Def)\b")


def with_carried(priced, year, week):
    """This week's calls plus earlier-week calls that are still baked into the ratings.

    A hand call like "in JAX Off (-0.5)" from Week 12 stays in the rating until Sean restores it,
    so Week 13 must treat that player as already OUT (no second charge if he's still out, value
    handed back if he's now likely to play). Only the latest HAND call per player counts (auto
    injury-layer rows, the ones with p_out, never bake anything into ratings)."""
    import previews
    latest = {}
    if os.path.exists(previews.PRICED_CSV):
        with open(previews.PRICED_CSV, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if str(r.get("season")) != str(year) or not str(r.get("week", "")).isdigit():
                    continue
                if int(r["week"]) >= int(week) or (r.get("p_out") or "").strip():
                    continue
                for n in r["player"].split(" + "):
                    k = (r["team"], F.norm(n))
                    if k not in latest or int(r["week"]) >= int(latest[k]["week"]):
                        latest[k] = r
    out = {t: list(rs) for t, rs in priced.items()}
    for (team, _), r in latest.items():
        if r["priced"].upper() == "OUT" and _BAKED_RE.search(r.get("impact") or "") \
                and not r["impact"].lower().startswith("not yet") and r not in out.get(team, []):
            out.setdefault(team, []).append(dict(r, carried=r["week"]))
    return out


def baked_fraction(priced_rows, rec):
    """1.0 if our existing call already has this player OUT in the ratings, else 0."""
    for r in priced_rows:
        names = [F.norm(n) for n in r["player"].split(" + ")]
        if F.norm(rec["name"]) in names and r["priced"].upper() == "OUT" \
                and not r["impact"].lower().startswith("not yet"):
            return 1.0
    return 0.0


def price_team(team_recs, model, values, use, priced_rows):
    defaults, players, rules = values
    by_pos = defaultdict(list)
    for r in team_recs:
        if r["role"] == "STARTER":
            d = (r.get("depth") or {}).get("pos", "")
            by_pos["WR" if (d in WR_POS or r.get("position") == "WR") else
                   "LB" if d in LB_POS else d].append(F.norm(r["name"]))
    items = []
    for r in team_recs:
        if r["role"] not in ("STARTER", "EFFECTIVE"):
            continue
        p, why = p_out_of(r, model)
        if p is None or p < MIN_P:
            continue
        key = role_key(r, by_pos, use)
        if key in (None, "QB"):
            continue   # QBs are priced through qb_depth (starter vs backup), not here
        ov = players.get((r["team"], F.norm(r["name"])))
        value = ov[0] if ov else defaults.get(key, 0.0)
        baked = baked_fraction(priced_rows, r)
        items.append({"rec": r, "role_key": key, "value": value, "override": bool(ov),
                      "p_out": round(p, 2), "why": why, "baked": baked,
                      "adjust": round((p - baked) * value, 2)})
    # cluster: 2+ likely-out starters in one unit -> extra, unless already baked
    units = defaultdict(list)
    for it in items:
        if it["p_out"] >= 0.5 and not it["baked"]:
            units[UNIT.get(it["role_key"], "")].append(it)
    clusters = []
    for u, its in units.items():
        if u and len(its) >= 2:
            clusters.append({"unit": u, "players": [i["rec"]["name"] for i in its],
                             "adjust": rules.get("cluster", 0.0)})
    total = round(sum(i["adjust"] for i in items) + sum(c["adjust"] for c in clusters), 2)
    return {"items": items, "clusters": clusters, "total": total}


def price_week(year, week, snap_feed=None, include_final=False):
    """Per game: ratings line, proposed line after the injury layer, and the items."""
    import picks
    import previews
    snap_feed = snap_feed or F.latest(year, week)
    if not snap_feed:
        raise SystemExit(f"no injury_feed snapshot for {year} week {week}: run injury_feed.py pull")
    model = availability.Model()
    values = load_values()
    use = usage(year)
    priced = with_carried(previews.load_priced(year, week), year, week)
    by_team = defaultdict(list)
    for r in snap_feed["records"]:
        by_team[r["team"]].append(r)
    ratings = picks.load_ratings()
    hfa, dh = picks.load_hfa()
    rows = {r["team"]: r for r in csv.DictReader(open(os.path.join(HERE, "data", "ratings.csv")))}
    from espn_api import fetch_json
    out = []
    for e in fetch_json(picks.SCOREBOARD.format(year=year, week=week))["events"]:
        L = picks._line_for_event(e, ratings, hfa, dh, {}, picks._now())
        if not L or (L["final"] and not include_final):
            continue
        snap = previews._snapshot(L, rows, hfa, dh)
        game = {"L": L, "snap": snap, "teams": {}}
        for side in ("away", "home"):
            ab = L[f"{side}_abbr"]
            game["teams"][side] = price_team(by_team.get(ab, []), model, values, use, priced.get(ab, []))
        swing_home = -game["teams"]["home"]["total"]
        swing_away = -game["teams"]["away"]["total"]
        base = previews._line_if(snap, "home", 0.0)
        raw = -(snap["home_total"] + swing_home - (snap["away_total"] + swing_away) + snap["hfa"])
        game["base"] = base
        game["proposed"] = previews._round_half(raw)
        game["raw"] = round(raw, 2)
        out.append(game)
    return out, snap_feed


def print_week(games, feed, year, week):
    import previews
    print(f"Injury layer, {year} Week {week} (feed {feed['pulled_at']}). "
          f"Proposal only: ratings unchanged.\n")
    for g in games:
        L = g["L"]
        ha, aa = L["home_abbr"], L["away_abbr"]
        moved = g["proposed"] != g["base"]
        head = (f'{aa} @ {ha}: ratings line {previews.fmt_line(g["base"], ha, aa)}'
                f' -> with injury layer {previews.fmt_line(g["proposed"], ha, aa)} (raw {g["raw"]:+.2f})')
        if moved:
            head += "   << MOVES PAST ROUNDING: Sean's call"
        print(head)
        for side in ("away", "home"):
            t = g["teams"][side]
            for it in t["items"]:
                r = it["rec"]
                baked = " (already OUT in ratings)" if it["baked"] else ""
                ov = " [override]" if it["override"] else ""
                print(f'   {F.describe(r)}\n      {it["role_key"]} {it["value"]}{ov} x '
                      f'{100 * it["p_out"]:.0f}% to miss{baked} -> adjust {-it["adjust"]:+.2f}   '
                      f'({it["why"]})')
            for c in t["clusters"]:
                print(f'   cluster {L[side + "_abbr"]} {c["unit"]}: {", ".join(c["players"])} -> adjust {-c["adjust"]:+.2f}')
        print()


ORD = {1: "1st", 2: "2nd", 3: "3rd"}


def write_rows(games, year, week, path=None):
    """Append approved injury-layer rows (p_out + value) to priced_injuries.csv for
    every proposed item that isn't already covered by a call this week. Baked-in
    players are skipped (their call stands). Returns rows written."""
    import previews
    path = path or previews.PRICED_CSV
    priced = previews.load_priced(year, week)          # this week's calls only (carried ones are in games)
    with open(path, newline="", encoding="utf-8") as f:
        header = next(csv.reader(f))
    new = []
    for g in games:
        for side in ("away", "home"):
            ab = g["L"][f"{side}_abbr"]
            have = {F.norm(n) for r in priced.get(ab, []) for n in r["player"].split(" + ")}
            for it in g["teams"][side]["items"]:
                r = it["rec"]
                if F.norm(r["name"]) in have or (it["baked"] and it["p_out"] >= 0.95):
                    continue    # our call stands (or he's still out and already in the rating)
                d = r.get("depth") or {}
                string = ORD.get(d.get("string"), str(d.get("string") or "?"))
                if r["role"] == "EFFECTIVE":
                    string = "2nd (starting)"
                prac = (r.get("practice") or "").replace(" in Practice", "").replace(" In Practice", "")
                row = {"season": year, "week": week, "team": ab, "player": r["name"],
                       "position": f'{d.get("pos") or r.get("position")}', "string": string,
                       "priced": "OUT" if it["p_out"] >= 0.95 else "UNCERTAIN",
                       "impact": f'{it["role_key"]} {it["value"]:g}; {it["why"]}',
                       "swing_if_wrong": "", "note": "; ".join(x for x in (r.get("body_part"), r.get("status"), prac) if x),
                       "sleeper_ack": "Y", "p_out": f'{it["p_out"]:.2f}', "value": f'{it["value"]:g}'}
                if it["baked"]:
                    # already OUT in the rating, now likely to play: hand back the share he'll play
                    row.update(priced="UNCERTAIN", p_out=f'{it["p_out"] - 1:.2f}',
                               impact=f'already OUT in {ab} rating (earlier call); now {100 * it["p_out"]:.0f}% to miss '
                                      f'-> hands back {(1 - it["p_out"]) * it["value"]:.2f}. {it["role_key"]} {it["value"]:g}; {it["why"]}')
                new.append([row.get(h, "") for h in header])
    with open(path, "a", newline="", encoding="utf-8") as f:
        csv.writer(f, lineterminator="\n").writerows(new)
    return len(new)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("week")
    w.add_argument("week", nargs="?", type=int)
    w.add_argument("--year", type=int)
    w.add_argument("--replay", action="store_true", help="include games already played")
    w.add_argument("--write", action="store_true",
                   help="append the proposals to priced_injuries.csv (after Sean approves)")
    a = ap.parse_args(argv)
    if a.week is None or a.year is None:
        import picks
        cw, cy = picks.current_week_year()
        a.week, a.year = a.week or cw, a.year or cy
    games, feed = price_week(a.year, a.week, include_final=a.replay)
    print_week(games, feed, a.year, a.week)
    if a.write:
        print(f"wrote {write_rows(games, a.year, a.week)} injury-layer rows to priced_injuries.csv")
    return 0


if __name__ == "__main__":
    sys.exit(main())
