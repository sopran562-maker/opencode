import json, urllib.request

API_KEY = 'TIGRE-PRO-2026-X9K7M'
EXEC_URL = 'http://localhost:8000/api/trade/execute'

try:
    req = urllib.request.Request('http://localhost:8000/api/price/XAUUSD', headers={'X-API-Key': API_KEY})
    res = urllib.request.urlopen(req)
    price = float(json.loads(res.read()).get('price', 4049.50))
except Exception:
    price = 4049.50

payload = {
    'symbol': 'XAUUSD',
    'direction': 'SELL',
    'lot_size': 0.10,
    'entry_price': price,
    'stop_loss': price + 8.0,
    'take_profit': price - 8.0,
    'timeframe': '1h',
    'market_type': 'forex',
    'confidence': 85,
    'force_scalp': True
}

req = urllib.request.Request(EXEC_URL, data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json'})
res = urllib.request.urlopen(req)
print(f'Opened SELL 0.10 lot @ {price} | Status: {res.status}')

