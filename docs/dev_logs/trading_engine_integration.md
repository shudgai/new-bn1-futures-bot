### [2026-09-17 06:48:40 UTC+8] - Modification Phase: Repair strategy integration and exit state persistence
- **Author**: shudgai999 / Codex
- **Target Files & Lines**: `core/services/symbol_runner.py` entry dispatch and exit observation persistence; `core/services/exits/dual_track_exit_service.py` state keys; `core/testnet_account.py` refresh and close retry classification; `core/engine.py` shadow status contract; corresponding runner, persistence, status and close-deduplication tests.
- **Modification Description**: Pass the explicit direction and unpack the entry strategy tuple. Persist ratchet peaks and confirmed swing extrema before asynchronous operations, restore them through testnet refresh, and copy nested state to keep later peak changes detectable. Restore the pre-refactor BTC shadow status response. Recognize DualTrackExit as a strategy close for the existing 30-second failure cooldown while retaining immediate manual overrides. Run the lifecycle test with the available AnyIO backend instead of the missing pytest-asyncio plugin.
- **Trigger Reason & Requirement**: User authorized corrections to four reproduced review findings. Entry/exit formulas and risk parameters are unchanged. Concurrent strategy-interface edits were reverted by the other editor; integration follows the current explicit-side interface. Concurrent diagnostic additions and untracked scripts are preserved.
- **Verification & Test Status**: Isolated copies omit `.env` and account data; fake exchanges perform no network orders. Focused suite: 24 passed (before corrections: 12 failed, 12 passed). Required trading suites plus testnet/account lifecycle: 223 passed, 80 failed, 2 skipped. All 75 required-suite failures match the original review; the additional five account failures also reproduce on the unchanged pre-fix copy. Four existing FastAPI deprecation warnings remain in the focused suite. No service restart, deployment, commit or push performed.


### [2026-09-30 15:00:59 UTC+8] - Modification Phase: Entry gate consistency
- **Author**: shudgai999 / Codex
- **Target Files & Lines**: core/engine.py structured entry; pure_trend_v2.py evaluation diagnostics; symbol_runner.py; services/api.py; tests/test_entry_gate_consistency.py
- **Modification Description**: Remove duplicate obsolete preflight; expose actual shared evaluation rejection, remove guessed MA15 diagnosis.
- **Trigger Reason & Requirement**: User requested correction after missed-entry audit. Preserve current strategy filters and exits.
- **Verification & Test Status**: 59 targeted tests passed; compile and diff checks passed. Legacy boundary fixture also fails unmodified HEAD; no database reseed for isolated in-memory tests.

### [2026-09-30 16:24:02 UTC+8] - Modification Phase: Missed breakout continuation
- **Author**: shudgai999 / Codex
- **Target Files & Lines**: pure_trend_v2.py outside_continuation_side/evaluate_v2_frame; tests/test_missed_breakout_continuation.py; tests/test_entry_gate_consistency.py
- **Modification Description**: Allow adjacent directional outside closes to continue after missed initial entry, bypass consolidation and second-bar-only restriction for continuation. Preserve live rail, extreme break and all other gates.
- **Trigger Reason & Requirement**: Explicit user request for later continuation entries.
- **Verification & Test Status**: 89 targeted tests passed; isolated in-memory accounts, no reseed or external orders; diff check passed.

### [2026-09-30 16:46:38 UTC+8] - Modification Phase: First adverse body after doji
- **Author**: shudgai999 / Codex
- **Target Files & Lines**: doji_reversal_exit.py; engine._instant_quote_exit; symbol_runner; dual_track_exit_service; test_doji_reversal_exit.py
- **Modification Description**: Confirmed doji <=25% followed by live adverse body >=0.5 prior closed ATR triggers durable full close. Fast cached-frame path, no REST or scan lock.
- **Trigger Reason & Requirement**: User explicitly approved thresholds and requested first-candle exit.
- **Verification & Test Status**: 117 targeted tests passed; compile and diff checks passed; isolated mocked account, no DB reseed.

### [2026-09-30 16:51:42 UTC+8] - Modification Phase: Advancing momentum exhaustion entry filter
- **Author**: shudgai999 / Codex
- **Target Files & Lines**: pure_trend_v2.advancing_body_rejection; engine fresh snapshot and submit revalidation; entry momentum tests
- **Modification Description**: Enforce ignition body 50%, prior closed ATR 0.5, adverse wick 1.5x and LONG wick 40%; original episode anchor; precise rejection logs.
- **Trigger Reason & Requirement**: Explicit user entry filter request with restart authorization.
- **Verification & Test Status**: 132 targeted tests passed; compile and diff checks passed. Isolated accounts; no DB reseed required.

