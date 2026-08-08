#!/usr/bin/env python3
"""
TigreTrade Signal Bridge v8.1 -- Professional Unified Trading System
STRICT RULES: [1] Hard Stop@-$7 [2] 15min Kill [3] 50%TP1+BE [4] Target Lock [5] Trend Filter [6] Session Quality Filter
"""
import requests, json, time, os, sys, logging, ssl, urllib.request, urllib.error, argparse, threading
from datetime import datetime, timezone, timedelta
from collections import deque

_arg_parser = argparse.ArgumentParser(description="TigreTrade Signal Bridge v8.0")
_arg_parser.add_argument("--dry-run", action="store_true")
_arg_parser.add_argument("--silent-log", action="store_true")
_args, _ = _arg_parser.parse_known_args()
RUNTIME_MODE = os.getenv("RUNTIME_MODE", "SHADOW").upper()
DRY_RUN = _args.dry_run or os.getenv("DRY_RUN", "0") == "1" or (RUNTIME_MODE == "SHADOW")
BROKER_EXECUTION_ENABLED = not DRY_RUN
SILENT_LOG = _args.silent_log or os.getenv("SILENT_LOG", "0") == "1"

class ShadowExecutionBlocked(Exception):
    """Raised when broker order execution is attempted in SHADOW mode."""
    pass

def send_broker_order(order_dict):
    """Execution hard guard function enforcing SHADOW protection."""
    if RUNTIME_MODE == "SHADOW" or not BROKER_EXECUTION_ENABLED:
        raise ShadowExecutionBlocked("Broker order rejected by execution hard guard in SHADOW mode")
    return True

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")
logging.info(
    f"🛡️ [EXECUTION HARD GUARD] RUNTIME_MODE={RUNTIME_MODE} | "
    f"DRY_RUN={DRY_RUN} | BROKER_EXECUTION_ENABLED={BROKER_EXECUTION_ENABLED} | "
    f"Execution hard guard active: {'SAFE (NO BROKER DEALS)' if not BROKER_EXECUTION_ENABLED else 'LIVE BROKER DEALS'}"
)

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
HARD_STOP_LOSS_THRESHOLD = 7.00  # Log-only threshold — NO hedge opened
HARD_STOP_POLL_INTERVAL = 30.0   # Check every 30s (log only, no action needed)
POSITION_MAX_AGE_SECONDS = 900   # [v8.1 FIX] Raised 600→900s (15min) — was closing too early before TP hit
HALFWAY_ENABLED = False
HALFWAY_CLOSE_FRACTION = 0.5
HALFWAY_BREAKEVEN_BUFFER = 0.30
HALFWAY_BREAKEVEN_BUFFER_XAUUSD = 0.30
HALFWAY_MIN_LOT = 0.01
HALFWAY_POLL_INTERVAL = 0.5
TPSL_RESYNC_INTERVAL = 5
TPSL_RESYNC_ENABLED = True
TREND_FILTER_ENABLED = True
COUNTER_TREND_MIN_CONFIDENCE = 90
COUNTER_TREND_RSI_M15_OVERBOUGHT = 70
SAFETY_STOP_ENABLED = True
PRICE_FEED_TIMEOUT_SECONDS = 10
FLIP_COOLDOWN_MINUTES = 15

# === FAST SCALPING MODE CONFIG ===
FAST_SCALPING_ENABLED = False
FAST_SCALPING_MODE = 0                  # 0 = Off (Normal Mode — TP/SL only), 1 = Scalp +, 2 = Scalp ++
FAST_SCALPING_BASE_LOSS = 2.50          # Base EUR loss allowed per 0.01 lot (Scalp +)
FAST_SCALPING_BASE_PROFIT = 2.50        # Base EUR target profit per 0.01 lot (Scalp + 1:1 R:R ratio)
SCALP_PLUS_PLUS_FLAT_TARGET = 1.70     # Unified Scalp ++ Flat Target (EUR) — ±1.70€

# App UI Overrides
MAX_LOSS_PER_TRADE_ENABLED = False
MAX_LOSS_PER_TRADE_AMOUNT = 5.0

_scalp_peak_pnl = {}
_scalp_last_sl_moved = {}

SETTINGS_INTERVAL = 60
SIGNAL_INTERVAL = 30
MIN_BRIDGE_CONFIDENCE = 55

# [SWING SHADOW LEARNING MODE] — Virtual-only Swing signal evaluation.
# Real MT5 execution stays 100% Scalp-only. Swing signals are fetched on a
# slower cadence (H1 timeframe doesn't need per-second polling) and are
# NEVER written to bridge_signal_{symbol}.json (the file the EA reads to
# place real orders) — they are only logged to the ML trade DB as
# source_type="LIVE_SHADOW" / signal_type="SWING" for gradual, risk-free
# confidence/weight learning.
SWING_SHADOW_ENABLED = True
SWING_SHADOW_INTERVAL = 900          # Evaluate Swing shadow signals every 15 min
SWING_SHADOW_RESOLVE_INTERVAL = 1800  # Resolve pending shadow outcomes every 30 min
# [v8.1] SESSION QUALITY FILTER — ML data shows:
#   London: 60% WR | London+NY: 44% WR | Asian: 37% WR
#   New_York: 18% WR ❌ | After_Hours: 11% WR ❌
# Min confidence is raised in bad sessions to block marginal signals
SESSION_MIN_CONFIDENCE_OVERRIDE = {
    "London": 55,           # Normal — best session
    "London+NY": 60,        # Slightly higher — still good
    "Asian": 62,            # Moderate raise — acceptable
    "New_York": 70,         # High bar — 18% WR requires strong signals only
    "After_Hours": 75,      # Very high bar — 11% WR, almost never trade
    "Off": 75,              # Market closed — block almost everything
}
# BUG-6 FIX: Read USER_ID from environment so multi-user setups use correct settings
USER_ID = os.getenv("TIGRE_USER_ID", "").strip()

# =============================================
# TIMEFRAME MAP — [FIX] Crypto "5m" → "1h"
# Backend /api/signals/crypto route accepts "1h"
# Backend /api/signals/forex  route accepts "15min"
# Old code returned "5m" for all crypto → backend rejected → no crypto signals
# =============================================
TIMEFRAME_MAP = {
    # Forex & Metals — forex route
    "XAUUSD":  "15min",
    "GOLD":    "15min",
    "XAGUSD":  "15min",
    "EURUSD":  "15min",
    "GBPUSD":  "15min",
    "USDJPY":  "15min",
    "USDCHF":  "15min",
    "AUDUSD":  "15min",
    "USDCAD":  "15min",
    "NZDUSD":  "15min",
    "EURGBP":  "15min",
    "EURJPY":  "15min",
    "GBPJPY":  "15min",
    # Crypto — crypto route accepts "1h"
    "BTCUSD":  "1h",
    "BTCUSDT": "1h",
    "ETHUSD":  "1h",
    "ETHUSDT": "1h",
    "XRPUSD":  "1h",
    "XRPUSDT": "1h",
    "SOLUSD":  "1h",
    "SOLUSDT": "1h",
    "BNBUSD":  "1h",
    "LTCUSD":  "1h",
    "ADAUSD":  "1h",
    "DOTUSD":  "1h",
}
_CRYPTO_BASES = ("BTC", "ETH", "XRP", "BNB", "SOL", "ADA", "DOT", "LINK", "LTC", "DOGE", "AVAX")

def get_timeframe_for_symbol(symbol: str) -> str:
    """Return correct timeframe string per symbol.
    Crypto → '1h' (accepted by /api/signals/crypto)
    Forex/Metals → '15min' (accepted by /api/signals/forex)
    """
    sym = symbol.upper()
    if sym in TIMEFRAME_MAP:
        return TIMEFRAME_MAP[sym]
    if any(sym.startswith(c) for c in _CRYPTO_BASES):
        return "1h"   # Crypto default
    return "15min"    # Forex/Metals default

