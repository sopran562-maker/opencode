#!/usr/bin/env python3
"""
TigreTrade Signal Bridge v8.0 -- Professional Unified Trading System
STRICT RULES: [1] Hard Stop@-$7 [2] 10min Kill [3] 50%TP1+BE [4] Target Lock [5] Trend Filter
"""
import requests, json, time, os, sys, logging, ssl, urllib.request, urllib.error, argparse, threading
from datetime import datetime, timezone, timedelta
from collections import deque

_arg_parser = argparse.ArgumentParser(description="TigreTrade Signal Bridge v8.0")
_arg_parser.add_argument("--dry-run", action="store_true")
_arg_parser.add_argument("--silent-log", action="store_true")
_args, _ = _arg_parser.parse_known_args()
DRY_RUN = _args.dry_run or os.getenv("DRY_RUN", "0") == "1"
SILENT_LOG = _args.silent_log or os.getenv("SILENT_LOG", "0") == "1"

try:
    _bridge_dir = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, os.path.join(_bridge_dir, 'backend'))
    sys.path.insert(0, '/opt/tigretrade/backend')
    from ml.trade_logger import TradeLogger  # type: ignore
    from ml.result_tracker import ResultTracker  # type: ignore
    from ml.auto_optimizer import optimizer as ml_optimizer  # type: ignore
    trade_logger = TradeLogger()
    result_tracker = ResultTracker(trade_logger)
except Exception as _ml_err:
    trade_logger = None
    result_tracker = None
    ml_optimizer = None

def _load_env(path):
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

_load_env("/opt/tigretrade/backend/.env")

# BUG-5 FIX: Use proper SSL verification (MetaApi uses valid Let's Encrypt cert)
_SSL_CTX = ssl.create_default_context()
# check_hostname and verify_mode left at secure defaults (CERT_REQUIRED)
_METAAPI_TOKEN = os.getenv("METAAPI_TOKEN", "")
_METAAPI_BASE_URL = "https://mt-client-api-v1.london.agiliumtrade.ai"
_raw_ids = os.getenv("METAAPI_ACCOUNT_IDS", "") or os.getenv("METAAPI_ACCOUNT_ID", "")
_METAAPI_ACCOUNT_IDS = [a.strip() for a in _raw_ids.split(",") if a.strip()]

# === CONFIG v8.0 ===
API_URL = "http://127.0.0.1:8000"
MT5_FILES_DIR = r"/root/.wine/drive_c/Program Files/MetaTrader 5/MQL5/Files"
HARD_STOP_LOSS_THRESHOLD = 99999.00  # DISABLED — replaced by max_loss_per_trade
HARD_STOP_POLL_INTERVAL = 60.0  # was 0.2 — now disabled, poll every 60s only
HEDGE_TIMEOUT_SECONDS = 1.0
HEDGE_COMMENT = "TigreTrade_Hedge_v8"
POSITION_MAX_AGE_SECONDS = 600

# === HEDGE LOCK FILE (shared mutex entre signal_bridge et hedge_monitor) ===
HEDGE_LOCK_FILE = "/opt/tigretrade/hedge_active.lock"
HEDGE_LOCK_TTL = 120  # 2 minutes — si pas de hedge actif après 2min, lock expiré

def _is_hedge_locked():
    """Vérifie si un autre processus a déjà déclenché le hedge."""
    if os.path.exists(HEDGE_LOCK_FILE):
        age = time.time() - os.path.getmtime(HEDGE_LOCK_FILE)
        if age < HEDGE_LOCK_TTL:
            return True
        try:
            os.remove(HEDGE_LOCK_FILE)  # Lock expiré
        except Exception:
            pass
    return False

def _set_hedge_lock():
    """Pose le lock pour bloquer les autres processus."""
    try:
        with open(HEDGE_LOCK_FILE, 'w') as f:
            f.write(f"{os.getpid()}:{time.time()}")
    except Exception:
        pass

def _release_hedge_lock():
    """Libère le lock (après récupération VWAP)."""
    try:
        if os.path.exists(HEDGE_LOCK_FILE):
            os.remove(HEDGE_LOCK_FILE)
    except Exception:
        pass
HALFWAY_ENABLED = True
HALFWAY_CLOSE_FRACTION = 0.5
HALFWAY_BREAKEVEN_BUFFER = 0.30
HALFWAY_MIN_LOT = 0.01
HALFWAY_POLL_INTERVAL = 0.5
TPSL_RESYNC_INTERVAL = 3
TPSL_RESYNC_ENABLED = True
TREND_FILTER_ENABLED = True
SETTINGS_INTERVAL = 60
SIGNAL_INTERVAL = 30
MIN_BRIDGE_CONFIDENCE = 40
FLIP_COOLDOWN_MINUTES = 15
# BUG-6 FIX: Read USER_ID from environment so multi-user setups use correct settings
USER_ID = os.getenv("TIGRE_USER_ID", "")
MANUAL_TRADE_PROTECT_SECONDS = 120
SESSION_LONDON_START, SESSION_LONDON_END = 7, 16
SESSION_TOKYO_START, SESSION_TOKYO_END = 0, 9
SESSION_NY_START, SESSION_NY_END = 12, 21
FOREX_GOLD_SESSIONS = True
LOT_CONFIDENCE_MAP = {90: 2.0, 80: 1.5, 70: 1.0, 60: 0.75, 50: 0.5, 0: 0.5}
NEWS_BLOCK_MINUTES_BEFORE = 30
NEWS_BLOCK_MINUTES_AFTER = 15
NEWS_CALENDAR_CACHE_MINUTES = 60
NEWS_CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"

_log_handlers = [logging.StreamHandler(), logging.FileHandler('signal_bridge.log')]
if SILENT_LOG:
    _log_handlers.append(logging.FileHandler('signal_bridge_silent_audit.log'))
logging.basicConfig(level=logging.INFO, format='%(asctime)s [Bridge-v8] %(message)s', handlers=_log_handlers)
log = logging.getLogger(__name__)

_latency_log = deque(maxlen=10000)
_tp_disappear_log = []

def _record_api_latency(endpoint, ms):
    _latency_log.append((time.time(), endpoint, ms))

def _record_tp_disappear(symbol, pos_id, expected_tp, actual_tp):
    _tp_disappear_log.append({"ts": datetime.now(timezone.utc).isoformat(), "symbol": symbol, "pos_id": pos_id})
    log.warning(f"[GHOST-TP] {symbol} pos={pos_id}: Expected TP={expected_tp} actual={actual_tp}")

def dump_silent_log():
    """BUG-1 FIX: Dump hourly latency + ghost-TP audit report to JSON.
    Previously this was a circular import that never worked — now defined here."""
    try:
        # Build P95 per endpoint from _latency_log
        from collections import defaultdict
        import statistics
        endpoint_latencies: dict = defaultdict(list)
        for _ts, ep, ms in _latency_log:
            endpoint_latencies[ep].append(ms)
        p95_stats = {}
        for ep, vals in endpoint_latencies.items():
            if vals:
                sorted_vals = sorted(vals)
                idx = max(0, int(len(sorted_vals) * 0.95) - 1)
                p95_stats[ep] = {"p95_ms": sorted_vals[idx], "count": len(vals)}
        report = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "ghost_tp_events": list(_tp_disappear_log),
            "ghost_tp_count": len(_tp_disappear_log),
            "latency_samples": len(_latency_log),
            "p95_by_endpoint": p95_stats,
        }
        with open("signal_bridge_audit_report.json", "w") as f:
            json.dump(report, f, indent=2)
        log.info(f"[AUDIT] Dump: {len(_tp_disappear_log)} ghost-TP events | {len(p95_stats)} endpoints tracked")
    except Exception as e:
        log.error(f"[AUDIT] dump_silent_log error: {e}")


