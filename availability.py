"""Chance-to-play base rates from history — "not all Questionables are equal".

Joins the official weekly injury reports (KB `injuries`, nflverse) to who actually
played (KB `snap_counts`: any offensive, defensive or special-teams snap), then
measures P(plays) by game status x final practice status x position group, and by
body part where the sample allows.

Era rule (Sean's): 2021+ is shown first and weighted most; 2013-2019 shown beside it;
2020 (COVID) excluded. snap_counts starts in 2013. Regular season only.

Join: injuries.gsis_id -> rosters.pfr_id -> snap_counts.pfr_player_id, falling back
to normalized name + team + season + week. A player-week only counts if his TEAM
has snap rows that week (so byes and missing games never read as "didn't play").

Read-only. Never edits ratings or priced_injuries.

CLI:
    python3 availability.py table            # the base-rate table (2021+ | 2013-19)
    python3 availability.py lookup "Questionable" "Did Not Participate" WR [hamstring]
"""

import argparse
import os
import sqlite3
import sys
from collections import defaultdict

import kb
from injury_feed import norm

GROUP = {"QB": "QB", "RB": "RB", "FB": "RB", "WR": "WR", "TE": "TE",
         "T": "OL", "G": "OL", "C": "OL", "OT": "OL", "OG": "OL", "OL": "OL",
         "DE": "DL", "DT": "DL", "NT": "DL", "DL": "DL",
         "LB": "LB", "ILB": "LB", "OLB": "LB", "MLB": "LB",
         "CB": "DB", "S": "DB", "SS": "DB", "FS": "DB", "DB": "DB",
         "K": "ST", "P": "ST", "LS": "ST"}
STATUS = ("Questionable", "Doubtful", "Out")
PRACTICE = {"Did Not Participate In Practice": "DNP",
            "Limited Participation in Practice": "Limited",
            "Full Participation in Practice": "Full"}
# body-part buckets with enough volume to split on (soft-tissue vs the rest)
BODY = {"hamstring": "hamstring", "ankle": "ankle", "knee": "knee", "concussion": "concussion",
        "calf": "calf", "groin": "groin", "quadricep": "quad", "foot": "foot",
        "shoulder": "shoulder", "illness": "illness", "back": "back", "hip": "hip"}
ERAS = (("2021+", 2021, 2099), ("2013-19", 2013, 2019))
MIN_N = 30   # below this, a cell is shown but marked thin and never used for pricing


def body_bucket(text):
    t = (text or "").lower()
    for k, v in BODY.items():
        if k in t:
            return v
    return "other" if t else "none"


def era_of(season):
    for name, lo, hi in ERAS:
        if lo <= season <= hi:
            return name
    return None


def load_rows(db_path=None):
    """[(season, group, status, practice, body, played)] for REG injury-report
    player-weeks whose team played that week, limited to REGULARS (took snaps in
    one of the team's previous two games)."""
    con = sqlite3.connect(db_path or kb.DB_PATH)
    try:
        played_ids, played_names, team_weeks = set(), set(), set()
        team_games = defaultdict(list)   # (season, team) -> sorted weeks played
        for season, week, team, pfr, name, o, d, s in con.execute(
                "SELECT season, week, team, pfr_player_id, player, offense_snaps, defense_snaps, "
                "st_snaps FROM snap_counts WHERE game_type='REG'"):
            if (season, week, team) not in team_weeks:
                team_games[(season, team)].append(week)
            team_weeks.add((season, week, team))
            if (o or 0) + (d or 0) + (s or 0) > 0:
                played_ids.add((season, week, pfr))
                played_names.add((season, week, team, norm(name)))
        for v in team_games.values():
            v.sort()
        pfr_of = dict(con.execute(
            "SELECT DISTINCT gsis_id, pfr_id FROM rosters WHERE gsis_id IS NOT NULL AND pfr_id IS NOT NULL"))
        out = []
        for season, week, team, gsis, name, pos, status, prac, inj in con.execute(
                "SELECT season, week, team, gsis_id, full_name, position, report_status, "
                "practice_status, report_primary_injury FROM injuries "
                "WHERE game_type='REG' AND season<>2020"):
            if (season, week, team) not in team_weeks:
                continue
            status = (status or "").strip() or "None"
            if status not in STATUS and status != "None":
                continue
            prac = PRACTICE.get((prac or "").strip())
            if not prac:
                continue
            pfr = pfr_of.get(gsis)

            def took_snaps(wk):
                return ((season, wk, pfr) in played_ids if pfr
                        else (season, wk, team, norm(name)) in played_names)
            # REGULARS only: he took snaps in one of his team's previous two games.
            # (A healthy QB2 never "plays"; that's not the question we price.)
            prior = [w for w in team_games[(season, team)] if w < week][-2:]
            if not prior or not any(took_snaps(w) for w in prior):
                continue
            played = took_snaps(week)
            out.append((season, GROUP.get((pos or "").upper(), "other"), status, prac,
                        body_bucket(inj), played))
        return out
    finally:
        con.close()


def rates(rows, keyfn):
    """{key: {era: [played, n]}}"""
    t = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    for r in rows:
        era = era_of(r[0])
        if not era:
            continue
        k = keyfn(r)
        if k is None:
            continue
        cell = t[k][era]
        cell[0] += r[5]
        cell[1] += 1
    return t


def fmt_cell(c):
    if not c or not c[1]:
        return "—"
    pct = 100.0 * c[0] / c[1]
    return f"{pct:3.0f}% (n={c[1]}){'*' if c[1] < MIN_N else ''}"


