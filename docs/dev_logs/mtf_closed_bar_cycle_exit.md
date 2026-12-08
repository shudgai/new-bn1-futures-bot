# MTF closed-bar entry and cycle-exit safeguards

## 2026-11-16

- **Scope**: MTF KC state-machine entry finality, same-minute close/re-entry protection, cycle-exit confirmation, and emergency-exit authorization.
- **Changes**: Require a directionally aligned completed 1m candle and matching live-candle direction at final MTF entry validation. Prevent same-1m-bar re-entry after a close. Persist ordinary MTF exits until a completed adverse 1m candle confirms the close; keep account-level hard stops, market circuit breakers, and verified waterfall exits available. Block unrelated mid-cycle strategy exits.
- **Bug fix**: Preserve raw candle and position timestamps in pending-exit state, then normalize them consistently when comparing. This prevents synthetic millisecond timestamps from being interpreted as seconds again and re-arming the exit instead of recognizing the confirming bar.
- **Focused verification**: `pytest -q tests/test_mtf_kc_state_machine.py tests/test_math_execution_gate.py` — 54 passed. Python compilation and `git diff --check` passed.
- **Broader verification**: An additional entry/firewall and KC breakout selection completed with 213 passed and 30 failed. Failures are in `tests/test_strict_entry_contract.py` and `tests/test_kc_bb_squeeze_breakout.py`; these assertions were not changed and are not represented as passing.
- **Runtime verification**: Restarted the user-level `binance-8006.service`. `/api/status` reports the service running in paper mode for 龙虾/USDT and 1000PEPE/USDT; the existing 龙虾 SHORT and 1000PEPE LONG paper positions remained present. No live orders were submitted.

## 2026-11-16 — Hold through MTF pullbacks

- **Change**: MTF position exits now use the last two completed 15m KC midlines to determine cycle direction. An in-progress 15m pullback or live slope classified as FLAT/DOWNTREND cannot close a LONG while the completed midline remains rising (and vice versa for SHORT). A continuing trend cancels any stale pending cycle-exit confirmation; missing completed direction fails closed and cannot confirm an old cycle exit.
- **Regression coverage**: Added LONG/SHORT tests for live pullbacks against the completed trend and pending-exit cancellation, plus invalid-HTF pending-exit retention. Initialized the post-close reversal flag for the new direction path.
- **Verification**: `pytest -q tests/test_mtf_kc_state_machine.py tests/test_math_execution_gate.py tests/test_short_exit_and_direction_valve.py` — 71 passed. Python compilation and `git diff --check` passed.

## 2026-11-16 — Confirm lower-timeframe midline reversal

- **Problem evidence**: The active 1000PEPE MTF LONG was held because the exit gate considered only the 15m midline, whose last completed values were still rising. At the same snapshot, completed 1m closes were below a falling 1m KC midline. Diagnostic `STRUCTURE_EXIT_PROBE` authorization logs were not actual close orders.
- **Change**: For MTF positions, close after two consecutive post-entry completed 1m candles both finish beyond the KC midline against the position while the 1m midline moves against it. This applies symmetrically to LONG and SHORT, rejects live/incomplete candles and malformed OHLC, and routes the close through the existing MTF exit authority. Account emergency and waterfall exits retain priority.
- **Verification**: Added evaluator and execution-wiring regressions for both directions, insufficient confirmation, pre-entry bars, and 1000PEPE LONG while 15m remains rising. `pytest -q tests/test_mtf_kc_state_machine.py tests/test_math_execution_gate.py tests/test_short_exit_and_direction_valve.py` — 78 passed; Python compilation and `git diff --check` passed.

## 2026-11-16 — Require macro and midline reversal; allow immediate reverse entry