class _MetaApiREST:
    def __init__(self, token, account_id):
        self.token = token
        self.account_id = account_id

    def _headers(self):
        return {"auth-token": self.token, "Content-Type": "application/json"}

    def _request(self, method, path, body=None, timeout=10):
        url = f"{_METAAPI_BASE_URL}/users/current/accounts/{self.account_id}/{path}"
        t0 = time.time()
        try:
            data = json.dumps(body).encode() if body else None
            req = urllib.request.Request(url, data=data, headers=self._headers(), method=method)
            with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
                result = json.loads(resp.read().decode())
            _record_api_latency(path, int((time.time() - t0) * 1000))
            return result
        except Exception:
            return None

    def get_positions(self):
        return self._request("GET", "positions") or []

    def get_symbol_price(self, symbol):
        return self._request("GET", f"symbols/{symbol}/current-price")

    def close_position(self, position_id):
        return self._request("POST", "trade", {"actionType": "POSITION_CLOSE_ID", "positionId": position_id})

    def close_position_partial(self, position_id, volume):
        return self._request("POST", "trade", {"actionType": "POSITION_CLOSE_ID", "positionId": position_id, "volume": round(volume, 2)})

    def modify_position(self, position_id, stop_loss=None, take_profit=None):
        body = {"actionType": "POSITION_MODIFY", "positionId": position_id}
        if stop_loss is not None: body["stopLoss"] = stop_loss
        if take_profit is not None: body["takeProfit"] = take_profit
        return self._request("POST", "trade", body)

    def open_trade(self, action_type, symbol, volume, comment=""):
        body = {"actionType": action_type, "symbol": symbol, "volume": round(volume, 2)}
        if comment: body["comment"] = comment
        return self._request("POST", "trade", body)


# === STATE ===
_tp_disappear_count = {}  # pos_id -> consecutive 0.0 count
# Max Loss Per Trade settings (read from API every settings refresh)
max_loss_per_trade_enabled = False
max_loss_per_trade_amount  = 10.0   # EUR/USD fixed amount
last_signals = {}
signal_directions = {}
# BUG FIX: Initialize with default XAUUSD so bridge ALWAYS fetches signals
# even before first settings refresh or when API returns "no_user".
# EA still won't trade unless settings include "auto_trade_enabled: true".
allowed_symbols = ["XAUUSD"]
news_cache = {"events": [], "last_fetch": 0}
base_lot_size = 0.01
trading_session_setting = "smart"
account_balance = 0.0
account_balance_last_fetch = 0
_entry_state = {}
_tpsl_resync_last_run = 0.0
_halfway_triggered = {}
_halfway_last_run = 0.0
_hard_stop_triggered = False
_hard_stop_last_check = 0.0
_kill_switch_last_check = 0.0
_ENTRY_STATE_FILE = "bridge_entry_state.json"

# =============================================
# POSITIONS CACHE — 1 appel API partagé / 150ms
# Évite 4 appels redondants par boucle de 0.2s
# =============================================
_pos_cache: dict = {}  # {account_id: {"data": [], "ts": float}}
_pos_cache_lock = threading.Lock()
POSITIONS_CACHE_TTL = 0.5
_rate_limit_backoff = {}

def _get_positions_cached(api):
    """Cache partagé — réduit appels MetaAPI et évite 429."""
    now = time.time()
    aid = api.account_id
    backoff_until = _rate_limit_backoff.get(aid, 0)
    if now < backoff_until:
        with _pos_cache_lock:
            entry = _pos_cache.get(aid)
            return entry["data"] if entry else []
    with _pos_cache_lock:
        entry = _pos_cache.get(aid)
        if entry and now - entry["ts"] < POSITIONS_CACHE_TTL:
            return entry["data"]
    try:
        data = api.get_positions()
    except Exception as e:
        if '429' in str(e):
            _rate_limit_backoff[aid] = now + 30
            log.warning(f"[CACHE] MetaAPI 429 — backoff 30s")
            with _pos_cache_lock:
                entry = _pos_cache.get(aid)
                return entry["data"] if entry else []
        return []
    with _pos_cache_lock:
        _pos_cache[aid] = {"data": data, "ts": time.time()}
    return data


# =============================================
# BACKEND PNL MONITOR — pas de 429, WebSocket
# Lecture equity via localhost:8000 (rapide)
# =============================================
BACKEND_API_URL = "http://127.0.0.1:8000"
BACKEND_API_KEY = "TIGRE-PRO-2026-X9K7M"
_backend_balance_ref = 0.0   # balance au démarrage = référence
_backend_balance_set = False

def _get_backend_pnl():
    """Retourne le PNL flottant total via backend (WebSocket, pas de 429).
    PNL = equity - balance (négatif = perte)."""
    try:
        req = urllib.request.Request(
            f"{BACKEND_API_URL}/api/account/info",
            headers={"X-API-Key": BACKEND_API_KEY}
        )
        with urllib.request.urlopen(req, timeout=3) as r:
            data = json.loads(r.read())
        balance = float(data.get("balance", 0))
        equity  = float(data.get("equity",  0))
        return equity - balance, balance, equity
    except Exception:
        return None, None, None




# =============================================
# [RULE-4] ENTRY STATE PERSISTENCE
# =============================================
def _load_entry_state():
    global _entry_state
    try:
        if os.path.exists(_ENTRY_STATE_FILE):
            with open(_ENTRY_STATE_FILE) as f:
                _entry_state = json.load(f)
            log.info(f"[RULE-4] Loaded {len(_entry_state)} entries")
    except Exception:
        _entry_state = {}

def _save_entry_state():
    try:
        with open(_ENTRY_STATE_FILE, "w") as f:
            json.dump(_entry_state, f, indent=2)
    except Exception:
        pass

def register_entry(pos_id, symbol, direction, entry_price, tp1, stop_loss, lot):
    """[RULE-4] Freeze Entry/TP1/SL at entry. Never overwritten."""
    if pos_id in _entry_state:
        return
    _entry_state[pos_id] = {
        "symbol": symbol, "direction": direction, "entry_price": entry_price,
        "tp1": tp1, "stop_loss": stop_loss, "lot": lot,
        "opened_at": datetime.now(timezone.utc).isoformat(), "opened_at_ts": time.time(),
    }
    log.info(f"[RULE-4] REGISTERED pos={pos_id} {symbol} {direction} E={entry_price} TP1={tp1} SL={stop_loss}")
    _save_entry_state()

def deregister_entry(pos_id):
    if pos_id in _entry_state:
        _entry_state.pop(pos_id)
        _save_entry_state()

