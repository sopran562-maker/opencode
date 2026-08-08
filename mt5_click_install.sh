#!/bin/bash
export DISPLAY=:99
export WINEPREFIX=/root/.wine

# Kill old processes
wineserver -k 2>/dev/null
pkill -f mt5setup 2>/dev/null
sleep 2

echo "Starting auto-clicker (pressing Enter every second for 60s)..."
# Auto-click Enter every second to dismiss any popups
(
  i=0
  while [ $i -lt 60 ]; do
    xdotool key Return 2>/dev/null
    sleep 1
    i=$((i+1))
  done
) &
CLICKER_PID=$!

echo "Launching MT5 installer..."
WINEDEBUG=-all wine /root/mt5setup.exe 2>/dev/null &
INSTALLER_PID=$!

echo "Waiting 2 minutes for install..."
sleep 120

# Kill clicker
kill $CLICKER_PID 2>/dev/null

# Check
FOUND=$(find /root/.wine/drive_c -name "terminal64.exe" -type f 2>/dev/null | head -1)
if [ -n "$FOUND" ]; then
    echo "✅ MT5 INSTALLED: $FOUND"
else
    echo "❌ MT5 not found. Trying longer wait..."
    sleep 60
    FOUND=$(find /root/.wine/drive_c -name "terminal64.exe" -type f 2>/dev/null | head -1)
    if [ -n "$FOUND" ]; then
        echo "✅ MT5 INSTALLED: $FOUND"
    else
        echo "❌ MT5 installation failed."
        echo "Please install manually via VNC."
    fi
fi
