"""Unified injury feed — every source, every position, one record per player.

Sources (each pulled independently; one failing never sinks the others):
  - nfl.com weekly injury report  PRIMARY: all positions, practice status, game status
  - ESPN league injuries API      status, body part, return date, dated news comment
  - Sleeper player feed           fastest skill-position updates (cache, sleeper.py)
  - Ourlads depth charts          who STARTS (the only source with OL/defense depth)

Depth string comes from Ourlads first, then Sleeper. Disagreements between sources
(status or depth) are flagged, never auto-resolved — Sean's judgment decides.

Every pull is snapshotted to data/injury_feed/<year>_wk<W>/<UTC ts>.json
(gitignored), so Wed/Thu/Fri practice history builds up even though nfl.com only
shows the latest report.

Read-only with respect to ratings: never edits ratings.csv or priced_injuries.csv.

CLI:
    python3 injury_feed.py pull [--week N] [--year Y]   # fetch all sources + snapshot
    python3 injury_feed.py show [TEAM] [--all]           # latest snapshot, starters first
    python3 injury_feed.py diff                          # latest vs previous snapshot
"""

import argparse
import glob
import html as _html
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
FEED_DIR = os.path.join(HERE, "data", "injury_feed")
NFL_URL = "https://www.nfl.com/injuries/league/{year}/reg{week}"
ESPN_URL = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/injuries"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# nfl.com uses "LA" for the Rams and "WAS" for Washington; normalize to ESPN abbrs.
NFL_TO_ESPN = {"LA": "LAR", "WAS": "WSH", "JAC": "JAX", "ARZ": "ARI", "AZ": "ARI"}

# Ourlads starting positions (base personnel). A player at string 1 of any of these
# is a starter; the sub-package rows (WR/OT/ED/LB/CB/S lower on the page) are ignored.
OURLADS_STARTING = {
    "QB", "RB", "LWR", "RWR", "SWR", "TE", "LT", "LG", "C", "RG", "RT",
    "DE", "NT", "DT", "LDE", "RDE", "LDT", "RDT", "LOLB", "ROLB", "WLB", "MLB", "SLB",
    "LILB", "RILB", "LCB", "RCB", "NB", "SS", "FS",
}
OURLADS_RESERVE = {"IR", "PS/IR", "PUP", "NFI", "SUS"}

# How "severe" a status is, across sources (higher = more likely out).
_SEV = {"injured reserve": 5, "ir": 5, "pup": 5, "nfi": 5, "suspended": 4, "sus": 4,
        "out": 4, "doubtful": 3, "questionable": 1, "day-to-day": 1}
OUT_SEV = 3   # doubtful or worse: treat the next man up as an effective starter

_SUFFIXES = (" jr", " sr", " ii", " iii", " iv", " v")


def norm(name):
    s = (name or "").lower().replace(".", "").replace("'", "").replace("’", "").replace("-", " ")
    s = re.sub(r"[^a-z0-9 ]", "", s).strip()
    for suf in _SUFFIXES:
        if s.endswith(suf):
            s = s[: -len(suf)]
    return " ".join(s.split())


def sev(status):
    return _SEV.get((status or "").strip().lower(), 0)


def _now():
    return datetime.now(timezone.utc)


def _get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


# --- nfl.com -----------------------------------------------------------------

def _text(cell):
    return " ".join(_html.unescape(re.sub(r"<[^>]+>", " ", cell)).split())


def parse_nfl(page):
    """{abbr: [ {name, position, injury, practice, game_status} ]} from the nfl.com
    weekly report page. Team names under each table are nicknames ('Packers'); the
    matchup strips above them carry the abbreviation + nickname pairs."""
    nick_to_abbr = {}
    for ab, nick in re.findall(
            r'team-abbreviation">\s*([A-Z]{2,3})\s*</span>\s*<a[^>]*team-fullname[^>]*>\s*([^<]+?)\s*</a>',
            page):
        nick_to_abbr[nick.strip()] = NFL_TO_ESPN.get(ab, ab)
    out = {}
    for nick, table in re.findall(
            r'd3-o-section-sub-title"><span>([^<]+)</span>.*?(<table.*?</table>)', page, re.S):
        abbr = nick_to_abbr.get(nick.strip())
        if not abbr:
            continue
        rows = []
        for tr in re.findall(r"<tr>(.*?)</tr>", table, re.S):
            tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
            if len(tds) < 5:
                continue
            name, pos, inj, prac, game = (_text(t) for t in tds[:5])
            if name:
                rows.append({"name": name, "position": pos, "injury": inj,
                             "practice": prac, "game_status": game})
        out.setdefault(abbr, []).extend(rows)
    return out


