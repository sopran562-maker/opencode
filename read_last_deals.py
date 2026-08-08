import json
import os

f = '/root/.wine/drive_c/Program Files/MetaTrader 5/MQL5/Files/mt5_history.json'
if os.path.exists(f):
    data = json.load(open(f))
    deals = data.get('deals', [])
    print(f'Total deals in history: {len(deals)}')
    for d in deals[:10]:
        ticket = d.get('ticket')
        pos_id = d.get('position_id')
        sym = d.get('symbol')
        typ = d.get('type')
        lots = d.get('lots')
        exit_p = d.get('exit_price')
        pnl = d.get('total_pnl')
        reason = d.get('close_reason')
        comment = d.get('comment')
        print(f"Deal #{ticket} | Pos #{pos_id} | {sym} {typ} {lots} lot | PnL: {pnl} EUR | Reason: {reason} | Comment: '{comment}'")
else:
    print("mt5_history.json not found")
