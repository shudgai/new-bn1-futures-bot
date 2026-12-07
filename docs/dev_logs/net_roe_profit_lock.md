# UI Net ROE staged profit protection

The current lock policy arms when peak Net ROE reaches +10%. It locks at least +4% then raises the floor linearly to +12% at a +20% peak. Above +20%, the floor trails by the larger of 8 Net ROE points or 2 × the completed 5m ATR expressed as margin ROE. The giveback buffer is frozen for the position when valid 5m ATR data first becomes available. The basis is the chart's displayed Net ROE%: estimated unrealized PnL minus entry/exit fees and estimated closing slippage, divided by the position margin and multiplied by 100. This is margin ROE (including leverage), not unleveraged price return.

Track the highest observed Net ROE% from live quotes only. Between +10% and +20% peak, floor = 4% + 0.8 × (peak − 10%); above +20%, floor = max(12%, peak − max(8%, frozen 2 × 5m ATR in margin ROE points)). The floor is monotonic within one position. A close requires both the latest completed 5m candle and the current quote to be at or below the floor. Peak, floor, arming, frozen ATR buffer, and close-retry state are persisted under the position identity. Missing/nonpositive margin cannot arm the lock. No historical OHLC peak is reconstructed.

Account-level hard stops and separately authorized emergency exits remain active. Single-position hard stops are disabled. The existing KC outer-band and shadow-support/resistance holds still veto soft exits, including giveback, while their hold conditions apply.

Focused verification covers all four tier boundaries, long/short symmetry, fee/slippage matching the UI formula, stale quotes, missing margin, persisted arming, pending retry, and the Channel Swing realtime close whitelist.

### [2026-12-05 11:32:19 UTC+8] - Modification Phase: Red-eye test expectation repair
- **Author**: shudgai999 / Codex
- **Target Files & Lines**: `tests/test_net_roe_profit_lock_v2.py`, `tests/test_gross_staged_wave_exit.py`, `tests/test_htf_cycle_exit_and_reentry.py`, `tests/test_step4_pipeline_hard_stop_and_exit.py`
- **Modification Description**: Align assertions with the deployed live-quote lock (5% activation, peak minus 3 percentage points), immediate independent tick hard stop, and final HTF veto while both macro cycles still support the position. Add long/short live-quote lock coverage without candle data.
- **Trigger Reason & Requirement**: User requested repair of the four red-eye test failures.
- **Verification & Test Status**: Focused isolated run passed 23 tests. The broader run had flagged runtime-state file changes while service 8006 was active; broader integration tests were not repeated against those live state files.

### [2026-12-05 12:00:00 UTC+8] - Modification Phase: Disable single-position hard stops
- **Author**: shudgai999 / Codex
- **Target Files & Lines**: `core/services/exits/tick_hard_stop.py`, `core/services/exits/hard_stop_service.py`, `core/services/exits/htf_only_exit.py`, `core/services/symbol_runner.py`, and focused exit tests
- **Modification Description**: Removed the tick-level single-position ROE and structure-break close authority, removed the duplicate Step4 tick-stop close path, and removed the losing-position/5M-structure `HTF_WRONG_DIRECTION_SL` override. Preserved account-level breakers, verified extreme-waterfall exits, explicit confirmed HTF reversal/structure exits, and net-ROE profit-lock evaluation. Startup policy diagnostics now state single-position stops are disabled and account hard stops remain enabled.
- **Trigger Reason & Requirement**: User requested that individual position hard stops not close a trade; exits should occur only on an HTF turn, profit lock, account-level stop, or major waterfall.
- **Verification & Test Status**: Isolated focused exit run passed 18 tests; focused tick-stop/waterfall run passed 7 tests. `python3 -m compileall` and `git diff --check` passed. Live service deployment/restart not yet verified at log time.

### [2026-12-05 12:46:00 UTC+8] - Modification Phase: Close remaining priority band-stop bypass
- **Author**: shudgai999 / Codex
- **Target Files & Lines**: `core/services/exits/priority_exit_manager.py`, `core/services/exits/authorized_position_exit.py`, `tests/test_priority_exit_manager.py`
- **Modification Description**: Removed the P2 opposite HTF KC band position-stop candidate and restricted priority-manager closes to account/disaster exits, net-profit locks, and confirmed MTF reversals. This covers the separate `ExecutionManager` exit route that bypassed Step4's per-position stop policy.
- **Trigger Reason & Requirement**: Runtime logs showed a long position closed by `PRIORITY_EXIT_P2_OPPOSITE_HTF_KC_BAND` while 15m was bearish, 5m was bullish, and the combined HTF regime was neutral. The user requires holding ordinary counter-moves until HTF reversal or net-profit lock.
- **Verification & Test Status**: Targeted policy, P0 emergency, and live waterfall tests passed (6 tests). `python3 -m compileall` and `git diff --check` passed. Deployment/restart pending.
