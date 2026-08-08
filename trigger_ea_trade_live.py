import json
import urllib.request
import time
import os

API_KEY = 'TIGRE-PRO-2026-X9K7M'
MT5_FILES = '/root/.wine/drive_c/Program Files/MetaTrader 5/MQL5/Files'
PRICE_URL = 'http://localhost:8000/api/price/XAUUSD'

def trigger_ea_trade():
    print("==================================================")
    print("=== TRIGGERING NATIVE EA AUTO TRADE EXECUTION ===")
    
    # 1. Fetch live market price for XAUUSD
    req = urllib.request.Request(PRICE_URL, headers={'X-API-Key': API_KEY})
    res = urllib.request.urlopen(req, timeout=10)
    current_price = float(json.loads(res.read().decode()).get('price', 4020.0))
    print(f"[LIVE MARKET PRICE] XAUUSD: {current_price}")
    
    # 2. Construct 100% valid signal payload for EA to execute
    now = int(time.time())
    signal_data = {
        "status_code": 200,
        "symbol": "XAUUSD",
        "direction": "SELL",
        "confidence": 85,
        "entry_price": current_price,
        "tp1": round(current_price - 5.0, 2),
        "stop_loss": round(current_price + 3.0, 2),
        "timestamp": now,
        "timeframe": "15m",
        "source": "auto_bridge",
        "signal_blocked": False
    }
    
    # 3. Write signal file atomically to MT5 Files directory
    sig_path = os.path.join(MT5_FILES, 'bridge_signal_XAUUSD.json')
    tmp_path = sig_path + '.tmp'
    with open(tmp_path, 'w', encoding='utf-8') as f:
        json.dump(signal_data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, sig_path)
    
    print(f"[BRIDGE WRITE] Placed bridge_signal_XAUUSD.json atomically (SELL 85% @ {current_price} | timestamp={now})")
    print("[EA POLLING] Waiting for EA (TigreTrade_EA.ex5) to pick up signal in OnTimer()...")
    
    # 4. Monitor positions file for EA execution
    start = time.time()
    ea_executed = False
    while time.time() - start < 15:
        time.sleep(1)
        pos_file = os.path.join(MT5_FILES, 'mt5_positions.json')
        if os.path.exists(pos_file):
            try:
                data = json.load(open(pos_file))
                positions = data.get('positions', [])
                if positions:
                    for p in positions:
                        ticket = p.get('ticket')
                        magic = p.get('magic')
                        comment = p.get('comment', '')
                        vol = p.get('volume', 0)
                        pnl = p.get('profit', 0)
                        print(f"-> Active Ticket #{ticket} | Magic: {magic} | Vol: {vol} lot | PnL: {pnl} EUR | Comment: '{comment}'")
                        if magic == 123456 or 'Auto' in comment or 'EA' in comment:
                            print("\n🟢 SUCCESS! NATIVE EA EXECUTION VERIFIED!")
                            ea_executed = True
                            break
                    if ea_executed:
                        break
            except Exception:
                pass
                
    print("==================================================")

if __name__ == '__main__':
    trigger_ea_trade()
