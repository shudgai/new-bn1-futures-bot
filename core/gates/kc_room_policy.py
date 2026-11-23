"""Symbol-aware minimum KC half-channel room required for a new entry."""

from core.symbol_aliases import is_lobster_symbol

GENERIC_KC_HALF_CHANNEL_ROOM_RATIO = 0.25
CONFLUENT_KC_HALF_CHANNEL_ROOM_RATIO = 0.12
MEME_KC_HALF_CHANNEL_ROOM_RATIO = 0.10
GENERIC_KC_FULL_CHANNEL_ROOM_RATIO = 0.25
CONFLUENT_KC_FULL_CHANNEL_ROOM_RATIO = 0.15
LOBSTER_KC_FULL_CHANNEL_ROOM_RATIO = 0.05


def minimum_kc_half_channel_room_ratio(
    symbol: str | None, *, htf_confluent: bool = False,
) -> float:
    """Use the relaxed half-channel threshold only for Lobster."""
    if is_lobster_symbol(symbol):
        return MEME_KC_HALF_CHANNEL_ROOM_RATIO
    if htf_confluent:
        return CONFLUENT_KC_HALF_CHANNEL_ROOM_RATIO
    return GENERIC_KC_HALF_CHANNEL_ROOM_RATIO


def minimum_kc_full_channel_room_ratio(
    symbol: str | None, *, high_momentum: bool = False,
) -> float:
    """Return remaining room as a fraction of total KC width."""
    if is_lobster_symbol(symbol):
        return LOBSTER_KC_FULL_CHANNEL_ROOM_RATIO
    return (
        CONFLUENT_KC_FULL_CHANNEL_ROOM_RATIO
        if high_momentum else GENERIC_KC_FULL_CHANNEL_ROOM_RATIO
    )