### [2026-09-30] - Modification Phase: Restore tick profit protection
- **Author**: shudgai999 / Codex
- **Problem**: The runner read quantity instead of qty; the dedicated trade callback only checked doji exits. PEPE paper fill records show 16:47:05 entry and 16:59:49 midpoint close (UTC+8).
- **Change**: Route profit protection and initial ATR stops through the cached-data tick service; positive-peak 25% drawdown, fixed 0.8 ATR retracement and observed outer-band live-MA3 reversal. Persist position-bound peaks and retries, reuse account close locking, and remove duplicate runner rules. Update the UI status.
- **Validation**: 163 relevant tests passed, including 21 new cases and isolated paper/fake-testnet reload and concurrent reduce-only market closing. Twenty additional legacy failures reproduced on untouched HEAD; required legacy suites and AIDAN specification files are absent. Syntax and diff checks passed.

### [2026-09-30] - Modification Phase: Replace legacy exits with peak trailing
- **Author**: shudgai999 / Codex
- **Latest Scope**: Final user instruction supersedes the unshipped three-stage/TP1 proposal. Full-close peak trailing arms at 1.5 entry ATR or 5% estimated net return on opening margin, then closes beyond 0.4 ATR or at 20% peak net drawdown.
- **Change**: Shared tick/account evaluator; remove midpoint, MA3, doji and closed-swing authorities and legacy state initialization. Migrate position/metadata, preserve verified peaks and independent hard risks; ticker no longer waits for REST or scan locks. Update dashboard and reason logs.
- **Validation**: 219 relevant tests pass, including 23 new policy cases and real account classes with isolated paper/fake-testnet persistence/concurrency. Retired-rule tests now assert no exit authority. Missing AIDAN/legacy suite limitations remain; no exchange test orders.

### [2026-11-27 03:38:02 UTC+8] - Modification Phase: HTF cycle and entry-candle exit protection
- **Author**: shudgai999 / Copilot
- **Target Files & Lines**: `core/gates/htf_trend_lock.py`; `core/services/symbol_runner.py`; `core/services/exits/entry_candle_exit_lock.py`; `core/services/exits/hard_stop_service.py`; `core/testnet_account.py`; related account, exit, HTF-cycle and breaker tests.
- **Modification Description**: Enforce new higher-timeframe five-line cycle entry/exit validation, prevent ordinary exits on the actual entry candle while preserving verified catastrophe/account-level exits, disable per-position hard stops, reset stale exit state for newly synchronized exchange positions, block automatic entries without a market snapshot, and initialize manual partial-close authorization state.
- **Trigger Reason & Requirement**: User requested the next HTF cycle entry after five-line reversal exits, no same-candle hard stop except waterfall, repair of failing tests, and deployment/restart/commit.
- **Verification & Test Status**: Focused account, breaker, HTF-cycle and entry-candle suites: 180 passed, 2 skipped; `compileall` and `git diff --check` passed. No exchange orders were sent. WAIT implementation/safety gates remain BLOCK or NOT_TESTED, so deployment/restart is withheld.

### [2026-11-27 04:09:27 UTC] - Modification Phase: WAIT and KC2BAR authority execution
- **Author**: shudgai999 / Copilot
- **Target Files & Lines**: `core/services/symbol_runner.py` authority discovery/arbitration and runner dispatch; `core/services/wait_entry_authority.py` live trigger identity, lifecycle and durable arbitration; `core/engine.py` shared submit lock, fresh account reconciliation and half-wallet sizing; Paper/Testnet account and final execution-firewall paths; WAIT/KC2BAR regression tests.
- **Modification Description**: Connect the independent WAIT evaluator to the real symbol-runner path; restrict both authorities to verified 1m frames; refresh Testnet account state under the shared submit lock; apply the approved half-wallet/fee-safe capital cap; preserve stable client order identity, claim reconciliation, account safety and fail-closed opposite-authority arbitration. WAIT remains independent of KC/MA strategy filters.
- **Trigger Reason & Requirement**: User authorized implementing and testing WAIT/KC2BAR execution after reports that WAIT code was unreachable and blocked by unrelated strategy gates.
- **Verification & Test Status**: WAIT/authority/firewall/KC2BAR suite: 81 passed, including all four LOBSTER/CAP × LONG/SHORT Paper and Testnet paths, order reconciliation, restart and conflict-arbitration persistence. Account/math/entry-candle/HTF/breaker subset: 64 passed, 2 skipped. `python3 -m compileall` and `git diff --check` passed. A separate legacy strict-entry/step4 run has 46 failures; every failure also reproduces on committed baseline `f56180a3`, with no new failure introduced. No exchange orders were sent. `binance-8006.service` is not installed/registered on this host; deployment and restart are unavailable. WAIT source gates passed; `TRADING_GATE = BLOCK` pending runtime/deployment verification.

