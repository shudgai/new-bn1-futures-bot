"""HTF Cycle End Exit Gate — 大週期「結束」即觸發平倉，比 htf_only_exit 更敏感。

規則：
- 持倉中每根 HTF K 線收盤後呼叫 evaluate_htf_cycle_ended_exit()。
- htf_cycle_ended_evidence() 返回非 None（FLAT 或反向趨勢）→ 立即放行平倉。
- 不等 15m 三線同時反向（那是 htf_only_exit 的更嚴格版本）。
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
    """判斷大週期是否已結束，決定是否平倉。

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

    # 取得大週期結束證據
    evidence = htf_cycle_ended_evidence(frame, side, frame_5m=frame_5m, frame_15m=frame_15m)
    if evidence is None:
        # 大週期仍在支撐持倉方向，續抱
        direction = htf_direction(frame, frame_5m=frame_5m, frame_15m=frame_15m)
        return False, f"HTF_CYCLE_ACTIVE_{direction}", {
            "htf_direction": direction,
            "held_side": side,
        }

    htf_state = evidence.get("htf_state", "")
    reason_code = evidence.get("reason", "HTF_CYCLE_ENDED")

    # 大週期五線進入 FLAT → 先平倉觀望，不立即反手
    if htf_state == "STATE_B_FLAT_EXIT":
        exit_reason = "EXIT_BY_HTF_CYCLE_ENDED_FLAT"
        logger.info(
            "🔚 [HTF_CYCLE_EXIT] symbol=%s side=%s state=FLAT → 大週期趨勢結束(走平)，平倉觀望。"
            " KC_mid=%.6f prev=%.6f ma5=%.6f ma15=%.6f",
            (position or {}).get("symbol", "?"), side,
            float(evidence.get("kc_middle") or 0),
            float(evidence.get("prev_kc_middle") or 0),
            float(evidence.get("ma5") or 0),
            float(evidence.get("ma15") or 0),
        )
        return True, exit_reason, {
            "htf_state": htf_state,
            "reason_code": reason_code,
            "primary_tf": evidence.get("primary_tf"),
            "kc_middle": evidence.get("kc_middle"),
            "ma5": evidence.get("ma5"),
            "ma15": evidence.get("ma15"),
        }

    # 大週期五線明確反轉 → 平倉，並標記允許反手評估
    if htf_state == "STATE_C_REVERSAL":
        exit_reason = "EXIT_BY_HTF_CYCLE_ENDED_REVERSAL"
        opposite_side = "SHORT" if side == "LONG" else "LONG"
        logger.info(
            "🔄 [HTF_CYCLE_EXIT] symbol=%s side=%s state=REVERSAL → 大週期趨勢反轉，平倉並標記可評估反手(%s)。"
            " KC_mid=%.6f prev=%.6f ma5=%.6f ma15=%.6f",
            (position or {}).get("symbol", "?"), side, opposite_side,
            float(evidence.get("kc_middle") or 0),
            float(evidence.get("prev_kc_middle") or 0),
            float(evidence.get("ma5") or 0),
            float(evidence.get("ma15") or 0),
        )
        return True, exit_reason, {
            "htf_state": htf_state,
            "reason_code": reason_code,
            "primary_tf": evidence.get("primary_tf"),
            "opposite_side_candidate": opposite_side,
            "allow_reversal_check": True,  # 告知上游可評估反手，但必須重新驗證開倉條件
            "kc_middle": evidence.get("kc_middle"),
            "ma5": evidence.get("ma5"),
            "ma15": evidence.get("ma15"),
            "line_slopes": evidence.get("line_slopes", {}),
        }

    # 其他未知狀態，安全返回不平倉
    return False, f"HTF_CYCLE_EXIT_UNKNOWN_STATE:{htf_state}", {}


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

    # 1. 大週期三態已轉為反向或 CHOP 且虧損
    try:
        from core.gates.htf_regime_gate import classify_htf_three_state

        regime_state, regime_reason, _ = classify_htf_three_state(
            resolved_15m, resolved_5m, frame,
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
