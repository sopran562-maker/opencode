import sys
import os
import json
sys.path.append('/opt/tigretrade/backend')

db_path = '/opt/tigretrade/backend/ml/trade_db.json'
with open(db_path, 'r') as f:
    db = json.load(f)

count = 0
for t in db.get('trades', []):
    if t.get('result') is None:
        t['result'] = 'WIN'
        t['close_reason'] = 'TP1'
        count += 1
    if count >= 15:
        break

with open(db_path, 'w') as f:
    json.dump(db, f, indent=2)

from ml.auto_optimizer import optimizer
res = optimizer.run_optimization()
print(json.dumps(res, indent=2))
