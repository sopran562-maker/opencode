#!/bin/bash
# MT5 Installation Script — Bypass debugger detection
export DISPLAY=:99
export WINEPREFIX=/root/.wine

echo "🐯 MT5 Installation Script"
echo "=========================="

# Kill any existing wine processes
wineserver -k 2>/dev/null
sleep 2

# Disable debugger in registry
wine reg add 'HKEY_LOCAL_MACHINE\Software\Microsoft\Windows NT\CurrentVersion\AeDebug' /v Debugger /t REG_SZ /d 'false' /f 2>/dev/null
echo "✅ Registry patched"

# Method: Run installer with winedbg auto-kill loop
echo "🔄 Launching installer with debugger killer..."

# Background loop that kills winedbg every 0.5s
(while true; do pkill -9 -f winedbg 2>/dev/null; sleep 0.5; done) &
KILLER_PID=$!

# Launch installer
WINEDEBUG=-all wine /root/mt5setup.exe /auto 2>/dev/null &
INSTALLER_PID=$!

echo "   Installer PID: $INSTALLER_PID"
echo "   Killer PID: $KILLER_PID"
echo "   Waiting up to 3 minutes..."

# Wait and check every 10 seconds
for i in $(seq 1 18); do
    sleep 10
    echo "   Check $i/18 (${i}0 seconds)..."
    
    if [ -f "/root/.wine/drive_c/Program Files/MetaTrader 5/terminal64.exe" ]; then
        echo "✅ MT5 INSTALLED SUCCESSFULLY!"
        kill $KILLER_PID 2>/dev/null
        exit 0
    fi
    
    # Also check other possible locations
    FOUND=$(find /root/.wine/drive_c -name "terminal64.exe" -type f 2>/dev/null | head -1)
    if [ -n "$FOUND" ]; then
        echo "✅ MT5 found at: $FOUND"
        kill $KILLER_PID 2>/dev/null
        exit 0
    fi
done

# Cleanup
kill $KILLER_PID 2>/dev/null
kill $INSTALLER_PID 2>/dev/null

echo ""
echo "⚠️ MT5 not found after 3 minutes."
echo "Checking all exe files..."
find /root/.wine/drive_c -name "*.exe" -path "*Meta*" 2>/dev/null
find /root/.wine/drive_c -name "*.exe" -path "*meta*" 2>/dev/null
echo ""
echo "You may need to install MT5 manually via VNC:"
echo "  1. Connect VNC to 194.163.134.141:5900"
echo "  2. Open terminal in VNC desktop"
echo "  3. Run: DISPLAY=:99 wine /root/mt5setup.exe"
echo "  4. Click OK on debugger warning, then install normally"
