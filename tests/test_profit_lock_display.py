import json
import re
import subprocess
from pathlib import Path


def test_ui_profit_lock_conditions_report_api_values_and_inconsistent_state():
    html = (Path(__file__).resolve().parents[1] / "web/index.html").read_text()
    assert "{{ getProfitLockCondition(pos) }}" in html
    scripts = re.findall(r"<script>(.*?)</script>", html, re.DOTALL)
    assert len(scripts) == 1
    harness = r"""
const vm = require('node:vm');
const assert = require('node:assert/strict');
let config;
vm.runInNewContext(SOURCE, {
    Vue: {createApp(value) { config = value; return {mount() {}}; }},
    localStorage: {getItem() {return null;}},
});
const app = {...config.data(), ...config.methods};
const pos = {gross_profit_lock_state: {
    armed: false, locked_gross_pnl: 6,
    start_threshold_pct: 8, fee_buffer_pct: 4, step_size_pct: 5, breath_space_pct: 3,
}};
const condition = app.getProfitLockCondition(pos);
assert.match(condition, /峰值 \+8\.00%/);
assert.match(condition, /初始線 \+4\.00%/);
assert.match(condition, /每 \+5\.00%/);
assert.match(condition, /回吐 3\.00 個百分點/);
assert.match(condition, /尚待核實/);
assert.equal(app.getLockedProfitDisplay(pos), '狀態不一致，待確認');
assert.match(app.getLockedProfitStatusTitle(pos), /不一致/);
assert.match(app.getProfitLockCondition({}), /資料不足/);
pos.gross_profit_lock_state.start_threshold_pct = null;
assert.match(app.getProfitLockCondition(pos), /資料不足/);
"""
    result = subprocess.run(
        ["node", "-e", "const SOURCE=" + json.dumps(scripts[0]) + ";" + harness],
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
