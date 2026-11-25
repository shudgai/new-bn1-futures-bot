# v9.3 出場決策流程圖（KC 中軌斜率死抱鎖版）

> 適用：龙虾/USDT 5x U本位持倉，盤中逐報價 + 1m 收線定型雙軌評估
> 訊號ATR = 訊號確認棒之前一根已收線 K 棒收線時之 ATR（全生命週期凍結單一標尺，缺棒/NaN/≤0 → Fail-Closed）

## 出場鏈 ①→⑤ 優先序流程圖

```mermaid
flowchart TD
    A["📥 盤中報價 tick / 1m 收線定型（持倉 LONG 或 SHORT 中）"] --> B

    B["① 緊急熔斷（最高優先，穿透鐵律4與所有VETO）"]
    B --> B1{"單筆虧損 ≥ 3×訊號ATR<br/>或 ROE ≤ -10% ？"}
    B1 -->|是| X1["🚨 市價全平 CIRCUIT_BREAKER_HARD_SL"]
    B1 -->|否| B2{"單根反向超大實體 ≥ 1.5×訊號ATR<br/>且貫穿 KC 中軌 ？"}
    B2 -->|是| X2["🚨 市價全平 瀑布 WATERFALL"]
    B2 -->|否| B3{"收線擊穿反側外軌 ≥ 0.5×訊號ATR<br/>（多單收盤破下軌 / 空單收盤破上軌）？"}
    B3 -->|是| X3["🚨 市價全平 OPPOSITE_KC_BAND_BREACH"]
    B3 -->|否| SL

    SL{"v9.3 KC 中軌斜率死抱鎖<br/>持空：kc_mid[-2] < kc_mid[-3]（中軌仍向下）<br/>持多：kc_mid[-2] > kc_mid[-3]（中軌仍向上）"}
    SL -->|"是（順向傾斜中）🔒 跳過 ②④"| S3
    SL -->|否（走平或逆向）| S2

    S2["② EARLY_PIVOT 嚴格真峰谷（優先於 ③VETO_HOLD）"]
    S2 --> E1{"三點結構證據全數成立？<br/>① 觸及 KC 外軌<br/>② 中間棒極值嚴格超越前 9 根已收線極值<br/>③ 確認棒飽滿：實體占比 ≥ 0.25 且 ≥ 0.4×訊號ATR<br/>④ 收盤跌破/漲破前一根實體中點<br/>⑤ 收盤破 MA5 且 MA5 勾頭"}
    E1 -->|否| S3
    E1 -->|是| E2{"鐵律4 顏色與實體鎖：<br/>確認棒 DOJI（實體占比 < 0.25）？<br/>綠 K 平多 / 紅 K 平空？"}
    E2 -->|違反 → 續抱| S3
    E2 -->|通過| X2B["📍 市價全平獲利了結<br/>EARLY_PIVOT_PEAK_EXIT / EARLY_PIVOT_VALLEY_EXIT"]

    S3["③ VETO_HOLD 波段未展開過濾"]
    S3 --> V1{"峰值浮盈 < 1.2×訊號ATR<br/>且 淨ROE < +8% ？"}
    V1 -->|是| HV["🔒 一票否決 ④⑤ 續抱<br/>（波段尚未實質展開）"]
    V1 -->|否（波段已實質展開）| S4

    S4["④ 階梯鎖利（僅 1m 收線定型後評估，杜絕盤中插針）"]
    S4 --> L1{"收線定型 + 鐵律4 門：<br/>確認棒實體占比 ≥ 0.25<br/>綠 K 不平多 / 紅 K 不平空 ？"}
    L1 -->|"否（盤中插針 / DOJI / 順色K）"| HH["🔒 續抱<br/>（peak 水位維持盤中更新，不受影響）"]
    L1 -->|是| L2{"peak ROE ≥ +8% 已啟動階梯？<br/>（初始鎖線 +4%，每 +5% 上調一階）"}
    L2 -->|否| S5
    L2 -->|是| L3{"收線 ROE ≤ 階梯鎖線<br/>或 (peak ROE − 收線 ROE) ≥ 3 點 ？"}
    L3 -->|是| X4["💰 市價全平<br/>EXIT_BY_GROSS_STAGED_PROFIT_LOCK"]
    L3 -->|否| S5

    S5["⑤ 健康回踩死抱（雙結構防守）"]
    S5 --> P1{"LONG：飽滿紅 K（實體占比 ≥ 0.25）收盤<br/>同時跌破 KC 中軌 與 MA15 ？<br/>SHORT：飽滿綠 K（實體占比 ≥ 0.25）收盤<br/>同時站上 KC 中軌 與 MA15 ？"}
    P1 -->|否| HH2["🔒 VETO_HOLD 死抱續抱<br/>（主升/主跌段不提早下車）"]
    P1 -->|是| X5["✅ 市價全平<br/>CLOSE_LONG / CLOSE_SHORT"]
```

## 關鍵註記

| 項目 | 規則 |
|---|---|
| 訊號ATR | 全生命週期單一標尺；缺棒/NaN/≤0 → Fail-Closed（②④ 一律不觸發） |
| v9.3 死抱鎖 | KC 中軌順向傾斜期間：② 真峰谷、④ 階梯鎖利 100% 一票否決；只留 ① 緊急熔斷與 ⑤ 雙結構防守，主跌/主升段死抱到底 |
| ④ 收線定型 | 僅在 1m K 線收線定型後以「收盤價 ROE」評估；盤中長影線插針瞬間回撤一律續抱（17:15 事故修補） |
| 鐵律4 | DOJI（實體占比 < 0.25）確認棒禁止 ②④⑤ 一般平倉；綠 K 不平多、紅 K 不平空 |
| ③ VETO_HOLD | 峰值浮盈 < 1.2×訊號ATR 且 淨ROE < +8%（兩者皆未達）→ 一票否決 ④⑤ |
| ⑤ 雙結構 | 必須「飽滿實體 + 同時失守 KC 中軌與 MA15」才平倉；只破其一或順色 K 一律續抱 |

## 實作狀態（2026-11-24）

| 模組 | 位置 | 狀態 |
|---|---|---|
| ④ 收線定型門 + 綠K不平多/紅K不平空 | `core/services/exits/peak_trailing_exit.py` → `_gross_ladder_closed_bar_roi` | ✅ 完成（語法驗證 OK） |
| ④ KC 中軌斜率死抱鎖 | `core/services/exits/peak_trailing_exit.py` → `kc_mid_slope_holds_position` | ✅ 完成 |
| ② EARLY_PIVOT KC 斜率鎖 | `core/gates/unified_pipeline_gates.py`（4 處 EARLY_PIVOT 站點） | ⏳ 進行中 |
| ① HARD SL -3×訊號ATR / -10% ROE、瀑布 1.5×訊號ATR 貫穿中軌 | 待更新 | ⏳ 待辦 |
| 前端 KC 中軌深黑色 #111111 粗實線 + 重啟 8006 | `web/index.html` | ⏳ 待辦 |
