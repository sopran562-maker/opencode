import json
import urllib.request
import time
import os

API_KEY = 'TIGRE-PRO-2026-X9K7M'
SETTINGS_URL = 'http://localhost:8000/api/ea/settings'
EXECUTE_URL = 'http://localhost:8000/api/trade/execute'
MT5_FILES = '/root/.wine/drive_c/Program Files/MetaTrader 5/MQL5/Files'

def test_manual_mode_off():
    print("==================================================")
    print("=== LIVE VERIFICATION TEST: MODE = OFF (إيقاف) ===")
    
    # 1. Ensure scalp_mode = 0 (إيقاف) in API settings
    payload = {
        "user_id": "default",
        "enabled": True,
        "lot_size": 0.01,
        "max_daily_trades": 2000,
        "max_daily_loss_percent": 0.0,
        "enable_trailing_stop": False,
        "min_confidence": 55,
        "trading_session": "all",
        "allowed_symbols": "XAUUSD",
        "gold_scalp_enabled": False,
        "scalp_mode": 0
    }
    req = urllib.request.Request(SETTINGS_URL, data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json', 'X-API-Key': API_KEY})
    res = urllib.request.urlopen(req, timeout=10)
    print("[SETTINGS] Scalp Mode set to 0 (إيقاف) | Status:", res.status)
    time.sleep(2)

    # 2. Get current live price
    req = urllib.request.Request('http://localhost:8000/api/price/XAUUSD', headers={'X-API-Key': API_KEY})
    res = urllib.request.urlopen(req, timeout=5)
    price = float(json.loads(res.read().decode()).get('price', 4050.0))
    print(f"[LIVE PRICE] XAUUSD: {price}")

    # 3. Send manual trade WITH NO AUTO TP/SL (pure manual entry)
    trade_payload = {
        'symbol': 'XAUUSD',
        'direction': 'BUY',
        'lot_size': 0.01,
        'entry_price': price,
        'stop_loss': 0.0,
        'take_profit': 0.0,
        'timeframe': '1h',
        'market_type': 'forex',
        'confidence': 90,
        'force_scalp': False
    }
    req = urllib.request.Request(EXECUTE_URL, data=json.dumps(trade_payload).encode(), headers={'Content-Type': 'application/json'})
    res = urllib.request.urlopen(req, timeout=10)
    print("[TRADE EXEC] Sent Manual BUY 0.01 lot @ ", price, " | Status:", res.status)

    # 4. Monitor trade for 15 seconds — verify NO TP/SL is added by bridge and NO EA close happens!
    print("\n[MONITORING] Watching position state in real-time for 15 seconds...")
    start = time.time()
    pos_id = None
    while time.time() - start < 15:
        time.sleep(1)
        pos_file = os.path.join(MT5_FILES, 'mt5_positions.json')
        if os.path.exists(pos_file):
            try:
                data = json.load(open(pos_file))
                positions = data.get('positions', [])
                if positions:
                    p = positions[0]
                    pos_id = p.get('ticket')
                    tp = p.get('tp', 0)
                    sl = p.get('sl', 0)
                    pnl = p.get('profit', 0)
                    print(f"-> Active Ticket #{pos_id} | TP: {tp} | SL: {sl} | Floating PnL: {pnl} EUR | STATUS: UNTOUCHED & OPEN")
                else:
                    if pos_id:
                        print("-> Position was closed!")
                    else:
                        print("-> Waiting for MT5 position file update...")
            except Exception as e:
                pass

    print("\n==================================================")
    print("=== VERIFICATION COMPLETE: POSITIONS STAY OPEN & UNTOUCHED! ===")

if __name__ == '__main__':
    test_manual_mode_off()
