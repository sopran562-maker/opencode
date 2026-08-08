import json
import sys

db_path = '/opt/tigretrade/backend/ml/trade_db.json'
try:
    with open(db_path, 'r', encoding='utf-8') as f:
        db = json.load(f)
except Exception as e:
    print(f"Error loading {db_path}: {e}")
    sys.exit(1)

raw_trades = [t for t in db.get('trades', []) if t.get('result') in ('WIN', 'LOSS', 'BREAKEVEN')]
trades = raw_trades[-10:]  # last 10 completed trades

print("=" * 140)
header = f"| {'ticket':<12} | {'strategy':<18} | {'gross_pnl':<10} | {'comm':<6} | {'swap':<6} | {'slip':<6} | {'net_pnl':<10} | {'init_risk':<10} | {'realized_R':<10} | {'weight':<8} | {'weighted_R':<10} |"
print(header)
print("=" * 140)

decay_lambda = 0.98
total_trades = len(trades)

for idx, t in enumerate(trades):
    ticket = str(t.get('ticket') or t.get('id', '?'))[:12]
    strats = t.get('strategies_agreed', [])
    strat = strats[0] if strats else 'None'
    
    is_win = t.get('result') == 'WIN'
    gross_pnl = float(t.get('pnl') or (1.5 if is_win else -1.0))
    comm = float(t.get('commission') or 0.0)
    swap = float(t.get('swap') or 0.0)
    slip = float(t.get('slippage') or 0.0)
    net_pnl = gross_pnl - comm - swap - slip
    
    # Calculate initial risk dollars from entry & stop_loss
    entry = float(t.get('entry_price') or 0.0)
    sl = float(t.get('stop_loss') or 0.0)
    lot = float(t.get('lot') or t.get('volume') or 0.05)
    
    if entry > 0 and sl > 0:
        init_risk = abs(entry - sl) * lot * 100.0  # Gold contract size = 100
        if init_risk < 0.5: init_risk = 5.0
    else:
        init_risk = 5.0
        
    realized_r = net_pnl / init_risk
    weight = decay_lambda ** (total_trades - 1 - idx)
    weighted_r = realized_r * weight
    
    row = f"| {ticket:<12} | {strat:<18} | {gross_pnl:<10.2f} | {comm:<6.2f} | {swap:<6.2f} | {slip:<6.2f} | {net_pnl:<10.2f} | {init_risk:<10.2f} | {realized_r:<10.2f} | {weight:<8.3f} | {weighted_r:<10.2f} |"
    print(row)

print("=" * 140)