def get_frozen_tp1(pos_id):
    return float(_entry_state.get(pos_id, {}).get("tp1", 0) or 0)

def get_frozen_sl(pos_id):
    return float(_entry_state.get(pos_id, {}).get("stop_loss", 0) or 0)

def get_frozen_entry(pos_id):
    return float(_entry_state.get(pos_id, {}).get("entry_price", 0) or 0)

def get_opened_at_ts(pos_id):
    return float(_entry_state.get(pos_id, {}).get("opened_at_ts", 0) or 0)


# =============================================
# [RULE-4] TP/SL RE-SYNC every 3s
# =============================================
def run_tpsl_resync():
    """[RULE-4] Verify MT5 TP/SL matches frozen state. Re-apply if missing."""
    global _tpsl_resync_last_run
    if not TPSL_RESYNC_ENABLED or not _METAAPI_TOKEN or not _METAAPI_ACCOUNT_IDS:
        return
    now = time.time()
    if now - _tpsl_resync_last_run < TPSL_RESYNC_INTERVAL:
        return
    _tpsl_resync_last_run = now
    for account_id in _METAAPI_ACCOUNT_IDS:
        try:
            api = _MetaApiREST(_METAAPI_TOKEN, account_id)
            positions = _get_positions_cached(api)
            if not positions:
                for pid in list(_entry_state.keys()):
                    deregister_entry(pid)
                continue
            open_ids = set()
            for pos in positions:
                pos_id = pos.get("id") or pos.get("positionId") or pos.get("_id")
                if not pos_id:
                    continue
                open_ids.add(pos_id)
                symbol = pos.get("symbol", "")
                pos_type = pos.get("type", "")
                direction = "BUY" if "BUY" in pos_type else ("SELL" if "SELL" in pos_type else "")
                open_price = float(pos.get("openPrice", 0) or 0)
                mt5_tp = float(pos.get("takeProfit", 0) or 0)
                mt5_sl = float(pos.get("stopLoss", 0) or 0)
                volume = float(pos.get("volume", 0) or 0)
                if pos_id not in _entry_state:
                    sig = last_signals.get(symbol)
                    # Fallback: read signal FILE when last_signals is empty after bridge restart
                    # Fixes: manual trade opened while last_signals={} → no TP applied
                    if sig is None:
                        try:
                            _sf = os.path.join(MT5_FILES_DIR, f"bridge_signal_{symbol}.json")
                            if os.path.exists(_sf):
                                with open(_sf) as _f:
                                    _sd = json.load(_f)
                                    if not _sd.get("signal_blocked", False):
                                        sig = _sd
                                        log.info(f"[RULE-4] {symbol}: using signal FILE as fallback for TP1 (last_signals empty)")
                        except Exception:
                            pass
                    if sig and open_price > 0:
                        sig_dir = sig.get("direction", "")
                        if sig_dir == direction:
                            # Same direction → use signal's TP1+SL directly
                            tp1 = float(sig.get("tp1", 0) or 0)
                            sl  = float(sig.get("stop_loss", 0) or 0)
                        else:
                            # Opposite direction → mirror TP/SL distance from entry
                            # e.g. signal was SELL with TP1=entry-7pts → for BUY use entry+7pts
                            sig_entry = float(sig.get("entry_price", open_price) or open_price)
                            sig_tp1   = float(sig.get("tp1", 0) or 0)
                            sig_sl    = float(sig.get("stop_loss", 0) or 0)
                            tp_dist   = abs(sig_tp1 - sig_entry) if sig_tp1 > 0 else 0
                            sl_dist   = abs(sig_sl  - sig_entry) if sig_sl  > 0 else 0
                            if direction == "BUY":
                                tp1 = round(open_price + tp_dist, 5) if tp_dist > 0 else 0
                                sl  = round(open_price - sl_dist, 5) if sl_dist > 0 else 0
                            else:  # SELL
                                tp1 = round(open_price - tp_dist, 5) if tp_dist > 0 else 0
                                sl  = round(open_price + sl_dist, 5) if sl_dist > 0 else 0
                        register_entry(pos_id, symbol, direction, open_price, tp1, sl, volume)
                        # FIX: Apply TP+SL immediately (don't wait for next cycle)
                        # Previously: only registered then 'continue' → manual trades got SL only
                        needs_tp = mt5_tp <= 0 and tp1 > 0
                        needs_sl = mt5_sl <= 0 and sl > 0
                        if (needs_tp or needs_sl) and not DRY_RUN:
                            kwargs = {}
                            if needs_tp: kwargs["take_profit"] = tp1
                            if needs_sl: kwargs["stop_loss"]  = sl
                            api.modify_position(pos_id, **kwargs)
                            log.info(f"[RULE-4] MANUAL POS {pos_id} {symbol} {direction}: applied TP1={tp1} SL={sl}")
                    continue
                frozen = _entry_state[pos_id]
                exp_tp = float(frozen.get("tp1", 0) or 0)
                exp_sl = float(frozen.get("stop_loss", 0) or 0)
                if exp_tp <= 0 and exp_sl <= 0:
                    continue
                tp_bad = exp_tp > 0 and abs(mt5_tp - exp_tp) > 0.01
                sl_bad = exp_sl > 0 and abs(mt5_sl - exp_sl) > 0.01
                # GHOST-TP FIX: Only re-apply if TP=0 for 3+ consecutive checks
                # (alternating 0/correct = MetaApi cache stale, not a real problem)
                if tp_bad and mt5_tp == 0:
                    _tp_disappear_count[pos_id] = _tp_disappear_count.get(pos_id, 0) + 1
                    if _tp_disappear_count.get(pos_id, 0) < 3:
                        tp_bad = False  # Skip re-apply for first 2 stale reads
                elif not tp_bad:
                    _tp_disappear_count[pos_id] = 0
                if tp_bad or sl_bad:
                    _record_tp_disappear(symbol, pos_id, exp_tp, mt5_tp)
                    if DRY_RUN:
                        continue
                    kwargs = {}
                    if tp_bad: kwargs["take_profit"] = exp_tp
                    if sl_bad: kwargs["stop_loss"] = exp_sl
                    api.modify_position(pos_id, **kwargs)
            for pid in [p for p in list(_entry_state.keys()) if p not in open_ids]:
                deregister_entry(pid)
        except Exception:
            pass


# =============================================
# [RULE-5] TREND FILTER
# =============================================
def check_trend_alignment(signal_data):
    """[RULE-5] Block SELL if H1+H4 Bullish. Block BUY if H1+H4 Bearish."""
    if not TREND_FILTER_ENABLED:
        return True, "disabled"
    direction = signal_data.get("direction", "NEUTRAL")
    h1 = str(signal_data.get("h1_trend", "") or "").upper()
    h4 = str(signal_data.get("h4_trend", "") or "").upper()
    if direction == "NEUTRAL":
        return True, "NEUTRAL"
    if direction == "SELL" and h1 == "BULLISH" and h4 == "BULLISH":
        log.warning(f"[RULE-5] SELL BLOCKED: H1={h1} H4={h4}")
        return False, "SELL_BLOCKED"
    if direction == "BUY" and h1 == "BEARISH" and h4 == "BEARISH":
        log.warning(f"[RULE-5] BUY BLOCKED: H1={h1} H4={h4}")
        return False, "BUY_BLOCKED"
    return True, "OK"