def fetch_nfl(year, week):
    return parse_nfl(_get(NFL_URL.format(year=year, week=week)))


# --- ESPN --------------------------------------------------------------------

def parse_espn(payload, abbr_by_name):
    out = {}
    for t in payload.get("injuries", []):
        abbr = abbr_by_name.get(t.get("displayName"))
        if not abbr:
            continue
        for i in t.get("injuries", []):
            a = i.get("athlete") or {}
            pos = a.get("position")
            det = i.get("details") or {}
            out.setdefault(abbr, []).append({
                "name": a.get("displayName"),
                "position": pos.get("abbreviation") if isinstance(pos, dict) else pos,
                "status": i.get("status"),
                "body_part": det.get("type") or det.get("location"),
                "return_date": det.get("returnDate"),
                "comment": i.get("shortComment"),
                "date": i.get("date"),
            })
    return out


def fetch_espn():
    from espn_api import fetch_json
    import team_view as TV
    names = {n: v["abbr"] for n, v in TV.espn_team_index().items()}
    return parse_espn(fetch_json(ESPN_URL), names)


# --- Sleeper -----------------------------------------------------------------

def fetch_sleeper():
    import sleeper
    out = {}
    for p in sleeper.nfl_players(sleeper.get_players()):
        out.setdefault(p["team"], []).append({
            "name": p["name"], "position": p.get("position"), "status": p.get("status"),
            "body_part": p.get("body_part"), "dcp": p.get("dcp"), "order": p.get("order"),
            "notes": p.get("notes"),
        })
    return out


# --- Ourlads -----------------------------------------------------------------

def ourlads_depth(abbr, now_iso):
    import depthchart
    return depthchart.get_depth(abbr, now_iso=now_iso).get("depth", {})


def depth_index(depth):
    """{norm name: (position, string)} at the player's BEST starting-position slot.
    Players only on reserve lists are omitted."""
    idx = {}
    for pos, players in depth.items():
        if pos not in OURLADS_STARTING:
            continue
        for i, pl in enumerate(players):
            k = norm(pl.get("name"))
            if k and (k not in idx or i + 1 < idx[k][1]):
                idx[k] = (pos, i + 1)
    return idx


def depth_lookup(didx, name):
    """Exact normalized match, else nickname-tolerant: same last name + first
    initial ('Jake'/'Jacob' Hummel), else a last name unique on the team's chart
    ('Vega'/'Olaivavega' Ioane). Ambiguous names return None (never guess)."""
    k = norm(name)
    if k in didx:
        return didx[k]
    parts = k.split()
    if len(parts) < 2:
        return None
    last, ini = parts[-1], parts[0][0]
    same_last = [(n, v) for n, v in didx.items() if n.split()[-1] == last]
    same_ini = [v for n, v in same_last if n[0] == ini]
    if len(same_ini) == 1:
        return same_ini[0]
    if len(same_last) == 1:
        first, other = parts[0], same_last[0][0].split()[0]
        if first in other or other in first:      # 'vega' inside 'olaivavega'
            return same_last[0][1]
    return None


# --- merge -------------------------------------------------------------------

def _status_of(rec):
    """Best current status across sources: nfl.com game status, then ESPN, then Sleeper."""
    for src, key in (("nfl", "game_status"), ("espn", "status"), ("sleeper", "status")):
        v = (rec.get(src) or {}).get(key)
        if v and v.lower() != "active":
            return v, src
    return "", None


def merge_team(abbr, nfl, espn, slp, depth):
    """One record per injured/listed player on a team, with depth role + flags."""
    recs = {}

    def rec(name, position):
        k = norm(name)
        r = recs.setdefault(k, {"team": abbr, "name": name, "position": position})
        if not r.get("position") and position:
            r["position"] = position
        return r

    for row in nfl:
        rec(row["name"], row["position"])["nfl"] = {
            k: row[k] for k in ("injury", "practice", "game_status")}
    for row in espn:
        if (row.get("status") or "").lower() == "active" and norm(row["name"]) not in recs:
            continue   # ESPN 'Active' rows are mostly post-game notes on healthy players
        rec(row["name"], row["position"])["espn"] = {
            k: row.get(k) for k in ("status", "body_part", "return_date", "comment", "date")}
    for row in slp:
        if not row.get("status") and norm(row["name"]) not in recs:
            continue
        rec(row["name"], row["position"])["sleeper"] = {
            k: row.get(k) for k in ("status", "body_part", "dcp", "order")}

    didx = depth_index(depth)
    # which starting slots have their string-1 player out (for EFFECTIVE starters)
    out_starter_slots = set()
    for k, r in recs.items():
        st, _ = _status_of(r)
        d = depth_lookup(didx, r["name"])
        if d and d[1] == 1 and sev(st) >= OUT_SEV:
            out_starter_slots.add(d[0])

    for k, r in recs.items():
        st, src = _status_of(r)
        r["status"], r["status_source"] = st, src
        r["severity"] = sev(st)
        r["practice"] = (r.get("nfl") or {}).get("practice", "")
        r["body_part"] = ((r.get("nfl") or {}).get("injury") or (r.get("espn") or {}).get("body_part")
                          or (r.get("sleeper") or {}).get("body_part") or "")
        d = depth_lookup(didx, r["name"])
        s = r.get("sleeper") or {}
        if d:
            r["depth"] = {"pos": d[0], "string": d[1], "source": "ourlads"}
        elif s.get("order") is not None:
            r["depth"] = {"pos": s.get("dcp"), "string": s.get("order"), "source": "sleeper"}
        else:
            r["depth"] = None
        r["role"] = _role(r["depth"], out_starter_slots)
        r["flags"] = _flags(r, d, s)
    return sorted(recs.values(), key=lambda r: (_ROLE_RANK[r["role"]], -r["severity"], r["name"]))


