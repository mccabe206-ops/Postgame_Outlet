"""Probability pricing — how much of each injury belongs in our number.

For every starter / effective starter on the latest injury_feed snapshot:
    role   -> value      (data/player_values.csv: defaults by role + per-player overrides)
    status -> p_out      (availability.py base rates; long-term IR/PUP = already in ratings)
    in the number = p_out x value

Calls already baked into the ratings (priced_injuries rows "in <TEAM> Off/Def") are
netted out so nothing is counted twice: the adjustment is (p_out - baked) x value,
which can hand value BACK when a priced-out player becomes likely to play.

Proposes only. Never edits ratings.csv. A change that moves our line past rounding
is listed as needing Sean's call. When this week's layer is already saved, the STORED
line (what previews use, including hand-made source-sweep values) is printed beside the
model's, and any player whose stored chance differs from the model is marked.

Gap checks (things the per-player pricing cannot see):
  - RESTORE?            an earlier call still has a player OUT of the rating, but he is
                        off the report or has no designation + full practice
  - UNPRICED LONG-TERM  a starter on IR/PUP that no call or team note accounts for
  - QB ON THE REPORT    the QB the ratings use has a game status (QBs are swaps, not priced)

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


def with_carried(priced, year, week, path=None):
    """This week's calls plus earlier-week calls that are still baked into the ratings.

    A hand call like "in JAX Off (-0.5)" from Week 12 stays in the rating until Sean restores it,
    so Week 13 must treat that player as already OUT (no second charge if he's still out, value
    handed back if he's now likely to play). Only the latest HAND call per player counts (auto
    injury-layer rows, the ones with p_out, never bake anything into ratings)."""
    import previews
    path = path or previews.PRICED_CSV
    latest = {}
    if os.path.exists(path):
        with open(path, newline="", encoding="utf-8") as f:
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


def _same_player(a, b):
    """Exact normalized name, or same last name + first initial ("JuJu"/"Julius" Brents)."""
    if F.norm(a) == F.norm(b):
        return True
    return bool(_last_name(a)) and _last_name(a) == _last_name(b) \
        and a.strip()[:1].lower() == b.strip()[:1].lower()


def baked_fraction(priced_rows, rec):
    """1.0 if our existing call already has this player OUT in the ratings, else 0."""
    for r in priced_rows:
        if any(_same_player(rec["name"], n) for n in r["player"].split(" + ")) and r["priced"].upper() == "OUT" \
                and not r["impact"].lower().startswith("not yet"):
            return 1.0
    return 0.0


def baked_value(priced_rows, rec):
    """Value recorded on the earlier OUT call for this player (0 if the call has none)."""
    for r in priced_rows:
        if any(_same_player(rec["name"], n) for n in r["player"].split(" + ")) and r["priced"].upper() == "OUT":
            try:
                return abs(float(r.get("value") or 0))
            except ValueError:
                return 0.0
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
        if baked and not value:
            # an earlier call put him OUT of the rating at a real value; hand-backs use that
            value = baked_value(priced_rows, r)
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
            adj = rules.get("cluster", 0.0)
            clusters.append({"unit": u, "players": [i["rec"]["name"] for i in its],
                             "adjust": adj, "call": not adj})   # 0 = flag only, Sean prices it
    total = round(sum(i["adjust"] for i in items) + sum(c["adjust"] for c in clusters), 2)
    return {"items": items, "clusters": clusters, "total": total}


# ---- gap checks: things price_team cannot see ---------------------------------------

def _no_designation(rec):
    """True when the report gives no game status and no limited/DNP practice."""
    st = (rec.get("status") or "").strip().lower()
    prac = rec.get("practice") or ""
    return st in ("", "none") and (not prac or prac.startswith("Full"))


_RESTORED_RE = re.compile(r"\b(back|restor\w*|return\w*|cleared|activated|off (the )?(report|ir))\b", re.I)


def _find_rec(by_name, recs, name):
    """Exact normalized match, else a nickname-tolerant one: same last name and first
    initial, and only if exactly one player on the team fits ("JuJu" = "Julius" Brents)."""
    rec = by_name.get(F.norm(name))
    if rec is not None:
        return rec
    last, first = _last_name(name), (name.strip()[:1] or "").lower()
    hits = [r for r in recs if _last_name(r["name"]) == last and r["name"].strip()[:1].lower() == first]
    return hits[0] if len(hits) == 1 else None


def restored_in_notes(name, notes):
    """True when the team's notes, at the LAST mention of this player, say he's back
    (restores have mostly been written into ratings notes, not priced_injuries)."""
    last = _last_name(name)
    if not last or not notes:
        return False
    ms = list(re.finditer(r"\b" + re.escape(last) + r"\b", notes, re.I))
    if not ms:
        return False
    m = ms[-1]
    window = notes[max(0, m.start() - 60): m.end() + 70]
    return bool(_RESTORED_RE.search(window))


def restore_checks(carried_rows, team_recs, this_week_rows=(), notes=""):
    """Earlier-week calls that still hold a player OUT of the rating while this week's
    report says he is healthy: off the report entirely, or no designation + full practice.
    price_team only walks players ON the report, so without this check a healed player's
    value never comes back (HOU Danielle Hunter sat at -0.3 for two weeks this way).
    Skipped when the restore is already recorded: a row this week that isn't OUT for him
    (e.g. PLAYING / restored), or the team notes' last mention of him says he's back."""
    by_name = {F.norm(r["name"]): r for r in team_recs}
    settled = {F.norm(n) for r in this_week_rows if (r.get("priced") or "").upper() != "OUT"
               for n in r["player"].split(" + ")}
    out = []
    for r in carried_rows:
        if not r.get("carried"):
            continue
        for n in r["player"].split(" + "):
            n = n.strip()
            if F.norm(n) in settled or restored_in_notes(n, notes):
                continue
            rec = _find_rec(by_name, team_recs, n)
            if rec is None:
                why = "not on this week's report (likely healthy)"
            elif _no_designation(rec):
                why = "no game designation" + (", full practice" if rec.get("practice") else "")
            else:
                continue      # still hurt: price_team handles him (and any hand-back)
            out.append({"player": n, "week": r["week"], "impact": r.get("impact", ""), "why": why})
    return out


def _last_name(name):
    parts = [p for p in re.sub(r"\b(Jr|Sr)\.?|\b(II|III|IV)\b", "", name).split() if p]
    return parts[-1].lower() if parts else ""


def unpriced_long_term(team_recs, season_rows, notes):
    """Starters on IR/PUP/NFI that no call of ours accounts for. p_out_of() skips
    long-term statuses as 'already in the ratings', which is only true if someone
    priced them: a call this season (priced_injuries) or a mention in the team's notes.
    The notes match is by last name, so a shared surname can hide a real gap."""
    # only hand calls count: an injury-LAYER row (numeric p_out) moves one week's line,
    # never the rating, so it doesn't mean the player is out of the rating now
    known = {F.norm(n) for r in season_rows if not stored_rows_by_player([r])
             for n in r["player"].split(" + ")}
    low = (notes or "").lower()
    out = []
    for r in team_recs:
        if r["role"] not in ("STARTER", "EFFECTIVE"):
            continue
        if (r.get("status") or "").strip().lower() not in LONG_TERM:
            continue
        if F.norm(r["name"]) in known:
            continue
        last = _last_name(r["name"])
        if last and re.search(r"\b" + re.escape(last) + r"\b", low):
            continue
        out.append(r)
    return out


def qb_check(team_recs, qb_name):
    """The QB the ratings use, if this week's report lists him with any status.
    QBs are skipped by price_team (they're priced as a starter swap), so a QB1 on IR
    would otherwise stay in the rating unnoticed (ATL Penix, Wk14)."""
    for r in team_recs:
        if F.norm(r["name"]) == F.norm(qb_name or "") and (r.get("status") or "").strip().lower() not in ("", "none"):
            return r
    return None


def stored_rows_by_player(rows):
    """{norm name: row} for this week's stored injury-layer rows (numeric p_out)."""
    out = {}
    for r in rows:
        try:
            float(r.get("p_out"))
        except (TypeError, ValueError):
            continue
        for n in r["player"].split(" + "):
            out[F.norm(n)] = r
    return out


def season_priced(year, week):
    """{team: [rows]} — every call this season up to and including `week`."""
    import previews
    out = defaultdict(list)
    if os.path.exists(previews.PRICED_CSV):
        with open(previews.PRICED_CSV, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if str(r.get("season")) == str(year) and str(r.get("week", "")).isdigit() \
                        and int(r["week"]) <= int(week):
                    out[r["team"]].append(r)
    return out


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
    stored = previews.load_priced(year, week)          # this week's rows exactly as saved
    priced = with_carried(stored, year, week)
    season = season_priced(year, week)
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
        names = {c["team"]["abbreviation"]: c["team"].get("displayName", "")
                 for c in e["competitions"][0]["competitors"]}
        for side in ("away", "home"):
            ab = L[f"{side}_abbr"]
            recs = by_team.get(ab, [])
            t = price_team(recs, model, values, use, priced.get(ab, []))
            # what we actually saved for this week (the numbers previews use)
            srows = stored.get(ab, [])
            t["stored_layer"] = previews.injury_layer(srows)
            t["has_stored"] = any(stored_rows_by_player([r]) for r in srows)
            sp = stored_rows_by_player(srows)
            seen = set()
            for it in t["items"]:
                k = F.norm(it["rec"]["name"])
                if k in sp:
                    p = float(sp[k]["p_out"])
                    it["stored_p_out"] = p + 1 if p < 0 else p     # baked hand-backs store p_out - 1
                    seen.add(k)
            t["stored_only"] = [r for k, r in sp.items() if k not in seen]
            # gap checks
            team_row = rows.get(names.get(ab, ""), {})
            t["restore"] = restore_checks([r for r in priced.get(ab, []) if r.get("carried")], recs,
                                          srows, team_row.get("notes", ""))
            t["unpriced_ir"] = unpriced_long_term(recs, season.get(ab, []), team_row.get("notes", ""))
            t["qb_flag"] = qb_check(recs, team_row.get("qb_name"))
            game["teams"][side] = t
        swing_home = -game["teams"]["home"]["total"]
        swing_away = -game["teams"]["away"]["total"]
        base = previews._line_if(snap, "home", 0.0)
        raw = -(snap["home_total"] + swing_home - (snap["away_total"] + swing_away) + snap["hfa"])
        game["base"] = base
        game["proposed"] = previews._round_half(raw)
        game["raw"] = round(raw, 2)
        sh, sa = game["teams"]["home"]["stored_layer"], game["teams"]["away"]["stored_layer"]
        if game["teams"]["home"]["has_stored"] or game["teams"]["away"]["has_stored"]:
            sraw = -(snap["home_total"] - sh - (snap["away_total"] - sa) + snap["hfa"])
            game["stored"] = previews._round_half(sraw)
            game["stored_raw"] = round(sraw, 2)
        else:
            game["stored"] = game["stored_raw"] = None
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
        if g.get("stored") is not None:
            head += (f'\n   STORED layer (what previews use): {previews.fmt_line(g["stored"], ha, aa)}'
                     f' (raw {g["stored_raw"]:+.2f})')
        elif moved:
            head += "   << MOVES PAST ROUNDING: Sean's call"
        print(head)
        for side in ("away", "home"):
            t = g["teams"][side]
            ab = L[side + "_abbr"]
            if t.get("qb_flag"):
                print(f'   ⚠ QB IN RATINGS IS ON THE REPORT: {F.describe(t["qb_flag"])} '
                      f'-> check qb_depth / swap the starter')
            for it in t["items"]:
                r = it["rec"]
                baked = " (already OUT in ratings)" if it["baked"] else ""
                ov = " [override]" if it["override"] else ""
                st = ""
                if "stored_p_out" in it and abs(it["stored_p_out"] - it["p_out"]) >= 0.005:
                    st = f'  | STORED {100 * it["stored_p_out"]:.0f}% (model {100 * it["p_out"]:.0f}%)'
                if not it["value"]:
                    print(f'   {F.describe(r)}\n      awareness only ({it["role_key"]}, not on the star list; '
                          f'{100 * it["p_out"]:.0f}% to miss: {it["why"]})')
                    continue
                print(f'   {F.describe(r)}\n      {it["role_key"]} {it["value"]}{ov} x '
                      f'{100 * it["p_out"]:.0f}% to miss{baked} -> adjust {-it["adjust"]:+.2f}   '
                      f'({it["why"]}){st}')
            for c in t["clusters"]:
                if c.get("call"):
                    print(f'   ⚑ CLUSTER {ab} {c["unit"]}: {", ".join(c["players"])} -> Sean\'s call '
                          f'(typically 0.3-1.0: who, the injury, how long they\'ve been out)')
                else:
                    print(f'   cluster {ab} {c["unit"]}: {", ".join(c["players"])} -> adjust {-c["adjust"]:+.2f}')
            for r in t.get("stored_only", []):
                print(f'   stored only {ab} {r["player"]}: p_out {r["p_out"]} x {r["value"]}  ({(r.get("impact") or "")[:90]})')
            for x in t.get("restore", []):
                print(f'   ⚠ RESTORE? {ab} {x["player"]}: out in the rating since Wk{x["week"]} '
                      f'({x["impact"][:40]}) but {x["why"]}')
            for r in t.get("unpriced_ir", []):
                print(f'   ⚠ UNPRICED LONG-TERM: {F.describe(r)} -> no call or note covers him; is he in the rating?')
        print()
    flags = [(g["L"][s + "_abbr"], k) for g in games for s in ("away", "home")
             for k in ("restore", "unpriced_ir") if g["teams"][s].get(k)]
    qbs = [g["L"][s + "_abbr"] for g in games for s in ("away", "home") if g["teams"][s].get("qb_flag")]
    if flags or qbs:
        print(f"GAP CHECKS: {len(qbs)} QB flag(s) {qbs}; "
              f"{sum(1 for _, k in flags if k == 'restore')} team(s) with possible restores; "
              f"{sum(1 for _, k in flags if k == 'unpriced_ir')} team(s) with unpriced long-term starters.")


ORD = {1: "1st", 2: "2nd", 3: "3rd"}


def write_rows(games, year, week, path=None, teams=None):
    """Append approved injury-layer rows (p_out + value) to priced_injuries.csv for
    every proposed item that isn't already covered by a call this week. Baked-in
    players are skipped (their call stands). `teams` limits it to those abbrs.
    Returns rows written."""
    import previews
    path = path or previews.PRICED_CSV
    priced = defaultdict(list)                         # this week's calls only (carried ones are in games)
    with open(path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if str(r.get("season")) == str(year) and str(r.get("week")) == str(week):
                priced[r["team"]].append(r)
    with open(path, newline="", encoding="utf-8") as f:
        header = next(csv.reader(f))
    new = []
    for g in games:
        for side in ("away", "home"):
            ab = g["L"][f"{side}_abbr"]
            if teams is not None and ab not in teams:
                continue
            have = {F.norm(n) for r in priced.get(ab, []) for n in r["player"].split(" + ")}
            for it in g["teams"][side]["items"]:
                r = it["rec"]
                if not it["value"]:
                    continue    # awareness only: nothing goes in the number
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


# ---- final-report refresh: stored rows follow the official game status ---------------

FINAL_WINDOW_H = 40     # a pull this close to kickoff is after every team's final report
_LOCK_RE = re.compile(r"\bSean call\b|\bLOCK(ED)?\b", re.I)
_FINAL_PREFIX_RE = re.compile(r"^FINAL \S+: .*? \| ")


def is_locked(row):
    """A hand-set availability call ("Sean call", "LOCK") that only an official Out/Doubtful beats."""
    return bool(_LOCK_RE.search(f'{row.get("impact") or ""} {row.get("note") or ""}'))


def _utc(s):
    from datetime import datetime, timezone
    s = (s or "").replace("Z", "")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y%m%dT%H%M%S"):
        try:
            return datetime.strptime(s[:19] if "-" in s else s, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def has_final_report(team_recs, kickoff, pulled_at):
    """True when this snapshot carries the team's final report: nfl.com shows a game
    status for someone, or the pull is within FINAL_WINDOW_H hours of kickoff (a team
    can issue a final report with no designations at all)."""
    if any((r.get("nfl") or {}).get("game_status") for r in team_recs):
        return True
    k, p = _utc(kickoff), _utc(pulled_at)
    return bool(k and p and 0 <= (k - p).total_seconds() / 3600 <= FINAL_WINDOW_H)


def refresh_final(games, feed, year, week, path=None, model=None):
    """Overwrite this week's stored injury-layer rows (numeric p_out) with the final
    report: cleared players go to 0, ruled-out players to 1 (or 0 hand-back when the
    rating already has them out), Questionables to the model's final-practice rate.
    Rows marked "Sean call"/"LOCK" are kept unless the official status is Out/Doubtful.
    Hand rating calls (no p_out) are never touched. Returns a list of changes."""
    import previews
    path = path or previews.PRICED_CSV
    model = model or availability.Model()
    with open(path, newline="", encoding="utf-8") as f:
        rd = csv.DictReader(f)
        header, rows = rd.fieldnames, list(rd)
    by_team = defaultdict(list)
    for r in feed["records"]:
        by_team[r["team"]].append(r)
    this_week = defaultdict(list)
    for r in rows:
        if str(r.get("season")) == str(year) and str(r.get("week")) == str(week):
            this_week[r["team"]].append(r)
    hand = {t: [r for r in rs if not stored_rows_by_player([r])]
            for t, rs in with_carried(this_week, year, week, path).items()}
    changes, final_teams = [], set()
    for g in games:
        kick = g["L"].get("kickoff_iso") or g["L"].get("kickoff")
        for side in ("away", "home"):
            ab = g["L"][f"{side}_abbr"]
            recs = by_team.get(ab, [])
            if not has_final_report(recs, kick, feed.get("pulled_at")):
                continue
            final_teams.add(ab)
            for row in rows:
                if (str(row.get("season")), str(row.get("week")), row.get("team")) != (str(year), str(week), ab) \
                        or not stored_rows_by_player([row]):
                    continue
                name = row["player"]
                rec = next((r for r in recs if _same_player(r["name"], name)), None)
                official = ((rec or {}).get("nfl") or {}).get("game_status") or ""
                if is_locked(row) and official.lower() not in ("out", "doubtful"):
                    continue
                if rec is None:
                    p, why = 0.0, "not on the final report"
                else:
                    p, why = p_out_of(rec, model)
                    if p is None:
                        p, why = 1.0, why.split(":")[0] + " (moved to a long-term list)"
                baked = baked_fraction(hand.get(ab, []), {"name": name})
                new = round(p - baked, 2)
                old = float(row["p_out"])
                if abs(new - old) < 0.005:
                    continue
                row["p_out"] = f"{new:.2f}"
                row["priced"] = "OUT" if p >= 0.95 else ("IN" if p == 0 else "UNCERTAIN")
                old_pct = 100 * (old + 1 if old < 0 else old)
                row["impact"] = (f'FINAL {str(feed.get("pulled_at"))[:10]}: {why}; was {old_pct:.0f}% to miss | '
                                 + _FINAL_PREFIX_RE.sub("", row.get("impact") or ""))
                changes.append({"team": ab, "player": name, "old": old, "new": new, "why": why,
                                "official": official or "no designation",
                                "points": round((new - old) * float(row.get("value") or 0), 3)})
    if changes:
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=header, lineterminator="\n")
            w.writeheader()
            w.writerows(rows)
    added = write_rows([g for g in games if "teams" in g], year, week, path, teams=final_teams) \
        if final_teams else 0
    return changes, added


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("week")
    w.add_argument("week", nargs="?", type=int)
    w.add_argument("--year", type=int)
    w.add_argument("--replay", action="store_true", help="include games already played")
    w.add_argument("--write", action="store_true",
                   help="append the proposals to priced_injuries.csv (after Sean approves)")
    w.add_argument("--refresh-final", action="store_true",
                   help="overwrite stored injury-layer rows from each team's final report (scheduled job)")
    a = ap.parse_args(argv)
    if a.week is None or a.year is None:
        import picks
        cw, cy = picks.current_week_year()
        a.week, a.year = a.week or cw, a.year or cy
    games, feed = price_week(a.year, a.week, include_final=a.replay)
    if a.refresh_final:
        changes, added = refresh_final(games, feed, a.year, a.week)
        for c in changes:
            print(f'FINAL-REPORT UPDATE {c["team"]} {c["player"]} ({c["official"]}): stored p_out '
                  f'{c["old"]:+.2f} -> {c["new"]:+.2f} ({c["why"]}); line effect {-c["points"]:+.3f} for {c["team"]}')
        print(f"final-report refresh: {len(changes)} stored row(s) updated, {added} new row(s) added")
        games, feed = price_week(a.year, a.week, include_final=a.replay)
    print_week(games, feed, a.year, a.week)
    if a.write:
        print(f"wrote {write_rows(games, a.year, a.week)} injury-layer rows to priced_injuries.csv")
    return 0


if __name__ == "__main__":
    sys.exit(main())