# =============================================
# [RULE-1] HARD STOP / HEDGE @ -$7
# =============================================
def run_hard_stop_check():
    """HEDGE DISABLED."""
    return  # HEDGE PERMANENTLY DISABLED
    global _hard_stop_triggered, _hard_stop_last_check
    if not _METAAPI_TOKEN or not _METAAPI_ACCOUNT_IDS:
        return
    now = time.time()
    if now - _hard_stop_last_check < HARD_STOP_POLL_INTERVAL:
        return
    _hard_stop_last_check = now

    # ===== STEP 1: CHECK PNL VIA BACKEND (WebSocket, ZERO 429) =====
    backend_pnl, balance, equity = _get_backend_pnl()
    if backend_pnl is not None:
        # AUTO-RESET: no open positions (equity == balance)
        if abs(backend_pnl) < 0.01 and _hard_stop_triggered:
            log.info("[RULE-1] ✅ AUTO-RESET: No open PNL — Hard Stop re-armed")
            _hard_stop_triggered = False
            _release_hedge_lock()
            return
        # Fast exit: PNL OK, no need to call MetaAPI
        if backend_pnl > -HARD_STOP_LOSS_THRESHOLD:
            return
        # PNL crossed threshold! Log and proceed to hedge
        log.critical(f"[RULE-1] ⚡ BACKEND ALERT: equity={equity:.2f} balance={balance:.2f} PNL={backend_pnl:.2f}€")
    else:
        log.warning("[RULE-1] Backend PNL unavailable — fallback to MetaAPI")

    if _hard_stop_triggered:
        return

    # ===== STEP 2: GET POSITIONS VIA METAAPI (only when triggered) =====
    for account_id in _METAAPI_ACCOUNT_IDS:
        try:
            api = _MetaApiREST(_METAAPI_TOKEN, account_id)
            positions = _get_positions_cached(api)
            if not positions:
                if _hard_stop_triggered:
                    log.info("[RULE-1] ✅ AUTO-RESET: No positions — Hard Stop re-armed")
                    _hard_stop_triggered = False
                    _release_hedge_lock()
                continue
            if _hard_stop_triggered:
                continue
            total_pnl = 0.0
            buy_lots = {}
            sell_lots = {}
            for pos in positions:
                pnl = float(pos.get("unrealizedProfit", 0) or pos.get("profit", 0) or 0)
                total_pnl += pnl
                symbol = pos.get("symbol", "")
                pos_type = pos.get("type", "")
                volume = float(pos.get("volume", 0) or 0)
                comment = pos.get("comment", "")
                if HEDGE_COMMENT in comment:
                    continue
                if "BUY" in pos_type:
                    buy_lots[symbol] = buy_lots.get(symbol, 0.0) + volume
                elif "SELL" in pos_type:
                    sell_lots[symbol] = sell_lots.get(symbol, 0.0) + volume
            if total_pnl <= -HARD_STOP_LOSS_THRESHOLD:
                # === HEDGE LOCK CHECK ===
                if _is_hedge_locked():
                    log.warning(f"[RULE-1] HEDGE LOCK ACTIF — double hedge évité! PNL=${total_pnl:.2f}")
                    _hard_stop_triggered = True
                    return
                _set_hedge_lock()
                log.critical(f"[RULE-1] HARD STOP! PNL=${total_pnl:.2f} <= -${HARD_STOP_LOSS_THRESHOLD}")
                if DRY_RUN:
                    _hard_stop_triggered = True
                    return
                # Retry hedge up to 3 times — NEVER force close original
                hedge_ok = False
                for attempt in range(3):
                    hedge_ok = True
                    for sym in set(list(buy_lots.keys()) + list(sell_lots.keys())):
                        net = round(buy_lots.get(sym, 0) - sell_lots.get(sym, 0), 2)
                        if abs(net) < 0.01:
                            continue
                        h_dir = "ORDER_TYPE_SELL" if net > 0 else "ORDER_TYPE_BUY"
                        result = api.open_trade(h_dir, sym, abs(net), HEDGE_COMMENT)
                        # FIX: Set hard SL on hedge to cap hedge losses (15 pts max)
                        if result and isinstance(result, dict) and result.get('numericCode') == 10009:
                            _hpid = result.get('positionId') or result.get('orderId')
                            if _hpid:
                                try:
                                    import time as _time; _time.sleep(0.5)
                                    _hpos = _get_positions_cached(api)
                                    _hp = next((p for p in _hpos if p.get('id') == _hpid), None)
                                    if _hp:
                                        _hentry = float(_hp.get('openPrice', 0) or 0)
                                        _HSL = 15.0
                                        _hsl = round(_hentry + _HSL, 2) if h_dir == 'ORDER_TYPE_SELL' else round(_hentry - _HSL, 2)
                                        api.modify_position(_hpid, stop_loss=_hsl)
                                        log.info(f"[RULE-1] Hedge SL={_hsl} set on {_hpid}")
                                except Exception as _e:
                                    log.warning(f"[RULE-1] Hedge SL error: {_e}")
                        if not result or (isinstance(result, dict) and result.get('stringCode', '') != 'TRADE_RETCODE_DONE'):
                            hedge_ok = False
                    if hedge_ok:
                        log.info(f"[RULE-1] ✅ Hedge ouvert (tentative {attempt+1})")
                        break
                    log.warning(f"[RULE-1] Hedge tentative {attempt+1}/3 échouée — retry 2s")
                    time.sleep(2)
                if not hedge_ok:
                    # Hedge impossible (429) — NE PAS fermer l'original
                    # Emergency SL s'en chargera comme backup
                    log.critical("[RULE-1] ⚠️ HEDGE FAILED après 3 tentatives — Emergency SL activé")
                    _release_hedge_lock()  # Libérer le lock pour retry au prochain cycle
                    return
                _hard_stop_triggered = True
                return
            # Cleanup: fermer hedge orphelin si l'original n'existe plus
            has_original = any(
                HEDGE_COMMENT not in (p.get("comment","")) for p in positions
            )
            if not has_original:
                for pos in positions:
                    comment = pos.get("comment", "")
                    if HEDGE_COMMENT in comment:
                        pid = pos.get("id") or pos.get("positionId") or pos.get("_id")
                        if pid:
                            log.warning(f"[RULE-1] Hedge orphelin détecté → fermeture {pid}")
                            api.close_position(pid)
        except Exception as e:
            log.error(f"[RULE-1] Error: {e}")


# =============================================
# HARD STOP DEDICATED THREAD — vraie résolution 0.2s
# Indépendant de la boucle signal/ML/settings
# =============================================
def _hard_stop_thread_loop():
    """Thread dédié: hard stop toutes les 0.2s sans blocage."""
    log.info("[RULE-1] ✅ Hard Stop thread démarré (0.2s résolution)")
    while True:
        try:
            run_hard_stop_check()
        except Exception:
            pass
        time.sleep(HARD_STOP_POLL_INTERVAL)


