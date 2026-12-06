"""Context for a lineup slot on the preview pages: how long a player has been out, and his role coming into the season.

  - IR date: ESPN transaction log ("Placed WR Malik Washington on injured reserve"), cached daily in
    data/injury_feed/transactions_<season>.json (gitignored)
  - games missed / last played: KB snap_counts (any offense, defense or special-teams snap = played)
  - Week 1 role: Week 1 snap share at his unit (starter >= 50%, rotation 10-49%, reserve < 10%, special
    teams only, didn't play, or not with the team yet), plus Ourlads' rookie / FA-trade tags

Read-only. Used by preview_page.lineup().
"""

import json
import os
import re
import sqlite3
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
KB = os.path.join(HERE, "data", "nfl_kb", "nfl.sqlite")
SNAP_ALIAS = {"WSH": "WAS"}          # our abbr -> PFR snap-count abbr
TX_URL = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/transactions?limit=1000&page={p}&season={s}"


def _norm(n):
    return re.sub(r"[^a-z]", "", (n or "").lower().replace(" jr", "").replace(" sr", "").replace(" iii", "").replace(" ii", ""))


def transactions(season):
    path = os.path.join(HERE, "data", "injury_feed", f"transactions_{season}.json")
    if os.path.exists(path) and time.time() - os.path.getmtime(path) < 12 * 3600:
        return json.load(open(path))
    out, p, pages = [], 1, 1
    while p <= pages and p <= 10:
        req = urllib.request.Request(TX_URL.format(p=p, s=season), headers={"User-Agent": "Mozilla/5.0"})
        try:
            d = json.load(urllib.request.urlopen(req, timeout=30))
        except Exception:  # noqa: BLE001 — keep the stale cache if ESPN is down
            return json.load(open(path)) if os.path.exists(path) else []
        pages = d.get("pageCount", 1)
        out += [dict(date=t["date"][:10], team=t["team"]["abbreviation"], desc=t["description"])
                for t in d.get("transactions", [])]
        p += 1
    os.makedirs(os.path.dirname(path), exist_ok=True)
    json.dump(out, open(path, "w"))
    return out


def ir_date(name, team, season, tx=None):
    """Most recent 'placed ... on injured reserve' (or PUP/NFI) move naming this player, as YYYY-MM-DD."""
    tx = transactions(season) if tx is None else tx
    last = name.split()[-1] if name else ""
    key = _norm(name)
    for t in sorted(tx, key=lambda t: t["date"], reverse=True):
        d = t["desc"]
        if t["team"] != team or last not in d:
            continue
        for m in re.finditer(r"placed (.*?) on (?:the )?(?:injured reserve|reserve/physically unable|reserve/non-football|"
                             r"physically unable|non-football)", d, re.I):
            if key in _norm(m.group(1)):
                return t["date"]
    return None


def _loose(n):
    parts = re.sub(r"\b(jr|sr|ii|iii|iv)\b\.?", "", (n or "").lower()).split()
    return (re.sub(r"[^a-z]", "", parts[-1]) + "_" + parts[0][:1]) if parts else ""


def _con():
    return sqlite3.connect(f"file:{KB}?mode=ro", uri=True)


