# Red-Eye Closed Position Dispatcher Guard

### [2026-12-07 16:35:24 UTC+8] - Modification Phase: Repair failure item 6
- **Author**: shudgai999 / Codex
- **Target Files & Lines**: `core/services/exits/staged_risk_service.py`; `tests/test_red_eye_staged_contract.py` (`test_order_black_hole`).
- **Modification Description**: Stop `run_staged_position` from re-valuing a runtime after authoritative reconciliation marks its position `CLOSED`. Updated the order black-hole contract to use native production valuation for ticks where the mock PNL input is irrelevant.
- **Trigger Reason & Requirement**: Repair the sixth reported red-eye failure, `test_order_black_hole[unknown_after_fill]`.
- **Verification & Test Status**: The unknown-ack and timeout-ack order black-hole assertions both passed (2 passed). Pytest returned exit status 1 from the session-level isolation guard because the active `binance-8006.service` continued updating its live paper-account and wait-entry state files during the test. No live state files were restored or overwritten.

### [2026-12-07] - Modification Phase: Repair remaining red-eye failures
- **Author**: shudgai999 / Codex
- **Target Files & Lines**: `my_package/red_eye_adapter.py`; `tests/test_red_eye_staged_contract.py`; `tests/test_staged_risk_implementation.py`; `tools/run_red_eye_legacy_baseline.py`; `tests/RED_EYE.md`.
- **Modification Description**: Added an explicit finite contract-valuation injection that still executes the production staged dispatcher, and routed risk-contract cases through it. Kept native valuation for order-reconciliation cases. Scoped the legacy baseline runner to the two legacy-compatible checks instead of applying a legacy strategy factory to staged-runtime tests.
- **Trigger Reason & Requirement**: User clarified that the requested repair concerned the remaining failures in the repaired red-eye suite.
- **Verification & Test Status**: In a `/tmp` source copy with the project `.venv`, the production red-eye contract passed (20 passed), staged risk/integration/adapter supplements passed (42 passed), and legacy baseline passed (2 passed); all commands exited 0. Running in the active repository had all assertions pass but the session sentinel returned exit 1 because `binance-8006.service` concurrently updated production paper-state files. The isolated copy produced clean exit statuses without stopping the service or weakening test isolation.