# =============================================
# SIGNAL STATS — track per-cycle activity
# =============================================
_stats = {"received": 0, "skipped_conf": 0, "skipped_blocked": 0,
          "skipped_trend": 0, "skipped_flip": 0, "written": 0}

def _log_stats():
    """Print bridge signal pipeline stats."""
    log.info(
        f"[STATS] cycle → received={_stats['received']} "
        f"written={_stats['written']} "
        f"skip_conf={_stats['skipped_conf']} "
        f"skip_blocked={_stats['skipped_blocked']} "
        f"skip_trend={_stats['skipped_trend']} "
        f"skip_flip={_stats['skipped_flip']}"
    )
    # Reset per cycle
    for k in _stats:
        _stats[k] = 0

def _check_port(host, port) -> bool:
    """Check if a TCP port is open (backend health)."""
    import socket
    try:
        with socket.create_connection((host, port), timeout=2):
            return True
    except OSError:
        return False

def validate_config():
    """Print clear startup warnings for critical misconfigurations."""
    issues = []
    if not USER_ID:
        issues.append(
            "🔴 CRITICAL: TIGRE_USER_ID is not set!\n"
            "   → EA will receive max_trades=0 and WON'T trade.\n"
            "   → Fix: set TIGRE_USER_ID=<your-firebase-uid> in .env or environment"
        )
    host = "127.0.0.1"
    port = 8000
    if not _check_port(host, port):
        issues.append(
            f"🔴 CRITICAL: Backend is NOT running on {host}:{port}!\n"
            "   → Signals cannot be fetched.\n"
            "   → Fix: start the backend first (uvicorn main:app)"
        )
    if issues:
        for issue in issues:
            log.error(issue)
        log.error("Bridge will start but TRADING IS DISABLED until above issues are resolved.")
    else:
        log.info(f"✅ Config OK — USER_ID={'*' * max(1,len(USER_ID)-4) + USER_ID[-4:] if USER_ID else '(empty)'} | Backend {host}:{port} reachable")
MANUAL_TRADE_PROTECT_SECONDS = 120
SESSION_LONDON_START, SESSION_LONDON_END = 7, 16
SESSION_NY_START, SESSION_NY_END = 12, 17  # [v8.1 FIX] NY 12→17 only (peak hours), avoid 17-21 (18% WR)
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
        except urllib.error.HTTPError as e:
            if e.code == 429:
                raise Exception("429 Too Many Requests") from e
            err_body = ""
            try:
                err_body = e.read().decode()
            except Exception:
                pass
            log.error(f"[METAAPI] HTTP {e.code} error on {path}: {err_body or e}")
            return {"error": str(e), "code": e.code, "body": err_body}
        except Exception as e:
            log.error(f"[METAAPI] Request error on {path}: {e}")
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
_scalp_peak_pnl = {}   # {pos_id: max_pnl_seen} — Breakeven tracker for SCALP+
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

def _get_local_mt5_positions():
    """Read positions from local MT5 file (0ms latency, zero API rate limits)."""
    fpath = os.path.join(MT5_FILES_DIR, "mt5_positions.json")
    if not os.path.exists(fpath):
        return None
    age = time.time() - os.path.getmtime(fpath)
    if age > 10:
        return None
    for attempt in range(3):
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                content = f.read()
            if not content.strip():
                time.sleep(0.02)
                continue
            data = json.loads(content)
            pos_list = data.get("positions", [])
            normalized = []
            for p in pos_list:
                ticket = str(p.get("ticket") or p.get("id") or p.get("positionId") or "")
                ptype = str(p.get("type", "")).upper()
                pos_type = "POSITION_TYPE_BUY" if "BUY" in ptype else ("POSITION_TYPE_SELL" if "SELL" in ptype else ptype)
                pnl = float(p.get("profit", 0) or p.get("unrealizedProfit", 0) or 0)
                norm = {
                    "id": ticket,
                    "positionId": ticket,
                    "_id": ticket,
                    "symbol": p.get("symbol", ""),
                    "type": pos_type,
                    "volume": float(p.get("lots", 0) or p.get("volume", 0) or 0),
                    "openPrice": float(p.get("open_price", 0) or p.get("openPrice", 0) or 0),
                    "profit": pnl,
                    "unrealizedProfit": pnl,
                    "stopLoss": float(p.get("sl", 0) or p.get("stopLoss", 0) or 0),
                    "takeProfit": float(p.get("tp", 0) or p.get("takeProfit", 0) or 0),
                    "magic": int(p.get("magic", 0) or 0),
                    "comment": str(p.get("comment", "") or ""),
                }
                normalized.append(norm)
            update_price_feed_heartbeat()
            return normalized
        except Exception:
            if attempt < 2:
                time.sleep(0.02)
            else:
                pass
    return None

def _get_positions_cached(api=None):
    """Zero-latency position reader: local MT5 file first, MetaAPI fallback."""
    local_pos = _get_local_mt5_positions()
    if local_pos is not None:
        return local_pos

    if not api:
        return []
    now = time.time()
    aid = getattr(api, "account_id", "default")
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
        if data is None:
            data = []
    except Exception as e:
        if '429' in str(e):
            _rate_limit_backoff[aid] = now + 3
            log.warning(f"[CACHE] MetaAPI 429 — backoff 3s")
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

def register_entry(pos_id, symbol, direction, entry_price, tp1, stop_loss, lot, tp2=0, tp3=0):
    """[RULE-4] Freeze Entry/TP1/SL at entry. Never overwritten."""
    if pos_id in _entry_state:
        return
    _entry_state[pos_id] = {
        "symbol": symbol, "direction": direction, "entry_price": entry_price,
        "tp1": tp1, "tp2": tp2, "tp3": tp3, "stop_loss": stop_loss, "lot": lot,
        "opened_at": datetime.now(timezone.utc).isoformat(), "opened_at_ts": time.time(),
    }
    log.info(f"[RULE-4] REGISTERED pos={pos_id} {symbol} {direction} E={entry_price} TP1={tp1} SL={stop_loss}")
    _save_entry_state()

def deregister_entry(pos_id):
    if pos_id in _entry_state:
        _entry_state.pop(pos_id)
        _save_entry_state()
    _scalp_peak_pnl.pop(pos_id, None)  # [SCALP+ BE] cleanup peak tracker

def get_frozen_tp1(pos_id):
    return float(_entry_state.get(pos_id, {}).get("tp1", 0) or 0)

def get_frozen_sl(pos_id):
    return float(_entry_state.get(pos_id, {}).get("stop_loss", 0) or 0)

def get_frozen_entry(pos_id):
    return float(_entry_state.get(pos_id, {}).get("entry_price", 0) or 0)

def get_opened_at_ts(pos_id):
    return float(_entry_state.get(pos_id, {}).get("opened_at_ts", 0) or 0)

# === WATCHDOG & SAFETY STOP FUNCTIONS ===
_price_feed_last_ok = 0.0
_safety_stop_triggered = False

def update_price_feed_heartbeat():
    global _price_feed_last_ok
    _price_feed_last_ok = time.time()

def fetch_live_price(api, symbol):
    """Fetch live price for a symbol and update watchdog heartbeat on success."""
    try:
        price_data = api.get_symbol_price(symbol)
        if price_data:
            update_price_feed_heartbeat()
            return price_data
    except Exception as e:
        log.error(f"Error fetching live price for {symbol}: {e}")
    return None

