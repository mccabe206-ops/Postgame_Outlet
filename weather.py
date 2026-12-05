"""Game-day weather from the National Weather Service (api.weather.gov, free, no key).

Lane-2 WIP (testing). For every outdoor or retractable-roof game in a week, pulls the
NWS hourly forecast for the stadium and reports the kickoff-to-+3h window:
temperature, chance of rain/snow, sustained wind and gusts, plus flags where
weather historically matters (wind >= 15 mph, gusts >= 25, precip >= 50%, temp <= 32).

Domes are listed as "dome, no weather". Retractable roofs show the forecast with a
note, since the team decides on the roof. NWS covers US stadiums only (international
games are skipped). The NWS forecast only reaches ~7 days out.

Fantasy4Casts (x.com/Fantasy4Casts) and AccuWeather are read by Claude through the
browser during a preview; this script is the automated NWS baseline they're compared to.

CLI:
    python3 weather.py [week] [year]          # table for the week's remaining games
    python3 weather.py [week] [year] --json   # machine-readable
Snapshots: data/weather/<year>_wk<W>/<UTC stamp>.json (gitignored).
"""

import csv
import json
import os
import re
import sqlite3
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
KB = os.path.join(DATA, "nfl_kb", "nfl.sqlite")
UA = {"User-Agent": "PowerRatingsWeather/1.0", "Accept": "application/geo+json"}
ET = ZoneInfo("America/New_York")

WIND_FLAG, GUST_FLAG, PRECIP_FLAG, COLD_FLAG = 15, 25, 50, 32


