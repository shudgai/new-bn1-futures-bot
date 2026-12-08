"""HTF cycle exit gate — confirmed 5m midline reversals exit without pivot delay.

規則：
- 已收線的 5m 中軌轉向並由收盤價穿越中軌確認，即為一般結構平倉依據。
- 15m 用於趨勢背景與診斷，不得單獨否決已確認的 5m 出場。
- 5m KC 中軌反向且已收線收盤穿越中軌時放行；15m 和三點峰谷不額外延遲。
- 與 tick_hard_stop 分離：本模組只看已收盤的 HTF K 線，不用即時報價。
"""
from __future__ import annotations

import logging
import math
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("uvicorn.error")


def evaluate_htf_cycle_ended_exit(
    position: Dict[str, Any],
    frame: Any,
    *,
    frame_5m: Any = None,
    frame_15m: Any = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """判斷是否已有開倉後的 5m 中軌反轉收線確認。

    Args:
        position: 當前持倉 dict，需含 'side'。
        frame: 1m 主 DataFrame（附有 attrs.htf_trend_summary 或可傳 frame_5m/frame_15m）。
        frame_5m: 5m DataFrame（可選）。
        frame_15m: 15m DataFrame（可選）。

    Returns:
        (should_exit, reason, details)
    """
    side = str((position or {}).get("side") or "").upper()
    if side not in ("LONG", "SHORT"):
        return False, "HTF_CYCLE_EXIT_INVALID_SIDE", {}

    try:
        from core.gates.htf_trend_lock import htf_cycle_ended_evidence, htf_direction
    except ImportError:
        return False, "HTF_CYCLE_EXIT_IMPORT_ERROR", {}

    from core.services.exits.authorized_position_exit import htf_cycle_exit_block_reason
    htf_block = htf_cycle_exit_block_reason(
        position, frame, frame_5m=frame_5m, frame_15m=frame_15m,
    )
    attrs = getattr(frame, "attrs", {}) if frame is not None else {}
    summary = attrs.get("htf_trend_summary") if isinstance(attrs, dict) else {}
    p5 = summary.get("5m") if isinstance(summary, dict) else None
    p15 = summary.get("15m") if isinstance(summary, dict) else None
    mixed_5m_support_15m_turn_down = False
    if isinstance(p5, dict) and isinstance(p15, dict):
        try:
            mixed_5m_support_15m_turn_down = (
                float(p5.get("mid", 0)) > float(p5.get("prev_mid", 0))
                and float(p15.get("mid", 0)) < float(p15.get("prev_mid", 0))
            )
        except (TypeError, ValueError, OverflowError):
            mixed_5m_support_15m_turn_down = False
    if mixed_5m_support_15m_turn_down:
        htf_block = None
    if htf_block == "VETO_EXIT_HTF_DATA_UNAVAILABLE":
        return False, "HTF_EXIT_DATA_UNAVAILABLE", {
            "held_side": side,
            "gate": htf_block,
        }
    if htf_block is not None:
        return False, f"HTF_CYCLE_ACTIVE_{htf_block}", {
            "held_side": side,
            "gate": htf_block,
        }

    from core.services.exits.htf_only_exit import evaluate_htf_only_ordinary_exit

    ordinary_ok, ordinary_reason, ordinary_details = evaluate_htf_only_ordinary_exit(
        position, frame, frame_5m=frame_5m, frame_15m=frame_15m,
    )
    if ordinary_ok:
        logger.info(
            "[HTF_5M_MIDLINE_REVERSAL_EXIT] symbol=%s side=%s details=%s",
            (position or {}).get("symbol", "?"), side, ordinary_details,
        )
        return True, ordinary_reason, ordinary_details

    from core.gates.true_pivot_gate import close_5m_pivot_authority

    evidence = htf_cycle_ended_evidence(
        frame, side, frame_5m=frame_5m, frame_15m=frame_15m,
    )
    direction = htf_direction(frame, frame_5m=frame_5m, frame_15m=frame_15m)
    if mixed_5m_support_15m_turn_down:
        evidence = {
            "reason": "HTF_MIXED_5M_SUPPORT_15M_TURN",
            "htf_state": "STATE_C_REVERSAL",
            "primary_tf": "5m",
            "side": side,
        }
    if evidence is None:
        return False, f"HTF_CYCLE_ACTIVE_{direction}", {
            "htf_direction": direction,
            "held_side": side,
            "pivot_veto": "HTF_CYCLE_UNCHANGED",
        }

    pivot_ok, pivot_reason, pivot_details = close_5m_pivot_authority(
        frame,
        side,
        position=position,
        frame_5m=frame_5m,
        frame_15m=frame_15m,
    )
    if pivot_ok:
        logger.info(
            "[HTF_5M_TRUE_PIVOT_EXIT] symbol=%s side=%s reason=%s",
            (position or {}).get("symbol", "?"),
            side,
            pivot_reason,
        )
        return True, pivot_reason, pivot_details

    return False, "HTF_CYCLE_ENDED_WAITING_5M_TRUE_PIVOT", {
        "htf_direction": direction,
        "held_side": side,
        "htf_state": evidence.get("htf_state"),
        "reason_code": evidence.get("reason"),
        "pivot_veto": pivot_reason,
    }


def evaluate_htf_wrong_direction_stop(
    position: Dict[str, Any],
    frame: Any,
    current_quote: float,
    *,
    leverage: float = 5.0,
    frame_5m: Any = None,
    frame_15m: Any = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """大週期開倉後發現開錯方向：虧損狀態下大週期轉 CHOP/反向 或 5M 結構破位即及時停損。

    僅在持倉處於淨虧損（net_roe < 0）時評估，絕不誤砍獲利單。
    """
    side = str((position or {}).get("side") or "").upper()
    entry_price = float((position or {}).get("entry_price") or 0.0)
    if side not in ("LONG", "SHORT") or entry_price <= 0 or current_quote <= 0:
        return False, "HTF_WRONG_DIR_INVALID_INPUT", {}

    lev = float((position or {}).get("leverage") or leverage or 5.0)
    from core.services.exits.tick_hard_stop import _compute_net_roe

    net_roe = _compute_net_roe(side, entry_price, float(current_quote), lev)
    if net_roe >= 0.0:
        return False, "HTF_WRONG_DIR_IN_PROFIT", {"net_roe": net_roe}

    attrs = getattr(frame, "attrs", {}) if frame is not None else {}
    if not isinstance(attrs, dict):
        attrs = {}
    resolved_5m = frame_5m if frame_5m is not None else attrs.get("df_5m")
    resolved_15m = frame_15m if frame_15m is not None else attrs.get("df_15m")

    from core.services.exits.authorized_position_exit import htf_cycle_exit_block_reason

    htf_block = htf_cycle_exit_block_reason(
        position,
        frame,
        frame_5m=resolved_5m,
        frame_15m=resolved_15m,
    )
    if htf_block is not None:
        return False, "HTF_WRONG_DIR_CYCLE_ACTIVE", {
            "net_roe": net_roe,
            "gate": htf_block,
        }

    # 1. 大週期三態已轉為反向或 CHOP 且虧損
    try:
        from core.gates.htf_regime_gate import classify_htf_three_state

        regime_state, regime_reason, _ = classify_htf_three_state(
            resolved_15m, resolved_5m, frame,
            symbol=(position or {}).get("symbol"),
        )
        is_opposite = (
            (side == "LONG" and regime_state == "BEARISH")
            or (side == "SHORT" and regime_state == "BULLISH")
        )
        if is_opposite or (regime_state == "CHOP" and net_roe <= -0.3):
            logger.warning(
                "🛑 [HTF_WRONG_DIRECTION_SL] symbol=%s side=%s regime=%s net_roe=%.2f%% → 方向錯誤及時停損",
                (position or {}).get("symbol", "?"), side, regime_state, net_roe,
            )
            return True, "EXIT_BY_HTF_WRONG_DIRECTION_SL", {
                "trigger": f"HTF_REGIME_{regime_state}",
                "regime_reason": regime_reason,
                "net_roe": net_roe,
            }
    except Exception:
        pass

    # 2. 5M 結構已明確破位反向且虧損達 -0.5% ROE
    if net_roe <= -0.5:
        try:
            from core.gates.htf_trend_lock import _resolve_pairs

            pairs = _resolve_pairs(frame, resolved_5m, resolved_15m)
            p5 = pairs.get("5m")
            if isinstance(p5, dict):
                if side == "LONG":
                    p5_broken = (
                        float(p5["close"]) < float(p5["mid"])
                        and float(p5["ma5"]) < float(p5["prev_ma5"])
                    )
                else:
                    p5_broken = (
                        float(p5["close"]) > float(p5["mid"])
                        and float(p5["ma5"]) > float(p5["prev_ma5"])
                    )
                if p5_broken:
                    logger.warning(
                        "🛑 [HTF_WRONG_DIRECTION_SL] symbol=%s side=%s 5M結構破位 net_roe=%.2f%% → 及時停損",
                        (position or {}).get("symbol", "?"), side, net_roe,
                    )
                    return True, "EXIT_BY_HTF_WRONG_DIRECTION_SL", {
                        "trigger": "5M_STRUCTURE_BROKEN_IN_LOSS",
                        "net_roe": net_roe,
                        "5m_close": p5["close"],
                        "5m_mid": p5["mid"],
                    }
        except Exception:
            pass

    return False, "HTF_WRONG_DIR_HOLD", {"net_roe": net_roe}
