#!/bin/sh
# Tuesday-morning refresh (launchd: com.mccabe.powerratings.tuesday). Lane 2 / testing.
# 1) Ourlads depth charts + ESPN roster snapshots  2) KB games + play-by-play (full range:
#    kb_build REPLACES each source's table, so never pass a partial season range)
# 3) grade last week's suggestions + previews  4) draft the new week's previews
# 5) ratings-vs-PFF disagreement list (latest PFF pull; refresh PFF from the phone: "pull PFF")
# 6) build the new week's board (edge check + every game page)
cd "$HOME/Documents/Postgame_Outlet-hub" || exit 1
PY=/usr/bin/python3
echo "=== $(date -u +%Y-%m-%dT%H:%MZ) weekly Tuesday refresh ==="
$PY weekly_refresh.py
$PY kb_build.py --seasons 1999-2026 --sources games,pbp
$PY kb_build.py --seasons 2013-2026 --sources snap_counts   # snap data starts 2013; REPLACES the table, keep the full range
set -- $($PY -c "import picks; w,y=picks.current_week_year(); print(w, y)")
WK=$1; YR=$2; LAST=$((WK - 1))
$PY suggestions.py grade 2>&1 | tail -2
$PY previews.py grade "$LAST" "$YR" 2>&1 | tail -2
$PY previews.py draft "$WK" "$YR" 2>&1 | tail -2
echo "--- ratings vs PFF (biggest gaps first; review the top 5) ---"
$PY pff_team.py "$YR" 2>&1 | head -12
sh scripts/daily_board.sh
echo "=== done $(date -u +%Y-%m-%dT%H:%MZ) ==="