- **Change**: Removed the 1m-only MTF exit path. An ordinary MTF exit now requires both the live 15m macro state and the last completed 15m KC midline direction to reverse against the position; neutral, flat, mismatched, or invalid direction holds the position and cancels stale pending exit confirmation. Account emergencies and verified waterfalls remain immediate.
- **Reverse entry**: After a confirmed cycle-reversal close succeeds, evaluate the opposite-side MTF entry in the same pipeline pass without a post-close cooldown. A persisted, one-shot ticket binds the opposite side, reversal reason, actual close timestamp, and current 1m bar. The entry firewall, final entry contract, position-flat check, market validation, and account/risk gates remain mandatory; failed persistence or stale/mismatched tickets fail closed.
- **Regression coverage**: Added LONG/SHORT direction-mismatch holds and an immediate same-bar reverse-entry execution test. Removed obsolete 1m-only reversal tests.

## 2026-11-17 — Block MTF entries in consolidation

- **Change**: MTF entries now run the existing closed-candle consolidation blacklist in strict mode before authorization. It blocks range/chop conditions such as flat KC midlines, repeated MA/KC crossings, low-trend Donchian ranges, and invalid or insufficient history. This applies to normal and immediate reverse entries.
- **Cooldown**: The blacklist is called with `cooldown_bars=0`; same-bar reverse eligibility remains governed by the persisted close ticket and all other entry/risk gates.
- **Regression coverage**: Added an MTF entry test asserting that the consolidation veto blocks a short candidate without introducing a cooldown.

## 2026-11-17 — Allow colorless immediate MTF reversals

- **Change**: A validated same-bar reversal from SHORT to LONG or LONG to SHORT no longer requires the previous completed 1m candle or current live candle to match the entry direction. The rule is limited to the persisted MTF reversal ticket; ordinary entries keep their candle-color requirements.
- **Safety**: HTF/LTF direction, MA/KC alignment, strict consolidation filtering, quote validity, account checks, and final same-bar ticket validation remain required. Stale deferred candidates are not reused for this reversal.
- **Regression coverage**: Added colorless evaluator and final-gate checks for both reversal directions, plus entry-method flag validation.

## 2026-11-17 — Add 15m midline-hold MTF entries

- **Trigger**: Reuse the existing 15m MTF slope classification. A directional candidate is created when two consecutive closed 1m closes and the latest quote are strictly above the current 15m KC middle for LONG, or strictly below for SHORT. This continuation signal does not require either candle to match the entry color.
- **Preserved gates**: Existing MTF MA/KC alignment and consolidation filters remain. Final revalidation applies the Macro Candle Structure veto, including the 0.35/0.65 KC-position limits, 1.2 ATR MA15-bias cap, and wick-exhaustion checks.
- **Regression coverage**: Added mirrored LONG/SHORT tests for the two-close condition, strict midline boundaries, colorless qualification, and macro-gate vetoes.

## 2026-11-17 — Require persistent closed 15m KC direction

- **Trend definition**: A directional macro trend requires three consecutive completed 15m KC midlines to rise or fall strictly, confirming two consecutive closed-bar moves. Live 15m slope changes and short-lived 1m fluctuations cannot reverse this classification.
- **Entry protection**: The final automatic-order gate permits LONG only in confirmed UPTREND and SHORT only in confirmed DOWNTREND. Missing, invalid, flat, or mixed 15m direction fails closed; explicit manual orders and the independent WAIT authority do not inherit this strategy filter.
- **Exit protection**: Ordinary strategy exits are held until two consecutive completed 15m KC midline moves confirm a reversal against the position. Existing profit-lock, hard-stop, waterfall/circuit-breaker, and manual exits retain priority.
- **Regression coverage**: Added mirrored countertrend-entry vetoes, two-move direction classification, continuation holds despite an opposing live 15m slope, and protected-exit bypass checks.

