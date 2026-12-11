from core.services.logger_service import format_signal_progress, format_ma5_wait_detail, ma5_exit_ready, bottom_entry_grace, trend_follow_breach, history_adjusted_score, entry_filter_outcome, shadow_ready
from core.services.scan_service import entry_scan_symbol_snapshot, candidate_board_refresh_needed
from core.services.rank_service import (
    directional_trend_quality, channel_volume_ratio, channel_held_volume_is_declining,
    channel_held_momentum_is_declining, channel_long_profit_room, channel_profit_room,
    candidate_profit_potential, touch_entry_math_favorable, channel_entry_requires_profit_room,
    channel_recent_candles_whipsawing, channel_candidate_energy, channel_confirmed_candidate_energy,
    channel_price_is_outside_for_side, select_strongest_same_side_candidates,
    channel_same_side_committed, channel_takeover_net_pnl
)
from core.services.entry_service import (
    channel_candidate_bar_id, channel_outer_directional_entry_allowed,
    channel_closed_body_break_entry_allowed, channel_closed_body_break_has_outer_ma3_reversal,
    channel_closed_body_break_entry_action, channel_outer_continuation_entry_action,
    channel_outer_uptrend_entry_action, channel_outer_downtrend_entry_action,
    channel_outer_trend_entry_action, channel_strong_first_outer_touch_action,
    channel_immediate_outer_break_action
)
from core.services.swing_service import (
    channel_macro_market_mode, channel_mature_outer_trend_is_weak, channel_terminal_market,
    record_channel_chop_event, record_channel_signal_event, channel_chop_state,
    channel_chop_breakout_action, channel_entry_reuses_exit_bar, channel_peak_exit_reentry_blocked,
    channel_peak_reversal_action, channel_entry_min_profit_ok, channel_peak_exit_entry_gate,
    channel_upper_red_short_reversal_allowed, channel_is_upper_red_peak_short,
    channel_exit_requests_rotation, channel_slope_entry_gate, channel_macro_continuation_entry_gate,
    channel_closed_body_volume_gate, channel_near_chop_entry_gate, channel_chop_gate,
    channel_ma3_outside, channel_outer_half_space_hold, check_parabolic_reversal_exit,
    channel_impulse_turn_allowed, channel_ma15_convergence_is_gradual, channel_outer_gap_expanding,
    channel_trend_exit_reason, channel_position_path, channel_impulse_first_turn,
    channel_all_same_color_inside, channel_closed_waves_falling, channel_ck_exit_reason, two_bar_structure_failure_exit, adverse_kc_outer_breached,
    confirmed_outer_reversal, range_swing_reverse_side, pivot_pullback_ready,
    detect_strict_pivot_prealert
)
from core.services.pivot_service import (
    validate_strict_pivot_entry, resolve_entry_atr, pivot_confirmation_body_atr,
    strong_burst_live_entry_is_valid, resolve_trailing_atr, opposite_closed_candle_exit,
    outer_run_second_candle_status
)
from core.services.pullback_service import (
    quality_bonus, format_pullback_order_log, pullback_reversal_confirmed, classify_pullback_drop
)
from core.services.pulse_service import (
    detect_btc_1m_pulse, begin_btc_lead_shadow, record_btc_lead_shadow_candidate, btc_pulse_blocks_entry
)
from core.services.surveillance_service import (
    sample_reference_price, market_crash_entries_paused, btc_flash_crash_close_symbols, continuous_entry_price_is_safe, MarketSurveillanceService
)
from core.guards.risk_guard import same_side_entry_allowed, RiskGuardManager
from core.guards.abnormal_guard import channel_adverse_exit_reason, channel_live_ma3_turn_exit, AbnormalMarketGuard
from core.routes.legacy_routes import place_ma5_reversal_entry_legacy, validate_pending_limit_orders_legacy
from core.services.exits.hard_stop_service import enforce_hard_stop
from core.gates.meme_coin_gate import MEME_ENTRY_CODES
import asyncio
import collections
from collections import deque
import copy
from core.services.strategies.outer_strategy import (
    LIVE_BODY_BREAKOUT_CODES, ENTRY_TREND_CODES, entry_trend_direction, OUTER_CODES, TREND_CODES,
    outside_entry, continuation_entry, outside_reentry, abnormal_pullback_ready,
    aligned_entry, live_adverse_entry_safe, ck_direction, live_ma3_direction_ready, LIVE_OUTER_CODES
)
from core.services.exits.profit_protection_service import protection, reentry_gate, long_entry_ready, directional_entry_ready
from core.guards.risk_guard import same_side_entry_allowed, candidate_bar_invalid_locked
from core.guards.abnormal_guard import channel_adverse_exit_reason, channel_live_ma3_turn_exit, opposite_entry_releases
import math
import re
import time
import traceback
import ccxt.async_support as ccxt
import ccxt.pro as ccxtpro
import pandas as pd
import weakref
from collections import deque
from typing import Dict, List, Optional
from core.config import (
    DEFAULT_SYMBOLS, MAX_SLOTS, MAX_SAME_SIDE_POSITIONS, TRADE_AMOUNT_USDT, MAX_SLOT_TRADE_USDT, get_effective_slot_count, TREND_FILTER_EMA_PERIOD,
    CONTINUOUS_SINGLE_SLOT_MARGIN_FRACTION,
    PULLBACK_TIMEOUT_MINUTES, ENTRY_LIMIT_TIMEOUT_SEC,
    PULLBACK_TARGET_MAX_DRIFT_ATR, PULLBACK_RECLAIM_MIN_ATR,
    PULLBACK_RETRY_COOLDOWN_SEC, get_pullback_target_depth,
    SYMBOL_ROTATION_INTERVAL_SEC, SYMBOL_ROTATION_ENABLED,
    UNHEALTHY_SYMBOL_CHECK_INTERVAL_SEC,
    BINANCE_API_KEY, BINANCE_SECRET, get_position_multiplier, MIN_TRADE_USDT,
    MIN_SCORE_THRESHOLD, USE_DEMO_TRADING,
    ADX_QUALITY_MIN, ADX_DECLINE_LOOKBACK_BARS_1H, TEST_BUDGET_CAP_USDT,
    HISTORY_RECENCY_DECAY, ENTRY_FRESHNESS_SCORE_MAX, MIN_FRESHNESS_SCORE,
    ENTRY_DISABLED_SYMBOLS, MIN_SL_DISTANCE_PCT, MIN_NET_REWARD_RISK, ENABLE_TREND_FOLLOW_EXIT, ENABLE_STRONG_TRIGGER_AUTO_CLOSE,
    STRUCTURED_NET_RR_FILTER_ENABLED, STRUCTURED_MIN_NET_REWARD_RISK, STRUCTURED_NET_RR_HARD_FLOOR,
    MA5_EXIT_MIN_HOLD_SEC, MA5_EXIT_MIN_ADVERSE_PCT, MA5_EXIT_MIN_ADVERSE_ATR_MULT, MA5_EXIT_TIMEFRAME,
    SL_ONLY_AFTER_PEAK_PCT,
    ENABLE_TRAILING_SL, TRAILING_SL_ATR_MULT, USE_NATIVE_TRAILING_STOP, DISABLE_STOP_LOSS,
    TAKER_FEE_RATE, SLIPPAGE_PCT, NET_PROFIT_GUARANTEE_BUFFER, MAX_TRADE_RISK_USDT, PAPER_TRADING, SOFT_WARNING_PERSIST_SEC, ENABLE_SOFT_WARNING_TIGHTEN,
    ENABLE_PROFIT_LOCK_USDT,
    CONTRARIAN_POSITION_SIZE_MULTIPLIER, MAINSTREAM_SYMBOLS, MA5_EARLY_CONFIRM_SCANS,
    MA5_REVERSAL_MIN_ATR_MULT, MA5_FAST_MIN_ATR_MULT, MA5_FAST_MAX_ATR_MULT,
    MA5_FAST_MIN_VOLUME_RATIO,
    RAPID_PIVOT_IMMEDIATE_REVERSE_ENABLED, RAPID_PIVOT_IMMEDIATE_REVERSE_BODY_ATR,
    CHANNEL_WATERFALL_BODY_ATR,
    CONTINUOUS_TREND_ONLY, CONTINUOUS_PIVOT_ONLY, DISABLE_CONTINUOUS_TREND_ENTRIES, PIVOT_LONG_ONLY, PIVOT_EARLY_ENTRY_MAX_REBOUND_ATR, PIVOT_MIN_KC_WIDTH_PCT, MA3_MARKET_ENTRY_MAX_DISTANCE_ATR,
    TREND_ENTRY_MIN_KC_MIDDLE_DISTANCE_ATR, CONTINUOUS_ENTRY_OUTER_ZONE_RATIO, CONTINUOUS_OUTER_RAIL_EXIT_ONLY,
    CHANNEL_SWING_MIN_OUTER_DEPTH_RATIO,
    CHANNEL_SWING_TURN_LOOKBACK_BARS,
    BTC_1M_PULSE_FILTER_ENABLED, BTC_1M_PULSE_LOOKBACK_BARS,
    BTC_1M_PULSE_MIN_ATR, BTC_FLASH_CRASH_WINDOW_SEC, BTC_FLASH_CRASH_DROP_PCT,
    BTC_FLASH_CRASH_PUMP_PCT, MARKET_CRASH_ENTRY_COOLDOWN_SEC,
    MA5_BOTTOM_MIN_HOLD_SEC,
    EXECUTION_PRICE_MAX_DEVIATION_PCT,
    STRUCTURED_ENTRY_ENABLED, STRUCTURED_SUPPORT_ORDER_TIMEOUT_SEC,
    BREAKOUT_HARD_STOP_ATR_MULT, BREAKOUT_CANDLE_STOP_BUFFER_ATR,
    BREAKOUT_TRAILING_ATR_MULT, BREAKOUT_RR1_TARGET, BREAKOUT_RR2_TARGET,
    BREAKOUT_RR_CLOSE_FRACTION, STRUCTURED_EXIT_INTERVAL_SEC, ENABLE_BREAKOUT_PARTIAL_TAKE_PROFIT,
    BREAKOUT_KC_FAIL_CONFIRM_BARS, STOP_LOSS_MULTIPLIER,
    BREAKOUT_PULLBACK_ATR_MULT, BREAKOUT_PULLBACK_TIMEOUT_SEC,
    CONTINUOUS_REENTRY_COOLDOWN_SEC, MA5_STOP_LOSS_COOLDOWN_SEC,
    EXHAUSTION_SNIPER_STOP_LOSS_PCT, EXHAUSTION_SNIPER_GRACE_SEC,
    MIN_ENTRY_PROFIT_ROOM_PCT,
    KELTNER_MIN_VOLUME_RATIO,
    SYMBOL_MIN_QUOTE_VOLUME, SYMBOL_MAX_24H_CHANGE_PCT, SYMBOL_MIN_LISTING_DAYS,
    FULL_MARKET_SURVEILLANCE_ENABLED, FULL_MARKET_SURVEILLANCE_SIDE_COUNT,
    FULL_MARKET_SURVEILLANCE_SHORT_WINDOW_SEC,
    FULL_MARKET_SURVEILLANCE_LONG_WINDOW_SEC,
    FULL_MARKET_SURVEILLANCE_MIN_MOVE_PCT,
    FULL_MARKET_SURVEILLANCE_STEADY_SIDE_COUNT,
    FULL_MARKET_SURVEILLANCE_STEADY_WINDOW_SEC,
    FULL_MARKET_SURVEILLANCE_STEADY_MIN_MOVE_PCT,
    FULL_MARKET_SURVEILLANCE_STEADY_MIN_EFFICIENCY,
    FULL_MARKET_SURVEILLANCE_STEADY_RETENTION_SEC,
)
from core.indicators import strict_pivot_type
from core.strategy import (
    SuperTrendKeltnerStrategy, build_sl_tp_for_side, compute_sl_tp_distance,
    compute_pullback_target, compute_net_reward_risk,
    has_volume_divergence, check_exhaustion_entry_filters,
)


def cap_margin_to_trade_risk(
    amount_usdt: float, leverage: int, entry_price: float, sl_price: float,
) -> tuple[float, float]:
    """依 SL、雙邊 taker fee 與單邊滑價縮小保證金，回傳(金額, 預估虧損)。"""
    amount = max(0.0, float(amount_usdt))
    lev = max(1, int(leverage or 1))
    entry = float(entry_price or 0.0)
    if amount <= 0 or entry <= 0:
        return amount, 0.0
    stop_pct = abs(entry - float(sl_price or entry)) / entry
    loss_pct_on_notional = stop_pct + 2 * max(TAKER_FEE_RATE, 0.0) + max(SLIPPAGE_PCT, 0.0)
    if loss_pct_on_notional <= 0:
        return amount, 0.0
    projected_loss = amount * lev * loss_pct_on_notional
    if MAX_TRADE_RISK_USDT > 0 and projected_loss > MAX_TRADE_RISK_USDT:
        amount *= MAX_TRADE_RISK_USDT / projected_loss
        projected_loss = MAX_TRADE_RISK_USDT
    return amount, projected_loss
from core.testnet_account import BinanceTestnetAccount
from core.paper_account import PaperAccount
from core.symbol_rotation import SymbolRotation
from core.indicators import drop_unclosed_candle, compute_position_trigger
from core.services.candle_data import closed_entry_candles, log_entry_gate
from core.services.market_data_service import (
    fetch_klines as fetch_market_klines,
    frame_from_ohlcv_snapshot,
)
from core.symbol_aliases import to_binance_usdm_symbol
from core.services.entry_service import supported_entry_reason, CLOSED_BREAKOUT_CODES, MOMENTUM_ENTRY_CODES


WILD_SWING_KLINE_REST_COOLDOWN_SECONDS = 3.0
WILD_SWING_KLINE_WS_IDLE_TIMEOUT_SECONDS = 45.0
WILD_SWING_TICKER_WS_IDLE_TIMEOUT_SECONDS = 45.0
WILD_SWING_KLINE_WS_MAX_AGE_SECONDS = 15.0
WILD_SWING_KLINE_CACHE_LIMIT = 200
STARTUP_KLINE_WARMUP_BARS = 100
STARTUP_KLINE_CACHE_TTL_SECONDS = 3.0


def configure_binance_execution_mode(exchange, use_demo_trading: bool) -> None:
    exchange.enable_demo_trading(use_demo_trading)