class Season:
    """Snap history for one team-season, loaded once per page."""

    def __init__(self, team, season, through):
        self.team, self.season, self.through = SNAP_ALIAS.get(team, team), season, through
        con = _con()
        self.rows = con.execute(
            "SELECT week, player, position, offense_pct, defense_pct, st_pct FROM snap_counts "
            "WHERE season=? AND team=? AND week<=? AND game_type='REG'", (season, self.team, through)).fetchall()
        kb_team = SNAP_ALIAS.get(team, team)   # games table uses LAR; only pbp uses LA
        self.weeks = [w for (w,) in con.execute(
            "SELECT week FROM games WHERE season=? AND game_type='REG' AND result IS NOT NULL AND week<=? "
            "AND (home_team=? OR away_team=?) ORDER BY week", (season, through, kb_team, kb_team))]
        self.roster1, self.roster1_loose = {}, {}
        if self.weeks:
            for name, st in con.execute("SELECT full_name, status FROM rosters WHERE season=? AND week=? AND team=?",
                                        (season, self.weeks[0], self.team)):
                self.roster1[_norm(name)] = st
                self.roster1_loose[_loose(name)] = st
        con.close()
        self.by = {}
        for w, p, pos, o, d, s in self.rows:
            self.by.setdefault(_norm(p), {})[w] = (pos, o or 0, d or 0, s or 0)
        # loose index for "Pat"/"Patrick", "Cam"/"Cameron": last name + first initial, used only when unique
        self.loose = {}
        for w, p, *_ in self.rows:
            self.loose.setdefault(_loose(p), set()).add(_norm(p))

    def key(self, name):
        k = _norm(name)
        if k in self.by:
            return k
        c = self.loose.get(_loose(name), set())
        return next(iter(c)) if len(c) == 1 else k

    def last_played(self, name):
        wk = [w for w, (_, o, d, s) in self.by.get(self.key(name), {}).items() if o + d + s > 0]
        return max(wk) if wk else None

    def missed(self, name):
        """(games missed in a row up to now, last week played)."""
        lp = self.last_played(name)
        return (len([w for w in self.weeks if lp is None or w > lp]), lp)

    def last_game_share(self, name):
        if not self.weeks:
            return None
        r = self.by.get(self.key(name), {}).get(self.weeks[-1])
        return None if not r else max(r[1], r[2])

    def week1(self, name, unit):
        """Role in the team's first game: (label, snap share)."""
        if not self.weeks:
            return None, None
        w1 = self.weeks[0]
        r = self.by.get(self.key(name), {}).get(w1)
        st = self.roster1.get(_norm(name)) or self.roster1_loose.get(_loose(name))
        if r is None:
            if st is None:
                return "not on the team", None
            return {"ACT": "backup, didn't play", "DEV": "practice squad", "RES": "on IR", "INA": "inactive",
                    "PUP": "on PUP list"}.get(st, "didn't play"), None
        share = r[1] if unit == "off" else r[2]
        if share >= 0.5:
            return "starter", share
        if share >= 0.10:
            return "rotation", share
        if share > 0:
            return "reserve", share
        return ("special teams only" if r[3] > 0 else "backup, didn't play"), share

    def starter_since(self, name, unit):
        """For a current starter (>=50% at his unit) who was NOT a Week 1 starter: the week his current run
        began, and whose snaps he took. Games he sat out don't break the run; a game under 50% does.
        Returns dict(week, prev, how) or None. how = 'out' (prev played 0 that week) or 'took over'."""
        if not self.weeks or self.week1(name, unit)[0] == "starter":
            return None
        mine = self.by.get(self.key(name), {})
        idx = 1 if unit == "off" else 2
        start = None
        for w in reversed(self.weeks):
            r = mine.get(w)
            if r is None or (r[1] + r[2] + r[3]) == 0:
                continue
            if r[idx] >= 0.5:
                start = w
            else:
                break
        if start is None:
            return None
        out = dict(week=start, prev=None, how="")
        before = [w for w in self.weeks if w < start]
        if not before:
            return out
        pw, pos, me = before[-1], mine[start][0], self.key(name)
        # the displaced player: same position, a starter the week before, under 50% (or absent) once this run began
        best = None
        for k, wk in self.by.items():
            r0 = wk.get(pw)
            if k == me or not r0 or r0[0] != pos or r0[idx] < 0.5:
                continue
            r1 = wk.get(start)
            now = 0 if not r1 else r1[idx]
            if now < 0.5 and (best is None or r0[idx] > best[1]):
                best = (k, r0[idx], now)
        if best:
            raw = next((p for w, p, *_ in self.rows if _norm(p) == best[0]), best[0])
            out.update(prev=raw, how="out" if best[2] == 0 else "took over")
        return out
