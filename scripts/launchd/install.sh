#!/bin/sh
# Turns on the daily board refresh (7:00am, 3:30pm, Sunday 8:45am) and the hourly closing-line tracker.
# Run once:  sh ~/Documents/Postgame_Outlet-hub/scripts/launchd/install.sh
# Turn off:  sh ~/Documents/Postgame_Outlet-hub/scripts/launchd/install.sh off
D="$(cd "$(dirname "$0")" && pwd)"; L="$HOME/Library/LaunchAgents"
for j in daily clv; do
  launchctl bootout "gui/$(id -u)/com.mccabe.powerratings.$j" 2>/dev/null
  if [ "$1" = "off" ]; then rm -f "$L/com.mccabe.powerratings.$j.plist"; echo "off: $j"; continue; fi
  cp "$D/com.mccabe.powerratings.$j.plist" "$L/" && launchctl bootstrap "gui/$(id -u)" "$L/com.mccabe.powerratings.$j.plist" && echo "on: $j"
done
launchctl list | grep mccabe