### [2026-11-17 16:58:03 UTC+8] - Modification Phase: Fix holding-protection test fixtures and diagnose LOBSTER entry
- **Author**: Copilot SDK AI assistant
- **Target Files & Lines**: `tests/test_hybrid_exit_and_holding_protection.py`, `tests/test_short_holding_protection.py`, `tests/test_trend_holding_immunity_gate.py`
- **Modification Description**: Corrected closed-bar, ATR, and position-timestamp fixtures; aligned assertions with true-pivot confirmation and higher-priority holding vetoes. No trading logic was changed.
- **Trigger Reason & Requirement**: User requested repair of seven failing tests and an evidence-based explanation for the LOBSTER LONG not opening around 16:44.
- **Finding**: At 16:44, paper-account logs contain only empty-slot observations and no generated LONG candidate. The SHORT closed by `EXIT_BY_EXTREME_WATERFALL` at 16:42:04; its persisted re-entry ticket is bound to the 16:42 1m bar and is invalid on the 16:44 bar. A later manual LONG attempt at 16:46 was blocked because MA5 (0.017912) remained below KC middle (0.018017). The same diagnostic's displayed “slope down” comparison is inconsistent with the values (0.017912 > 0.017754); the below-middle condition alone explains that block.
- **Verification & Test Status**: Six focused suites — 116 passed; Python compilation and `git diff --check` passed. No commit, deployment, or restart was performed.

## 2026-11-18 — Require both 1m and 15m reversal for ordinary exits

- **Exit authorization**: An ordinary MTF exit requires both the confirmed 15m KC direction and the 1m closed-bar KC turn to oppose the position. A 1m turn cannot override an unchanged, flat, mixed, or invalid 15m direction; a 15m reversal without the 1m turn also holds.
- **Final execution gate**: Recheck both directions immediately before an automated ordinary close. Emergency exits, verified profit protection, and manual closes retain their existing priority.
- **Regression coverage**: Added mirrored cases proving either timeframe alone cannot authorize an exit, plus a final-close check preventing a 1m-only override.

### [2026-11-30 15:29:11 UTC+8] - Modification Phase: Keep positions through an unchanged HTF cycle and restore chart entry markers
- **Author**: Copilot SDK AI assistant
- **Target Files & Lines**: `core/gates/true_pivot_gate.py` (`close_5m_pivot_authority`), `core/services/execution_manager.py` (`_process_mtf_kc_state_machine`, `close_position`), `services/api.py` (chart trade markers), `tests/test_htf_cycle_exit_and_reentry.py`, `tests/test_mtf_kc_state_machine.py`, `tests/test_chart_kline_freshness.py`
- **Modification Description**: Hold through ordinary exits while the primary HTF direction remains aligned, including priority profit-lock requests; preserve hard-stop and emergency exits. Keep 5m/15m MTF frame inputs optional for existing callers. When a priority-exit evaluation reports no trigger, continue through the MTF hold gate instead of returning early. Restore an OPEN marker from a valid active position when the trade ledger lacks its OPEN event, while suppressing markers for confirmed closed positions.
- **Trigger Reason & Requirement**: User reported that positions closed while the larger timeframe remained unchanged and that new trades were missing from the K-line chart.
- **Verification & Test Status**: Focused HTF, chart, hard-stop, and no-priority-trigger regressions: 24 passed; `git diff --check` passed. `tests/test_mtf_kc_state_machine.py` remains red (28 failed, 57 passed); failures include conflicting entry/exit expectations and were not claimed as passing. No commit or service restart was performed.

### [2026-12-08 14:34:29 UTC+8] - Modification Phase: Enforce symmetric confirmed 5m entry direction
- **Author**: shudgai999 / Copilot SDK AI assistant
- **Target Files & Lines**: `core/gates/htf_trend_lock.py`; `core/services/symbol_runner.py`; `core/gateway/order_gateway.py`; `tests/test_htf_only_entry_and_exit.py`
- **Modification Description**: Require the latest confirmed 5m KC middle-line slope to strictly match the candidate side. Reject LONG on flat/down 5m and SHORT on flat/up 5m, including when LOBSTER's regime fallback would otherwise mask the direct 5m slope. Repeat the symmetric direction check in the first-1m entry window and final order-gateway validation. Preserve the existing first-1m entry timing and entry-5m ordinary-exit hold.
- **Trigger Reason & Requirement**: User reported automatic LONG entries during a falling medium timeframe and SHORT entries during a rising medium timeframe.
- **Verification & Test Status**: Mirrored 5m direction, LOBSTER fallback, and first-1m entry-window regressions: 7 passed. Entry-candle/5m hold tests: 13 passed. Python compilation and `git diff --check` passed. A broader targeted run has one existing failure in `test_htf_wrong_direction_stop_on_5m_break_or_chop`; its tested helper has no production call site and is unchanged. No deployment, restart, commit, push, or exchange order was performed.