def _execute_safety_stop():
    log.critical("[SAFETY-STOP] Price feed lost! Closing all open positions across all MetaApi accounts.")
    if not _METAAPI_TOKEN or not _METAAPI_ACCOUNT_IDS:
        return
    for account_id in _METAAPI_ACCOUNT_IDS:
        try:
            api = _MetaApiREST(_METAAPI_TOKEN, account_id)
            positions = _get_positions_cached(api)
            for pos in positions:
                pos_id = pos.get("id") or pos.get("positionId") or pos.get("_id")
                if pos_id:
                    log.warning(f"[SAFETY-STOP] Closing position {pos_id} due to price feed timeout.")
                    if not DRY_RUN:
                        api.close_position(pos_id)
                        deregister_entry(pos_id)
        except Exception as e:
            log.error(f"[SAFETY-STOP] Error closing positions on account {account_id}: {e}")

def check_price_feed_watchdog():
    global _safety_stop_triggered, _price_feed_last_ok
    if not SAFETY_STOP_ENABLED:
        return
    if _safety_stop_triggered:
        return
    if _price_feed_last_ok == 0.0:
        # Startup state, don't trigger watchdog
        return
    elapsed = time.time() - _price_feed_last_ok
    if elapsed > PRICE_FEED_TIMEOUT_SECONDS:
        _safety_stop_triggered = True
        _execute_safety_stop()

def _get_breakeven_buffer(symbol):
    if "XAUUSD" in symbol or "GOLD" in symbol:
        return HALFWAY_BREAKEVEN_BUFFER_XAUUSD
    return 0.30

def run_fast_scalping_monitor():
    """
    [FAST-SCALPING] Monitor all open positions and close them based on active mode.

    MAX LOSS PER TRADE (global toggle from App):
      ON  → applies to ALL 3 modes (Normal, Scalp+, Scalp++)
      OFF → each mode uses its own default exit rules:
            Mode 0: only SL/TP set on broker close the trade
            Mode 1: proportional trailing loss/profit
            Mode 2: flat ±1.70€
    """
    if not FAST_SCALPING_ENABLED and not MAX_LOSS_PER_TRADE_ENABLED:
        return

    api = _MetaApiREST(_METAAPI_TOKEN, _METAAPI_ACCOUNT_IDS[0]) if (_METAAPI_TOKEN and _METAAPI_ACCOUNT_IDS) else None
    positions = _get_positions_cached(api)
    if not positions:
        return

    for pos in positions:
        pos_id = str(pos.get("id") or pos.get("positionId") or pos.get("_id") or "")
        symbol = pos.get("symbol", "")
        if not pos_id:
            continue

        magic = int(pos.get("magic", 0) or 0)
        comment = str(pos.get("comment", "") or "")
        is_manual_mt5 = (magic != 123456) and ("Tigre" not in comment)

        pnl = float(pos.get("unrealizedProfit", 0) or pos.get("profit", 0) or 0)
        lot = float(pos.get("volume", 0) or pos.get("lots", 0) or 0)

        # ── GLOBAL MAX LOSS PER TRADE — applies to ALL positions ─────────────
        # When the user enables Max Loss Per Trade from the app, it acts as a
        # global safety net for EVERY open position (EA trades + manual trades).
        # This fires BEFORE the manual-trade skip so no position is ever missed.
        if MAX_LOSS_PER_TRADE_ENABLED and MAX_LOSS_PER_TRADE_AMOUNT > 0 and lot > 0:
            if pnl <= -MAX_LOSS_PER_TRADE_AMOUNT:
                log.warning(
                    f"[MAX-LOSS][GLOBAL] Triggered: {symbol} pos={pos_id} "
                    f"magic={magic} comment='{comment}' "
                    f"PNL={pnl:.2f} <= -{MAX_LOSS_PER_TRADE_AMOUNT:.2f}€ → closing NOW"
                )
                _exec_scalp_close_robust(api, pos_id, symbol, pnl, "MAX_LOSS_GLOBAL")
                continue  # Position closed — move to next

        # Skip manual MT5 trades for all scalping/trailing logic below
        if is_manual_mt5:
            continue  # NEVER apply scalping trailing logic to manual MT5 trades!

        if lot > 0:
            if FAST_SCALPING_MODE == 0:
                # ── MODE 0: Normal (Tadawil 3adi) ──────────────────────────
                # Exit = TP or SL set on broker only. Max loss already handled above.
                continue  # No trailing/profit-cut logic for Normal mode

            if FAST_SCALPING_MODE == 2:
                # ── MODE 2: Scalp++ ─────────────────────────────────────────
                # Flat exit at ±1.70€ on both sides.
                # Max Loss Per Trade (if ON) overrides only the LOSS side.
                # Profit target stays fixed at 1.70€.
                max_profit = SCALP_PLUS_PLUS_FLAT_TARGET   # always 1.70€
                max_loss   = SCALP_PLUS_PLUS_FLAT_TARGET   # default 1.70€
                mode_label = "flat"
                ml_reason  = "SCALP_PLUS_PLUS"
            else:
                # ── MODE 1: Scalp+ ──────────────────────────────────────────
                # Proportional to lot size (1:1 R:R).
                # Max Loss Per Trade (if ON) overrides the LOSS side.
                lot_scale  = lot / 0.01
                max_profit = FAST_SCALPING_BASE_PROFIT * lot_scale
                max_loss   = FAST_SCALPING_BASE_LOSS   * lot_scale
                mode_label = "scaled"
                ml_reason  = "SCALP_PLUS"

            # ── GLOBAL MAX LOSS PER TRADE OVERRIDE (Scalp+ & Scalp++) ─────
            # If the app toggle is ON → use the app amount as max loss.
            # Profit target is NOT changed — only the loss side is overridden.
            if MAX_LOSS_PER_TRADE_ENABLED and MAX_LOSS_PER_TRADE_AMOUNT > 0:
                max_loss = MAX_LOSS_PER_TRADE_AMOUNT

            # [DYNAMIC TRAILING PNL LOCK FOR SCALP+ AND SCALP++]
            current_peak = _scalp_peak_pnl.get(pos_id, 0.0)
            if pnl > current_peak:
                _scalp_peak_pnl[pos_id] = pnl
                current_peak = pnl

            # Dynamic Trailing PNL Lock logic:
            # SCALP++ (Mode 2): peak >= 0.70 EUR → trailing floor = max(0.30, peak - 0.40 EUR)
            # SCALP+  (Mode 1): peak >= 1.50 EUR → trailing floor = max(0.70, peak - 0.80 EUR)
            if FAST_SCALPING_MODE == 2:
                be_peak_min = 0.50
                be_close_thresh = max(0.20, round(current_peak - 0.30, 2))
            else:
                be_peak_min = 0.50
                be_close_thresh = max(0.20, round(current_peak - 0.30, 2))

            if current_peak >= be_peak_min:
                # Calculate trailing SL price level physically on broker chart
                # Calculate distance in points based on lot size
                # PNL = lot * 100 * price_diff (for XAUUSD)
                # target_locked_pnl = be_close_thresh
                price_dist = be_close_thresh / (lot * 100.0) if lot > 0 else 0.40
                open_price = float(pos.get("openPrice", 0) or 0)
                pos_type = pos.get("type", "")
                
                if open_price > 0:
                    if "BUY" in pos_type:
                        new_sl_price = round(open_price + price_dist, 2)
                    elif "SELL" in pos_type:
                        new_sl_price = round(open_price - price_dist, 2)
                    else:
                        new_sl_price = 0.0

                    current_sl = float(pos.get("stopLoss", 0) or 0)
                    last_set_sl = _scalp_last_sl_moved.get(pos_id, 0.0)
                    should_modify = False
                    if new_sl_price > 0:
                        if "BUY" in pos_type:
                            ref_sl = last_set_sl if last_set_sl > 0 else current_sl
                            if ref_sl == 0 or ref_sl < open_price or new_sl_price > ref_sl + 0.05:
                                should_modify = True
                        elif "SELL" in pos_type:
                            ref_sl = last_set_sl if last_set_sl > 0 else current_sl
                            if ref_sl == 0 or ref_sl > open_price or new_sl_price < ref_sl - 0.05:
                                should_modify = True

                    if should_modify:
                        _scalp_last_sl_moved[pos_id] = new_sl_price
                        log.info(f"[{ml_reason} TRAILING SL] Moving physical SL on MT5: {symbol} pos={pos_id} new_sl={new_sl_price} (locked PNL floor={be_close_thresh:.2f}€)")
                        if api:
                            try:
                                api.modify_position(pos_id, stop_loss=new_sl_price)
                            except Exception as e:
                                log.error(f"[{ml_reason} TRAILING SL] MetaAPI modify SL error: {e}")
                        # Write local command file for MT5 EA to execute PositionModify
                        cmd_filename = f"modify_sl_{pos_id}.json"
                        try:
                            write_file(cmd_filename, json.dumps({"action": "modify_sl", "ticket": int(pos_id), "sl": new_sl_price}))
                        except Exception as e:
                            log.error(f"[{ml_reason} TRAILING SL] Error writing modify_sl command: {e}")

            if current_peak >= be_peak_min and pnl <= be_close_thresh:
                log.info(
                    f"[{ml_reason} TRAILING] TRAILING LOCK TRIGGERED: {symbol} pos={pos_id} "
                    f"lot={lot} peak={current_peak:.2f} PNL={pnl:.2f} <= floor={be_close_thresh:.2f} → closing with trailing profit"
                )
                _exec_scalp_close_robust(api, pos_id, symbol, pnl, f"{ml_reason}_BE")
                continue

            if pnl <= -max_loss:
                log.warning(f"[FAST-SCALPING] LOSS LIMIT TRIGGERED ({mode_label}): {symbol} pos={pos_id} lot={lot} PNL={pnl:.2f} <= -{max_loss:.2f} EUR. Closing now.")
                _exec_scalp_close_robust(api, pos_id, symbol, pnl, f"{ml_reason}_LOSS")
            elif pnl >= max_profit:
                log.info(f"[FAST-SCALPING] PROFIT TARGET TRIGGERED ({mode_label}): {symbol} pos={pos_id} lot={lot} PNL={pnl:.2f} >= {max_profit:.2f} EUR. Closing now.")
                _exec_scalp_close_robust(api, pos_id, symbol, pnl, f"{ml_reason}_WIN")


