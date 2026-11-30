import pandas as pd
from core.gates.pipeline import EntryGatePipeline
from core.services.entry_contract import entry_consolidation_problem
from core.services.strategies.unified_entry_strategy import validate_ma_alignment


def with_chop_history(data):
    data = [row.copy() for row in data]
    first = data[0].copy()
    first_timestamp = 12 * 60_000
    for index, row in enumerate(data):
        row['timestamp'] = first_timestamp + index * 60_000
    data[-1].setdefault('atr', 10)
    data[-1].setdefault('ma15', first['ma15'])
    data[-1].setdefault('ma5', first['ma5'])
    for key in ('kc_lower', 'kc_middle', 'kc_upper'):
        data[-1].setdefault(key, data[-2][key])
    padding = []
    for offset in range(10, 0, -1):
        row = first.copy()
        row['timestamp'] = first_timestamp - offset * 60_000
        row['is_closed'] = True
        padding.append(row)
    return pd.DataFrame(padding + data)


def test_trend_alignment_gate_blocks_short_when_ma5_is_above_ma15():
    """A short is rejected when MA5 is above MA15."""
    data = [
        # Bar 1 (prev closed)
        {'timestamp': 1000, 'open': 100, 'high': 110, 'low': 90, 'close': 105,
         'atr': 10, 'kc_lower': 90, 'kc_middle': 100, 'kc_upper': 110,
         'ma5': 102, 'ma15': 100, 'is_closed': True},
        # Bar 2 (last closed) - KC middle increases (kc_slope = 2) -> UP
        {'timestamp': 2000, 'open': 105, 'high': 115, 'low': 95, 'close': 110,
         'atr': 10, 'kc_lower': 92, 'kc_middle': 102, 'kc_upper': 112,
         'ma5': 104, 'ma15': 100, 'is_closed': True},
        # Bar 3 (live forming)
        {'timestamp': 3000, 'open': 110, 'high': 110, 'low': 90, 'close': 90, 'is_closed': False}
    ]
    data[-1].update(ma5=103, ma15=100, atr=10)
    frame = with_chop_history(data)

    passed, reason = validate_ma_alignment(frame, 'SHORT', quote=90)
    assert passed is False
    assert reason == 'REJECT: MA_ALIGNMENT_MISMATCH'


def test_trend_alignment_gate_passes_when_aligned():
    """A short passes when MA5 and the quote are below MA15 and MA5."""
    data = [
        # Bar 1 (prev closed)
        {'timestamp': 1000, 'open': 100, 'high': 110, 'low': 90, 'close': 95,
         'atr': 10, 'kc_lower': 90, 'kc_middle': 100, 'kc_upper': 110,
         'ma5': 98, 'ma15': 102, 'is_closed': True},
        # Bar 2 (last closed) - KC middle decreases (kc_slope = -2) -> DOWN
        {'timestamp': 2000, 'open': 95, 'high': 100, 'low': 85, 'close': 88,
         'atr': 10, 'kc_lower': 88, 'kc_middle': 98, 'kc_upper': 108,
         'ma5': 96, 'ma15': 101, 'is_closed': True},
        # Bar 3 (live forming)
        {'timestamp': 3000, 'open': 88, 'high': 90, 'low': 80, 'close': 80, 'is_closed': False}
    ]
    data[-1].update(ma5=95, ma15=100, atr=10)
    frame = with_chop_history(data)

    passed, reason = validate_ma_alignment(frame, 'SHORT', quote=80)
    assert passed is True
    assert reason == 'PASSED'


def test_ma_overlap_consolidation():
    """Twelve closed bars of narrow, repeated MA crosses are rejected as chop."""
    data = [
        {'timestamp': 1000, 'open': 100, 'high': 110, 'low': 90, 'close': 105,
         'atr': 10, 'kc_lower': 90, 'kc_middle': 100, 'kc_upper': 110,
         'ma5': 102, 'ma15': 100, 'is_closed': True},
        {'timestamp': 2000, 'open': 105, 'high': 115, 'low': 95, 'close': 110,
         'atr': 10, 'kc_lower': 92, 'kc_middle': 102, 'kc_upper': 112,
         'ma5': 101, 'ma15': 100, 'is_closed': True},
        {'timestamp': 3000, 'open': 110, 'high': 110, 'low': 90, 'close': 90, 'is_closed': False}
    ]
    data[-1].update(ma5=101, ma15=100, atr=10)
    frame = with_chop_history(data)
    closed_indices = frame.index[frame['is_closed'].astype(bool)][-12:]
    frame['ma5'] = frame['ma5'].astype(float)
    frame['ma15'] = frame['ma15'].astype(float)
    for index, value in zip(
        closed_indices,
        [100.01, 99.99] * 6,
    ):
        frame.loc[index, 'ma5'] = value
        frame.loc[index, 'ma15'] = 100.0

    assert entry_consolidation_problem(frame, 90, side='SHORT') == (
        'BLOCKED_MA5_MA15_CROSS_CHOP'
    )


def test_anti_top_fading_gate():
    """The short-side bullish-structure veto remains active."""
    data = [
        {'timestamp': 1000, 'open': 100, 'high': 110, 'low': 90, 'close': 105,
         'atr': 10, 'kc_lower': 90, 'kc_middle': 100, 'kc_upper': 110,
         'ma5': 102, 'ma15': 100, 'is_closed': True},
        {'timestamp': 2000, 'open': 105, 'high': 115, 'low': 95, 'close': 110,
         'atr': 10, 'kc_lower': 92, 'kc_middle': 102, 'kc_upper': 112,
         'ma5': 106, 'ma15': 100, 'is_closed': True},
        {'timestamp': 3000, 'open': 110, 'high': 110, 'low': 90, 'close': 108, 'is_closed': False}
    ]
    data[-1].update(ma5=105, ma15=100, atr=10)
    frame = with_chop_history(data)
    diagnostics = {}
    pipeline = EntryGatePipeline()
    pipeline.gates = []
    pipeline.set_market_regime_provider(lambda _: 'TRENDING')
    result = pipeline.authorize(
        {'side': 'SHORT', 'type': 'TRIGGER_A_KC_BREAKOUT'},
        frame,
        104,
        symbol='TEST/USDT',
        diagnostics=diagnostics,
    )

    assert result is None
    assert diagnostics.get('reason') == 'BULL_TREND_NO_SHORT'
