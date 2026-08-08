import json
import time
import os
import urllib.request

MT5_FILES = '/root/.wine/drive_c/Program Files/MetaTrader 5/MQL5/Files'
EXECUTE_URL = 'http://localhost:8000/api/trade/execute'
SETTINGS_URL = 'http://localhost:8000/api/ea/settings'
API_KEY = 'TIGRE-PRO-2026-X9K7M'

def update_scalp_mode(mode):
    # mode: 0 = Normal/Off, 1 = Scalp+, 2 = Scalp++
    mode_names = {0: 'Normal (Off)', 1: 'Scalp +', 2: 'Scalp ++'}
    payload = {
        "user_id": "default",
        "enabled": True,
        "lot_size": 0.05,
        "max_daily_trades": 2000,
        "max_daily_loss_percent": 0.0,
        "enable_trailing_stop": True,
        "min_confidence": 55,
        "trading_session": "all",
        "check_interval_minutes": 30,
        "max_loss_enabled": False,
        "allowed_symbols": "XAUUSD",
        "gold_scalp_enabled": (mode > 0),
        "scalp_mode": mode
    }
    req = urllib.request.Request(SETTINGS_URL, data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json', 'X-API-Key': API_KEY})
    res = urllib.request.urlopen(req, timeout=10)
    print(f"\n=======================================================")
    print(f"[MODE-SET] Updated EA Mode to: {mode_names.get(mode, mode)} (scalp_mode={mode})")
    time.sleep(2)  # Allow EA to read settings

def get_current_price():
    try:
        req = urllib.request.Request('http://localhost:8000/api/price/XAUUSD', headers={'X-API-Key': API_KEY})
        res = urllib.request.urlopen(req, timeout=5)
        data = json.loads(res.read().decode())
        return float(data.get('price', 4050.0))
    except Exception:
        return 4050.0

def send_trade(direction, lot):
    price = get_current_price()
    sl = round(price - 10.0 if direction == 'BUY' else price + 10.0, 2)
    tp = round(price + 10.0 if direction == 'BUY' else price - 10.0, 2)
    payload = {
        'symbol': 'XAUUSD',
        'direction': direction,
        'lot_size': lot,
        'entry_price': price,
        'stop_loss': sl,
        'take_profit': tp,
        'timeframe': '1h',
        'market_type': 'forex',
        'confidence': 90,
        'force_scalp': True
    }
    req = urllib.request.Request(EXECUTE_URL, data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json'})
    res = urllib.request.urlopen(req, timeout=10)
    print(f"[TEST-TRADE] Sent {direction} {lot} lot @ {price} | Status: {res.status}")

def monitor_trades_batch(expected_count, timeout=40):
    start = time.time()
    seen_tickets = set()
    active_max_min = {}
    print(f"[MONITOR] Monitoring {expected_count} trades execution...")
    
    while time.time() - start < timeout:
        time.sleep(0.3)
        pos_file = os.path.join(MT5_FILES, 'mt5_positions.json')
        if not os.path.exists(pos_file):
            continue
        try:
            data = json.load(open(pos_file))
            positions = data.get('positions', [])
            for p in positions:
                t = p.get('ticket')
                if t:
                    seen_tickets.add(t)
                    pnl = float(p.get('profit', 0)) + float(p.get('commission', 0))
                    if t not in active_max_min:
                        active_max_min[t] = {'max': pnl, 'min': pnl, 'lots': p.get('lots'), 'sym': p.get('symbol')}
                    else:
                        if pnl > active_max_min[t]['max']: active_max_min[t]['max'] = pnl
                        if pnl < active_max_min[t]['min']: active_max_min[t]['min'] = pnl
        except Exception:
            pass
            
    time.sleep(1)
    hist_file = os.path.join(MT5_FILES, 'mt5_history.json')
    if os.path.exists(hist_file):
        try:
            hdata = json.load(open(hist_file))
            deals = hdata.get('deals', [])
            print("\n--- BATCH RESULTS ---")
            for deal in deals[:expected_count]:
                print(f"Deal #{deal.get('ticket')} | {deal.get('symbol')} {deal.get('type')} {deal.get('lots')} lot | Final PnL = {deal.get('total_pnl')} EUR | Reason = {deal.get('close_reason')}")
        except Exception as e:
            print(f"[RESULT] History parse error: {e}")

def run_full_suite():
    # Batch 1: Scalp + (Mode 1) - 5 trades
    update_scalp_mode(1)
    batch1 = [('BUY', 0.05), ('SELL', 0.05), ('BUY', 0.08), ('SELL', 0.08), ('BUY', 0.10)]
    for d, l in batch1:
        send_trade(d, l)
        time.sleep(1)
    monitor_trades_batch(5, timeout=25)
    
    # Batch 2: Scalp ++ (Mode 2) - 5 trades
    update_scalp_mode(2)
    batch2 = [('BUY', 0.05), ('SELL', 0.05), ('BUY', 0.08), ('SELL', 0.08), ('SELL', 0.10)]
    for d, l in batch2:
        send_trade(d, l)
        time.sleep(1)
    monitor_trades_batch(5, timeout=25)

    # Batch 3: Normal / Off (Mode 0) - 5 trades
    update_scalp_mode(0)
    batch3 = [('BUY', 0.05), ('SELL', 0.05), ('BUY', 0.08), ('SELL', 0.08), ('BUY', 0.10)]
    for d, l in batch3:
        send_trade(d, l)
        time.sleep(1)
    monitor_trades_batch(5, timeout=25)

if __name__ == '__main__':
    run_full_suite()
