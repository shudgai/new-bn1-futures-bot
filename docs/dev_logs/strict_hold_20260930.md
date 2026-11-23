# Strict swing holding

Historical early closes were caused by the 0.8-ATR spike rule. After reviewing logs, the user explicitly removed that rule. Strategy exits now use strict KC midpoint breach, large-profit 25% drawdown, or confirmed one-minute swing breaks. Retired pending exits and fixed profit tiers are invalidated; account/initial hard stops remain. See reports/strict_hold_20260930/README.md.

## Follow-up: dual-trend hold and reversal retry (2026-11-14)

Automated ordinary exits now require both a post-entry, closed-candle KC middle-line reversal and an opposing higher-timeframe macro trend. Missing, stale, or invalid evidence blocks the ordinary exit. Existing verified emergency exits remain separate.

After a successful close with both reversals confirmed, the opposite side is evaluated through the existing entry and account-safety gates. A veto leaves the account flat and persists a retry ticket; each fresh snapshot revalidates both trends and retries while the reversal remains valid. The ticket is cleared if either trend reverts or the opposite position opens.

Validation: `tests/test_dual_trend_exit_gate.py`, `tests/test_profit_pivot_exit.py`, and the focused pipeline retry case passed (126 tests). The broader combined run reported 24 failures, 221 passes, and 1 skip; the failing legacy exit assertions expect older single-KC, pivot-only, or profit-lock authorization behavior. They were not changed to weaken the dual-trend gate.

### [2026-11-23 08:27:16 UTC+8] - Modification Phase: Early Hold Safety Exceptions
- **Author**: Codex / shudgai999
- **Target Files & Lines**: `core/strategies/kc_ma_oi_meme_strategy.py` (`StrategyConfig`, P1/P2/P3 holding decisions); `core/services/symbol_runner.py` (live quote wiring, peak persistence, stop reconciliation)
- **Modification Description**: Preserve the five completed-bar P3 hold while allowing live hard-stop/P1 exits, configurable spike profit-lock exits, and closed-bar structural failure exits. Persist intrabar peaks and block same-minute re-entry after a close.
- **Trigger Reason & Requirement**: Protect early positions against false breakouts and protect rapid profits from full giveback without allowing ordinary pullbacks to bypass the minimum hold.
- **Verification & Test Status**: `python3 -m py_compile core/strategies/kc_ma_oi_meme_strategy.py core/services/symbol_runner.py` and `git diff --check` passed; automated tests were not run.

### [2026-11-23 08:34:49 UTC+8] - Modification Phase: Paper Balance and Position History Persistence
- **Author**: Codex / shudgai999
- **Target Files & Lines**: `services/api.py` (shared paper ledger, persisted Step 4 position hydration, merged position/trade history); `core/services/symbol_runner.py` (opening metadata on partial/full settlements)
- **Modification Description**: Unified `/api/status` and high-frequency `/api/prices` balance/realized-PnL values on the resumed `PaperAccountTracker`. API snapshots now restore persisted Step 4 positions and merge them with legacy account positions. Settlement records carry the original open timestamp and entry reason, and trade history reconstructs opening rows (marking any live remainder OPEN).
- **Trigger Reason & Requirement**: The prices poll overwrote the dashboard's paper-ledger balance with a separate legacy account fixed at 150 USDT; positions and opening rows could vanish when the legacy account was non-empty or after an API restart.
- **Verification & Test Status**: `python3 -m py_compile services/api.py core/services/symbol_runner.py` and `git diff --check` passed; automated tests were not run.

### [2026-11-23 08:39:06 UTC+8] - Modification Phase: MA Cross Gate Enforcement
- **Author**: Codex / shudgai999
- **Target Files & Lines**: `core/services/ema_cross_entry_service.py`, `core/gates/ma5_ma15_cross_entry_gate.py`, `core/services/symbol_runner.py`, `core/engine.py`
- **Modification Description**: MA5/MA15 crossover candidates are revalidated and cannot bypass the existing MacroCandleStructureGate, trend-riding gate, or MA5/MA15 cross validation.
- **Trigger Reason & Requirement**: Ensure crossover signals use the configured MA5/MA15 strategy filters and remain subject to the existing trend authorization.
- **Verification & Test Status**: Python compilation and `git diff --check` passed; automated tests were not run.

### [2026-11-23 08:44:00 UTC+8] - Correction: Remove Unconfigured MA25 Filter
- **Author**: Codex / shudgai999
- **Target Files & Lines**: `core/services/ema_cross_entry_service.py`, `core/gates/ma5_ma15_cross_entry_gate.py`
- **Modification Description**: Removed the unintended MA25 calculations and MA5/MA25 entry requirements. This strategy uses MA5 and MA15 only; crossover entries continue to require the existing MA5/MA15 confirmation and trend gates.
- **Trigger Reason & Requirement**: User clarified MA25 is not part of the configured strategy.
- **Verification & Test Status**: Pending final `py_compile` and `git diff --check`; automated tests were not run.