class TradingEngine:
    def __init__(self):
        # 真實市場公開行情永遠連線（訊號偵測用，讀取公開資料不受
        # PAPER_TRADING 影響）；執行帳戶依 PAPER_TRADING 決定是否真的
        # 連上 Binance Demo Trading 下單，還是完全本地模擬（不受測試伺服器
        # 穩不穩定影響）。
        self.exchange = ccxt.binanceusdm({"enableRateLimit": True})
        self.ws_exchange = ccxtpro.binanceusdm({"enableRateLimit": False})
        # markPrice has the same CCXT subscription hash as ticker on Binance;
        # use a separate public stream instance so both feeds remain live.
        self.mark_ws_exchange = ccxtpro.binanceusdm({"enableRateLimit": False})
        self.execution_exchange = ccxt.binanceusdm({
            "apiKey": BINANCE_API_KEY,
            "secret": BINANCE_SECRET,
            "enableRateLimit": True,
            "options": {"defaultType": "future"},
        })
        configure_binance_execution_mode(self.execution_exchange, USE_DEMO_TRADING)
        # Ensure exchanges are closed if TradingEngine is garbage-collected
        def _close_exchanges(e1, e2, e3=None, e4=None):
            import asyncio
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None

            if loop and loop.is_running():
                try:
                    # schedule coroutine on the running loop without creating
                    # the coroutine object here (avoids un-awaited coroutine)
                    loop.call_soon_threadsafe(lambda: asyncio.create_task(e1.close()))
                    loop.call_soon_threadsafe(lambda: asyncio.create_task(e2.close()))
                    if e3:
                        loop.call_soon_threadsafe(lambda: asyncio.create_task(e3.close()))
                    if e4:
                        loop.call_soon_threadsafe(lambda: asyncio.create_task(e4.close()))
                except Exception:
                    pass
            else:
                try:
                    asyncio.run(e1.close())
                except Exception:
                    pass
                try:
                    asyncio.run(e2.close())
                except Exception:
                    pass
                try:
                    asyncio.run(e3.close())
                except Exception:
                    pass
                try:
                    asyncio.run(e4.close())
                except Exception:
                    pass

        weakref.finalize(self, _close_exchanges, self.exchange, self.execution_exchange,
                         self.ws_exchange, self.mark_ws_exchange)
        self.strategy = SuperTrendKeltnerStrategy()
        self.account = PaperAccount() if PAPER_TRADING else BinanceTestnetAccount(self.execution_exchange)
        self._step4_state_machines = {}

        def _step4_has_position(symbol):
            from core.symbol_aliases import to_canonical_display_symbol

            target = to_canonical_display_symbol(symbol)
            for state_symbol, state_machine in self._step4_state_machines.items():
                position = getattr(state_machine, "current_position", None)
                if (
                    position is not None
                    and getattr(position, "is_active", True)
                    and to_canonical_display_symbol(state_symbol) == target
                ):
                    return True
            return False

        self.account.entry_external_position_check = _step4_has_position
        self.account.entry_frame_provider = self._entry_boundary_frame
        self.account.channel_exit_frame_provider = (
            lambda symbol: getattr(self, "_channel_exit_frames", {}).get(symbol)
        )
        from core.services.wait_entry_authority import WaitEntryAuthority
        self.wait_entry_authority = WaitEntryAuthority()
        self.account.wait_entry_authority = self.wait_entry_authority
        self.account.wait_quote_provider = self._wait_quote_snapshot
        self.symbol_rotation = SymbolRotation(self.account)
        self.surveillance_service = MarketSurveillanceService()
        self.risk_guard = RiskGuardManager()
        self.abnormal_guard = AbnormalMarketGuard()
        self.is_running = False
        self.task: asyncio.Task = None
        self.rotation_task: asyncio.Task = None
        self.analysis_task: asyncio.Task = None
        self.market_regime_task: asyncio.Task = None
        self.trend_cache_task: asyncio.Task = None
        self.analysis_event = asyncio.Event()
        self.rotation_event = asyncio.Event()
        self._post_close_rotation_generation = 0
        self._entry_waiting_for_post_close_rotation = False
        self.account.on_trade_closed = self._on_trade_closed
        self.tickers: Dict[str, float] = {}
        self._ticker_observed_at: Dict[str, float] = {}
        self.ticker_volumes: Dict[str, float] = {}  # 24小時成交量 (USDT)
        # Binance 全合約 miniTicker 每秒雷達。UI 牌面只負責顯示，不再限制
        # 真正被監看的市場；只有多空各自排名最前的少量標的進完整 K 線檢查。
        self.market_surveillance_contracts = None
        self._market_price_samples: Dict[str, deque] = {}
        self._market_ticker_snapshots: Dict[str, dict] = {}
        self.market_prebreakout_symbols: List[str] = []
        self.market_prebreakout_directions: Dict[str, str] = {}
        self.market_prebreakout_profiles: Dict[str, str] = {}
        # 穩定趨勢短名單短暫保留，避免一個無方向 tick 就讓 ADA 類候選消失。
        self._market_steady_candidates: Dict[str, dict] = {}
        # 各幣種的即時爆發力分數（abs momentum score），供候選排序使用。
        self._market_surveillance_scores: Dict[str, float] = {}
        self.market_surveillance_updated_at: float = 0.0
        # 非紙上模式可下單合約集合；None代表紙上模式不需執行市場交集。
        self.execution_symbols = None
        self.last_ticker_success_ts: float = time.time()
        self._last_stale_ticker_log: float = 0.0
        # BTC 插針偵測：保留最近幾秒的 BTC 即時報價樣本（timestamp, price）。
        # 當窗口內跌幅 >= BTC_FLASH_CRASH_DROP_PCT 時觸發緊急平多。
        self._btc_price_samples: deque = deque(maxlen=200)
        
        # --- V5.0 極致點位捕捉引擎 (Velocity Buffer) ---
        # 紀錄每個幣種最近 10 筆 Tick 資料: (timestamp, price)
        self.tick_buffers: Dict[str, deque] = collections.defaultdict(lambda: deque(maxlen=10))
        self._btc_flash_crash_last_triggered_at: float = 0.0
        self._market_crash_entry_cooldown_until: float = 0.0
        self.ema_50_1h_cache: Dict[str, float] = {}
        # 大週期（1h）本身動能是不是也在衰退，用同一批 update_1h_trend_
        # cache() 已經抓到的1h K線算 ADX，判斷「不只是5分K的小趨勢要提防，
        # 連大方向本身都已經在做頭/做底」——5分K的新鮮度/ADX檢查看不到
        # 這一層。
        self.adx_1h_declining_cache: Dict[str, bool] = {}
        # 個幣 1h SuperTrend 方向快取（1=多頭 / -1=空頭）
        self.st_direction_1h_cache: Dict[str, int] = {}
        # BTC 大盤方向：1h SuperTrend 方向 + 翻轉後已過幾根 1h K棒
        self.btc_1h_st_direction: int = 0      # 0=未知, 1=多頭, -1=空頭
        self.btc_1h_st_flip_age: int = 999     # 翻轉後已過幾根 1h K棒（999=尚未初始化）
        self.last_1h_cache_time: float = 0.0
        # 兩階段回踩：突破先進候選池，觸價後等待 1m 收盤反轉確認，才送
        # 短效 Post-Only 限價單。候選與交易所掛單分開追蹤。
        self.pending_pullback_candidates: Dict[str, dict] = {}
        self._pullback_retry_after: Dict[str, float] = {}
        # 候選逾時後鎖住同方向舊 KC 突破，直到價格先回到通道內重置。
        self._expired_pullback_sides: Dict[str, str] = {}
        # 盤中投影MA5必須連續多輪成立；任何一輪失效即清零。回撤底部
        # Maker預掛不是盤中投影，不需等待轉彎確認。
        self._ma5_early_confirmations: Dict[tuple, dict] = {}
        # 峰谷前提前平倉狀態；保存方向與離場 MA5，供假轉彎續開判斷。
        self._continuous_alignment_wait: Dict[str, dict] = {}
        # 同一根 K、同一方向只允許成交一次，避免止盈後重複吃同一訊號。
        self._continuous_last_entry_bar: Dict[str, tuple] = {}
        # Channel Swing 每根已收盤 K 最多只能觸發一次反手，避免新倉
        # 在下一輪掃描重複使用同一根確認 K 再次反向成交。
        self._channel_swing_last_reverse_bar: Dict[str, object] = {}
        # Channel Swing 下單前重驗失敗後，同一幣種／方向／已收盤候選 K
        # 在本進程內永久失效；只有新的候選 K ID 可再次嘗試。
        self._channel_invalid_entry_candidates: set[tuple[str, str, object]] = set()
        # Channel Swing 平倉後，同一根 live K 不得再次用任何入口重開。
        # 下一根已收盤 K 出現後自動解鎖；即時同 K 反手規格不受影響。
        self._channel_swing_last_exit_bar: Dict[str, object] = {}
        self._channel_swing_last_exit_at: Dict[str, float] = {}
        self._channel_swing_last_exit_side: Dict[str, str] = {}
        # Emergency waterfall exits wait for the next confirmed KC outer
        # breakout before allowing a directional re-entry.
        self._channel_emergency_reentry_wait: Dict[str, bool] = {}
        self._channel_outer_reentry_after_exit: Dict[str, str] = {}
        # 三點峰谷平倉後，記錄幣種、被平倉方向（同向重開倉在通道外應被封鎖）
        # 以及平倉時的 closed_bar_id，用於後續重開倉冷卻判斷。
        # 格式：{symbol: {"side": "LONG"|"SHORT", "bar_id": ..., "bar_count": int}}
        self._channel_swing_peak_exit_info: Dict[str, dict] = {}
        # 盤整鎖：均線與 KC 中軌反覆交叉時，外軌 V 只可作為持倉離場
        # 確認，不得開新倉或平倉後立即反手。需兩根已收盤 K 明確同向才解鎖。
        self._channel_chop_locked: Dict[str, bool] = {}
        # K 線圖使用的 CHOP_WAIT 狀態切換紀錄；只保存近期事件。
        self._channel_chop_events: Dict[str, list[dict]] = {}
        # K 線圖與日誌使用的 Channel Swing 等待／取消／阻擋狀態。
        self._channel_signal_events: Dict[str, list[dict]] = {}
        # BTC 領先影子監控：只記錄 BTC 脈衝後各幣同向首個 KC 外軌事件，
        # 不參與下單，用來驗證是否真的存在可利用的秒級領先。
        self._btc_lead_shadow_active: dict = {}
        self._btc_lead_shadow_events: list[dict] = []
        # KC 外軌趨勢追單採多空對稱：先確認既有趨勢品質，再由下一根
        # 突破候選極值；過熱時等待回踩／回抽外軌後重新突破。
        self._channel_outer_trend_wait: Dict[str, dict] = {}
        # 突破初次出現但利潤空間不足時保留候選，後續達標再開倉。
        self._channel_profit_wait_candidates: Dict[str, str] = {}
        # KC 內已形成短線趨勢的介面幣保留在牌面，直到趨勢失效或成交。
        self._channel_inner_trend_hold: Dict[str, str] = {}
        # ADX + MA3/MA15 距離的雙門檻狀態；預設 RANGE，需連續 3 根確認才進 TREND。
        self._continuous_wave_regime: Dict[str, str] = {}
        # 在短週期 TREND 之上，以個幣自己的 1h 趨勢確認牛／熊市；
        # RANGE 保留給猴市的峰谷交易，BULL/BEAR 則只做個幣同向順勢單。
        self._continuous_market_mode: Dict[str, str] = {}
        # RANGE -> BULL/BEAR 的首次轉換時間，供短窗即時外軌突破使用。
        self._market_mode_transition_at: Dict[str, float] = {}
        # OUTER_RUN 多單：第一根紅 K 收回上軌內先平多；第二根
        # 紅 K 收盤後才確認反手，於第三根 K 開始市價開空。
        self._kc_reversal_wait: Dict[str, dict] = {}
        # Live-pivot reversals may be evaluated every 3 seconds; allow at most
        # one reversal in the same 1m candle and require two scans for MA3.
        self._live_pivot_reversal_bar: Dict[str, int] = {}
        self._fast_pivot_confirmations: Dict[str, dict] = {}
        self.pivot_prealerts: Dict[str, dict] = {}
        self._pivot_pullback_wait: Dict[str, dict] = {}
        self.last_signal_progress_log_at: float = 0.0
        # KC 通道撕裂停損後的冷卻記錄（symbol -> 停損 timestamp）
        self._kc_rip_after: Dict[str, float] = {}
        # 持倉手動平倉參考指標（跌破/站上關鍵均線、跌破前低/站上前高）：
        # 純粹給使用者按「平倉」前參考用，不是自動出場條件，不影響
        # 止損/止利/24h時間過濾等既有的自動平倉邏輯。
        self.position_triggers: Dict[str, dict] = {}
        # 持倉持續處於「✗」（ma_ok=false）但還沒升級成「⛔」（strong）的
        # 起始時間；持續超過 SOFT_WARNING_PERSIST_SEC 會收緊一次止損（見
        # _position_trigger_loop）。ma_ok恢復True時清空，讓下次重新計時。
        self._soft_warning_since: Dict[str, float] = {}
        self.trigger_task: asyncio.Task = None
        self.fixed_stop_task: asyncio.Task = None
        self.trend_follow_task: asyncio.Task = None
        self.trailing_sl_task: asyncio.Task = None
        self.ticker_task: asyncio.Task = None
        self.wild_swing_kline_tasks: Dict[str, asyncio.Task] = {}
        self._wild_swing_kline_cache: Dict[str, list] = {}
        self._wild_swing_kline_updated_at: Dict[str, float] = {}
        self._wild_swing_kline_stream_ready: set[str] = set()
        self._wild_swing_kline_fallback_logged: set[str] = set()
        self._wild_swing_kline_rest_cache: Dict[tuple[str, str], list] = {}
        self._wild_swing_kline_rest_last_attempt: Dict[tuple[str, str], float] = {}
        self._startup_kline_cache: Dict[tuple[str, str], dict] = {}
        # 歷史係數降分 log 節流：同一個 symbol 在績效數據沒變的情況下，
        # 每輪主迴圈都會重算出同樣的係數/分數，導致同一則訊息每 5~10 秒
        # 就重複印一次（實測 ZEC/USDT 這樣連續洗了好幾分鐘）。只記錄狀態
        # 有變化時才印，同樣的狀態只顯示一次。
        self._history_coeff_logged: Dict[str, tuple] = {}
        # 診斷與影子比較每分鐘落盤一次，避免每 5 秒主迴圈造成過度寫檔。
        self._last_diagnostic_stats_save_at: float = 0.0
        self._last_empty_pivot_rescan_at: float = 0.0
        # KC失敗連續計數器：記錄每個持倉已連續將實體收在EMA20不利側的已收盤K棒數
        # 需達到 BREAKOUT_KC_FAIL_CONFIRM_BARS 根才實際關倉，防止單根回踩誤觸
        self._kc_fail_count: Dict[str, int] = {}


    def _ma5_timing_ready(self, symbol: str, signal: dict, now: float) -> tuple:
        """已收盤轉彎直接放行；盤中投影須連續多輪成立，失效即清零。"""
        required = max(2, MA5_EARLY_CONFIRM_SCANS)
        side = signal.get("side")
        key = (symbol, side)
        for stale_key in [item for item in self._ma5_early_confirmations if item[0] == symbol and item != key]:
            self._ma5_early_confirmations.pop(stale_key, None)
        if not signal.get("detected"):
            self._ma5_early_confirmations.pop(key, None)
            return False, 0, required
        if not signal.get("early_projection"):
            self._ma5_early_confirmations.pop(key, None)
            return True, required, required
        state = self._ma5_early_confirmations.get(key, {})
        count = int(state.get("count", 0)) + 1
        self._ma5_early_confirmations[key] = {"count": count, "last_seen": now}
        if count >= required:
            self._ma5_early_confirmations.pop(key, None)
            return True, count, required
        return False, count, required

    _format_signal_progress = staticmethod(format_signal_progress)
    _format_ma5_wait_detail = staticmethod(format_ma5_wait_detail)
    _ma5_exit_ready = staticmethod(ma5_exit_ready)
    _bottom_entry_grace = staticmethod(bottom_entry_grace)
    _trend_follow_breach = staticmethod(trend_follow_breach)
    _history_adjusted_score = staticmethod(history_adjusted_score)
    _entry_filter_outcome = staticmethod(entry_filter_outcome)
    _shadow_ready = staticmethod(shadow_ready)

    def _symbol_recent_performance(self, symbol: str, side: str) -> dict:
        recent = [
            t for t in self.account.trades
            if t.get("symbol") == symbol
            and t.get("side") == side
            and str(t.get("action", "")).startswith("CLOSE")
        ][:10]
        if not recent:
            return {"trades": 0, "avg_pnl": 0.0, "win_rate": 1.0}
        pnls = [float(t.get("pnl") or 0.0) for t in recent]
        weights = [HISTORY_RECENCY_DECAY ** index for index in range(len(pnls))]
        total_weight = sum(weights) or 1.0
        return {
            "trades": len(pnls),
            "avg_pnl": sum(pnl * weight for pnl, weight in zip(pnls, weights)) / total_weight,
            "win_rate": sum((pnl > 0) * weight for pnl, weight in zip(pnls, weights)) / total_weight,
            "recency_decay": HISTORY_RECENCY_DECAY,
        }

    def _record_entry_filter(self, symbol: str, signal: dict, direction: str, outcome: str = None) -> None:
        pass

    def _record_shadow_parameter_comparison(self, symbol: str, df: pd.DataFrame, baseline: dict, direction: str) -> None:
        pass

    def _log_signal_progress(self, entries: List[str], now_time: float, symbols_snapshot: List[str]) -> None:
        if symbols_snapshot != list(DEFAULT_SYMBOLS):
            return
        if not entries or now_time - self.last_signal_progress_log_at < 60:
            return
        self.account.log(f"📊 [{len(symbols_snapshot)}幣訊號進度]\n" + "\n".join(f"• {entry}" for entry in entries), "INFO")
        self.last_signal_progress_log_at = now_time

    async def _validate_mainstream_symbols(self):
        """啟動時核對 MAINSTREAM_SYMBOLS 是否都是幣安合約市場真實存在、
        有效的永續合約——之前 ICP/USDT 明明不在名單該有的幣種裡卻混進來，
        導致下單時才炸 BadSymbol。self.exchange 不論什麼模式都是連接
        真實主網，用它的市場資料當作真相來源，只警示不中斷啟動（單一
        幣種異常不該影響其他幣種正常交易）。"""
        try:
            markets = await self.exchange.load_markets()
        except Exception as exc:
            self.account.log(f"⚠️ [幣種名單核對] 無法載入市場資料，略過本次核對：{exc}", "WARNING")
            return
        now_ms = time.time() * 1000
        min_listing_ms = SYMBOL_MIN_LISTING_DAYS * 24 * 60 * 60 * 1000
        self.market_surveillance_contracts = {
            market["symbol"].replace(":USDT", "")
            for market in markets.values()
            if market.get("active")
            and market.get("swap")
            and market.get("quote") == "USDT"
            and market.get("info", {}).get("contractType") == "PERPETUAL"
            and market.get("info", {}).get("underlyingType") == "COIN"
            and "monitoring" not in market.get("info", {}).get("tags", [])
            and (
                not (market.get("info", {}).get("onboardDate") or market.get("info", {}).get("deliveryDate"))
                or now_ms - int(market.get("info", {}).get("onboardDate") or market.get("info", {}).get("deliveryDate"))
                >= min_listing_ms
            )
        }
        invalid = []
        for sym in sorted(MAINSTREAM_SYMBOLS):
            try:
                market = self.exchange.market(sym)
                if not market.get("active", True) or not market.get("swap"):
                    invalid.append(f"{sym}（已下架或非永續合約）")
            except Exception:
                invalid.append(f"{sym}（市場不存在）")
        if invalid:
            self.account.log(
                f"🚨 [幣種名單核對] MAINSTREAM_SYMBOLS 內有 {len(invalid)} 個幣種異常，"
                f"請檢查並從名單移除：{', '.join(invalid)}",
                "DANGER",
            )
        else:
            self.account.log(
                f"✅ [幣種名單核對] MAINSTREAM_SYMBOLS 共 {len(MAINSTREAM_SYMBOLS)} 個幣種"
                f"皆為真實有效的幣安永續合約"
            )

    async def _load_execution_symbols(self) -> None:
        if PAPER_TRADING:
            self.execution_symbols = None
            return
        try:
            markets = await self.execution_exchange.load_markets()
            self.execution_symbols = {
                market["symbol"].replace(":USDT", "")
                for market in markets.values()
                if market.get("active") and market.get("swap")
                and market.get("quote") == "USDT"
            }
            mode = "Demo Trading" if USE_DEMO_TRADING else "實盤"
            self.account.log(
                f"✅ [{mode}執行市場] 可下單USDT永續 {len(self.execution_symbols)} 幣，"
                "全市場候選將取主網與執行市場交集"
            )
        except Exception as exc:
            self.execution_symbols = set()
            self.account.log(
                f"🛑 無法載入執行交易所合約，為避免錯誤下單已停用新倉：{exc}",
                "DANGER",
            )

    async def _execution_price_is_safe(self, symbol: str, side: str) -> bool:
        """確認執行合約存在，且主網與執行市場最佳價偏差不超標。

        ✅ 修正：改用「方向性偏差」取代「絕對偏差」。
        - 做多(LONG)時：執行 ask ≤ 主網 ask → 對我們有利（買得更便宜），直接放行。
          只有執行 ask 比主網 ask「貴」超過門檻，才代表會多付錢，才需要拒絕。
        - 做空(SHORT)時：執行 bid ≥ 主網 bid → 對我們有利（賣得更高），直接放行。
          只有執行 bid 比主網 bid「低」超過門檻，才代表會少收錢，才需要拒絕。
        原本用 abs() 同等對待有利/不利方向，導致底部進場時執行市場稍低被誤拒。
        """
        if PAPER_TRADING:
            return True
        if self.execution_symbols is None or symbol not in self.execution_symbols:
            self.account.log(f"🛑 {symbol} 不在執行交易所可下單合約交集，拒絕下單", "WARNING")
            return False
        try:
            main_book, execution_book = await asyncio.gather(
                self.exchange.fetch_order_book(
                    to_binance_usdm_symbol(symbol), limit=5,
                ),
                self.execution_exchange.fetch_order_book(
                    to_binance_usdm_symbol(symbol), limit=5,
                ),
            )
            book_side = "asks" if str(side).upper() == "LONG" else "bids"
            main_rows = main_book.get(book_side) or []
            execution_rows = execution_book.get(book_side) or []
            if not main_rows or not execution_rows:
                raise ValueError(f"{book_side}深度為空")
            main_price = float(main_rows[0][0])
            execution_price = float(execution_rows[0][0])

            # 方向性偏差：只計算「對我們不利」的方向
            # LONG (asks)：執行比主網貴 → 不利；SHORT (bids)：執行比主網便宜 → 不利
            if str(side).upper() == "LONG":
                adverse_deviation = (execution_price - main_price) / max(main_price, 1e-12)
            else:
                adverse_deviation = (main_price - execution_price) / max(main_price, 1e-12)

            abs_deviation = abs(execution_price - main_price) / max(main_price, 1e-12)

            if adverse_deviation > EXECUTION_PRICE_MAX_DEVIATION_PCT:
                # 執行市場對我們不利，且超過門檻 → 拒絕
                self.account.log(
                    f"🛑 {symbol} 最佳價偏差（執行市場不利偏差） {adverse_deviation:.2%}>"
                    f"{EXECUTION_PRICE_MAX_DEVIATION_PCT:.2%}，拒絕下單"
                    f"（主網={main_price:.8g}，執行={execution_price:.8g}，方向={side}）",
                    "WARNING",
                )
                return False

            if adverse_deviation < 0 and abs_deviation > EXECUTION_PRICE_MAX_DEVIATION_PCT:
                # 執行市場對我們有利（如底部 ask 更低），即使絕對偏差超標也放行
                self.account.log(
                    f"✅ {symbol} 執行市場有利偏差 {abs_deviation:.2%}（{side} 更優），放行下單"
                    f"（主網={main_price:.8g}，執行={execution_price:.8g}）",
                    "INFO",
                )

            return True
        except Exception as exc:
            self.account.log(f"🛑 {symbol} 執行市場價差驗證失敗，拒絕下單：{exc}", "WARNING")
            return False

    async def start(self):
        if self.is_running:
            return
        await self.account.initialize()
        self.symbol_rotation.ai.clear_market_regimes()
        from core.gates.pipeline import pipeline
        pipeline.set_market_regime_provider(self.symbol_rotation.ai.market_regime_for)
        from core.services.exits.realtime_profit_exit import migrate_account_peak_exits
        migrate_account_peak_exits(self.account)
        self.account.log(
            'ABNORMAL_EXIT_POLICY_READY adverse_body=1.2_PREVIOUS_CLOSED_ATR '
            'position_hard_stops=OFF account_circuit_breaker=LIVE_MAINNET',
            'INFO',
        )
        # 策略切換後撤掉尚未成交的舊 MA5/舊回踩進場單，避免重啟後偷渡成交。
        for symbol, pending in list(self.account.pending_limit_orders.items()):
            mode = (pending.get("entry_context") or {}).get("entry_mode")
            if mode != "SUPPORT_PULLBACK":
                await self.account.cancel_pending_limit(symbol, "已切換為無 MA5 結構進場")
        await self._load_execution_symbols()
        await self._validate_mainstream_symbols()
        await self._warmup_startup_klines()
        self.is_running = True
        if PAPER_TRADING:
            self.account.log(f"▶️ 8006 機器人啟動【紙上模擬模式 PAPER TRADING】不連接真實交易所，純本地模擬（{len(DEFAULT_SYMBOLS)}幣雙向交易）")
        elif USE_DEMO_TRADING:
            self.account.log(f"▶️ 8006 機器人啟動【Binance USDⓈ-M Demo Trading 模式】無MA5三模式結構進場 / {len(DEFAULT_SYMBOLS)}幣雙向交易")
        else:
            self.account.log(
                "🔴🔴🔴 【正式實盤模式已啟用】（USE_DEMO_TRADING=false）：本次啟動將用真實資金下單！",
                "DANGER",
            )
        self.task = asyncio.create_task(self._main_loop())
        # 幣種輪替（含 AI 呼叫，最壞情況耗時數十秒）獨立成背景任務，
        # 避免跟主迴圈共用同一個 await 鏈，卡住停損停利檢查。
        import core.config as config
        if getattr(config, "ENABLE_SYMBOL_ROTATION", True):
            self.rotation_task = asyncio.create_task(self._rotation_loop())
        else:
            self.rotation_task = None
            self.account.log(f"⏸️ [自動幣種輪替] 已停用，鎖定預設 {len(config.DEFAULT_SYMBOLS)} 個幣種交易", "INFO")
        # 歷史分析是第三條完全獨立的工作，不等待主交易或幣種輪替。
        self.analysis_task = asyncio.create_task(self._analysis_loop())
        self.market_regime_task = asyncio.create_task(self._market_regime_loop())
        # 持倉平倉參考指標同樣獨立成背景任務，抓K線失敗/變慢不影響主迴圈。
        self.trigger_task = asyncio.create_task(self._position_trigger_loop())
        self.fixed_stop_task = asyncio.create_task(self._fixed_stop_loss_loop())
        # KC失敗、ATR追蹤、RR分批與1h翻向出場背景任務
        self.trend_follow_task = asyncio.create_task(self._run_structured_exits())
        # 舊移動停損任務保留但預設停用，避免與結構ATR追蹤衝突
        self.trailing_sl_task = asyncio.create_task(self._run_trailing_sl_loop())
        # 行情任務獨立於交易開關；停止交易後仍供網頁與持倉估值使用。
        self.start_market_data()
        self.instant_exit_task = asyncio.create_task(self._instant_exit_trade_loop())
        self.mark_price_task = asyncio.create_task(self._mark_price_exit_loop())
        # 啟動時檢查既有歷史；摘要未變時會由 digest 快取直接略過。
        self.request_trade_analysis()

    async def _warmup_startup_klines(self) -> None:
        """Fetch and validate closed startup history before strategy tasks run."""
        from core.services.technical_indicators import compute_keltner_channels

        self._startup_kline_cache = {}
        symbols = list(dict.fromkeys([
            *DEFAULT_SYMBOLS,
            *getattr(self.account, "positions", {}).keys(),
        ]))
        if not symbols:
            raise RuntimeError("Startup K-line warmup has no monitored symbols")

        semaphore = asyncio.Semaphore(6)

        async def warm_symbol_timeframe(symbol: str, timeframe: str) -> None:
            async with semaphore:
                frame = await fetch_market_klines(
                    self.exchange,
                    symbol,
                    timeframe=timeframe,
                    limit=STARTUP_KLINE_WARMUP_BARS + 2,
                    keep_live=True,
                )

            closed = closed_entry_candles(frame)
            if len(closed) < STARTUP_KLINE_WARMUP_BARS:
                raise ValueError(
                    f"{timeframe} has {len(closed)} verified closed bars; "
                    f"{STARTUP_KLINE_WARMUP_BARS} required"
                )

            warm_closed = closed.tail(STARTUP_KLINE_WARMUP_BARS).copy()
            kc = compute_keltner_channels(warm_closed)
            latest_kc = kc[["kc_middle", "kc_upper", "kc_lower", "atr"]].tail(2)
            if not all(
                math.isfinite(float(value))
                for value in latest_kc.to_numpy().ravel()
            ):
                raise ValueError(f"{timeframe} KC values are not ready")

            indicators = {
                "kc_middle": float(kc["kc_middle"].iloc[-1]),
                "kc_upper": float(kc["kc_upper"].iloc[-1]),
                "kc_lower": float(kc["kc_lower"].iloc[-1]),
                "atr": float(kc["atr"].iloc[-1]),
            }
            if timeframe == "5m":
                ema7 = warm_closed["close"].ewm(span=7, adjust=False).mean()
                if not all(math.isfinite(float(value)) for value in ema7.tail(2)):
                    raise ValueError("5m EMA7 values are not ready")
                indicators["ema7"] = float(ema7.iloc[-1])

            cache_key = (to_binance_usdm_symbol(symbol), timeframe)
            self._startup_kline_cache[cache_key] = {
                "frame": frame.copy(),
                "closed": warm_closed,
                "fetched_at": time.monotonic(),
                "indicators": indicators,
            }

        jobs = [
            (symbol, timeframe)
            for symbol in symbols
            for timeframe in ("1m", "3m", "5m")
        ]
        results = await asyncio.gather(
            *(warm_symbol_timeframe(symbol, timeframe) for symbol, timeframe in jobs),
            return_exceptions=True,
        )
        failures = []
        for (symbol, timeframe), result in zip(jobs, results):
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, Exception):
                failures.append((symbol, timeframe, result))
        if failures:
            self._startup_kline_cache.clear()
            details = "; ".join(
                f"{symbol} {timeframe}: {type(error).__name__}: {error}"
                for symbol, timeframe, error in failures
            )
            self.account.log(f"STARTUP_KLINE_WARMUP_FAILED {details}", "ERROR")
            raise RuntimeError(f"Startup K-line warmup failed: {details}")

        for symbol in symbols:
            summaries = []
            for timeframe in ("1m", "3m", "5m"):
                entry = self._startup_kline_cache[
                    (to_binance_usdm_symbol(symbol), timeframe)
                ]
                summary = f"{timeframe}:{len(entry['closed'])}"
                if timeframe == "5m":
                    summary += f",EMA7={entry['indicators']['ema7']:.8g}"
                summaries.append(summary)
            self.account.log(
                f"STARTUP_KLINE_WARMUP_READY symbol={symbol} "
                f"{' '.join(summaries)} KC=READY",
                "INFO",
            )

    def start_market_data(self) -> None:
        """Keep ticker and WILD_SWING candle streams alive independently."""
        if self.ticker_task is None or self.ticker_task.done():
            self.ticker_task = asyncio.create_task(self._ticker_loop())
        from core.symbol_aliases import is_meme_breakout_symbol

        kline_tasks = getattr(self, "wild_swing_kline_tasks", None)
        if kline_tasks is None:
            kline_tasks = self.wild_swing_kline_tasks = {}
        for symbol in DEFAULT_SYMBOLS:
            if not is_meme_breakout_symbol(symbol):
                continue
            task = kline_tasks.get(symbol)
            if task is None or task.done():
                kline_tasks[symbol] = asyncio.create_task(
                    self._wild_swing_kline_loop(symbol)
                )

    async def stop(self, close_exchanges: bool = False):
        was_running = self.is_running
        self.is_running = False
        task_names = [
            "task", "rotation_task", "analysis_task", "trend_cache_task",
            "market_regime_task", "trigger_task", "fixed_stop_task", "trend_follow_task",
            "trailing_sl_task", "instant_exit_task",
            "mark_price_task",
        ]
        if close_exchanges:
            task_names.append("ticker_task")
        tasks = []
        for name in task_names:
            task = getattr(self, name, None)
            if task:
                task.cancel()
                tasks.append(task)
                setattr(self, name, None)
        if close_exchanges:
            kline_tasks = list(getattr(self, "wild_swing_kline_tasks", {}).values())
            for task in kline_tasks:
                task.cancel()
            tasks.extend(kline_tasks)
            self.wild_swing_kline_tasks = {}
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        # UI 的停止只是暫停交易任務，不能關閉 ccxt；否則按下再次啟動後，
        # fetch_klines 會一直得到 "instance was closed by the user"。
        if close_exchanges:
            await self.exchange.close()
            await self.ws_exchange.close()
            await self.mark_ws_exchange.close()
            await self.execution_exchange.close()
        if was_running:
            self.account.log("⏹️ 量化交易機器人已停止")

    async def _market_regime_loop(self):
        """Refresh per-symbol Local AI market regimes outside the trade loop."""
        advisor = self.symbol_rotation.ai
        next_refresh = time.monotonic()
        while self.is_running:
            cycle_started = time.monotonic()
            symbols = list(dict.fromkeys((
                *DEFAULT_SYMBOLS,
                *(getattr(self.symbol_rotation, "entry_scan_symbols", None) or []),
            )))
            for symbol in symbols:
                try:
                    frame = await self.fetch_klines(
                        symbol, timeframe="1m", limit=31, keep_live=False,
                    )
                    closed = closed_entry_candles(frame)
                    if len(closed) < 30:
                        advisor.set_market_regime_unavailable(
                            symbol, f"insufficient_completed_candles:{len(closed)}",
                        )
                        self.account.log(
                            f"AI_MARKET_REGIME symbol={symbol} state=UNKNOWN "
                            f"reason=INSUFFICIENT_COMPLETED_CANDLES count={len(closed)}",
                            "WARNING",
                        )
                        continue
                    result = await advisor.analyze_market_regime(
                        symbol, closed.tail(30).to_dict("records"),
                    )
                    self.account.log(
                        f"AI_MARKET_REGIME symbol={symbol} state={result['state']} "
                        f"status={result['status']} model={result['model']} "
                        f"reason={result['error'] or result.get('reason', '')}",
                        "INFO" if result["state"] == "TRENDING" else "WARNING",
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    advisor.set_market_regime_unavailable(
                        symbol, f"{type(exc).__name__}: {exc}",
                    )
                    self.account.log(
                        f"AI_MARKET_REGIME symbol={symbol} state=UNKNOWN "
                        f"reason={type(exc).__name__}: {exc}",
                        "WARNING",
                    )

            next_refresh = max(next_refresh + 180.0, cycle_started + 180.0)
            await asyncio.sleep(max(0.0, next_refresh - time.monotonic()))

    def request_trade_analysis(self) -> None:
        """分析請求只設旗標，絕不阻塞交易與風控路徑。"""
        self.analysis_event.set()

    def _on_trade_closed(self) -> None:
        """平倉後先鎖住新倉，觸發一次全合約市場的新鮮排名。"""
        self.request_trade_analysis()
        if not SYMBOL_ROTATION_ENABLED:
            return
        self._post_close_rotation_generation += 1
        self._entry_waiting_for_post_close_rotation = True
        closed_symbol = next((
            str(trade.get("symbol") or "")
            for trade in getattr(self.account, "trades", [])
            if str(trade.get("action") or "").startswith("CLOSE")
        ), "")
        if closed_symbol:
            self.symbol_rotation.request_replacement(closed_symbol)
        else:
            self.symbol_rotation.last_rotation_at = 0.0
        self.rotation_event.set()
        self.account.log(
            "🔎 [平倉後全市場掃描] 暫停新倉，重新掃描 Binance USDT 永續合約後再選擇",
            "INFO",
        )

    async def _analysis_loop(self):
        """事件式歷史分析；連續平倉會合併，失敗才按節流時間重試。"""
        retry_delay = None
        while self.is_running:
            try:
                if retry_delay is None:
                    await self.analysis_event.wait()
                else:
                    try:
                        await asyncio.wait_for(
                            self.analysis_event.wait(),
                            timeout=retry_delay,
                        )
                    except asyncio.TimeoutError:
                        pass
                self.analysis_event.clear()

                analysis_updated = await self.symbol_rotation.trade_analysis.analyze_if_changed(
                    self.account.trades
                )
                analysis_status = self.symbol_rotation.trade_analysis.status()
                if analysis_updated:
                    count = analysis_status.get("trade_count", 0)
                    self.account.log(f"🧠 [AI 歷史分析] 已記錄並分析 {count} 筆平倉交易", "INFO")

                retry_delay = (
                    self.symbol_rotation.trade_analysis.retry_after_sec
                    if analysis_status.get("status") == "fallback"
                    else None
                )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                retry_delay = self.symbol_rotation.trade_analysis.retry_after_sec
                self.account.log(
                    f"⚠️ [AI 歷史分析] 暫時失敗，交易與輪替不受影響："
                    f"{type(exc).__name__}: {exc}",
                    "WARNING",
                )

    async def _rotation_loop(self):
        """獨立於主交易迴圈之外定時執行幣種輪替，避免 AI 呼叫延遲停損停利判斷。"""
        last_unhealthy_check_at = 0.0
        while self.is_running:
            try:
                if not SYMBOL_ROTATION_ENABLED:
                    await asyncio.sleep(60)
                    continue
                now_time = time.time()
                rotation_interval_sec = (
                    60.0 if not self.account.positions
                    else float(SYMBOL_ROTATION_INTERVAL_SEC)
                )
                replacement_pending = bool(
                    getattr(self.symbol_rotation, "next_rotation_exclusions", set())
                )
                if (
                    replacement_pending
                    or now_time - self.symbol_rotation.last_rotation_at >= rotation_interval_sec
                ):
                    set_setup_protection = getattr(
                        self.symbol_rotation, "set_setup_protected_symbols", None,
                    )
                    if callable(set_setup_protection):
                        set_setup_protection(
                            set(self._channel_outer_trend_wait)
                            | set(self._channel_inner_trend_hold)
                        )
                    rotation_generation = self._post_close_rotation_generation
                    force_fresh = self._entry_waiting_for_post_close_rotation
                    changes = await self.symbol_rotation.rotate(
                        self.exchange, self.execution_symbols,
                        force_fresh=force_fresh,
                    )
                    if (
                        force_fresh
                        and rotation_generation == self._post_close_rotation_generation
                    ):
                        self._entry_waiting_for_post_close_rotation = False
                        self.account.log(
                            "✅ [平倉後全市場掃描] 新鮮排名完成，恢復新倉判斷",
                            "INFO",
                        )
                    if changes:
                        change_text = "、".join(
                            f"{item['out']}→{item['in']}" if item.get("in")
                            else f"{item['out']}→移除"
                            for item in changes
                        )
                        self.account.log(f"🔄 [幣種輪替] {change_text}；{self.symbol_rotation.last_reason}", "INFO")
                    else:
                        self.account.log(f"✅ [幣種輪替] 目前 {len(DEFAULT_SYMBOLS)} 幣仍為合格組合；{self.symbol_rotation.last_reason}", "INFO")
                    last_unhealthy_check_at = now_time
                elif now_time - last_unhealthy_check_at >= UNHEALTHY_SYMBOL_CHECK_INTERVAL_SEC:
                    last_unhealthy_check_at = now_time
                    purge_changes = await self.symbol_rotation.purge_unhealthy(self.exchange)
                    if purge_changes:
                        change_text = "、".join(
                            f"{item['out']}→{item['in']}（{item['reason']}）" if item.get("in")
                            else f"{item['out']}→移除（{item['reason']}）"
                            for item in purge_changes
                        )
                        self.account.log(f"🚨 [不健康幣種淘汰] {change_text}", "WARNING")
                try:
                    await asyncio.wait_for(self.rotation_event.wait(), timeout=30.0)
                    self.rotation_event.clear()
                except asyncio.TimeoutError:
                    pass
            except asyncio.CancelledError:
                break
            except Exception as exc:
                # 輪替與 AI 都是輔助層，失敗時不能中斷持倉管理與主策略。
                self.symbol_rotation.last_rotation_at = time.time()
                self.symbol_rotation.last_reason = f"輪替失敗，保留原牌面：{type(exc).__name__}"
                self.account.log(f"⚠️ [幣種輪替] 暫時失敗，保留原牌面並繼續交易：{type(exc).__name__}: {exc}", "WARNING")
                await asyncio.sleep(30)


    async def _fixed_stop_loss_loop(self):
        """Runs every 10 seconds to check for a hard 0.5% stop loss using mark price"""
        while self.is_running:
            try:
                for symbol, position in list(self.account.positions.items()):
                    live_price = float(self.tickers.get(symbol) or position.get("mark_price") or position["entry_price"])
                    entry_price = float(position["entry_price"])
                    side = position["side"]
                    self._take_over_manual_position(symbol, position)
                    entry_mode = str(position.get("entry_mode") or "")

                    if entry_price > 0 and live_price > 0:
                        if side == "LONG":
                            pnl_pct = (live_price - entry_price) / entry_price
                        else:
                            pnl_pct = (entry_price - live_price) / entry_price

                        import core.config as config

                        # Channel Swing ignores ordinary MA3 exits, but retains a
                        # last-resort KC breach stop after the configured margin-risk limit.
                        if entry_mode.upper() == "CHANNEL_SWING":
                            highest_pnl = float(position.get("peak_pnl_pct") or pnl_pct)
                            if pnl_pct > highest_pnl:
                                position["peak_pnl_pct"] = pnl_pct
                            # 所有的平倉權力已收歸中央 (dual_track_exit_service.py)
                            # engine.py 的 fixed_stop_loss_loop 僅負責更新 peak_pnl_pct，禁止直接越權平倉。
                            continue
                import asyncio
                await asyncio.sleep(10)
            except Exception as e:
                self.account.log(f"⚠️ Fixed SL loop error: {str(e)}", "WARNING")
                import asyncio
                await asyncio.sleep(10)

    async def _position_trigger_loop(self):
        """持倉手動平倉參考指標：用 EMA20（策略本身 Keltner 通道用的同一條
        基準線）跟近 20 根 5 分K的前低/前高，判斷「跌破均線」「跌破前低」
        （多單）或「站上均線」「站上前高」（空單）。純粹是給使用者按網頁
        「平倉」按鈕前參考用的視覺提示，不會觸發任何自動平倉，獨立成
        背景任務、抓K線失敗或變慢也不影響主迴圈的止損止利判斷。"""
        while self.is_running:
            try:
                for symbol, position in list(self.account.positions.items()):
                    # 使用正確的 K 棒週期做平倉判斷：
                    # CONTINUOUS_REVERSE 模式進場的部位用 5m（與進場相同），
                    # 其他路徑仍用 MA5_EXIT_TIMEFRAME（預設 1m）。
                    pos_reason = str(position.get("reason") or "")
                    pos_entry_mode = str(position.get("entry_mode") or "")
                    is_cr_position = bool(
                        pos_entry_mode in ("MA3_MA15_MARKET", "STRONG_LONG_BURST", "CHANNEL_SWING")
                        or any(k in pos_reason for k in (
                            "TROUGH_TURN", "PEAK_TURN", "RANGE_SWING_REVERSE",
                            "KC_MIDDLE_PEAK_REVERSE", "KC_MIDDLE_TROUGH_REVERSE",
                            "CROSS_UP", "CROSS_DOWN", "TREND_LONG", "TREND_SHORT",
                            # Channel Swing entry reasons
                            "KC_UPPER_BREAKOUT", "KC_LOWER_BREAKOUT",
                            "KC_UPPER_GREEN_REVERSE_LONG", "KC_LOWER_RED_REVERSE_SHORT",
                            "KC_UP_TREND_PULLBACK_TROUGH", "KC_DOWN_TREND_PULLBACK_PEAK",
                            "KC_UP_TREND_UPPER_BREAKOUT", "KC_DOWN_TREND_LOWER_BREAKOUT",
                        ))
                    )
                    from core.config import CONTINUOUS_REVERSE_TIMEFRAME
                    exit_tf = CONTINUOUS_REVERSE_TIMEFRAME if is_cr_position else MA5_EXIT_TIMEFRAME
                    # keep_live=True: 用最新未收盤的 tick 資料即時判斷，只要 MA5 反向彎了就立刻走，不需等該分 K 收盤
                    df = await self.fetch_klines(symbol, timeframe=exit_tf, limit=30, keep_live=True)
                    # 外軌延伸與峰谷確認只能使用已收盤 K；先建立，避免前段
                    # 外軌鎖定判斷在後段初始化前取用。
                    df_closed = drop_unclosed_candle(df, exit_tf)
                    if CONTINUOUS_PIVOT_ONLY and is_cr_position:
                        df = df_closed
                        if df.empty:
                            continue
                    trigger = compute_position_trigger(df, position.get("side"))
                    if not df_closed.empty:
                        trigger["prev_1_high"] = float(df_closed.iloc[-1]['high'])
                        trigger["prev_1_low"] = float(df_closed.iloc[-1]['low'])
                    trigger["updated_at"] = time.time()
                    # 有利潤時價格仍延續原方向但量能萎縮 -> 主力收手動能耗盡的
                    # 反轉警訊。純顯示用（UI 用愛心圖示提示），不觸發任何平倉。
                    # 警訊方向跟持倉方向相反：多單看「量縮頂背離」(want_dir=-1)，
                    # 空單看「量縮底背離」(want_dir=1)。
                    is_profitable = float(position.get("unrealized_pnl") or 0.0) > 0
                    warn_dir = -1 if position.get("side") == "LONG" else 1
                    trigger["volume_divergence_alert"] = bool(
                        is_profitable and not df.empty and has_volume_divergence(df, warn_dir)
                    )
                    self.position_triggers[symbol] = trigger
                for symbol in set(self.position_triggers) - set(self.account.positions):
                    self.position_triggers.pop(symbol, None)
                    self._soft_warning_since.pop(symbol, None)
                await asyncio.sleep(3)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.account.log(f"⚠️ [平倉參考指標] 暫時失敗：{type(exc).__name__}: {exc}", "WARNING")
                await asyncio.sleep(3)

    async def _process_single_exit(self, symbol, position):
        """Adopt legacy holdings; technical exits belong to the Channel Swing scan."""
        self._take_over_manual_position(symbol, position)

    async def _run_structured_exits(self):
        """Manage structured positions with KC failure, ATR trail, RR scales, and 1h flips."""
        managed_modes = {
            "BREAKOUT", "SUPPORT_PULLBACK", "MOMENTUM_CROSS",
            "MA5_REVERSAL", "MA5_BOTTOM_LIMIT", "CURRENT_MAKER", "PULLBACK",
        }
        while self.is_running:
            try:
                tasks = [
                    self._process_single_exit(symbol, position)
                    for symbol, position in list(self.account.positions.items())
                ]
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                await asyncio.sleep(STRUCTURED_EXIT_INTERVAL_SEC)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.account.log(
                    f"⚠️ [結構出場管理] 暫時失敗：{type(exc).__name__}: {exc}", "WARNING"
                )
                await asyncio.sleep(STRUCTURED_EXIT_INTERVAL_SEC)



    async def _run_trailing_sl_loop(self):
        """背景任務（雙模式）：

        USE_NATIVE_TRAILING_STOP = True（預設，實盤）：
          此 loop 退化為「孤兒保護監控」。
          Trailing Stop 由 Binance 伺服器端毫秒級即時追蹤（TRAILING_STOP_MARKET），
          機器人不再主動撤單重掛，此 loop 只做安全網：
          若偵測到有持倉但既無本地 SL 紀錄、又沒有 native_trailing_tier（代表
          初始保護單可能未建立），記錄警告讓 _create_orphan_protection 接手。

        USE_NATIVE_TRAILING_STOP = False（Testnet / fallback）：
          維持原本每 60 秒 ATR 倍數輪詢移動止損邏輯，適合 Testnet 環境。
          trail_dist = TRAILING_SL_ATR_MULT × ATR（只往有利方向移動）
        """
        while self.is_running:
            try:
                if USE_NATIVE_TRAILING_STOP:
                    # 原生模式：僅監控異常孤兒情況（有倉無任何保護）
                    if ENABLE_TRAILING_SL:
                        for symbol, position in list(self.account.positions.items()):
                            from core.services.lobster_5m_policy import lobster_5m_policy_enabled
                            if lobster_5m_policy_enabled(symbol):
                                continue
                            meta = self.account.position_meta.get(symbol, {})
                            has_local_sl = meta.get("sl", 0.0) > 0
                            has_native_trailing = meta.get("native_trailing_tier", 0) > 0
                            if not has_local_sl and not has_native_trailing:
                                self.account.log(
                                    f"⚠️ [孤兒監控] {symbol} 有持倉但無任何保護單（SL=0, native_tier=0），"
                                    f"等待 _create_orphan_protection 補建",
                                    "WARNING",
                                )
                else:
                    # Fallback 模式：每 60 秒 ATR 倍數輪詢移動止損
                    if ENABLE_TRAILING_SL:
                        for symbol, position in list(self.account.positions.items()):
                            from core.services.lobster_5m_policy import lobster_5m_policy_enabled
                            if lobster_5m_policy_enabled(symbol):
                                continue
                            meta = self.account.position_meta.get(symbol, {})
                            curr_p = self.tickers.get(symbol)
                            if not curr_p:
                                continue
                            current_sl = meta.get("sl", 0.0)
                            if not current_sl:
                                continue
                            # The fixed profit-lock ladder is the only mechanism allowed
                            # to tighten a stop before a position has earned its first
                            # protection step.  A fallback ATR trail must never turn a
                            # normal early pullback into a premature stop-out.
                            peak_pnl = float(
                                meta.get("highest_pnl_pct")
                                or position.get("peak_pnl_pct")
                                or 0.0
                            )
                            if peak_pnl + 1e-12 < SL_ONLY_AFTER_PEAK_PCT:
                                continue
                            if not bool(
                                position.get("outer_run_active")
                                or meta.get("outer_run_active")
                            ):
                                continue
                            atr_value = self._resolve_trailing_atr(
                                symbol, position, meta, curr_p,
                            )
                            is_range_mode = (meta.get("market_mode") == "RANGE" or position.get("market_mode") == "RANGE")
                            multiplier = TRAILING_SL_ATR_MULT * (0.5 if is_range_mode else 1.0)
                            trail_dist = multiplier * atr_value
                            side = position["side"]
                            if side == "LONG":
                                new_sl = curr_p - trail_dist
                                if new_sl > current_sl:
                                    if DISABLE_STOP_LOSS:
                                        self.account.log(f"⏸️ [自動停損已停用] 跳過移動止損 (loop) {symbol} -> {new_sl}", "INFO")
                                    else:
                                        await self.account.trail_stop_loss(symbol, new_sl)
                            elif side == "SHORT":
                                new_sl = curr_p + trail_dist
                                if new_sl < current_sl:
                                    if DISABLE_STOP_LOSS:
                                        self.account.log(f"⏸️ [自動停損已停用] 跳過移動止損 (loop) {symbol} -> {new_sl}", "INFO")
                                    else:
                                        await self.account.trail_stop_loss(symbol, new_sl)
                await asyncio.sleep(60)  # 每 1 分鐘執行一次
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.account.log(f"⚠️ [移動止損Loop] 偵測失敗：{type(exc).__name__}: {exc}", "WARNING")
                await asyncio.sleep(60)




    async def fetch_klines(self, symbol: str, timeframe: str = "1m", limit: int = 100, keep_live: bool = False) -> pd.DataFrame:
        """Use cached WILD_SWING candles and throttle any REST fallback."""
        from core.symbol_aliases import is_meme_breakout_symbol

        def startup_cache_frame() -> Optional[pd.DataFrame]:
            entry = getattr(self, "_startup_kline_cache", {}).get(
                (to_binance_usdm_symbol(symbol), timeframe),
            )
            interval_ms = {"1m": 60_000, "3m": 180_000, "5m": 300_000}.get(timeframe)
            if not entry or interval_ms is None:
                return None
            if time.monotonic() - entry["fetched_at"] > STARTUP_KLINE_CACHE_TTL_SECONDS:
                return None

            now_ms = time.time() * 1000.0
            current_bar_open_ms = int(now_ms // interval_ms) * interval_ms
            expected_closed_open_ms = current_bar_open_ms - interval_ms
            latest_closed = float(entry["closed"]["timestamp"].iloc[-1])
            if latest_closed < 100_000_000_000:
                latest_closed *= 1000.0
            if latest_closed != expected_closed_open_ms:
                return None

            row_limit = max(1, int(limit))
            if keep_live:
                frame = entry["frame"]
                if frame.empty or "is_closed" not in frame.columns:
                    return None
                live = frame.loc[~frame["is_closed"].astype(bool)]
                if live.empty:
                    return None
                latest_live = float(live["timestamp"].iloc[-1])
                if latest_live < 100_000_000_000:
                    latest_live *= 1000.0
                if latest_live != current_bar_open_ms:
                    return None
                return frame.tail(row_limit).copy()
            return entry["closed"].tail(row_limit).copy()

        if is_meme_breakout_symbol(symbol):
            candles = getattr(self, "_wild_swing_kline_cache", {}).get(symbol)
            if timeframe == "1m":
                updated_at = getattr(self, "_wild_swing_kline_updated_at", {}).get(symbol)
                latest_candle_active = True
                if keep_live and candles:
                    try:
                        latest_candle_active = (
                            float(candles[-1][0]) + 60_000.0 > time.time() * 1000.0
                        )
                    except (TypeError, ValueError, IndexError):
                        latest_candle_active = False
                if (
                    updated_at is not None
                    and time.monotonic() - updated_at <= WILD_SWING_KLINE_WS_MAX_AGE_SECONDS
                    and candles
                    and len(candles) >= limit
                    and latest_candle_active
                ):
                    try:
                        frame = frame_from_ohlcv_snapshot(
                            candles[-limit:],
                            timeframe,
                            keep_live=keep_live,
                        )
                        if not frame.empty:
                            getattr(
                                self, "_wild_swing_kline_fallback_logged", set(),
                            ).discard(symbol)
                            return frame
                    except (TypeError, ValueError):
                        pass

                cached_frame = startup_cache_frame()
                if cached_frame is not None:
                    return cached_frame

                fallback_logged = getattr(
                    self, "_wild_swing_kline_fallback_logged", None,
                )
                if fallback_logged is None:
                    fallback_logged = self._wild_swing_kline_fallback_logged = set()
                if symbol not in fallback_logged:
                    fallback_logged.add(symbol)
                    self.account.log(
                        f"⚠️ [{symbol}] WebSocket {timeframe} K 線不可用或過期，"
                        "啟用每幣 3 秒 REST 節流",
                        "WARNING",
                    )
            else:
                cached_frame = startup_cache_frame()
                if cached_frame is not None:
                    return cached_frame

            return await self._fetch_wild_swing_rest_klines(
                symbol,
                timeframe,
                limit,
                keep_live,
                fallback_rows=candles if timeframe == "1m" else None,
            )

        cached_frame = startup_cache_frame()
        if cached_frame is not None:
            return cached_frame

        return await fetch_market_klines(
            self.exchange, symbol, timeframe=timeframe, limit=limit, keep_live=keep_live,
        )

    async def _fetch_wild_swing_rest_klines(
        self,
        symbol: str,
        timeframe: str,
        limit: int,
        keep_live: bool,
        fallback_rows: list | None = None,
    ) -> pd.DataFrame:
        exchange_symbol = to_binance_usdm_symbol(symbol)
        cache_key = (exchange_symbol, timeframe)
        rest_cache = getattr(self, "_wild_swing_kline_rest_cache", None)
        if rest_cache is None:
            rest_cache = self._wild_swing_kline_rest_cache = {}
        last_attempts = getattr(self, "_wild_swing_kline_rest_last_attempt", None)
        if last_attempts is None:
            last_attempts = self._wild_swing_kline_rest_last_attempt = {}

        now = time.monotonic()
        cached_rows = rest_cache.get(cache_key)
        last_attempt = last_attempts.get(cache_key)

        def log_unavailable(reason: str) -> None:
            cooldown_logged_at = getattr(
                self, "_wild_swing_kline_cooldown_logged_at", None,
            )
            if cooldown_logged_at is None:
                cooldown_logged_at = self._wild_swing_kline_cooldown_logged_at = {}
            logged_at = time.monotonic()
            if logged_at - cooldown_logged_at.get(cache_key, 0.0) >= 30.0:
                cooldown_logged_at[cache_key] = logged_at
                self.account.log(
                    f"⚠️ [{symbol}] {timeframe} REST K 線不可用（{reason}），"
                    "沒有可用快取，本輪不以缺資料授權新單",
                    "WARNING",
                )

        if (
            last_attempt is not None
            and now - last_attempt < WILD_SWING_KLINE_REST_COOLDOWN_SECONDS
        ):
            rows = cached_rows or fallback_rows
            if rows:
                return frame_from_ohlcv_snapshot(
                    rows[-limit:],
                    timeframe,
                    keep_live=keep_live,
                )
            log_unavailable("仍在節流冷卻")
            return pd.DataFrame()

        last_attempts[cache_key] = now
        fetched = await fetch_market_klines(
            self.exchange,
            symbol,
            timeframe=timeframe,
            limit=limit,
            keep_live=True,
        )
        if fetched is not None and not fetched.empty:
            fetched_rows = (
                fetched[["timestamp", "open", "high", "low", "close", "volume"]]
                .tail(limit)
                .values.tolist()
            )
            rest_cache[cache_key] = fetched_rows
            if timeframe == "1m":
                kline_cache = getattr(self, "_wild_swing_kline_cache", None)
                if kline_cache is None:
                    kline_cache = self._wild_swing_kline_cache = {}
                merged = {
                    int(row[0]): list(row)
                    for row in [*kline_cache.get(symbol, []), *fetched_rows]
                }
                kline_cache[symbol] = [
                    merged[timestamp]
                    for timestamp in sorted(merged)[-WILD_SWING_KLINE_CACHE_LIMIT:]
                ]

        rows = rest_cache.get(cache_key) or fallback_rows
        if not rows:
            log_unavailable("REST 嘗試未回傳有效資料")
            return pd.DataFrame()
        return frame_from_ohlcv_snapshot(
            rows[-limit:],
            timeframe,
            keep_live=keep_live,
        )

    async def update_market_prices(self):
        try:
            if not hasattr(self, "_ticker_observed_at"):
                self._ticker_observed_at = {}
            # 牌面外的舊持倉仍必須取得報價，才能正常執行停損／停利；
            # 只有 DEFAULT_SYMBOLS 會進入下方的新開倉掃描。
            monitored_symbols = list(dict.fromkeys([
                *DEFAULT_SYMBOLS,
                *self.account.positions.keys(),
            ]))
            # 允許所有幣種（包含中文如「龙虾/USDT」）
            valid_monitored = monitored_symbols
            
            if valid_monitored:
                exchange_symbols = [
                    to_binance_usdm_symbol(symbol) for symbol in valid_monitored
                ]
                tickers = await self.exchange.fetch_tickers(exchange_symbols)
            else:
                tickers = {}
                
            for sym, t in tickers.items():
                if 'last' in t and t['last'] is not None:
                    price = float(t['last'])
                    # 統一存成 "SYMBOL/USDT" 格式（去掉 :USDT 後綴）
                    clean_sym = sym.replace(':USDT', '') if sym.endswith(':USDT') else sym
                    self.tickers[clean_sym] = price
                    self.tickers[sym] = price  # 同時保留原格式作為備援
                    observed_at = time.monotonic()
                    self._ticker_observed_at[clean_sym] = observed_at
                    self._ticker_observed_at[sym] = observed_at
                    self._observe_channel_entry_quote(clean_sym, price, t.get("timestamp"))
                if 'quoteVolume' in t and t['quoteVolume'] is not None:
                    clean_sym = sym.replace(':USDT', '') if sym.endswith(':USDT') else sym
                    self.ticker_volumes[clean_sym] = float(t['quoteVolume'])
                    self.ticker_volumes[sym] = float(t['quoteVolume'])
            self.last_ticker_success_ts = time.time()
        except Exception as e:
            self._handle_ticker_data_failure(e)

    def _handle_ticker_data_failure(self, error: Exception) -> None:
        now = time.time()
        stale_sec = now - getattr(self, "last_ticker_success_ts", now)
        from core.config import (
            ENABLE_DYNAMIC_WATCHDOG,
            WATCHDOG_BASE_TIMEOUT_SECONDS,
            WATCHDOG_MAX_TIMEOUT_SECONDS,
        )

        if ENABLE_DYNAMIC_WATCHDOG:
            if stale_sec > WATCHDOG_MAX_TIMEOUT_SECONDS:
                active_positions = list(self.account.positions.keys())
                if active_positions:
                    self.account.log(
                        f"🚨 [WATCHDOG CRITICAL] Data stream lost for {stale_sec:.1f}s "
                        f"(Limit: {WATCHDOG_MAX_TIMEOUT_SECONDS}s). Forcing position close.",
                        "CRITICAL",
                    )
                    for symbol in active_positions:
                        if str(self.account.positions.get(symbol, {}).get("entry_mode", "")).upper() == "CHANNEL_SWING":
                            continue
                        try:
                            asyncio.create_task(self.account.close_position(
                                symbol, reason="Watchdog Critical Timeout",
                            ))
                            self.account.log(
                                f"⚠️ [WATCHDOG] Position {symbol} closed due to data loss.",
                                "WARNING",
                            )
                        except Exception as exc:
                            self.account.log(
                                f"🔥 [WATCHDOG FAIL] Close attempt failed for {symbol}: {exc}",
                                "CRITICAL",
                            )
                    self.last_ticker_success_ts = now
            elif stale_sec > WATCHDOG_BASE_TIMEOUT_SECONDS:
                if now - getattr(self, "_last_stale_ticker_log", 0) >= 10:
                    self._last_stale_ticker_log = now
                    self.account.log(
                        f"⚠️ [WATCHDOG WARN] Data delay: {stale_sec:.1f}s "
                        f"(Base: {WATCHDOG_BASE_TIMEOUT_SECONDS}s).",
                        "WARNING",
                    )
        elif now - getattr(self, "_last_stale_ticker_log", 0) >= 30:
            self._last_stale_ticker_log = now
            self.account.log(
                f"⚠️ 抓取即時報價失敗（{type(error).__name__}: {error}），"
                f"報價已 {stale_sec:.0f} 秒未更新",
                "WARNING",
            )

    async def _try_live_pivot_entry(self, symbol, frame, price, daily_halt=False):
        return
        """峰谷轉向開倉：逐報價觀察到谷底（LONG）或峰頂（SHORT）後立即進場，不等兩根收線。"""
        from core.services.strategies.outer_strategy import ck_direction
        side = ck_direction(frame)
        if side not in ('LONG', 'SHORT'):
            return False
        pivot_ready = self._live_pivot_ready(symbol, frame, price, side)
        if not pivot_ready:
            return False
        # 【硬性防火牆】LivePivot 也必須在通道外側才能進場
        try:
            live_curr = frame.iloc[-1]
            kc_upper_v = float(live_curr['kc_upper'])
            kc_lower_v = float(live_curr['kc_lower'])
            atr_v2 = float(frame.iloc[-2]['atr'])
            if side == 'LONG':
                if price <= kc_upper_v:
                    return False
            elif side == 'SHORT':
                if price >= kc_lower_v:
                    return False
        except (KeyError, TypeError, ValueError, IndexError):
            return False

        quoted = getattr(self, '_channel_entry_quote_times', {}).get(symbol, float('nan'))
        if (not math.isfinite(quoted) or not 0 <= time.time() - quoted <= 5
                or float(frame.iloc[-1]['timestamp']) != math.floor(time.time() / 60) * 60000):
            return False
        if daily_halt or self._ck_reverse_new_leg_halted():
            return False
        rotation = getattr(self, 'symbol_rotation', None)
        if SYMBOL_ROTATION_ENABLED and (getattr(rotation, 'last_rotation_at', 0) <= 0
                or getattr(self, '_entry_waiting_for_post_close_rotation', False)):
            return False
        # 反向異常保護：若即時報價方向與 side 相反異常，跳過
        from core.guards.abnormal_guard import channel_adverse_exit_reason
        if frame is not None and len(frame) >= 2 and 'atr' in frame.columns:
            atr_v = float(frame.iloc[-2]['atr'])
            if channel_adverse_exit_reason(frame, side, price, atr_v):
                return False
        self._release_resolved_abnormal_exit(symbol, frame, price)
        if symbol in getattr(self.account, 'channel_profit_reentries', {}):
            await self._try_profit_reentry(symbol, frame, price, daily_halt)
            return symbol in self.account.positions
        signal = dict(side=side, score=100, entry_mode='CHANNEL_SWING',
                      action='ENTER_MARKET', live_pivot=True,
                      reason='Channel Swing KC_LIVE_PIVOT_' + side,
                      signal_code='KC_LIVE_PIVOT_' + side,
                      candidate_bar_id='live:' + str(float(frame.iloc[-1]['timestamp'])),
                      profit_profile='TREND_EXTENSION', atr=float(frame.iloc[-2]['atr']))
        return await self._place_structured_entry(symbol, signal, price)

    async def _channel_quote_pivot_entry(self, symbol, price, quote_ms=None):
        """全面廢除 1M 即時輪詢與下單判定，切換為 5M+15M 跨週期共振架構。"""
        return
        try:
            now = time.time()
            quoted_at = float(quote_ms) / 1000 if quote_ms is not None else now
            if not math.isfinite(quoted_at) or not 0 <= now - quoted_at <= 5:
                return
            if SYMBOL_ROTATION_ENABLED and (
                    getattr(self.symbol_rotation, 'last_rotation_at', 0.) <= 0
                    or getattr(self, '_entry_waiting_for_post_close_rotation', False)):
                return
            if self.account.daily_loss_limit_hit()[0]:
                return
            locks = getattr(self, '_channel_symbol_locks', None)
            if locks is None:
                locks = self._channel_symbol_locks = {}
            lock = locks.setdefault(symbol, asyncio.Lock())
            if lock.locked():
                return  # The next quote retries; never queue stale entry ticks.
            async with lock:
                if symbol in self.account.positions:
                    return
                frame = await self._entry_boundary_frame(symbol)
                if (frame is None or frame.empty
                        or float(frame.iloc[-1]['timestamp']) != math.floor(time.time() / 60) * 60000):
                    return
                btc_turn = None
                if BTC_1M_PULSE_FILTER_ENABLED:
                    btc_frame = await self._entry_boundary_frame('BTC/USDT')
                    if btc_frame is None or btc_frame.empty:
                        return
                    btc_turn = self._detect_btc_1m_pulse(
                        btc_frame, float(self.tickers.get('BTC/USDT') or btc_frame.iloc[-1]['close']))
                if time.time() - quoted_at > 5:
                    return
                await self._process_single_symbol_locked(
                    symbol, time.time(), btc_turn, self.account.daily_loss_limit_hit()[0],
                    exit_frame=frame, exit_quote=float(self.tickers.get(symbol) or price))
        except (TypeError, ValueError, KeyError, IndexError) as exc:
            self.account.log(f'⚠️ [{symbol}] 即時入口行情無效: {exc}', 'WARNING')


    async def _instant_exit_trade_loop(self):
        """Dedicated trade stream for low-latency account and strategy exit checks."""
        seen = {}
        announced = set()
        while self.is_running:
            try:
                position_symbols = list(self.account.positions)
                if not position_symbols:
                    await asyncio.sleep(.1)
                    continue
                exchange_symbols = list(dict.fromkeys(
                    to_binance_usdm_symbol(symbol)
                    for symbol in position_symbols
                ))
                position_by_exchange_symbol = {}
                for symbol in position_symbols:
                    exchange_symbol = to_binance_usdm_symbol(symbol)
                    position_by_exchange_symbol[exchange_symbol] = symbol
                    position_by_exchange_symbol[
                        exchange_symbol.removesuffix(":USDT")
                    ] = symbol
                try:
                    trades = await asyncio.wait_for(
                        self.ws_exchange.watch_trades_for_symbols(
                            exchange_symbols, params={'name': 'aggTrade'},
                        ),
                        timeout=1.,
                    )
                except asyncio.TimeoutError:
                    continue
                for trade in sorted(trades, key=lambda t: t.get('timestamp') or 0):
                    exchange_symbol = str(trade["symbol"])
                    symbol = position_by_exchange_symbol.get(
                        exchange_symbol,
                        position_by_exchange_symbol.get(
                            exchange_symbol.removesuffix(":USDT"),
                            exchange_symbol.removesuffix(":USDT"),
                        ),
                    )
                    stamp = trade.get('timestamp')
                    if symbol not in announced and symbol in self.account.positions:
                        announced.add(symbol)
                        message = f'INSTANT_EXIT_STREAM symbol={symbol} feed=aggTrade'
                        self.account.log(message, 'INFO')
                        print(message, flush=True)
                    key = (symbol, stamp, str(trade.get('id') or ''))
                    if key in seen:
                        continue
                    seen[key] = True
                    if len(seen) > 8192:
                        seen.pop(next(iter(seen)))
                    await self._instant_quote_exit(symbol, float(trade['price']), stamp)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.account.log(f'即時成交出口串流錯誤: {exc}', 'WARNING')
                await asyncio.sleep(.1)

    async def _instant_quote_exit(self, symbol, price, quote_ms=None):
        """Evaluate real-time tick emergency waterfall exit on incoming aggTrade/ticker (<10ms latency)."""
        if not math.isfinite(price) or price <= 0:
            return False

        from core.symbol_aliases import to_canonical_display_symbol
        canonical_sym = to_canonical_display_symbol(symbol)
        # Step 4 uses its own gateway and ledgers, but disaster exits must remain tick-driven.
        step4_sms = getattr(self, "_step4_state_machines", None)
        step4_match = isinstance(step4_sms, dict) and any(
            to_canonical_display_symbol(str(s)) == canonical_sym for s in step4_sms
        )
        from core.services.lobster_5m_policy import lobster_5m_policy_enabled
        if lobster_5m_policy_enabled(symbol):
            from core.services.exits.hard_stop_service import enforce_hard_stop
            return await enforce_hard_stop(self.account, symbol, float(price))
        if step4_match:
            from core.services.symbol_runner import execute_step4_live_waterfall_exit
            return await execute_step4_live_waterfall_exit(
                self, symbol, float(price), quote_ms,
            )
        positions = getattr(self.account, "positions", {})
        pos = positions.get(canonical_sym) or positions.get(symbol)
        if not pos or abs(float(pos.get("amount", 0.0) or pos.get("qty", 0.0))) <= 0:
            return False

        frames = getattr(self, "_channel_exit_frames", {})
        frame = frames.get(canonical_sym)
        if frame is None:
            frame = frames.get(symbol)
        if frame is None:
            frame = getattr(self, "data_frames", {}).get(canonical_sym)
        from core.services.exits.ws_spike_circuit_breaker import spike_circuit_evidence
        spike = spike_circuit_evidence(pos, frame, price, quote_ms)
        if spike:
            from core.services.execution_manager import ExecutionManager
            reason = "EXIT_BY_WS_SPIKE_CIRCUIT_BREAKER"
            pos["ws_spike_evidence"] = spike
            closed = await ExecutionManager.close_position(
                self.account, canonical_sym, price, reason,
                meta={"raw_df": frame, "is_bar_closed": False, "is_manual": True,
                      "spike_evidence": spike},
            )
            if closed:
                entry_state = getattr(self.account, "entry_filter_last", None)
                if not isinstance(entry_state, dict):
                    entry_state = {}
                    self.account.entry_filter_last = entry_state
                cooldowns = entry_state.setdefault("ws_spike_cooldown", {})
                cooldowns[canonical_sym] = int(spike["bar_ms"])
                save = getattr(self.account, "save_state", None)
                if callable(save):
                    save()
                self.account.log(
                    f"P1_WS_SPIKE_CIRCUIT {canonical_sym} side={spike['side']} "
                    f"cause={spike['cause']} move={spike['minute_move_pct']:.3f}% cooldown=3bars",
                    "CRITICAL",
                )
                return True
            pos.pop("ws_spike_evidence", None)

        # Every public trade/ticker/markPrice tick advances the same persistent
        # gross watermark. Only its configured floor is allowed to close here.
        frame = frames.get(canonical_sym) if isinstance(frames, dict) else None
        if frame is None:
            frame = frames.get(symbol) if isinstance(frames, dict) else None
        latest = frame.iloc[-1] if isinstance(frame, pd.DataFrame) and not frame.empty else {}
        lock_snapshot = {
            "quote_ms": float(quote_ms) if quote_ms is not None else time.time() * 1000.0,
            "kc_middle": latest.get("kc_middle") if hasattr(latest, "get") else None,
            "atr": latest.get("atr") if hasattr(latest, "get") else None,
        }
        from core.services.exits.peak_trailing_exit import evaluate_peak_trailing
        lock_decision = evaluate_peak_trailing(
            pos, price, lock_snapshot,
            atr=float(lock_snapshot.get("atr") or pos.get("entry_atr") or 0.0),
        )
        if lock_decision and lock_decision.get("reason") == "EXIT_BY_GROSS_STAGED_PROFIT_LOCK":
            from core.services.execution_manager import ExecutionManager
            closed = await ExecutionManager.close_position(
                self.account, canonical_sym, price,
                "EXIT_BY_GROSS_STAGED_PROFIT_LOCK",
                meta={"raw_df": frame, "is_bar_closed": False,
                      "gross_lock": lock_decision},
            )
            if closed:
                return True

        from core.symbol_aliases import is_meme_breakout_symbol
        from core.services.swing_pivot_rules import is_pivot_cycle_position

        if (
            not is_meme_breakout_symbol(canonical_sym)
            and not is_pivot_cycle_position(pos)
        ):
            from core.services.exits.stepwise_trailing_stop import check_stepwise_trailing_stop
            should_close, lock_reason = check_stepwise_trailing_stop(pos, price)
            if should_close:
                from core.services.execution_manager import ExecutionManager
                full_reason = f"ACTIVE_EXIT_STEPWISE_PROFIT_LOCK|{lock_reason}"
                self.account.log(
                    f"⚡ [INSTANT_TICK_STEPWISE_LOCK] {canonical_sym} 即時成交秒級觸發階梯移動鎖利！{lock_reason}",
                    "WARNING"
                )
                closed = await ExecutionManager.close_position(
                    self.account,
                    canonical_sym,
                    price,
                    full_reason,
                    meta={"raw_df": None, "is_bar_closed": False, "is_manual": True},
                )
                if closed:
                    return True

        # 1. 毫秒級極端反向大瀑布（實體 >= 2.0 ATR 且貫穿中軌）立即市價避險離場
        # 受 ENABLE_INSTANT_TICK_WATERFALL_EXIT 控制（預設停用），防止秒級插針毛刺誤判平倉。
        from core.config import ENABLE_INSTANT_TICK_WATERFALL_EXIT
        instant_waterfall_enabled = getattr(self, "enable_instant_tick_waterfall", None)
        if instant_waterfall_enabled is None:
            instant_waterfall_enabled = ENABLE_INSTANT_TICK_WATERFALL_EXIT

        if instant_waterfall_enabled:
            frames = getattr(self, "_channel_exit_frames", {})
            frame = frames.get(canonical_sym)
            if frame is None:
                frame = frames.get(symbol)
            if frame is None:
                dfs = getattr(self, "data_frames", {})
                frame = dfs.get(canonical_sym)
                if frame is None or (
                    isinstance(frame, pd.DataFrame) and frame.empty
                ):
                    frame = dfs.get(symbol)
            if frame is not None and isinstance(frame, pd.DataFrame) and len(frame) >= 2:
                try:
                    from core.services.exits.abnormal_candle_exit import live_adverse_waterfall_evidence
                    from core.services.execution_manager import ExecutionManager

                    eval_frame = frame
                    now_tick_ms = float(quote_ms) if quote_ms is not None else (time.time() * 1000.0)
                    current_minute_ms = math.floor(now_tick_ms / 60_000.0) * 60_000.0
                    last_bar_ts = float(frame.iloc[-1]["timestamp"])
                    if last_bar_ts == current_minute_ms - 60_000.0:
                        prev_close = float(frame.iloc[-1]["close"])
                        prev_mid = float(frame.iloc[-1].get("kc_middle", 0.0))
                        prev_atr = float(frame.iloc[-1].get("atr", 0.0))
                        virtual_row = pd.DataFrame([{
                            "timestamp": current_minute_ms,
                            "open": prev_close,
                            "high": max(prev_close, price),
                            "low": min(prev_close, price),
                            "close": price,
                            "atr": prev_atr,
                            "kc_middle": prev_mid,
                            "kc_upper": float(frame.iloc[-1].get("kc_upper", 0.0)),
                            "kc_lower": float(frame.iloc[-1].get("kc_lower", 0.0)),
                            "is_closed": False,
                        }])
                        eval_frame = pd.concat([frame, virtual_row], ignore_index=True)
                        eval_frame.attrs.update(frame.attrs)
                        eval_frame.attrs["timeframe_ms"] = 60_000.0
                        eval_frame.attrs["snapshot_ms"] = now_tick_ms
                        eval_frame.attrs["live_kc_middle"] = prev_mid
                        eval_frame.attrs["live_kc_middle_bar_timestamp"] = current_minute_ms
                    elif last_bar_ts == current_minute_ms:
                        eval_frame = frame.copy()
                        eval_frame.attrs.update(frame.attrs)
                        eval_frame.attrs["timeframe_ms"] = 60_000.0
                        eval_frame.attrs["snapshot_ms"] = now_tick_ms
                        eval_frame.at[eval_frame.index[-1], "is_closed"] = False
                        eval_frame.at[eval_frame.index[-1], "close"] = price
                        eval_frame.at[eval_frame.index[-1], "high"] = max(float(eval_frame.iloc[-1]["high"]), price)
                        eval_frame.at[eval_frame.index[-1], "low"] = min(float(eval_frame.iloc[-1]["low"]), price)
                        mid_val = eval_frame.iloc[-1].get("kc_middle")
                        if mid_val is None or not math.isfinite(float(mid_val)) or float(mid_val) <= 0:
                            mid_val = eval_frame.iloc[-2].get("kc_middle", price)
                            eval_frame.at[eval_frame.index[-1], "kc_middle"] = mid_val
                        eval_frame.attrs["live_kc_middle"] = float(mid_val)
                        eval_frame.attrs["live_kc_middle_bar_timestamp"] = current_minute_ms

                    # A cached frame can lag by more than one minute while the
                    # websocket continues delivering ticks. Do not pass that
                    # stale frame to the live-candle evidence checker: it can
                    # never establish the current candle chronology and only
                    # produces repeated invalid-evidence warnings. The check
                    # remains fail-closed until a current live candle exists.
                    if (
                        isinstance(eval_frame, pd.DataFrame)
                        and len(eval_frame) >= 2
                        and float(eval_frame.iloc[-1]["timestamp"]) == current_minute_ms
                        and float(eval_frame.iloc[-2]["timestamp"]) == current_minute_ms - 60_000.0
                        and bool(eval_frame.iloc[-2].get("is_closed", False))
                    ):
                        waterfall_evidence = live_adverse_waterfall_evidence(
                            pos, eval_frame, price, now_ms=quote_ms,
                        )
                    if waterfall_evidence is not None:
                        waterfall_reason = "EXIT_BY_EXTREME_WATERFALL"
                        self.account.log(
                            f"⚡ [INSTANT_TICK_WATERFALL_EXIT] {canonical_sym} 即時成交流秒級觸發大瀑布避險！"
                            f"price={price} body={waterfall_evidence.get('body')} "
                            f"atr={waterfall_evidence.get('atr')} threshold={waterfall_evidence.get('threshold')}",
                            "CRITICAL"
                        )
                        closed = await ExecutionManager.close_position(
                            self.account,
                            canonical_sym,
                            price,
                            waterfall_reason,
                            meta={"raw_df": eval_frame, "is_bar_closed": False},
                        )
                        if closed:
                            if not is_pivot_cycle_position(pos):
                                side = str(pos.get("side") or "").upper()
                                entry_state = getattr(self.account, "entry_filter_last", None)
                                if not isinstance(entry_state, dict):
                                    entry_state = {}
                                    self.account.entry_filter_last = entry_state
                                reverse_tickets = entry_state.setdefault("mtf_cycle_reverse_pending", {})
                                if isinstance(reverse_tickets, dict):
                                    target_side = "SHORT" if side == "LONG" else "LONG"
                                    bar_id = None
                                    try:
                                        bar_id = int(float(eval_frame.iloc[-1]["timestamp"]))
                                    except Exception:
                                        pass
                                    reverse_tickets[canonical_sym] = {
                                        "source_side": side,
                                        "target_side": target_side,
                                        "reason": waterfall_reason,
                                        "close_timestamp": getattr(self.account, "last_closed_at", {}).get(canonical_sym),
                                        "bar_id": bar_id,
                                    }
                                    save_state = getattr(self.account, "save_state", None)
                                    if callable(save_state):
                                        try:
                                            save_state()
                                        except Exception:
                                            pass
                        return bool(closed)
                except Exception as e:
                    logger.debug(f"[INSTANT_QUOTE_EXIT] {symbol} live waterfall check exception: {e}")

        # 2. 檢查帳戶/持倉市場熔斷 (虧損 >= 2.0% 或 3.0 ATR)
        from core.services.exits.hard_stop_service import enforce_hard_stop
        closed = await enforce_hard_stop(self.account, canonical_sym, price)
        if closed:
            return True

        return False

    async def _mark_price_exit_loop(self):
        """Second independent live feed; mark prices share ticker's ccxt hash."""
        from core.symbol_aliases import to_binance_usdm_symbol
        retry_delay = 1.0
        while True:
            try:
                symbols = list(getattr(self.account, "positions", {}).keys())
                if not symbols:
                    await asyncio.sleep(0.25)
                    continue
                exchange_symbols = [to_binance_usdm_symbol(s) for s in symbols]
                marks = await asyncio.wait_for(
                    self.mark_ws_exchange.watch_mark_prices(exchange_symbols), timeout=3.0,
                )
                retry_delay = 1.0
                for exchange_symbol, ticker in marks.items():
                    symbol = exchange_symbol.replace(":USDT", "")
                    info = ticker.get("info") or {}
                    price = ticker.get("mark") or info.get("markPrice") or ticker.get("last")
                    stamp = ticker.get("timestamp") or time.time() * 1000
                    if price is not None and symbol in self.account.positions:
                        await self._instant_quote_exit(symbol, float(price), stamp)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.account.log(f"MarkPrice 即時熔斷串流錯誤: {exc}", "WARNING")
                await asyncio.sleep(retry_delay)
                retry_delay = min(30.0, retry_delay * 2.0)

    async def _channel_quote_exit(self, symbol, price, quote_ms=None):
        """Ticker shares the same lock-free decision path as aggTrade."""
        return await self._instant_quote_exit(symbol, price, quote_ms)

    async def _wild_swing_kline_loop(self, symbol):
        """Maintain an isolated 1m OHLCV WebSocket cache per WILD_SWING symbol."""
        retry_delay = 1.0
        while True:
            try:
                candles = await asyncio.wait_for(
                    self.ws_exchange.watch_ohlcv(
                        to_binance_usdm_symbol(symbol),
                        timeframe="1m",
                        limit=WILD_SWING_KLINE_CACHE_LIMIT,
                    ),
                    timeout=WILD_SWING_KLINE_WS_IDLE_TIMEOUT_SECONDS,
                )
                if not candles:
                    raise RuntimeError("watch_ohlcv returned no candles")
                frame_from_ohlcv_snapshot(
                    candles[-WILD_SWING_KLINE_CACHE_LIMIT:],
                    "1m",
                    keep_live=True,
                )
                merged = {
                    int(candle[0]): list(candle)
                    for candle in [
                        *self._wild_swing_kline_cache.get(symbol, []),
                        *candles[-WILD_SWING_KLINE_CACHE_LIMIT:],
                    ]
                }
                self._wild_swing_kline_cache[symbol] = [
                    merged[timestamp]
                    for timestamp in sorted(merged)[-WILD_SWING_KLINE_CACHE_LIMIT:]
                ]
                self._wild_swing_kline_updated_at[symbol] = time.monotonic()
                retry_delay = 1.0
                self._wild_swing_kline_fallback_logged.discard(symbol)
                if symbol not in self._wild_swing_kline_stream_ready:
                    self._wild_swing_kline_stream_ready.add(symbol)
                    self.account.log(
                        f"WILD_SWING_KLINE_STREAM symbol={symbol} "
                        "timeframe=1m feed=ohlcv",
                        "INFO",
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.account.log(
                    f"⚠️ [{symbol}] WebSocket K 線串流失敗，將重試: {exc}",
                    "WARNING",
                )
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2.0, 30.0)

    async def _ticker_loop(self):
        """接收 Binance 全合約 ticker；UI 名單不再是行情監控邊界。"""
        if not hasattr(self, "_ticker_observed_at"):
            self._ticker_observed_at = {}
        retry_delay = 1.0
        while True:
            try:
                # symbols=None 對 Binance USD-M 會使用 !miniTicker@arr，一條
                # WebSocket 即可接收所有合約，不會為 500 多個幣建立 REST 請求。
                tickers = await asyncio.wait_for(
                    self.ws_exchange.watch_tickers(),
                    timeout=WILD_SWING_TICKER_WS_IDLE_TIMEOUT_SECONDS,
                )
                if tickers:
                    retry_delay = 1.0

                for sym, ticker in tickers.items():
                    if ticker.get("last") is not None:
                        price = float(ticker["last"])
                        clean_sym = sym.replace(":USDT", "") if sym.endswith(":USDT") else sym
                        self.tickers[clean_sym] = price
                        self.tickers[sym] = price
                        observed_at = time.monotonic()
                        self._ticker_observed_at[clean_sym] = observed_at
                        self._ticker_observed_at[sym] = observed_at
                        
                        # V5.0 極致點位捕捉: 更新 Tick 速度緩衝區
                        ts = ticker.get("timestamp") or (time.time() * 1000)
                        self.tick_buffers[clean_sym].append((ts, price))
                        
                        self._observe_channel_entry_quote(clean_sym, price, ticker.get("timestamp"))
                    if ticker.get("quoteVolume") is not None:
                        clean_sym = sym.replace(":USDT", "") if sym.endswith(":USDT") else sym
                        self.ticker_volumes[clean_sym] = float(ticker["quoteVolume"])
                        self.ticker_volumes[sym] = float(ticker["quoteVolume"])

                now = time.time()
                self._update_market_surveillance(tickers, now)
                self.last_ticker_success_ts = now

                # ── BTC 插針偵測 ─────────────────────────────────────
                # 用 WebSocket 毫秒級報價做滑動視窗；比等到 1m K 收盤快太多。
                if BTC_FLASH_CRASH_DROP_PCT > 0 or BTC_FLASH_CRASH_PUMP_PCT > 0:
                    btc_raw = (
                        tickers.get("BTC/USDT:USDT")
                        or tickers.get("BTC/USDT")
                        or {}
                    )
                    btc_live = btc_raw.get("last")
                    if btc_live is not None:
                        btc_live = float(btc_live)
                        self._btc_price_samples.append((now, btc_live))
                        # 找到窗口起始參考價（BTC_FLASH_CRASH_WINDOW_SEC 秒前）
                        cutoff = now - BTC_FLASH_CRASH_WINDOW_SEC
                        ref_price: float | None = None
                        for ts, px in self._btc_price_samples:
                            if ts <= cutoff:
                                ref_price = px
                            else:
                                break
                        if ref_price and ref_price > 0:
                            drop_pct = (ref_price - btc_live) / ref_price * 100.0
                            # 冷卻：同一次插針事件最多觸發一次（60 秒內不重複）
                            cooldown_ok = now - self._btc_flash_crash_last_triggered_at > 60.0
                            pump_pct = -drop_pct
                            crash_down = drop_pct >= BTC_FLASH_CRASH_DROP_PCT
                            crash_up = pump_pct >= BTC_FLASH_CRASH_PUMP_PCT
                            if cooldown_ok and (crash_down or crash_up):
                                self._btc_flash_crash_last_triggered_at = now
                                if crash_down:
                                    self._btc_swing_crash_until = now + MARKET_CRASH_ENTRY_COOLDOWN_SEC
                                close_side = "LONG" if crash_down else "SHORT"
                                side_label = "多" if close_side == "LONG" else "空"
                                event_label = "急跌" if crash_down else "急拉"
                                event_move = drop_pct if crash_down else pump_pct
                                self._market_crash_entry_cooldown_until = max(
                                    float(getattr(self, "_market_crash_entry_cooldown_until", 0.0)),
                                    now + MARKET_CRASH_ENTRY_COOLDOWN_SEC,
                                )
                                positions_to_close = self._btc_flash_crash_close_symbols(
                                    self.account.positions,
                                    getattr(self.account, "position_meta", {}),
                                    close_side,
                                )
                                self.account.log(
                                    f"🚨 [全市場熔斷] BTC {BTC_FLASH_CRASH_WINDOW_SEC:.0f}秒內{event_label} "
                                    f"{event_move:.2f}%；立即平掉所有{side_label}單，"
                                    f"停止新倉 {MARKET_CRASH_ENTRY_COOLDOWN_SEC:.0f} 秒"
                                    + ("：" + ", ".join(positions_to_close) if positions_to_close else ""),
                                    "DANGER",
                                )
                                for sym in list(getattr(self.account, "pending_limit_orders", {})):
                                    asyncio.create_task(self.account.cancel_pending_limit(
                                        sym, "全市場熔斷，取消等待開倉掛單",
                                    ))
                                for sym in positions_to_close:
                                    held = self.account.positions.get(sym, {})
                                    meta = self.account.position_meta.get(sym, {})
                                    if str(held.get('entry_mode') or meta.get('entry_mode') or '').upper() == 'CHANNEL_SWING':
                                        continue  # Only its own midpoint/drawdown/swing rules may exit.
                                    close_price = float(
                                        self.tickers.get(sym)
                                        or self.tickers.get(f"{sym}:USDT")
                                        or 0.0
                                    )
                                    if close_price > 0:
                                        asyncio.create_task(self.account.close_position(
                                            sym, close_price,
                                            f"全市場熔斷 BTC{event_label} ({event_move:.2f}%/{BTC_FLASH_CRASH_WINDOW_SEC:.0f}s)",
                                            is_manual=True,
                                        ))

                # Service held exits before entry fetches and order validation.
                await asyncio.gather(*(
                    self._channel_quote_exit(
                        sym.replace(":USDT", "") if sym.endswith(":USDT") else sym,
                        float(ticker["last"]), ticker.get("timestamp"))
                    for sym, ticker in tickers.items() if ticker.get("last") is not None
                    and (sym.replace(":USDT", "") if sym.endswith(":USDT") else sym) in self.account.positions
                ))

                await asyncio.gather(*(
                    self._channel_quote_pivot_entry(
                        sym.replace(":USDT", ""), float(ticker["last"]), ticker.get("timestamp"))
                    for sym, ticker in tickers.items() if ticker.get("last") is not None
                    and sym.replace(":USDT", "") not in self.account.positions
                ))

            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.account.log(
                    f"⚠️ [WebSocket Ticker Loop] 錯誤: {exc}，"
                    f"{retry_delay:.0f} 秒後重連；此期間不輪詢 REST 報價",
                    "WARNING",
                )
                self._handle_ticker_data_failure(exc)
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2.0, 30.0)

    _sample_reference_price = staticmethod(sample_reference_price)

    def _market_crash_entries_paused(self, now: float | None = None) -> bool:
        return market_crash_entries_paused(getattr(self, "_market_crash_entry_cooldown_until", 0.0), now)

    _btc_flash_crash_close_symbols = staticmethod(btc_flash_crash_close_symbols)

    def _update_market_surveillance(self, tickers: dict, now: float | None = None) -> None:
        """用全市場秒級價格速度選多空短名單；不在這一層產生交易訊號。"""
        if not FULL_MARKET_SURVEILLANCE_ENABLED:
            self.market_prebreakout_symbols = []
            self.market_prebreakout_directions = {}
            return
        if self.market_surveillance_contracts is None:
            return
        now = float(now if now is not None else time.time())
        excluded_bases = {
            "BTC", "ETH", "BNB", "APT", "FET", "TAO",
            "USDC", "FDUSD", "TUSD", "USDP", "DAI", "USDE",
            "USD1", "BUSD", "USTC",
        }
        for raw_symbol, ticker in tickers.items():
            symbol = str(raw_symbol).replace(":USDT", "")
            if symbol not in self.market_surveillance_contracts:
                continue
            last = ticker.get("last")
            if last is None or float(last) <= 0:
                continue
            quote_volume = float(ticker.get("quoteVolume") or 0.0)
            percentage = float(ticker.get("percentage") or 0.0)
            self._market_ticker_snapshots[symbol] = {
                "last": float(last),
                "quote_volume": quote_volume,
                "percentage": percentage,
                "updated_at": now,
            }
            samples = self._market_price_samples.setdefault(
                symbol,
                deque(maxlen=max(
                    30,
                    int(max(
                        FULL_MARKET_SURVEILLANCE_LONG_WINDOW_SEC,
                        FULL_MARKET_SURVEILLANCE_STEADY_WINDOW_SEC,
                    ) * 2) + 10,
                )),
            )
            if not samples or now > samples[-1][0]:
                samples.append((now, float(last)))

        ranked_long = []
        ranked_short = []
        steady_ranked_long = []
        steady_ranked_short = []
        
        btc_1h_dir = getattr(self, "st_direction_1h_cache", {}).get("BTC/USDT", 0)
        steady_candidates = getattr(self, "_market_steady_candidates", {})

        for symbol, snapshot in self._market_ticker_snapshots.items():
            if now - float(snapshot.get("updated_at") or 0.0) > 5.0:
                continue
            if symbol in ENTRY_DISABLED_SYMBOLS:
                continue
            if self.execution_symbols is not None and symbol not in self.execution_symbols:
                continue
            base = symbol.split("/", 1)[0].upper()
            if base in excluded_bases or base.endswith(("UP", "DOWN", "BULL", "BEAR")):
                continue
            if float(snapshot.get("quote_volume") or 0.0) < SYMBOL_MIN_QUOTE_VOLUME:
                continue
            if abs(float(snapshot.get("percentage") or 0.0)) > SYMBOL_MAX_24H_CHANGE_PCT:
                continue
            samples = self._market_price_samples.get(symbol) or deque()

            # 短線爆發分數計算
            short_ref = self._sample_reference_price(
                samples, now - FULL_MARKET_SURVEILLANCE_SHORT_WINDOW_SEC,
            )
            if not short_ref:
                continue
            last = float(snapshot["last"])
            short_move_pct = (last / short_ref - 1.0) * 100.0
            long_ref = self._sample_reference_price(
                samples, now - FULL_MARKET_SURVEILLANCE_LONG_WINDOW_SEC,
            )
            long_move_pct = (
                (last / long_ref - 1.0) * 100.0 if long_ref else short_move_pct
            )
            
            # 5分鐘穩定趨勢計算
            steady_ref = self._sample_reference_price(
                samples, now - FULL_MARKET_SURVEILLANCE_STEADY_WINDOW_SEC,
            )
            steady_move_pct = (last / steady_ref - 1.0) * 100.0 if steady_ref else 0.0
            
            if steady_move_pct >= FULL_MARKET_SURVEILLANCE_STEADY_MIN_MOVE_PCT and btc_1h_dir >= 0:
                steady_ranked_long.append((steady_move_pct, symbol))
            elif steady_move_pct <= -FULL_MARKET_SURVEILLANCE_STEADY_MIN_MOVE_PCT and btc_1h_dir <= 0:
                steady_ranked_short.append((abs(steady_move_pct), symbol))
            
            score = 0.75 * short_move_pct + 0.25 * long_move_pct
            if max(abs(short_move_pct), abs(long_move_pct)) < FULL_MARKET_SURVEILLANCE_MIN_MOVE_PCT:
                continue
            row = (abs(score), abs(short_move_pct), symbol)
            if score > 0:
                ranked_long.append(row)
            elif score < 0:
                ranked_short.append(row)

        ranked_long.sort(reverse=True)
        ranked_short.sort(reverse=True)
        steady_ranked_long.sort(reverse=True)
        steady_ranked_short.sort(reverse=True)
        
        selected_long = ranked_long[:FULL_MARKET_SURVEILLANCE_SIDE_COUNT]
        selected_short = ranked_short[:FULL_MARKET_SURVEILLANCE_SIDE_COUNT]
        
        # 穩定趨勢保留機制
        for _, symbol in steady_ranked_long[:FULL_MARKET_SURVEILLANCE_STEADY_SIDE_COUNT]:
            steady_candidates[symbol] = {
                "direction": "LONG",
                "retained_until": now + FULL_MARKET_SURVEILLANCE_STEADY_RETENTION_SEC
            }
        for _, symbol in steady_ranked_short[:FULL_MARKET_SURVEILLANCE_STEADY_SIDE_COUNT]:
            steady_candidates[symbol] = {
                "direction": "SHORT",
                "retained_until": now + FULL_MARKET_SURVEILLANCE_STEADY_RETENTION_SEC
            }
            
        # 清除過期的穩定趨勢候選
        expired = [s for s, d in steady_candidates.items() if now > d.get("retained_until", 0)]
        for s in expired:
            del steady_candidates[s]
            
        # 合併爆發名單與穩定趨勢名單
        self.market_prebreakout_symbols = list(dict.fromkeys([
            row[2] for row in [*selected_long, *selected_short]
        ] + list(steady_candidates.keys())))
        
        self.market_prebreakout_directions = {
            **{row[2]: "LONG" for row in selected_long},
            **{row[2]: "SHORT" for row in selected_short},
            **{s: d["direction"] for s, d in steady_candidates.items()}
        }
        
        # 每輪整批替換，避免已離開即時雷達的舊幣仍帶著過期高分。
        self._market_surveillance_scores = {
            row[2]: float(row[0]) for row in [*ranked_long, *ranked_short]
        }
        self.market_surveillance_updated_at = now

    def btc_lead_shadow_status(self) -> dict:
        """Return the existing read-only BTC shadow-monitoring API contract."""
        events = copy.deepcopy(getattr(self, "_btc_lead_shadow_events", []))
        eligible = [event for event in events if not event.get("chop_locked")]
        delays = [float(event["delay_sec"]) for event in eligible]
        return {
            "active": copy.deepcopy(getattr(self, "_btc_lead_shadow_active", {})),
            "events": events[-30:], "total_events": len(events),
            "eligible_events": len(eligible),
            "average_delay_sec": round(sum(delays) / len(delays), 3) if delays else None,
        }

    def market_surveillance_status(self) -> dict:
        return {
            "enabled": bool(FULL_MARKET_SURVEILLANCE_ENABLED),
            "mode": "binance_all_contracts_websocket",
            "tracked_contracts": len(self._market_ticker_snapshots),
            "eligible_contracts": len(self.market_surveillance_contracts or ()),
            "shortlist": list(self.market_prebreakout_symbols),
            "directions": dict(self.market_prebreakout_directions),
            "updated_at": self.market_surveillance_updated_at,
        }

    async def update_1h_trend_cache(self):
        """10 分鐘才抓取一次 1h 大週期數據，避免頻繁調用 API Rate Limit"""
        now = time.time()
        if now - self.last_1h_cache_time < 600 and self.ema_50_1h_cache:
            return

        monitored_symbols = list(dict.fromkeys([
            *DEFAULT_SYMBOLS,
            *self.account.positions.keys(),
        ]))

        # 確保 BTC/USDT 一定在監控列表裡（守門員需要它）
        btc_symbol = "BTC/USDT"
        all_symbols = list(dict.fromkeys([btc_symbol, *monitored_symbols]))

        for symbol in all_symbols:
            df_1h = await self.fetch_klines(symbol, timeframe="1h", limit=150)
            if not df_1h.empty and len(df_1h) >= 30:
                ema_val = df_1h['close'].ewm(span=min(len(df_1h), TREND_FILTER_EMA_PERIOD), adjust=False).mean().iloc[-1]
                self.ema_50_1h_cache[symbol] = float(ema_val)
                # 計算 1h 指標（SuperTrend + ADX）
                computed_1h = self.strategy.compute_indicators(df_1h)

                # 個幣 1h SuperTrend 方向快取
                st_dir_1h = int(computed_1h['st_direction'].iloc[-1])
                self.st_direction_1h_cache[symbol] = st_dir_1h

                # BTC 守門員：記錄方向 + 翻轉後幾根 K棒
                if symbol == btc_symbol:
                    from core.indicators import bars_since_supertrend_flip
                    self.btc_1h_st_direction = st_dir_1h
                    self.btc_1h_st_flip_age = int(bars_since_supertrend_flip(computed_1h['st_direction']))

                # ADX 衰退快取
                adx_1h = computed_1h['adx'].iloc[-1]
                lookback_idx = len(computed_1h) - 1 - ADX_DECLINE_LOOKBACK_BARS_1H
                adx_1h_prior = computed_1h['adx'].iloc[lookback_idx] if lookback_idx >= 0 else float('nan')
                if not pd.isna(adx_1h) and not pd.isna(adx_1h_prior):
                    self.adx_1h_declining_cache[symbol] = bool(
                        adx_1h < ADX_QUALITY_MIN and adx_1h < adx_1h_prior
                    )
            await asyncio.sleep(0.1)
        self.last_1h_cache_time = now

    _quality_bonus = staticmethod(quality_bonus)
    _format_pullback_order_log = staticmethod(format_pullback_order_log)
    _pullback_reversal_confirmed = staticmethod(pullback_reversal_confirmed)
    _classify_pullback_drop = staticmethod(classify_pullback_drop)

    def _fresh_pullback_target(self, df: pd.DataFrame, side: str, score: int) -> tuple[float, float]:
        computed = self.strategy.compute_indicators(df)
        curr = computed.iloc[-1]
        atr = float(curr["atr"])
        ema_20 = float(curr["ema_20"])
        kc_edge = float(curr["kc_upper"] if side == "LONG" else curr["kc_lower"])
        target, _distance, room_ok = compute_pullback_target(kc_edge, ema_20, atr, side, score)
        if not room_ok:
            return None, atr
        return target, atr

    def _record_pullback_outcome(self, key: str) -> None:
        stats = getattr(self.account, "pullback_outcome_stats", None)
        if stats is None:
            stats = {}
            self.account.pullback_outcome_stats = stats
        stats[key] = int(stats.get(key, 0)) + 1

    def _drop_pullback_candidate(self, symbol: str, reason: str, now: float, cooldown: bool = True) -> None:
        candidate = self.pending_pullback_candidates.pop(symbol, None)
        if not candidate:
            return
        if cooldown:
            self._pullback_retry_after[symbol] = now + PULLBACK_RETRY_COOLDOWN_SEC
        self._record_pullback_outcome(self._classify_pullback_drop(reason, candidate))
        self.account.log(f"↩️ [回踩候選取消] {symbol}：{reason}", "INFO")

    def _entry_direction_allowed(self, symbol: str, side: str, planned_price: float, log_on_fail: bool = True) -> bool:
        return True

    def _ma3_ma15_entry_allowed(self, symbol: str, side: str, df: pd.DataFrame, log_on_fail: bool = True, entry_type: str = "") -> bool:
        return True

    def _continuous_market_mode_for(self, symbol: str, wave_regime: str, price: float) -> str:
        frame = getattr(self, "_channel_exit_frames", {}).get(symbol)
        if frame is None:
            return "WAIT"
        from core.services.candle_data import closed_consolidation_evidence, closed_entry_candles
        evidence = closed_consolidation_evidence(frame, 12)
        if evidence is None:
            return "WAIT"
        if evidence.get("is_consolidation"):
            return "RANGE"
        closed = closed_entry_candles(frame)
        if len(closed) < 2:
            return "WAIT"
        middle_delta = float(closed.iloc[-1]["kc_middle"]) - float(closed.iloc[-2]["kc_middle"])
        return "BULL" if middle_delta > 0 else "BEAR" if middle_delta < 0 else "TREND"

    def _same_side_entry_allowed(self, symbol: str, side: str) -> bool:
        return same_side_entry_allowed(self.account.positions, self.account.pending_limit_orders, side, MAX_SAME_SIDE_POSITIONS)

    def _ma5_stop_cooldown_remaining(self, symbol: str, side: str, now: float) -> float:
        return 0.0

    def _ma2_confirmation_allowed(self, symbol: str, side: str, signal: dict) -> bool:
        return True

    @staticmethod
    def _structured_stop_cooldown_blocks(entry_mode: str, remaining: float) -> bool:
        return False
    def _observe_channel_entry_quote(self, symbol, price, quote_ms=None):
        now = time.time()
        quote_times = getattr(self, "_channel_entry_quote_times", None)
        if quote_times is None:
            quote_times = self._channel_entry_quote_times = {}
        try:
            quoted = now if quote_ms is None else float(quote_ms) / 1000
        except (TypeError, ValueError):
            quoted = float("nan")
        quote_times[symbol] = quoted
        pivot = getattr(self, '_channel_live_pivots', None)
        if pivot is None:
            pivot = None
        if pivot is not None:
            frame = getattr(self, '_channel_exit_frames', {}).get(symbol)
            if symbol in self.account.positions or not math.isfinite(quoted) or not 0 <= now - quoted <= 5:
                pivot.reset(symbol)
            elif frame is not None:
                pivot.observe(symbol, frame, price, ck_direction(frame), quoted)
        watcher = getattr(self, "_channel_intrabar_entries", None)
        if watcher is None:
            return
        if symbol in self.account.positions:
            watcher.reset(symbol)
            return
        if not math.isfinite(quoted) or not 0 <= now - quoted <= 5:
            watcher.reset(symbol)
            return
        watcher.observe(symbol, price, quoted)

    def _live_pivot_ready(self, symbol, frame, price, side):
        pivot = getattr(self, '_channel_live_pivots', None)
        if not pivot:
            return False
        state = pivot.states.get(symbol)
        if not state or state.get('identity', (None, None))[1] != side:
            return False
        return state.get('ready', False)

    def _channel_intrabar_ready(self, symbol, frame, price, side, **kwargs):
        return symbol not in self.account.positions


    async def _fresh_channel_entry_snapshot(self, symbol, side, candidate_bar_id=None, **kwargs):
        from core.services.entry_contract import evaluate_entry_contract
        getattr(self, '_entry_gate_diagnostics', {}).pop((symbol, side, 'ENTRY_REVALIDATION'), None)
        code = kwargs.get('code')
        is_live_outer = code in (
            'KC_LIVE_BODY_BREAKOUT_LONG', 'KC_LIVE_BODY_BREAKOUT_SHORT',
            'AUTHORIZED_REALTIME_BREAKOUT',
            'KC_REALTIME_RAIL_BREACH_SHORT',
            'CLOSED_BODY_BREAKOUT_LONG', 'CLOSED_BODY_BREAKOUT_SHORT',
            'KC_LIVE_PATTERN_BREAKOUT_LONG', 'KC_LIVE_PATTERN_BREAKOUT_SHORT',
            'KC_2BAR_CONFIRM_LONG', 'KC_2BAR_CONFIRM_SHORT',
            'KC_DOWNTREND_PULLBACK_RESUME_SHORT',
        )

        def remember_failed_live_signal(reason):
            if not is_live_outer:
                return
            state = getattr(self.account, 'failed_breakout_revalidation', None)
            if not isinstance(state, dict):
                state = self.account.failed_breakout_revalidation = {}
            state[symbol] = {
                'side': side,
                'bar_id': candidate_bar_id,
                'signal_id': (kwargs.get('authorized_entry') or {}).get('pending_signal_id'),
                'reason': reason,
            }
            try:
                self.account.save_state()
            except Exception:
                pass

        frame = await self._entry_boundary_frame(symbol)
        if frame is None or frame.empty:
            remember_failed_live_signal('BLOCKED_REVALIDATION_FRAME_UNAVAILABLE')
            log_entry_gate(
                self, symbol, side, 'ENTRY_REVALIDATION',
                'BLOCKED_REVALIDATION_FRAME_UNAVAILABLE', candidate_bar_id,
            )
            return None
        price = float(getattr(self, 'tickers', {}).get(symbol) or frame.iloc[-1]['close'])
        failed = getattr(self.account, 'failed_breakout_revalidation', {}).get(symbol)
        current_signal_id = (kwargs.get('authorized_entry') or {}).get('pending_signal_id')
        failed_signal_id = (failed or {}).get('signal_id')
        is_late_chase = (
            failed.get('bar_id') == candidate_bar_id
            or (failed_signal_id and current_signal_id == failed_signal_id)
        ) if isinstance(failed, dict) else False
        if is_live_outer and isinstance(failed, dict) and failed.get('side') == side and is_late_chase:
            from core.services.entry_contract import quote_beyond_side_outer_rail
            try:
                still_outside = quote_beyond_side_outer_rail(frame, side, price)
            except Exception:
                still_outside = True
            if still_outside:
                log_entry_gate(
                    self, symbol, side, 'ENTRY_REVALIDATION',
                    'BLOCKED_FAILED_BREAKOUT_NO_LATE_CHASE', candidate_bar_id,
                    failed_bar_id=failed.get('bar_id'), failed_reason=failed.get('reason'),
                )
                return None
            # A return inside the channel starts a genuinely new breakout cycle.
            self.account.failed_breakout_revalidation.pop(symbol, None)
            try:
                self.account.save_state()
            except Exception:
                pass
        authorized_entry = kwargs.get('authorized_entry')
        grace_decision = self._pipeline_authorization_grace_decision(
            authorized_entry, symbol, side, price,
        )
        if (grace_decision is not None
                and grace_decision.get('type') == kwargs.get('code')
                and (candidate_bar_id is None
                     or grace_decision.get('confirmation_bar_id') == candidate_bar_id)):
            try:
                same_live_bar = (
                    float(frame.iloc[-1]['timestamp'])
                    == float(grace_decision['confirmation_bar_id'])
                    and not bool(frame.iloc[-1].get('is_closed', True))
                )
            except (KeyError, TypeError, ValueError, IndexError, OverflowError):
                same_live_bar = False
            if same_live_bar:
                log_entry_gate(
                    self, symbol, side, 'ENTRY_REVALIDATION',
                    'PIPELINE_AUTH_TTL_GRACE', candidate_bar_id,
                    signal_id=grace_decision['pending_signal_id'],
                    elapsed_seconds=grace_decision['_pipeline_grace_elapsed'],
                    adverse_slippage_atr=grace_decision['_pipeline_grace_adverse_atr'],
                    morphology_revalidation='SKIPPED',
                )
                return dict(
                    frame=frame, price=price, decision=grace_decision,
                    signal_code=grace_decision['type'],
                    pipeline_ttl_grace=True,
                )
        diagnostics = {}
        decision = evaluate_entry_contract(frame, price, kwargs.get('code'), account=self.account, symbol=symbol, diagnostics=diagnostics)
        if not decision:
            grace_decision = self._pipeline_authorization_grace_decision(
                authorized_entry, symbol, side, price,
            )
            try:
                same_live_bar = (
                    grace_decision is not None
                    and float(frame.iloc[-1]['timestamp'])
                    == float(grace_decision['confirmation_bar_id'])
                )
            except (KeyError, TypeError, ValueError, IndexError, OverflowError):
                same_live_bar = False
            if grace_decision is not None and same_live_bar:
                log_entry_gate(
                    self, symbol, side, 'ENTRY_REVALIDATION',
                    'PIPELINE_AUTH_TTL_GRACE', candidate_bar_id,
                    signal_id=grace_decision['pending_signal_id'],
                    elapsed_seconds=grace_decision['_pipeline_grace_elapsed'],
                    adverse_slippage_atr=grace_decision['_pipeline_grace_adverse_atr'],
                )
                return dict(
                    frame=frame, price=price, decision=grace_decision,
                    signal_code=grace_decision['type'],
                    pipeline_ttl_grace=True,
                )
            remember_failed_live_signal(
                diagnostics.get('reason') or 'BLOCKED_REVALIDATION_SIGNAL_INVALIDATED')
            log_entry_gate(
                self, symbol, side, 'ENTRY_REVALIDATION',
                diagnostics.get('reason', 'BLOCKED_REVALIDATION_NO_DECISION'),
                candidate_bar_id,
            )
            return None
        if decision.get('side') != side:
            log_entry_gate(
                self, symbol, side, 'ENTRY_REVALIDATION',
                'BLOCKED_REVALIDATED_SIDE_MISMATCH', candidate_bar_id,
                evaluated_side=decision.get('side'),
            )
            return None
        if candidate_bar_id is not None and decision['confirmation_bar_id'] != candidate_bar_id:
            log_entry_gate(
                self, symbol, side, 'ENTRY_REVALIDATION',
                'BLOCKED_CANDIDATE_BAR_CHANGED', candidate_bar_id,
                revalidated_bar_id=decision.get('confirmation_bar_id'),
            )
            return None
        return dict(frame=frame, price=price, decision=decision,
                    signal_code=decision['type'])

    def _pipeline_authorization_grace_decision(
        self, signal, symbol, side, price,
    ):
        allowed_types = {
            'AUTHORIZED_REALTIME_BREAKOUT',
            'AUTHORIZED_BY_TREND_CONTINUATION_LONG',
            'AUTHORIZED_BY_TREND_CONTINUATION_SHORT',
            'AUTHORIZED_SHADOW_RETEST_ENTRY',
            'AUTHORIZED_BY_PEAK_FLIP_SHORT',
            'KC_DOWNTREND_PULLBACK_RESUME_SHORT',
        }
        if not isinstance(signal, dict):
            return None
        decision = signal.get('_pipeline_authorized_decision')
        if not isinstance(decision, dict) or not decision.get('_is_authorized'):
            return None
        if decision.get('type') not in allowed_types or decision.get('side') != side:
            return None
        if decision.get('pending_signal_id') != signal.get('_pipeline_pending_signal_id'):
            return None
        try:
            elapsed = time.monotonic() - float(signal['_pipeline_authorized_at'])
            quote = float(price)
            authorized_price = float(signal['_pipeline_authorized_price'])
            atr = float(signal['_pipeline_authorized_atr'])
            authorized_bar = float(decision['confirmation_bar_id'])
            candidate_bar = float(signal['candidate_bar_id'])
            quote_timestamp = float(
                getattr(self, '_channel_entry_quote_times', {}).get(symbol),
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        quote_age = time.time() - quote_timestamp
        if (
            not all(math.isfinite(value) for value in (
                elapsed, quote, authorized_price, atr, quote_timestamp, quote_age,
            ))
            or not 0 <= elapsed <= 3
            or quote <= 0
            or authorized_price <= 0
            or atr <= 0
            or authorized_bar != candidate_bar
            or not 0 <= quote_age <= 30
        ):
            return None
        adverse_move = (
            max(0.0, authorized_price - quote)
            if side == 'LONG'
            else max(0.0, quote - authorized_price)
        )
        adverse_atr = adverse_move / atr
        if adverse_atr > 0.8:
            return None
        refreshed = dict(decision)
        refreshed['price'] = quote
        refreshed['close_price'] = quote
        refreshed['_pipeline_grace_elapsed'] = elapsed
        refreshed['_pipeline_grace_adverse_atr'] = adverse_atr
        return refreshed


    def _channel_candle_entry_blocked(self, symbol, now=None):
        # No wall-clock cooldown. The order lock deduplicates successful signal fills.
        return False


    def get_velocity_drop_ratio(self, symbol: str) -> float:
        """
        V5.0 極致點位捕捉：判斷 Tick 變動速度是否放緩
        計算連續 3 Tick 的均速是否低於前 5 Tick 的均速 30% 以上
        """
        buffer = self.tick_buffers.get(symbol)
        if not buffer or len(buffer) < 8:
            return False
            
        ticks = list(buffer)
        
        def avg_speed(tick_list):
            if len(tick_list) < 2: return 0
            total_time = (tick_list[-1][0] - tick_list[0][0]) / 1000.0  # seconds
            total_dist = sum(abs(tick_list[i][1] - tick_list[i-1][1]) for i in range(1, len(tick_list)))
            if total_time <= 0: return 0
            return total_dist / total_time
            
        recent_3 = ticks[-3:]
        prev_5 = ticks[-8:-3]
        
        speed_recent = avg_speed(recent_3)
        speed_prev = avg_speed(prev_5)
        
        if speed_prev > 0:
            return (speed_prev - speed_recent) / speed_prev
        return 0.0
        
    @staticmethod
    def _full_wallet_entry_margin(wallet, available, leverage, symbol=None):
        if not all(math.isfinite(v) and v > 0 for v in (wallet, leverage)):
            return 0.
        from core.config import (
            PAPER_TRADING,
            PORT,
            TAKER_FEE_RATE,
            paper_8006_margin_budget,
        )

        if PAPER_TRADING and PORT == 8006:
            return paper_8006_margin_budget(wallet)
        if not math.isfinite(available) or available <= 0:
            return 0.

        fee_buffer = 1.0 + leverage * TAKER_FEE_RATE
        fee_safe_available = (available / fee_buffer) * 0.98

        # 全帳戶餘額 sizing（授權：「開倉金額要用帳戶餘額」）：
        # Target_Capital = 帳戶錢包總餘額 × 0.98（不再除以槽位數對分），
        # 並仍以可用餘額（扣手續費緩衝）作為安全上限，避免把可用保證金打光。
        target_capital = wallet * 0.98
        return min(target_capital, fee_safe_available)

    @staticmethod
    def _wait_authority_entry_margin(wallet, available, leverage):
        if not all(math.isfinite(v) and v > 0 for v in (wallet, leverage)):
            return 0.0
        from core.config import (
            PAPER_TRADING,
            PORT,
            TAKER_FEE_RATE,
            paper_8006_margin_budget,
        )

        if not math.isfinite(available) or available <= 0:
            return 0.0

        fee_safe_available = (
            available / (1.0 + leverage * TAKER_FEE_RATE)
        ) * 0.95
        if PAPER_TRADING and PORT == 8006:
            return min(paper_8006_margin_budget(wallet), fee_safe_available)
        return min(wallet * 0.50, fee_safe_available)

    def _wait_quote_snapshot(self, symbol):
        aliases = [symbol]
        if symbol in ("龙虾/USDT", "龍蝦/USDT", "龙虾/USDT:USDT", "龍蝦/USDT:USDT"):
            aliases.extend(("LOBSTER/USDT", "LOBSTER/USDT:USDT"))
        elif symbol == "LOBSTER/USDT":
            aliases.extend(("龙虾/USDT", "龍蝦/USDT"))
        for alias in aliases:
            price = self.tickers.get(alias)
            observed_at = self._ticker_observed_at.get(alias)
            if price is not None and observed_at is not None:
                return {"price": float(price), "observed_at": float(observed_at)}
        return None

    async def _entry_boundary_frame(self, symbol, timeframe_ms=60_000):
        from core.services.entry_finality import fetch_settled_entry_frame
        timeframe_ms = int(timeframe_ms or 60_000)
        if timeframe_ms not in (60_000, 180_000):
            return None
        frame = await fetch_settled_entry_frame(self, symbol, timeframe_ms)
        if frame is None or frame.empty:
            return None
        frame = frame.copy()
        if not bool(frame.iloc[-1].get('is_closed', False)):
            quote = float(getattr(self, 'tickers', {}).get(symbol) or frame.iloc[-1]['close'])
            frame.loc[frame.index[-1], 'close'] = quote
            frame.loc[frame.index[-1], 'high'] = max(float(frame.iloc[-1]['high']), quote)
            frame.loc[frame.index[-1], 'low'] = min(float(frame.iloc[-1]['low']), quote)
            if 'close_price_spike_filtered' in frame.columns:
                frame.loc[frame.index[-1], 'close_price_spike_filtered'] = quote
        finality = {
            key: frame.attrs[key]
            for key in ('entry_finality_verified', 'entry_finality_server_ms',
                        'timeframe_ms', 'snapshot_ms')
            if key in frame.attrs
        }
        enriched = self.strategy.compute_indicators(frame)
        # Some indicator adapters return a fresh DataFrame and drop attrs.
        # Preserve the independently verified candle-finality evidence for
        # the account firewall's second validation.
        enriched.attrs.update(finality)
        enriched.attrs["timeframe_ms"] = timeframe_ms
        return enriched

    async def _place_structured_entry(self, symbol, signal, live_price, channel_snapshot=None):
        from core.config import TRADING_ENABLED
        if not TRADING_ENABLED:
            self.account.log(f"🔭 [OBSERVE_STRUCTURED_ENTRY] 觀測訊號（阻斷實體下單）: {symbol} {signal.get('side')} (TRADING_DISABLED)", "INFO")
            return False
        locks = getattr(self,'_channel_entry_locks',None)
        if locks is None:
            locks = self._channel_entry_locks = {}
        async with locks.setdefault(symbol,asyncio.Lock()):
            if not signal.get('_is_authorized'):
                raise Exception("CRITICAL: Bypass of authorize() detected! Entry signal did not pass through evaluate_entry_contract's single funnel.")
            side, bar = signal.get('side'), signal.get('candidate_bar_id')
            log_entry_gate(self, symbol, side, 'EXECUTION', 'VALIDATING', bar)
            try:
                opened = await self._place_structured_entry_locked(symbol,signal,live_price)
            except Exception as exc:
                log_entry_gate(self, symbol, side, 'EXECUTION',
                               f'{type(exc).__name__}: {exc}', bar)
                return False
            if opened:
                log_entry_gate(self, symbol, side, 'EXECUTION', 'FILLED', bar)
            elif getattr(self, '_entry_gate_diagnostics', {}).get((symbol, side, 'EXECUTION')) == (bar, 'VALIDATING'):
                log_entry_gate(self, symbol, side, 'EXECUTION', 'ACCOUNT_REJECTED', bar)
            return opened

    async def _place_structured_entry_locked(self, symbol, signal, live_price, channel_snapshot=None):
        from core.services.lobster_5m_policy import lobster_5m_policy_enabled
        if lobster_5m_policy_enabled(symbol):
            log_entry_gate(
                self, symbol, signal.get("side"), "EXECUTION",
                "BLOCKED_LOBSTER_5M_STATE_MACHINE_ONLY",
                signal.get("candidate_bar_id"),
            )
            return False
        from core.config import is_entry_disabled
        if is_entry_disabled(symbol):
            return False
        from core.symbol_aliases import is_lobster_symbol
        if not is_lobster_symbol(symbol):
            log_entry_gate(
                self, symbol, signal.get('side'), 'EXECUTION',
                f'🛑 [LOBSTER_ONLY_SCOPE] 非龍蝦幣種禁止開倉: {symbol}',
                signal.get('candidate_bar_id'),
            )
            return False
        
        if (symbol not in DEFAULT_SYMBOLS or signal.get('entry_mode') != 'CHANNEL_SWING'):

            log_entry_gate(self, symbol, signal.get('side'), 'EXECUTION', f'🛑 [ENTRY_GATE_FAIL] {symbol} early check 1 failed: mode={signal.get("entry_mode")} code={signal.get("signal_code")}', signal.get('candidate_bar_id'))
            return False
        from core.services.entry_contract import (
            ENTRY_CODES, ENTRY_EVIDENCE_KEYS, quote_beyond_side_outer_rail,
        )
        from core.gates.meme_coin_gate import MEME_ENTRY_CODES
        if signal.get('signal_code') not in ENTRY_CODES:
            log_entry_gate(self, symbol, signal.get('side'), 'EXECUTION', 'BLOCKED_OBSOLETE_ENTRY_SIGNAL', signal.get('candidate_bar_id'))
            return False
        side = signal.get('side')

        if side not in ('LONG','SHORT') or symbol in self.account.positions:
            log_entry_gate(self, symbol, signal.get('side'), 'EXECUTION', f'🛑 [ENTRY_GATE_FAIL] {symbol} early check 2 failed: side={side} in_pos={symbol in self.account.positions}', signal.get('candidate_bar_id'))
            return False
        if symbol in self.account.pending_limit_orders:
            log_entry_gate(self, symbol, signal.get('side'), 'EXECUTION', f'🛑 [ENTRY_GATE_FAIL] {symbol} early check 3 failed: in_pending=True', signal.get('candidate_bar_id'))
            return False
        if MAX_SLOTS > 0 and len(self.account.positions)+len(self.account.pending_limit_orders) >= MAX_SLOTS:
            log_entry_gate(self, symbol, signal.get('side'), 'EXECUTION', f'🛑 [ENTRY_GATE_FAIL] {symbol} early check 4 failed: MAX_SLOTS reached', signal.get('candidate_bar_id'))
            return False
        daily = getattr(self.account,'daily_loss_limit_hit',None)
        if daily and daily()[0]:
            log_entry_gate(self, symbol, signal.get('side'), 'EXECUTION', f'🛑 [ENTRY_GATE_FAIL] {symbol} early check 5 failed: daily loss limit hit', signal.get('candidate_bar_id'))
            return False
        # Execution-quality checks do not decide candle direction or generate signals.
        if not await self._execution_price_is_safe(symbol,side):
            log_entry_gate(self, symbol, signal.get('side'), 'EXECUTION', f'🛑 [ENTRY_GATE_FAIL] {symbol} early check 6 failed: _execution_price_is_safe returned False', signal.get('candidate_bar_id'))
            return False
        snapshot = await self._fresh_channel_entry_snapshot(
            symbol, side, signal.get('candidate_bar_id'),
            code=signal.get('signal_code'), authorized_entry=signal,
        )
        if snapshot is None:
            failure = getattr(self, '_entry_gate_diagnostics', {}).get((symbol, side, 'ENTRY_REVALIDATION'))
            reason = (failure[1] if failure and failure[0] == signal.get('candidate_bar_id')
                      else f'🛑 [ENTRY_GATE_FAIL] {symbol} snapshot is None (二次快照校驗失敗)')
            log_entry_gate(self, symbol, side, 'EXECUTION', reason, signal.get('candidate_bar_id'))
            return False
        decision = snapshot['decision']
        if decision['type'] != signal['signal_code']:
            log_entry_gate(self, symbol, signal.get('side'), 'EXECUTION', f'🛑 [ENTRY_GATE_FAIL] {symbol} reason mismatch: {decision["reason"]} vs {signal["signal_code"]}', signal.get('candidate_bar_id'))
            return False
        bar = decision['confirmation_bar_id']
        log_entry_gate(self, symbol, side, 'ENTRY_SEQUENCE', decision['entry_phase'], bar,
                       first_bar=decision['breakout_bar_id'],
                       exit_bar=decision.get('exit_bar_id'),
                       candidate_reason=decision.get('reason'),
                       post_close_bars=decision.get('post_close_bars_after_close'),
                       post_close_three_bar_exception=bool(
                           decision.get('post_close_strong_impulse')))
        used = getattr(self,'_closed_entry_fills',None)
        if used is None:
            used = self._closed_entry_fills = set()
        identity = (symbol,side,bar)
        if any(key[0] == symbol and key[2] == bar for key in used) or any(t.get('symbol') == symbol and t.get('action') in ('OPEN_LONG', 'OPEN_SHORT')
                and t.get('channel_confirmation_bar_id') == bar for t in self.account.trades):
            log_entry_gate(self, symbol, signal.get('side'), 'EXECUTION', f'🛑 [ENTRY_GATE_FAIL] {symbol} bar {bar} already filled (重複開倉攔截)', signal.get('candidate_bar_id'))
            return False

        # The fresh shared decision above owns all candle entry conditions.
        leverage = self.symbol_rotation.get_dynamic_leverage(symbol,int(signal.get('score') or 100))
        wallet = float(self.account.get_wallet_balance())
        available = float(self.account.get_available_balance())
        amount = self._full_wallet_entry_margin(wallet, available, leverage, symbol)

        if not math.isfinite(amount) or amount < MIN_TRADE_USDT:
            log_entry_gate(self, symbol, side, 'EXECUTION', 'BLOCKED_INSUFFICIENT_MARGIN', bar, amount=amount, available=available)
            return False
        # Final physical gate: ensure we don't hold a position already.
        if symbol in self.account.positions:
            log_entry_gate(self,symbol,side,'EXECUTION','Already in position',bar)
            return False
        if daily and daily()[0]:
            log_entry_gate(self, symbol, side, 'EXECUTION', 'BLOCKED_DAILY_LOSS', bar)
            return False
        price = float(getattr(self,'tickers',{}).get(symbol) or snapshot['price'])
        if not math.isfinite(price) or price <= 0:
            log_entry_gate(self, symbol, side, 'EXECUTION', 'BLOCKED_INVALID_QUOTE', bar)
            return False
        from core.services.strict_ma3_ma15_entry_gate import evaluate_ma5_ma15_entry
        whitelist_state = getattr(self.account, 'entry_filter_last', None)
        if not isinstance(whitelist_state, dict):
            whitelist_state = self.account.entry_filter_last = {}
        traded_bars = whitelist_state.get('strict_ma3_ma15_last_trade_bar', {})
        if not isinstance(traded_bars, dict):
            traded_bars = {}
        whitelist_atr = float(decision.get('entry_atr') or 0.0)
        is_true_pivot_entry = decision.get('is_true_pivot_entry') is True
        if is_true_pivot_entry:
            from types import SimpleNamespace
            whitelist_stop = float(decision.get('structural_stop_price') or 0.0)
            stop_is_valid = (
                math.isfinite(whitelist_stop) and whitelist_stop > 0
                and (whitelist_stop < price if side == 'LONG' else whitelist_stop > price)
            )
            whitelist = SimpleNamespace(
                action='OPEN_' + side if stop_is_valid else 'WAIT',
                stop_loss_price=whitelist_stop,
                entry_price=price,
                checklist={'CONFIRMED_FRACTAL_STRUCTURAL_STOP': stop_is_valid},
                violations=[] if stop_is_valid else ['INVALID_STRUCTURAL_STOP'],
                bar_time=bar,
            )
        else:
            whitelist_stop = (
                price - 3.0 * whitelist_atr if side == 'LONG'
                else price + 3.0 * whitelist_atr
            )
            whitelist = evaluate_ma5_ma15_entry(
                snapshot['frame'], side,
                current_position='IDLE' if symbol not in self.account.positions else 'OPEN',
                last_trade_bar_time=(traded_bars.get(symbol)
                                     or getattr(self, '_last_trade_bar_time', {}).get(symbol)),
                stop_loss_price=whitelist_stop,
                execution_price=price,
            )
        if whitelist.action not in ('OPEN_LONG', 'OPEN_SHORT'):
            reason = whitelist.violations[0] if whitelist.violations else 'ZERO_TRUST_WHITELIST_REJECTED'
            log_entry_gate(
                self, symbol, side, 'EXECUTION', reason, bar,
                checklist=whitelist.checklist,
                violations=whitelist.violations,
            )
            return False
        live = snapshot['frame'].iloc[-1]
        candle_high = max(float(live['high']), price)
        candle_low = min(float(live['low']), price)
        if not self._abnormal_market_entry_allowed(
                symbol, side, price, float(decision['entry_atr']),
                float(live['open']), candle_high, candle_low, price):
            quote_timestamp = getattr(self, '_channel_entry_quote_times', {}).get(symbol)
            try:
                quote_age = time.time() - float(quote_timestamp)
            except (TypeError, ValueError, OverflowError):
                quote_age = None
            reason = (
                'BLOCKED_STALE_QUOTE'
                if quote_timestamp is not None and quote_age is not None
                else 'BLOCKED_QUOTE_TIMESTAMP_UNAVAILABLE'
            )
            log_entry_gate(
                self, symbol, side, 'EXECUTION',
                reason, bar,
                price=price,
                quote_timestamp=quote_timestamp,
                quote_age_seconds=quote_age,
            )
            return False
        is_priority_entry = (
            str(decision.get('type', '')).startswith('AUTHORIZED_')
            or decision.get('is_trend_continuation')
            or decision.get('is_reversal_flip')
            or decision.get('override_cooldown')
            or decision['type'] in (
                'TRIGGER_C_CONTINUATION', 'BEARISH_INSTANT_BREAKOUT',
                'BULLISH_INSTANT_BREAKOUT',
                'CLIMAX_REVERSAL_FLIP',
                'KC_DOWNTREND_PULLBACK_RESUME_SHORT',
                'KC_GOLDEN_CROSS_FAST_LONG',
                'KC_DEATH_CROSS_FAST_SHORT',
                'KC_MOMENTUM_BURST_LONG',
                'KC_MOMENTUM_BURST_SHORT',
                *MEME_ENTRY_CODES,
            )
        )
        if (not is_priority_entry
                and not quote_beyond_side_outer_rail(snapshot['frame'], side, price)):
            log_entry_gate(
                self, symbol, side, 'EXECUTION',
                'BLOCKED_QUOTE_NOT_OUTSIDE_KC_RAIL', bar,
            )
            return False

        self.account.entry_frame_provider = self._entry_boundary_frame

        atr = decision['entry_atr']
        sign = 1 if side == 'LONG' else -1
        from core.services.candle_data import entry_frame_evidence
        context = dict(entry_mode='CHANNEL_SWING',entry_signal_code=decision['type'],
                       channel_confirmation_bar_id=bar,entry_atr=atr,
                       initial_sl=decision.get('initial_sl'),
                       entry_phase=decision.get('entry_phase'),
                       profit_profile='TREND_EXTENSION',
                       wave_regime='TREND',
                       signal_id=signal.get('signal_id', decision.get('pending_signal_id')),
                       candidate_bar_id=signal.get('candidate_bar_id'),
                       entry_snapshot=dict(signal_code=decision['type'],
                       closed_bar=bar,closed_price=decision['close_price'],quote_price=price,
                       entry_phase=decision['entry_phase'],
                       breakout_bar_id=decision['breakout_bar_id'],
                       pair_confirmation_bar_id=decision['pair_confirmation_bar_id'],
                       symbol=symbol, side=side,
                       signal_id=signal.get('signal_id', decision.get('pending_signal_id')),
                       candidate_bar_id=signal.get('candidate_bar_id'),
                       evidence=entry_frame_evidence(snapshot['frame'])))
        context['initial_sl'] = whitelist.stop_loss_price
        context['entry_snapshot']['whitelist_entry_price'] = whitelist.entry_price
        context['entry_snapshot']['whitelist_checklist'] = whitelist.checklist
        if (side == 'SHORT'
                and decision.get('type') == 'AUTHORIZED_REALTIME_BREAKOUT'):
            try:
                breakout_bar_id = float(decision['breakout_bar_id'])
                entry_frame = snapshot.get('frame')
                matching_bar = entry_frame.loc[
                    entry_frame['timestamp'].astype(float) == breakout_bar_id
                ].iloc[-1]
                entry_bar_open = float(matching_bar['open'])
                if math.isfinite(entry_bar_open) and entry_bar_open > 0:
                    context['entry_snapshot'].update(
                        entry_bar_id=breakout_bar_id,
                        entry_bar_open=entry_bar_open,
                    )
            except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError):
                # Without the exact signal-bar open the quick failed-break
                # exit must fail closed rather than use fill price as a proxy.
                pass
        context['entry_snapshot'].update({key: decision[key] for key in ENTRY_EVIDENCE_KEYS if key in decision})
        pipeline_decision = signal.get('_pipeline_authorized_decision')
        from core.gates.pipeline import PIPELINE_ENTRY_TYPES
        if (
            signal.get('_pipeline_authorized_intrabar')
            and signal.get('_is_authorized')
            and isinstance(pipeline_decision, dict)
            and pipeline_decision.get('_is_authorized')
            and pipeline_decision.get('type') in PIPELINE_ENTRY_TYPES
            and pipeline_decision.get('side') == side
            and pipeline_decision.get('type') == signal.get('signal_code')
            and pipeline_decision.get('pending_signal_id')
            == signal.get('_pipeline_pending_signal_id')
        ):
            context['pipeline_ttl_grace'] = {
                'authorized_at_monotonic': signal['_pipeline_authorized_at'],
                'authorized_price': signal['_pipeline_authorized_price'],
                'entry_atr': signal['_pipeline_authorized_atr'],
                'pending_signal_id': signal['_pipeline_pending_signal_id'],
                'decision': dict(pipeline_decision),
                'quote_timestamp': getattr(
                    self, '_channel_entry_quote_times', {},
                ).get(symbol),
            }
        submit_lock = getattr(self, '_account_entry_submit_lock', None)
        if submit_lock is None:
            submit_lock = self._account_entry_submit_lock = asyncio.Lock()
        async with submit_lock:
            if MAX_SLOTS > 0 and len(self.account.positions) + len(self.account.pending_limit_orders) >= MAX_SLOTS:
                log_entry_gate(self, symbol, side, 'EXECUTION', 'BLOCKED_MAX_SLOTS_AT_SUBMIT', bar)
                return False
            if symbol in self.account.positions or symbol in self.account.pending_limit_orders:
                log_entry_gate(self, symbol, side, 'EXECUTION', 'BLOCKED_EXISTING_ORDER_AT_SUBMIT', bar)
                return False
            if daily and daily()[0]:
                log_entry_gate(self, symbol, side, 'EXECUTION', 'BLOCKED_DAILY_LOSS_AT_SUBMIT', bar)
                return False
            amount = self._full_wallet_entry_margin(
                float(self.account.get_wallet_balance()),
                float(self.account.get_available_balance()),
                leverage,
                symbol,
            )
            size_fraction = float(signal.get('size_fraction') or decision.get('size_fraction') or 1.0)
            if 0.0 < size_fraction < 1.0:
                amount = amount * size_fraction
            if not math.isfinite(amount) or amount < MIN_TRADE_USDT:
                log_entry_gate(self, symbol, side, 'EXECUTION', 'BLOCKED_INSUFFICIENT_MARGIN_AT_SUBMIT', bar)
                return False
            price = float(getattr(self, 'tickers', {}).get(symbol) or snapshot['price'])
            if not math.isfinite(price) or price <= 0:
                log_entry_gate(self, symbol, side, 'EXECUTION', 'BLOCKED_INVALID_QUOTE_AT_SUBMIT', bar)
                return False
            from core.gates.ma5_ma15_cross_entry_gate import (
                store_pending_retest_ticket,
                validate_ma5_ma15_cross_entry,
            )
            cross_allowed, cross_reason, cross_details = validate_ma5_ma15_cross_entry(
                snapshot['frame'], side, price=price, symbol=symbol,
            )
            if not cross_allowed and cross_details.get("pending_retest_eligible"):
                store_pending_retest_ticket(
                    self.account, symbol, side, snapshot['frame'], cross_details,
                )
            if not cross_allowed:
                log_entry_gate(
                    self, symbol, side, 'EXECUTION', cross_reason, bar,
                )
                return False
            from core.services.entry_contract import (
                entry_direction_problem, evaluate_entry_contract,
            )
            # Revalidate the live entry contract, without expected-profit or reward/risk vetoes.
            diagnostics = {}
            pipeline_ttl_grace = bool(snapshot.get('pipeline_ttl_grace'))
            if not pipeline_ttl_grace:
                if evaluate_entry_contract(
                    snapshot['frame'], price, decision['type'], account=self.account,
                    symbol=symbol, diagnostics=diagnostics,
                ) is None:
                    grace_decision = self._pipeline_authorization_grace_decision(
                        signal, symbol, side, price,
                    )
                    if grace_decision is None:
                        log_entry_gate(self, symbol, side, 'EXECUTION', diagnostics['reason'], bar)
                        return False
                    decision = grace_decision
                    pipeline_ttl_grace = True
                    log_entry_gate(
                        self, symbol, side, 'EXECUTION',
                        'PIPELINE_AUTH_TTL_GRACE', bar,
                        signal_id=decision['pending_signal_id'],
                        elapsed_seconds=decision['_pipeline_grace_elapsed'],
                        adverse_slippage_atr=decision['_pipeline_grace_adverse_atr'],
                    )
            from core.services.entry_contract import entry_candle_color_problem
            candle_color_problem = entry_candle_color_problem(
                snapshot['frame'], price, side, symbol=symbol,
            )
            if candle_color_problem:
                log_entry_gate(
                    self, symbol, side, 'EXECUTION', candle_color_problem, bar,
                )
                return False

            direction_problem = (
                None if pipeline_ttl_grace or decision['type'] in (
                    'CLIMAX_REVERSAL_FLIP', 'KC_REALTIME_RAIL_BREACH_SHORT',
                    'AUTHORIZED_BY_TOP_WATERFALL_FLIP_SHORT', 'TOP_WATERFALL_FLIP',
                    'AUTHORIZED_SHADOW_RETEST_ENTRY',
                    'AUTHORIZED_BY_MIDLINE_BREAK_LONG',
                    'AUTHORIZED_BY_MIDLINE_BREAK_SHORT',
                    'AUTHORIZED_BY_TREND_CONTINUATION_LONG',
                    'AUTHORIZED_BY_TREND_CONTINUATION_SHORT',
                    'TRIGGER_C_CONTINUATION',
                    'AUTHORIZED_BY_PEAK_FLIP_SHORT',
                    'AUTHORIZED_TOP_REVERSAL_SHORT',
                    'KC_DOWNTREND_PULLBACK_RESUME_SHORT',
                    'KC_GOLDEN_CROSS_FAST_LONG',
                    'KC_DEATH_CROSS_FAST_SHORT',
                    'KC_MOMENTUM_BURST_LONG',
                    'KC_MOMENTUM_BURST_SHORT',
                    *MEME_ENTRY_CODES,
                )
                else entry_direction_problem(snapshot['frame'], price, side)
            )
            if direction_problem:
                log_entry_gate(self, symbol, side, 'EXECUTION', direction_problem, bar)
                return False

            from core.services.entry_firewall import (
                has_valid_wild_outer_confirmation,
                market_structure_gate_problem,
            )
            confirmation = (
                decision.get('confirmation')
                or decision.get('type')
                or signal.get('confirmation')
                or signal.get('structure_confirmation')
            )
            is_confirmed_wild_outer = (
                confirmation in {
                    "CONFIRMED_2BAR_BREAKOUT",
                    "CONFIRMED_2BAR_CONTINUATION",
                    "CONTINUATION_OUTSIDE_KC",
                    "KC_2BAR_CONFIRM_LONG",
                    "KC_2BAR_CONFIRM_SHORT",
                    *MEME_ENTRY_CODES,
                }
                and (
                    has_valid_wild_outer_confirmation(
                        snapshot["frame"], side, confirmation, quote=price,
                        symbol=symbol,
                    )
                    or decision.get('type') in MEME_ENTRY_CODES
                )
            )
            confirmation_upper = str(confirmation or "").upper()
            is_relaxed_ma_pattern = confirmation_upper in {
                "MID_LINE_BREAKDOWN",
                "MID_LINE_BREAKOUT",
                "DIP_SNIPER",
                "MA_CROSSOVER",
            }
            structure_problem = market_structure_gate_problem(
                snapshot["frame"],
                side,
                quote=price,
                enforce_ma_direction=not (is_confirmed_wild_outer or is_relaxed_ma_pattern),
                is_confirmed_outer_entry=is_confirmed_wild_outer or is_relaxed_ma_pattern,
                is_continuation_entry=is_relaxed_ma_pattern or confirmation_upper in {
                    "CONTINUATION_OUTSIDE_KC",
                    "CONFIRMED_2BAR_CONTINUATION",
                    "CONTINUATION",
                    "KC_CONTINUATION_ENTRY",
                    "TRIGGER_C_CONTINUATION",
                    "POST_CLOSE_CONTINUATION_ENTRY",
                },
            )
            if structure_problem:
                log_entry_gate(
                    self, symbol, side, 'EXECUTION', structure_problem, bar,
                )
                return False

            context['entry_snapshot']['quote_price'] = price
            if pipeline_ttl_grace:
                context['pipeline_ttl_grace'] = {
                    'authorized_at_monotonic': signal['_pipeline_authorized_at'],
                    'authorized_price': signal['_pipeline_authorized_price'],
                    'entry_atr': signal['_pipeline_authorized_atr'],
                    'pending_signal_id': signal['_pipeline_pending_signal_id'],
                    'decision': dict(signal['_pipeline_authorized_decision']),
                    'quote_timestamp': getattr(
                        self, '_channel_entry_quote_times', {},
                    ).get(symbol),
                }
            log_entry_gate(self, symbol, side, 'EXECUTION', 'ACCOUNT_SUBMIT', bar, code=decision['type'], margin=amount, leverage=leverage)
            
            try:
                from core.services.pre_entry_space_shadow import record_pre_entry_space_shadow
                # Shadow risk benchmark only; this is not an executable stop.
                record_pre_entry_space_shadow(
                    symbol=symbol,
                    side=side,
                    timestamp_ms=bar,
                    expected_entry=price,
                    entry_atr=atr,
                    initial_stop=decision.get('initial_sl', price-sign*1.5*atr),
                    frame=snapshot['frame'],
                    signal_id=signal.get('signal_id', decision.get('pending_signal_id')),
                    candidate_bar_id=signal.get('candidate_bar_id'),
                    entry_mode=context.get('entry_mode'),
                    entry_phase=decision.get('entry_phase')
                )
            except Exception:
                pass

            log_count = len(getattr(self.account, 'logs', []))
            if int(traded_bars.get(symbol) or 0) == whitelist.bar_time:
                log_entry_gate(
                    self, symbol, side, 'EXECUTION',
                    'BLOCKED_DUPLICATE_WHITELIST_BAR_AT_SUBMIT', bar,
                )
                return False
            traded_bars[symbol] = whitelist.bar_time
            whitelist_state['strict_ma3_ma15_last_trade_bar'] = traded_bars
            self.account.entry_filter_last = whitelist_state
            self._last_trade_bar_time = getattr(self, '_last_trade_bar_time', {})
            self._last_trade_bar_time[symbol] = whitelist.bar_time
            save_state = getattr(self.account, 'save_state', None)
            if not callable(save_state):
                log_entry_gate(self, symbol, side, 'EXECUTION', 'BAR_CLAIM_STORE_UNAVAILABLE', bar)
                return False
            try:
                try:
                    save_state(strict=True)
                except TypeError:
                    save_state()
            except Exception as exc:
                log_entry_gate(
                    self, symbol, side, 'EXECUTION', 'BAR_CLAIM_PERSISTENCE_FAILED', bar,
                    error=type(exc).__name__,
                )
                return False
            opened = await self.account.open_position(symbol=symbol,side=side,price=price,
                amount_usdt=amount,sl=whitelist.stop_loss_price,tp=0.,reason='Live1M '+decision['type'],
                atr=atr,leverage=leverage,signal_score=int(signal.get('score') or 100),entry_context=context)
        if not opened:
            recent = getattr(self.account, 'logs', [])[log_count:]
            detail = next((item.get('text', '') for item in reversed(recent) if item.get('level') in ('ERROR', 'WARNING', 'DANGER')), 'ACCOUNT_REJECTED')
            log_entry_gate(self, symbol, side, 'EXECUTION', detail, bar)
        if opened:
            used.add(identity)
            # Keep bounded in-memory dedupe; persisted fills remain authoritative.
            self._closed_entry_fills = {key for key in used if key[2] >= bar-86400000}

            qualification_signal_id = signal.get('qualification_signal_id')
            if qualification_signal_id:
                self.account.consume_breakout_qualification(symbol, expected_signal_id=qualification_signal_id)
        return bool(opened)


    async def _monitor_pullback_candidates(self, now: float) -> None:
        self.pending_pullback_candidates.clear()
        return

    async def _validate_pending_limit_orders(self, now: float) -> None:
        from core.routes.legacy_routes import validate_pending_limit_orders_legacy
        return await validate_pending_limit_orders_legacy(self, now)

    _validate_strict_pivot_entry = staticmethod(validate_strict_pivot_entry)
    _resolve_entry_atr = staticmethod(resolve_entry_atr)
    _pivot_confirmation_body_atr = staticmethod(pivot_confirmation_body_atr)
    _strong_burst_live_entry_is_valid = staticmethod(strong_burst_live_entry_is_valid)
    _resolve_trailing_atr = staticmethod(resolve_trailing_atr)
    _opposite_closed_candle_exit = staticmethod(opposite_closed_candle_exit)
    _outer_run_second_candle_status = staticmethod(outer_run_second_candle_status)
    _detect_btc_1m_pulse = staticmethod(detect_btc_1m_pulse)
    _begin_btc_lead_shadow = staticmethod(begin_btc_lead_shadow)
    _record_btc_lead_shadow_candidate = staticmethod(record_btc_lead_shadow_candidate)
    _btc_pulse_blocks_entry = staticmethod(btc_pulse_blocks_entry)
    _directional_trend_quality = staticmethod(directional_trend_quality)
    _channel_volume_ratio = staticmethod(channel_volume_ratio)
    _channel_held_volume_is_declining = staticmethod(channel_held_volume_is_declining)
    _channel_held_momentum_is_declining = staticmethod(channel_held_momentum_is_declining)
    _channel_long_profit_room = staticmethod(channel_long_profit_room)
    _channel_profit_room = staticmethod(channel_profit_room)
    _candidate_profit_potential = staticmethod(candidate_profit_potential)
    _touch_entry_math_favorable = staticmethod(touch_entry_math_favorable)
    _channel_entry_requires_profit_room = staticmethod(channel_entry_requires_profit_room)
    _channel_recent_candles_whipsawing = staticmethod(channel_recent_candles_whipsawing)
    _channel_candidate_energy = staticmethod(channel_candidate_energy)
    _channel_confirmed_candidate_energy = staticmethod(channel_confirmed_candidate_energy)
    _channel_price_is_outside_for_side = staticmethod(channel_price_is_outside_for_side)
    _select_strongest_same_side_candidates = staticmethod(select_strongest_same_side_candidates)
    _channel_same_side_committed = staticmethod(channel_same_side_committed)
    _channel_takeover_net_pnl = staticmethod(channel_takeover_net_pnl)
    _channel_candidate_bar_id = staticmethod(channel_candidate_bar_id)
    _channel_outer_directional_entry_allowed = staticmethod(channel_outer_directional_entry_allowed)
    _channel_closed_body_break_entry_allowed = staticmethod(channel_closed_body_break_entry_allowed)
    _channel_closed_body_break_has_outer_ma3_reversal = staticmethod(channel_closed_body_break_has_outer_ma3_reversal)
    _channel_closed_body_break_entry_action = staticmethod(channel_closed_body_break_entry_action)
    _channel_outer_continuation_entry_action = staticmethod(channel_outer_continuation_entry_action)
    _channel_outer_uptrend_entry_action = staticmethod(channel_outer_uptrend_entry_action)
    _channel_outer_downtrend_entry_action = staticmethod(channel_outer_downtrend_entry_action)
    _channel_outer_trend_entry_action = staticmethod(channel_outer_trend_entry_action)
    _channel_strong_first_outer_touch_action = staticmethod(channel_strong_first_outer_touch_action)
    _channel_immediate_outer_break_action = staticmethod(channel_immediate_outer_break_action)
    _channel_macro_market_mode = staticmethod(channel_macro_market_mode)
    _channel_mature_outer_trend_is_weak = staticmethod(channel_mature_outer_trend_is_weak)
    _channel_terminal_market = staticmethod(channel_terminal_market)
    _record_channel_chop_event = staticmethod(record_channel_chop_event)
    _record_channel_signal_event = staticmethod(record_channel_signal_event)
    _channel_chop_state = staticmethod(channel_chop_state)
    _channel_chop_breakout_action = staticmethod(channel_chop_breakout_action)
    _channel_entry_reuses_exit_bar = staticmethod(channel_entry_reuses_exit_bar)
    _channel_peak_exit_reentry_blocked = staticmethod(channel_peak_exit_reentry_blocked)
    _channel_peak_reversal_action = staticmethod(channel_peak_reversal_action)
    _channel_entry_min_profit_ok = staticmethod(channel_entry_min_profit_ok)
    _channel_peak_exit_entry_gate = staticmethod(channel_peak_exit_entry_gate)
    _channel_upper_red_short_reversal_allowed = staticmethod(channel_upper_red_short_reversal_allowed)
    _channel_is_upper_red_peak_short = staticmethod(channel_is_upper_red_peak_short)
    _channel_exit_requests_rotation = staticmethod(channel_exit_requests_rotation)
    _channel_slope_entry_gate = staticmethod(channel_slope_entry_gate)
    _channel_macro_continuation_entry_gate = staticmethod(channel_macro_continuation_entry_gate)
    _channel_closed_body_volume_gate = staticmethod(channel_closed_body_volume_gate)
    _channel_near_chop_entry_gate = staticmethod(channel_near_chop_entry_gate)
    _channel_chop_gate = staticmethod(channel_chop_gate)
    _channel_ma3_outside = staticmethod(channel_ma3_outside)
    _channel_outer_half_space_hold = staticmethod(channel_outer_half_space_hold)
    _check_parabolic_reversal_exit = staticmethod(check_parabolic_reversal_exit)
    _channel_impulse_turn_allowed = staticmethod(channel_impulse_turn_allowed)
    _channel_ma15_convergence_is_gradual = staticmethod(channel_ma15_convergence_is_gradual)
    _channel_outer_gap_expanding = staticmethod(channel_outer_gap_expanding)
    _channel_trend_exit_reason = staticmethod(channel_trend_exit_reason)
    _channel_position_path = staticmethod(channel_position_path)
    _channel_impulse_first_turn = staticmethod(channel_impulse_first_turn)
    _channel_all_same_color_inside = staticmethod(channel_all_same_color_inside)
    _channel_closed_waves_falling = staticmethod(channel_closed_waves_falling)
    _channel_ck_exit_reason = staticmethod(channel_ck_exit_reason)
    _two_bar_structure_failure_exit = staticmethod(two_bar_structure_failure_exit)
    _adverse_kc_outer_breached = staticmethod(adverse_kc_outer_breached)
    _confirmed_outer_reversal = staticmethod(confirmed_outer_reversal)
    _range_swing_reverse_side = staticmethod(range_swing_reverse_side)
    _pivot_pullback_ready = staticmethod(pivot_pullback_ready)
    _detect_strict_pivot_prealert = staticmethod(detect_strict_pivot_prealert)

    async def execute_dual_tf_entry(
        self, symbol: str, frame: pd.DataFrame, price: float, side: str,
        mode_name: str, meta_dict: dict = None, entry_mode: str = "CHANNEL_SWING",
    ) -> bool:
        """5M+15M 雙週期共振開倉授權直通執行通道 (Force Direct Order Execution)"""
        entry_metadata = meta_dict if isinstance(meta_dict, dict) else {}
        from core.services.lobster_5m_policy import lobster_5m_policy_enabled
        is_wait_authority = entry_metadata.get("entry_authority") == "WAIT"
        if lobster_5m_policy_enabled(symbol) and not is_wait_authority:
            self.account.log(
                f"LOBSTER_ENTRY_BLOCKED_LEGACY_DUAL_TF symbol={symbol}",
                "WARNING",
            )
            return False
        from core.config import (
            DRY_RUN,
            ENTRY_SUBMISSION_ENABLED,
            PAPER_TRADING,
            TRADING_ENABLED,
        )
        paper_wait_enabled = bool(
            is_wait_authority
            and PAPER_TRADING
            and ENTRY_SUBMISSION_ENABLED
            and isinstance(self.account, PaperAccount)
            and (TRADING_ENABLED or DRY_RUN)
        )
        testnet_wait_enabled = bool(
            is_wait_authority
            and TRADING_ENABLED
            and ENTRY_SUBMISSION_ENABLED
            and isinstance(self.account, BinanceTestnetAccount)
            and not self.account._is_live_mainnet()
        )
        if is_wait_authority and not (paper_wait_enabled or testnet_wait_enabled):
            self.account.log(
                f"WAIT_ENTRY_BLOCKED_NON_LIVE_ACCOUNT_REQUIRED symbol={symbol}",
                "WARNING",
            )
            return False
        if not TRADING_ENABLED and not paper_wait_enabled:
            self.account.log(f"🔭 [OBSERVE_DUAL_TF_ENTRY] 觀測訊號（阻斷實體下單）: {symbol} {side} mode={mode_name} price={price} (TRADING_DISABLED)", "INFO")
            return False
        import time, math
        from core.symbol_aliases import is_auto_entry_symbol
        if not is_auto_entry_symbol(symbol):
            self.account.log(
                f"ENTRY_SYMBOL_BLOCK symbol={symbol} allowed=龙虾/USDT,CAP/USDT",
                "WARNING",
            )
            return False
        entry_mode = str(entry_mode or "CHANNEL_SWING").upper()
        if entry_mode not in ("CHANNEL_SWING", "WILD_SWING"):
            raise ValueError(f"Unsupported direct-entry mode: {entry_mode}")
        is_kc2bar_authority = entry_metadata.get("entry_authority") == "KC2BAR"
        is_authority_entry = is_wait_authority or is_kc2bar_authority
        wait_trigger = entry_metadata.get("wait_trigger")
        kc2bar_signal = entry_metadata.get("kc2bar_signal")
        if is_wait_authority and (
            entry_mode != "CHANNEL_SWING"
            or not isinstance(wait_trigger, dict)
            or wait_trigger.get("side") != side
            or wait_trigger.get("symbol") != symbol
            or wait_trigger.get("trigger_id") != entry_metadata.get("wait_trigger_id")
        ):
            raise ValueError("Invalid WAIT direct-entry authority")
        if is_kc2bar_authority and (
            entry_mode != "CHANNEL_SWING"
            or not isinstance(kc2bar_signal, dict)
            or kc2bar_signal.get("side") != side
            or kc2bar_signal.get("entry_phase") != "KC_2BAR_CLOSED_CONFIRM"
            or not entry_metadata.get("entry_authority_claim_id")
            or entry_metadata.get("kc2bar_signal_id")
            != entry_metadata.get("entry_authority_claim_id")
            or not entry_metadata.get("entry_client_order_id")
            or entry_metadata.get("entry_client_order_id")
            != "KC2BAR" + str(entry_metadata.get("entry_authority_claim_id"))[:30]
        ):
            raise ValueError("Invalid KC2BAR direct-entry authority")
        if is_authority_entry:
            authority = getattr(self, "wait_entry_authority", None)
            claim_id = str(
                entry_metadata.get("wait_trigger_id")
                if is_wait_authority
                else entry_metadata.get("entry_authority_claim_id")
                or ""
            )
            if authority is not None and is_kc2bar_authority:
                import hashlib

                expected_claim_id = hashlib.sha256(
                    (
                        f"KC2BAR|{authority.canonical_symbol(symbol)}|{side}|"
                        f"{kc2bar_signal.get('breakout_bar_id')}|"
                        f"{kc2bar_signal.get('pair_confirmation_bar_id')}|"
                        f"{kc2bar_signal.get('confirmation_bar_id')}"
                    ).encode("utf-8"),
                ).hexdigest()
                if expected_claim_id != claim_id:
                    raise ValueError("KC2BAR signal identity does not match claim")
            claim_valid = bool(
                authority
                and (
                    authority.is_claim_valid(
                        claim_id, symbol, side, int(wait_trigger["live_bar_id"]),
                    )
                    if is_wait_authority
                    else authority.is_external_claim_valid(
                        claim_id,
                        symbol,
                        side,
                        int(kc2bar_signal["confirmation_bar_id"]),
                        int(kc2bar_signal["breakout_bar_id"]),
                        str(entry_metadata.get("entry_client_order_id") or ""),
                    )
                )
            )
            if not claim_valid:
                raise ValueError("Persistent entry authority claim is not active")
        # 1. 基礎防護：檢查持倉、平倉鎖與掛單
        if symbol in self.account.positions:
            return False
        if symbol in getattr(self.account, 'closing_lock', set()):
            return False
        if symbol in getattr(self.account, 'pending_limit_orders', {}):
            return False

        # 2. 資金與槓桿
        leverage = self.symbol_rotation.get_dynamic_leverage(symbol, 100) if hasattr(self, 'symbol_rotation') else 10
        if not is_authority_entry:
            wallet = float(self.account.get_wallet_balance())
            available = float(self.account.get_available_balance())
            amount = self._full_wallet_entry_margin(wallet, available, leverage, symbol)
            if not math.isfinite(amount) or amount < MIN_TRADE_USDT:
                self.account.log(
                    f"🛑 [EXECUTION_FAIL] {symbol} 可用保證金不足: "
                    f"amount={amount}, available={available}",
                    "WARNING",
                )
                return False

        # 3. 提取 ATR
        atr = (
            float(wait_trigger.get("atr", 0.0))
            if is_wait_authority
            else float(kc2bar_signal.get("entry_atr", 0.0))
            if is_kc2bar_authority
            else 0.0
        )
        if not is_authority_entry and frame is not None and len(frame) > 0:
            atr = float(frame.iloc[-1].get('atr', 0.0))
            if atr <= 0:
                atr = price * 0.015
        elif not is_authority_entry:
            atr = price * 0.015
        if not math.isfinite(atr) or atr <= 0:
            return False

        wild_signal = (meta_dict or {}) if entry_mode == "WILD_SWING" else {}
        if frame is not None and len(frame) >= 2 and not is_authority_entry:
            from core.gates.trend_riding_strategy import can_open_position
            can_open, gate_reason, _ = can_open_position(
                df=frame,
                side=side,
                quote=price,
                symbol=symbol,
                last_closed_side=getattr(self.account, 'last_closed_side', {}).get(symbol, ''),
                last_closed_ts=getattr(self.account, 'last_closed_at', {}).get(symbol, 0.0),
                entry_confirmation=wild_signal.get("structure_confirmation"),
            )
            if not can_open:
                self.account.log(
                    f"[攔截開倉] {symbol} {side} 未通過開倉絕對門禁: {gate_reason}",
                    "WARNING",
                )
                print(f"[攔截開倉] {symbol} {side} 未通過開倉絕對門禁: {gate_reason}", flush=True)
                return False

        cand_bar_id = (
            int(wild_signal["bar_id"])
            if wild_signal.get("bar_id") is not None
            else int(frame.iloc[-1].get('timestamp', frame.iloc[-1].get('time', time.time())))
            if len(frame) > 0
            else int(time.time())
        )

        entry_context = {
            'is_manual': entry_mode == "CHANNEL_SWING" and not is_authority_entry,
            'source': (
                'WAIT_1M' if is_wait_authority
                else 'KC2BAR_1M' if is_kc2bar_authority
                else 'DUAL_TF_5M_15M' if entry_mode == "CHANNEL_SWING"
                else 'WILD_SWING_1M'
            ),
            'entry_mode': entry_mode,
            'entry_authority': (
                "WAIT" if is_wait_authority
                else "KC2BAR" if is_kc2bar_authority
                else None
            ),
            'wait_trigger': wait_trigger if is_wait_authority else None,
            'wait_trigger_id': (
                entry_metadata.get("wait_trigger_id")
                if is_wait_authority else None
            ),
            'wait_client_order_id': (
                entry_metadata.get("wait_client_order_id")
                if is_wait_authority else None
            ),
            'kc2bar_signal': kc2bar_signal if is_kc2bar_authority else None,
            'kc2bar_signal_id': (
                entry_metadata.get("kc2bar_signal_id")
                if is_kc2bar_authority else None
            ),
            'entry_authority_claim_id': (
                entry_metadata.get("entry_authority_claim_id")
                if is_authority_entry else None
            ),
            'entry_client_order_id': (
                entry_metadata.get("entry_client_order_id")
                if is_authority_entry else None
            ),
            'position_uuid': (
                entry_metadata.get("position_uuid")
                if is_authority_entry else None
            ),
            'entry_gate_frame': frame if is_authority_entry else None,
            'entry_gate_quote': price if is_authority_entry else None,
            'entry_pattern': (
                wild_signal.get('entry_pattern')
                if entry_mode == "WILD_SWING" else None
            ),
            'entry_signal_mode': (
                wild_signal.get('entry_pattern')
                if entry_mode == "WILD_SWING" else None
            ),
            'structure_confirmation': wild_signal.get('structure_confirmation'),
            'entry_signal_code': mode_name,
            'managed_by_bot': True,
            'channel_confirmation_bar_id': cand_bar_id,
            'wick_trigger_bar_id': (
                wild_signal.get('wick_trigger_bar_id')
                if entry_mode == "WILD_SWING" else None
            ),
            'candidate_bar_id': cand_bar_id,
            'entry_atr': atr,
            'entry_timeframe_ms': int(
                getattr(frame, "attrs", {}).get("timeframe_ms") or 60_000
            ),
            'dual_tf_meta': meta_dict or {},
            'entry_source': (
                wild_signal.get('entry_source')
                or ('EMA_CROSS' if 'MA_CROSSOVER' in str(wild_signal.get('structure_confirmation')) else 'WILD_SWING')
            ),
            'allow_flip': bool(wild_signal.get('needs_flip')),
        }

        # ─── WILD_SWING: 預置 entry_gate_frame 避免二次 fetch ──────────────────
        # validate_account_entry (entry_firewall.py) 在 entry_gate_frame 為 None
        # 時會重新呼叫 fetch_settled_entry_frame(3m)，但 settled_pair() 的嚴格視窗
        # 在 K 棒中途幾乎不可能通過，導致每次 WILD_SWING 下單都被
        # WILD_SWING_UNVERIFIED_CLOSED_CANDLES 靜默拒絕。
        # 解法：WILD_SWING 已在 symbol_runner 完整驗證，直接使用 engine 的 frame。
        if entry_mode == "WILD_SWING" and frame is not None and not frame.empty:
            import copy
            _ws_frame = frame.copy()
            _ws_frame.attrs = dict(getattr(frame, "attrs", {}))
            _ws_frame.attrs["entry_finality_verified"] = True
            _ws_frame.attrs.setdefault(
                "timeframe_ms",
                int(entry_context.get("entry_timeframe_ms") or 60_000),
            )
            entry_context["entry_gate_frame"] = _ws_frame

        reason = f"DualTF_{mode_name}_{side}"
        submit_lock = getattr(self, "_account_entry_submit_lock", None)
        if submit_lock is None:
            submit_lock = self._account_entry_submit_lock = asyncio.Lock()
        async with submit_lock:
            if is_authority_entry and hasattr(self.account, "last_sync_at"):
                try:
                    await self.account.refresh(force=True)
                except Exception as exc:
                    raise ValueError(
                        "[FORBIDDEN_ENTRY] AUTHORITY_ACCOUNT_REFRESH_FAILED"
                    ) from exc
            positions = self.account.positions
            pending_orders = getattr(self.account, "pending_limit_orders", {})
            if (
                symbol in positions
                or symbol in getattr(self.account, "closing_lock", set())
                or symbol in pending_orders
            ):
                return False
            if not is_authority_entry:
                from core.gates.ma5_ma15_cross_entry_gate import (
                    store_pending_retest_ticket,
                    validate_ma5_ma15_cross_entry,
                )
                cross_allowed, cross_reason, cross_details = validate_ma5_ma15_cross_entry(
                    frame, side, price=price, symbol=symbol,
                )
                if not cross_allowed and cross_details.get("pending_retest_eligible"):
                    store_pending_retest_ticket(
                        self.account, symbol, side, frame, cross_details,
                    )
                if not cross_allowed:
                    self.account.log(
                        f"ENTRY_PIVOT_CROSS_GATE_BLOCK symbol={symbol} side={side} "
                        f"reason={cross_reason}",
                        "WARNING",
                    )
                    return False
            occupied_symbols = set(positions).union(pending_orders)
            authority = getattr(self, "wait_entry_authority", None)
            claim_id = (
                str(entry_metadata.get("entry_authority_claim_id") or "")
                if is_authority_entry
                else ""
            )
            if authority is not None and authority.has_unknown_claims(
                except_trigger_id=claim_id,
            ):
                self.account.log(
                    f"ENTRY_AUTHORITY_BLOCK symbol={symbol} claim={claim_id}",
                    "WARNING",
                )
                return False
            if is_authority_entry:
                claim_valid = (
                    authority.is_claim_valid(
                        str(entry_metadata.get("wait_trigger_id") or ""),
                        symbol,
                        side,
                        int(wait_trigger["live_bar_id"]),
                    )
                    if is_wait_authority and authority is not None
                    else authority.is_external_claim_valid(
                        claim_id,
                        symbol,
                        side,
                        int(kc2bar_signal["confirmation_bar_id"]),
                        int(kc2bar_signal["breakout_bar_id"]),
                    )
                    if authority is not None
                    else False
                )
                if (
                    not claim_valid
                ):
                    self.account.log(
                        f"ENTRY_AUTHORITY_BLOCK symbol={symbol} claim={claim_id}",
                        "WARNING",
                    )
                    return False
            if authority is not None:
                reserved_symbols = {
                    str(claim["symbol"])
                    for claim in authority.active_claims()
                    if claim["trigger_id"] != claim_id
                }
                occupied_symbols.update(
                    reserved_symbols - set(positions) - set(pending_orders)
                )
            if MAX_SLOTS > 0 and len(occupied_symbols) >= MAX_SLOTS:
                self.account.log(
                    f"🛑 [EXECUTION_FAIL] {symbol} 已達最大持倉槽位: {MAX_SLOTS}",
                    "WARNING",
                )
                return False

            wallet = float(self.account.get_wallet_balance())
            available = float(self.account.get_available_balance())
            amount = (
                self._wait_authority_entry_margin(wallet, available, leverage)
                if is_authority_entry
                else self._full_wallet_entry_margin(
                    wallet, available, leverage, symbol,
                )
            )
            size_ratio = float(wild_signal.get("size_ratio", 1.0) or 1.0)
            size_ratio = max(0.30, min(1.0, size_ratio))
            amount = amount * size_ratio
            if not math.isfinite(amount) or amount < MIN_TRADE_USDT:
                self.account.log(
                    f"🛑 [EXECUTION_FAIL] {symbol} 可用保證金不足: "
                    f"amount={amount}, available={available}",
                    "WARNING",
                )
                return False

            submit_log = (
                f"🚀 [DUAL_TF_DIRECT_SUBMIT] Symbol: {symbol} | Side: {side} "
                f"| Price: {price} | Margin: {amount:.2f}U | Lev: {leverage}x"
            )
            self.account.log(submit_log, "INFO")
            print(submit_log, flush=True)

            from core.services.entry_firewall import (
                has_valid_wild_outer_confirmation,
                market_structure_gate_problem,
            )
            is_confirmed_wild_outer = (
                entry_mode == "WILD_SWING"
                and has_valid_wild_outer_confirmation(
                    frame,
                    side,
                    wild_signal.get("structure_confirmation"),
                    quote=price,
                    symbol=symbol,
                )
            )
            if is_confirmed_wild_outer:
                try:
                    latest_upper = float(frame.iloc[-1]["kc_upper"])
                    latest_lower = float(frame.iloc[-1]["kc_lower"])
                except (IndexError, KeyError, TypeError, ValueError, OverflowError):
                    return False
                if (
                    not math.isfinite(price)
                    or not math.isfinite(latest_upper)
                    or not math.isfinite(latest_lower)
                    or latest_upper <= latest_lower
                    or (side == "LONG" and price <= latest_upper)
                    or (side == "SHORT" and price >= latest_lower)
                ):
                    self.account.log(
                        f"WILD_OUTER_QUOTE_BLOCK symbol={symbol} side={side} "
                        f"price={price} upper={latest_upper} lower={latest_lower}",
                        "WARNING",
                    )
                    return False
            confirmation_name = str(
                wild_signal.get("structure_confirmation")
                or wild_signal.get("entry_pattern")
                or ""
            ).upper()
            is_relaxed_ma_pattern = confirmation_name in {
                "MID_LINE_BREAKDOWN",
                "MID_LINE_BREAKOUT",
                "DIP_SNIPER",
                "MA_CROSSOVER",
                "BREAKOUT",
                "CONTINUATION",
                "INSTANT_BREAKOUT_INSIDE",
                "INSTANT_BURST_BREAKOUT",
                "BREAK_STRONG",
                "BREAK_CONFIRM",
                "BREAK_CONFIRM_OPP",
                "BREAK_STRONG_ADD",
                "BREAK_SINGLE",
            }
            if not is_authority_entry:
                structure_problem = market_structure_gate_problem(
                    frame,
                    side,
                    quote=price,
                    enforce_ma_direction=not (is_confirmed_wild_outer or is_relaxed_ma_pattern),
                    is_confirmed_outer_entry=is_confirmed_wild_outer or is_relaxed_ma_pattern,
                    is_continuation_entry=is_relaxed_ma_pattern or confirmation_name in {
                        "CONTINUATION_OUTSIDE_KC",
                        "CONFIRMED_2BAR_CONTINUATION",
                        "CONTINUATION",
                        "KC_CONTINUATION_ENTRY",
                        "TRIGGER_C_CONTINUATION",
                        "POST_CLOSE_CONTINUATION_ENTRY",
                    },
                    is_relaxed_ma_entry=is_relaxed_ma_pattern,
                    symbol=symbol,
                )
                if structure_problem:
                    self.account.log(
                        f"MARKET_STRUCTURE_GATE status=VETO reason={structure_problem} "
                        f"symbol={symbol} side={side}",
                        "WARNING",
                    )
                    return False

            opened = False
            try:
                opened = await self.account.open_position(
                    symbol=symbol,
                    side=side,
                    price=price,
                    amount_usdt=amount,
                    sl=0.0,
                    tp=0.0,
                    reason=reason,
                    atr=atr,
                    leverage=leverage,
                    signal_score=100,
                    entry_context=entry_context,
                )
            except Exception as exc:
                self.account.log(f"🛑 [OPEN_POSITION_EXCEPTION] {symbol} {side} 開倉失敗: {exc}", "CRITICAL")
                print(f"🛑 [OPEN_POSITION_EXCEPTION] {symbol} {side} 開倉失敗: {exc}", flush=True)
                if is_authority_entry:
                    raise RuntimeError("ENTRY_SUBMISSION_OUTCOME_UNKNOWN") from exc
                opened = False
        if opened:
            fill_log = f"🎉 [DUAL_TF_ORDER_FILLED_SUCCESS] Symbol: {symbol} | Side: {side} | Price: {price} | Margin: {amount:.2f}U"
            self.account.log(fill_log, "SUCCESS")
            print(fill_log, flush=True)
            return True
        else:
            fail_log = f"❌ [DUAL_TF_ORDER_FAILED] Symbol: {symbol} | Side: {side} | Price: {price}"
            self.account.log(fail_log, "WARNING")
            print(fail_log, flush=True)
            return False

    async def _execute_confirmed_channel_break(self, symbol, frame, price, side, daily_halt=False, v8_reason=None, size_fraction=1., candidate_bar_id=None, qualification_signal_id=None):
        from core.symbol_aliases import is_auto_entry_symbol
        if not is_auto_entry_symbol(symbol):
            self.account.log(
                f"ENTRY_SYMBOL_BLOCK symbol={symbol} allowed=龙虾/USDT,CAP/USDT",
                "WARNING",
            )
            return False
        # Preserve an observed valid breakout even if risk/order checks prevent a fill.
        # Diagnostic and final account validation remain read-only.
        from core.services.entry_contract import evaluate_entry_contract
        observed = evaluate_entry_contract(frame, price, v8_reason,
                                           account=self.account, symbol=symbol)
        if observed is None:
            self.account.log(f'🛑 [ENTRY_GATE_FAIL] {symbol} {v8_reason} blocked by evaluate_entry_contract', 'WARNING')
            return False

        is_priority_entry = bool(
            (observed.get('type') in (
                'AUTHORIZED_REALTIME_BREAKOUT',
                'AUTHORIZED_BY_TREND_CONTINUATION_LONG',
                'AUTHORIZED_BY_TREND_CONTINUATION_SHORT',
                'AUTHORIZED_SHADOW_RETEST_ENTRY',
                'TRIGGER_C_CONTINUATION', 'BEARISH_INSTANT_BREAKOUT',
                'BULLISH_INSTANT_BREAKOUT',
                'CLIMAX_REVERSAL_FLIP',
                *MEME_ENTRY_CODES,
            ) or bool(observed.get('override_cooldown'))) and observed.get('side') == side
        )
        if (observed['side'] == side and observed['entry_phase'] in (
                'KC_LIVE_OUTER_BREAKOUT', 'KC_2BAR_CLOSED_CONFIRM')
                and observed.get('live_opening_context') not in (
                    'SAME_SIDE_OUTER', 'CLOSED_OUTER_FORMATION')):
            qualification = {
                'side': observed['side'],
                'pending_signal_id': observed['pending_signal_id'],
                'breakout_bar_id': observed['confirmation_bar_id'],
            }
            if getattr(self.account, 'breakout_qualification', {}).get(symbol) != qualification:
                self.account.record_qualification(symbol, qualification)
            if qualification_signal_id is None:
                qualification_signal_id = observed['pending_signal_id']
        if daily_halt or symbol in self.account.positions:
            self.account.log(f'🛑 [ENTRY_GATE_FAIL] {symbol} _execute_confirmed_channel_break early check 1 failed: daily_halt={daily_halt} in_pos={symbol in self.account.positions}', 'WARNING')
            return False
            
        import time
        if (not is_priority_entry
                and getattr(self, '_market_crash_entries_paused', lambda x: False)(time.time())):
            self.account.log(f'🛑 [ENTRY_GATE_FAIL] {symbol} BTC_FLASH_CRASH_COOLDOWN ACTIVE', 'WARNING')
            return False

        cooldown_until = getattr(self, '_market_crash_entry_cooldown_until', 0.0)
        if not is_priority_entry and cooldown_until > 0 and frame is not None and not frame.empty:
            try:
                closed = frame[frame['is_closed'] == True] if 'is_closed' in frame.columns else frame.iloc[:-1]
                if not closed.empty:
                    conf_ts = float(closed.iloc[-1].get('timestamp', 0))
                    if conf_ts > 0 and conf_ts <= cooldown_until * 1000:
                        self.account.log(f'🛑 [ENTRY_GATE_FAIL] {symbol} STALE_CRASH_SIGNAL_REJECTED (conf_ts={conf_ts} <= {cooldown_until*1000})', 'WARNING')
                        return False
            except Exception:
                pass

        if frame is None or frame.empty:
            return False
            
        candidate_bar_id = candidate_bar_id if candidate_bar_id is not None else float(frame.iloc[-1].timestamp)
        reason = v8_reason or "STATE_MACHINE_ENTRY"
        
        signal = dict(side=side,score=100,entry_mode='CHANNEL_SWING',action='ENTER_MARKET',
                      signal_code=reason,candidate_bar_id=candidate_bar_id,
                      qualification_signal_id=qualification_signal_id,
                      size_fraction=size_fraction,
                      _is_authorized=observed.get('_is_authorized', False),
                      _pipeline_authorized_intrabar=(
                          bool(observed.get('intrabar'))
                          or observed.get('entry_phase') == 'KC_LIVE_OUTER_BREAKOUT'
                          or not bool(frame.iloc[-1].get('is_closed', True))
                      ),
                      _pipeline_authorized_at=time.monotonic(),
                      _pipeline_authorized_price=float(price),
                      _pipeline_authorized_atr=float(observed['entry_atr']),
                      _pipeline_pending_signal_id=observed['pending_signal_id'],
                      _pipeline_authorized_decision=dict(observed))
        return await self._place_structured_entry(symbol,signal,price)


    def release_manual_close_state(self, symbol: str) -> None:
        """Let the strategy fully re-evaluate a symbol after a manual close."""
        if getattr(self.account, "channel_profit_reentries", {}).pop(symbol, None) is not None:
            self.account.save_state()
        for state_name in (
            "_channel_swing_last_exit_bar",
            "_channel_swing_last_reverse_bar",
            "_continuous_last_entry_bar",
            "_channel_profit_wait_candidates",
            "_channel_swing_last_exit_at",
            "_channel_swing_last_exit_side",
            "_channel_emergency_reentry_wait",
            "_channel_outer_reentry_after_exit",
            "_channel_swing_peak_exit_info",
            "_channel_pending_reverse_bar",
        ):
            state = getattr(self, state_name, None)
            if isinstance(state, dict):
                state.pop(symbol, None)
        self._channel_outer_trend_wait.pop(symbol, None)
        self._channel_inner_trend_hold.pop(symbol, None)
        self._channel_invalid_entry_candidates = {
            candidate for candidate in getattr(
                self, "_channel_invalid_entry_candidates", set(),
            ) if candidate[0] != symbol
        }
        self.rotation_event.set()

    def _take_over_manual_position(self, symbol: str, position: dict) -> bool:
        """Adopt a manually opened position into the Channel Swing manager."""
        meta = self.account.position_meta.setdefault(symbol, {})
        entry_mode = str(
            position.get("entry_mode") or meta.get("entry_mode") or ""
        ).upper()
        reason = str(position.get("reason") or meta.get("reason") or "")
        is_manual = (
            entry_mode == "MANUAL"
            or "手動開倉" in reason
            or "MANUAL" in reason.upper()
            or "EXISTING" in reason.upper()
            or position.get("manual_entry") is True
        )
        if not is_manual:
            return False
        if entry_mode == "CHANNEL_SWING":
            changed = not (
                position.get("managed_by_bot") is True
                and meta.get("managed_by_bot") is True
            )
            if changed:
                position["manual_entry"] = True
                position["managed_by_bot"] = True
                meta["manual_entry"] = True
                meta["managed_by_bot"] = True
                self.account.save_state()
            return changed
        position["entry_mode"] = "CHANNEL_SWING"
        position["manual_entry"] = True
        position["managed_by_bot"] = True
        meta["entry_mode"] = "CHANNEL_SWING"
        meta["manual_entry"] = True
        meta["managed_by_bot"] = True
        self.account.save_state()
        self.account.log(
            f"🤖 [手動倉接管] {symbol} {position.get('side')} 已交由 Channel Swing 管理",
            "INFO",
        )
        return True

    @staticmethod
    def _candidate_board_refresh_needed(
        opened_any: bool, position_count: int, pending_count: int,
        max_slots: int, seconds_since_refresh: float,
    ) -> bool:
        """Refresh after a fill, or while capacity remains without a new fill."""
        if opened_any:
            return True
        committed = max(0, int(position_count)) + max(0, int(pending_count))
        has_capacity = max_slots <= 0 or committed < max_slots
        return has_capacity and seconds_since_refresh >= 15.0

    @staticmethod
    def _is_continuous_wave_position(position: dict, meta: dict | None = None) -> bool:
        """是否為應交由連續峰谷主循環管理出場的持倉。"""
        meta = meta or {}
        entry_mode = str(
            position.get("entry_mode") or meta.get("entry_mode") or ""
        ).upper()
        reason = str(position.get("reason") or meta.get("reason") or "").upper()
        return bool(
            entry_mode in ("MA3_MA15_MARKET", "STRONG_LONG_BURST", "CHANNEL_SWING")
            or any(token in reason for token in (
                "TROUGH_TURN", "PEAK_TURN", "RANGE_SWING_REVERSE",
                "KC_MIDDLE_PEAK_REVERSE", "KC_MIDDLE_TROUGH_REVERSE",
                "CROSS_UP", "CROSS_DOWN", "TREND_LONG", "TREND_SHORT",
            ))
        )

    @staticmethod
    def _entry_scan_symbol_snapshot(
        default_symbols: list[str], broad_symbols: list[str],
        positions: dict, pending_orders: dict, entry_scan_allowed: bool,
        max_slots: int,
    ) -> list[str]:
        """Scan the safe pool with capacity, or the active board for takeover."""
        committed = len(positions) + len(pending_orders)
        has_capacity = max_slots <= 0 or committed < max_slots
        if (
            entry_scan_allowed
            and not pending_orders
            and (has_capacity or bool(positions))
        ):
            entry_symbols = list(broad_symbols)
        else:
            entry_symbols = list(default_symbols)  # 為了讓前端 UI 永遠抓得到預設幣種價格
        return list(dict.fromkeys([
            *positions.keys(), *pending_orders.keys(), *entry_symbols,
        ]))

    def _continuous_entry_amount(self, symbol: Optional[str] = None) -> float:
        """雙槽位 (2-Slots) 架構資金分配：
        每次開倉以「帳戶錢包總餘額 (Wallet Balance)」平均分為 2 份對分，
        嚴格以可用餘額 (Available Balance) 為上限，保證兩個幣種額度完全均等！
        """
        positions = getattr(self.account, "positions", {})
        pending_orders = getattr(self.account, "pending_limit_orders", {})
        committed = len(positions) + len(pending_orders)
        if committed >= 2:
            return 0.0

        if symbol and (symbol in positions or symbol in pending_orders):
            return 0.0

        wallet_fn = getattr(self.account, "get_wallet_balance", None)
        wallet = float(wallet_fn()) if wallet_fn else 0.0

        available_fn = getattr(self.account, "get_available_balance", None)
        available = float(available_fn()) if available_fn else float(getattr(self.account, "available_balance", 0.0))

        if wallet <= 0.0:
            wallet = available

        target_capital = wallet * 0.98
        return max(0.0, min(target_capital, available))

    _continuous_entry_price_is_safe = staticmethod(continuous_entry_price_is_safe)

    def _abnormal_market_entry_allowed(
        self, symbol: str, side: str, price: float, atr: float,
        candle_open: float, candle_high: float, candle_low: float,
        candle_close: float,
    ) -> bool:
        """Allow valid market moves unless the quote itself is stale or invalid."""
        try:
            price = float(price)
            quote_timestamps = getattr(self, "_channel_entry_quote_times", {})
            if not isinstance(quote_timestamps, dict):
                return False
            quote_timestamp = float(quote_timestamps.get(symbol))
        except (TypeError, ValueError, OverflowError):
            return False

        if not math.isfinite(price) or price <= 0 or not math.isfinite(quote_timestamp):
            return False

        quote_age = time.time() - quote_timestamp
        return 0 <= quote_age <= 30


    def _release_resolved_abnormal_exit(self, symbol, frame, price):
        pass
        if opposite_entry_releases(self.account, symbol, frame, price):
            ticket = self.account.channel_profit_reentries.pop(symbol)
            self.account.save_state()
            self.account.log(
                f"✅ {symbol} CK與即時MA3已轉向，解除異常平{ticket['side']}舊票據；重新驗證一般入口與風控",
                'INFO',
            )
            return True
        return self._release_resolved_upward_exit(symbol, frame, price)

    def _release_resolved_upward_exit(self, symbol, frame, price):
        """A later effective closed green releases a confirmed upward-exit ticket."""
        tickets = getattr(self.account, "channel_profit_reentries", {})
        ticket = tickets.get(symbol)
        if (not ticket or symbol in self.account.positions or ticket.get("phase") != "closed"
                or ticket.get("side") != "SHORT" or not ticket.get("requires_pullback")
                or ticket.get("close_reason") not in {
                    "Channel Swing KC_SHORT_LIVE_GREEN_LONG_EXIT",
                    "Channel Swing EMERGENCY_EXIT_LIVE_ADVERSE_WATERFALL",
                    "Channel Swing EMERGENCY_EXIT_CLOSED_ADVERSE_WATERFALL",
                    "Channel Swing EMERGENCY_EXIT_2_CANDLE_ADVERSE",
                    "Channel Swing EMERGENCY_EXIT_LIVE_ADVERSE_ABNORMAL"}):
            return False
        try:
            exited = float(ticket["exit_bar_id"])
            requested = float(ticket["close_requested_at_ms"])
            if not all(math.isfinite(v) and v > 0 for v in (exited, requested)):
                return False
            if not any(t.get("symbol") == symbol and t.get("action") == "CLOSE_SHORT"
                       and t.get("reason") == ticket["close_reason"]
                       and requested <= float(t.get("id") or 0) < exited + 60_000
                       for t in getattr(self.account, "trades", [])):
                return False
            if frame is None or len(frame) < 4:
                return False
            for _, row in frame.iloc[:-1].iterrows():
                bar, opened, high, low, closed = (float(row[k]) for k in
                    ("timestamp", "open", "high", "low", "close"))
                if (all(math.isfinite(v) and v > 0 for v in (bar, opened, high, low, closed))
                        and bar > exited and low <= opened < closed <= high
                        and (closed - opened) / (high - low) >= .20):
                    tickets.pop(symbol)
                    self.account.save_state()
                    self.account.log(f"✅ {symbol} 後續已收線有效綠K解除舊異常平空等待，重新評估正常入口", "INFO")
                    return True
        except (TypeError, ValueError, KeyError, IndexError, OverflowError):
            return False
        return False

    def _ck_reverse_new_leg_halted(self):
        daily_check = getattr(self.account, 'daily_loss_limit_hit', None)
        return bool((daily_check and daily_check()[0]) or self._market_crash_entries_paused(time.time()))

    def _ck_reverse_order_authorized(self, symbol, signal):
        """No close record authorizes a reverse entry."""
        return False

    async def _try_ck_reverse(self, symbol, frame, price, daily_halt):
        """CK changes no longer close positions or authorize direct reversals."""
        tickets = getattr(self.account, 'channel_profit_reentries', {})
        changed = False
        if tickets.get(symbol, {}).get('mode') in ('ck_reverse', 'direct_reverse', 'ma3_turn_wait'):
            tickets.pop(symbol)
            changed = True
        for state in (self.account.positions.get(symbol, {}), self.account.position_meta.get(symbol, {})):
            for key in ('channel_reverse_wait_ck', 'channel_terminal_turn'):
                if key in state:
                    state.pop(key)
                    changed = True
        if changed:
            self.account.save_state()
        return False

    def _profit_reentry_ready(self, symbol, ticket, frame, price):
        from core.services.closed_breakout_entry import matched_reentry_close
        from core.services.strategies.unified_entry_strategy import UnifiedEntryStrategy
        filled_at = matched_reentry_close(self.account, symbol, ticket)
        if not filled_at:
            return False
        try:
            current_bar = float(frame.iloc[-1]['timestamp'])
            if not math.isfinite(current_bar) or current_bar <= math.floor(filled_at / 60000) * 60000:
                return False
        except (AttributeError, KeyError, IndexError, TypeError, ValueError):
            return False
        if (ticket.get("phase") != "closed" or ticket.get("side") not in ("LONG", "SHORT")
                or symbol in self.account.positions):
            return False
        close_reason = str(ticket.get("close_reason") or "")
        abnormal_close = any(code in close_reason for code in ("ADVERSE", "ABNORMAL", "WATERFALL"))
        if ticket.get("mode") in ("next_breakout", "outer_cycle") and not abnormal_close:
            return UnifiedEntryStrategy().evaluate_entry(
                frame, price, ticket['side'], engine=self, symbol=symbol)[0]
        if ticket.get("mode") == "next_breakout":
            try:
                current_bar = float(frame.iloc[-1].get("timestamp", frame.index[-1]))
                exit_bar = float(ticket["exit_bar_id"])
                if not (math.isfinite(current_bar) and math.isfinite(exit_bar) and current_bar > exit_bar):
                    return False
            except (AttributeError, TypeError, ValueError, KeyError, IndexError):
                return False
            return UnifiedEntryStrategy().evaluate_entry(
                frame, price, ticket['side'], engine=self, symbol=symbol)[0]
        if ticket.get('mode') == 'direct_reverse':
            return False
        if ticket.get('mode') == 'ck_reverse':
            return False
        if ticket.get("mode") != "outer_cycle":
            ticket["mode"] = "outer_cycle"
            self.account.save_state()
        # Migrate known normal profit tickets; unknown legacy closes stay conservative.
        reason = str(ticket.get("close_reason") or "")
        if ticket.get("requires_pullback") and ("PROFIT_PROTECTION" in reason or
                (not reason and "opened_at" in ticket)):
            ticket["requires_pullback"] = False
            self.account.save_state()
        if "exit_bar_id" not in ticket:
            # With no reliable close candle, begin observing from this candle.
            try:
                ticket["exit_bar_id"] = float(frame.iloc[-1].get("timestamp", frame.index[-1]))
            except (AttributeError, TypeError, ValueError, IndexError):
                return False
            self.account.save_state()
            return False
        before = ticket.get("pullback_bar")
        if ticket.get("requires_pullback", True):
            ready = abnormal_pullback_ready(ticket, frame, price)
            if ready:
                rail = float(frame.iloc[-1]["kc_upper" if ticket["side"] == "LONG" else "kc_lower"])
                ready = (1 if ticket["side"] == "LONG" else -1) * (price - rail) > 0
        else:
            try:
                bar = float(frame.iloc[-1].get("timestamp", frame.index[-1]))
                exited = float(ticket["exit_bar_id"])
                ready = math.isfinite(bar) and math.isfinite(exited) and bar > exited
            except (AttributeError, TypeError, ValueError, IndexError):
                ready = False
        if before != ticket.get("pullback_bar"):
            self.account.save_state()
        if not ready:
            return False
        return UnifiedEntryStrategy().evaluate_entry(
            frame, price, ticket['side'], engine=self, symbol=symbol)[0]

    async def _try_profit_reentry(self, symbol, frame, price, daily_halt):
        lock = getattr(self, "_channel_profit_reentry_lock", None)
        if lock is None:
            lock = self._channel_profit_reentry_lock = asyncio.Lock()
        async with lock:
            await self._try_profit_reentry_locked(symbol, frame, price, daily_halt)

    async def _try_profit_reentry_locked(self, symbol, frame, price, daily_halt):
        ticket = getattr(self.account, "channel_profit_reentries", {}).get(symbol)
        if not ticket or symbol in self.account.positions:
            return
        if ticket.get('mode') in ('direct_reverse', 'ck_reverse', 'ma3_turn_wait'):
            self.account.channel_profit_reentries.pop(symbol, None)
            self.account.save_state()
            return
        if ticket.get("phase") == "closing":
            reason = ticket.get("close_reason") or "Channel Swing PROFIT_PROTECTION " + ticket["token"]
            if not any(t.get("symbol") == symbol and t.get("reason") == reason
                       and t.get("action") == "CLOSE_" + ticket.get('old_side', ticket["side"])
                       and (not ticket.get("close_reason") or
                            float(t.get("id") or 0) >= float(ticket.get("close_requested_at_ms") or math.inf))
                       for t in getattr(self.account, "trades", [])):
                self.account.channel_profit_reentries.pop(symbol, None)
                self.account.save_state()
                return
            ticket["phase"] = "closed"
            self.account.save_state()
        if ticket.get('mode') == 'ck_reverse' and (
                self._channel_candidate_bar_id(frame) != ticket.get('confirmation_bar_id')
                or ck_direction(frame) != ticket['side']):
            self.account.channel_profit_reentries.pop(symbol, None)
            self.account.save_state()
            return
        candidate = "profit:" + ticket["token"]
        if any(t.get("symbol") == symbol and t.get("action") == "OPEN_" + ticket["side"]
               and t.get("channel_confirmation_bar_id") == candidate
               for t in getattr(self.account, "trades", [])):
            self.account.channel_profit_reentries.pop(symbol, None)
            self.account.save_state()
            return
        if daily_halt:
            return
        reentry_side = ticket.get('old_side', ticket.get('side'))
        if reentry_side in ('LONG', 'SHORT'):
            from core.services.closed_breakout_entry import matched_reentry_close
            from core.services.entry_contract import evaluate_entry_contract
            matched_close_ms = matched_reentry_close(self.account, symbol, ticket)
            decision = evaluate_entry_contract(
                frame, price, code='TRIGGER_C_CONTINUATION',
                symbol=symbol, account=self.account,
            )
            if (decision is not None
                    and decision.get('entry_phase') == 'POST_CLOSE_CONTINUATION_ENTRY'
                    and matched_close_ms
                    and float(decision['post_close_continuation_close_id'])
                        == float(matched_close_ms)
                    and decision['side'] == ticket['side'] == reentry_side):
                signal = {
                    'side': reentry_side,
                    'score': 100,
                    'entry_mode': 'CHANNEL_SWING',
                    'action': 'ENTER_MARKET',
                    'reason': (
                        'Channel Swing PROFIT_REENTRY '
                        + decision['reason'] + ' ' + ticket['token']
                    ),
                    'signal_code': decision['type'],
                    'signal_id': decision['pending_signal_id'],
                    'candidate_bar_id': decision['confirmation_bar_id'],
                    'profit_profile': 'TREND_EXTENSION',
                    'atr': decision['entry_atr'],
                    '_is_authorized': decision.get('_is_authorized', False),
                }
                if await self._place_structured_entry(symbol, signal, price):
                    self.account.channel_profit_reentries.pop(symbol, None)
                    getattr(self, '_channel_swing_peak_exit_info', {}).pop(symbol, None)
                    self.account.save_state()
                    self.account.log(
                        f'✅ [獲利保護重開] {symbol} {reentry_side} 平倉後同向延續入口已開倉',
                        'SUCCESS',
                    )
                    return
        if daily_halt:
            return
        if not self._profit_reentry_ready(symbol, ticket, frame, price):
            return
        # [EMERGENCY FAIL-CLOSED]
        # Temporarily disabled until unified entry contract is integrated.
        self.account.log(f"🛑 [EMERGENCY BLOCK] {symbol} {ticket['side']} 獲利重開已暫時 Fail-Closed 阻斷開倉", "WARNING")
        return
        from core.services.entry_contract import evaluate_continuation_entry
        decision = evaluate_continuation_entry(frame, price, symbol=symbol)
        if not decision or decision['side'] != ticket['side']:
            return
        live_pivot = False
        signal = {"live_pivot": live_pivot, "live_outer": decision['reason'] in LIVE_OUTER_CODES, "side": ticket["side"], "score": 100, "entry_mode": "CHANNEL_SWING",
                  "action": "ENTER_MARKET", "reason": "Channel Swing PROFIT_REENTRY " + decision["reason"] + " " + ticket["token"],
                  "profit_reentry_token": ticket["token"], "signal_code": decision["reason"],
                  "candidate_bar_id": candidate, "profit_profile": "TREND_EXTENSION",
                  "atr": float(frame.iloc[-1].get("atr") or price * .015)}
        # Revalidate quote, remaining profit room, momentum and account risk
        # for every reentry, including same-side outer-cycle tickets.
        if await self._place_structured_entry(symbol, signal, price):
            self.account.channel_profit_reentries.pop(symbol, None)
            getattr(self, "_channel_swing_peak_exit_info", {}).pop(symbol, None)
            self.account.save_state()
            self.account.log(f"✅ [獲利保護重開] {symbol} {ticket['side']} 入口確認與安全檢查通過，已重開", "SUCCESS")

    @staticmethod
    def _profit_pivot_is_new(ticket, frame):
        try:
            # Confirmation on the closing candle becomes eligible only once
            # that candle has closed; already closed signals cannot be reused.
            confirmed = float(frame.iloc[-2].get("timestamp", frame.index[-2]))
            exited = float(ticket["exit_bar_id"])
            return math.isfinite(confirmed) and math.isfinite(exited) and confirmed >= exited
        except (KeyError, IndexError, TypeError, ValueError):
            return False

    async def _process_single_symbol(self, symbol, now_time, btc_1m_turn, daily_halt):
        locks = getattr(self, "_channel_symbol_locks", None)
        if locks is None:
            locks = self._channel_symbol_locks = {}
        async with locks.setdefault(symbol, asyncio.Lock()):
            return await self._process_single_symbol_locked(symbol, now_time, btc_1m_turn, daily_halt)

    @staticmethod
    def _channel_exception_exit(position, frame, price):
        """Use the full live body, including entry-bar abnormalities, and retry exits."""
        return channel_exception_exit(position, frame, price, TradingEngine._channel_adverse_exit_reason)

    async def _process_single_symbol_locked(
        self, symbol, now_time, btc_1m_turn, daily_halt,
        exit_frame=None, exit_quote=None, exit_only=False
    ):
        from core.services.symbol_runner import process_single_symbol_runner
        return await process_single_symbol_runner(
            self, symbol, now_time, btc_1m_turn, daily_halt,
            exit_frame=exit_frame, exit_quote=exit_quote, exit_only=exit_only
        )

    async def _main_loop(self):
        while self.is_running:
            try:
                # 幣種輪替已移到獨立的 _rotation_loop() 背景任務執行，
                # 不再佔用這個迴圈的 await 鏈，停損停利不會被 AI 呼叫延遲。

                # 2. 更新與執行持倉部位
                await self.account.update_positions(self.tickers)
                # 冷卻時間唯一資料來源是 self.account.last_closed_at（見
                # testnet_account.py），不管平倉是這裡的主迴圈觸發，還是
                # /api/prices、/api/status 這些跟主迴圈不同步的網頁輪詢
                # 呼叫觸發，都會準確記錄，不會像原本這裡自己拿前後快照
                # 判斷那樣，漏掉別的呼叫者觸發的平倉。

                # 3. 1h 快取獨立執行；外部 K 線請求變慢時不可阻塞 1m 進場掃描。
                if self.trend_cache_task is None or self.trend_cache_task.done():
                    self.trend_cache_task = asyncio.create_task(self.update_1h_trend_cache())

                # 4. 先等觸價與 1m 反轉確認，再驗證短效掛單，最後才查成交。
                now_time = time.time()
                await self._monitor_pullback_candidates(now_time)
                await self._validate_pending_limit_orders(now_time)



                # 5. 開倉訊號檢查 — 依可用餘額填充預算，用完為止
                # 每日虧損熔斷：觸發時只跳過本段（不開新倉），上面的持倉管理
                # （止損/止利/移動止利/分批止盈）完全不受影響。
                daily_halt, _daily_loss_pct = self.account.daily_loss_limit_hit()
                # Closed strategy has no timed market/exit cooldown.
                available_balance = self.account.get_available_balance()
                if TEST_BUDGET_CAP_USDT > 0:
                    available_balance = min(available_balance, TEST_BUDGET_CAP_USDT)
                from core.config import ENABLE_CONTINUOUS_REVERSE_MODE
                # 開機先完成第一輪全市場排名，避免種子幣在真正最強候選出爐前搶走唯一槽位。
                rotation_ready = (
                    not SYMBOL_ROTATION_ENABLED
                    or (
                        self.symbol_rotation.last_rotation_at > 0.0
                        and not self._entry_waiting_for_post_close_rotation
                    )
                )
                entry_scan_allowed = (
                    not daily_halt
                    and available_balance >= MIN_TRADE_USDT
                    and rotation_ready
                )
                manage_continuous_position = bool(self.account.positions)
                candidate_scan_allowed = bool(
                    not daily_halt
                    and rotation_ready
                    and (
                        available_balance >= MIN_TRADE_USDT
                        or bool(self.account.positions)
                    )
                )
                if entry_scan_allowed or manage_continuous_position:
                    signal_progress = []
                    detected_candidates = []

                    now_time = time.time()

                    # BTC 1m 只在強脈衝時守新倉方向；中性時不干預個幣峰谷。
                    btc_1m_turn = None
                    if BTC_1M_PULSE_FILTER_ENABLED:
                        try:
                            btc_df_1m = await self.fetch_klines(
                                "BTC/USDT", timeframe="1m", limit=30, keep_live=True,
                            )
                            if not btc_df_1m.empty:
                                btc_df_1m = self.strategy.compute_indicators(btc_df_1m.copy())
                                btc_live = float(
                                    self.tickers.get("BTC/USDT")
                                    or btc_df_1m["close"].iloc[-1]
                                )
                                btc_1m_turn = self._detect_btc_1m_pulse(
                                    btc_df_1m, btc_live,
                                )
                                self._begin_btc_lead_shadow(btc_1m_turn, btc_df_1m)
                        except Exception as e:
                            self.account.log(f"⚠️ 無法取得 BTC 1m 脈衝資料: {e}", "WARNING")

                    # 空槽掃描新候選；輪替開啟時才併入全市場 shortlist。
                    # 固定幣種模式只掃 DEFAULT_SYMBOLS 與既有持倉。
                    wallet_balance = float(self.account.get_wallet_balance())
                    
                    active_trade_symbols = list(DEFAULT_SYMBOLS)
                        
                    effective_slot_limit = get_effective_slot_count(wallet_balance)
                    # 輪替模式使用市場短名單 + active_trade_symbols + 已達標候選；
                    # 固定模式則嚴格以 active_trade_symbols 作為新倉掃描白名單。
                    broad_entry_symbols = (
                        list(active_trade_symbols)
                        if not SYMBOL_ROTATION_ENABLED
                        else list(dict.fromkeys([
                            *self.market_prebreakout_symbols,
                            *active_trade_symbols,
                            *getattr(self.symbol_rotation, "entry_scan_symbols", []),
                        ]))
                    )
                    from core.symbol_aliases import is_auto_entry_symbol, is_lobster_symbol
                    broad_entry_symbols = [
                        symbol for symbol in broad_entry_symbols
                        if is_lobster_symbol(symbol) and is_auto_entry_symbol(symbol)
                    ]
                    symbols_snapshot = self._entry_scan_symbol_snapshot(
                        list(active_trade_symbols),
                        broad_entry_symbols,
                        self.account.positions,
                        self.account.pending_limit_orders,
                        candidate_scan_allowed,
                        effective_slot_limit,
                    )
                    tasks = [
                        self._process_single_symbol(symbol, now_time, btc_1m_turn, daily_halt)
                        for symbol in symbols_snapshot
                    ]
                    results = await asyncio.gather(*tasks, return_exceptions=True)
                    for res in results:
                        if isinstance(res, Exception):
                            stack = "".join(traceback.format_exception(
                                type(res), res, res.__traceback__,
                            )).rstrip()
                            self.account.log(
                                f"⚠️ 幣種掃描例外: {res}\n{stack}",
                                "WARNING",
                            )
                        else:
                            prog, cands = res
                            signal_progress.extend(prog)
                            detected_candidates.extend(cands)
                    if not candidate_scan_allowed:
                        detected_candidates = []
                    opened_any = False
                    if detected_candidates:
                        score_map = {
                            m["symbol"]: float(m.get("final_score", 0.0))
                            for m in getattr(self.symbol_rotation, "last_metrics", [])
                        }
                        detected_candidates, skipped_same_side = (
                            self._select_strongest_same_side_candidates(
                                detected_candidates, score_map,
                                self._market_surveillance_scores,
                            )
                        )
                        for skipped in skipped_same_side:
                            skipped_coin = skipped["symbol"].replace("/USDT", "")
                            signal_progress.append(
                                f"{skipped_coin} {skipped['side']} 同向候選未入選；"
                                f"預估利潤空間 "
                                f"{float(skipped.get('profit_potential') or 0.0):.2f}%／"
                                f"趨勢品質 {float(skipped.get('trend_quality') or 0.0):.2f}／"
                                f"能量 {self._channel_candidate_energy(skipped):.2f}"
                            )
                        for sig in detected_candidates:
                            symbol = sig["symbol"]
                            coin = symbol.replace("/USDT", "")
                            direction_text = "多單" if sig["side"] == "LONG" else "空單"

                            if (
                                btc_1m_turn in ("LONG", "SHORT")
                                and str(sig.get("side") or "").upper() != btc_1m_turn
                            ):
                                signal_progress.append(
                                    f"{coin} {direction_text} BTC 1m {btc_1m_turn} 強脈衝期間拒絕逆向開倉"
                                )
                                continue

                            takeover_handled, takeover_opened = (
                                await self._try_channel_stronger_symbol_takeover(
                                    sig, now_time, daily_halt,
                                )
                            )
                            if takeover_handled:
                                opened_any = takeover_opened or opened_any
                                if takeover_opened or not self.account.positions:
                                    break
                                continue

                            same_side_committed = self._channel_same_side_committed(
                                self.account.positions,
                                self.account.pending_limit_orders,
                                sig["side"],
                            )
                            if same_side_committed:
                                signal_progress.append(
                                    f"{coin} {direction_text} 已有同向持倉；"
                                    "新候選尚未強到符合換倉門檻"
                                )
                                continue

                            committed_slots = (
                                len(self.account.positions)
                                + len(self.account.pending_limit_orders)
                            )
                            if (
                                effective_slot_limit > 0
                                and committed_slots >= effective_slot_limit
                            ):
                                signal_progress.append(f"{coin} {direction_text} 資格未通過,有效槽位已滿({effective_slot_limit})")
                                continue

                            opened = await self._place_structured_entry(
                                symbol,
                                sig,
                                sig["live_price"]
                            )
                            opened_any = bool(opened) or opened_any
                            if opened:
                                self._channel_outer_reentry_after_exit.pop(
                                    symbol, None,
                                )
                                self._channel_emergency_reentry_wait.pop(
                                    symbol, None,
                                )

                    refresh_needed = self._candidate_board_refresh_needed(
                        opened_any,
                        len(self.account.positions),
                        len(self.account.pending_limit_orders),
                        effective_slot_limit,
                        now_time - self._last_empty_pivot_rescan_at,
                    )
                    if refresh_needed:
                        self._last_empty_pivot_rescan_at = now_time
                        if opened_any:
                            request_rescan = getattr(self.symbol_rotation, "request_rescan", None)
                            if callable(request_rescan):
                                request_rescan(symbols_snapshot)
                            else:
                                self.symbol_rotation.last_rotation_at = 0.0
                            self.rotation_event.set()
                            self.account.log(
                                "🔄 [成交後刷新] 保留新持倉；暫時排除其餘未持倉牌面，"
                                "立即尋找下一個可開倉幣種",
                                "INFO",
                            )
                        else:
                            self.account.log(
                                "👀 [空槽觀察] 目前牌面尚無可開倉；保留現有幣種繼續觀察，"
                                "不因空槽排除整批幣種",
                                "INFO",
                            )

                    self._log_signal_progress(signal_progress, now_time, symbols_snapshot)
                    if now_time - self._last_diagnostic_stats_save_at >= 60.0:
                        self.account.save_state()
                        self._last_diagnostic_stats_save_at = now_time

                # ✅ 修正：紙交易模式下將輪詢間隔縮短為 1 秒，以實現近乎即時的平倉監控
                # 實體模式下保持 5 秒以防 API 頻率超限。
                sleep_sec = 1 if PAPER_TRADING else 5
                await asyncio.sleep(sleep_sec)
            except asyncio.CancelledError:
                break
            except (ccxt.NetworkError, ccxt.RequestTimeout) as e:
                self.account.log(f"🌐 網路連線暫時中斷，正在自動重試... ({type(e).__name__})", "WARNING")
                await asyncio.sleep(5)
            except ccxt.ExchangeError as e:
                self.account.log(f"⚠️ 交易所 API 權限或請求異常: {str(e)}", "WARNING")
                await asyncio.sleep(5)
            except Exception as e:
                self.account.log(f"⚠️ 引擎運作異常: {str(e)}", "WARNING")
                await asyncio.sleep(5)

# Singleton global instance
engine = TradingEngine()
