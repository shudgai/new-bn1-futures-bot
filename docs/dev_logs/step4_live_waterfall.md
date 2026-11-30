# Step 4 live waterfall exit

### [2026-11-30 16:39:09 UTC+8] - Modification Phase: Restore immediate Step 4 waterfall closes
- **Author**: Copilot SDK AI assistant
- **Target Files & Lines**: `core/engine.py` (`_instant_quote_exit`), `core/services/symbol_runner.py` (`execute_step4_live_waterfall_exit`), `core/services/exits/abnormal_candle_exit.py` (`live_adverse_waterfall_evidence`), `tests/test_intraday_instant_exit.py`
- **Modification Description**: Route Step 4-owned symbols through the immediate tick exit path. Require a fresh live 1m candle, use the preceding completed ATR and KC midline for waterfall confirmation, then close through `OrderGateway` and synchronize the state machine, trade tracker, and PaperAccount. Recognize `open_timestamp_ms` when validating position identity.
- **Trigger Reason & Requirement**: User reported that a 16:10 long position did not close immediately during a waterfall and requested the fix.
- **Verification & Test Status**: `tests/test_intraday_instant_exit.py` — 13 passed; tagged `tests/test_htf_cycle_exit_and_reentry.py` — 10 passed; close-fee regression — 1 passed; Python compilation and `git diff --check` passed. Broader Step 4/black-swan suites still have failures in stale-position healing and stop/hold expectations; these were not modified in this change. Runtime remains paper-only (`TRADING_ENABLED=false`, `DRY_RUN=true`).