### [2026-12-08 14:08:51 UTC+8] - Modification Phase: Repair HTF/LOBSTER regression failures
- **Author**: shudgai999 / Copilot SDK AI assistant
- **Target Files & Lines**: `core/paper_account.py`; `core/gates/htf_trend_lock.py`; `core/gates/true_pivot_gate.py`; `core/gates/unified_pipeline_gates.py`; `core/services/paper_dual_trend_policy.py`; `core/services/lobster_5m_policy.py`; `core/services/symbol_runner.py`; `core/services/exits/authorized_position_exit.py`; `core/services/exits/htf_cycle_exit_gate.py`
- **Modification Description**: Made paper-account persistence tolerant of partial test/runtime objects, implemented HTF unchanged-cycle exit vetoes, restored confirmed 5m pivot close authority, added Net-ROE lock evidence, prevented FLAT 5m cycles from closing positions, and kept HTF-only consolidation and data-failclosed checks symmetric. Added post-entry 5m pivot history search and dry-run state synchronization for confirmed pivots.
- **Trigger Reason & Requirement**: User requested repair of all 13 initially failing HTF/Lobster regressions.
- **Verification & Test Status**: Complete targeted suite: 447 passed in 25.52 seconds. `git diff --check` passed. Runtime state files were left unstaged. No live order was submitted.

### [2026-12-08 14:45:00 UTC+8] - Modification Phase: Lobster-only turns and pivot exits
- **Author**: shudgai999 / Copilot SDK AI assistant
- **Target Files & Lines**: `core/config.py`; `core/services/lobster_5m_policy.py`; `core/services/symbol_runner.py`; `core/services/post_exit_reentry_guard.py`; `.env`; `tests/test_lobster_native_5m_state_machine.py`; `tests/test_lobster_5m_partial_policy.py`; `tests/test_lobster_dual_track_p0.py`; `tests/test_lobster_htf_regime_isolated.py`
- **Modification Description**: Restricted automatic symbol scope to 龙虾/USDT and removed 1000PEPE plus other symbols from the candidate pool and slot 2 configuration. Required confirmed 5m KC turns for entries: turn-up opens LONG and turn-down opens SHORT. Ordinary Lobster exits now prioritize confirmed KC outer-band peak/valley reversal and otherwise close on a confirmed 5m KC middle-line turn; FLAT and continuation states hold. Normal outer/midline closes are marked for immediate opposite-side re-entry after flat/confirmed turn setup.
- **Trigger Reason & Requirement**: User specified lobster-only scope and symmetric turn-based entry/exit behavior.
- **Verification & Test Status**: 95 Lobster and HTF-focused regressions passed before the final candidate-pool assertion; final candidate-pool and turn tests will be rerun. `git diff --check` passed. Runtime state remained unstaged and no live order was submitted.

### [2026-12-08 14:37:45 UTC+8] - Modification Phase: Lobster-only symbol scope
- **Author**: shudgai999 / Copilot SDK AI assistant
- **Target Files & Lines**: `core/config.py`; `core/engine.py`; `core/symbol_rotation.py`; `core/services/lobster_5m_policy.py`; `core/services/symbol_runner.py`; `tests/test_lobster_native_5m_state_machine.py`
- **Modification Description**: Forced `DEFAULT_SYMBOLS`, `SYMBOL_CANDIDATE_POOL`, slot configuration, rotation, and mainstream validation to 龙虾/USDT only. Added a final lobster-only entry gate and filtered rotation/candidate results and automatic entry scans by lobster alias. Existing non-lobster positions may be monitored for safety but cannot receive new automatic entries.
- **Trigger Reason & Requirement**: User requested only Lobster and no other trading symbols.
- **Verification & Test Status**: Python compile passed; lobster symbol scope, state-machine, HTF, and partial-policy suites: 82 passed. `git diff --check` passed. Runtime state remained unstaged; no live order was submitted.