def _exec_scalp_close_robust(api, pos_id, symbol, pnl, ml_reason):
    """Robust close: tries MetaAPI REST + direct MT5 file writing."""
    if DRY_RUN:
        return
    if api:
        try:
            res = api.close_position(pos_id)
            log.info(f"[SCALP CLOSE] MetaAPI close response for pos={pos_id}: {res}")
        except Exception as e:
            log.error(f"[SCALP CLOSE] MetaAPI close exception: {e}")

    # Direct write to MT5_FILES_DIR so MT5 EA closes position immediately
    cmd_filename = f"close_{pos_id}.json"
    try:
        fpath = os.path.join(MT5_FILES_DIR, cmd_filename)
        with open(fpath, "w", encoding="utf-8") as f:
            f.write(json.dumps({"action": "close", "ticket": int(pos_id)}))
        log.info(f"[SCALP CLOSE] Wrote local close file: {fpath}")
    except Exception as e:
        log.error(f"[SCALP CLOSE] Error writing local close file: {e}")

    deregister_entry(pos_id)
    _notify_scalp_close(pos_id, symbol, pnl, ml_reason)


def _notify_scalp_close(pos_id: str, symbol: str, pnl: float, close_reason: str):
    """[ML] Tag trade result with scalp-specific close_reason for ML analysis.
    Does NOT modify TP/SL. Only updates the ML DB close_reason field."""
    try:
        if result_tracker and result_tracker.trade_logger:
            db = result_tracker.trade_logger._load_db()
            for trade in db.get("trades", []):
                if trade.get("result") is not None:
                    continue
                if trade.get("symbol") == symbol:
                    result = "WIN" if pnl > 0 else ("LOSS" if pnl < 0 else "BREAKEVEN")
                    result_tracker.trade_logger.log_trade_result(
                        trade_id=trade["id"],
                        result=result,
                        pnl=round(pnl, 2),
                        close_reason=close_reason,
                    )
                    log.debug(f"[ML] scalp close tagged: {symbol} {result} reason={close_reason}")
                    break
    except Exception as e:
        log.debug(f"[ML] _notify_scalp_close error (non-blocking): {e}")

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
                magic = int(pos.get("magic", 0) or 0)
                comment = str(pos.get("comment", "") or "")
                is_manual_mt5 = (magic != 123456) and ("Tigre" not in comment)
                if is_manual_mt5:
                    continue  # NEVER touch or register manual MT5 trades!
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
                    
                    if sig:
                        # [RULE-4-AGE] Signal Age Validation
                        sig_timestamp = float(sig.get("timestamp", 0) or 0)
                        sig_age = now - sig_timestamp
                        sig_tf = sig.get("timeframe", "15min")
                        if sig_tf in ["5m", "15m", "15min", "5min"]:
                            max_age = 1800  # 30 mins for scalping
                        elif sig_tf in ["30m", "30min", "1h", "1hour"]:
                            max_age = 3600  # 1 hour for intraday
                        else:
                            max_age = 14400  # 4 hours for swing/daily
                            
                        if sig_age > max_age:
                            log.warning(f"[RULE-4] {symbol}: fallback/cached signal is STALE (age={sig_age:.0f}s > {max_age}s) — ignoring")
                            sig = None
                            
                    if not sig and open_price > 0:
                        # Register with 0 to prevent log flooding on subsequent cycles
                        register_entry(pos_id, symbol, direction, open_price, 0, 0, volume)
                        log.info(f"[RULE-4] MANUAL POS {pos_id} {symbol} {direction}: No valid/fresh signal found. Registered with no TP/SL (Emergency SL will protect it).")
                        continue

                    if sig and open_price > 0:
                        sig_dir = sig.get("direction", "")
                        if sig_dir == direction:
                            # Same direction → check for price drift
                            sig_entry = float(sig.get("entry_price", open_price) or open_price)
                            sig_tp1   = float(sig.get("tp1", 0) or 0)
                            sig_sl    = float(sig.get("stop_loss", 0) or 0)
                            
                            tp_dist   = abs(sig_tp1 - sig_entry) if sig_tp1 > 0 else 0
                            sl_dist   = abs(sig_sl  - sig_entry) if sig_sl  > 0 else 0
                            
                            abs_tp1   = sig_tp1
                            abs_sl    = sig_sl
                            abs_sl_dist = abs(open_price - abs_sl) if abs_sl > 0 else 0
                            
                            # If absolute SL distance is significantly wider than original SL distance
                            # due to price drift (> 1.25x), mirror the original distance to protect R:R.
                            if abs_sl_dist > (1.25 * sl_dist) and sl_dist > 0:
                                log.warning(
                                    f"[RULE-4] {symbol}: Absolute SL distance ({abs_sl_dist:.2f}) "
                                    f"is too wide compared to original ({sl_dist:.2f}) due to price drift. "
                                    f"Mirroring distances instead."
                                )
                                if direction == "BUY":
                                    tp1 = round(open_price + tp_dist, 5) if tp_dist > 0 else 0
                                    sl  = round(open_price - sl_dist, 5) if sl_dist > 0 else 0
                                else:  # SELL
                                    tp1 = round(open_price - tp_dist, 5) if tp_dist > 0 else 0
                                    sl  = round(open_price + sl_dist, 5) if sl_dist > 0 else 0
                            else:
                                tp1 = abs_tp1
                                sl  = abs_sl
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
        conf = float(signal_data.get("confidence", 0) or 0)
        rsi = float(signal_data.get("rsi_m15", 0) or 0)
        if conf >= COUNTER_TREND_MIN_CONFIDENCE and rsi >= COUNTER_TREND_RSI_M15_OVERBOUGHT:
            return True, "OK"
        log.warning(f"[RULE-5] SELL BLOCKED: H1={h1} H4={h4} | conf={conf}% need>={COUNTER_TREND_MIN_CONFIDENCE}% rsi={rsi} need>={COUNTER_TREND_RSI_M15_OVERBOUGHT}")
        return False, "SELL_BLOCKED"
    if direction == "BUY" and h1 == "BEARISH" and h4 == "BEARISH":
        conf = float(signal_data.get("confidence", 0) or 0)
        rsi = float(signal_data.get("rsi_m15", 50) or 50)
        if conf >= COUNTER_TREND_MIN_CONFIDENCE and rsi <= 30:
            return True, "OK"
        log.warning(f"[RULE-5] BUY BLOCKED: H1={h1} H4={h4} | conf={conf}% need>={COUNTER_TREND_MIN_CONFIDENCE}% rsi={rsi} need<=30")
        return False, "BUY_BLOCKED"
    return True, "OK"