### [2026-11-27 04:15 UTC] - Incident: stale runtime and entry-candle exit protection
- **Finding**: The running API process had started at 00:52:04 UTC, before the entry-candle protection commit `f56180a3` (03:40:03 UTC). The unit is a user-scoped service at `/home/shudgai999/.config/systemd/user/binance-8006.service`; the earlier system-scope check incorrectly reported it unavailable. The available journal excerpt did not identify the exact close reason for the two reported trades.
- **Action**: Confirmed Paper Trading mode and no open positions, then restarted the user-scoped service at 04:14:44 UTC. The refreshed API is healthy and reports ordinary strategy exits disabled during the entry candle; verified no exchange orders were sent.
- **Verification**: `tests/test_entry_candle_exit_lock.py` and `tests/test_channel_position_hard_stop_disabled.py`: 21 passed. No source-code change was needed in this incident; the existing fix is in `f56180a3`, with current source at `c966e5f2`. Generated runtime state and the pre-existing backup were excluded from the documentation commit.

### [2026-11-27 04:29 UTC] - Prompt update and user-scoped restart
- **Target**: `prompts/qwen_trading_engine.md`
- **Change**: Updated entries to use KC middle + MA5 + MA15 core alignment with MA3 and candle-color confirmation; added peak/valley turn exits and refreshed the response schema. Preserved the prior owner instruction: no per-position price hard stop, with only verified waterfall and independent account-level safety exceptions during the entry candle.
- **Action & Verification**: Confirmed Paper Trading mode with no open positions, restarted `binance-8006.service`, and verified the API returned healthy with the entry-candle exit policy. No live orders were sent. This was a prompt/documentation update only; Python prompt-field propagation and strategy code were not changed or verified.

### [2026-11-30 07:07 UTC+8] - DataFrame truthiness in symbol scan
- **Target**: `core/engine.py`; `core/gates/central_entry_gate.py`; `core/paper_account.py`; `tests/test_central_entry_gate.py`.
- **Change**: Format exceptions returned by `asyncio.gather` from the original exception traceback; replace DataFrame fallback `or` expressions with explicit `None`/empty checks; normalize snapshot `candles` DataFrames to records before iteration. Add regression coverage for DataFrame and empty-frame fallbacks.
- **Verification**: Focused regression tests: 5 passed. `compileall` and `git diff --check` passed. A broader scan/entry test run had 30 failures and 38 passes, including dry-run and strategy-gate cases; a complete scan-to-open dry run is therefore not verified. No deployment, restart, or exchange order was performed.
- **WAIT Gates**: LONG/SHORT, LOBSTER/CAP, live trigger, ATR, bridge, dedupe, consumption, persistence, restart, order safety, and arbitration are NOT_TESTED; doji classification is PASS for specification/static helper trace only. `TRADING_GATE = BLOCK`.

### [2026-12-01 06:07 UTC+8] - Restore historical entry markers on chart
- **Target**: `services/api.py`; `tests/test_chart_kline_freshness.py`.
- **Change**: Keep each valid Paper OPEN fill marker even after its position is closed, alongside the existing CLOSE marker. Add regression coverage for historical closed trades.
- **Verification**: Chart tests in an isolated project copy: 13 passed. A test run in the working tree also passed 13 cases but the safety sentinel reported changes to `data/wait_entry_state.json` and `data/paper_account.json`; existing state was preserved and not restored. No service restart, deployment, or commit was performed.