_ROLE_RANK = {"STARTER": 0, "EFFECTIVE": 1, "BACKUP": 2, "UNKNOWN": 3}


def _role(depth, out_starter_slots):
    if not depth or depth.get("string") is None:
        return "UNKNOWN"
    if depth["string"] == 1:
        return "STARTER"
    if depth["string"] == 2 and depth["source"] == "ourlads" and depth["pos"] in out_starter_slots:
        return "EFFECTIVE"
    return "BACKUP"


def _flags(r, d, s):
    flags = []
    statuses = {src: (r.get(src) or {}).get(key) for src, key in
                (("nfl", "game_status"), ("espn", "status"), ("sleeper", "status"))}
    sevs = {src: sev(v) for src, v in statuses.items() if v and v.lower() != "active"}
    if len(set(sevs.values())) > 1:
        flags.append("status differs: " + ", ".join(f"{k} {statuses[k]}" for k in sevs))
    if d and s.get("order") is not None and (s["order"] == 1) != (d[1] == 1):
        flags.append(f"depth differs: Ourlads {d[0]} {d[1]}, Sleeper {s.get('dcp')} {s['order']}")
    if (r.get("practice") or "").startswith("Did Not") and sev(r.get("status")) <= 1:
        flags.append("DNP on the latest practice report")
    return flags


# --- pull / snapshot ---------------------------------------------------------

def week_dir(year, week):
    return os.path.join(FEED_DIR, f"{year}_wk{week}")


def pull(year, week, ourlads_sleep=2.0):
    now = _now()
    now_iso = now.strftime("%Y-%m-%dT%H:%MZ")
    errors, sources = {}, {}
    for name, fn in (("nfl", lambda: fetch_nfl(year, week)), ("espn", fetch_espn),
                     ("sleeper", fetch_sleeper)):
        try:
            sources[name] = fn()
        except Exception as e:  # noqa: BLE001 — one source failing never sinks the rest
            errors[name] = f"{type(e).__name__}: {e}"
            sources[name] = {}
    import depthchart
    teams = sorted(set().union(*[set(v) for v in sources.values()]) or
                   set(depthchart.ESPN_TO_OURLADS) )
    records, depth_errors = [], []
    for abbr in teams:
        try:
            fresh = not _depth_cached_fresh(abbr, now_iso)
            depth = ourlads_depth(abbr, now_iso)
            if fresh and ourlads_sleep:
                time.sleep(ourlads_sleep)   # polite: only when we actually hit Ourlads
        except Exception as e:  # noqa: BLE001
            depth_errors.append(f"{abbr}: {type(e).__name__}")
            depth = {}
        records.extend(merge_team(abbr, sources["nfl"].get(abbr, []), sources["espn"].get(abbr, []),
                                  sources["sleeper"].get(abbr, []), depth))
    if depth_errors:
        errors["ourlads"] = "; ".join(depth_errors)
    snap = {"year": year, "week": week, "pulled_at": now_iso,
            "counts": {k: sum(len(v) for v in sources[k].values()) for k in sources},
            "errors": errors, "records": records}
    os.makedirs(week_dir(year, week), exist_ok=True)
    path = os.path.join(week_dir(year, week), now.strftime("%Y%m%dT%H%M%SZ") + ".json")
    with open(path, "w") as f:
        json.dump(snap, f, indent=1)
    return snap, path