# =============================================
# [RULE-1] HARD STOP MONITOR @ -$7 (LOG ONLY — no hedge)
# =============================================
def run_hard_stop_check():
    """[RULE-1] Monitor PNL. Log critical warning at -$7. No hedge opened.
    Protection is via SL placed on each trade by the EA.
    """
    global _hard_stop_triggered, _hard_stop_last_check
    if not _METAAPI_TOKEN or not _METAAPI_ACCOUNT_IDS:
        return
    now = time.time()
    if now - _hard_stop_last_check < HARD_STOP_POLL_INTERVAL:
        return
    _hard_stop_last_check = now

    # Check PNL via backend — LOG ONLY, no hedge action
    backend_pnl, balance, equity = _get_backend_pnl()
    if backend_pnl is not None:
        if abs(backend_pnl) < 0.01 and _hard_stop_triggered:
            log.info("[RULE-1] ✅ AUTO-RESET: No open PNL")
            _hard_stop_triggered = False
            return
        if backend_pnl > -HARD_STOP_LOSS_THRESHOLD:
            return
        # PNL crossed -$7: log critical warning only (no hedge)
        log.critical(
            f"[RULE-1] ⚠️ PNL ALERT: equity={equity:.2f} balance={balance:.2f} "
            f"PNL={backend_pnl:.2f} — BELOW -${HARD_STOP_LOSS_THRESHOLD}! "
            f"Check your open positions. SL is your protection."
        )
        _hard_stop_triggered = True
        return

    # Backend unavailable — try MetaApi for PNL check (log only)
    if not _METAAPI_TOKEN or not _METAAPI_ACCOUNT_IDS:
        return
    for account_id in _METAAPI_ACCOUNT_IDS:
        try:
            api = _MetaApiREST(_METAAPI_TOKEN, account_id)
            positions = _get_positions_cached(api)
            if not positions:
                if _hard_stop_triggered:
                    _hard_stop_triggered = False
                continue
            if _hard_stop_triggered:
                continue
            total_pnl = sum(
                float(p.get("unrealizedProfit", 0) or p.get("profit", 0) or 0)
                for p in positions
            )
            if total_pnl <= -HARD_STOP_LOSS_THRESHOLD:
                log.critical(
                    f"[RULE-1] ⚠️ PNL=${total_pnl:.2f} <= -${HARD_STOP_LOSS_THRESHOLD} "
                    f"— LOG ONLY, no hedge. SL is your protection."
                )
                _hard_stop_triggered = True
        except Exception as e:
            log.error(f"[RULE-1] Error: {e}")


# Hard Stop thread removed — monitoring handled in main loop (no hedge action needed)


# =============================================
# [RULE-2] 10-MINUTE KILL SWITCH
# =============================================
def run_kill_switch():
    """[RULE-2] Kill switch — behaviour depends on active scalp mode:
    - Mode 0 (Normal/Tadawil 3adi): DISABLED — TP/SL are the ONLY exit.
      The kill switch was closing normal trades early before TP, causing losses.
    - Mode 1 (Scalp+): Active — close after 15 min if not already closed by trailing.
    - Mode 2 (Scalp++): Active — close after 15 min if not already closed by ±1.7€.
    Manual MT5 trades and App trades (Tigre-APP) are ALWAYS skipped.
    """
    global _kill_switch_last_check
    if not _METAAPI_TOKEN or not _METAAPI_ACCOUNT_IDS:
        return

    # [FIX] Normal Mode (Tadawil 3adi): TP/SL only — kill switch must NOT close trades early!
    if FAST_SCALPING_MODE == 0:
        return  # Normal mode: wait for TP or SL, never kill by time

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
                if not pos_id:
                    continue

                magic = int(pos.get("magic", 0) or 0)
                comment = str(pos.get("comment", "") or "")
                is_manual_mt5 = (magic != 123456)
                is_manual_app = "Tigre-APP" in comment

                if is_manual_mt5 or is_manual_app:
                    continue  # Skip kill switch for manual/APK trades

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
                    mode_label = "Scalp+" if FAST_SCALPING_MODE == 1 else "Scalp++"
                    log.warning(f"[RULE-2] [{mode_label}] KILL: {symbol} pos={pos_id} age={age:.0f}s PNL=${pnl:.2f}")
                    if not DRY_RUN:
                        api.close_position(pos_id)
                        deregister_entry(pos_id)
                    killed_any_original = True

            _ = killed_any_original  # no orphan cleanup needed (hedge disabled)
        except Exception:
            pass


# Orphan hedge cleanup removed — hedge system disabled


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
                existing_sl = float(pos.get("stopLoss", 0) or 0)
                if existing_sl > 0:
                    _emergency_sl_set.add(pos_id)
                    continue  # déjà un SL

                magic = int(pos.get("magic", 0) or 0)
                comment = str(pos.get("comment", "") or "")
                is_manual_mt5 = (magic != 123456)
                is_manual_app = "Tigre-APP" in comment

                if is_manual_mt5 or is_manual_app:
                    log.info(f"[EMERGENCY-SL] Skipped {pos.get('symbol', '')} pos={pos_id}: Manual trade (is_mt5={is_manual_mt5}, is_app={is_manual_app})")
                    _emergency_sl_set.add(pos_id)
                    continue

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
    """[RULE-3] At 50% TP1: close 50% lot, move SL to entry+0.30. Every 0.5s.
    DISABLED when Scalp++ (mode 2) is active — Scalp++ manages its own close at ±1.5€ flat.
    Only runs for Scalp+ (mode 1) and Off (mode 0)."""
    global _halfway_triggered, _halfway_last_run
    if not HALFWAY_ENABLED or not _METAAPI_TOKEN or not _METAAPI_ACCOUNT_IDS:
        return
    # Scalp++ (mode 2) manages position close entirely — skip halfway rule
    if FAST_SCALPING_ENABLED and FAST_SCALPING_MODE == 2:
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

                magic = int(pos.get("magic", 0) or 0)
                comment = str(pos.get("comment", "") or "")
                is_manual_mt5 = (magic != 123456) and ("Tigre" not in comment)
                if is_manual_mt5:
                    continue  # NEVER apply halfway logic to manual MT5 trades!

                if pos_id in _halfway_triggered:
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
                price_data = fetch_live_price(api, symbol)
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
                buf = _get_breakeven_buffer(symbol)
                new_sl = round(entry_price + buf if is_buy else entry_price - buf, 5)
                api.modify_position(pos_id, stop_loss=new_sl)
                _halfway_triggered[pos_id] = {"ts": now, "new_sl": new_sl}
                log.info(f"[RULE-3] {symbol} partial close {close_vol} + SL->{new_sl}")
        except Exception:
            pass


