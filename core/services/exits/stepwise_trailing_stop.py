"""
階梯移動鎖利防呆檢查模組 (High-Water Mark 硬保護)
規則：浮盈達 8% 啟動，之後每推進 5% 墊高一階，自最高浮盈回撤達 3% 立即市價平倉
"""
from typing import Dict, Any, Tuple


def check_stepwise_trailing_stop(position: Dict[str, Any], current_price: float) -> Tuple[bool, str]:
    """
    階梯移動鎖利防呆檢查（5x 槓桿 ROI 基準）
    規則：浮盈達 8% 啟動，之後每推進 5% 墊高一階，自最高浮盈回撤達 3% 立即市價平倉
    """
    # Retired percentage/ROI ratchet. Gross 1U ladder is evaluated centrally.
    return False, ""
    
    side = str(position.get("side") or "").upper()  # "LONG" 或 "SHORT"
    if side not in ("LONG", "SHORT"):
        return False, ""
    
    try:
        entry_price = float(position.get("entry_price") or 0.0)
        if entry_price <= 0:
            return False, ""
    except (KeyError, TypeError, ValueError):
        return False, ""
        
    try:
        leverage = float(position.get("leverage", 5.0) or 5.0)
    except (TypeError, ValueError):
        leverage = 5.0
    
    # 1. 計算當前即時槓桿浮盈百分比 (ROI %)
    if side == "LONG":
        price_diff_pct = (current_price - entry_price) / entry_price
    else:  # SHORT
        price_diff_pct = (entry_price - current_price) / entry_price
        
    current_roi = price_diff_pct * leverage * 100.0  # 轉為百分比，例如 9.3 代表 9.3%

    # 2. 更新並保存該筆持倉的歷史最高浮盈 (High-Water Mark，開倉時初始化為 0.0)
    peak_roi = max(float(position.get("peak_roi", 0.0) or 0.0), current_roi)
    position["peak_roi"] = peak_roi

    # 3. 判斷是否已達 8% 啟動門檻
    if peak_roi >= 8.0:
        # 計算目前所在階梯基準線（8%, 13%, 18%, 23%...）
        step_level = 8.0 + int((peak_roi - 8.0) // 5.0) * 5.0
        
        # 允許的最大回撤為 3%（同時確保至少保住該階梯對應的底線利潤）
        drawdown_from_peak = peak_roi - current_roi
        
        if drawdown_from_peak >= 3.0:
            reason = (
                f"觸發階梯移動鎖利平倉：最高浮盈 {peak_roi:.2f}%（階梯 {step_level:.1f}%），"
                f"當前浮盈 {current_roi:.2f}%，回撤 {drawdown_from_peak:.2f}% >= 3.0%"
            )
            return True, reason

    return False, ""
