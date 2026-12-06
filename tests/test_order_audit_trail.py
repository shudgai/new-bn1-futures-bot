import json

from core.services import order_audit_trail
from core.services.candle_data import log_entry_gate


def test_entry_gate_rejection_is_written_once_with_required_fields(
    tmp_path, monkeypatch,
):
    audit_path = tmp_path / "order_audit_trail.jsonl"
    monkeypatch.setattr(order_audit_trail, "AUDIT_LOG_FILE", str(audit_path))
    engine = type("Engine", (), {})()
    engine.account = type("Account", (), {"log": lambda *args: None})()

    log_entry_gate(
        engine,
        "龙虾/USDT",
        "LONG",
        "POST_EXIT_REENTRY",
        "BLOCKED_STALE_PRE_EXIT_SIGNAL",
        1_700_000_000_000,
        detail="test",
    )
    log_entry_gate(
        engine,
        "龙虾/USDT",
        "LONG",
        "POST_EXIT_REENTRY",
        "BLOCKED_STALE_PRE_EXIT_SIGNAL",
        1_700_000_000_000,
        detail="duplicate",
    )

    entries = [json.loads(line) for line in audit_path.read_text().splitlines()]
    assert len(entries) == 1
    assert {
        "iso_time", "symbol", "side", "stage", "gate", "reason",
        "signal_bar_ms",
    } <= entries[0].keys()
    assert entries[0]["symbol"] == "龙虾/USDT"
    assert entries[0]["side"] == "LONG"
    assert entries[0]["gate"] == "POST_EXIT_REENTRY"
    assert entries[0]["reason"] == "BLOCKED_STALE_PRE_EXIT_SIGNAL"
    assert entries[0]["signal_bar_ms"] == 1_700_000_000_000