# === HELPERS ===
def detect_market(symbol):
    crypto = ["BTCUSD", "ETHUSD", "SOLUSD", "XRPUSD", "LTCUSD", "ADAUSD", "DOTUSD", "AVAXUSD", "DOGEUSD", "BNBUSD"]
    return "crypto" if symbol in crypto else "forex"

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
    return (SESSION_LONDON_START <= h < SESSION_LONDON_END) or (SESSION_NY_START <= h < SESSION_NY_END)

def get_session_name():
    h = datetime.now(timezone.utc).hour
    lon = SESSION_LONDON_START <= h < SESSION_LONDON_END
    ny = SESSION_NY_START <= h < SESSION_NY_END
    if lon and ny: return "London+NY"
    if lon: return "London"
    if ny: return "New York"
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
    global allowed_symbols, base_lot_size, account_balance, account_balance_last_fetch, trading_session_setting, MIN_BRIDGE_CONFIDENCE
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
            # === DYNAMIC SCALPING SETTINGS ===
            global FAST_SCALPING_ENABLED, FAST_SCALPING_MODE
            # Read scalp mode from App settings:
            # 0 = Normal (TP/SL only), 1 = Scalp+, 2 = Scalp++
            app_scalp_mode = int(data.get("scalp_mode", data.get("fast_scalping_mode", 0)) or 0)
            if app_scalp_mode not in (0, 1, 2):
                app_scalp_mode = 0
            if app_scalp_mode != FAST_SCALPING_MODE:
                log.info(f"[SETTINGS] FAST_SCALPING_MODE updated: {FAST_SCALPING_MODE} → {app_scalp_mode} ({'Normal TP/SL' if app_scalp_mode==0 else ('Scalp+' if app_scalp_mode==1 else 'Scalp++')})")
            FAST_SCALPING_MODE = app_scalp_mode
            FAST_SCALPING_ENABLED = (app_scalp_mode > 0)

            # === DYNAMIC CONFIDENCE THRESHOLD ===
            app_min_conf = int(data.get("min_confidence", 55) or 55)
            if app_min_conf >= 40:
                if app_min_conf != MIN_BRIDGE_CONFIDENCE:
                    log.info(f"[SETTINGS] MIN_BRIDGE_CONFIDENCE updated: {MIN_BRIDGE_CONFIDENCE}% → {app_min_conf}%")
                    MIN_BRIDGE_CONFIDENCE = app_min_conf

            # === APP UI MAX LOSS PER TRADE OVERRIDE ===
            # BUG FIX: the app UI defaults to "percent of balance" mode
            # (use_percent_max_loss=True) but this bridge used to always read
            # the FIXED amount field and silently ignore the percent field —
            # so users who left the default "%" mode ON saw the toggle
            # "enabled" in the app while the bridge kept enforcing a stale/
            # unrelated EUR amount (or never triggered at realistic balances).
            # Now we honor use_percent_max_loss and compute the EUR amount
            # dynamically from the live account_balance.
            global MAX_LOSS_PER_TRADE_ENABLED, MAX_LOSS_PER_TRADE_AMOUNT
            app_max_loss_enabled = bool(data.get("max_loss_per_trade_enabled", data.get("max_loss_enabled", False)))
            app_use_percent = bool(data.get("use_percent_max_loss", False))
            app_max_loss_fixed_amount = float(data.get("max_loss_per_trade_amount", data.get("max_loss_amount", 5.0)) or 5.0)
            app_max_loss_percent = float(data.get("max_loss_per_trade_percent", data.get("max_loss_percent", 2.0)) or 2.0)

            if app_use_percent and account_balance > 0:
                app_max_loss_amount = round(account_balance * (app_max_loss_percent / 100.0), 2)
                if app_max_loss_amount <= 0:
                    app_max_loss_amount = app_max_loss_fixed_amount
            else:
                # Percent mode requested but balance not known yet → fall back
                # to fixed amount so protection is never silently disabled.
                app_max_loss_amount = app_max_loss_fixed_amount

            if app_max_loss_enabled != MAX_LOSS_PER_TRADE_ENABLED or abs(app_max_loss_amount - MAX_LOSS_PER_TRADE_AMOUNT) > 0.01:
                mode_str = f"{app_max_loss_percent:.1f}% of balance (€{account_balance:.2f})" if app_use_percent else "fixed EUR"
                log.info(f"[SETTINGS] Max Loss Per Trade updated: enabled={app_max_loss_enabled}, mode={mode_str}, effective_amount={app_max_loss_amount:.2f} EUR")
                MAX_LOSS_PER_TRADE_ENABLED = app_max_loss_enabled
                MAX_LOSS_PER_TRADE_AMOUNT = app_max_loss_amount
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

def send_signal_push_notification(signal_data, market):
    """Broadcast high-confidence signal to all connected mobile apps via backend API"""
    try:
        symbol = signal_data.get("symbol", "")
        direction = signal_data.get("direction", "")
        confidence = signal_data.get("confidence", 0)
        entry = signal_data.get("entry_price", 0)
        sl = signal_data.get("stop_loss", 0)
        tp1 = signal_data.get("tp1", 0)

        title = f"🐯 TigreTrade {direction} {symbol}!"
        body = f"Confidence: {confidence}% | Entry: {entry:.2f} | SL: {sl:.2f} | TP1: {tp1:.2f}"

        payload = {
            "topic": "signals",
            "title": title,
            "body": body,
            "data": {
                "symbol": str(symbol),
                "direction": str(direction),
                "confidence": str(confidence),
                "entry_price": str(entry),
                "stop_loss": str(sl),
                "tp1": str(tp1),
                "market_type": str(market),
                "time": str(int(time.time())),
                "type": "new_signal"
            }
        }

        headers = {
            "Content-Type": "application/json",
            "X-API-Key": "TIGRE-PRO-2026-X9K7M"
        }

        resp = requests.post(f"{API_URL}/api/notification/send", json=payload, headers=headers, timeout=5)
        if resp.status_code == 200:
            log.info(f"[FCM] Push notification sent successfully for {symbol} ({direction})")
        else:
            log.warning(f"[FCM] Failed to send push notification. HTTP={resp.status_code} Resp={resp.text}")
    except Exception as e:
        log.error(f"[FCM] Error sending push notification: {e}")

def write_neutral_signal(symbol, block_reason=None, raw_confidence=0, block_details=None):
    b_code = "RANGING_MARKET_GUARD"
    if block_reason and "CIRCUIT" in str(block_reason).upper():
        b_code = "CIRCUIT_BREAKER"
    elif block_reason and "NEWS" in str(block_reason).upper():
        b_code = "NEWS_EMBARGO_GUARD"

    neutral_sig = {
        "status_code": 200,
        "status": "ABSTAIN",
        "execution_eligibility": "BLOCKED",
        "direction": "NEUTRAL",
        "confidence": 0,
        "raw_model_confidence": raw_confidence,
        "entry_price": 0,
        "stop_loss": 0,
        "tp1": 0, "tp2": 0, "tp3": 0,
        "symbol": symbol,
        "timestamp": int(time.time()),
        "signal_blocked": True,
        "block_reason": b_code,
        "block_details": block_details or {"reason_text": str(block_reason or "Ranging market guard")},
        "source": "auto_bridge"
    }
    write_file(f"bridge_signal_{symbol}.json", json.dumps(neutral_sig))