class Model:
    """Base-rate lookup with fallback from most to least specific cell. Only cells
    with n >= MIN_N in the 2021+ era are used; the reason string says which."""

    def __init__(self, rows=None):
        rows = rows if rows is not None else load_rows()
        self.by = {
            "status+practice+group+body": rates(rows, lambda r: (r[2], r[3], r[1], r[4])),
            "status+practice+group": rates(rows, lambda r: (r[2], r[3], r[1])),
            "status+practice+body": rates(rows, lambda r: (r[2], r[3], r[4])),
            "status+practice": rates(rows, lambda r: (r[2], r[3])),
            "status": rates(rows, lambda r: (r[2],)),
        }

    def _cell(self, level, key):
        c = self.by[level].get(key, {}).get("2021+")
        return c if c and c[1] >= MIN_N else None

    def p_plays(self, status, practice, group, body=None):
        """(p, reason). Most specific usable cell wins; if position x body part is
        too thin, blend the position-group rate with the body-part rate (weighted
        by sample size) so the injury type still counts."""
        status = status or "None"
        practice = {"DNP": "DNP", "Limited": "Limited", "Full": "Full"}.get(practice, PRACTICE.get(practice))
        if status in ("Out", "Doubtful"):
            c = self._cell("status", (status,))
            if c:
                return c[0] / c[1], f"{status}: plays {100 * c[0] / c[1]:.0f}% (n={c[1]}, 2021+)"
        if not practice:
            c = self._cell("status", (status,))
            return ((c[0] / c[1], f"{status}, no practice report: plays {100 * c[0] / c[1]:.0f}% (n={c[1]}, 2021+)")
                    if c else (None, "no base rate with enough history"))
        b = body_bucket(body) if body else None
        st = "no status" if status == "None" else status
        if b and b not in ("none", "other"):
            c = self._cell("status+practice+group+body", (status, practice, group, b))
            if c:
                p = c[0] / c[1]
                return p, f"{st} + {practice} + {group} + {b}: plays {100 * p:.0f}% (n={c[1]}, 2021+)"
            g = self._cell("status+practice+group", (status, practice, group))
            h = self._cell("status+practice+body", (status, practice, b))
            if g and h:
                p = (g[0] + h[0]) / (g[1] + h[1])
                return p, (f"{st} + {practice}: {group}s play {100 * g[0] / g[1]:.0f}% (n={g[1]}), "
                           f"{b} {100 * h[0] / h[1]:.0f}% (n={h[1]}); blended {100 * p:.0f}% (2021+)")
            if h:
                p = h[0] / h[1]
                return p, f"{st} + {practice} + {b}: plays {100 * p:.0f}% (n={h[1]}, 2021+)"
        for level, k in (("status+practice+group", (status, practice, group)),
                         ("status+practice", (status, practice)), ("status", (status,))):
            c = self._cell(level, k)
            if c:
                p = c[0] / c[1]
                return p, f"{' + '.join(x if x != 'None' else 'no status' for x in k)}: plays {100 * p:.0f}% (n={c[1]}, 2021+)"
        return None, "no base rate with enough history"


def print_table(rows):
    t = rates(rows, lambda r: (r[2], r[3]))
    print("Chance a listed player PLAYS (took a snap), by game status x final practice day")
    print(f'{"status":13}{"practice":9}{"2021+":>18}{"2013-19":>18}')
    for st in ("None",) + STATUS:
        for pr in ("Full", "Limited", "DNP"):
            c = t.get((st, pr))
            if not c:
                continue
            print(f'{"(no status)" if st == "None" else st:13}{pr:9}{fmt_cell(c.get("2021+")):>18}'
                  f'{fmt_cell(c.get("2013-19")):>18}')
    print("\nQuestionable, by position group x final practice day (2021+)")
    g = rates(rows, lambda r: (r[1], r[3]) if r[2] == "Questionable" else None)
    groups = ("QB", "RB", "WR", "TE", "OL", "DL", "LB", "DB")
    print(f'{"":9}' + "".join(f"{x:>16}" for x in groups))
    for pr in ("Full", "Limited", "DNP"):
        print(f"{pr:9}" + "".join(f'{fmt_cell(g.get((x, pr), {}).get("2021+")):>16}' for x in groups))
    print("\nQuestionable, by body part x final practice day (2021+)")
    b = rates(rows, lambda r: (r[4], r[3]) if r[2] == "Questionable" else None)
    parts = sorted({k[0] for k in b if k[0] not in ("none",)},
                   key=lambda x: -sum(v.get("2021+", [0, 0])[1] for (p, _), v in b.items() if p == x))
    print(f'{"":12}' + "".join(f"{x:>16}" for x in ("Full", "Limited", "DNP")))
    for part in parts[:10]:
        print(f"{part:12}" + "".join(f'{fmt_cell(b.get((part, pr), {}).get("2021+")):>16}'
                                     for pr in ("Full", "Limited", "DNP")))
    print(f"\n* = thin sample (n < {MIN_N}); never used for pricing.")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("table")
    lk = sub.add_parser("lookup")
    lk.add_argument("status")
    lk.add_argument("practice")
    lk.add_argument("group")
    lk.add_argument("body", nargs="?")
    a = ap.parse_args(argv)
    rows = load_rows()
    if a.cmd == "table":
        print_table(rows)
    else:
        p, why = Model(rows).p_plays(a.status, a.practice, a.group.upper(), a.body)
        print(why)
    return 0


if __name__ == "__main__":
    sys.exit(main())