def _depth_cached_fresh(abbr, now_iso):
    import depthchart
    p = depthchart.cache_path(abbr)
    if not os.path.exists(p):
        return False
    try:
        with open(p) as f:
            return depthchart._age_days(json.load(f).get("fetched_at", ""), now_iso) <= depthchart.STALE_DAYS
    except Exception:  # noqa: BLE001
        return False


def snapshots(year, week):
    return sorted(glob.glob(os.path.join(week_dir(year, week), "*.json")))


def load_snapshot(path):
    with open(path) as f:
        return json.load(f)


def latest(year=None, week=None):
    if year is None or week is None:
        dirs = sorted(glob.glob(os.path.join(FEED_DIR, "*_wk*")),
                      key=lambda d: tuple(int(x) for x in re.findall(r"\d+", os.path.basename(d))))
        if not dirs:
            return None
        files = sorted(glob.glob(os.path.join(dirs[-1], "*.json")))
    else:
        files = snapshots(year, week)
    return load_snapshot(files[-1]) if files else None


def diff(prev, cur):
    """Changes between two snapshots for starters / effective starters:
    new listings, status changes, practice changes, cleared players."""
    key = lambda r: (r["team"], norm(r["name"]))  # noqa: E731
    a = {key(r): r for r in prev.get("records", [])}
    b = {key(r): r for r in cur.get("records", [])}
    out = []
    for k, r in b.items():
        if r["role"] not in ("STARTER", "EFFECTIVE"):
            continue
        p = a.get(k)
        if not p:
            if r["status"]:
                out.append({"kind": "new", "rec": r, "was": None})
        elif (p["status"], p["practice"]) != (r["status"], r["practice"]):
            out.append({"kind": "changed", "rec": r,
                        "was": {"status": p["status"], "practice": p["practice"]}})
    for k, p in a.items():
        if k not in b and p["role"] in ("STARTER", "EFFECTIVE") and p["status"]:
            out.append({"kind": "cleared", "rec": p, "was": None})
    return out


# --- display -----------------------------------------------------------------

ORD = {1: "1st", 2: "2nd", 3: "3rd"}


def describe(r):
    d = r.get("depth")
    string = f'{ORD.get(d["string"], str(d["string"]) + "th")} string {d["pos"]}' if d else "depth ?"
    if r["role"] == "EFFECTIVE":
        string += " (starting for an injured starter)"
    bits = [f'{r["team"]} {string} {r.get("position") or ""} {r["name"]}'.replace("  ", " ")]
    if r.get("body_part"):
        bits.append(f'({r["body_part"].lower()})')
    if r.get("status"):
        bits.append(f'— {r["status"]}')
    if r.get("practice"):
        bits.append(f'· {r["practice"].replace(" in Practice", "").replace(" In Practice", "")}')
    return " ".join(bits)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pull")
    p.add_argument("--week", type=int)
    p.add_argument("--year", type=int)
    s = sub.add_parser("show")
    s.add_argument("team", nargs="?")
    s.add_argument("--all", action="store_true", help="include backups / unknown depth")
    sub.add_parser("diff")
    a = ap.parse_args(argv)

    if a.cmd == "pull":
        if a.week is None or a.year is None:
            import picks
            cw, cy = picks.current_week_year()
            a.week, a.year = a.week or cw, a.year or cy
        snap, path = pull(a.year, a.week)
        roles = {}
        for r in snap["records"]:
            roles[r["role"]] = roles.get(r["role"], 0) + 1
        print(f'[{snap["pulled_at"]}] Week {a.week}: {len(snap["records"])} players '
              f'({roles}); source rows {snap["counts"]} -> {path}')
        for k, v in snap["errors"].items():
            print(f"  ! {k}: {v}")
        return 0
    snap = latest()
    if not snap:
        print("no snapshots yet — run: python3 injury_feed.py pull")
        return 1
    if a.cmd == "show":
        for r in snap["records"]:
            if a.team and r["team"] != a.team.upper():
                continue
            if not a.all and r["role"] not in ("STARTER", "EFFECTIVE"):
                continue
            if not r["status"] and (not r["practice"] or r["practice"].startswith("Full")):
                continue   # healthy (or listed for a rest day with a full practice)
            line = describe(r)
            if r["flags"]:
                line += "   ⚑ " + " | ".join(r["flags"])
            print(line)
        return 0
    if a.cmd == "diff":
        files = snapshots(snap["year"], snap["week"])
        if len(files) < 2:
            print("only one snapshot this week")
            return 0
        for c in diff(load_snapshot(files[-2]), snap):
            was = f' (was {c["was"]["status"] or "—"} / {c["was"]["practice"] or "—"})' if c["was"] else ""
            print(f'{c["kind"].upper():8} {describe(c["rec"])}{was}')
        return 0


if __name__ == "__main__":
    sys.exit(main())