def fetch_swing_shadow_signal(symbol):
    """
    [SWING SHADOW MODE] Fetch a Swing-timeframe (H1/H4/D1) signal purely for
    virtual ML learning — a "paper trade" that is NEVER sent to the broker.

    Guarantees:
      - Real MT5 execution stays 100% Scalp-only. This function NEVER calls
        write_file()/bridge_signal_{symbol}.json — the only channel the EA
        reads to place real orders — so no Swing order can ever reach MT5.
      - Every evaluated signal (even ABSTAIN/low-confidence ones) is logged
        to the ML trade DB with source_type="LIVE_SHADOW" and
        signal_type="SWING" so the auto-optimizer can build a track record
        and gradually raise Swing confidence/weights without any real risk.
    """
    if not trade_logger:
        return
    try:
        market = detect_market(symbol)
        if not is_session_active(symbol):
            return
        blocked, reason = is_news_blocked()
        if blocked:
            return

        # Swing timeframe per backend route convention (H1 = smallest Swing TF)
        timeframe = "1h" if market == "crypto" else "1hour"
        url = f"{API_URL}/api/signals/{market}/{symbol}?timeframe={timeframe}&mode=swing"
        resp = requests.get(url, timeout=30, headers={"X-API-Key": "TIGRE-PRO-2026-X9K7M"})
        if resp.status_code != 200:
            return
        data = resp.json()
        direction = data.get("direction", "NEUTRAL")
        if direction not in ("BUY", "SELL"):
            return  # Nothing directional to shadow-track this cycle

        conf = data.get("confidence", 0)
        is_abstain = conf < MIN_BRIDGE_CONFIDENCE or data.get("signal_blocked", False)

        shadow_sig = {
            "symbol": symbol,
            "direction": direction,
            "confidence": conf,
            "entry_price": data.get("entry_price", 0),
            "stop_loss": data.get("stop_loss", 0),
            "tp1": data.get("tp1", 0),
            "tp2": data.get("tp2", 0),
            "tp3": data.get("tp3", 0),
            "timeframe": timeframe,
            "timestamp": int(time.time()),
            "source": "swing_shadow",
            # Explicit tags — never rely solely on api_response classification
            "source_type": "LIVE_SHADOW",
            "signal_type": "SWING",
            "trading_mode": "swing",
            "status": "ABSTAIN" if is_abstain else "ACTIVE",
            # execution_eligibility is ALWAYS SHADOW_ONLY — this signal can
            # never be picked up by any execution path, real or automated.
            "execution_eligibility": "SHADOW_ONLY",
            "block_reason": "SWING_SHADOW_MODE_NO_REAL_EXECUTION",
        }
        trade_logger.log_signal_sent(shadow_sig, api_response=data)
        log.info(
            f"[SWING-SHADOW] {symbol} {direction} conf={conf}% tf={timeframe} "
            f"status={shadow_sig['status']} -> virtual-only (no MT5 order, no file write)"
        )
    except Exception as e:
        log.debug(f"[SWING-SHADOW] {symbol} error (non-blocking): {e}")


def run_swing_shadow_evaluation():
    """
    [SWING SHADOW MODE] Evaluate all allowed symbols on the Swing timeframe.
    Pure read-only observation, completely isolated from the real Scalp
    execution path (run_fast_scalping_monitor / fetch_signal / write_file).
    """
    if not SWING_SHADOW_ENABLED or not trade_logger:
        return
    for symbol in allowed_symbols:
        try:
            fetch_swing_shadow_signal(symbol)
            time.sleep(0.1)
        except Exception:
            pass


def run_swing_shadow_resolution():
    """
    [SWING SHADOW MODE] Resolve pending Swing shadow signals into virtual
    WIN/LOSS/BREAKEVEN outcomes using subsequent price action (Shadow PnL).
    Purely a background ML bookkeeping task, never touches real positions.
    """
    if not SWING_SHADOW_ENABLED or not trade_logger:
        return
    try:
        resolved = trade_logger.resolve_shadow_trades(signal_type="SWING")
        if resolved:
            log.info(f"[SWING-SHADOW] Resolved {resolved} pending virtual Swing trade(s)")
    except Exception as e:
        log.debug(f"[SWING-SHADOW] Resolution error (non-blocking): {e}")


