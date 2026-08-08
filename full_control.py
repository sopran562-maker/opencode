import json
import urllib.request
import subprocess
import os

API_KEY = 'TIGRE-PRO-2026-X9K7M'

def run_control():
    print("==================================================")
    print("=== 1. CHECKING BACKEND API HEALTH ===")
    try:
        req = urllib.request.Request('http://localhost:8000/api/account/info', headers={'X-API-Key': API_KEY})
        res = urllib.request.urlopen(req, timeout=5)
        print("Backend Account Info:", res.read().decode())
    except Exception as e:
        print("Backend error:", e)

    print("\n=== 2. CHECKING XAUUSD SIGNAL GENERATION ===")
    try:
        req = urllib.request.Request('http://localhost:8000/api/signals/forex/XAUUSD?timeframe=15min', headers={'X-API-Key': API_KEY})
        res = urllib.request.urlopen(req, timeout=10)
        data = json.loads(res.read().decode())
        dir_val = data.get('direction')
        conf_val = data.get('confidence')
        price_val = data.get('current_price')
        print(f"Signal Direction: {dir_val} | Confidence: {conf_val}% | Price: {price_val}")
    except Exception as e:
        print("Signal error:", e)

    print("\n=== 3. CHECKING MT5 PROCESS & VNC ===")
    out = subprocess.getoutput('ps aux | grep -iE "terminal64|wineserver" | grep -v grep')
    print(out if out else "No MT5 running!")

    print("\n=== 4. CHECKING SIGNAL BRIDGE SERVICE ===")
    sb = subprocess.getoutput('systemctl is-active signal_bridge')
    print(f"signal_bridge service: {sb}")

    print("\n=== 5. CHECKING LOCAL EA POSITIONS FILE ===")
    pos_path = '/root/.wine/drive_c/Program Files/MetaTrader 5/MQL5/Files/mt5_positions.json'
    if os.path.exists(pos_path):
        print(open(pos_path).read()[:300])
    else:
        print("Positions file not found")
    print("==================================================")

if __name__ == '__main__':
    run_control()
