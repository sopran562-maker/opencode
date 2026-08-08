#!/bin/bash
# Base directory for the wine installation and EA source file
BASE_DIR=${1:-$HOME}
WINE_DIR="$BASE_DIR/.wine/drive_c"
EA_SOURCE_FILE="$BASE_DIR/TigreTrade_EA.mq5"

echo "🔎 Searching for all MQL5/Experts folders in $WINE_DIR..."

if [ ! -f "$EA_SOURCE_FILE" ]; then
    echo "❌ Error: EA source file not found at $EA_SOURCE_FILE"
    exit 1
fi

find "$WINE_DIR" -type d -name "Experts" | while read folder; do
    if [[ "$folder" == *"/MQL5/Experts"* ]]; then
        echo "📂 Found: $folder"
        echo "   🚀 Copying EA..."
        cp -f "$EA_SOURCE_FILE" "$folder/TigreTrade_EA.mq5"
        
        # Also try to compile it there
        echo "   ⚙️ Compiling..."
        wine "$WINE_DIR/Program Files/MetaTrader 5/metaeditor64.exe" /compile:"$folder/TigreTrade_EA.mq5" /log:"$folder/compile.log"
    fi
done

echo "✅ Done! Please Refresh experts in MT5."