def fetch_signal(market, symbol, timeframe=None):
    """Fetch signal with trend filter applied."""
    if timeframe is None:
        # [FIX] Use TIMEFRAME_MAP — old code sent "5m" for Crypto which backend rejects.
        # get_timeframe_for_symbol() returns "1h" for crypto, "15min" for forex/metals.
        timeframe = get_timeframe_for_symbol(symbol)
        # Override: crypto route uses "1h", forex route expects "1hour" → normalise
        if market == "forex" and timeframe == "1h":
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
            "status_code": 200,           # BUG FIX: EA checks status_code==200 before processing bridge signals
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
            # v10.1 Pullback Buffer fields
            "entry_type": data.get("entry_type", "market"),           # "market" or "limit"
            "limit_entry_price": data.get("limit_entry_price") or 0,  # Limit price for pullback entry
            "rsi_exhaustion": data.get("rsi_exhaustion_warning") or "",  # "RSI_Oversold" | "RSI_Overbought"
        }
        _stats["received"] += 1
        conf = signal_data.get("confidence", 0)

        # [Quant V3 Shadow Mode Tracker] Log virtual shadow trades even when ABSTAIN / Circuit Breaker is active
        if RUNTIME_MODE == "SHADOW" and trade_logger and signal_data.get("direction") in ("BUY", "SELL"):
            try:
                shadow_sig = dict(signal_data)
                shadow_sig["source_type"] = "LIVE_SHADOW"
                shadow_sig["status"] = "ABSTAIN" if (conf < MIN_BRIDGE_CONFIDENCE or signal_data.get("signal_blocked")) else "ACTIVE"
                shadow_sig["execution_eligibility"] = "BLOCKED" if (conf < MIN_BRIDGE_CONFIDENCE or signal_data.get("signal_blocked")) else "ALLOWED"
                shadow_sig["block_reason"] = "CIRCUIT_BREAKER" if (conf < MIN_BRIDGE_CONFIDENCE or signal_data.get("signal_blocked")) else None
                trade_logger.log_signal_sent(shadow_sig, api_response=data)
                log.info(f"🛡️ [LIVE_SHADOW TRACKER] Virtual shadow signal logged: {symbol} {shadow_sig['direction']} raw_conf={data.get('base_confidence', conf)}% status={shadow_sig['status']} block_reason={shadow_sig['block_reason']}")
            except Exception as _sl_err:
                log.warning(f"[LIVE_SHADOW TRACKER] Log error: {_sl_err}")

        if conf < MIN_BRIDGE_CONFIDENCE and signal_data.get("direction") != "NEUTRAL":
            _skip_reason = f"[BLOCK] Confidence {conf}% < {MIN_BRIDGE_CONFIDENCE}% min"
            log.warning(f"{symbol}: {_skip_reason} — skipping")
            _stats["skipped_conf"] += 1
            write_neutral_signal(symbol, _skip_reason)
            return
        # [v8.1 RULE-6] SESSION QUALITY FILTER
        # ML data: London=60% WR, NY=18% WR, After_Hours=11% WR
        # Raise required confidence in bad sessions to block marginal signals
        _cur_session = get_session_name()
        _session_min_conf = SESSION_MIN_CONFIDENCE_OVERRIDE.get(_cur_session, MIN_BRIDGE_CONFIDENCE)
        if conf < _session_min_conf and signal_data.get("direction") != "NEUTRAL":
            _skip_reason = (
                f"[SESSION-FILTER] {_cur_session} session: "
                f"conf={conf}% < session_min={_session_min_conf}% — too weak for this session"
            )
            log.warning(f"{symbol}: {_skip_reason}")
            _stats["skipped_conf"] += 1
            write_neutral_signal(symbol, _skip_reason)
            return

        if signal_data.get("signal_blocked", False):
            block_msg = signal_data.get("news_warning", "unknown reason")[:80]
            log.warning(f"{symbol}: BACKEND BLOCKED — {block_msg}")
            _stats["skipped_blocked"] += 1
            write_neutral_signal(symbol, block_msg)
            return
        # [RULE-5] TREND ALIGNMENT FILTER
        trend_ok, trend_reason = check_trend_alignment(signal_data)
        if not trend_ok:
            _rej_msg = f"[TREND REJECTED] {trend_reason}"
            log.warning(f"[RULE-5] {symbol}: REJECTED -- {trend_reason}")
            _stats["skipped_trend"] += 1
            write_neutral_signal(symbol, _rej_msg)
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
                _stats["skipped_flip"] += 1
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
        force_refresh = file_age > 60  # [FIX-3] Forensic audit: reduced from 120s → 60s max staleness

        if prev and not force_refresh:
            if prev.get("direction") == new_dir and abs(prev.get("confidence", 0) - conf) < 5:
                return

        # Push notification trigger for high confidence signals (60-100%)
        is_high_conf = 60 <= conf <= 100
        is_valid_dir = new_dir in ("BUY", "SELL")

        if is_high_conf and is_valid_dir:
            is_new_or_changed = False
            if not prev:
                is_new_or_changed = True
            elif prev.get("direction") != new_dir:
                is_new_or_changed = True
            elif prev.get("confidence", 0) < 60:
                is_new_or_changed = True

            if is_new_or_changed:
                log.info(f"[FCM] High confidence signal detected: {symbol} {new_dir} ({conf}%) -> Broadcasting FCM...")
                threading.Thread(
                    target=send_signal_push_notification,
                    args=(signal_data, market),
                    daemon=True
                ).start()

        last_signals[symbol] = signal_data
        signal_data["timestamp"] = int(time.time())  # Always fresh timestamp on write
        signal_data["scalp_mode"] = FAST_SCALPING_MODE  # [v8.2 ML] Record active scalp mode
        write_file(f"bridge_signal_{symbol}.json", json.dumps(signal_data))
        _stats["written"] += 1
        log.info(f"[WRITE] {symbol}: {signal_data['direction']} conf:{conf}% scalp_mode={FAST_SCALPING_MODE} → signal file written")
        # === ML TRADE LOGGER — Log every signal written to EA ===
        if trade_logger:
            try:
                trade_logger.log_signal_sent(signal_data, api_response=data)
                log.debug(f"[ML] Signal logged: {symbol} {signal_data['direction']} {conf}%")
            except Exception as _ml_log_err:
                log.warning(f"[ML] log_signal_sent error (non-blocking): {_ml_log_err}")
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
    log.info(f"TigreTrade Signal Bridge v9.0 [NO-HEDGE]{mode_str}")
    log.info("=" * 65)
    log.info(f"  [RULE-1] PNL Monitor LOG-ONLY @ -${HARD_STOP_LOSS_THRESHOLD} (no hedge — SL protects)")
    log.info(f"  [RULE-2] 15-Minute Kill Switch ({POSITION_MAX_AGE_SECONDS}s)")
    log.info(f"  [RULE-3] 50% TP1 + Breakeven (buffer: ${HALFWAY_BREAKEVEN_BUFFER})")
    log.info(f"  [RULE-4] Target Lock & Sync (resync: {TPSL_RESYNC_INTERVAL}s)")
    log.info(f"  [RULE-5] Trend Alignment Filter (strict)")
    log.info(f"  [RULE-6] Session Quality Filter (NY≥70%, AfterHours≥75%)")
    log.info(f"  [HEARTBEAT] EA-live ping every 20s — ea_live=true on health endpoint")
    log.info("=" * 65)

    ensure_dirs()
    _load_entry_state()
    fetch_news_calendar()

    last_settings_time = 0
    last_signal_time = 0
    last_optimizer_time = 0
    last_audit_dump = 0
    last_ea_ping = 0       # [v8.1] EA-live heartbeat
    last_swing_shadow_time = 0        # [SWING SHADOW] evaluation cadence
    last_swing_shadow_resolve_time = 0  # [SWING SHADOW] outcome resolution cadence
    OPTIMIZER_INTERVAL = 1800
    EA_PING_INTERVAL = 20  # [v8.1] Ping backend every 20s to mark ea_live=True

    while True:
        now = time.time()

        # [SAFETY-STOP WATCHDOG] Check price feed status (every 0.2s)
        try:
            check_price_feed_watchdog()
        except Exception:
            pass

        # [RULE-1] PNL Monitor — log-only, runs in main loop every 30s
        try:
            run_hard_stop_check()
        except Exception:
            pass

        # [FAST-SCALPING] Monitor profit/loss of positions (every 0.2s)
        try:
            run_fast_scalping_monitor()
        except Exception:
            pass

        # [RULE-2] Kill Switch (every 1s)
        try:
            run_kill_switch()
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

        # Signal fetch loop (async thread so scalping monitor is NEVER blocked)
        if allowed_symbols and (now - last_signal_time) >= SIGNAL_INTERVAL:
            last_signal_time = now
            def _async_signals():
                for symbol in allowed_symbols:
                    market = detect_market(symbol)
                    fetch_signal(market, symbol)
                    time.sleep(0.1)
                _log_stats()
                log.info(f"Signal cycle | {get_session_name()} | {len(allowed_symbols)} symbols")
            threading.Thread(target=_async_signals, daemon=True).start()

        # [SWING SHADOW MODE] Virtual-only Swing evaluation — NEVER writes to
        # bridge_signal_{symbol}.json, NEVER touches real MT5 execution.
        # Real auto-trading remains 100% Scalp-only (see run_fast_scalping_monitor).
        if SWING_SHADOW_ENABLED and (now - last_swing_shadow_time) >= SWING_SHADOW_INTERVAL:
            last_swing_shadow_time = now
            threading.Thread(target=run_swing_shadow_evaluation, daemon=True).start()

        # [SWING SHADOW MODE] Resolve pending virtual outcomes (Shadow PnL)
        # so the ML auto-optimizer can gradually learn Swing confidence/weights.
        if SWING_SHADOW_ENABLED and (now - last_swing_shadow_resolve_time) >= SWING_SHADOW_RESOLVE_INTERVAL:
            last_swing_shadow_resolve_time = now
            threading.Thread(target=run_swing_shadow_resolution, daemon=True).start()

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

        # [v8.1] EA-live heartbeat — ping /mt5/prices every 20s
        # Tells the backend the bridge (file-based EA) is alive → ea_live=True
        if now - last_ea_ping >= EA_PING_INTERVAL:
            try:
                _ping_body = json.dumps({"action": "ping", "token": "", "prices": []}).encode()
                _ping_req = urllib.request.Request(
                    f"{API_URL}/mt5/prices",
                    data=_ping_body,
                    headers={"Content-Type": "application/json"},
                    method="POST"
                )
                with urllib.request.urlopen(_ping_req, timeout=3) as _r:
                    pass
                last_ea_ping = now
            except Exception:
                pass

        # Main loop sleep - 0.05s (50ms) for ultra-fast 20Hz scalping response
        time.sleep(0.05)


if __name__ == "__main__":
    validate_config()
    main()