### [2026-12-01 06:09 UTC+8] - Apply Step 4 risk exits to live quote stream
- **Target**: `core/services/symbol_runner.py`; `tests/test_step4_pipeline_hard_stop_and_exit.py`.
- **Change**: Run the existing P0/P1/P2 tick-stop evaluator on Step 4 aggTrade/mark-price ticks even when the cached K-line frame is absent or stale; update the net-ROE peak on observed ticks and record the triggering quote timestamp. Keep thresholds unchanged and retain live-waterfall priority.
- **Finding**: The Paper ledger has eight close records, seven with negative close PnL (opening fees are logged separately). The recorded P0 triggers are near the configured -2.5% ROE threshold; available records lack tick-by-tick timing, so they do not prove every close was late. The live Step 4 quote path did omit those tick-stop checks, allowing exits to wait for the slower pipeline.
- **Verification**: Isolated `test_step4_pipeline_hard_stop_and_exit.py`: 11 passed. No service restart, deployment, or commit was performed.

### [2026-12-01 00:57:39 UTC+8] - Modification Phase: Block Paper entries during consolidation
- **Author**: shudgai999 / Copilot
- **Target Files & Lines**: `core/services/symbol_runner.py` Step4 Paper entry authorization; `tests/test_htf_only_entry_and_exit.py`.
- **Modification Description**: Apply the existing closed-candle Paper consolidation precondition to HTF-only and pivot-flip entries instead of allowing those routes to skip it. Added LONG/SHORT regression coverage for HTF-only entries in a consolidating market.
- **Trigger Reason & Requirement**: User requested that the bot not open positions during consolidation.
- **Verification & Test Status**: Isolated HTF-only and Paper entry suites: 12 passed. No deployment, service restart, or exchange order was performed.

### [2026-12-01 07:21 UTC+8] - Modification Phase: Earlier confirmed 5M pivot exits
- **Author**: shudgai999 / Copilot
- **Target Files & Lines**: `core/gates/true_pivot_gate.py`; `core/services/exits/htf_two_stage_exit.py`; `tests/test_htf_two_stage_exit_and_reentry.py`; `tests/test_htf_cycle_exit_and_reentry.py`.
- **Modification Description**: Give a valid post-entry, CLOSED 5M three-point pivot exit authority before the later two-stage swing-break requirement. LONG requires a local confirmed peak and a bearish confirmation close below both the pivot body midpoint and MA5; SHORT mirrors this. Require consecutive 5M timestamps and valid OHLC. The dedicated pivot exit does not wait for 15M reversal.
- **Trigger Reason & Requirement**: User reported late exits despite the 5M middle channel turning down and a three-point pivot forming.
- **Verification & Test Status**: The affected HTF, execution, chart and WAIT suites passed (178 passed, 4 warnings) after correcting a Step4 5M fixture. An earlier expanded pivot run reported 47 passed and 4 failures; all four reproduce on the pre-fix committed baseline. A working-tree test run overlapped the active service and detected runtime state-file changes; the source of those changes was not established, and the files were preserved. With Owner approval to load the entire dirty worktree, the user service was restarted and the API reported Paper mode, running, with one position. Runtime logs repeatedly report `WATERFALL_EVIDENCE_INVALID` with a missing numeric value; emergency-exit readiness is not verified.

### [2026-12-01 08:18 UTC+8] - Resolve PaperAccount runtime name
- **Target**: `core/services/execution_manager.py`; `tests/test_unified_pipeline.py`.
- **Change**: Import `PaperAccount` in the position pipeline before its runtime type check. Add a held-position regression test with a mocked close.
- **Verification**: Focused isolated tests passed; the new regression reproduces `NameError` on the committed pre-fix source. No exchange order was placed. CAS showed an OPEN position while the Paper account, tracker and state machine showed flat; this requires manual reconciliation before deployment or restart. WAIT runtime gates remain unverified and `TRADING_GATE = BLOCK`.

### [2026-12-01 08:25 UTC+8] - Extend chart history for older entry markers
- **Target**: `web/index.html`; `tests/test_chart_kline_freshness.py`.
- **Change**: Request 500 one-minute candles instead of 200, matching the API's existing maximum, so older trade markers remain within the chart's loaded range.
- **Verification**: The isolated chart suite passed 13 tests. The running service returned the 05:00 Paper LONG entry with the larger range, and a browser check rendered it alongside historical markers. The HTML update was served without a restart; no trading state was changed. Markers older than the loaded 500 candles remain outside the chart.
