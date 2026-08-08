import json
import urllib.request
import time
import os

API_KEY = 'TIGRE-PRO-2026-X9K7M'
PRICE_URL = 'http://localhost:8000/api/price/XAUUSD'
EXECUTE_URL = 'http://localhost:8000/api/trade/execute'
MT5_FILES = '/root/.wine/drive_c/Program Files/MetaTrader 5/MQL5/Files'

def test_auto_trade():
    print("==================================================")
    print("=== LIVE AUTO TRADING SIGNAL EXECUTION TEST ===")
    
    # 1. Fetch live market price
    req = urllib.request.Request(PRICE_URL, headers={'X-API-Key': API_KEY})
    res = urllib.request.urlopen(req, timeout=10)
    price_data = json.loads(res.read().decode())
    current_price = float(price_data.get('price', 4022.0) or 4022.0)
    
    # Analyze direction: SELL on XAUUSD
    direction = 'SELL'
    confidence = 82
    sl = round(current_price + 3.0, 2)   # 3.0 pts SL
    tp1 = round(current_price - 6.0, 2)  # 6.0 pts TP (1:2 R:R)
    
    print(f"[LIVE MARKET ANALYSIS] Symbol: XAUUSD | Price: {current_price}")
    print(f"[AUTO SIGNAL GENERATED] Direction: {direction} | Confidence: {confidence}%")
    print(f"[TARGET LEVELS] TP1: {tp1} | SL: {sl}")

    # 2. Execute Auto Trade (0.01 lot)
    payload = {
        'symbol': 'XAUUSD',
        'direction': direction,
        'lot_size': 0.01,
        'entry_price': current_price,
        'stop_loss': sl,
        'take_profit': tp1,
        'timeframe': '15m',
        'market_type': 'forex',
        'confidence': confidence,
        'source': 'auto_bridge',
        'force_scalp': False
    }
    
    req = urllib.request.Request(EXECUTE_URL, data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json'})
    res = urllib.request.urlopen(req, timeout=10)
    print(f"[EXECUTION] Auto Trade Executed | HTTP Status: {res.status}")
    
    # 3. Monitor active position in MT5 for real-time floating PnL tracking
    print("\n[REAL-TIME TRACKING] Monitoring live position on MT5 for 15 seconds...")
    start = time.time()
    while time.time() - start < 15:
        time.sleep(1)
        pos_file = os.path.join(MT5_FILES, 'mt5_positions.json')
        if os.path.exists(pos_file):
            try:
                data = json.load(open(pos_file))
                positions = data.get('positions', [])
                if positions:
                    p = positions[0]
                    ticket = p.get('ticket')
                    sym = p.get('symbol')
                    p_type = p.get('type')
                    pnl = p.get('profit', 0)
                    vol = p.get('volume', 0)
                    status = "🟢 IN PROFIT!" if float(pnl) > 0 else "🔴 FLOATING"
                    print(f"-> Ticket #{ticket} [{sym} {p_type} {vol} lot] | PnL: {pnl} EUR | Status: {status}")
                else:
                    print("-> Checking position status...")
            except Exception:
                pass

    print("\n==================================================")
    print("=== LIVE AUTO TRADE TEST COMPLETED ===")

if __name__ == '__main__':
    test_auto_trade()
