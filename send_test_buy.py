import json
import time

filepath = "/root/.wine/drive_c/Program Files/MetaTrader 5/MQL5/Files/bridge_signal_XAUUSD.json"
sig = {
    "symbol": "XAUUSD",
    "direction": "BUY",
    "confidence": 85,
    "lot_size": 0.10,
    "timestamp": int(time.time()),
    "scalp_mode": 1
}
with open(filepath, "w") as f:
    f.write(json.dumps(sig))

print("✅ Test BUY signal (0.10 lot) written to MT5 EA successfully!")