def _get(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def load_stadiums():
    with open(os.path.join(DATA, "stadiums.csv"), newline="", encoding="utf-8") as f:
        return {r["stadium_id"]: r for r in csv.DictReader(f)}


def week_games(week, year):
    con = sqlite3.connect(f"file:{KB}?mode=ro", uri=True)
    rows = con.execute(
        "SELECT game_id, away_team, home_team, gameday, gametime, stadium_id, stadium, roof "
        "FROM games WHERE season=? AND week=? AND game_type='REG' ORDER BY gameday, gametime",
        (year, week)).fetchall()
    con.close()
    games = []
    for gid, away, home, day, tm, sid, stadium, roof in rows:
        ko = datetime.strptime(f"{day} {tm or '13:00'}", "%Y-%m-%d %H:%M").replace(tzinfo=ET)
        games.append(dict(game_id=gid, away=away, home=home, stadium_id=sid, stadium=stadium,
                          roof=roof, kickoff_utc=ko.astimezone(timezone.utc)))
    return games


def _mph(text):
    nums = [int(n) for n in re.findall(r"\d+", text or "")]
    return max(nums) if nums else None


def _parse_interval(valid):
    start, _, dur = valid.partition("/")
    t0 = datetime.fromisoformat(start)
    m = re.match(r"P(?:(\d+)D)?T?(?:(\d+)H)?", dur)
    hours = (int(m[1] or 0) * 24 + int(m[2] or 0)) if m else 1
    return t0, t0 + timedelta(hours=hours or 1)


def forecast(lat, lon, kickoff, hours=3):
    pt = _get(f"https://api.weather.gov/points/{lat},{lon}")["properties"]
    end = kickoff + timedelta(hours=hours)
    periods = [p for p in _get(pt["forecastHourly"])["properties"]["periods"]
               if kickoff - timedelta(minutes=59) <= datetime.fromisoformat(p["startTime"]) < end]
    if not periods:
        return None
    gusts = []
    try:
        grid = _get(pt["forecastGridData"])["properties"]
        for v in grid.get("windGust", {}).get("values", []):
            a, b = _parse_interval(v["validTime"])
            if a < end and b > kickoff and v["value"] is not None:
                gusts.append(v["value"] * 0.621371)  # km/h -> mph
    except Exception:
        pass
    temps = [p["temperature"] for p in periods]
    precip = [(p.get("probabilityOfPrecipitation") or {}).get("value") or 0 for p in periods]
    winds = [_mph(p["windSpeed"]) or 0 for p in periods]
    return dict(
        temp_f=round(sum(temps) / len(temps)), temp_min=min(temps),
        precip_pct=max(precip), wind_mph=max(winds),
        gust_mph=round(max(gusts)) if gusts else None,
        wind_dir=periods[0].get("windDirection"),
        sky=periods[0].get("shortForecast"),
    )


def flags(w):
    out = []
    if w["wind_mph"] >= WIND_FLAG:
        out.append(f"WIND {w['wind_mph']} mph")
    if (w["gust_mph"] or 0) >= GUST_FLAG:
        out.append(f"GUSTS {w['gust_mph']} mph")
    if w["precip_pct"] >= PRECIP_FLAG:
        kind = "SNOW" if "snow" in (w["sky"] or "").lower() else "RAIN"
        out.append(f"{kind} {w['precip_pct']}%")
    if w["temp_min"] <= COLD_FLAG:
        out.append(f"COLD {w['temp_min']}F")
    return out


def run(week, year, include_played=False):
    st = load_stadiums()
    now = datetime.now(timezone.utc)
    results = []
    for g in week_games(week, year):
        if g["kickoff_utc"] < now and not include_played:
            continue
        s = st.get(g["stadium_id"])
        g = dict(g, kickoff_utc=g["kickoff_utc"].strftime("%Y-%m-%dT%H:%MZ"))
        if s is None:
            g.update(status="skipped", note="no US stadium coordinates (international?)")
        elif s["roof_type"] == "dome":
            g.update(status="dome", note="dome, no weather")
        else:
            try:
                w = forecast(s["lat"], s["lon"], datetime.fromisoformat(g["kickoff_utc"].replace("Z", "+00:00")))
            except Exception as e:  # NWS hiccups are common; report, don't crash
                w, g["note"] = None, f"NWS error: {e}"
            if w is None:
                g.setdefault("note", "outside NWS forecast window (about 7 days)")
                g["status"] = "unavailable"
            else:
                fl = flags(w)
                if s["roof_type"] == "retractable":
                    # teams close the roof for bad weather, so outside conditions don't reach the field
                    note = ("retractable roof, expected closed for this weather (" + ", ".join(fl) + " outside)"
                            if fl else "retractable roof; team decides, conditions mild either way")
                    fl = []
                else:
                    note = ""
                g.update(status="forecast", weather=w, flags=fl, note=note)
        results.append(g)
    snap_dir = os.path.join(DATA, "weather", f"{year}_wk{week}")
    os.makedirs(snap_dir, exist_ok=True)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    with open(os.path.join(snap_dir, f"{stamp}.json"), "w", encoding="utf-8") as f:
        json.dump(dict(year=year, week=week, pulled_at=stamp, source="api.weather.gov", games=results), f, indent=1)
    return results


def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    if not args:
        import picks
        week, year = picks.current_week_year()
    else:
        week = int(args[0])
        year = int(args[1]) if len(args) > 1 else datetime.now().year
    res = run(week, year)
    if "--json" in argv:
        print(json.dumps(res, indent=1))
        return
    print(f"NWS weather, {year} Week {week} (kickoff to +3h)\n")
    for g in res:
        head = f"{g['away']} @ {g['home']}  {g['kickoff_utc']}  {g['stadium']}"
        if g["status"] != "forecast":
            print(f"{head}\n   {g['note']}\n")
            continue
        w = g["weather"]
        gust = f", gusts {w['gust_mph']}" if w["gust_mph"] else ""
        line = (f"   {w['temp_f']}F, {w['precip_pct']}% precip, wind {w['wind_mph']} mph {w['wind_dir'] or ''}{gust}"
                f" — {w['sky']}")
        fl = ("   ⚠ " + " · ".join(g["flags"])) if g["flags"] else ""
        note = f"   ({g['note']})" if g["note"] else ""
        print("\n".join(x for x in (head, line, fl, note) if x) + "\n")


if __name__ == "__main__":
    main(sys.argv[1:])
