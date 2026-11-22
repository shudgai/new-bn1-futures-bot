"""Retired percentage trailing exit adapter."""


def evaluate_staged_trailing_exit(position, current_price, macro_trend):
    """No-op compatibility adapter; the shared gross ROI ladder owns profit exits."""
    return False, None, {"exit_policy": "GROSS_ROI_LADDER_AND_CONFIRMED_RAIL_TURN"}
