#!/bin/bash
echo "========================================="
echo "  TIGRETRADE ML DIAGNOSTIC REPORT"
echo "========================================="
echo ""

echo "=== 1. METAAPI TOKEN ==="
if [ -f /opt/tigretrade/backend/.env ]; then
    grep -i "METAAPI\|META_API" /opt/tigretrade/backend/.env | sed 's/\(.\{30\}\).*/\1...HIDDEN/'
    echo "✅ .env file exists"
else
    echo "❌ .env NOT FOUND"
fi
echo ""

echo "=== 2. API HEALTH ==="
curl -s http://localhost:8000/api/health
echo ""
echo ""

echo "=== 3. ML DATABASE (tigretrade.db) ==="
/opt/tigretrade/venv/bin/python3 << 'PYEOF'
import sqlite3, json
try:
    conn = sqlite3.connect('/opt/tigretrade/backend/data/tigretrade.db')
    c = conn.cursor()
    c.execute("SELECT name FROM sqlite_master WHERE type='table'")
    tables = [r[0] for r in c.fetchall()]
    print(f"Tables: {tables}")
    for t in tables:
        c.execute(f"SELECT COUNT(*) FROM {t}")
        print(f"  {t}: {c.fetchone()[0]} rows")
    # Last 3 signals
    if 'trade_signals' in tables:
        c.execute("SELECT * FROM trade_signals ORDER BY rowid DESC LIMIT 3")
        rows = c.fetchall()
        print(f"\nLast 3 signals:")
        for r in rows:
            print(f"  {r}")
    conn.close()
except Exception as e:
    print(f"DB Error: {e}")
PYEOF
echo ""

echo "=== 4. ML OVERRIDES ==="
cat /opt/tigretrade/backend/ml/ml_overrides.json 2>/dev/null || echo "NOT FOUND"
echo ""
echo ""

echo "=== 5. TRADE DB JSON ==="
/opt/tigretrade/venv/bin/python3 << 'PYEOF'
import json
try:
    d = json.load(open('/opt/tigretrade/backend/ml/trade_db.json'))
    print(f"Keys: {list(d.keys())}")
    for k, v in d.items():
        if isinstance(v, list):
            print(f"  {k}: {len(v)} entries")
            if len(v) > 0:
                print(f"  Last entry: {v[-1]}")
        elif isinstance(v, dict):
            print(f"  {k}: {len(v)} keys")
except Exception as e:
    print(f"Error: {e}")
PYEOF
echo ""

echo "=== 6. ML PIPELINE FILES ==="
ls -lh /opt/tigretrade/backend/ml/ 2>/dev/null
echo ""

echo "=== 7. ML AUTO-OPTIMIZER CODE ==="
grep -rn "phase\|Phase\|PHASE" /opt/tigretrade/backend/ml/ 2>/dev/null | head -20
echo ""

echo "=== 8. STRATEGY WEIGHTS ==="
/opt/tigretrade/venv/bin/python3 << 'PYEOF'
import json, os
# Check for weight files
ml_dir = '/opt/tigretrade/backend/ml'
for f in os.listdir(ml_dir):
    fp = os.path.join(ml_dir, f)
    if f.endswith('.json'):
        try:
            d = json.load(open(fp))
            print(f"\n📄 {f}:")
            if isinstance(d, dict):
                for k, v in list(d.items())[:10]:
                    print(f"  {k}: {v}")
            elif isinstance(d, list):
                print(f"  {len(d)} entries")
        except:
            pass
PYEOF
echo ""

echo "=== 9. RESULT TRACKER (MetaApi) ==="
journalctl -u signal_bridge --no-pager -n 100 2>/dev/null | grep -i "ResultTracker\|MetaApi\|meta_api\|deals\|positions" | tail -10
echo ""

echo "=== 10. ML WEIGHT CHANGE LOG ==="
journalctl -u signal_bridge --no-pager -n 200 2>/dev/null | grep -i "weight\|phase\|optimizer\|confidence.*adjust\|boost\|penalty" | tail -15
echo ""

echo "=== 11. AUTOTRADE SETTINGS ==="
curl -s http://localhost:8000/api/autotrade-settings 2>/dev/null | /opt/tigretrade/venv/bin/python3 -m json.tool 2>/dev/null | head -20
echo ""

echo "========================================="
echo "  DIAGNOSTIC COMPLETE"
echo "========================================="
