# Step 4 live waterfall exit

### [2026-11-30 16:39:09 UTC+8] - Modification Phase: Restore immediate Step 4 waterfall closes
- **Author**: Copilot SDK AI assistant
- **Target Files & Lines**: `core/engine.py` (`_instant_quote_exit`), `core/services/symbol_runner.py` (`execute_step4_live_waterfall_exit`), `core/services/exits/abnormal_candle_exit.py` (`live_adverse_waterfall_evidence`), `tests/test_intraday_instant_exit.py`
- **Modification Description**: Route Step 4-owned symbols through the immediate tick exit path. Require a fresh live 1m candle, use the preceding completed ATR and KC midline for waterfall confirmation, then close through `OrderGateway` and synchronize the state machine, trade tracker, and PaperAccount. Recognize `open_timestamp_ms` when validating position identity.
- **Trigger Reason & Requirement**: User reported that a 16:10 long position did not close immediately during a waterfall and requested the fix.
- **Verification & Test Status**: `tests/test_intraday_instant_exit.py` — 13 passed; tagged `tests/test_htf_cycle_exit_and_reentry.py` — 10 passed; close-fee regression — 1 passed; Python compilation and `git diff --check` passed. Broader Step 4/black-swan suites still have failures in stale-position healing and stop/hold expectations; these were not modified in this change. Runtime remains paper-only (`TRADING_ENABLED=false`, `DRY_RUN=true`).

### [2026-11-30 18:32:00 UTC+8] - Modification Phase: Send urgent safety exits without slippage delay
- **Author**: Copilot SDK AI assistant
- **Target Files & Lines**: `core/gateway/order_gateway.py` (`execute_intent` slippage gate), `core/testnet_account.py` (`close_position` urgent market close and retry), `tests/test_order_gateway.py`, `tests/test_testnet_account.py`
- **Modification Description**: Permit authorized urgent safety closes to proceed as reduce-only market orders despite ordinary slippage limits or pending order cleanup. Keep ordinary exits subject to existing controls; retain positions and set a short retry interval when emergency close execution is rejected.
- **Trigger Reason & Requirement**: User requested continuation of the emergency close fix and explicitly authorized deployment, restart, and commit.
- **Verification & Test Status**: Relevant Gateway, Testnet, waterfall/circuit-breaker, and HTF suites: 75 passed, 2 skipped; `git diff --check` passed. Restarted `binance-8006.service` without sudo; `/api/status` returned HTTP 200. Startup logs showed Step 4 dry-run and no restored position.

### [2026-12-02 08:34:20 UTC+8] - Modification Phase: Enforce entry-candle exit lock at account boundary
- **Author**: shudgai999 / Copilot SDK AI assistant
- **Target Files & Lines**: `core/services/exits/entry_candle_exit_lock.py` (`_frame_current_candle_open_ms`, `is_entry_candle_exit_locked`, `entry_candle_exit_allowed`); `core/paper_account.py` and `core/testnet_account.py` (`close_position`); `tests/test_entry_candle_exit_lock.py`; `tests/test_htf_cycle_exit_and_reentry.py`
- **Modification Description**: Use the authoritative cached 1m candle frame instead of wall-clock minute boundaries when enforcing the entry-candle lock. Only waterfall/emergency exits and explicit manual closes bypass the same-candle lock; account circuit-breaker and ordinary hard-stop reasons do not. Updated Paper and Testnet close boundaries and added long/short, stale-clock, and HTF fixture coverage.
- **Trigger Reason & Requirement**: User reported that a SHORT could still receive a hard-stop close in its entry candle and requested the remaining test failure be fixed before deployment.
- **Verification & Test Status**: Isolated candidate regression across the four relevant test files: 98 passed. Formal working-tree targeted tests: 21 passed with the service stopped. `git diff --check` passed. Restarted user-level `binance-8006.service` without sudo; API reports `is_running=true`, `paper_trading=true`, and zero positions. Trading activation remains blocked pending separate strategy/WAIT gates.
