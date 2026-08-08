#!/bin/bash
# Extract MT5 from installer without running it
export DISPLAY=:99
export WINEPREFIX=/root/.wine
MT5_DIR="/root/.wine/drive_c/Program Files/MetaTrader 5"

echo "=== MT5 Manual Extract ==="

# Try extracting with 7z
echo "Method 1: 7z extract..."
mkdir -p /tmp/mt5extract
cd /tmp/mt5extract
7z x -y /root/mt5setup.exe 2>/dev/null
ls -la /tmp/mt5extract/

# Check if terminal64.exe was extracted
FOUND=$(find /tmp/mt5extract -name "terminal64.exe" 2>/dev/null | head -1)
if [ -n "$FOUND" ]; then
    echo "✅ Found terminal64.exe in extracted files!"
    mkdir -p "$MT5_DIR"
    cp -r /tmp/mt5extract/* "$MT5_DIR/"
    echo "✅ Copied to $MT5_DIR"
else
    echo "Not in root, checking nested archives..."
    # Look for any cab or zip or exe inside
    find /tmp/mt5extract -name "*.cab" -o -name "*.7z" -o -name "*.msi" 2>/dev/null
    
    # Try extracting any nested archives
    for f in $(find /tmp/mt5extract -name "*.cab" -o -name "*.7z" 2>/dev/null); do
        echo "Extracting nested: $f"
        7z x -y "$f" -o/tmp/mt5nested 2>/dev/null
    done
    
    FOUND2=$(find /tmp/mt5nested /tmp/mt5extract -name "terminal64.exe" 2>/dev/null | head -1)
    if [ -n "$FOUND2" ]; then
        echo "✅ Found in nested archive!"
        DIR=$(dirname "$FOUND2")
        mkdir -p "$MT5_DIR"
        cp -r "$DIR"/* "$MT5_DIR/" 2>/dev/null
    else
        echo "Method 1 failed. Trying Method 2..."
        
        # Method 2: Use wine with ptrace disabled
        echo "Disabling ptrace..."
        echo 0 > /proc/sys/kernel/yama/ptrace_scope 2>/dev/null
        
        # Method 3: Use cabextract
        apt install -y cabextract 2>/dev/null
        cabextract -d /tmp/mt5cab /root/mt5setup.exe 2>/dev/null
        find /tmp/mt5cab -name "terminal64.exe" 2>/dev/null
    fi
fi

# Final check
echo ""
echo "=== Final Check ==="
if [ -f "$MT5_DIR/terminal64.exe" ]; then
    echo "✅ MT5 is installed at: $MT5_DIR"
    mkdir -p "$MT5_DIR/MQL5/Experts" "$MT5_DIR/MQL5/Files"
    cp /root/TigreTrade_EA.mq5 "$MT5_DIR/MQL5/Experts/"
    echo "✅ EA copied!"
    ls -la "$MT5_DIR/terminal64.exe"
    ls -la "$MT5_DIR/MQL5/Experts/"
else
    echo "Trying ptrace method as last resort..."
    echo 0 > /proc/sys/kernel/yama/ptrace_scope 2>/dev/null
    wineserver -k 2>/dev/null
    sleep 2
    WINEDEBUG=-all WINEDLLOVERRIDES="winedbg.exe=d" wine /root/mt5setup.exe /auto 2>/dev/null &
    echo "Installer launched with ptrace disabled. Wait 3 min and check VNC."
fi

# Cleanup
rm -rf /tmp/mt5extract /tmp/mt5nested /tmp/mt5cab