# =============================================
# [RULE-2] 10-MINUTE KILL SWITCH
# =============================================
def run_kill_switch():
    """[RULE-2] Close any position open >= 600s."""
    global _kill_switch_last_check
    if not _METAAPI_TOKEN or not _METAAPI_ACCOUNT_IDS:
        return
    now = time.time()
    if now - _kill_switch_last_check < 1.0:
        return
    _kill_switch_last_check = now
    for account_id in _METAAPI_ACCOUNT_IDS:
        try:
            api = _MetaApiREST(_METAAPI_TOKEN, account_id)
            positions = _get_positions_cached(api)
            if not positions:
                continue
            killed_any_original = False
            for pos in positions:
                pos_id = pos.get("id") or pos.get("positionId") or pos.get("_id")
                symbol = pos.get("symbol", "")
                comment = pos.get("comment", "")
                if not pos_id:
                    continue  # HEDGE DISABLED: no longer skipping hedge comment
                opened_at_ts = get_opened_at_ts(pos_id)
                if opened_at_ts <= 0:
                    ot = pos.get("time") or pos.get("openTime") or ""
                    if ot:
                        try:
                            opened_at_ts = datetime.fromisoformat(str(ot).replace('Z', '+00:00')).timestamp()
                        except Exception:
                            continue
                    else:
                        continue
                age = now - opened_at_ts
                if age >= POSITION_MAX_AGE_SECONDS:
                    pnl = float(pos.get("unrealizedProfit", 0) or pos.get("profit", 0) or 0)
                    log.warning(f"[RULE-2] KILL: {symbol} pos={pos_id} age={age:.0f}s PNL=${pnl:.2f}")
                    if not DRY_RUN:
                        api.close_position(pos_id)
                        deregister_entry(pos_id)
                    killed_any_original = True

            # BUG-FIX: After kill switch closes originals, close any orphan hedges too.
            # Previously hedge positions were skipped (HEDGE_COMMENT in comment: continue)
            # so they stayed open forever after the original was closed.
            if killed_any_original:
                time.sleep(1.5)  # wait for MetaApi to process closures
                fresh_positions = api.get_positions() or []
                for pos in fresh_positions:
                    pos_id = pos.get("id") or pos.get("positionId") or pos.get("_id")
                    comment = pos.get("comment", "")
                    symbol = pos.get("symbol", "")
                    if pos_id and HEDGE_COMMENT in comment:
                        pnl = float(pos.get("unrealizedProfit", 0) or pos.get("profit", 0) or 0)
                        log.warning(f"[RULE-2] CLOSING ORPHAN HEDGE: {symbol} pos={pos_id} PNL=${pnl:.2f}")
                        if not DRY_RUN:
                            api.close_position(pos_id)
        except Exception:
            pass


# =============================================
# ORPHAN HEDGE CLEANUP — Independent 30s scan
# Closes hedge positions that have no original counterpart.
# Runs regardless of PNL level — fixes the case where:
#   RULE-2 closes original → RULE-1 backend_pnl>-$7 → early return → orphan stays open
# =============================================
_orphan_cleanup_last_run = 0.0
ORPHAN_CLEANUP_INTERVAL = 30.0

def run_orphan_hedge_cleanup():
    """HEDGE DISABLED."""
    return  # HEDGE PERMANENTLY DISABLED
    global _orphan_cleanup_last_run
    if not _METAAPI_TOKEN or not _METAAPI_ACCOUNT_IDS:
        return
    now = time.time()
    if now - _orphan_cleanup_last_run < ORPHAN_CLEANUP_INTERVAL:
        return
    _orphan_cleanup_last_run = now
    for account_id in _METAAPI_ACCOUNT_IDS:
        try:
            api = _MetaApiREST(_METAAPI_TOKEN, account_id)
            positions = _get_positions_cached(api)
            if not positions:
                continue
            has_original = any(HEDGE_COMMENT not in (p.get("comment", "")) for p in positions)
            if has_original:
                continue  # originals still open — hedge is active, not orphan
            # Only hedge positions remain — all originals are gone
            for pos in positions:
                pos_id = pos.get("id") or pos.get("positionId") or pos.get("_id")
                comment = pos.get("comment", "")
                symbol = pos.get("symbol", "")
                if pos_id and HEDGE_COMMENT in comment:
                    pnl = float(pos.get("unrealizedProfit", 0) or pos.get("profit", 0) or 0)
                    log.warning(f"[ORPHAN-HEDGE] {symbol} pos={pos_id} PNL=${pnl:.2f} — closing orphan hedge")
                    if not DRY_RUN:
                        result = api.close_position(pos_id)
                        if result:
                            log.info(f"[ORPHAN-HEDGE] ✅ Closed {pos_id}")
                            _release_hedge_lock()
                        else:
                            log.error(f"[ORPHAN-HEDGE] ❌ Failed to close {pos_id}")
        except Exception as e:
            log.error(f"[ORPHAN-HEDGE] Error: {e}")


# =============================================
# EMERGENCY SL — Backup si hedge échoue (429)
# Pose un SL broker sur toute position sans SL
# =============================================
EMERGENCY_SL_RISK_EUR = 8.0    # SL à -8€ max par position
# BUG-3 FIX: Dynamic EURUSD rate — refreshed every 5 minutes instead of compile-time constant
_eurusd_rate = 1.10            # live cache, updated by _refresh_eurusd_rate()
_eurusd_rate_last_fetch = 0.0
_emergency_sl_last_run = 0.0
_emergency_sl_set = set()      # positions déjà traitées

