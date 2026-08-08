import json
import urllib.request
import time
import os

API_KEY = 'TIGRE-PRO-2026-X9K7M'
MT5_FILES = '/root/.wine/drive_c/Program Files/MetaTrader 5/MQL5/Files'
PRICE_URL = 'http://localhost:8000/api/price/XAUUSD'

def test_native_ea():
    print("==================================================")
    print("=== TEST NATIVE EA BRIDGE EXECUTION (NO APP/METAAPI) ===")
    
    # 1. Get live price
    req = urllib.request.Request(PRICE_URL, headers={'X-API-Key': API_KEY})
    res = urllib.request.urlopen(req, timeout=10)
    current_price = float(json.loads(res.read().decode()).get('price', 4021.0))
    
    # 2. Write bridge_signal_XAUUSD.json directly to MT5 Files folder (pure EA read)
    signal_data = {
        "status_code": 200,
        "symbol": "XAUUSD",
        "direction": "SELL",
        "confidence": 85,
        "entry_price": current_price,
        "tp1": round(current_price - 5.0, 2),
        "stop_loss": round(current_price + 3.0, 2),
        "timestamp": int(time.time()),
        "timeframe": "15m",
        "source": "auto_bridge",
        "signal_blocked": False
    }
    
    sig_path = os.path.join(MT5_FILES, 'bridge_signal_XAUUSD.json')
    tmp_path = sig_path + '.tmp'
    with open(tmp_path, 'w') as f:
        json.dump(signal_data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, sig_path)
    
    print(f"[BRIDGE WRITE] Written bridge_signal_XAUUSD.json (SELL 85% @ {current_price})")
    print("[MONITORING] Waiting for EA OnTick() to read and execute via OrderSend...")
    
    start = time.time()
    while time.time() - start < 10:
        time.sleep(1)
        pos_file = os.path.join(MT5_FILES, 'mt5_positions.json')
        if os.path.exists(pos_file):
            try:
                data = json.load(open(pos_file))
                positions = data.get('positions', [])
                if positions:
                    p = positions[0]
                    ticket = p.get('ticket')
                    magic = p.get('magic')
                    comment = p.get('comment', '')
                    print(f"-> Active Trade Ticket #{ticket} | Magic: {magic} | Comment: '{comment}' | Execution: NATIVE EA!")
                    break
            except Exception:
                pass
                
    print("==================================================")

if __name__ == '__main__':
    test_native_ea()
