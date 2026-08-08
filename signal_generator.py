"""
TigreTrade - Signal Generator (Big 6 Production Edition)
Combines 6 golden strategies to generate high-quality trading signals
Uses ATR-based TP/SL for optimal risk management

BIG 6 STRATEGIES:
  1. Market Structure (CHoCH / BOS) — Trend direction
  2. Order Blocks + FVG — Supply/Demand zones (FVG مدمج كفلتر تأكيد)
  3. Volume Analysis — Breakout/reversal confirmation
  4. MACD — Momentum timing
  5. RSI — Overbought/Oversold scalping zones
  6. Stochastic RSI — Crossover timing (أسرع من RSI للسكالب)

CONFIDENCE RULES (dynamic, based on len(strategies)):
  3/6 agree ≈ 60% | 4/6 ≈ 80% | 6/6 = 100% | <3 = 0% BLOCKED
  FVG conflict = −15% penalty | OB conflict = −15% | Divergence = −10%
"""

from typing import List, Dict, Optional
from datetime import datetime, timedelta
import logging

from models.signal import (
    TradingSignal, SignalDirection, MarketType, 
    StrategyResult, SignalSummary
)
from strategies import (
    MarketStructureStrategy, OrderBlockStrategy,
    VolumeStrategy, MACDStrategy, RSIStrategy
)
from strategies.stoch_rsi_strategy import StochRSIStrategy
from strategies.candle_patterns import CandlePatternStrategy
from strategies.noise_zone_filter import NoiseZoneFilter
from core.session_manager import session_manager
from core.config import (
    ADX_SCALPING_REGIME_THRESHOLD,
    get_atr_multiplier, get_min_confidence, is_scalping_timeframe,
    get_max_spread, get_typical_spread, ENABLE_SPREAD_FILTER, ATR_PERIOD,
    RR_MULTIPLIERS, ENABLE_BREAKEVEN, MIN_STRATEGIES_AGREEING,
    AUTO_BLOCK_SPREAD_GOLD, AUTO_BLOCK_SPREAD_GOLD_PIPS,
    MOVE_SL_TO_ENTRY_AT_TP1, SL_TO_ENTRY_OFFSET_PIPS,
    MIN_RISK_REWARD_RATIO, MAX_SL_PIPS,
    ENABLE_VOLATILITY_STATE_SL, get_gold_volatility_sl,
    BIG6_STRATEGY_COUNT, DEFAULT_STRATEGY_WEIGHT,
    DYNAMIC_WEIGHTS_ENABLED, ADX_REGIME_THRESHOLD,
    DYNAMIC_WEIGHT_PRESETS, MIN_WEIGHTED_SCORE,
    calculate_smart_lot, DEFAULT_BALANCE, DEFAULT_RISK_PERCENT,
    ENABLE_TREND_FILTER_SCALPING
)

# ================================================================
# MODULE-LEVEL LOGGER — يظهر في journalctl -u tigretrade
# استخدم: journalctl -u tigretrade -f | grep -E "CONF-AUDIT|BASE CONFIDENCE|PENALTY|VETO|MATH"
# ================================================================
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)   # Must be set unconditionally (uvicorn doesn't set child loggers)
if not logger.handlers:
    _log_handler = logging.StreamHandler()   # stderr → captured by systemd/journalctl
    _log_handler.setLevel(logging.DEBUG)
    _log_handler.setFormatter(
        logging.Formatter("%(levelname)s [%(name)s]: %(message)s")
    )
    logger.addHandler(_log_handler)
logger.propagate = True   # also pass to uvicorn root handler


