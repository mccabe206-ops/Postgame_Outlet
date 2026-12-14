#!/bin/sh
# Daily board refresh (launchd: com.mccabe.powerratings.daily). Lane 2 / testing. Read-only on ratings.
# 1) injury feed (+ final-report refresh of stored injury rows)  2) NWS weather  3) grade finished suggestions  4) edge check snapshot
# 5) rebuild every unplayed game page + the week board (output/previews/<yr>_wk<W>/site/)
# 6) publishing: headless Claude has no Artifact tool, so Sean says "publish the board" in Remote Control
cd "$HOME/Documents/Postgame_Outlet-hub" || exit 1
PY=/usr/bin/python3
echo "=== $(date -u +%Y-%m-%dT%H:%MZ) daily board ==="
set -- $($PY -c "import picks; w,y=picks.current_week_year(); print(w, y)")
WK=$1; YR=$2
echo "week $WK $YR"
$PY injury_feed.py pull --week "$WK" --year "$YR" 2>&1 | tail -1
# stored injury-layer rows follow each team's FINAL report (cleared -> 0, ruled out -> 1);
# "Sean call"/"LOCK" rows are kept unless the official status is Out/Doubtful
$PY pricing.py week "$WK" --year "$YR" --refresh-final 2>&1 | grep -E "FINAL-REPORT|final-report refresh"
$PY weather.py "$WK" "$YR" > /dev/null 2>&1 && echo "weather ok"
$PY suggestions.py grade 2>&1 | tail -2
mkdir -p "data/edge_check/${YR}_wk${WK}"
$PY edge_check.py --week "$WK" --season "$YR" --json > "data/edge_check/${YR}_wk${WK}/$(date -u +%Y%m%dT%H%MZ).json" \
  && $PY edge_check.py --week "$WK" --season "$YR"
$PY preview_page.py --all --week "$WK" --season "$YR" 2>/dev/null
# Publishing needs an interactive Claude session (headless -p has no Artifact tool): from the phone say "publish the board".
echo "=== done $(date -u +%Y-%m-%dT%H:%MZ) ==="