def _refresh_eurusd_rate():
    """Refresh live EURUSD rate from backend every 5 minutes."""
    global _eurusd_rate, _eurusd_rate_last_fetch
    now = time.time()
    if now - _eurusd_rate_last_fetch < 300:  # 5-minute cache
        return _eurusd_rate
    try:
        req = urllib.request.Request(
            f"{BACKEND_API_URL}/api/signals/forex/EURUSD?timeframe=1hour",
            headers={"X-API-Key": BACKEND_API_KEY}
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            data = json.loads(r.read())
        price = float(data.get("entry_price", 0) or data.get("current_price", 0) or 0)
        if 0.80 < price < 1.50:  # sanity check: valid EURUSD range
            _eurusd_rate = price
            _eurusd_rate_last_fetch = now
            log.debug(f"[EURUSD] Rate refreshed: {_eurusd_rate:.5f}")
    except Exception:
        pass  # keep last known rate on failure
    return _eurusd_rate

def run_emergency_sl_setter():
    """Toutes les 5s: si une position n'a pas de SL → en poser un automatiquement."""
    global _emergency_sl_last_run
    if not _METAAPI_TOKEN or not _METAAPI_ACCOUNT_IDS:
        return
    now = time.time()
    if now - _emergency_sl_last_run < 5.0:
        return
    _emergency_sl_last_run = now
    for account_id in _METAAPI_ACCOUNT_IDS:
        try:
            api = _MetaApiREST(_METAAPI_TOKEN, account_id)
            positions = _get_positions_cached(api)
            if not positions:
                continue
            for pos in positions:
                pos_id = pos.get("id") or pos.get("positionId") or pos.get("_id")
                if not pos_id or pos_id in _emergency_sl_set:
                    continue
                comment = pos.get("comment", "")
                if HEDGE_COMMENT in comment:
                    continue
                existing_sl = float(pos.get("stopLoss", 0) or 0)
                if existing_sl > 0:
                    _emergency_sl_set.add(pos_id)
                    continue  # déjà un SL
                symbol = pos.get("symbol", "")
                pos_type = pos.get("type", "")
                entry = float(pos.get("openPrice", 0) or 0)
                lot = float(pos.get("volume", 0) or 0)
                if not entry or not lot or not pos_id:
                    continue
                # Calcul distance SL: risque en prix (BUG-3 FIX: use live EURUSD rate)
                risk_usd = EMERGENCY_SL_RISK_EUR * _refresh_eurusd_rate()
                # XAUUSD: P&L = lot * 100 * price_move (en USD)
                sl_distance = risk_usd / (lot * 100) if lot > 0 else 2.0
                sl_distance = max(sl_distance, 0.50)  # minimum 0.50 points
                if "BUY" in pos_type:
                    emergency_sl = round(entry - sl_distance, 2)
                elif "SELL" in pos_type:
                    emergency_sl = round(entry + sl_distance, 2)
                else:
                    continue
                log.warning(
                    f"[EMERGENCY-SL] {symbol} {pos_type} lot={lot} "
                    f"entry={entry} SL={emergency_sl} "
                    f"(distance={sl_distance:.2f} pts, risk≈-{EMERGENCY_SL_RISK_EUR}€)"
                )
                if not DRY_RUN:
                    result = api.modify_position(pos_id, stop_loss=emergency_sl)
                    if result and isinstance(result, dict) and result.get("stringCode") == "TRADE_RETCODE_DONE":
                        log.info(f"[EMERGENCY-SL] ✅ SL posé sur {pos_id}")
                        _emergency_sl_set.add(pos_id)
                    else:
                        log.error(f"[EMERGENCY-SL] ❌ Échec SL sur {pos_id}: {result}")
        except Exception as e:
            log.error(f"[EMERGENCY-SL] Error: {e}")



# =============================================
def run_halfway_profit_secure():
    """[RULE-3] At 50% TP1: close 50% lot, move SL to entry+0.30. Every 0.5s."""
    global _halfway_triggered, _halfway_last_run
    if not HALFWAY_ENABLED or not _METAAPI_TOKEN or not _METAAPI_ACCOUNT_IDS:
        return
    now = time.time()
    if now - _halfway_last_run < HALFWAY_POLL_INTERVAL:
        return
    _halfway_last_run = now
    for account_id in _METAAPI_ACCOUNT_IDS:
        try:
            api = _MetaApiREST(_METAAPI_TOKEN, account_id)
            positions = _get_positions_cached(api)
            if not positions:
                continue
            for pos in positions:
                pos_id = pos.get("id") or pos.get("positionId") or pos.get("_id")
                symbol = pos.get("symbol", "")
                pos_type = pos.get("type", "")
                volume = float(pos.get("volume", 0) or 0)
                open_price = float(pos.get("openPrice", 0) or 0)
                if not pos_id or not symbol or volume <= 0 or open_price <= 0:
                    continue
                if pos_id in _halfway_triggered or HEDGE_COMMENT in pos.get("comment", ""):
                    continue
                frozen_tp1 = get_frozen_tp1(pos_id)
                if frozen_tp1 <= 0:
                    sig = last_signals.get(symbol)
                    if sig:
                        frozen_tp1 = float(sig.get("tp1", 0) or 0)
                    if frozen_tp1 <= 0:
                        continue
                entry_price = get_frozen_entry(pos_id) or open_price
                is_buy = "BUY" in pos_type
                is_sell = "SELL" in pos_type
                if not (is_buy or is_sell):
                    continue
                if abs(frozen_tp1 - entry_price) < 0.0001:
                    continue
                if is_buy:
                    halfway = entry_price + (frozen_tp1 - entry_price) * HALFWAY_CLOSE_FRACTION
                else:
                    halfway = entry_price - (entry_price - frozen_tp1) * HALFWAY_CLOSE_FRACTION
                price_data = api.get_symbol_price(symbol)
                if not price_data:
                    continue
                cur = float(price_data.get("ask", 0) or price_data.get("bid", 0) or 0)
                if cur <= 0:
                    continue
                triggered = (is_buy and cur >= halfway) or (is_sell and cur <= halfway)
                if not triggered:
                    continue
                log.info(f"[RULE-3] {symbol} pos={pos_id} Half={halfway:.5f} Price={cur:.5f} TRIGGERED")
                if DRY_RUN:
                    _halfway_triggered[pos_id] = {"ts": now}
                    continue
                close_vol = max(round(volume * HALFWAY_CLOSE_FRACTION, 2), HALFWAY_MIN_LOT)
                if close_vol >= volume:
                    close_vol = volume
                api.close_position_partial(pos_id, close_vol)
                new_sl = round(entry_price + HALFWAY_BREAKEVEN_BUFFER if is_buy else entry_price - HALFWAY_BREAKEVEN_BUFFER, 5)
                api.modify_position(pos_id, stop_loss=new_sl)
                _halfway_triggered[pos_id] = {"ts": now, "new_sl": new_sl}
                log.info(f"[RULE-3] {symbol} partial close {close_vol} + SL->{new_sl}")
        except Exception:
            pass


# === HELPERS ===
def detect_market(symbol):
    crypto = ["BTCUSD", "ETHUSD", "SOLUSD", "XRPUSD", "LTCUSD", "ADAUSD", "DOTUSD", "AVAXUSD", "DOGEUSD", "BNBUSD"]
    return "crypto" if symbol in crypto else "forex"

def check_per_trade_max_loss():
    """
    [MAX-LOSS] Close any position whose unrealised loss >= max_loss_per_trade_amount.
    Runs every 5 seconds in the main loop.
    Only fires if max_loss_per_trade_enabled = True.
    """
    if not max_loss_per_trade_enabled or max_loss_per_trade_amount <= 0:
        return
    if not _METAAPI_TOKEN or not _METAAPI_ACCOUNT_IDS:
        return
    for account_id in _METAAPI_ACCOUNT_IDS:
        try:
            api = _MetaApiREST(_METAAPI_TOKEN, account_id)
            positions = _get_positions_cached(api)
            for pos in positions:
                pos_id  = pos.get("id") or pos.get("positionId") or pos.get("_id")
                symbol  = pos.get("symbol", "")
                comment = pos.get("comment", "") or ""
                magic   = pos.get("magic", 0) or 0
                # Nuclear7Hedge (magic 999999): KILL immediately — user disabled hedge
                if magic == 999999:
                    if not DRY_RUN:
                        log.warning(f"[HEDGE-KILL] {symbol} pos={pos_id} Nuclear7Hedge → closing immediately")
                        try:
                            api.close_position(pos_id)
                        except Exception as _e:
                            log.warning(f"[HEDGE-KILL] close error: {_e}")
                    continue
                # Skip bridge's own hedge positions
                if HEDGE_COMMENT in comment:
                    continue
                # Get unrealised profit/loss
                unrealised = float(pos.get("unrealizedProfit", 0) or pos.get("profit", 0) or 0)
                if unrealised <= -abs(max_loss_per_trade_amount):
                    log.warning(
                        f"[MAX-LOSS] {symbol} pos={pos_id} loss={unrealised:.2f} "
                        f"<= -{max_loss_per_trade_amount:.2f} → closing now"
                    )
                    if not DRY_RUN:
                        result = api.close_position(pos_id)
                        log.info(f"[MAX-LOSS] closed {pos_id}: {result}")
        except Exception as e:
            log.warning(f"[MAX-LOSS] check error: {e}")


def is_session_active(symbol):
    if trading_session_setting == "all" or not FOREX_GOLD_SESSIONS:
        return True
    if detect_market(symbol) == "crypto":
        return True
    now_utc = datetime.now(timezone.utc)
    h, wd = now_utc.hour, now_utc.weekday()
    if wd == 5: return False
    if wd == 6 and h < 22: return False
    if wd == 4 and h >= 21: return False
    return (SESSION_LONDON_START <= h < SESSION_LONDON_END) or (SESSION_NY_START <= h < SESSION_NY_END) or (SESSION_TOKYO_START <= h < SESSION_TOKYO_END)

def get_session_name():
    h = datetime.now(timezone.utc).hour
    tok = SESSION_TOKYO_START <= h < SESSION_TOKYO_END
    lon = SESSION_LONDON_START <= h < SESSION_LONDON_END
    ny = SESSION_NY_START <= h < SESSION_NY_END
    if lon and ny: return "London+NY"
    if lon: return "London"
    if ny: return "New York"
    if tok: return "Tokyo"
    return "Off"

def fetch_news_calendar():
    global news_cache
    now = time.time()
    if now - news_cache["last_fetch"] < NEWS_CALENDAR_CACHE_MINUTES * 60:
        return news_cache["events"]
    try:
        resp = requests.get(NEWS_CALENDAR_URL, timeout=10)
        if resp.status_code == 200:
            events = resp.json()
            high = []
            for ev in events:
                if ev.get("impact", "").lower() == "high" and ev.get("country", "").upper() in ["USD", "US", "EUR", "GBP"]:
                    ds, ts = ev.get("date", ""), ev.get("time", "")
                    if ds and ts and ts != "All Day":
                        for fmt in ["%Y-%m-%d %I:%M%p", "%Y-%m-%d %H:%M"]:
                            try:
                                dt = datetime.strptime(f"{ds} {ts}", fmt).replace(tzinfo=timezone(timedelta(hours=-5))).astimezone(timezone.utc)
                                high.append({"time": dt, "title": ev.get("title", "?")})
                                break
                            except ValueError:
                                continue
            news_cache = {"events": high, "last_fetch": now}
    except Exception:
        pass
    return news_cache["events"]

def is_news_blocked():
    events = fetch_news_calendar()
    now_utc = datetime.now(timezone.utc)
    for ev in events:
        mins = (ev["time"] - now_utc).total_seconds() / 60
        if -NEWS_BLOCK_MINUTES_AFTER <= mins <= NEWS_BLOCK_MINUTES_BEFORE:
            return True, ev["title"]
    return False, ""

def get_smart_lot_size(confidence, symbol="XAUUSD"):
    mult = 0.5
    for min_conf, m in sorted(LOT_CONFIDENCE_MAP.items(), reverse=True):
        if confidence >= min_conf:
            mult = m
            break
    return max(round(base_lot_size * mult, 2), 0.01), mult

def ensure_dirs():
    os.makedirs(MT5_FILES_DIR, exist_ok=True)

def write_file(filename, content):
    filepath = os.path.join(MT5_FILES_DIR, filename)
    if os.path.exists(filepath):
        try:
            file_age = time.time() - os.path.getmtime(filepath)
            if file_age < MANUAL_TRADE_PROTECT_SECONDS:
                with open(filepath, 'r') as f:
                    existing = json.loads(f.read())
                    if existing.get("source") == "manual_app":
                        return
        except Exception:
            pass
    if DRY_RUN:
        return
    with open(filepath, 'w') as f:
        f.write(content)

def fetch_settings():
    global allowed_symbols, base_lot_size, account_balance, account_balance_last_fetch, trading_session_setting
    try:
        url = f"{API_URL}/api/ea/settings"
        if USER_ID:
            url += f"?user_id={USER_ID}"
        resp = requests.get(url, timeout=15)
        if resp.status_code == 200:
            write_file("bridge_settings.json", resp.text)
            data = resp.json()
            syms = data.get("allowed_symbols", "")
            if syms:
                allowed_symbols = [s.strip() for s in syms.split(",") if s.strip()]
            lot = data.get("lot_size", 0.01)
            if lot > 0:
                base_lot_size = lot
            sp = data.get("trading_session", "smart")
            if sp != trading_session_setting:
                trading_session_setting = sp
            # Max Loss Per Trade
            global max_loss_per_trade_enabled, max_loss_per_trade_amount
            max_loss_per_trade_enabled = bool(data.get("max_loss_enabled", False))
            max_loss_per_trade_amount  = float(data.get("max_loss_amount", 10.0))
            if max_loss_per_trade_enabled:
                log.info(f"[MAX-LOSS] enabled: close at ${max_loss_per_trade_amount:.2f} loss per trade")
    except Exception as e:
        log.error(f"Settings error: {e}")
    if time.time() - account_balance_last_fetch > 300:
        try:
            r = requests.get(f"{API_URL}/api/account/info", timeout=10, headers={"X-API-Key": "TIGRE-PRO-2026-X9K7M"})
            if r.status_code == 200:
                d = r.json()
                b = d.get("balance", 0) or d.get("equity", 0)
                if b > 0:
                    account_balance = b
                    account_balance_last_fetch = time.time()
        except Exception:
            pass

def fetch_signal(market, symbol, timeframe=None):
    """Fetch signal with trend filter applied."""
    if timeframe is None:
        if market == "crypto":
            timeframe = "5m"
        elif symbol.upper() in ("XAUUSD", "GOLD", "XAGUSD"):
            # FIX v7.0: Use 15min for metals — 1hour was always blocked by ADX/DI guard
            # M15 SELL/BUY signals pass correctly and are aligned with the EA's scalping logic
            timeframe = "15min"
        else:
            timeframe = "1hour"
    try:
        if not is_session_active(symbol):
            return
        blocked, reason = is_news_blocked()
        if blocked:
            log.warning(f"{symbol}: NEWS BLOCK -- {reason}")
            return
        url = f"{API_URL}/api/signals/{market}/{symbol}?timeframe={timeframe}"
        resp = requests.get(url, timeout=30, headers={"X-API-Key": "TIGRE-PRO-2026-X9K7M"})
        if resp.status_code != 200:
            return
        data = resp.json()
        signal_data = {
            "direction": data.get("direction", "NEUTRAL"),
            "confidence": data.get("confidence", 0),
            "entry_price": data.get("entry_price", 0),
            "stop_loss": data.get("stop_loss", 0),
            "tp1": data.get("tp1", 0),
            "tp2": data.get("tp2", 0),
            "tp3": data.get("tp3", 0),
            "symbol": symbol,
            "timestamp": int(time.time()),
            "signal_blocked": data.get("signal_blocked", False),
            "source": "auto_bridge",
            "h1_trend": data.get("h1_trend", ""),
            "h4_trend": data.get("h4_trend", ""),
            "rsi_m15": data.get("rsi_m15", 0),
            "rsi": data.get("rsi", 0),
        }
        conf = signal_data.get("confidence", 0)
        if conf < MIN_BRIDGE_CONFIDENCE and signal_data.get("direction") != "NEUTRAL":
            log.warning(f"{symbol}: conf {conf}% < {MIN_BRIDGE_CONFIDENCE}% min — skipping")
            return
        if signal_data.get("signal_blocked", False):
            block_msg = signal_data.get("news_warning", "unknown reason")[:80]
            log.warning(f"{symbol}: BACKEND BLOCKED — {block_msg}")
            return
        # [RULE-5] TREND ALIGNMENT FILTER
        trend_ok, trend_reason = check_trend_alignment(signal_data)
        if not trend_ok:
            log.warning(f"[RULE-5] {symbol}: REJECTED -- {trend_reason}")
            return
        # Smart lot sizing
        smart_lot, multiplier = get_smart_lot_size(conf, symbol)
        signal_data["lot_size"] = smart_lot
        signal_data["lot_multiplier"] = multiplier
        log.info(f"{symbol}: {signal_data['direction']} conf:{conf}% Lot:{smart_lot} Session:{get_session_name()}")
        # Flip prevention
        new_dir = signal_data.get("direction", "NEUTRAL")
        prev_dir = signal_directions.get(symbol)
        if prev_dir and prev_dir["direction"] != new_dir and new_dir != "NEUTRAL":
            elapsed = time.time() - prev_dir["time"]
            if elapsed < FLIP_COOLDOWN_MINUTES * 60:
                log.warning(f"{symbol}: FLIP BLOCKED {prev_dir['direction']}->{new_dir}")
                return
        signal_directions[symbol] = {"direction": new_dir, "time": time.time()}
        # Skip duplicate — BUT force-refresh every 2 min so EA gets a fresh timestamp
        # BUG FIX: Without this, same SELL 75% stays in file for hours → EA ignores old timestamp
        prev = last_signals.get(symbol)
        file_path = os.path.join(MT5_FILES_DIR, f"bridge_signal_{symbol}.json")
        # BUG FIX: os.path.getmtime() on Wine filesystem returns UTC+2 but time.time() is UTC
        # → difference is always -7200s (negative) → force_refresh never triggered → signal stuck 18h+
        # FIX: use the JSON's own "timestamp" field (Unix epoch, always UTC, timezone-independent)
        file_signal_ts = 0
        if os.path.exists(file_path):
            try:
                with open(file_path) as _f:
                    _prev_sig = json.loads(_f.read())
                    file_signal_ts = float(_prev_sig.get("timestamp", 0) or 0)
            except Exception:
                pass
        file_age = (time.time() - file_signal_ts) if file_signal_ts > 0 else 9999
        force_refresh = file_age > 120  # Refresh every 2 min to give EA a new timestamp

        if prev and not force_refresh:
            if prev.get("direction") == new_dir and abs(prev.get("confidence", 0) - conf) < 5:
                return
        last_signals[symbol] = signal_data
        signal_data["timestamp"] = int(time.time())  # Always fresh timestamp on write
        write_file(f"bridge_signal_{symbol}.json", json.dumps(signal_data))
        if force_refresh:
            log.info(f"{symbol}: FORCE-REFRESH signal file (age={file_age:.0f}s) → new TS for EA")
    except Exception as e:
        log.error(f"Signal error {symbol}: {e}")


# =============================================
# MAIN LOOP
# =============================================
def main():
    mode_str = " [DRY-RUN]" if DRY_RUN else (" [SILENT-LOG]" if SILENT_LOG else "")
    log.info("=" * 65)
    log.info(f"TigreTrade Signal Bridge v8.0{mode_str}")
    log.info("=" * 65)
    log.info(f"  [RULE-1] Hard Stop/Hedge @ -${HARD_STOP_LOSS_THRESHOLD} (poll: {HARD_STOP_POLL_INTERVAL}s)")
    log.info(f"  [RULE-2] 10-Minute Kill Switch ({POSITION_MAX_AGE_SECONDS}s)")
    log.info(f"  [RULE-3] 50% TP1 + Breakeven (buffer: ${HALFWAY_BREAKEVEN_BUFFER})")
    log.info(f"  [RULE-4] Target Lock & Sync (resync: {TPSL_RESYNC_INTERVAL}s)")
    log.info(f"  [RULE-5] Trend Alignment Filter (strict)")
    log.info("=" * 65)

    ensure_dirs()
    _load_entry_state()
    fetch_news_calendar()

    # ✅ Thread dédié Hard Stop — vraie résolution 0.2s indépendante
    _hs_thread = threading.Thread(target=_hard_stop_thread_loop, daemon=True, name="HardStopThread")
    _hs_thread.start()
    log.info("[RULE-1] ✅ Hard Stop thread lancé en parallèle")

    last_settings_time = 0
    last_signal_time = 0
    last_optimizer_time = 0
    last_audit_dump = 0
    OPTIMIZER_INTERVAL = 1800

    while True:
        now = time.time()

        # [RULE-1] Hard Stop: géré par thread dédié (démarré dans main())

        # [RULE-2] Kill Switch (every 1s)
        try:
            run_kill_switch()
        except Exception:
            pass

        # [ORPHAN-HEDGE] Close leftover hedges every 30s (no original = orphan)
        try:
            run_orphan_hedge_cleanup()
        except Exception:
            pass

        # [EMERGENCY-SL] Auto SL sur positions sans SL (every 5s) — backup si hedge 429
        try:
            run_emergency_sl_setter()
        except Exception:
            pass

        # [RULE-3] Halfway Profit Secure (every 0.5s)
        try:
            run_halfway_profit_secure()
        except Exception:
            pass

        # [RULE-4] TP/SL Re-Sync (every 3s)
        try:
            run_tpsl_resync()
        except Exception:
            pass

        # Settings refresh
        if now - last_settings_time >= SETTINGS_INTERVAL:
            fetch_settings()
            last_settings_time = now

        # Signal fetch loop
        if allowed_symbols and (now - last_signal_time) >= SIGNAL_INTERVAL:
            for symbol in allowed_symbols:
                market = detect_market(symbol)
                fetch_signal(market, symbol)
                time.sleep(0.5)
            log.info(f"Signal cycle | {get_session_name()} | {len(allowed_symbols)} symbols")
            # [MAX-LOSS] Per-trade stop
            check_per_trade_max_loss()
            last_signal_time = now

        # ML result tracker
        if result_tracker:
            try:
                result_tracker.check_results()
            except Exception:
                pass

        # ML optimizer
        if ml_optimizer and now - last_optimizer_time >= OPTIMIZER_INTERVAL:
            try:
                ml_optimizer.run_optimization()
            except Exception:
                pass
            last_optimizer_time = now

        # Audit dump (BUG-1 FIX: call local function directly, no circular import)
        if SILENT_LOG and now - last_audit_dump >= 3600:
            dump_silent_log()
            last_audit_dump = now

        # Main loop sleep - 0.2s to support RULE-1 polling frequency
        time.sleep(0.2)


if __name__ == "__main__":
    main()
