#!/bin/sh
# Tuesday-morning refresh (launchd: com.mccabe.powerratings.tuesday). Lane 2 / testing.
# 1) Ourlads depth charts + ESPN roster snapshots  2) KB games + play-by-play (full range:
#    kb_build REPLACES each source's table, so never pass a partial season range).
cd "$HOME/Documents/Postgame_Outlet-hub" || exit 1
echo "=== $(date -u +%Y-%m-%dT%H:%MZ) weekly Tuesday refresh ==="
/usr/bin/python3 weekly_refresh.py
/usr/bin/python3 kb_build.py --seasons 1999-2026 --sources games,pbp
echo "=== done $(date -u +%Y-%m-%dT%H:%MZ) ==="