class SignalGenerator:
    """
    BIG 6 Signal Generator — Dynamic Weighted Strategies
    
    Calculates TP1, TP2, TP3, Stop Loss using ATR (Average True Range)
    R:R Based: TP = Entry + (SL_Distance × Multiplier)
    
    THE BIG 6:
    1. Market Structure (CHoCH/BOS) — Trend direction & structure breaks
    2. Order Blocks — Institutional supply/demand zones
    3. Volume Analysis — Breakout/reversal confirmation
    4. MACD — Momentum & timing
    5. RSI — Overbought/Oversold scalping zones
    6. FVG (OB-FVG) — Confirmation filter (penalty/bonus, not a voting strategy)
    
    CONFIDENCE SCORING (dynamic — based on actual strategy count):
    - 3/N agree ≈ 60%
    - 4/N agree ≈ 80%
    - N/N agree = 100%
    - <3 agree  = 0% (BLOCKED)
    - FVG conflict = −25% confidence penalty
    """
    
    # Fallback SL percentages if ATR fails
    FALLBACK_SL_CONFIG = {
        "1m":    {"sl_crypto": 0.2,  "sl_forex": 0.1},
        "5m":    {"sl_crypto": 0.3,  "sl_forex": 0.15},
        "15m":   {"sl_crypto": 0.4,  "sl_forex": 0.2},
        "15min": {"sl_crypto": 0.4,  "sl_forex": 0.2},
        "30m":   {"sl_crypto": 0.6,  "sl_forex": 0.3},
        "30min": {"sl_crypto": 0.6,  "sl_forex": 0.3},
        "1h":    {"sl_crypto": 1.0,  "sl_forex": 0.25},  # Gold H1 fallback: 0.25% = ~$10.8
        "1hour": {"sl_crypto": 1.0,  "sl_forex": 0.25},  # Alias
        "4h":    {"sl_crypto": 1.5,  "sl_forex": 0.5},
        "4hour": {"sl_crypto": 1.5,  "sl_forex": 0.5},   # Alias
        "1d":    {"sl_crypto": 2.5,  "sl_forex": 1.0},
        "1day":  {"sl_crypto": 2.5,  "sl_forex": 1.0},   # Alias
        "1w":    {"sl_crypto": 4.0,  "sl_forex": 1.5},
        "1week": {"sl_crypto": 4.0,  "sl_forex": 1.5},   # Alias
    }

    DEFAULT_CONFIG = {"sl_crypto": 1.0, "sl_forex": 0.25}
    
    # Big 5 strategy name constants for conflict detection
    STRATEGY_MARKET_STRUCTURE = "Market Structure"
    STRATEGY_ORDER_BLOCKS = "Order Blocks"
    STRATEGY_VOLUME = "Volume Analysis"
    STRATEGY_MACD = "MACD"
    STRATEGY_RSI = "RSI"
    
    def __init__(self):
        # BIG 6: 6 golden strategies with dynamic weights per regime
        self.strategies = [
            MarketStructureStrategy(),  # CHoCH/BOS trend direction
            OrderBlockStrategy(),       # Supply/demand zones + FVG filter
            VolumeStrategy(),           # Volume confirmation
            MACDStrategy(),             # Momentum timing
            RSIStrategy(),              # Overbought/oversold
            StochRSIStrategy(),         # [Big 6] Stochastic RSI — crossover timing أسرع للسكالب
        ]

        # Noise Zone Filter — منطقة النخر (TigreTrade v10)
        # FIX: modulo_step changed 10 → 50 because XAUUSD at $4500+ moves $10-30/candle
        # so every $10 boundary was always blocking. Now only $50 major levels
        # (4500, 4550, 4600...) are noise zones, which are the real psychological levels.
        self._nzf = NoiseZoneFilter(buffer_points=20, symbol="XAUUSD", modulo_step=50.0)
        
        # Set equal weights
        self._update_strategy_weights()
        
        # [ML] ML OPTIMIZER INTEGRATION — Phase 2/3 auto-adjustment
        try:
            from ml.auto_optimizer import optimizer as _ml_opt
            self._ml_optimizer = _ml_opt
            print("[ML] Optimizer connected to SignalGenerator")
        except Exception as e:
            self._ml_optimizer = None
            print(f"[ML] Optimizer not available: {e}")
        
        # Candle pattern confirmation filter (KISS — not a voting strategy)
        self._candle_filter = CandlePatternStrategy()
        
        # Cache for flip prevention
        self._last_signals = {}  # {symbol: {"direction": "BUY", "timestamp": datetime}}
        
        # [ML] ML R:R overrides (set by _apply_ml_overrides)
        self._ml_rr_overrides = None

        # ============================================================
        # PAIR COOL-DOWN — Anti-Revenge-Trading Protection (v2)
        # After a SL hit on a symbol, block new signals for COOLDOWN_MINUTES.
        # Prevents the bot from immediately re-entering the same losing trade.
        #
        # Structure: {symbol_tf_key: {"expires_at": datetime, "losing_direction": str}}
        # Key = f"{symbol}_{timeframe}" so XAUUSD_1h and XAUUSD_15m are independent.
        #
        # Smart V-Reversal Exception:
        #   If the new signal is OPPOSITE to the losing trade direction AND
        #   confidence >= SL_COOLDOWN_VREVERSAL_MIN_CONFIDENCE (65%), the
        #   cool-down is bypassed — a strong counter-move is a valid opportunity.
        #   Same-direction signals are ALWAYS blocked, no exception.
        # ============================================================
        self._sl_cooldown_registry: dict = {}   # {f"{symbol}_{tf}": {"expires_at": datetime, "losing_direction": str}}
        self.SL_COOLDOWN_MINUTES: int = 30       # configurable — 30 min default
        self.SL_COOLDOWN_VREVERSAL_MIN_CONFIDENCE: int = 65  # min confidence to bypass cooldown on V-reversal

    # ============================================================
    # PUBLIC API: Pair Cool-down management
    # Called by routes.py when EA reports a SL hit.
    # ============================================================

    def register_sl_hit(self, symbol: str, timeframe: str, losing_direction: str = "") -> None:
        """
        Register a Stop-Loss hit for a symbol+timeframe pair.
        Blocks new signals for SL_COOLDOWN_MINUTES after this call.

        Args:
            symbol:            Trading symbol (e.g. "XAUUSD")
            timeframe:         Timeframe string (e.g. "15m", "1h")
            losing_direction:  Direction of the trade that was stopped out
                               ("BUY" or "SELL"). Used for Smart V-Reversal
                               Exception. Pass "" if unknown.

        Called from: POST /api/sl-hit  (EA reports SL hit)
        """
        key = f"{symbol.upper()}_{timeframe}"
        expires_at = datetime.utcnow() + timedelta(minutes=self.SL_COOLDOWN_MINUTES)
        losing_dir = losing_direction.upper().strip() if losing_direction else ""
        self._sl_cooldown_registry[key] = {
            "expires_at": expires_at,
            "losing_direction": losing_dir,
        }
        dir_label = f" (losing trade was {losing_dir})" if losing_dir else ""
        print(
            f"[COOLDOWN] [SL-HIT] registered: {symbol} {timeframe}{dir_label} -- "
            f"new signals blocked until {expires_at.strftime('%H:%M:%S')} UTC "
            f"({self.SL_COOLDOWN_MINUTES} min cool-down)"
        )

    def is_in_cooldown(self, symbol: str, timeframe: str) -> tuple:
        """
        Check if a symbol+timeframe is currently in SL cool-down.

        Returns:
            (in_cooldown: bool, seconds_remaining: float, losing_direction: str)
            - in_cooldown:       True if still within the cool-down window
            - seconds_remaining: Exact seconds left (0.0 if not in cooldown)
            - losing_direction:  "BUY" / "SELL" / "" — direction of the trade
                                 that triggered the cooldown (empty if unknown)
        """
        key = f"{symbol.upper()}_{timeframe}"
        entry = self._sl_cooldown_registry.get(key)
        if entry is None:
            return False, 0.0, ""
        now = datetime.utcnow()
        expires_at = entry["expires_at"]
        if now >= expires_at:
            # Cool-down expired — clean up
            del self._sl_cooldown_registry[key]
            return False, 0.0, ""
        remaining_seconds = (expires_at - now).total_seconds()
        losing_dir = entry.get("losing_direction", "")
        return True, remaining_seconds, losing_dir

    def _calculate_h4_ema200(self, klines: List[Dict]) -> tuple:
        """
        H4 EMA 200 MACRO TREND FILTER — builds H4 bars from the incoming klines
        (assumed to be M5 data: 48 M5 bars = 1 H4 bar) and computes EMA(200).

        Safe Fallback: if fewer than 200 H4 bars are available, returns
        (None, None, None) so the caller can skip the filter gracefully.

        Returns:
            (ema200: float | None,
             h4_atr: float | None,
             h4_bar_count: int)
            - ema200:       EMA(200) value on H4 closes, or None if insufficient data
            - h4_atr:       ATR(14) on H4 bars (used for parabolic-distance check)
            - h4_bar_count: number of H4 bars synthesised (for log messages)
        """
        # ── Build H4 bars from M5 klines (48 M5 bars = 4 hours) ────────────
        h4_klines: List[Dict] = []
        step = 48  # 48 × 5-min bars = 240 min = 4 h
        for i in range(0, len(klines) - (step - 1), step):
            block = klines[i: i + step]
            h4_klines.append({
                "open":   block[0]["open"],
                "high":   max(c["high"] for c in block),
                "low":    min(c["low"]  for c in block),
                "close":  block[-1]["close"],
                "volume": sum(c.get("volume", 0) for c in block),
            })

        h4_bar_count = len(h4_klines)

        # ── Need at least 200 H4 bars for EMA(200) ──────────────────────────
        # 200 H4 bars × 48 M5 bars = 9 600 M5 bars.
        # Most feeds provide 1 000 M5 bars → ~20 H4 bars.
        # Fallback: use all available bars with a minimum of 20.
        MIN_H4_BARS = 20
        if h4_bar_count < MIN_H4_BARS:
            return None, None, h4_bar_count

        h4_closes = [float(c["close"]) for c in h4_klines]

        # ── EMA(200) — or EMA(N) where N = min(200, available bars - 1) ─────
        ema_period = min(200, h4_bar_count - 1)
        multiplier = 2.0 / (ema_period + 1)
        ema = h4_closes[0]
        for price in h4_closes[1:]:
            ema = (price - ema) * multiplier + ema

        # ── H4 ATR(14) for parabolic-distance check ──────────────────────────
        h4_atr: Optional[float] = None
        if h4_bar_count >= 15:
            tr_list = []
            for i in range(1, len(h4_klines)):
                hi  = h4_klines[i]["high"]
                lo  = h4_klines[i]["low"]
                pc  = h4_klines[i - 1]["close"]
                tr_list.append(max(hi - lo, abs(hi - pc), abs(lo - pc)))
            atr_period = 14
            if len(tr_list) >= atr_period:
                h4_atr = sum(tr_list[:atr_period]) / atr_period
                for tr in tr_list[atr_period:]:
                    h4_atr = (h4_atr * (atr_period - 1) + tr) / atr_period
                h4_atr = round(h4_atr, 4)

        return round(ema, 5), h4_atr, h4_bar_count

    def _update_strategy_weights(self, timeframe: str = "1h", adx_value: float = None):
        """
        DYNAMIC WEIGHT SYSTEM — Weights change based on ADX market regime
        
        Trending (ADX >= 25): Market Structure & MACD get more weight
        Ranging  (ADX <  25): RSI & Order Blocks get more weight
        Scalping (M1/M5/M15): RSI + MACD dominate; Market Structure reduced
        Fallback: Equal 20% each when ADX unavailable
        
        Fix 4: Scalping timeframes now use a dedicated "scalping" preset that
        prioritises short-term momentum (RSI/MACD) and de-weights H1/Swing-biased
        Market Structure so M15 Price Action is not overridden by higher-TF bias.
        """
        if not DYNAMIC_WEIGHTS_ENABLED or adx_value is None:
            for strategy in self.strategies:
                strategy.weight = DEFAULT_STRATEGY_WEIGHT  # equal-weight fallback when ADX unavailable
            return "equal"

        # Fix 4: Scalping timeframes get their own weight preset regardless of ADX regime
        if is_scalping_timeframe(timeframe):
            regime = "scalping"
        else:
            # Classify market regime by ADX for non-scalping timeframes
            regime = "trending" if adx_value >= ADX_REGIME_THRESHOLD else "ranging"

        presets = DYNAMIC_WEIGHT_PRESETS.get(regime, {})
        
        for strategy in self.strategies:
            strategy.weight = presets.get(strategy.name, DEFAULT_STRATEGY_WEIGHT)
        
        weights_str = ", ".join([f"{s.name}={s.weight:.2f}" for s in self.strategies])
        print(f"[WEIGHTS] DYNAMIC WEIGHTS [{regime.upper()}] (ADX={adx_value:.1f}, TF={timeframe}): {weights_str}")
        return regime
    
    def _apply_ml_overrides(self):
        """
        ML OVERRIDE SYSTEM — Apply learned adjustments on top of ADX weights
        
        Phase 2 (50-99 trades): Cautious — ±10% max weight delta
        Phase 3 (100+ trades): Full control — ±40% max weight delta
        
        Also handles:
        - Strategy disabling (WR < 30% with 10+ trades -> 48h cool-down)
        - RSI threshold adjustments
        """
        if not self._ml_optimizer:
            return
        
        try:
            overrides = self._ml_optimizer.get_overrides()
            if not overrides.get("enabled"):
                return
            
            phase = overrides.get("phase", "recommending")
            # Phase 2: cautious ±10%, Phase 3: full ±40%
            max_delta = overrides.get("max_weight_delta", 0.10 if phase == "recommending" else 0.40)
            
            # --- Apply ML weight adjustments (clamped by max_delta) ---
            adjustments = overrides.get("adjustments", {})
            
            # Format 1: nested {"strategy_weights": {"MACD": 0.25, ...}}
            ml_weights = adjustments.get("strategy_weights", {})
            
            # Format 2: flat {"weight_boost_MACD": 0.81, ...} — from auto_optimizer
            if not ml_weights:
                for key, val in adjustments.items():
                    if key.startswith("weight_boost_"):
                        strat_name = key.replace("weight_boost_", "")
                        ml_weights[strat_name] = val  # val = win_rate (0.0-1.0)
            
            if ml_weights:
                for strategy in self.strategies:
                    if strategy.name in ml_weights:
                        current = strategy.weight
                        # Target = win_rate as weight (e.g., MACD WR=81% -> target=0.81)
                        # But we normalize later, so use relative boost
                        win_rate = ml_weights[strategy.name]
                        # Boost/reduce weight proportionally to win rate vs average
                        avg_wr = sum(ml_weights.values()) / len(ml_weights) if ml_weights else 0.5
                        if avg_wr > 0:
                            factor = win_rate / avg_wr  # >1 = boost, <1 = reduce
                            target = current * factor
                        else:
                            target = current
                        # Clamp change to max_delta from current ADX-based weight
                        clamped = max(current - max_delta, min(current + max_delta, target))
                        strategy.weight = max(0.05, clamped)  # Never below 5%
                
                ml_str = ", ".join([f"{s.name}={s.weight:.2f}" for s in self.strategies])
                print(f"[ML] OVERRIDE [{phase.upper()}] (±{max_delta:.0%} max): {ml_str}")

            
            # --- Disable losing strategies (WR < 30%, 10+ trades, 48h cool-down) ---
            for strategy in self.strategies:
                if self._ml_optimizer.is_strategy_disabled(strategy.name):
                    strategy.weight = 0.0
                    print(f"[ML] DISABLED: {strategy.name} (WR < 30%, 10+ trades)")
            
            # --- Normalize weights to sum ≈ 1.0 (skip disabled) ---
            active_strategies = [s for s in self.strategies if s.weight > 0]
            if active_strategies:
                total_w = sum(s.weight for s in active_strategies)
                if total_w > 0 and abs(total_w - 1.0) > 0.01:
                    for s in active_strategies:
                        s.weight = round(s.weight / total_w, 3)
            
            # --- Session-Aware Weight Penalty ---
            # If current trading session has poor win rate (< 40%, ≥5 trades),
            # reduce all strategy weights by 20% to lower signal confidence.
            # Uses session_stats already computed by auto_optimizer.
            try:
                session_stats = (
                    overrides.get("adjustments", {}).get("session_stats")
                    or overrides.get("session_stats", {})
                )
                if session_stats:
                    hour_utc = datetime.utcnow().hour
                    if 0 <= hour_utc < 8:
                        current_session = "Asian"
                    elif 8 <= hour_utc < 13:
                        current_session = "London"
                    else:
                        current_session = "NY"

                    sess_data = session_stats.get(current_session, {})
                    sess_wr = sess_data.get("win_rate", 1.0)
                    sess_total = sess_data.get("total", 0)

                    if sess_total >= 5 and sess_wr < 0.60:
                        for s in self.strategies:
                            if s.weight > 0:
                                s.weight = round(s.weight * 0.80, 3)
                        print(
                            f"[ML] SESSION PENALTY: {current_session} "
                            f"WR={sess_wr:.0%} ({sess_total} trades) → all weights ×0.80"
                        )
                    elif sess_total >= 5:
                        print(
                            f"[ML] SESSION OK: {current_session} "
                            f"WR={sess_wr:.0%} ({sess_total} trades)"
                        )
            except Exception as _sess_e:
                print(f"[ML] Session penalty error (non-blocking): {_sess_e}")

            # --- R:R Multiplier Overrides (Phase 2/3) ---
            ml_rr = adjustments.get("rr_multipliers") or overrides.get("rr_multipliers")
            if ml_rr:
                self._ml_rr_overrides = ml_rr
                print(f"[ML] R:R OVERRIDE [{phase.upper()}]: TP1={ml_rr.get('TP1', '?')}, TP2={ml_rr.get('TP2', '?')}, TP3={ml_rr.get('TP3', '?')}")
            else:
                self._ml_rr_overrides = None
        
        except Exception as e:
            print(f"[ML] Override error (non-blocking): {e}")
    
    def _calculate_entry_zone(
        self, 
        klines: List[Dict], 
        current_price: float, 
        direction: SignalDirection,
        decimals: int = 5,
        timeframe: str = "1h"
    ) -> dict:
        """
        Calculate optimal entry zone based on timeframe
        
        - Scalping (1m, 5m, 15m): Always "ادخل الآن" - immediate entry
        - Swing (4h, 1d, 1w): Shows entry zone with ATR-based range
        
        Returns:
            dict with optimal_entry, entry_zone_low, entry_zone_high, 
            wait_for_entry, entry_recommendation, nearest_support, nearest_resistance
        """
        is_scalping = is_scalping_timeframe(timeframe)
        
        # Get S/R strategy instance for support/resistance info only
        sr_strategy = None
        for strategy in self.strategies:
            if strategy.name == "Support/Resistance":
                sr_strategy = strategy
                break
        
        # Find nearest S/R levels for display purposes only
        nearest_support = None
        nearest_resistance = None
        
        if sr_strategy and len(klines) >= 50:
            supports, resistances = sr_strategy._find_sr_levels(klines)
            
            if supports:
                below_supports = [s for s in supports if s < current_price]
                if below_supports:
                    nearest_support = round(max(below_supports), decimals)
            
            if resistances:
                above_resistances = [r for r in resistances if r > current_price]
                if above_resistances:
                    nearest_resistance = round(min(above_resistances), decimals)
        
        # SCALPING: Always immediate entry - no waiting!
        if is_scalping:
            return {
                "optimal_entry": round(current_price, decimals),
                "entry_zone_low": round(current_price, decimals),
                "entry_zone_high": round(current_price, decimals),
                "wait_for_entry": False,
                "entry_recommendation": "Enter now at current price",
                "nearest_support": nearest_support,
                "nearest_resistance": nearest_resistance
            }
        
        # SWING/INTRADAY: Calculate zone with ATR
        atr = self._calculate_atr(klines)
        zone_width = atr * 0.3 if atr > 0 else current_price * 0.002
        
        # SANITY CHECK: Entry zone must be within 5×ATR of current price
        max_distance = atr * 5 if atr > 0 else current_price * 0.02
        
        if direction == SignalDirection.BUY:
            # For BUY: zone is slightly below current price
            zone_low = round(current_price - min(zone_width, max_distance), decimals)
            zone_high = round(current_price, decimals)
            recommendation = f"Entry zone: {zone_low} - {zone_high}"
        else:
            # For SELL: zone is slightly above current price
            zone_low = round(current_price, decimals)
            zone_high = round(current_price + min(zone_width, max_distance), decimals)
            recommendation = f"Entry zone: {zone_low} - {zone_high}"
        
        return {
            "optimal_entry": round(current_price, decimals),
            "entry_zone_low": zone_low,
            "entry_zone_high": zone_high,
            "wait_for_entry": False,
            "entry_recommendation": recommendation,
            "nearest_support": nearest_support,
            "nearest_resistance": nearest_resistance
        }
    
    def _calculate_atr(self, klines: List[Dict], period: int = ATR_PERIOD) -> float:
        """
        Calculate Average True Range (ATR) using Wilder's Smoothing (SMMA)
        
        [FIX v11] Changed from simple SMA to Wilder's Smoothing to match MT5:
        - Old: ATR = sum(TR[-period:]) / period  (SMA — diverges from MT5)
        - New: ATR = (ATR_prev × (n-1) + TR_current) / n  (Wilder's — matches MT5 99%+)
        
        True Range = max(High-Low, |High-PrevClose|, |Low-PrevClose|)
        
        Args:
            klines: OHLCV data
            period: ATR period (default 14)
        
        Returns:
            ATR value in price units
        """
        if len(klines) < period + 1:
            return 0.0
        
        true_ranges = []
        
        for i in range(1, len(klines)):
            high = klines[i]["high"]
            low = klines[i]["low"]
            prev_close = klines[i-1]["close"]
            
            tr = max(
                high - low,
                abs(high - prev_close),
                abs(low - prev_close)
            )
            true_ranges.append(tr)
        
        if len(true_ranges) < period:
            return 0.0
        
        # ================================================================
        # WILDER'S SMOOTHING — Matches MT5 ATR exactly
        # ================================================================
        # Step 1: Simple average of first N periods (seed value)
        atr = sum(true_ranges[:period]) / period
        
        # Step 2: Apply Wilder's smoothing for the remaining values
        # Formula: ATR = (ATR_prev × (period-1) + TR_current) / period
        for tr in true_ranges[period:]:
            atr = (atr * (period - 1) + tr) / period
        
        return round(atr, 4)

    
    def _calculate_rsi(self, klines: List[Dict], period: int = 14) -> float:
        """
        Calculate Relative Strength Index (RSI) using Wilder's Smoothing (SMMA)
        
        MT5 COMPATIBLE: Uses Wilder's Smoothing method (not SMA/EMA)
        Formula: SMMA(n) = (SMMA(n-1) * (period-1) + value) / period
        
        This matches MT5's RSI calculation exactly.
        
        Returns:
            RSI value (0-100) or None if insufficient data
        """
        if len(klines) < period + 1:
            return None
        
        closes = [k["close"] for k in klines]
        
        # Calculate price changes
        gains = []
        losses = []
        
        for i in range(1, len(closes)):
            change = closes[i] - closes[i-1]
            if change > 0:
                gains.append(change)
                losses.append(0)
            else:
                gains.append(0)
                losses.append(abs(change))
        
        if len(gains) < period:
            return None
        
        # ================================================================
        # WILDER'S SMOOTHING (SMMA) - Matches MT5 exactly
        # ================================================================
        
        # First average: Simple average of first N periods
        avg_gain = sum(gains[:period]) / period
        avg_loss = sum(losses[:period]) / period
        
        # Apply Wilder's smoothing for remaining values
        # Formula: SMMA = (prev_SMMA * (period-1) + current_value) / period
        for i in range(period, len(gains)):
            avg_gain = (avg_gain * (period - 1) + gains[i]) / period
            avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        
        # Calculate RSI
        if avg_loss == 0:
            return 100.0  # All gains, max RSI
        
        rs = avg_gain / avg_loss
        rsi = 100 - (100 / (1 + rs))
        
        return round(rsi, 2)
    
    def _detect_divergence(self, klines: List[Dict], lookback: int = 14) -> Dict:
        """
        DIVERGENCE DETECTION - Powerful reversal signal
        
        Regular Bearish Divergence: Price makes higher high, but RSI makes lower high
        -> Strong warning of potential downward reversal
        
        Regular Bullish Divergence: Price makes lower low, but RSI makes higher low
        -> Strong warning of potential upward reversal
        
        Hidden Bearish: Price makes lower high, RSI makes higher high -> Trend continuation (down)
        Hidden Bullish: Price makes higher low, RSI makes lower low -> Trend continuation (up)
        
        Returns:
            Dictionary with divergence data:
            - has_divergence: bool
            - divergence_type: "bullish", "bearish", "hidden_bullish", "hidden_bearish", None
            - warning_message: str for display
            - strength: 0-100 (how strong the divergence is)
        """
        result = {
            "has_divergence": False,
            "divergence_type": None,
            "warning_message": None,
            "strength": 0
        }
        
        if len(klines) < lookback + 5:
            return result
        
        # Get price highs and lows
        closes = [k["close"] for k in klines]
        highs = [k["high"] for k in klines]
        lows = [k["low"] for k in klines]
        
        # Calculate RSI for each bar
        rsi_values = []
        period = 14
        
        for i in range(period + 1, len(closes)):
            subset = closes[:i+1]
            gains = []
            losses = []
            
            for j in range(1, len(subset)):
                change = subset[j] - subset[j-1]
                if change > 0:
                    gains.append(change)
                    losses.append(0)
                else:
                    gains.append(0)
                    losses.append(abs(change))
            
            if len(gains) >= period:
                avg_gain = sum(gains[-period:]) / period
                avg_loss = sum(losses[-period:]) / period
                
                if avg_loss == 0:
                    rsi_values.append(100)
                else:
                    rs = avg_gain / avg_loss
                    rsi_values.append(100 - (100 / (1 + rs)))
            else:
                rsi_values.append(50)  # Default neutral
        
        if len(rsi_values) < lookback:
            return result
        
        # Find swing highs/lows in last N bars
        recent_highs = highs[-lookback:]
        recent_lows = lows[-lookback:]
        recent_rsi = rsi_values[-lookback:]
        
        # Find peak positions
        price_high_idx = recent_highs.index(max(recent_highs))
        price_low_idx = recent_lows.index(min(recent_lows))
        
        # Compare current price swing with previous
        current_price_high = recent_highs[-1]
        current_price_low = recent_lows[-1]
        prev_price_high = max(recent_highs[:-3]) if len(recent_highs) > 3 else recent_highs[0]
        prev_price_low = min(recent_lows[:-3]) if len(recent_lows) > 3 else recent_lows[0]
        
        current_rsi = recent_rsi[-1]
        prev_rsi_at_high = max(recent_rsi[:-3]) if len(recent_rsi) > 3 else recent_rsi[0]
        prev_rsi_at_low = min(recent_rsi[:-3]) if len(recent_rsi) > 3 else recent_rsi[0]
        
        # REGULAR BEARISH DIVERGENCE: Price higher high, RSI lower high
        if current_price_high > prev_price_high * 0.998 and current_rsi < prev_rsi_at_high - 3:
            result["has_divergence"] = True
            result["divergence_type"] = "bearish"
            result["warning_message"] = f"[WARN] BEARISH DIVERGENCE: Price making higher high but RSI declining ({current_rsi:.0f} vs {prev_rsi_at_high:.0f}). Potential reversal down!"
            result["strength"] = min(80, int(abs(prev_rsi_at_high - current_rsi) * 4))
            
        # REGULAR BULLISH DIVERGENCE: Price lower low, RSI higher low
        elif current_price_low < prev_price_low * 1.002 and current_rsi > prev_rsi_at_low + 3:
            result["has_divergence"] = True
            result["divergence_type"] = "bullish"
            result["warning_message"] = f"[UP] BULLISH DIVERGENCE: Price making lower low but RSI rising ({current_rsi:.0f} vs {prev_rsi_at_low:.0f}). Potential reversal up!"
            result["strength"] = min(80, int(abs(current_rsi - prev_rsi_at_low) * 4))
            
        # HIDDEN BEARISH: Price lower high, RSI higher high - continuation down
        elif current_price_high < prev_price_high * 0.998 and current_rsi > prev_rsi_at_high + 2:
            result["has_divergence"] = True
            result["divergence_type"] = "hidden_bearish"
            result["warning_message"] = f"[DOWN] Hidden Divergence: Downtrend likely to continue"
            result["strength"] = min(60, int(abs(current_rsi - prev_rsi_at_high) * 3))
            
        # HIDDEN BULLISH: Price higher low, RSI lower low - continuation up
        elif current_price_low > prev_price_low * 1.002 and current_rsi < prev_rsi_at_low - 2:
            result["has_divergence"] = True
            result["divergence_type"] = "hidden_bullish"  
            result["warning_message"] = f"[UP] Hidden Divergence: Uptrend likely to continue"
            result["strength"] = min(60, int(abs(prev_rsi_at_low - current_rsi) * 3))
        
        return result
    
    def _calculate_ema(self, data: List[float], period: int) -> List[float]:
        """
        Calculate Exponential Moving Average (EMA)
        
        MT5 COMPATIBLE: Uses standard EMA formula
        EMA = Price * K + EMA(prev) * (1 - K)
        where K = 2 / (period + 1)
        """
        if len(data) < period:
            return []
            
        ema = []
        multiplier = 2 / (period + 1)
        
        # Start with SMA for first value (MT5 standard)
        sma = sum(data[:period]) / period
        ema.append(sma)
        
        # Calculate EMA for rest
        for price in data[period:]:
            ema_value = (price * multiplier) + (ema[-1] * (1 - multiplier))
            ema.append(ema_value)
        
        return ema
        
    def _calculate_macd(self, klines: List[Dict], fast: int = 12, slow: int = 26, signal: int = 9):
        """
        Calculate MACD, Signal line, and Histogram — MT5 COMPATIBLE

        Audit Fix 2: MT5 MACD(12,26,9) uses:
          - MACD Line   = EMA(12) - EMA(26)          [on Close prices]
          - Signal Line = EMA(9) of MACD Line         ← EMA, NOT SMA!
          - Histogram   = MACD Line - Signal Line

        Previous code used SMA for the signal line which produced a different
        (smoother, lagging) value vs MT5.  Switching to EMA aligns with MT5.

        Scaling note: MACD values are in price units (e.g. for XAUUSD M15 the
        typical range is ±1–5).  Large values (20+) indicate H1/H4 candles are
        being used instead of M15 — fixed by the TIMEFRAME_MAP patch in
        metaapi_service.py.
        """
        if len(klines) < slow + signal:
            return None, None, None

        closes = [k["close"] for k in klines]

        # Fast and slow EMAs (using Close prices — MT5 standard)
        fast_ema = self._calculate_ema(closes, fast)
        slow_ema = self._calculate_ema(closes, slow)

        if not fast_ema or not slow_ema:
            return None, None, None

        # Align lengths
        min_len = min(len(fast_ema), len(slow_ema))
        fast_ema = fast_ema[-min_len:]
        slow_ema = slow_ema[-min_len:]

        # MACD line = Fast EMA - Slow EMA
        macd_line = [fast_ema[i] - slow_ema[i] for i in range(min_len)]

        # Signal line = EMA(9) of MACD line — MT5 uses EMA not SMA!
        if len(macd_line) < signal:
            return None, None, None

        signal_line = self._calculate_ema(macd_line, signal)

        if not signal_line:
            return None, None, None

        # Align MACD line with signal line (EMA output length = input length)
        macd_line = macd_line[-len(signal_line):]
        
        # Histogram = MACD - Signal
        histogram = [macd_line[i] - signal_line[i] for i in range(len(signal_line))]
        
        return macd_line[-1], signal_line[-1], histogram[-1]
    
    def _check_momentum_confirmation(
        self, 
        direction: str, 
        rsi_value: float, 
        macd_line: float, 
        macd_signal: float
    ) -> tuple:
        """
        Check momentum confirmation for entry
        
        MT5 COMPATIBLE LOGIC:
        - BUY: RSI > 50 AND MACD > Signal
        - SELL: RSI < 50 AND MACD < Signal
        
        Returns:
            Tuple of (is_confirmed: bool, message: str)
        """
        if direction == "BUY":
            rsi_ok = rsi_value > 50
            macd_ok = macd_line > macd_signal
            
            if rsi_ok and macd_ok:
                return True, "[OK] Momentum confirmed: RSI > 50 + MACD crossover"
            elif not rsi_ok:
                return False, f"[WARN] Weak momentum: RSI at {rsi_value:.1f} < 50"
            else:
                return False, "[WARN] Weak momentum: MACD below signal line"
        
        else:  # SELL
            rsi_ok = rsi_value < 50
            macd_ok = macd_line < macd_signal
            
            if rsi_ok and macd_ok:
                return True, "[OK] Momentum confirmed: RSI < 50 + MACD crossover"
            elif not rsi_ok:
                return False, f"[WARN] Weak momentum: RSI at {rsi_value:.1f} > 50"
            else:
                return False, "[WARN] Weak momentum: MACD above signal line"
    
    def _check_adx_trend_strength(self, adx_value: float, min_adx: float = 25.0) -> tuple:
        """
        ADX Chop Filter - Block signals in ranging market
        
        MT5 LOGIC:
        - ADX >= 25: Trending market, signals reliable
        - ADX < 25: Ranging/choppy market, signals unreliable
        
        Returns:
            Tuple of (is_trending: bool, message: str)
        """
        if adx_value >= min_adx:
            return True, f"[OK] Trending market: ADX at {adx_value:.1f}"
        else:
            return False, f"[WARN] Market ranging (ADX={adx_value:.1f} < 25) - Signals unreliable"

    def _wilder_smooth(self, data: List[float], period: int) -> List[float]:
        """Wilder's smoothing method"""
        if len(data) < period:
            return []
        
        result = []
        # First value is simple average
        first_val = sum(data[:period]) / period
        result.append(first_val)
        
        # Subsequent values use Wilder's smoothing
        for i in range(period, len(data)):
            smoothed = (result[-1] * (period - 1) + data[i]) / period
            result.append(smoothed)
        
        return result

    def _calculate_adx(self, klines: List[Dict], period: int = 14):
        """Calculate ADX, +DI, and -DI"""
        if len(klines) < period * 2 + 2:
            return None, None, None
        
        # Calculate True Range, +DM, -DM
        tr_list = []
        plus_dm_list = []
        minus_dm_list = []
        
        for i in range(1, len(klines)):
            high = klines[i]["high"]
            low = klines[i]["low"]
            prev_close = klines[i-1]["close"]
            prev_high = klines[i-1]["high"]
            prev_low = klines[i-1]["low"]
            
            # True Range
            tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
            tr_list.append(tr)
            
            # Directional Movement
            up_move = high - prev_high
            down_move = prev_low - low
            
            if up_move > down_move and up_move > 0:
                plus_dm_list.append(up_move)
            else:
                plus_dm_list.append(0)
            
            if down_move > up_move and down_move > 0:
                minus_dm_list.append(down_move)
            else:
                minus_dm_list.append(0)
        
        # Smoothed averages (Wilder's smoothing)
        atr = self._wilder_smooth(tr_list, period)
        plus_dm_smooth = self._wilder_smooth(plus_dm_list, period)
        minus_dm_smooth = self._wilder_smooth(minus_dm_list, period)
        
        if len(atr) < 2 or atr[-1] == 0:
            return None, None, None
        
        # Current DI values
        plus_di = (plus_dm_smooth[-1] / atr[-1]) * 100
        minus_di = (minus_dm_smooth[-1] / atr[-1]) * 100
        
        # Calculate DX values
        dx_list = []
        for i in range(len(atr)):
            if atr[i] > 0:
                pdi = (plus_dm_smooth[i] / atr[i]) * 100
                mdi = (minus_dm_smooth[i] / atr[i]) * 100
                if pdi + mdi > 0:
                    dx = abs(pdi - mdi) / (pdi + mdi) * 100
                    dx_list.append(dx)
        
        if len(dx_list) < period:
            return None, None, None
        
        # ADX = Smoothed average of DX
        adx_values = self._wilder_smooth(dx_list, period)
        adx = adx_values[-1] if adx_values else None
        
        return adx, plus_di, minus_di
    
    def _check_spread_filter(
        self, 
        symbol: str, 
        market_type: MarketType,
        current_spread: float = 0.0
    ) -> bool:
        """
        Check if spread is acceptable for entry
        
        Args:
            symbol: Trading symbol
            market_type: crypto or forex
            current_spread: Current spread in pips (for forex) or % (for crypto)
        
        Returns:
            True if spread is OK, False if too high
        """
        if not ENABLE_SPREAD_FILTER:
            return True
        
        is_crypto = market_type == MarketType.CRYPTO
        max_spread = get_max_spread(symbol, is_crypto)
        
        # If we don't have spread data, allow entry (can't filter)
        if current_spread <= 0:
            return True
        
        return current_spread <= max_spread
    
    def _calculate_candle_countdown(self, timeframe: str) -> tuple:
        """
        Calculate time remaining until current candle closes
        
        SWING TRADERS NEED THIS: Decision on higher timeframes depends on candle close
        
        Args:
            timeframe: Current timeframe (e.g., "1h", "4h", "1d")
        
        Returns:
            Tuple of (close_time_iso: str, remaining_seconds: int)
        """
        now = datetime.utcnow()
        
        # Timeframe to minutes mapping — ALL known aliases included
        tf_minutes = {
            # Short canonical forms
            "1m": 1,    "5m": 5,    "15m": 15,  "30m": 30,
            "1h": 60,   "4h": 240,  "1d": 1440, "1w": 10080,
            # Long-form aliases (sent by EA / signal_bridge)
            "1min": 1,  "5min": 5,  "15min": 15, "30min": 30,
            "1hour": 60, "4hour": 240, "1day": 1440, "1week": 10080,
            # Numeric-minute aliases (sent by some bridges)
            "60min": 60, "240min": 240, "1440min": 1440,
            # MT5-style lowercase
            "m1": 1,  "m5": 5,  "m15": 15, "m30": 30,
            "h1": 60, "h4": 240, "d1": 1440, "w1": 10080,
        }
        
        minutes = tf_minutes.get(timeframe, 60)  # Default to 1h
        
        # Calculate the start of current candle
        if minutes >= 1440:  # Daily or higher
            # Daily candles close at 00:00 UTC
            next_close = datetime(now.year, now.month, now.day) + timedelta(days=1)
        elif minutes >= 240:  # 4h candles
            hour_block = (now.hour // 4) * 4
            next_close = datetime(now.year, now.month, now.day, hour_block) + timedelta(hours=4)
        elif minutes >= 60:  # Hourly
            next_close = datetime(now.year, now.month, now.day, now.hour) + timedelta(hours=1)
        else:  # Sub-hourly
            minute_block = (now.minute // minutes) * minutes
            next_close = datetime(now.year, now.month, now.day, now.hour, minute_block) + timedelta(minutes=minutes)
        
        remaining_seconds = int((next_close - now).total_seconds())
        
        # Ensure positive remaining time
        if remaining_seconds <= 0:
            remaining_seconds = minutes * 60  # Full candle duration as fallback
            next_close = now + timedelta(seconds=remaining_seconds)
        
        return next_close.isoformat() + "Z", remaining_seconds

    def _check_multi_timeframe_confluence(
        self, 
        klines: List[Dict], 
        direction: SignalDirection
    ) -> tuple:
        """
        Multi-Timeframe Confluence Scoring System
        
        Checks 3 timeframes to determine signal strength:
        - 1H: EMA50 major trend (aggregated from 5M candles) — HARD VETO if against!
        - M15: EMA20 medium trend (aggregated from 5M candles)
        - 5M: Last 5 candles momentum
        
        Returns:
            Tuple of (score: int, bonus: int, trend_info: str, message: Optional[str], h1_veto: bool)
            - score: 0-3 (how many timeframes agree)
            - bonus: confidence adjustment (+15, +5, 0, or crush to 25)
            - trend_info: description string
            - message: warning/info message
            - h1_veto: True if H1 trend opposes signal (HARD BLOCK)
        """
        if not ENABLE_TREND_FILTER_SCALPING:
            return 3, 15, "filter_disabled", None, False
        
        if len(klines) < 60:
            return 2, 5, "insufficient_data", None, False  # Not enough data, give small bonus
        
        closes = [k["close"] for k in klines]
        is_buy = (direction == SignalDirection.BUY)
        
        score = 0
        h1_veto = False  # Will be set to True if H1 clearly opposes
        details = []
        
        # ============================================
        # 1H TREND: Aggregate 5M candles into 1H bars, then EMA50
        # Every 12 candles of 5M = 1 hour
        # ============================================
        try:
            hourly_closes = []
            for i in range(0, len(closes) - 11, 12):
                hourly_closes.append(closes[i + 11])  # Close of each hour block
            
            if len(hourly_closes) >= 20:
                ema50_h1 = self._calculate_ema(hourly_closes, min(50, len(hourly_closes) - 1))
                
                # === H1 RSI CHECK (stronger than EMA alone) ===
                h1_klines = []
                for i in range(0, len(klines) - 11, 12):
                    block = klines[i:i+12]
                    h1_klines.append({
                        "open": block[0]["open"],
                        "high": max(c["high"] for c in block),
                        "low": min(c["low"] for c in block),
                        "close": block[-1]["close"],
                        "volume": sum(c.get("volume", 0) for c in block)
                    })
                h1_rsi = self._calculate_rsi(h1_klines) if len(h1_klines) >= 16 else None
                
                if ema50_h1 and len(ema50_h1) > 0:
                    current_h1_close = hourly_closes[-1]
                    current_h1_ema = ema50_h1[-1]
                    
                    h1_bullish = current_h1_close > current_h1_ema * 1.0005
                    h1_bearish = current_h1_close < current_h1_ema * 0.9995
                    
                    # RSI-based veto (stronger signal): RSI < 40 = bearish, RSI > 60 = bullish
                    if h1_rsi is not None:
                        if h1_rsi < 40:
                            h1_bearish = True
                            h1_bullish = False
                        elif h1_rsi > 60:
                            h1_bullish = True
                            h1_bearish = False
                        print(f"[MTF] H1 RSI = {h1_rsi:.1f} | EMA trend: {'bullish' if h1_bullish else 'bearish' if h1_bearish else 'neutral'}")
                    
                    if (is_buy and h1_bullish) or (not is_buy and h1_bearish):
                        score += 1
                        details.append(f"1H[OK](RSI={h1_rsi:.0f})" if h1_rsi else "1H[OK]")
                    elif (is_buy and h1_bearish) or (not is_buy and h1_bullish):
                        h1_veto = True  # H1 HARD VETO — counter-trend!
                        details.append(f"1H[BLOCK](RSI={h1_rsi:.0f})" if h1_rsi else "1H[BLOCK]")
                    else:
                        score += 1  # Neutral = count as aligned
                        details.append("1H➖")
                else:
                    score += 1  # Can't calculate = don't penalize
                    details.append("1H?")
            else:
                score += 1  # Not enough hourly data
                details.append("1H?")
        except:
            score += 1
            details.append("1H?")
        
        # ============================================
        # M15 TREND: Aggregate 5M candles into 15M bars, then EMA20
        # Every 3 candles of 5M = 15 minutes
        # ============================================
        try:
            m15_closes = []
            for i in range(0, len(closes) - 2, 3):
                m15_closes.append(closes[i + 2])  # Close of each 15M block
            
            if len(m15_closes) >= 20:
                ema20_m15 = self._calculate_ema(m15_closes, 20)
                if ema20_m15 and len(ema20_m15) > 0:
                    current_m15_close = m15_closes[-1]
                    current_m15_ema = ema20_m15[-1]
                    
                    m15_bullish = current_m15_close > current_m15_ema * 1.0003
                    m15_bearish = current_m15_close < current_m15_ema * 0.9997
                    
                    if (is_buy and m15_bullish) or (not is_buy and m15_bearish):
                        score += 1
                        details.append("M15[OK]")
                    elif (is_buy and m15_bearish) or (not is_buy and m15_bullish):
                        details.append("M15[X]")
                    else:
                        score += 1  # Neutral
                        details.append("M15➖")
                else:
                    score += 1
                    details.append("M15?")
            else:
                score += 1
                details.append("M15?")
        except:
            score += 1
            details.append("M15?")
        
        # ============================================
        # 5M MOMENTUM: Last 5 candles direction
        # ============================================
        try:
            if len(closes) >= 6:
                recent_5 = closes[-5:]
                momentum_up = recent_5[-1] > recent_5[0]
                momentum_pct = abs(recent_5[-1] - recent_5[0]) / recent_5[0] * 100
                
                # Only count strong momentum (> 0.02% move in 25 minutes)
                if momentum_pct > 0.02:
                    if (is_buy and momentum_up) or (not is_buy and not momentum_up):
                        score += 1
                        details.append("5M[OK]")
                    else:
                        details.append("5M[X]")
                else:
                    score += 1  # Flat/sideways = don't penalize
                    details.append("5M➖")
            else:
                score += 1
                details.append("5M?")
        except:
            score += 1
            details.append("5M?")
        
        # ============================================
        # CALCULATE BONUS BASED ON SCORE
        # ============================================
        detail_str = " | ".join(details)
        
        if score == 3:
            bonus = 15
            message = f"🟢 CONFLUENCE 3/3 ({detail_str}) — Strong signal! +15% bonus"
        elif score == 2:
            bonus = 5
            message = f"🟡 CONFLUENCE 2/3 ({detail_str}) — Good signal. +5% bonus"
        elif score == 1:
            bonus = 0
            message = f"🟠 CONFLUENCE 1/3 ({detail_str}) — Weak alignment, no bonus"
        else:
            bonus = -100  # Will be handled as crush to 25%
            message = f"🔴 CONFLUENCE 0/3 ({detail_str}) — All timeframes against! BLOCKED"
        
        trend_info = f"score={score}/3 {detail_str}"
        print(f"[MTF] {direction.value}: {message}")
        
        return score, bonus, trend_info, message, h1_veto
    
    def _check_gold_spread_block(
        self,
        symbol: str,
        current_spread: float
    ) -> tuple:
        """
        Auto-block signals for Gold (XAUUSD) when spread is too high
        
        CRITICAL PROTECTION: Gold scalping is very sensitive to spread
        Even with warning mode, we should block if spread > threshold
        
        Returns:
            Tuple of (is_blocked: bool, warning_message: Optional[str])
        """
        if not AUTO_BLOCK_SPREAD_GOLD:
            return False, None
        
        # Only apply to XAUUSD
        if symbol.upper() != "XAUUSD":
            return False, None
        
        # If no spread data, allow
        if current_spread <= 0:
            return False, None
        
        # Check if spread exceeds threshold
        if current_spread > AUTO_BLOCK_SPREAD_GOLD_PIPS:
            return True, f"[BLOCK] إشارة ممنوعة: Spread الذهب ({current_spread:.1f} pips) > الحد الأقصى ({AUTO_BLOCK_SPREAD_GOLD_PIPS} pips)"
        
        return False, None

    def _check_max_sl(self, symbol: str, market_type: MarketType, sl_distance: float, price: float) -> tuple:
        """
        Check if SL distance exceeds maximum allowed safety limit
        
        Args:
            symbol: Trading pair
            market_type: Crypto/Forex
            sl_distance: Calculated SL distance
        
        Returns:
            Tuple (is_valid, warning_message, capped_sl_distance)
        """
        # Get limit based on symbol type
        symbol = symbol.upper()
        limit = MAX_SL_PIPS.get("DEFAULT_FOREX", 40.0)
        
        if market_type == MarketType.CRYPTO:
            limit = MAX_SL_PIPS.get(symbol, MAX_SL_PIPS.get("DEFAULT_CRYPTO", 3.0))
            # Convert percentage limit to price distance
            max_dist = price * (limit / 100.0)
            
            if sl_distance > max_dist:
                return False, f"[WARN] المخاطرة عالية: وقف الخسارة ({sl_distance/price*100:.2f}%) أكبر من الحد المسموح ({limit}%)", max_dist
                
        else: # Forex / Metals
            # Check specific limits first
            if "XAU" in symbol:
                limit = MAX_SL_PIPS.get(symbol, MAX_SL_PIPS.get("XAUUSD", 50.0))
                # Gold: 1 pip = 0.1 price
                sl_pips = sl_distance * 10 
            elif "JPY" in symbol:
                limit = MAX_SL_PIPS.get(symbol, MAX_SL_PIPS.get("USDJPY", 30.0))
                # JPY: 1 pip = 0.01 price
                sl_pips = sl_distance * 100
            else:
                limit = MAX_SL_PIPS.get(symbol, MAX_SL_PIPS.get("DEFAULT_FOREX", 40.0))
                # Forex: 1 pip = 0.0001 price
                sl_pips = sl_distance * 10000
                
            if sl_pips > limit:
                # Return capped distance
                if "XAU" in symbol:
                    capped_dist = limit / 10.0
                elif "JPY" in symbol:
                    capped_dist = limit / 100.0
                else:
                    capped_dist = limit / 10000.0
                    
                return False, f"[WARN] المخاطرة عالية: وقف الخسارة ({sl_pips:.1f} pips) أكبر من الحد المسموح ({limit} pips)", capped_dist
                
        return True, None, sl_distance

    
    def generate_signal(
        self,
        symbol: str,
        market_type: MarketType,
        klines: List[Dict],
        current_price: float,
        timeframe: str = "1h",
        current_spread: float = 0.0,
        trading_mode: str = "auto",
    ) -> Optional[TradingSignal]:
        """
        Generate a complete trading signal with ATR-based SL

        Args:
            symbol: Trading pair symbol (e.g., BTCUSDT, EURUSD)
            market_type: crypto or forex
            klines: OHLCV data
            current_price: Current market price
            timeframe: Analysis timeframe
            current_spread: Current spread in pips (optional)
            trading_mode: "auto" (default) | "scalping" | "swing"
                - "auto"     → derived from timeframe (M1-M30 = scalping, H1+ = swing)
                - "scalping" → lighter H4/H1 penalties, RSI exhaustion kept strict
                - "swing"    → stricter H4/D1 veto, wider ATR multiplier

        Returns:
            TradingSignal if valid signal generated, None otherwise
        """
        if not klines or current_price <= 0:
            return None

        # ============================================
        # TIMEFRAME NORMALIZATION — fix all "Xmin" aliases sent by the bridge/app
        # "15min" → "15m", "30min" → "30m", "1hour" → "1h", etc.
        # Without this, is_scalping_timeframe("30min") = False → wrong SL caps & ATR multipliers.
        _TF_ALIASES = {
            "1min":   "1m",
            "5min":   "5m",
            "15min":  "15m",   # already in SCALPING_TIMEFRAMES but normalize anyway
            "30min":  "30m",
            "1hour":  "1h",
            "4hour":  "4h",
            "1day":   "1d",
            "1week":  "1w",
            "60min":  "1h",
            "240min": "4h",
            "1440min":"1d",
        }
        timeframe = _TF_ALIASES.get(timeframe, timeframe)

        # ============================================================
        # [v15] TRADING MODE — Scalping vs Swing penalty multipliers
        # ============================================================
        # effective_mode is derived from timeframe unless caller overrides it.
        # SCALP timeframes: 1m, 5m, 15m, 30m  → lighter H4/H1 penalties
        # SWING timeframes: 1h, 4h, 1d, 1w    → stricter H4/D1 veto
        _SCALP_TFS = {"1m", "5m", "15m", "30m"}
        if trading_mode == "auto":
            effective_mode = "scalping" if timeframe in _SCALP_TFS else "swing"
        elif trading_mode in ("scalping", "swing"):
            effective_mode = trading_mode
        else:
            effective_mode = "scalping" if timeframe in _SCALP_TFS else "swing"

        # Signal type tag for Flutter UI
        _signal_type_tag = "SCALP" if effective_mode == "scalping" else "SWING"
        block_reason = None

        # ── Penalty multipliers per mode ──────────────────────────────
        # SCALP: H4/H1 penalties are lighter (short-term momentum can override macro)
        # SWING: H4/H1 penalties are heavier (macro trend alignment is mandatory)
        if effective_mode == "scalping":
            _COMPASS_PENALTY     = 15   # H1 EMA50 counter-trend  (was 25)
            _H4_SOFT_PENALTY     = 10   # H4 EMA200 soft penalty  (was 25)
            _H4_HARD_BLOCK_ON    = False # H4 parabolic hard block (only for swing)
            _H1_CONSENSUS_PENALTY= 10   # H1 consensus counter    (was 20)
            _TREND_KILLER_PENALTY= 15   # Trend-killer SELL/BUY   (was 25)
            _D1_VETO_ENABLED     = False # D1 hard veto disabled for scalping
        else:  # swing
            _COMPASS_PENALTY     = 30   # H1 EMA50 counter-trend  (stricter)
            _H4_SOFT_PENALTY     = 35   # H4 EMA200 soft penalty  (stricter)
            _H4_HARD_BLOCK_ON    = True  # H4 parabolic hard block enabled
            _H1_CONSENSUS_PENALTY= 25   # H1 consensus counter    (stricter)
            _TREND_KILLER_PENALTY= 30   # Trend-killer SELL/BUY   (stricter)
            _D1_VETO_ENABLED     = True  # D1 hard veto enabled for swing

        print(
            f"[MODE] {symbol} {timeframe} → effective_mode={effective_mode} "
            f"(signal_type={_signal_type_tag}) | "
            f"COMPASS={_COMPASS_PENALTY}% H4_SOFT={_H4_SOFT_PENALTY}% "
            f"H1_CONSENSUS={_H1_CONSENSUS_PENALTY}% TK={_TREND_KILLER_PENALTY}%"
        )

        # ============================================
        # PRE-CALCULATE ALL INDICATORS FOR DISPLAY (EVEN IF BLOCKED)
        # Fix 3: MACD is calculated on the CURRENT timeframe klines only.
        # The same klines slice is used for RSI, MACD, and ADX so that
        # H1 MACD values (e.g. 23.0) can never bleed into an M15 signal
        # (where the real value would be ~1.84).  Each call to generate_signal()
        # already receives the correct timeframe klines from the route layer,
        # so no extra slicing is needed here — we just make the isolation explicit.
        # ============================================
        try:
            rsi_value = self._calculate_rsi(klines)
            # Fix 3: MACD uses ONLY the klines for this specific timeframe request.
            # Variable name tf_macd_* makes the isolation intent clear in logs.
            tf_macd_line, tf_macd_signal, tf_macd_hist = self._calculate_macd(klines)
            macd_line, macd_signal, macd_hist = tf_macd_line, tf_macd_signal, tf_macd_hist
            pre_adx, pre_plus_di, pre_minus_di = self._calculate_adx(klines)
            
            # Indicator fields string for early returns
            indicator_fields = {
                "rsi_value": rsi_value,
                "macd_line": round(macd_line, 5) if macd_line is not None else None,
                "macd_signal": round(macd_signal, 5) if macd_signal is not None else None,
                "macd_histogram": round(macd_hist, 5) if macd_hist is not None else None,
                "adx_value": round(pre_adx, 2) if pre_adx is not None else None,
                "plus_di": round(pre_plus_di, 2) if pre_plus_di is not None else None,
                "minus_di": round(pre_minus_di, 2) if pre_minus_di is not None else None,
            }
            # ============================================================
            # DEBUG_LOG — Audit 4: Full per-signal diagnostic line
            # Format: [TIMEFRAME] | [RAW_PRICE] | [CALCULATED_MACD] | [SIGNAL_LINE] | [RSI] | [ADX +DI -DI]
            # Compare MACD value here vs MT5 to verify timeframe isolation.
            # If MACD >> MT5 value (e.g. 20 vs 2.77), MetaApi is returning H1
            # candles instead of M15 — check TIMEFRAME_MAP in metaapi_service.py.
            # ============================================================
            _ml = round(macd_line, 5) if macd_line is not None else 'N/A'
            _ms = round(macd_signal, 5) if macd_signal is not None else 'N/A'
            _mh = round(macd_hist, 5) if macd_hist is not None else 'N/A'
            _rsi = round(rsi_value, 2) if rsi_value is not None else 'N/A'
            _adx = round(pre_adx, 2) if pre_adx is not None else 'N/A'
            _pdi = round(pre_plus_di, 2) if pre_plus_di is not None else 'N/A'
            _mdi = round(pre_minus_di, 2) if pre_minus_di is not None else 'N/A'
            _candles = len(klines)
            _last_close = round(klines[-1]["close"], 5) if klines else 'N/A'
            print(
                f"[DEBUG_LOG] {symbol} | TF={timeframe} | "
                f"Price={_last_close} | Candles={_candles} | "
                f"MACD={_ml} | Signal={_ms} | Hist={_mh} | "
                f"RSI={_rsi} | ADX={_adx} (+DI={_pdi} -DI={_mdi})"
            )
        except Exception as e:
            import traceback
            print(f"Error calculating pre-indicators:\n{traceback.format_exc()}")
            indicator_fields = {}
            rsi_value = macd_line = macd_signal = macd_hist = pre_adx = pre_plus_di = pre_minus_di = None

        
        # ============================================
        # [ALERT] FAKE DATA GUARD — NEVER generate signals from fallback/simulated data!
        # If MetaApi failed to get real candles, the data is marked with is_fallback=True
        # We MUST block signal generation to prevent false signals
        # ============================================
        if any(k.get("is_fallback", False) for k in klines[:5]):
            print(f"[ALERT] FAKE DATA BLOCKED: {symbol} — candle data is SIMULATED (not from broker)! Signal generation REFUSED.")
            return TradingSignal(
                symbol=symbol,
                market_type=market_type,
                direction=SignalDirection.BUY,  # Dummy
                current_price=current_price,
                entry_price=current_price,
                tp1=current_price, tp2=current_price, tp3=current_price,
                stop_loss=current_price,
                confidence=0,
                risk_reward_ratio=0,
                strategies=[],
                strategies_agreeing=0,
                total_strategies=len(self.strategies),
                timestamp=datetime.utcnow(),
                timeframe=timeframe,
                signal_blocked=True,
                **indicator_fields,
                signal_type=_signal_type_tag,
                trading_mode=effective_mode,
                news_warning="[ALERT] بيانات غير حقيقية — لا يمكن إصدار إشارة. يرجى الانتظار حتى تعود البيانات الحقيقية من البروكر.",
            )
        
        # ============================================================
        # [COOLDOWN] PAIR COOL-DOWN CHECK v2 — Anti-Revenge-Trading
        #
        # Pipeline position: immediately after FAKE DATA GUARD, before any
        # strategy runs — cheapest possible exit for blocked pairs.
        #
        # Flow:
        #   1. Query registry for this symbol+timeframe.
        #   2. If NOT in cooldown → proceed normally.
        #   3. If IN cooldown:
        #      a. Determine the direction of the new signal from pre-indicators
        #         (RSI + MACD quick-vote — no full strategy run needed here).
        #      b. SAME direction as losing trade → BLOCK immediately, no exception.
        #      c. OPPOSITE direction (V-Reversal candidate):
        #         - Estimate quick confidence from RSI+MACD agreement.
        #         - If estimated confidence >= SL_COOLDOWN_VREVERSAL_MIN_CONFIDENCE
        #           (65%) → ALLOW (log as V-Reversal bypass).
        #         - Otherwise → BLOCK with remaining-time message.
        #
        # Logging format: "XAUUSD SELL blocked by Cool-down. 14m 22s remaining"
        # EA calls POST /api/sl-hit to register the SL hit.
        # ============================================================
        _cd_active, _cd_remaining_secs, _cd_losing_dir = self.is_in_cooldown(symbol, timeframe)
        if _cd_active:
            # ── Format remaining time as "Xm Ys" ────────────────────────────
            _cd_mins_int  = int(_cd_remaining_secs // 60)
            _cd_secs_int  = int(_cd_remaining_secs % 60)
            _cd_time_str  = f"{_cd_mins_int}m {_cd_secs_int}s"

            # ── Quick-estimate new signal direction from pre-indicators ──────
            # Uses RSI and MACD already computed above (no strategy overhead).
            # BUY vote: RSI > 50 AND MACD line > signal line
            # SELL vote: RSI < 50 AND MACD line < signal line
            # Tie / insufficient data → treat as SAME direction (conservative).
            _quick_buy_votes  = 0
            _quick_sell_votes = 0
            if rsi_value is not None:
                if rsi_value > 50:
                    _quick_buy_votes  += 1
                elif rsi_value < 50:
                    _quick_sell_votes += 1
            if macd_line is not None and macd_signal is not None:
                if macd_line > macd_signal:
                    _quick_buy_votes  += 1
                elif macd_line < macd_signal:
                    _quick_sell_votes += 1

            if _quick_buy_votes > _quick_sell_votes:
                _new_signal_dir = "BUY"
                # Quick confidence: 2/2 indicators agree → 70%, 1/2 → 50%
                _quick_confidence = 70 if _quick_buy_votes == 2 else 50
            elif _quick_sell_votes > _quick_buy_votes:
                _new_signal_dir = "SELL"
                _quick_confidence = 70 if _quick_sell_votes == 2 else 50
            else:
                # Tie or no data — conservative: treat as same direction as loser
                _new_signal_dir   = _cd_losing_dir if _cd_losing_dir else "BUY"
                _quick_confidence = 0

            # ── Determine if this is a V-Reversal candidate ─────────────────
            _is_opposite_dir = (
                _cd_losing_dir != ""
                and _new_signal_dir != ""
                and _new_signal_dir != _cd_losing_dir
            )
            _vreversal_passes = (
                _is_opposite_dir
                and _quick_confidence >= self.SL_COOLDOWN_VREVERSAL_MIN_CONFIDENCE
            )

            if _vreversal_passes:
                # ── SMART V-REVERSAL EXCEPTION: allow signal through ─────────
                import logging as _log
                _log.getLogger(__name__).info(
                    "[COOLDOWN] ✅ V-REVERSAL BYPASS: %s %s — new signal %s is OPPOSITE "
                    "to losing trade %s with quick_confidence=%d%% >= %d%% threshold. "
                    "Cool-down bypassed. %s remaining.",
                    symbol, timeframe, _new_signal_dir, _cd_losing_dir,
                    _quick_confidence, self.SL_COOLDOWN_VREVERSAL_MIN_CONFIDENCE,
                    _cd_time_str,
                )
                print(
                    f"[COOLDOWN] ✅ V-REVERSAL BYPASS: {symbol} {timeframe} — "
                    f"new {_new_signal_dir} is OPPOSITE to losing {_cd_losing_dir} "
                    f"(quick_conf={_quick_confidence}% >= {self.SL_COOLDOWN_VREVERSAL_MIN_CONFIDENCE}%). "
                    f"Cool-down bypassed. {_cd_time_str} remaining."
                )
                # Fall through — signal generation continues normally below.

            else:
                # ── BLOCK: same direction OR weak opposite ───────────────────
                if _is_opposite_dir:
                    # Opposite direction but confidence too low
                    _block_reason_detail = (
                        f"opposite direction ({_new_signal_dir} vs losing {_cd_losing_dir}) "
                        f"but quick_confidence={_quick_confidence}% < "
                        f"{self.SL_COOLDOWN_VREVERSAL_MIN_CONFIDENCE}% V-Reversal threshold"
                    )
                elif _cd_losing_dir and _new_signal_dir == _cd_losing_dir:
                    # Same direction as loser — hard block, no exception possible
                    _block_reason_detail = (
                        f"same direction as losing trade ({_cd_losing_dir}) — "
                        f"no exception allowed"
                    )
                else:
                    _block_reason_detail = "direction unknown — conservative block"

                import logging as _log
                _log.getLogger(__name__).warning(
                    "[COOLDOWN] 🚫 %s %s blocked by Cool-down. %s remaining. (%s)",
                    symbol, _new_signal_dir, _cd_time_str, _block_reason_detail,
                )
                print(
                    f"[COOLDOWN] 🚫 {symbol} {_new_signal_dir} blocked by Cool-down. "
                    f"{_cd_time_str} remaining. ({_block_reason_detail})"
                )
                return TradingSignal(
                    symbol=symbol,
                    market_type=market_type,
                    direction=SignalDirection.BUY,  # Dummy — signal is blocked
                    current_price=current_price,
                    entry_price=current_price,
                    tp1=current_price, tp2=current_price, tp3=current_price,
                    stop_loss=current_price,
                    confidence=0,
                    risk_reward_ratio=0,
                    strategies=[],
                    strategies_agreeing=0,
                    total_strategies=len(self.strategies),
                    timestamp=datetime.utcnow(),
                    timeframe=timeframe,
                    signal_blocked=True,
                    **indicator_fields,
                    signal_type=_signal_type_tag,
                    trading_mode=effective_mode,
                    news_warning=(
                        f"[COOLDOWN] {symbol} {_new_signal_dir} blocked by Cool-down. "
                        f"{_cd_time_str} remaining. "
                        f"({self.SL_COOLDOWN_MINUTES} min after SL hit on {symbol} {timeframe})"
                    ),
                )

        # ============================================
        # [ALERT] NEWS FILTER — VETO (before any strategy runs)
        # Block trading 30 min before + 15 min after high-impact events
        # ============================================
        try:
            from services.news_calendar_service import news_calendar
            is_blocked, event_name, mins_until = news_calendar.is_news_blocked_sync(symbol)
            if is_blocked:
                print(f"[ALERT] NEWS FILTER: Blocking {symbol} — {event_name}")
                # Return a blocked signal instead of None (so the EA gets the warning)
                return TradingSignal(
                    symbol=symbol,
                    market_type=market_type,
                    direction=SignalDirection.BUY,  # Dummy direction
                    current_price=current_price,
                    entry_price=current_price,
                    tp1=current_price, tp2=current_price, tp3=current_price,
                    stop_loss=current_price,
                    confidence=0,
                    risk_reward_ratio=0,
                    strategies=[],
                    strategies_agreeing=0,
                    total_strategies=len(self.strategies),
                    timestamp=datetime.utcnow(),
                    timeframe=timeframe,
                    signal_blocked=True,
                **indicator_fields,
                    signal_type=_signal_type_tag,
                    trading_mode=effective_mode,
                    news_warning=f"[ALERT] NEWS FILTER: {event_name}",
                )
        except Exception as e:
            print(f"[WARN] News filter error (non-blocking): {e}")

        # ============================================
        # [NZF] NOISE ZONE FILTER — منطقة النخر (TigreTrade v10)
        # Block entries near psychological levels (4700, 4710, 4720 ...)
        # Only active for XAUUSD — other symbols pass through.
        # ============================================
        if symbol.upper() in ("XAUUSD", "GOLD"):
            try:
                nzf_allow, nzf_reason = self._nzf.should_allow_entry(
                    current_price,
                    klines_m5=klines,   # M5 klines used for candle confirmation
                )
                print(f"[NZF] {symbol} price={current_price:.2f} -> {nzf_reason}")
                if not nzf_allow:
                    return TradingSignal(
                        symbol=symbol,
                        market_type=market_type,
                        direction=SignalDirection.BUY,
                        current_price=current_price,
                        entry_price=current_price,
                        tp1=current_price, tp2=current_price, tp3=current_price,
                        stop_loss=current_price,
                        confidence=0,
                        risk_reward_ratio=0,
                        strategies=[],
                        strategies_agreeing=0,
                        total_strategies=len(self.strategies),
                        timestamp=datetime.utcnow(),
                        timeframe=timeframe,
                        signal_blocked=True,
                        **indicator_fields,
                        signal_type=_signal_type_tag,
                        trading_mode=effective_mode,
                        news_warning=nzf_reason,
                    )
            except Exception as nzf_e:
                print(f"[NZF] Filter error (non-blocking): {nzf_e}")

        # ============================================
        # v9.8: London+NY hardcoded block REMOVED
        # Session filtering is controlled by user's "Trading Hours" app setting.
        # "24/7 - All Day" = no session restriction (signal_bridge.py handles it).
        # ============================================

        is_scalping = is_scalping_timeframe(timeframe)
        min_confidence = get_min_confidence(timeframe)

        # [SESSION] v9.8 FINAL: All session filtering is done via the app Trading Hours setting.


        # ============================================
        # [ALERT] FIX #2: Calculate ADX BEFORE strategies (for dynamic weights)
        # ============================================
        # pre_adx, pre_plus_di, pre_minus_di already calculated at top
        
        # DYNAMIC WEIGHT SYSTEM - Adjust weights based on ADX regime
        market_regime = self._update_strategy_weights(timeframe, pre_adx)
        
        # [ML] ML OVERRIDES — Apply learned adjustments on top of ADX weights
        self._apply_ml_overrides()
        
        # Run all strategies (now with correct dynamic weights)
        strategy_results = []
        for strategy in self.strategies:
            # Set the symbol for strategies that need it (OB uses it for FVG thresholds)
            if hasattr(strategy, 'set_symbol'):
                strategy.set_symbol(symbol)
            # Set timeframe for strategies that adapt lookback periods (MarketStructure)
            if hasattr(strategy, 'set_timeframe'):
                strategy.set_timeframe(timeframe)
            # Set current price for strategies that normalize by price (MACD for Gold)
            if hasattr(strategy, 'set_price'):
                strategy.set_price(current_price)
            
            result = strategy.analyze(klines)
            # Attach the strategy weight to the result for weighted consensus
            result._weight = strategy.weight
            strategy_results.append(result)
        
        # ============================================
        # 🎯 FVG STATUS: Extract from Order Blocks strategy
        # GUARANTEE: fvg_message, fvg_status are NEVER None in JSON
        # ============================================
        ob_has_fvg = False
        ob_fvg_message = "No FVG detected"     # NEVER None
        ob_fvg_status = "neutral"               # NEVER None
        ob_fvg_confidence = 10                  # Baseline — shows system is active
        for strategy in self.strategies:
            if strategy.name == self.STRATEGY_ORDER_BLOCKS:
                if hasattr(strategy, 'get_fvg_status'):
                    ob_has_fvg, raw_msg, raw_status = strategy.get_fvg_status()
                    # Ensure values are never None
                    ob_fvg_message = raw_msg or "No FVG detected"
                    ob_fvg_status = raw_status or "neutral"
                    if ob_has_fvg:
                        ob_fvg_confidence = 65
                        print(f"[FVG] CONFIRMED: {symbol} - {ob_fvg_message}")
                    else:
                        ob_fvg_confidence = 10  # Baseline: system running, no FVG
                        print(f"[FVG] NEUTRAL: {symbol} - {ob_fvg_message}")
                break
        
        # ============================================
        # [ALERT] FIX #3: WEIGHTED CONSENSUS (replaces vote counting)
        # ============================================
        direction, confidence, agreeing_count, weighted_score = self._calculate_consensus(strategy_results)
        base_confidence_before_penalties = confidence  # [v11] PENALTY-CAP reference point
        print(f"[CONSENSUS] {symbol}: {agreeing_count}/{len(strategy_results)} agree → base_confidence={confidence}% direction={direction.value}")
        # ── CONFIDENCE AUDIT TRAIL — tracks every deduction for journalctl + MATH summary ──
        _penalty_tracker = []   # [(label, amount_deducted)]
        logger.info(
            "🔍 [CONF-AUDIT] ╭── %s %s TF=%s ──╮ BASE=%d%% (%d/%d strategies)",
            symbol, direction.value, timeframe, confidence,
            agreeing_count, len(strategy_results)
        )
        
        # ============================================
        # [D1] Fix 5: MTFAnalyzer D1 TREND FILTER — called before EVERY entry
        # If D1 = BEARISH → BLOCK all BUY trades
        # If D1 = BULLISH → BLOCK all SELL trades
        # ============================================
        try:
            from core.mtf_analyzer import mtf_analyzer
            d1_analysis = mtf_analyzer.quick_analysis(klines)
            d1_trend = d1_analysis.get("trend", "neutral")
            print(f"[D1] MTFAnalyzer trend={d1_trend.upper()} | signal={direction.value}")

            if d1_trend == "bearish" and direction == SignalDirection.BUY:
                # [v14] Increased penalty D1 conflict: -8 → -20 (D1 trend is strong signal)
                _pre_d1 = confidence
                confidence = max(0, confidence - 20)
                _d1_ded = _pre_d1 - confidence
                _penalty_tracker.append(("D1=BEARISH vs BUY", _d1_ded))
                print(f"[D1] PENALTY: D1=BEARISH vs BUY → -20% → {confidence}%")
                logger.info("⚠️ [PENALTY APPLIED] D1=BEARISH vs BUY → -%d%% | %d%% → %d%%",
                            _d1_ded, _pre_d1, confidence)
            elif d1_trend == "bullish" and direction == SignalDirection.SELL:
                # [v14] Increased penalty D1 conflict: -8 → -20 (D1 trend is strong signal)
                _pre_d1 = confidence
                confidence = max(0, confidence - 20)
                _d1_ded = _pre_d1 - confidence
                _penalty_tracker.append(("D1=BULLISH vs SELL", _d1_ded))
                print(f"[D1] PENALTY: D1=BULLISH vs SELL → -20% → {confidence}%")
                logger.info("⚠️ [PENALTY APPLIED] D1=BULLISH vs SELL → -%d%% | %d%% → %d%%",
                            _d1_ded, _pre_d1, confidence)
        except Exception as d1_e:
            print(f"[D1] MTFAnalyzer error (non-blocking): {d1_e}")

        # ============================================
        # [COMPASS] H1 EMA50 TREND FILTER (uses previous closed candle — index 1)
        # Block BUY if H1 bearish, block SELL if H1 bullish
        # ============================================
        h1_trend = None
        h1_trend_blocked = False
        try:
            closes = [float(k["close"]) for k in klines[-200:]]
            if len(closes) >= 51:
                # ============================================
                # EMA50 on CLOSED candles only (exclude current forming candle)
                # closes[-1] = current forming candle (unstable)
                # closes[-2] = last fully closed candle (stable)
                # We calculate EMA up to closes[-2] so the filter never flips mid-candle
                # ============================================
                closed_candles = closes[:-1]  # Exclude current forming candle
                ema = closed_candles[0]
                multiplier = 2.0 / (50 + 1)
                for c in closed_candles[1:]:
                    ema = (c - ema) * multiplier + ema
                # Compare previous closed candle's close vs EMA (both stable values)
                prev_close = closed_candles[-1]
                h1_trend = "BULLISH" if prev_close > ema else "BEARISH"
                
                if direction == SignalDirection.BUY and h1_trend == "BEARISH":
                    # [v15] Mode-aware: scalping=15% swing=30%
                    h1_trend_blocked = False
                    penalty = _COMPASS_PENALTY
                    _pre_comp = confidence
                    confidence = max(0, confidence - penalty)
                    _comp_ded = _pre_comp - confidence
                    _penalty_tracker.append(("COMPASS H1 EMA50: BUY ضد BEARISH", _comp_ded))
                    print(f"[COMPASS] H1 TREND PENALTY: BUY against BEARISH (close={prev_close:.2f} < EMA50={ema:.2f}) — -{penalty}% [{effective_mode}] -> {confidence}%")
                    logger.info("⚠️ [PENALTY APPLIED] COMPASS H1 EMA50 تعارض: BUY ضد BEARISH → -%d%% | %d%% → %d%%",
                                _comp_ded, _pre_comp, confidence)
                elif direction == SignalDirection.SELL and h1_trend == "BULLISH":
                    # [v15] Mode-aware: scalping=15% swing=30%
                    h1_trend_blocked = False
                    penalty = _COMPASS_PENALTY
                    _pre_comp = confidence
                    confidence = max(0, confidence - penalty)
                    _comp_ded = _pre_comp - confidence
                    _penalty_tracker.append(("COMPASS H1 EMA50: SELL ضد BULLISH", _comp_ded))
                    print(f"[COMPASS] H1 TREND PENALTY: SELL against BULLISH (close={prev_close:.2f} > EMA50={ema:.2f}) — -{penalty}% [{effective_mode}] -> {confidence}%")
                    logger.info("⚠️ [PENALTY APPLIED] COMPASS H1 EMA50 تعارض: SELL ضد BULLISH → -%d%% | %d%% → %d%%",
                                _comp_ded, _pre_comp, confidence)
                else:
                    print(f"[COMPASS] H1 TREND: {h1_trend} [OK] (close={prev_close:.2f} vs EMA50={ema:.2f}) — {direction.value} aligned")
                    
                    # 🦄 UNICORN FILTER: FVG + EMA50 alignment
                    if ob_has_fvg and h1_trend == direction.value:
                        # Check for volume-confirmed Breaker Block
                        has_breaker = False
                        for s in self.strategies:
                            if s.name == self.STRATEGY_ORDER_BLOCKS and hasattr(s, 'active_obs'):
                                has_breaker = any(ob.breaker_confirmed for ob in s.active_obs)
                                break
                        
                        if has_breaker:
                            # [CAP FIX] التحقق من تأكيد الفريم اليومي الماكرو
                            _d1_confirmed = 'd1_trend' in dir() or 'd1_trend' in locals()
                            _d1_active = d1_trend in ("bullish", "bearish") if _d1_confirmed else False

                            if _d1_active:
                                # 🦄 UNICORN BREAKER: M5 Breaker + H1 Aligned + FVG + D1 Confirmed -> 95%
                                confidence = 95
                                ob_fvg_confidence = 98
                                print(f"🦄 UNICORN BREAKER: M5 Breaker + H1 + FVG + D1={d1_trend.upper()} -> 95%!")
                            else:
                                # سقف صلب 70% إذا كان الفريم اليومي محايد D1=NEUTRAL لمنع الشراء الأعمى للقمم
                                confidence = 70
                                ob_fvg_confidence = 80
                                print(f"🦄 UNICORN BREAKER [CAPPED]: D1=NEUTRAL → confidence capped to 70%")
                        else:
                            # 🦄 UNICORN: FVG + H1 Trend Aligned
                            _d1_confirmed = 'd1_trend' in dir() or 'd1_trend' in locals()
                            _d1_active = d1_trend in ("bullish", "bearish") if _d1_confirmed else False

                            # ضبط السقف الديناميكي: اليومي مؤكد -> 75%، اليومي محايد -> 65%
                            _cap = 75 if _d1_active else 65
                            confidence = min(80, _cap)
                            ob_fvg_confidence = 90
                            print(f"🦄 UNICORN DETECTED: FVG + H1 EMA50 [D1={'confirmed' if _d1_active else 'NEUTRAL'}] → confidence={confidence}%")
                    
                    # [COMPASS] MTF BOOST: M5 + H1 aligned (no FVG required)
                    elif h1_trend == direction.value and confidence >= 50:
                        confidence = min(confidence + 10, 90)
                        print(f"[COMPASS] MTF BOOST: M5 + H1 aligned -> +10% -> {confidence}%")
                        
        except Exception as e:
            print(f"[WARN] H1 trend filter error (non-blocking): {e}")
        
        # ============================================================
        # 📐 H4 EMA 200 MACRO TREND FILTER
        #
        # Purpose: prevent the bot from opening counter-trend trades against
        # a violent macro move on H4.  Uses a SOFT PENALTY (not a hard veto)
        # so that valid H1 pullback scalps are not killed.
        #
        # Rules:
        #   1. Build H4 bars from M5 klines (48 M5 = 1 H4).
        #   2. Compute EMA(200) on H4 closes.
        #   3. SOFT PENALTY (-15%):
        #      - SELL signal while price > H4 EMA200 (macro uptrend)
        #      - BUY  signal while price < H4 EMA200 (macro downtrend)
        #   4. HARD BLOCK (confidence = 0) ONLY when:
        #      |price - EMA200| > 3 × H4 ATR  (parabolic / explosive move)
        #      Rationale: fading a parabolic move is suicidal.
        #   5. Safe Fallback: if < 20 H4 bars available, skip with WARNING.
        # ============================================================
        try:
            _h4_ema200, _h4_atr, _h4_bars = self._calculate_h4_ema200(klines)

            if _h4_ema200 is None:
                # ── Insufficient H4 data — skip filter, log warning ──────────
                print(
                    f"[H4-EMA200] ⚠️ SKIPPED (safe fallback): only {_h4_bars} H4 bars "
                    f"available (need ≥ 20). Filter bypassed for {symbol} {timeframe}."
                )
            else:
                _price_above_h4_ema = current_price > _h4_ema200
                _price_below_h4_ema = current_price < _h4_ema200
                _dist_from_ema      = abs(current_price - _h4_ema200)

                # ── Parabolic distance check ─────────────────────────────────
                _parabolic = (
                    _h4_atr is not None
                    and _h4_atr > 0
                    and _dist_from_ema > 3.0 * _h4_atr
                )

                # ── Determine conflict ───────────────────────────────────────
                _h4_conflict = (
                    (direction == SignalDirection.SELL and _price_above_h4_ema) or
                    (direction == SignalDirection.BUY  and _price_below_h4_ema)
                )

                if _h4_conflict and _parabolic:
                    # ── HARD BLOCK: parabolic / explosive move ───────────────
                    _trend_label = "ABOVE" if _price_above_h4_ema else "BELOW"
                    _atr_mult    = round(_dist_from_ema / _h4_atr, 2) if _h4_atr else "N/A"
                    _block_msg   = (
                        f"[H4-EMA200] {symbol} {direction.value} Hard Blocked: "
                        f"Price is in extreme parabolic {'drop' if _price_below_h4_ema else 'surge'} "
                        f"{_trend_label} H4 EMA200={_h4_ema200:.2f} "
                        f"(dist={_dist_from_ema:.2f} = {_atr_mult}× H4 ATR={_h4_atr:.2f})"
                    )
                    _pre_h4_hard = confidence
                    import logging as _h4log
                    _h4log.getLogger(__name__).warning(_block_msg)
                    print(f"[H4-EMA200] 🚫 {_block_msg}")
                    confidence = 0
                    block_reason = _block_msg
                    _penalty_tracker.append(("H4 EMA200 HARD BLOCK (parabolic)", _pre_h4_hard))
                    logger.warning("🚫 [VETO APPLIED] H4 EMA200 PARABOLIC HARD BLOCK → -%d%% | %d%% → 0%%",
                                   _pre_h4_hard, _pre_h4_hard)

                elif _h4_conflict:
                    # ── SOFT PENALTY: counter-trend but not parabolic ────────
                    # [v15] Mode-aware: scalping=10% swing=35%
                    H4_TREND_PENALTY = _H4_SOFT_PENALTY
                    _old_conf = confidence
                    confidence = max(0, confidence - H4_TREND_PENALTY)
                    _h4_ema_ded = _old_conf - confidence
                    _penalty_tracker.append(("H4 EMA200 counter-trend (soft)", _h4_ema_ded))
                    _trend_label = "ABOVE" if _price_above_h4_ema else "BELOW"
                    _info_msg = (
                        f"[H4-EMA200] {symbol} {timeframe} {direction.value} signal "
                        f"applied -{H4_TREND_PENALTY}%% Penalty [{effective_mode}] "
                        f"(Price is {_trend_label} H4 EMA200={_h4_ema200:.2f}) "
                        f"→ {_old_conf}%% → {confidence}%%"
                    )
                    import logging as _h4log
                    _h4log.getLogger(__name__).info(_info_msg)
                    print(f"[H4-EMA200] ⚠️ {_info_msg}")
                    logger.info("⚠️ [PENALTY APPLIED] H4 EMA200 counter-trend → -%d%% | %d%% → %d%%",
                                _h4_ema_ded, _old_conf, confidence)

                else:
                    # ── Aligned with macro trend ─────────────────────────────
                    _trend_label = "ABOVE" if _price_above_h4_ema else "BELOW"
                    print(
                        f"[H4-EMA200] ✅ {symbol} {timeframe} {direction.value} aligned "
                        f"with H4 macro trend (Price {_trend_label} EMA200={_h4_ema200:.2f}, "
                        f"H4_bars={_h4_bars}) — no penalty"
                    )

        except Exception as _h4_e:
            print(f"[H4-EMA200] ⚠️ Filter error (non-blocking): {_h4_e}")

        # ============================================================
        # [FIX 3 v14] H4 MACD/RSI HARD VETO — Counter-Trend Protection
        #
        # CRITICAL FIX (2026-06-17): Previous version required H4 MACD > 5 AND RSI > 52
        # (both conditions). This was too loose — H4 MACD=+25, RSI=62 was still letting
        # SELL signals through because the minimum bar count (4) was not met with limited
        # M5 data from the API.
        #
        # v14 Changes:
        #   1. Minimum H4 bars lowered: 4 → 2 (works with as few as 96 M5 bars)
        #   2. Veto uses OR logic: MACD > 3 OR RSI > 55 (not AND) for SELL block
        #      — if H4 MACD is clearly positive, SELL is blocked regardless of RSI
        #   3. EXTREME block: if H4 MACD > 10 → HARD BLOCK immediately (no RSI check)
        #      — H4 MACD=+25 like today MUST always block SELL
        #   4. Same logic mirrored for BUY against bearish H4
        # ============================================================
        try:
            # Build H4 bars from available M5 klines (48 M5 = 1 H4)
            _f3_step = 48
            _f3_h4_klines = []
            for _i in range(0, len(klines) - (_f3_step - 1), _f3_step):
                _blk = klines[_i: _i + _f3_step]
                _f3_h4_klines.append({
                    "open":  _blk[0]["open"],
                    "high":  max(c["high"] for c in _blk),
                    "low":   min(c["low"]  for c in _blk),
                    "close": _blk[-1]["close"],
                })

            _f3_h4_count = len(_f3_h4_klines)

            # [v14 FIX 1] Lowered minimum from 4 → 2 bars
            if _f3_h4_count >= 2:
                _f3_closes = [float(c["close"]) for c in _f3_h4_klines]

                # ── MACD(12,26,9) on H4 closes ──────────────────────────
                def _f3_ema(data, period):
                    if len(data) < period:
                        period = len(data)
                    k = 2.0 / (period + 1)
                    e = data[0]
                    for v in data[1:]:
                        e = (v - e) * k + e
                    return e

                _f3_fast  = min(12, _f3_h4_count - 1)
                _f3_slow  = min(26, _f3_h4_count - 1)
                _f3_sig   = min(9,  _f3_h4_count - 1)

                _f3_ema_fast = _f3_ema(_f3_closes, _f3_fast)
                _f3_ema_slow = _f3_ema(_f3_closes, _f3_slow)
                _f3_macd_val = _f3_ema_fast - _f3_ema_slow

                # Build MACD line history for signal line
                _f3_macd_hist = []
                for _j in range(max(1, _f3_h4_count - 10), _f3_h4_count + 1):
                    _ef = _f3_ema(_f3_closes[:_j], _f3_fast)
                    _es = _f3_ema(_f3_closes[:_j], _f3_slow)
                    _f3_macd_hist.append(_ef - _es)
                _f3_signal_val = _f3_ema(_f3_macd_hist, _f3_sig) if len(_f3_macd_hist) >= _f3_sig else _f3_macd_val

                # ── RSI(14) on H4 closes ─────────────────────────────────
                _f3_rsi_period = min(14, _f3_h4_count - 1)
                _f3_rsi_val = None
                if _f3_h4_count >= _f3_rsi_period + 1:
                    _f3_gains, _f3_losses = [], []
                    for _j in range(1, len(_f3_closes)):
                        _d = _f3_closes[_j] - _f3_closes[_j - 1]
                        _f3_gains.append(max(_d, 0))
                        _f3_losses.append(max(-_d, 0))
                    _f3_avg_gain = sum(_f3_gains[-_f3_rsi_period:]) / _f3_rsi_period
                    _f3_avg_loss = sum(_f3_losses[-_f3_rsi_period:]) / _f3_rsi_period
                    if _f3_avg_loss > 0:
                        _f3_rs = _f3_avg_gain / _f3_avg_loss
                        _f3_rsi_val = 100.0 - (100.0 / (1.0 + _f3_rs))
                    else:
                        _f3_rsi_val = 100.0 if _f3_avg_gain > 0 else 50.0

                # ── [v18] H4 VETO → SOFT PENALTY — no more hard blocks from H4 MACD/RSI ──
                # [v18 CHANGE] All H4 veto conditions now apply a penalty (-40%) instead of
                # setting confidence=0. The penalty system decides if the signal passes.
                # This allows M15/M30 signals to trade even against H4 macro trend.
                #
                # Penalty tiers:
                #   - EXTREME (MACD > 10 or < -10): -40% penalty (was hard block → 0%)
                #   - STRONG  (MACD > 5 or RSI > 60): -25% penalty (was hard veto → 0%)
                #   - MODERATE RSI zone (BUY: RSI 35-40): -20% soft penalty (unchanged)
                _f3_macd_extreme_bull = _f3_macd_val >= 10.0  # [v18] EXTREME: now -40% penalty (was hard block)
                _f3_macd_extreme_bear = _f3_macd_val <= -10.0 # [v18] EXTREME: now -40% penalty (was hard block)
                _f3_macd_bullish = _f3_macd_val > 5.0         # [v17] relaxed: was 3.0 → 5.0
                _f3_macd_bearish = _f3_macd_val < -5.0        # [v17] relaxed: was -3.0 → -5.0
                _f3_rsi_bullish  = _f3_rsi_val is not None and _f3_rsi_val > 60.0  # [v17] relaxed: was 55 → 60 (RSI 55-60 is normal uptrend, not a SELL block)
                _f3_rsi_bearish  = _f3_rsi_val is not None and _f3_rsi_val < 35.0  # [v17] relaxed: was 40 → 35
                _f3_rsi_mod_bear = _f3_rsi_val is not None and 35.0 <= _f3_rsi_val < 40.0  # [v17] relaxed: was 40-45 → 35-40

                # ── H4 VETO/PENALTY TIERS (v18-final) ──────────────────────────────
                # EXTREME (MACD > ±10): HARD BLOCK (confidence=0) — parabolic/explosive move.
                #   Rationale: In extreme volatility, ALL technical patterns break down.
                #   The system must NOT trade against a runaway move. This is capital protection.
                #   (Restored from v14 per deliberate design decision — v18-final)
                #
                # STRONG (MACD > ±5 or RSI OB/OS): SOFT PENALTY -25%
                #   Rationale: Strong but not parabolic — allow M15/M30 signal with penalty.
                #
                # _H4_STRONG_PENALTY is used by the soft path below.
                _H4_STRONG_PENALTY = 25  # MACD > ±5 or RSI OB/OS: -25% penalty

                _f3_hard_block = False  # EXTREME path → confidence=0
                _f3_veto       = False  # STRONG path  → penalty only
                _f3_penalty_pct = 0
                _f3_veto_msg   = ""
                _f3_soft_buy   = False  # RSI 35-40 zone: moderate penalty

                if direction == SignalDirection.SELL:
                    if _f3_macd_extreme_bull:
                        # EXTREME HARD BLOCK — MACD >= +10 = parabolic surge (restored v18-final)
                        _f3_hard_block = True
                        _f3_veto_msg = (
                            f"[H4VETO-EXTREME] {symbol} SELL HARD BLOCKED: "
                            f"H4 MACD={_f3_macd_val:.2f} >= +10 "
                            f"(EXTREME BULLISH — parabolic surge, patterns unreliable). "
                            f"H4_bars={_f3_h4_count}"
                        )
                    elif _f3_macd_bullish or _f3_rsi_bullish:
                        # STRONG SOFT PENALTY -25%
                        _f3_veto = True
                        _f3_penalty_pct = _H4_STRONG_PENALTY
                        _f3_rsi_str = f"{_f3_rsi_val:.1f}" if _f3_rsi_val is not None else "N/A"
                        _f3_veto_msg = (
                            f"[H4-PENALTY] {symbol} SELL: H4 BULLISH "
                            f"(MACD={_f3_macd_val:.2f}, RSI={_f3_rsi_str}) "
                            f"→ -{_f3_penalty_pct}% penalty. H4_bars={_f3_h4_count}"
                        )

                elif direction == SignalDirection.BUY:
                    if _f3_macd_extreme_bear:
                        # EXTREME HARD BLOCK — MACD <= -10 = parabolic drop (restored v18-final)
                        _f3_hard_block = True
                        _f3_veto_msg = (
                            f"[H4VETO-EXTREME] {symbol} BUY HARD BLOCKED: "
                            f"H4 MACD={_f3_macd_val:.2f} <= -10 "
                            f"(EXTREME BEARISH — parabolic drop, patterns unreliable). "
                            f"H4_bars={_f3_h4_count}"
                        )
                    elif _f3_macd_bearish or _f3_rsi_bearish:
                        # STRONG SOFT PENALTY -25%
                        _f3_veto = True
                        _f3_penalty_pct = _H4_STRONG_PENALTY
                        _f3_rsi_str = f"{_f3_rsi_val:.1f}" if _f3_rsi_val is not None else "N/A"
                        _f3_veto_msg = (
                            f"[H4-PENALTY] {symbol} BUY: H4 BEARISH "
                            f"(MACD={_f3_macd_val:.2f}, RSI={_f3_rsi_str}) "
                            f"→ -{_f3_penalty_pct}% penalty. H4_bars={_f3_h4_count}"
                        )
                    elif _f3_rsi_mod_bear:
                        # RSI 35-40 zone: moderate bearish → soft penalty -20%
                        _f3_soft_buy = True

                if _f3_hard_block:
                    # EXTREME: confidence=0 — do not trade against parabolic moves
                    _pre_h4veto = confidence
                    import logging as _f3log
                    _f3log.getLogger(__name__).warning(_f3_veto_msg)
                    print(f"🚫 {_f3_veto_msg}")
                    confidence = 0
                    block_reason = _f3_veto_msg
                    _penalty_tracker.append(("H4 EXTREME HARD BLOCK (MACD>=10)", _pre_h4veto))
                    logger.warning(
                        "🚫 [VETO APPLIED] H4 EXTREME HARD BLOCK: MACD=%.2f → -%d%% | %d%% → 0%%",
                        _f3_macd_val, _pre_h4veto, _pre_h4veto
                    )
                elif _f3_veto:
                    # STRONG: soft penalty — confidence reduced but signal survives
                    _pre_h4veto = confidence
                    import logging as _f3log
                    _f3log.getLogger(__name__).warning(_f3_veto_msg)
                    print(f"⚠️ {_f3_veto_msg}")
                    confidence = max(0, confidence - _f3_penalty_pct)
                    _h4_ded = _pre_h4veto - confidence
                    _penalty_tracker.append((f"H4 STRONG penalty -{_f3_penalty_pct}%", _h4_ded))
                    logger.warning(
                        "⚠️ [PENALTY APPLIED] H4 STRONG v18: MACD=%.2f → -%d%% | %d%% → %d%%",
                        _f3_macd_val, _f3_penalty_pct, _pre_h4veto, confidence
                    )
                else:
                    _f3_rsi_str = f"{_f3_rsi_val:.1f}" if _f3_rsi_val is not None else "N/A"
                    print(
                        f"[H4VETO] ✅ {symbol} {direction.value} H4 check passed "
                        f"(MACD={_f3_macd_val:.2f}, RSI={_f3_rsi_str}, H4_bars={_f3_h4_count})"
                    )

                # ─────────────────────────────────────────────────────────────────
                # [v14 SMART] BUY soft penalty: RSI 40-45 = moderate bearish zone
                # Penalize but don't block — let penalty system decide
                # ─────────────────────────────────────────────────────────────────
                if _f3_soft_buy and not _f3_veto:
                    _f3_rsi_str_s = f"{_f3_rsi_val:.1f}"
                    _pre_soft = confidence
                    confidence = max(0, confidence - 20)
                    _soft_ded = _pre_soft - confidence
                    _penalty_tracker.append((f"H4 RSI moderate bearish zone {_f3_rsi_str_s} (40-45)", _soft_ded))
                    print(
                        f"[H4VETO] ⚠️ BUY SOFT PENALTY: H4 RSI={_f3_rsi_str_s} (40-45 zone) "
                        f"— bearish but not catastrophic. -20% | {_pre_soft}% → {confidence}%"
                    )
                    logger.info(
                        "⚠️ [PENALTY APPLIED] H4 RSI moderate zone %.1f (40-45) → -%d%% | %d%% → %d%%",
                        _f3_rsi_val, _soft_ded, _pre_soft, confidence
                    )

                # ─────────────────────────────────────────────────────────────────
                # [v14] SELL Exhaustion Guard: H4 RSI < 25 = extreme oversold
                # Selling into the deepest oversold zone risks a violent price reversal.
                # Apply -30% penalty to SELL signals when H4 RSI < 25.
                # ─────────────────────────────────────────────────────────────────
                if direction == SignalDirection.SELL and _f3_rsi_val is not None and _f3_rsi_val < 25.0:
                    _pre_exhaust = confidence
                    confidence = max(0, confidence - 30)
                    _exhaust_ded = _pre_exhaust - confidence
                    _penalty_tracker.append(
                        (f"H4 SELL Exhaustion Guard (RSI={_f3_rsi_val:.1f} < 25 extreme oversold)", _exhaust_ded)
                    )
                    print(
                        f"[H4-EXHAUST] ⚠️ SELL Exhaustion Guard: H4 RSI={_f3_rsi_val:.1f} < 25 "
                        f"(extreme oversold — reversal risk) -30% | {_pre_exhaust}% → {confidence}%"
                    )
                    logger.info(
                        "⚠️ [PENALTY APPLIED] H4 SELL Exhaustion Guard RSI=%.1f < 25 → -%d%% | %d%% → %d%%",
                        _f3_rsi_val, _exhaust_ded, _pre_exhaust, confidence
                    )
            else:
                print(
                    f"[H4VETO] ⚠️ SKIPPED: only {_f3_h4_count} H4 bars available "
                    f"(need ≥ 2). Filter bypassed for {symbol} {timeframe}."
                )

        except Exception as _f3_e:
            print(f"[H4VETO] ⚠️ Filter error (non-blocking): {_f3_e}")

        # ============================================
        # 🔎 H1 STRATEGY CONSENSUS CROSS-CHECK (Forensic Audit Fix 2)
        #
        # COMPASS only checks EMA50 position — it can show BULLISH while
        # the actual H1 strategies (Market Structure, Order Blocks, etc.)
        # vote SELL. This filter catches that contradiction.
        #
        # Rule: If the H1 consensus direction OPPOSES the M15 signal,
        #       apply a -25% confidence penalty (no artificial floor).
        #
        # Root cause: On 2026-05-25 04:47, H1 EMA50 was BULLISH but
        # H1 strategies voted SELL — this wasn't penalized at all.
        # ============================================
        try:
            # Build H1 klines from M5 data: 12 M5 bars = 1 H1 bar
            # Need >= 1200 M5 bars for 100 H1 bars (R-formula minimum)
            # System fetches 1000 M5 bars → ~83 H1 bars.
            # Use all available M5 bars regardless of count.
            if len(klines) >= 120:  # Minimum 10 H1 bars for consensus
                h1_klines_for_consensus = []
                for i in range(0, len(klines) - 11, 12):
                    block = klines[i:i+12]
                    h1_klines_for_consensus.append({
                        "open": block[0]["open"],
                        "high": max(c["high"] for c in block),
                        "low": min(c["low"] for c in block),
                        "close": block[-1]["close"],
                        "volume": sum(c.get("volume", 0) for c in block)
                    })

                if len(h1_klines_for_consensus) >= 30:
                    # Run strategies on H1 data
                    h1_results = []
                    for strategy in self.strategies:
                        if hasattr(strategy, 'set_symbol'):
                            strategy.set_symbol(symbol)
                        if hasattr(strategy, 'set_timeframe'):
                            strategy.set_timeframe("1h")
                        if hasattr(strategy, 'set_price'):
                            strategy.set_price(current_price)
                        h1_result = strategy.analyze(h1_klines_for_consensus)
                        h1_results.append(h1_result)
                    
                    # Count H1 direction votes
                    h1_buy_votes = sum(1 for r in h1_results if r.direction and r.direction.upper() in ("BUY", "BULLISH"))
                    h1_sell_votes = sum(1 for r in h1_results if r.direction and r.direction.upper() in ("SELL", "BEARISH"))
                    h1_consensus_dir = "BUY" if h1_buy_votes > h1_sell_votes else "SELL" if h1_sell_votes > h1_buy_votes else "NEUTRAL"
                    
                    print(f"[H1-CONSENSUS] H1 strategies: BUY={h1_buy_votes} SELL={h1_sell_votes} → {h1_consensus_dir}")
                    
                    # Apply penalty if H1 consensus opposes M15 signal
                    # [v14] Increased penalty -10 → -20 (H1 consensus is reliable)
                    if direction == SignalDirection.BUY and h1_consensus_dir == "SELL":
                        # [v15] Mode-aware: scalping=10% swing=25%
                        penalty = _H1_CONSENSUS_PENALTY
                        _pre_h1c = confidence
                        confidence = max(0, confidence - penalty)
                        _h1c_ded = _pre_h1c - confidence
                        _penalty_tracker.append(("H1 Consensus SELL ضد M15 BUY", _h1c_ded))
                        print(f"[H1-CONSENSUS] ⚠️ PENALTY: M15=BUY vs H1 consensus=SELL → -{penalty}% [{effective_mode}] → {confidence}%")
                        logger.info("⚠️ [PENALTY APPLIED] H1 استراتيجيات SELL ضد M15 BUY → -%d%% | %d%% → %d%%",
                                    _h1c_ded, _pre_h1c, confidence)
                    elif direction == SignalDirection.SELL and h1_consensus_dir == "BUY":
                        # [v15] Mode-aware: scalping=10% swing=25%
                        penalty = _H1_CONSENSUS_PENALTY
                        _pre_h1c = confidence
                        confidence = max(0, confidence - penalty)
                        _h1c_ded = _pre_h1c - confidence
                        _penalty_tracker.append(("H1 Consensus BUY ضد M15 SELL", _h1c_ded))
                        print(f"[H1-CONSENSUS] ⚠️ PENALTY: M15=SELL vs H1 consensus=BUY → -{penalty}% [{effective_mode}] → {confidence}%")
                        logger.info("⚠️ [PENALTY APPLIED] H1 استراتيجيات BUY ضد M15 SELL → -%d%% | %d%% → %d%%",
                                    _h1c_ded, _pre_h1c, confidence)
                    else:
                        print(f"[H1-CONSENSUS] ✅ {direction.value} aligned with H1 consensus={h1_consensus_dir}")
        except Exception as e:
            print(f"[WARN] H1 consensus cross-check error (non-blocking): {e}")
        
        # ============================================
        # 📐 MTF CORRECTION STRENGTH FILTER (R-Formula)
        # ============================================
        try:
            # M15 MACD histogram (already computed above)
            m15_hist = (macd_line - macd_signal) if (macd_line is not None and macd_signal is not None) else None
            _rf_h1k = []

            # [FIXED] الوصول المباشر لـ klines يمنع فشل locals() داخل دوال الكلاس
            _rf_klines = klines
            if _rf_klines and len(_rf_klines) >= 120:  # الحد الأدنى 10 ساعات بيانات M5
                for i in range(0, len(_rf_klines) - 11, 12):
                    block = _rf_klines[i:i+12]
                    _rf_h1k.append({
                        "open": block[0]["open"],
                        "high": max(c["high"] for c in block),
                        "low": min(c["low"] for c in block),
                        "close": block[-1]["close"],
                        "volume": sum(c.get("volume", 0) for c in block)
                    })

            # تصفية واستخلاص شمعات الـ H1 للماكد
            h1_hist = None

            # تشغيل الحساب إذا توفرت 35 شمعة على الأقل (لتغطية الـ 83 شمعة الناتجة من الكاش)
            if len(_rf_h1k) >= 35:
                _h1_closes = [float(c["close"]) for c in _rf_h1k]

                # 1. حساب الـ MACD Line التتابعي الكامل على كامل السلسلة المتاحة
                _h1_macd_series = []
                _e12, _e26 = _h1_closes[0], _h1_closes[0]
                _m12, _m26 = 2.0 / (12 + 1), 2.0 / (26 + 1)

                for p in _h1_closes:
                    _e12 = (p - _e12) * _m12 + _e12
                    _e26 = (p - _e26) * _m26 + _e26
                    _h1_macd_series.append(_e12 - _e26)

                # 2. حساب الـ Signal Line التتابعي التراكمي لضمان دقة مطابقة MT5 كلياً
                _m9 = 2.0 / (9 + 1)
                _s9 = _h1_macd_series[0]
                for val in _h1_macd_series[1:]:
                    _s9 = (val - _s9) * _m9 + _s9

                # 3. استخراج القيم الحالية الصافية وحساب الهستوغرام لـ H1
                h1_macd_line_val = _h1_macd_series[-1]
                h1_signal_val = _s9
                h1_hist = h1_macd_line_val - h1_signal_val

            # بدء تطبيق معادلة الـ R-Formula والعقوبة اللحظية
            if m15_hist is not None and h1_hist is not None:
                EPSILON = 0.01  # لمنع خطأ DivisionByZero
                R = abs(m15_hist) / (abs(h1_hist) + EPSILON)

                # التحقق من تعارض الاتجاهات
                h1_bullish = h1_hist > 0
                h1_bearish = h1_hist < 0

                direction_opposes_h1 = (
                    (direction == SignalDirection.BUY  and h1_bearish) or
                    (direction == SignalDirection.SELL and h1_bullish)
                )

                if direction_opposes_h1 and R > 0.35:
                    # [v14] Increased cap 15 → 30, floor 25 → 0 (R-formula is reliable)
                    P = min(30, int(R * 30))  # Max penalty -30%
                    _pre_rf = confidence
                    confidence = max(0, confidence - P)
                    _rf_ded = _pre_rf - confidence
                    _penalty_tracker.append((f"R-Formula MTF R={R:.2f}", _rf_ded))
                    print(
                        f"[R-FORMULA] ⚠️ MTF correction detected: R={R:.3f} "
                        f"(|M15_hist|={abs(m15_hist):.3f} / |H1_hist|={abs(h1_hist):.3f}) "
                        f"→ Penalty=-{P}% → Adjusted Confidence={confidence}%"
                    )
                    logger.info("⚠️ [PENALTY APPLIED] R-Formula MTF R=%.3f → -%d%% | %d%% → %d%%",
                                R, _rf_ded, _pre_rf, confidence)
                else:
                    print(
                        f"[R-FORMULA] ✅ Safe Structure: R={R:.3f} "
                        f"({'Opposes H1 but R≤0.35' if direction_opposes_h1 else 'Aligned with H1 Trend'}) "
                        f"→ No penalty applied"
                    )
            else:
                print(f"[R-FORMULA] skipped (M15_hist={m15_hist}, H1_hist={h1_hist}, H1_bars={len(_rf_h1k)})")

        except Exception as e:
            print(f"[WARN] R-formula correction filter error (non-blocking): {e}")
        
        # ============================================
        # 📊 MOMENTUM FILTER (MTF Fix C)
        # Block SELL when M15 MACD is bullish crossover (macd_line > macd_signal)
        # Block BUY when M15 MACD is bearish crossover (macd_line < macd_signal)
        # This prevents early entry against the immediate momentum.
        # Only applies when we have real MACD data.
        # ============================================
        if macd_line is not None and macd_signal is not None:
            macd_bullish = macd_line > macd_signal
            macd_bearish = macd_line < macd_signal
            if direction == SignalDirection.SELL and macd_bullish:
                # [v14] Increased MACD momentum penalty -8 → -20, floor 25 → 0
                penalty = 20
                _pre_mom = confidence
                confidence = max(0, confidence - penalty)
                _mom_ded = _pre_mom - confidence
                _penalty_tracker.append(("MACD Momentum: SELL vs bullish", _mom_ded))
                print(f"[MOMENTUM FILTER] SELL vs bullish MACD crossover "
                      f"(line={macd_line:.5f} > signal={macd_signal:.5f}) — -{penalty}% -> {confidence}%")
                logger.info("⚠️ [PENALTY APPLIED] MACD Momentum SELL vs bullish → -%d%% | %d%% → %d%%",
                            _mom_ded, _pre_mom, confidence)
            elif direction == SignalDirection.BUY and macd_bearish:
                # [v14] Increased MACD momentum penalty -8 → -20, floor 25 → 0
                penalty = 20
                _pre_mom = confidence
                confidence = max(0, confidence - penalty)
                _mom_ded = _pre_mom - confidence
                _penalty_tracker.append(("MACD Momentum: BUY vs bearish", _mom_ded))
                print(f"[MOMENTUM FILTER] BUY vs bearish MACD crossover "
                      f"(line={macd_line:.5f} < signal={macd_signal:.5f}) — -{penalty}% -> {confidence}%")
                logger.info("⚠️ [PENALTY APPLIED] MACD Momentum BUY vs bearish → -%d%% | %d%% → %d%%",
                            _mom_ded, _pre_mom, confidence)

        # ============================================
        # Fix 1: ADX/DI DIRECTIONAL CONFLICT GUARD  [v2 — 3 improvements]
        #
        # IMPROVEMENT 1: Timeframe-scaled threshold
        #   H1/H4 naturally have larger DI gaps than M5/M15.
        #   A fixed 10-pt threshold blocks too many valid H1 reversals.
        #   New: threshold scales with timeframe (8 on M5 → 20 on H4).
        #
        # IMPROVEMENT 2: ADX validity gate
        #   DI values are only reliable when ADX > 20 (trending market).
        #   In ranging markets (ADX < 20), DI gap is noise — skip hard-block,
        #   apply soft penalty only.
        #
        # IMPROVEMENT 3: Reversal candle exception
        #   If a confirmed reversal candle (Pin Bar or Engulfing) is present,
        #   downgrade hard-block to a heavy penalty (-25%) instead of full block.
        #   Rationale: a reversal candle is evidence the DI trend is ending.
        # ============================================

        # Improvement 1: timeframe-scaled DI threshold
        _DI_TF_THRESHOLDS = {
            "1m":  8.0,  "5m":  8.0,
            "15m": 10.0, "30m": 12.0,
            "1h":  15.0, "4h":  20.0,
            "1d":  25.0, "1w":  30.0,
        }
        DI_CONFLICT_THRESHOLD = _DI_TF_THRESHOLDS.get(timeframe, 15.0)
        DI_PENALTY_THRESHOLD  = DI_CONFLICT_THRESHOLD * 0.5   # half of hard-block threshold

        # Improvement 2: ADX validity gate — DI only reliable when ADX > 20
        ADX_MIN_FOR_DI_GUARD = 20.0
        adx_is_trending = (pre_adx is not None and pre_adx >= ADX_MIN_FOR_DI_GUARD)

        if pre_plus_di is not None and pre_minus_di is not None:
            di_gap = pre_plus_di - pre_minus_di  # positive = bullish, negative = bearish

            # Improvement 3: detect reversal candle (Pin Bar or Engulfing)
            _reversal_candle = False
            _reversal_name   = ""
            if len(klines) >= 2:
                _last = klines[-1]
                _prev = klines[-2]
                _body        = abs(_last["close"] - _last["open"])
                _candle_rng  = _last["high"] - _last["low"]
                _upper_wick  = _last["high"] - max(_last["close"], _last["open"])
                _lower_wick  = min(_last["close"], _last["open"]) - _last["low"]
                # Bearish Pin Bar (for SELL): upper wick >= 2× body
                if direction == SignalDirection.SELL and _candle_rng > 0 and _upper_wick >= 2 * _body:
                    _reversal_candle = True
                    _reversal_name   = "Bearish Pin Bar"
                # Bullish Pin Bar (for BUY): lower wick >= 2× body
                elif direction == SignalDirection.BUY and _candle_rng > 0 and _lower_wick >= 2 * _body:
                    _reversal_candle = True
                    _reversal_name   = "Bullish Pin Bar"
                # Bearish Engulfing (for SELL)
                elif (direction == SignalDirection.SELL
                      and _last["close"] < _last["open"]
                      and _last["open"] >= _prev["close"]
                      and _last["close"] <= _prev["open"]):
                    _reversal_candle = True
                    _reversal_name   = "Bearish Engulfing"
                # Bullish Engulfing (for BUY)
                elif (direction == SignalDirection.BUY
                      and _last["close"] > _last["open"]
                      and _last["open"] <= _prev["close"]
                      and _last["close"] >= _prev["open"]):
                    _reversal_candle = True
                    _reversal_name   = "Bullish Engulfing"

            # ── SMOOTH SCALING PENALTY ENGINE (v3) ──────────────────────────
            #
            # Problem solved: the old code had a "grey zone" cliff:
            #   gap=9.9 → -19% penalty   (passes)
            #   gap=10.0 → HARD BLOCK    (confidence=0)
            # A 0.1-pt DI difference should never cause a 100% confidence drop.
            #
            # New design:
            #   1. Compute the absolute DI conflict gap for the signal direction.
            #   2. Apply a smooth linear penalty: penalty = (gap/threshold) × 30%
            #      capped at 40%.  This gives a continuous curve with no cliff.
            #   3. Hard-block ONLY at gap >= threshold × HARD_BLOCK_MULTIPLIER (2×).
            #      At 2× threshold the market is so strongly trending against the
            #      signal that even a reversal candle is unlikely to succeed.
            #   4. Reversal candle exception: at gap >= threshold but < 2× threshold,
            #      cap the penalty at 20% (instead of up to 40%) — the candle
            #      pattern is evidence the trend is weakening.
            #   5. ADX gate: if ADX < 20 (ranging), cap penalty at 15% regardless
            #      of gap size — DI values are unreliable in ranging markets.
            #
            # Penalty table for H1 (threshold=15):
            #   gap=5   → -10%  (was -10%)
            #   gap=10  → -20%  (was HARD BLOCK ← fixed)
            #   gap=15  → -30%  (was HARD BLOCK ← fixed)
            #   gap=20  → -40%  (was HARD BLOCK ← fixed)
            #   gap=30  → HARD BLOCK (2× threshold)
            # ────────────────────────────────────────────────────────────────
            HARD_BLOCK_MULTIPLIER = 2.0   # hard-block only at gap >= 2× threshold
            MAX_SMOOTH_PENALTY    = 40    # maximum penalty from smooth scaling (%)
            REVERSAL_PENALTY_CAP  = 20    # penalty cap when reversal candle present (%)
            RANGING_PENALTY_CAP   = 15    # penalty cap when ADX < 20 (ranging market) (%)

            # Determine the conflict gap for the current signal direction
            _conflict_gap = 0.0
            _conflict_side = ""
            if direction == SignalDirection.SELL and di_gap > 0:
                _conflict_gap = di_gap          # DI+ > DI- → bullish conflict for SELL
                _conflict_side = f"DI+ {pre_plus_di:.1f} >> DI- {pre_minus_di:.1f}"
            elif direction == SignalDirection.BUY and di_gap < 0:
                _conflict_gap = -di_gap         # DI- > DI+ → bearish conflict for BUY
                _conflict_side = f"DI- {pre_minus_di:.1f} >> DI+ {pre_plus_di:.1f}"

            if _conflict_gap >= DI_PENALTY_THRESHOLD:
                # ── Hard-block zone: gap >= 2× threshold ────────────────────
                if _conflict_gap >= DI_CONFLICT_THRESHOLD * HARD_BLOCK_MULTIPLIER:
                    _adx_str2 = f"{pre_adx:.1f}" if pre_adx is not None else "N/A"
                    print(f"[ADX/DI GUARD] ⛔ {direction.value} BLOCKED: {_conflict_side} "
                          f"gap={_conflict_gap:.1f} >= {DI_CONFLICT_THRESHOLD * HARD_BLOCK_MULTIPLIER:.0f} "
                          f"(2× threshold, TF={timeframe}, ADX={_adx_str2}) — extreme directional conflict")
                    return TradingSignal(
                        symbol=symbol,
                        market_type=market_type,
                        direction=direction,
                        current_price=current_price,
                        entry_price=current_price,
                        tp1=current_price, tp2=current_price, tp3=current_price,
                        stop_loss=current_price,
                        confidence=0,
                        risk_reward_ratio=0,
                        strategies=strategy_results,
                        strategies_agreeing=agreeing_count,
                        total_strategies=len(self.strategies),
                        timestamp=datetime.utcnow(),
                        timeframe=timeframe,
                        signal_blocked=True,
                        **indicator_fields,
                        signal_type=_signal_type_tag,
                        trading_mode=effective_mode,
                        news_warning=(
                            f"[ADX/DI GUARD] {direction.value} blocked: {_conflict_side} "
                            f"(gap {_conflict_gap:.1f} >= 2× threshold {DI_CONFLICT_THRESHOLD}, "
                            f"TF={timeframe}, ADX={_adx_str2}) — extreme directional conflict"
                        ),
                        higher_tf_trend=h1_trend,
                        has_fvg=ob_has_fvg,
                        fvg_message=ob_fvg_message,
                        fvg_status=ob_fvg_status,
                        fvg_confidence=ob_fvg_confidence,
                    )

                # ── Smooth penalty zone: gap >= DI_PENALTY_THRESHOLD ─────────
                # Base penalty: linear scale from 0% at gap=0 to MAX_SMOOTH_PENALTY at gap=threshold
                raw_penalty = (_conflict_gap / DI_CONFLICT_THRESHOLD) * MAX_SMOOTH_PENALTY

                # Apply caps based on context
                if not adx_is_trending:
                    # Ranging market: DI unreliable → cap at RANGING_PENALTY_CAP
                    penalty = int(min(raw_penalty, RANGING_PENALTY_CAP))
                    cap_reason = f"ADX={pre_adx:.1f}<{ADX_MIN_FOR_DI_GUARD} ranging"
                elif _reversal_candle:
                    # Reversal candle: trend may be ending → cap at REVERSAL_PENALTY_CAP
                    penalty = int(min(raw_penalty, REVERSAL_PENALTY_CAP))
                    cap_reason = f"{_reversal_name} reversal candle"
                else:
                    # Normal trending conflict → full smooth penalty
                    penalty = int(min(raw_penalty, MAX_SMOOTH_PENALTY))
                    cap_reason = "trending conflict"

                _pre_adxdi = confidence
                confidence = max(0, confidence - penalty)
                _adxdi_ded = _pre_adxdi - confidence
                _penalty_tracker.append((f"ADX/DI Guard gap={_conflict_gap:.1f} [{cap_reason}]", _adxdi_ded))
                _adx_str3 = f"{pre_adx:.1f}" if pre_adx is not None else "N/A"
                print(f"[ADX/DI GUARD] ⚠️ {direction.value} SMOOTH PENALTY: {_conflict_side} "
                      f"gap={_conflict_gap:.1f} (threshold={DI_CONFLICT_THRESHOLD}, TF={timeframe}, "
                      f"ADX={_adx_str3}) raw={raw_penalty:.1f}% → capped={penalty}% [{cap_reason}] "
                      f"→ confidence={confidence}%")
                logger.info("⚠️ [PENALTY APPLIED] ADX/DI Guard %s gap=%.1f → -%d%% | %d%% → %d%%",
                            _conflict_side, _conflict_gap, _adxdi_ded, _pre_adxdi, confidence)

            else:
                # DI aligned with signal direction (or gap too small) — log confirmation
                _adx_str = f"{pre_adx:.1f}" if pre_adx is not None else "N/A"
                print(f"[ADX/DI GUARD] ✅ {direction.value} CONFIRMED: "
                      f"DI+ {pre_plus_di:.1f} vs DI- {pre_minus_di:.1f} (gap={di_gap:+.1f}, "
                      f"threshold={DI_CONFLICT_THRESHOLD}, TF={timeframe}, ADX={_adx_str})")

        # ============================================
        # 🛡️ MOMENTUM GUARD — TREND-KILLER RULE (PART 2 FIX 2)
        #
        # Rule: If MACD Line > Signal Line AND Price > EMA20,
        #       all SELL signals from Order Blocks must be downgraded
        #       by 50% confidence UNLESS a reversal candle is detected
        #       (Pin Bar or Engulfing).
        #
        # Rationale: When MACD is bullish AND price is above EMA20,
        # the immediate trend is UP. An Order Block SELL in this context
        # is counter-trend and high-risk. We penalize it heavily unless
        # there is a confirmed reversal candle pattern.
        # ============================================
        if (direction == SignalDirection.SELL
                and macd_line is not None and macd_signal is not None
                and macd_line > macd_signal):
            # Check price vs EMA20
            try:
                closes_for_ema = [float(k["close"]) for k in klines[-50:]]
                if len(closes_for_ema) >= 20:
                    ema20 = closes_for_ema[0]
                    mult20 = 2.0 / (20 + 1)
                    for c in closes_for_ema[1:]:
                        ema20 = (c - ema20) * mult20 + ema20
                    price_above_ema20 = current_price > ema20

                    if price_above_ema20:
                        # Check for reversal candle (Pin Bar or Bearish Engulfing)
                        reversal_detected = False
                        reversal_name = ""
                        if len(klines) >= 2:
                            last = klines[-1]
                            prev = klines[-2]
                            body = abs(last["close"] - last["open"])
                            candle_range = last["high"] - last["low"]
                            upper_wick = last["high"] - max(last["close"], last["open"])
                            # Pin Bar: upper wick >= 2x body
                            if candle_range > 0 and upper_wick >= 2 * body:
                                reversal_detected = True
                                reversal_name = "Pin Bar"
                            # Bearish Engulfing: current body engulfs previous body
                            elif (last["close"] < last["open"]  # bearish candle
                                  and last["open"] >= prev["close"]
                                  and last["close"] <= prev["open"]):
                                reversal_detected = True
                                reversal_name = "Bearish Engulfing"

                        if not reversal_detected:
                            # [v15] Mode-aware: scalping=15% swing=30%
                            old_conf = confidence
                            penalty = _TREND_KILLER_PENALTY
                            confidence = max(0, confidence - penalty)
                            _tk_ded = old_conf - confidence
                            _penalty_tracker.append(("TREND-KILLER: SELL vs bullish MACD+EMA20", _tk_ded))
                            print(
                                f"[TREND-KILLER] ⚠️ SELL penalty -{penalty}pts [{effective_mode}]: "
                                f"MACD bullish ({macd_line:.4f}>{macd_signal:.4f}) "
                                f"+ Price ({current_price:.2f}) > EMA20 ({ema20:.2f}) "
                                f"— no reversal candle. {old_conf}% → {confidence}%"
                            )
                            logger.info("⚠️ [PENALTY APPLIED] TREND-KILLER SELL vs bullish → -%d%% | %d%% → %d%%",
                                        _tk_ded, old_conf, confidence)
                        else:
                            print(f"[TREND-KILLER] ✅ Reversal candle ({reversal_name}) detected. No penalty applied.")
            except Exception as e:
                print(f"[TREND-KILLER] ⚠️ Error calculating EMA20 or checking candles: {e}")

        # =============================================================================
        # 📐 FATAL CONFLICT PENALTIES (DIVERGENCE & FVG) — [SCALP FIX ACTIVE]
        # =============================================================================
        divergence = self._detect_divergence(klines)
        if divergence["has_divergence"]:
            div_type = divergence["divergence_type"]
            if direction == SignalDirection.BUY and div_type == "bearish":
                _pre_div = confidence
                confidence = max(0, confidence - 10)
                _div_ded = _pre_div - confidence
                _penalty_tracker.append((f"Divergence bearish vs BUY", _div_ded))
                print(f"[DOWN] DIVERGENCE PENALTY: BUY confidence reduced by 10% due to {div_type} divergence")
                logger.info("⚠️ [PENALTY APPLIED] Divergence %s vs BUY → -%d%% | %d%% → %d%%",
                            div_type, _div_ded, _pre_div, confidence)
            elif direction == SignalDirection.SELL and div_type == "bullish":
                _pre_div = confidence
                confidence = max(0, confidence - 10)
                _div_ded = _pre_div - confidence
                _penalty_tracker.append((f"Divergence bullish vs SELL", _div_ded))
                print(f"[UP] DIVERGENCE PENALTY: SELL confidence reduced by 10% due to {div_type} divergence")
                logger.info("⚠️ [PENALTY APPLIED] Divergence %s vs SELL → -%d%% | %d%% → %d%%",
                            div_type, _div_ded, _pre_div, confidence)

        if ob_fvg_status == "bearish" and direction == SignalDirection.BUY:
            _pre_ob = confidence
            confidence = max(0, confidence - 15)
            _ob_ded = _pre_ob - confidence
            _penalty_tracker.append(("OB Bearish Supply vs BUY", _ob_ded))
            print("🛑 ORDER BLOCK PENALTY: BUY confidence reduced by 15% due to Bearish Supply Zone")
            logger.info("⚠️ [PENALTY APPLIED] OB Bearish Supply vs BUY → -%d%% | %d%% → %d%%",
                        _ob_ded, _pre_ob, confidence)
        elif ob_fvg_status == "bullish" and direction == SignalDirection.SELL:
            _pre_ob = confidence
            confidence = max(0, confidence - 15)
            _ob_ded = _pre_ob - confidence
            _penalty_tracker.append(("OB Bullish Demand vs SELL", _ob_ded))
            print("🛑 ORDER BLOCK PENALTY: SELL confidence reduced by 15% due to Bullish Demand Zone")
            logger.info("⚠️ [PENALTY APPLIED] OB Bullish Demand vs SELL → -%d%% | %d%% → %d%%",
                        _ob_ded, _pre_ob, confidence)


        # ============================================
        # RSI MOMENTUM EXHAUSTION PENALTY v13
        # ============================================
        # RSI < 40 on SELL = market oversold → strong bounce likely (was 35 → too tight)
        # RSI > 60 on BUY  = market overbought → pullback likely (was 65 → too loose)
        #
        # Root cause of SELL C:75 @ 4383 loss:
        #   H1 RSI=32.79 (deep oversold) but M15 RSI=43 → old threshold missed it
        #   C:75 - 10% = 67% → still passed 42% gate → trade entered → SL hit by 20pt bounce
        #
        # Fix: threshold 35→40, penalty ×0.90→×0.80 (-20%)
        #   C:75 × 0.80 = 60% → passes (still valid signal)
        #   C:50 × 0.80 = 40% → blocked (weak signal in oversold zone)
        RSI_SELL_EXHAUSTION = 40   # [v13] was 35 → catches deeper oversold bounces
        RSI_BUY_EXHAUSTION  = 60   # [v13] was 65 → catches overbought pullbacks earlier
        rsi_exhaustion_detected = False
        rsi_exhaustion_side = ""

        if rsi_value is not None:
            if direction == SignalDirection.SELL and rsi_value < RSI_SELL_EXHAUSTION:
                # [v14] floor 25 → 0, penalty ×0.80 kept
                old_conf = confidence
                confidence = max(0, int(confidence * 0.80))
                _rsi_ded = old_conf - confidence
                _penalty_tracker.append((f"RSI Exhaustion SELL RSI={rsi_value:.1f} Oversold", _rsi_ded))
                rsi_exhaustion_detected = True
                rsi_exhaustion_side = "RSI_Oversold"
                print(
                    f"[RSI-EXHAUSTION] ⚠️ SELL RSI={rsi_value:.1f} < {RSI_SELL_EXHAUSTION}"
                    f" (OVERSOLD) → confidence {old_conf}% → {confidence}% (-20%) [v14]"
                )
                logger.info("⚠️ [PENALTY APPLIED] RSI Exhaustion SELL Oversold RSI=%.1f → -%d%% | %d%% → %d%%",
                            rsi_value, _rsi_ded, old_conf, confidence)
            elif direction == SignalDirection.BUY and rsi_value > RSI_BUY_EXHAUSTION:
                # [v14] floor 25 → 0, penalty ×0.80 kept
                old_conf = confidence
                confidence = max(0, int(confidence * 0.80))
                _rsi_ded = old_conf - confidence
                _penalty_tracker.append((f"RSI Exhaustion BUY RSI={rsi_value:.1f} Overbought", _rsi_ded))
                rsi_exhaustion_detected = True
                rsi_exhaustion_side = "RSI_Overbought"
                print(
                    f"[RSI-EXHAUSTION] ⚠️ BUY RSI={rsi_value:.1f} > {RSI_BUY_EXHAUSTION}"
                    f" (OVERBOUGHT) → confidence {old_conf}% → {confidence}% (-20%) [v14]"
                )
                logger.info("⚠️ [PENALTY APPLIED] RSI Exhaustion BUY Overbought RSI=%.1f → -%d%% | %d%% → %d%%",
                            rsi_value, _rsi_ded, old_conf, confidence)

        # ════════════════════════════════════════════════════════════════════
        # [v17] TOTAL PENALTY CAP — max 40% of base confidence
        # Prevents penalty stacking from killing valid signals.
        # Example: base=75% → max deduction=30% → floor=45%
        # Without cap: D1(-20%) + COMPASS(-30%) + H4(-35%) = -85% → 0%
        # With cap:    same penalties capped at -30% → 45% (still below gate if bad)
        # ════════════════════════════════════════════════════════════════════
        _max_allowed_deduction = int(base_confidence_before_penalties * 0.40)
        if confidence > 0 and (base_confidence_before_penalties - confidence) > _max_allowed_deduction:
            confidence = max(0, base_confidence_before_penalties - _max_allowed_deduction)
            logger.info("[PENALTY-CAP] Total deduction capped at %d%% (40%% of base=%d%%) → confidence=%d%%",
                        _max_allowed_deduction, base_confidence_before_penalties, confidence)
        # ════════════════════════════════════════════════════════════════════
        # 📊 FULL MATH EQUATION — penalty math log (journalctl -u tigretrade)
        # ════════════════════════════════════════════════════════════════════
        _total_deduction = base_confidence_before_penalties - confidence
        _raw_result = base_confidence_before_penalties
        _math_parts = [f"{base_confidence_before_penalties}"]
        for _plabel, _pamt in _penalty_tracker:
            if _pamt > 0:
                _raw_result -= _pamt
                _math_parts.append(f"{_pamt}({_plabel})")
        _math_equation = " - ".join(_math_parts)
        _clamped = max(0, min(100, confidence))

        print(
            f"[PENALTY-SUMMARY] {symbol} {direction.value}: "
            f"base={base_confidence_before_penalties}% → final={confidence}% "
            f"(total_deduction={_total_deduction}%)"
        )
        logger.info("══════════════════════════════════════════════════")
        logger.info("📊 [MATH] %s %s TF=%s", symbol, direction.value, timeframe)
        if _penalty_tracker:
            for _plabel, _pamt in _penalty_tracker:
                logger.info("   ├─ PENALTY: -%d%% ← %s", _pamt, _plabel)
        else:
            logger.info("   ├─ NO PENALTIES APPLIED")
        logger.info("   └─ [MATH] %s = %d%% → CLAMPED TO: %d%%",
                    _math_equation, _raw_result, _clamped)
        logger.info("══════════════════════════════════════════════════")

        # ============================================
        # [BLOCK] BIG 5 INSTANT BLOCK: If confidence = 0%, return blocked signal
        # This happens when < 4/5 agree, MACD conflict, or H1 trend filter
        # ============================================
        if confidence == 0:
            if not block_reason:
                block_reason = f"[BLOCK] Big 6: {agreeing_count}/{len(strategy_results)} agreement"
                if h1_trend_blocked:
                    block_reason = f"[COMPASS] H1 Trend Filter: {direction.value} against {h1_trend} trend"
            print(f"[BLOCK] BIG 6 BLOCKED: {symbol} — confidence 0% | Reason: {block_reason}")
            return TradingSignal(
                symbol=symbol,
                market_type=market_type,
                direction=direction,
                current_price=current_price,
                entry_price=current_price,
                tp1=current_price, tp2=current_price, tp3=current_price,
                stop_loss=current_price,
                confidence=0,
                risk_reward_ratio=0,
                strategies=strategy_results,
                strategies_agreeing=agreeing_count,
                total_strategies=len(self.strategies),
                timestamp=datetime.utcnow(),
                timeframe=timeframe,
                signal_blocked=True,
                **indicator_fields,
                signal_type=_signal_type_tag,
                trading_mode=effective_mode,
                news_warning=block_reason,
                higher_tf_trend=h1_trend,
                has_fvg=ob_has_fvg,
                fvg_message=ob_fvg_message,
                fvg_status=ob_fvg_status,
                fvg_confidence=ob_fvg_confidence,
                # [v16] Penalty breakdown — show block reason as penalty
                penalty_breakdown=[{"reason": block_reason, "pct": base_confidence_before_penalties}],
                base_confidence=base_confidence_before_penalties,
            )
        
        # ============================================
        # [BLOCK] v5.0 CONFIDENCE FLOOR: Block signals below 70% (kill garbage before EA)
        # ============================================
        if confidence < min_confidence:
            print(f"[BLOCK] CONFIDENCE FLOOR: {symbol} — {confidence}% < {min_confidence}% minimum -> BLOCKED")
            return TradingSignal(
                symbol=symbol,
                market_type=market_type,
                direction=direction,
                current_price=current_price,
                entry_price=current_price,
                tp1=current_price, tp2=current_price, tp3=current_price,
                stop_loss=current_price,
                confidence=confidence,
                risk_reward_ratio=0,
                strategies=strategy_results,
                strategies_agreeing=agreeing_count,
                total_strategies=len(self.strategies),
                timestamp=datetime.utcnow(),
                timeframe=timeframe,
                signal_blocked=True,
                **indicator_fields,
                signal_type=_signal_type_tag,
                trading_mode=effective_mode,
                news_warning=f"[BLOCK] Confidence too low: {confidence}% < {min_confidence}%",
                higher_tf_trend=h1_trend,
                has_fvg=ob_has_fvg,
                fvg_message=ob_fvg_message,
                fvg_status=ob_fvg_status,
                fvg_confidence=ob_fvg_confidence,
                # [v16] Penalty breakdown — show all penalties even on blocked signals
                penalty_breakdown=[{"reason": label, "pct": amt} for label, amt in _penalty_tracker],
                base_confidence=base_confidence_before_penalties,
            )
        
        # ============================================
        # 🔒 v5.0 DIRECTION LOCK: Prevent rapid signal flips
        # [FIX v11] Reduced from 15 → 5 minutes: Gold can reverse in 15min,
        # locking it that long was blocking valid reversal signals.
        # Added override: if new signal is 15+ pts stronger, break the lock.
        # ============================================
        DIRECTION_LOCK_MINUTES = 5  # was 15 → 5 minutes
        
        prev = self._last_signals.get(symbol)
        if prev and prev.get("direction") and prev.get("confidence", 0) >= 70:
            prev_dir = prev["direction"]
            prev_conf = prev.get("confidence", 70)
            prev_time = prev.get("timestamp")
            
            if prev_dir != direction.value and prev_time:
                elapsed = (datetime.utcnow() - prev_time).total_seconds()
                lock_seconds = DIRECTION_LOCK_MINUTES * 60
                
                # Override lock if new signal is significantly stronger
                strong_reversal = confidence >= prev_conf + 15
                
                if elapsed < lock_seconds and not strong_reversal:
                    remaining = int((lock_seconds - elapsed) / 60)
                    print(f"🔒 DIRECTION LOCK: {symbol} — {prev_dir} locked for {remaining}min more. "
                          f"New {direction.value}({confidence}%) REJECTED -> keeping {prev_dir}")
                    # Force previous direction
                    direction = SignalDirection.BUY if prev_dir == "BUY" else SignalDirection.SELL
                elif strong_reversal:
                    print(f"🔓 DIRECTION LOCK BROKEN: {symbol} — {direction.value}({confidence}%) "
                          f"is {confidence - prev_conf}pts stronger than {prev_dir}({prev_conf}%) → OVERRIDE")

        
        # Update last signal cache
        now = datetime.utcnow()
        self._last_signals[symbol] = {"direction": direction.value, "timestamp": now, "confidence": confidence}
        
        # ============================================
        # RSI VALUE (for display, no confidence manipulation)
        # ============================================
        # rsi_value already calculated at top
        
        # ============================================
        # SPREAD FILTER: Warning only, no confidence crushing
        # ============================================
        spread_warning = None
        is_scalping = is_scalping_timeframe(timeframe)
        if is_scalping and not self._check_spread_filter(symbol, market_type, current_spread):
            spread_warning = "[WARN] Spread عالي - احترس!"
        
        # AUTO-BLOCK SPREAD FOR GOLD — [SHIELD] THE GUARD (v6.2: ACTIVE BLOCKER!)
        spread_blocked, gold_spread_msg = self._check_gold_spread_block(symbol, current_spread)
        if spread_blocked:
            print(f"[SHIELD] THE GUARD: {symbol} — {gold_spread_msg} -> SIGNAL BLOCKED!")
            return TradingSignal(
                symbol=symbol,
                market_type=market_type,
                direction=direction,
                current_price=current_price,
                entry_price=current_price,
                tp1=current_price, tp2=current_price, tp3=current_price,
                stop_loss=current_price,
                confidence=0,
                risk_reward_ratio=0,
                strategies=strategy_results,
                strategies_agreeing=agreeing_count,
                total_strategies=len(self.strategies),
                timestamp=datetime.utcnow(),
                timeframe=timeframe,
                signal_blocked=True,
                **indicator_fields,
                signal_type=_signal_type_tag,
                trading_mode=effective_mode,
                news_warning=gold_spread_msg or "[SHIELD] THE GUARD: Spread too high!",
                higher_tf_trend=h1_trend,
                has_fvg=ob_has_fvg,
                fvg_message=ob_fvg_message,
                fvg_status=ob_fvg_status,
                fvg_confidence=ob_fvg_confidence,
            )
        
        # Calculate ATR for dynamic SL
        atr_value = self._calculate_atr(klines)
        atr_multiplier = get_atr_multiplier(timeframe)
        
        entry_price = current_price
        
        # R:R Multipliers from config
        RR_TP1 = RR_MULTIPLIERS.get("TP1", 1.0)
        RR_TP2 = RR_MULTIPLIERS.get("TP2", 1.5)
        RR_TP3 = RR_MULTIPLIERS.get("TP3", 2.0)
        
        # [ML] ML R:R OVERRIDES — Phase 2/3 adjusts TP distances based on historical performance
        ml_rr_active = False
        if self._ml_rr_overrides:
            RR_TP1 = self._ml_rr_overrides.get("TP1", RR_TP1)
            RR_TP2 = self._ml_rr_overrides.get("TP2", RR_TP2)
            RR_TP3 = self._ml_rr_overrides.get("TP3", RR_TP3)
            ml_rr_active = True
            print(f"[ML] ML R:R ACTIVE: TP1={RR_TP1}, TP2={RR_TP2}, TP3={RR_TP3}")
        
        # ============================================
        # VOLATILITY-STATE SL FOR GOLD SCALPING
        # ============================================
        volatility_state_used = False
        
        if atr_value > 0:
            if ENABLE_VOLATILITY_STATE_SL and "XAU" in symbol.upper() and is_scalping:
                sl_distance, vol_tp_mult, vol_state = get_gold_volatility_sl(atr_value)
                RR_TP1 = vol_tp_mult
                RR_TP2 = vol_tp_mult * 1.3
                RR_TP3 = vol_tp_mult * 1.7
                volatility_state_used = True
                # [FIX-4] Forensic Audit: Add slippage buffer to Gold scalping SL
                # Audit showed $1.27 slippage consumed 63% of $2.0 SL before trade started.
                # Buffer = 1.5 pts minimum to survive typical Tokyo session slippage.
                GOLD_SLIPPAGE_BUFFER = 1.5
                sl_distance = sl_distance + GOLD_SLIPPAGE_BUFFER
                state_emoji = {"calm": "🟢", "normal": "🟡", "volatile": "🔴"}.get(vol_state, "⚪")
                print(f"{state_emoji} GOLD VOLATILITY SL: {vol_state.upper()} (ATR=${atr_value:.2f}) -> SL={sl_distance:.1f} ({sl_distance*10:.0f}pts) [+{GOLD_SLIPPAGE_BUFFER}pt slippage buffer]")
            elif "XAU" in symbol.upper() and timeframe in ["4h", "4hour", "1d", "1day", "1w", "1week"]:
                # SWING: Fixed wider SL for Gold (ATR from M5 data is too small)
                sl_distance = max(atr_value * atr_multiplier, 6.0)  # Min $6.0 (600pts)
                print(f"🏔️ GOLD SWING SL: {timeframe} -> SL=${sl_distance:.1f} ({sl_distance*10:.0f}pts)")
            elif "XAU" in symbol.upper() and timeframe in ["30m", "1h", "1hour"]:
                # INTRADAY: Medium SL for Gold
                sl_distance = max(atr_value * atr_multiplier, 4.0)  # Min $4.0 (400pts)
                print(f"📊 GOLD INTRADAY SL: {timeframe} -> SL=${sl_distance:.1f} ({sl_distance*10:.0f}pts)")
            else:
                sl_distance = atr_value * atr_multiplier
        else:
            config = self.FALLBACK_SL_CONFIG.get(timeframe, self.DEFAULT_CONFIG)
            sl_percent = config["sl_crypto"] if market_type == MarketType.CRYPTO else config["sl_forex"]
            sl_distance = entry_price * (sl_percent / 100)
        
        # ============================================================
        # [FIX 2] STRUCTURAL SHIELD — Swing High/Low SL Adjustment
        #
        # Problem: ATR-based SL is a blind mathematical distance.
        # If it lands inside the noise zone (above the local low for BUY,
        # below the local high for SELL), it will be hunted by the broker.
        #
        # Solution: Look back 12 candles to find the nearest structural
        # level (Lowest Low for BUY, Highest High for SELL).
        # If the ATR-based SL is EXPOSED (closer to entry than the
        # structural level), move it BEHIND the structure + 0.3×ATR buffer.
        # Then recompute TP1/2/3 from the new sl_distance to preserve R:R.
        # ============================================================
        try:
            _STRUCTURAL_LOOKBACK = 12   # candles
            _STRUCTURAL_BUFFER   = 0.3  # × ATR safety margin behind structure

            if len(klines) >= _STRUCTURAL_LOOKBACK and atr_value > 0:
                _recent = klines[-_STRUCTURAL_LOOKBACK:]

                if direction == SignalDirection.BUY:
                    # Structural level = Lowest Low in last 12 candles
                    _struct_level = min(c["low"] for c in _recent)
                    _struct_sl    = _struct_level - (_STRUCTURAL_BUFFER * atr_value)
                    _atr_sl       = entry_price - sl_distance   # current ATR-based SL price

                    # Exposed = ATR SL is ABOVE the structural low (inside noise)
                    if _atr_sl > _struct_sl:
                        _new_sl_distance = entry_price - _struct_sl
                        _old_dist = sl_distance
                        sl_distance = _new_sl_distance
                        print(
                            f"[STRUCT-SHIELD] {symbol} BUY: SL adjusted structurally "
                            f"behind Swing Low={_struct_level:.2f} "
                            f"(+{_STRUCTURAL_BUFFER}xATR buffer). "
                            f"New Distance: {sl_distance:.2f} pts "
                            f"(was {_old_dist:.2f} pts, ATR={atr_value:.2f})"
                        )
                        import logging as _shlog
                        _shlog.getLogger(__name__).info(
                            "[STRUCT-SHIELD] %s BUY: SL adjusted behind Swing Low=%.2f. "
                            "New Distance: %.2f pts (was %.2f pts)",
                            symbol, _struct_level, sl_distance, _old_dist
                        )

                else:  # SELL
                    # Structural level = Highest High in last 12 candles
                    _struct_level = max(c["high"] for c in _recent)
                    _struct_sl    = _struct_level + (_STRUCTURAL_BUFFER * atr_value)
                    _atr_sl       = entry_price + sl_distance   # current ATR-based SL price

                    # Exposed = ATR SL is BELOW the structural high (inside noise)
                    if _atr_sl < _struct_sl:
                        _new_sl_distance = _struct_sl - entry_price
                        _old_dist = sl_distance
                        sl_distance = _new_sl_distance
                        print(
                            f"[STRUCT-SHIELD] {symbol} SELL: SL adjusted structurally "
                            f"behind Swing High={_struct_level:.2f} "
                            f"(+{_STRUCTURAL_BUFFER}xATR buffer). "
                            f"New Distance: {sl_distance:.2f} pts "
                            f"(was {_old_dist:.2f} pts, ATR={atr_value:.2f})"
                        )
                        import logging as _shlog
                        _shlog.getLogger(__name__).info(
                            "[STRUCT-SHIELD] %s SELL: SL adjusted behind Swing High=%.2f. "
                            "New Distance: %.2f pts (was %.2f pts)",
                            symbol, _struct_level, sl_distance, _old_dist
                        )
                    # else: ATR SL already beyond structure — no adjustment needed
            else:
                print(f"[STRUCT-SHIELD] Skipped: insufficient candles ({len(klines)}) or ATR=0")

        except Exception as _ss_e:
            print(f"[STRUCT-SHIELD] Error (non-blocking): {_ss_e}")
        
        # ============================================================
        # [FIX 1] DYNAMIC CAP EXPANSION — Anti-Stop-Hunt Protection
        #
        # Problem: A fixed SL cap (e.g. 12.0 on H1) forces the system
        # to NARROW the SL when ATR is high.  In a volatile market this
        # places the SL inside the normal noise range → easy stop hunt.
        #
        # Solution:
        #   1. Determine the base cap per timeframe (same as before).
        #   2. If the current volatility state is "volatile" (ATR > $50),
        #      expand the cap by 30% to give the trade room to breathe.
        #   3. If sl_distance STILL exceeds the expanded cap, SKIP the
        #      trade entirely (return blocked signal) — never narrow SL
        #      in a parabolic market.
        # ============================================================
        if "XAU" in symbol.upper():
            # ── Base caps (same as before) ───────────────────────────
            if is_scalping:
                _base_cap = 7.0    # Scalp 5M/15M
            elif timeframe in ["30m", "30min"]:
                _base_cap = 8.0    # Intraday 30M
            elif timeframe in ["1h", "1hour"]:
                _base_cap = 12.0   # H1
            elif timeframe in ["4h", "4hour"]:
                _base_cap = 20.0   # H4
            else:
                _base_cap = 25.0   # D1+

            # ── Dynamic expansion for volatile market ────────────────
            # vol_state is set earlier only when ENABLE_VOLATILITY_STATE_SL
            # is True AND symbol is XAU AND is_scalping.
            # For non-scalping timeframes we re-check ATR directly.
            _is_volatile_market = False
            if volatility_state_used and locals().get("vol_state") == "volatile":
                _is_volatile_market = True
            elif atr_value > 50.0:   # Non-scalping: ATR > $50 = volatile
                _is_volatile_market = True

            if _is_volatile_market:
                max_sl_gold = round(_base_cap * 1.30, 2)   # +30% expansion
                print(
                    f"[DYN-CAP] XAUUSD Volatility Cap expanded to {max_sl_gold:.1f} "
                    f"(base={_base_cap:.1f} x1.30) due to volatile market conditions."
                )
            else:
                max_sl_gold = _base_cap

            if sl_distance > max_sl_gold:
                # ── SKIP TRADE: SL exceeds even the expanded cap ─────
                _skip_msg = (
                    f"[SKIP] Trade skipped: Risk exceeds expanded volatility caps. "
                    f"sl_distance={sl_distance:.2f} > max_sl_gold={max_sl_gold:.2f} "
                    f"(TF={timeframe}, ATR={atr_value:.2f}, volatile={_is_volatile_market})"
                )
                print(_skip_msg)
                import logging as _caplog
                _caplog.getLogger(__name__).warning(_skip_msg)
                return TradingSignal(
                    symbol=symbol,
                    market_type=market_type,
                    direction=direction,
                    current_price=current_price,
                    entry_price=current_price,
                    tp1=current_price, tp2=current_price, tp3=current_price,
                    stop_loss=current_price,
                    confidence=0,
                    risk_reward_ratio=0,
                    strategies=strategy_results,
                    strategies_agreeing=agreeing_count,
                    total_strategies=len(self.strategies),
                    timestamp=datetime.utcnow(),
                    timeframe=timeframe,
                    signal_blocked=True,
                    **indicator_fields,
                    signal_type=_signal_type_tag,
                    trading_mode=effective_mode,
                    news_warning=_skip_msg,
                    higher_tf_trend=h1_trend,
                    has_fvg=ob_has_fvg,
                    fvg_message=ob_fvg_message,
                    fvg_status=ob_fvg_status,
                    fvg_confidence=ob_fvg_confidence,
                )

        # MAX SL CAP (for non-Gold or non-volatility-state)
        if not volatility_state_used:
            sl_valid, sl_msg, capped_distance = self._check_max_sl(symbol, market_type, sl_distance, entry_price)
            if not sl_valid:
                sl_distance = capped_distance

        # ── Recalculate TP/SL from (possibly adjusted) sl_distance ──────────
        # Calculate TP/SL levels
        if direction == SignalDirection.BUY:
            stop_loss = entry_price - sl_distance
            tp1 = entry_price + (sl_distance * RR_TP1)
            tp2 = entry_price + (sl_distance * RR_TP2)
            tp3 = entry_price + (sl_distance * RR_TP3)
        else:
            stop_loss = entry_price + sl_distance
            tp1 = entry_price - (sl_distance * RR_TP1)
            tp2 = entry_price - (sl_distance * RR_TP2)
            tp3 = entry_price - (sl_distance * RR_TP3)
        
        # ============================================
        # PULLBACK BUFFER — Limit Order Logic v10.1
        # ============================================
        # When RSI exhaustion detected AND Market Structure (CHoCH/BOS) agrees:
        # The trend is real BUT the entry is at an exhausted point — wait for pullback.
        # Limit price = entry + (sl_distance × 35%) toward the signal direction.
        # This avoids "selling the bottom" / "buying the top" market orders.
        ms_agreed = any(
            s.name == self.STRATEGY_MARKET_STRUCTURE and s.direction == direction
            for s in strategy_results
        )
        use_limit_order = rsi_exhaustion_detected and ms_agreed
        limit_entry_price = None

        if use_limit_order:
            pullback_buffer = sl_distance * 0.35   # 35% of SL distance = meaningful pullback
            # BUG FIX: 'decimals' is defined later (line 1903) — use inline calculation here
            _pb_decimals = 8 if market_type == MarketType.CRYPTO else 5
            if direction == SignalDirection.SELL:
                limit_entry_price = round(entry_price + pullback_buffer, _pb_decimals)
            else:
                limit_entry_price = round(entry_price - pullback_buffer, _pb_decimals)
            print(
                f"[PULLBACK-LIMIT] {symbol} {direction.value}: "
                f"MarketEntry={entry_price:.2f} → LimitEntry={limit_entry_price:.2f} "
                f"(pullback ±{pullback_buffer:.2f} pts, RSI={rsi_value:.1f}, {rsi_exhaustion_side})"
            )

        # Calculate R:R ratio
        risk = abs(entry_price - stop_loss)
        reward = abs(tp2 - entry_price)
        risk_reward = reward / risk if risk > 0 else 0
        
        # Determine decimal places based on market
        decimals = 8 if market_type == MarketType.CRYPTO else 5
        
        # Calculate entry zone
        entry_zone = self._calculate_entry_zone(klines, current_price, direction, decimals, timeframe)
        
        # Calculate MACD for display (ADX already calculated as pre_adx)
        # macd_line, macd_signal, macd_hist already calculated at top
        adx, plus_di, minus_di = pre_adx, pre_plus_di, pre_minus_di
        
        # Candle countdown
        candle_close_time, candle_remaining = self._calculate_candle_countdown(timeframe)
        
        # Momentum info (for display only — no confidence penalty)
        momentum_confirmed = False
        momentum_message = "No momentum data"
        if rsi_value is not None and macd_line is not None and macd_signal is not None:
            momentum_confirmed, momentum_message = self._check_momentum_confirmation(
                direction.value, rsi_value, macd_line, macd_signal
            )
        
        # Trailing stop level
        trailing_stop_pct = 0.003
        if direction == SignalDirection.BUY:
            trailing_stop_level = entry_price * (1 + trailing_stop_pct)
        else:
            trailing_stop_level = entry_price * (1 - trailing_stop_pct)
        
        # ============================================
        # FIX #4: SMART LOT SIZING (Leverage & Margin Aware)
        # ============================================
        is_crypto = market_type == MarketType.CRYPTO
        lot_data = calculate_smart_lot(
            balance=DEFAULT_BALANCE,
            risk_pct=DEFAULT_RISK_PERCENT,
            sl_distance=sl_distance,
            symbol=symbol,
            current_price=current_price,
            is_crypto=is_crypto,
        )
        recommended_lot = lot_data["smart_lot"]
        print(f"💰 SMART LOT: {symbol} = {recommended_lot} lots | Risk: ${lot_data['risk_dollars']} | Margin: ${lot_data['margin_required']} | Leverage: 1:{lot_data['leverage']}")
        
        # ============================================
        # SPREAD-ADJUSTED PROFIT CALCULATION
        # ============================================
        is_crypto = market_type == MarketType.CRYPTO
        typical_spread_value = get_typical_spread(symbol, is_crypto)
        
        if is_crypto:
            pip_value = current_price * 0.0001
        elif "JPY" in symbol.upper():
            pip_value = 0.01
        elif "XAU" in symbol.upper():
            pip_value = 0.1
        elif "XAG" in symbol.upper():
            pip_value = 0.01
        else:
            pip_value = 0.0001
        
        tp1_gross_pips = abs(tp1 - entry_price) / pip_value
        tp2_gross_pips = abs(tp2 - entry_price) / pip_value
        tp3_gross_pips = abs(tp3 - entry_price) / pip_value
        sl_gross_pips = abs(stop_loss - entry_price) / pip_value
        
        tp1_net_pips = round(tp1_gross_pips - typical_spread_value, 1)
        tp2_net_pips = round(tp2_gross_pips - typical_spread_value, 1)
        tp3_net_pips = round(tp3_gross_pips - typical_spread_value, 1)
        sl_actual_pips = round(sl_gross_pips + typical_spread_value, 1)
        
        spread_cost_warning = None
        spread_percent_of_tp1 = (typical_spread_value / tp1_gross_pips * 100) if tp1_gross_pips > 0 else 0
        if spread_percent_of_tp1 > 30:
            spread_cost_warning = f"[WARN] السبريد ({typical_spread_value} pips) يأكل {spread_percent_of_tp1:.0f}% من TP1!"
        elif spread_percent_of_tp1 > 20:
            spread_cost_warning = f"📊 السبريد ({typical_spread_value} pips) = {spread_percent_of_tp1:.0f}% من TP1"
                
        # Divergence detection
        divergence = self._detect_divergence(klines)

        # ── [QA Guard] Final confidence clamp — defensive safety net ────────
        # Ensures confidence can never be negative regardless of future penalty
        # additions. Each individual penalty already uses max(0, ...) but this
        # is a belt-and-suspenders guard at the return boundary.
        confidence = max(0, min(100, confidence))

        # ── BREAK-EVEN — 1:1 R:R Trigger (v15) ─────────────────────────────
        # Trigger price = entry ± sl_distance (when profit = initial risk = 1R)
        # New SL        = entry ± buffer (lock in small profit above entry)
        # Applies to ALL trade types: MT5 manual, TigreTrade app, EA auto.
        #
        # Pip size per instrument:
        #   JPY pairs → 0.01 | XAU → 0.1 | XAG → 0.01 | Crypto → 1.0 | Forex → 0.0001
        _be_pip_size = (
            0.01   if "JPY" in symbol.upper() else
            0.1    if "XAU" in symbol.upper() else
            0.01   if "XAG" in symbol.upper() else
            1.0    if market_type == MarketType.CRYPTO else
            0.0001
        )
        _be_buffer = SL_TO_ENTRY_OFFSET_PIPS * _be_pip_size  # e.g. 1 pip buffer in price units

        if direction == SignalDirection.BUY:
            _be_trigger = round(entry_price + sl_distance, decimals)  # 1R profit level
            _be_sl      = round(entry_price + _be_buffer,  decimals)  # entry + 1 pip
        else:
            _be_trigger = round(entry_price - sl_distance, decimals)  # 1R profit level
            _be_sl      = round(entry_price - _be_buffer,  decimals)  # entry - 1 pip

        print(
            f"[BREAKEVEN-1R] {symbol} {direction.value}: "
            f"trigger={_be_trigger} (entry {entry_price} ± SL {sl_distance:.4f} = 1R), "
            f"new_sl={_be_sl} (entry ± {_be_buffer:.5f} buffer)"
        )

        return TradingSignal(
            symbol=symbol,
            market_type=market_type,
            direction=direction,
            current_price=current_price,
            entry_price=entry_price,
            tp1=round(tp1, decimals),
            tp2=round(tp2, decimals),
            tp3=round(tp3, decimals),
            stop_loss=round(stop_loss, decimals),
            confidence=confidence,
            risk_reward_ratio=round(risk_reward, 2),
            strategies=strategy_results,
            strategies_agreeing=agreeing_count,
            total_strategies=len(self.strategies),
            timestamp=datetime.utcnow(),
            timeframe=timeframe,
            atr_value=round(atr_value, decimals),
            spread=current_spread,
            is_scalping=is_scalping,
            # Entry zone fields
            optimal_entry=entry_zone["optimal_entry"],
            entry_zone_low=entry_zone["entry_zone_low"],
            entry_zone_high=entry_zone["entry_zone_high"],
            wait_for_entry=entry_zone["wait_for_entry"],
            entry_recommendation=entry_zone["entry_recommendation"],
            nearest_support=entry_zone["nearest_support"],
            nearest_resistance=entry_zone["nearest_resistance"],
            
            # Indicator fields
            rsi_value=rsi_value,
            macd_line=round(macd_line, 5) if macd_line is not None else None,
            macd_signal=round(macd_signal, 5) if macd_signal is not None else None,
            macd_histogram=round(macd_hist, 5) if macd_hist is not None else None,
            adx_value=round(adx, 2) if adx is not None else None,
            plus_di=round(plus_di, 2) if plus_di is not None else None,
            minus_di=round(minus_di, 2) if minus_di is not None else None,
            
            # Divergence fields (display only in Big 5)
            has_divergence=divergence["has_divergence"],
            divergence_type=divergence["divergence_type"],
            divergence_message=divergence["warning_message"],
            divergence_strength=divergence["strength"],
            
            # Candle countdown fields
            candle_close_time=candle_close_time,
            candle_remaining_seconds=candle_remaining,
            
            # Momentum (display only)
            momentum_confirmed=momentum_confirmed,
            momentum_message=momentum_message,
            
            # ADX (display only — no filter in Big 5)
            market_trending=True,
            adx_warning=None,
            
            # Risk management
            trailing_stop_level=round(trailing_stop_level, decimals),
            recommended_lot=recommended_lot,

            # PULLBACK BUFFER: entry_type + limit_entry_price (v10.1)
            entry_type="limit" if use_limit_order else "market",
            limit_entry_price=limit_entry_price,
            rsi_exhaustion_warning=rsi_exhaustion_side if rsi_exhaustion_detected else None,

            # Trend filter (Big 5: no MTF — always passed)
            trend_filter_passed=True,
            trend_filter_warning=None,
            higher_tf_trend=None,
            
            # Breakeven protection
            move_sl_to_entry_at_tp1=MOVE_SL_TO_ENTRY_AT_TP1,
            breakeven_trigger_price=_be_trigger,
            breakeven_sl=_be_sl,
            
            # Spread protection
            spread_blocked=False,
            spread_warning=spread_warning,
            
            # Spread-adjusted profits
            typical_spread=typical_spread_value,
            tp1_net_pips=tp1_net_pips,
            tp2_net_pips=tp2_net_pips,
            tp3_net_pips=tp3_net_pips,
            sl_actual_pips=sl_actual_pips,
            spread_cost_warning=spread_cost_warning,
            
            # FVG (Fair Value Gap) confirmation
            has_fvg=ob_has_fvg,
            fvg_message=ob_fvg_message,
            fvg_status=ob_fvg_status,
            fvg_confidence=ob_fvg_confidence,
            
            # Smart lot sizing
            smart_lot=lot_data["smart_lot"],
            margin_required=lot_data["margin_required"],
            risk_dollars=lot_data["risk_dollars"],
            max_lot_for_margin=lot_data["max_lot_for_margin"],
            leverage=lot_data["leverage"],
            
            # Market regime
            market_regime=market_regime if isinstance(market_regime, str) else "unknown",
            weighted_score=round(weighted_score, 3),
            
            # ML R:R override status
            ml_rr_active=ml_rr_active,

            # [v15] Trading mode — Scalping vs Swing
            signal_type=_signal_type_tag,       # "SCALP" | "SWING" — Flutter UI color tag
            trading_mode=effective_mode,         # "scalping" | "swing" — effective mode used

            # [v16] Penalty breakdown — transparency for user
            penalty_breakdown=[{"reason": label, "pct": amt} for label, amt in _penalty_tracker],
            base_confidence=base_confidence_before_penalties,
        )
    
    def _calculate_consensus(
        self, 
        results: List[StrategyResult]
    ) -> tuple:
        """
        WEIGHTED CONSENSUS — FIX #3 (replaces simple vote counting)
        
        Each strategy's vote is weighted by its dynamic weight.
        Confidence = weighted sum of agreeing strategies × 100.
        
        Rules:
        1. Sum weights of strategies voting BUY vs SELL
        2. Direction = highest weighted side
        3. Confidence = weighted_score × 100 (continuous, not stepped)
        4. Minimum weighted_score = MIN_WEIGHTED_SCORE (0.45) to pass
        5. CONFLICT: MACD vs Market Structure with low weight -> penalty
        
        Returns:
            (direction, confidence_percentage, agreeing_count, weighted_score)
        """
        buy_weight = 0.0
        sell_weight = 0.0
        buy_count = 0
        sell_count = 0
        
        # Track individual strategy votes for conflict detection
        strategy_votes = {}  # {name: direction}
        strategy_weights = {}  # {name: weight}
        
        for result in results:
            w = getattr(result, '_weight', DEFAULT_STRATEGY_WEIGHT)
            strategy_weights[result.name] = w
            
            if result.direction == SignalDirection.BUY and result.strength >= 10:
                buy_weight += w
                buy_count += 1
                strategy_votes[result.name] = "BUY"
            elif result.direction == SignalDirection.SELL and result.strength >= 10:
                sell_weight += w
                sell_count += 1
                strategy_votes[result.name] = "SELL"
            else:
                strategy_votes[result.name] = "NEUTRAL"
        
        # Determine majority direction by WEIGHT (not just count)
        if buy_weight >= sell_weight and buy_weight > 0:
            direction = SignalDirection.BUY
            weighted_score = buy_weight
            agreeing = buy_count
        elif sell_weight > buy_weight:
            direction = SignalDirection.SELL
            weighted_score = sell_weight
            agreeing = sell_count
        else:
            direction = SignalDirection.BUY
            weighted_score = 0.0
            agreeing = 0
        
        # ============================================
        # CONFLICT DETECTION: MACD vs Market Structure
        # ============================================
        macd_vote = strategy_votes.get(self.STRATEGY_MACD, "NEUTRAL")
        structure_vote = strategy_votes.get(self.STRATEGY_MARKET_STRUCTURE, "NEUTRAL")
        rsi_vote = strategy_votes.get(self.STRATEGY_RSI, "NEUTRAL")
        
        conflict_detected = False
        if macd_vote != "NEUTRAL" and structure_vote != "NEUTRAL":
            if macd_vote != structure_vote:
                conflict_detected = True
                print(f"WEIGHTED CONFLICT: MACD={macd_vote}(w={strategy_weights.get(self.STRATEGY_MACD, 0):.2f}) vs MS={structure_vote}(w={strategy_weights.get(self.STRATEGY_MARKET_STRUCTURE, 0):.2f})")
        
        # ============================================
        # FIX v7.0: OSCILLATOR OVERRIDE REMOVED — LOG ONLY (no direction flip, no penalty)
        # Old code converted 3/5 BUY (score=0.60) into 2/5 SELL (score=0.40 < 0.60) → 0% confidence.
        # MACD and RSI already cast SELL votes into sell_weight — no need to override.
        # The weighted sum (buy_weight vs sell_weight) handles oscillator signals correctly.
        # ============================================
        if macd_vote != "NEUTRAL" and rsi_vote != "NEUTRAL" and macd_vote == rsi_vote:
            oscillator_dir = macd_vote
            if oscillator_dir != direction.value:
                print(f"[OSCILLATOR NOTE] MACD={macd_vote}+RSI={rsi_vote} oppose {direction.value} "
                      f"— no override applied (weights already reflect disagreement)")
        
        # ============================================
        # WEIGHTED CONFIDENCE SCORING (v9.5)
        # ============================================
        if weighted_score >= MIN_WEIGHTED_SCORE:
            # Weighted confidence calculation: use the sum of weights of agreeing strategies (weighted score)
            # This ensures that agreement among key strategies (like Market Structure & Order Blocks)
            # produces higher confidence than agreement among minor indicators.
            confidence = int(weighted_score * 100)
            confidence = min(100, confidence)  # Cap at 100
            if conflict_detected:
                print(f"[WARN] MACD/MS conflict noted (no penalty — score already reflects it)")
        else:
            confidence = 0    # BLOCKED
            print(f"[BLOCK] WEIGHTED BLOCK: score={weighted_score:.2f} < {MIN_WEIGHTED_SCORE} -> BLOCKED")
        
        # Log weighted details
        vote_str = ", ".join([f"{k}={v}(w={strategy_weights.get(k, 0):.2f})" for k, v in strategy_votes.items()])
        print(f"[STATS] WEIGHTED CONSENSUS: {direction.value} | score={weighted_score:.2f} | {agreeing}/{len(results)} agree | conf={confidence}% | {vote_str}")

        # ── JOURNALCTL-VISIBLE BASE CONFIDENCE LOG ──────────────────────────
        logger.info("══════════════════════════════════════════════════")
        logger.info("[BASE CONFIDENCE] %s | %d/%d strategies agree | Weighted Score: %.2f",
                    direction.value, agreeing, len(results), weighted_score)
        logger.info("[BASE CONFIDENCE] ██ BASE CONFIDENCE: %d%% ██  (قبل أي عقوبات/حظر)",
                    confidence)
        logger.info("[BASE CONFIDENCE] التصويت التفصيلي: %s", vote_str)
        if weighted_score < MIN_WEIGHTED_SCORE:
            logger.warning(
                "[BASE CONFIDENCE] ⛔ WEIGHTED BLOCK: score=%.2f < %.2f "
                "→ BASE CONFIDENCE = 0%% (محجوب قبل أي عقوبات)",
                weighted_score, MIN_WEIGHTED_SCORE
            )
        logger.info("══════════════════════════════════════════════════")

        return direction, confidence, agreeing, weighted_score
    
    def create_summary(self, signal: TradingSignal) -> SignalSummary:
        """Create a summary from a full signal"""
        tp1_percent = abs(signal.tp1 - signal.entry_price) / signal.entry_price * 100
        sl_percent = abs(signal.stop_loss - signal.entry_price) / signal.entry_price * 100
        
        return SignalSummary(
            symbol=signal.symbol,
            market_type=signal.market_type,
            direction=signal.direction,
            current_price=signal.current_price,
            confidence=signal.confidence,
            tp1_percent=round(tp1_percent, 2),
            stop_loss_percent=round(sl_percent, 2),
            timestamp=signal.timestamp
        )


# Singleton instance
signal_generator = SignalGenerator()
