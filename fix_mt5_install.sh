#!/bin/bash
export DISPLAY=:99
export WINEPREFIX=/root/.wine

echo "=== Fixing MT5 Debugger Issue ==="

# Kill everything
wineserver -k 2>/dev/null
pkill -f mt5setup 2>/dev/null
pkill -f mt5_click 2>/dev/null
pkill -f install_mt5 2>/dev/null
sleep 3

# Method: Override winedbg DLL so MT5 can't detect it
# Find and rename winedbg
WINEDBG_PATH=$(find /opt/wine-stable /usr/lib/wine /usr/lib64/wine -name "winedbg.exe.so" 2>/dev/null | head -1)
WINEDBG_BIN=$(command -v winedbg 2>/dev/null)

echo "winedbg path: $WINEDBG_PATH"
echo "winedbg bin: $WINEDBG_BIN"

# Backup and replace winedbg with dummy
if [ -n "$WINEDBG_BIN" ]; then
    cp "$WINEDBG_BIN" "${WINEDBG_BIN}.bak" 2>/dev/null
    echo '#!/bin/sh' > "$WINEDBG_BIN"
    echo 'exit 0' >> "$WINEDBG_BIN"
    chmod +x "$WINEDBG_BIN"
    echo "✅ winedbg replaced with dummy"
fi

# Also set Wine DLL override to disable winedbg
export WINEDLLOVERRIDES="winedbg.exe=d"

echo "Launching MT5 installer..."
wine /root/mt5setup.exe /auto 2>/dev/null &
INSTALLER_PID=$!
echo "PID: $INSTALLER_PID"

# Wait and check
echo "Waiting 3 minutes..."
for i in $(seq 1 18); do
    sleep 10
    FOUND=$(find /root/.wine/drive_c -name "terminal64.exe" -type f 2>/dev/null | head -1)
    if [ -n "$FOUND" ]; then
        echo "✅ MT5 INSTALLED! Found: $FOUND"
        # Restore winedbg
        if [ -f "${WINEDBG_BIN}.bak" ]; then
            mv "${WINEDBG_BIN}.bak" "$WINEDBG_BIN"
        fi
        # Copy EA
        MT5DIR=$(dirname "$FOUND")
        mkdir -p "$MT5DIR/MQL5/Experts" "$MT5DIR/MQL5/Files"
        cp /root/TigreTrade_EA.mq5 "$MT5DIR/MQL5/Experts/"
        echo "✅ EA copied to $MT5DIR/MQL5/Experts/"
        exit 0
    fi
    echo "  Check $i/18..."
done

# Restore winedbg
if [ -f "${WINEDBG_BIN}.bak" ]; then
    mv "${WINEDBG_BIN}.bak" "$WINEDBG_BIN"
fi

echo "❌ MT5 not installed after 3 minutes"
echo "Checking processes..."
ps aux | grep -i wine | grep -v grep
