"""Retired percentage/ATR trailing exits; retained for import compatibility."""


def evaluate_hybrid_dynamic_exit(
    position, meta, current_price, quote_ms, snapshot, *, fee=0.0005, slippage=0.0001,
):
    """Hybrid trailing exits are disabled in favor of gross ROI ladder and rail turns."""
    return None, False, {"exit_policy": "GROSS_ROI_LADDER_AND_CONFIRMED_RAIL_TURN"}
