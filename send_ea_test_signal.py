import json
import urllib.request
import time
import os

PRICE_URL = 'http://localhost:8000/api/price/XAUUSD'
MT5_FILES = '/root/.wine/drive_c/Program Files/MetaTrader 5/MQL5/Files'
API_KEY = 'TIGRE-PRO-2026-X9K7M'

def send_ea_signal():
    print("==================================================")
    print("=== SENDING AUTOMATED EA TEST SIGNAL FILE ===")
    
    # 1. Fetch live market price
    req = urllib.request.Request(PRICE_URL, headers={'X-API-Key': API_KEY})
    res = urllib.request.urlopen(req, timeout=10)
    current_price = float(json.loads(res.read().decode()).get('price', 4030.0))
    print(f"[LIVE MARKET PRICE] XAUUSD: {current_price}")
    
    # 2. Build bridge_signal_XAUUSD.json with source="auto_bridge" for automated EA execution
    now = int(time.time())
    sig_payload = {
        "status_code": 200,
        "status": "ok",
        "symbol": "XAUUSD",
        "direction": "SELL",
        "confidence": 95,
        "entry_price": current_price,
        "tp1": round(current_price - 5.0, 2),
        "stop_loss": round(current_price + 3.0, 2),
        "timestamp": now,
        "timeframe": "15m",
        "source": "auto_bridge",
        "signal_blocked": False
    }
    
    sig_file = os.path.join(MT5_FILES, 'manual_signal_XAUUSD.json')
    tmp_file = sig_file + '.tmp'
    with open(tmp_file, 'w', encoding='utf-8') as f:
        json.dump(sig_payload, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_file, sig_file)
    print(f"[FILE WRITTEN] manual_signal_XAUUSD.json (source=auto_bridge) placed in MT5/Files (SELL @ {current_price})")
    
    # 3. Watch MT5 positions file for EA execution
    print("[MONITORING] Waiting for EA OnTimer() to pick up signal file and execute...")
    start = time.time()
    executed = False
    while time.time() - start < 12:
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
                    vol = p.get('volume', 0)
                    pnl = p.get('profit', 0)
                    print(f"-> Active EA Ticket #{ticket} | Magic: {magic} | Vol: {vol} lot | PnL: {pnl} EUR | Comment: '{comment}'")
                    executed = True
                    break
            except Exception:
                pass
                
    if not executed:
        print("-> Checking position file status...")
        
    print("==================================================")

if __name__ == '__main__':
    send_ea_signal()
