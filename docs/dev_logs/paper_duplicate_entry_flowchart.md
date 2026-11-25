# 紙交易完整生命週期流程圖

> 此流程僅描述紙交易。PaperAccount 與 Step4 + PaperAccountTracker 仍是兩條分開的模擬持倉、成交及結算路徑；共用開倉安全檢查與每商品開倉鎖不代表共用帳本。

## 完整流程

```mermaid
flowchart TD
    A[取得行情與 K 線] --> B[Symbol Runner 建立本輪快照]
    B --> C[重置本輪中軌續抱標記]
    C --> D[ExecutionManager 處理 PaperAccount 路徑]
    D --> E{PaperAccount 有有效持倉?}

    E -- 有 --> F[ExitGate 評估出場候選]
    F --> G{有平倉意圖?}
    G -- 否 --> S[繼續 Step4 流程]
    G -- 是 --> H{出場授權、防重與數學覆核通過?}
    H -- 否 --> S
    H -- 是 --> I{ExecutionManager 最終 KC 中軌續抱檢查}
    I -- 是 --> I1[阻擋平倉、記錄本輪續抱標記]
    I1 --> I2[本輪直接結束，等待下一輪]
    I -- 否 --> J[PaperAccount.close_position 成交結算]
    J --> K[更新 PaperAccount.positions、trades、餘額與保存狀態]
    K --> S

    E -- 無 --> L[EntryGate 或手動請求產生開倉候選]
    L --> M[共用 PaperEntryGuard：檢查 12 根已收線盤整證據]
    M --> N{資料有效且市場非盤整?}
    N -- 否 --> S
    N -- 是 --> O[取得商品共用開倉鎖]
    O --> P[在鎖內交叉檢查 PaperAccount 與 Step4]
    P --> Q{任一帳本有持倉、平倉中、掛單或開倉進行中?}
    Q -- 是 --> S
    Q -- 否 --> R{PaperShortEntryGuard、EntryGate、風控、餘額及防重通過?}
    R -- 否 --> S
    R -- 是 --> R1[PaperAccount 模擬成交]
    R1 --> R2[更新 PaperAccount.positions、trades、費用與餘額]
    R2 --> S
    LEDGER_NOTE[⚠️ 分開帳本：PaperAccount 與 Step4 + PaperAccountTracker 各自記錄持倉、成交及結算；重啟恢復也各自獨立]
    R2 -. 帳本 A .-> LEDGER_NOTE

    S --> T{本輪有中軌續抱標記?}
    T -- 有 --> I2
    T -- 無 --> U[Step4 以已收線 K 線產生意圖]
    U --> V{意圖類型}
    V -- 無 --> Z[本輪結束，等待下一輪]

    V -- 開倉 --> W[共用 PaperEntryGuard + 空單最終方向驗算]
    W --> X{資料有效、非盤整且空單 KC/MA15/K棒條件通過?}
    X -- 否 --> Z
    X -- 是 --> Y[取得同一商品共用開倉鎖]
    Y --> Y1[鎖內重查 PaperAccount 與 Step4 持倉/平倉/掛單/進行中狀態]
    Y1 --> Y2{兩邊均無衝突且 Step4 狀態/冷卻/風控通過?}
    Y2 -- 否 --> Z
    Y2 -- 是 --> Y3[OrderGateway 模擬成交]
    Y3 --> Y4[更新 Step4 狀態機]
    Y4 --> Y5[PaperAccountTracker 記開倉、數量與費用]
    Y5 --> Z
    Y5 -. 帳本 B .-> LEDGER_NOTE

    V -- 平倉或部分平倉 --> AA[Step4 出場防重與持倉保護檢查]
    AA --> AB{普通出場且 KC 中軌方向未反轉?}
    AB -- 是 --> AB1[阻擋平倉，Step4 保持持倉]
    AB1 --> Z
    AB -- 否 --> AC{Step4 出場授權及執行檢查通過?}
    AC -- 否 --> Z
    AC -- 是 --> AD[OrderGateway 模擬平倉]
    AD --> AE{部分平倉?}
    AE -- 是 --> AF[Tracker 結算部分損益/費用並更新剩餘數量]
    AE -- 否 --> AG[Tracker 結算全平損益/費用並清除 Step4 持倉]
    AF --> Z
    AF -. Tracker 部分結算 .-> LEDGER_NOTE
    AG --> AH[保存 Step4 狀態、平倉方向與時間]
    AH --> Z
    AH -. Step4 / Tracker 全平結算 .-> LEDGER_NOTE
```

## 共用開倉安全前置

- PaperAccount（自動及手動）與 Step4 開倉都呼叫 `paper_entry_precondition()`。盤整證據採相同的 12 根已收線 K 棒分類；資料無效或不足、或判定為盤整時，一律阻擋開倉。
- 紙交易空單另共用 `paper_short_entry_problem()` 最終否決：已收線 KC 中軌須下行、訊號 K 棒收盤須低於 MA15 且為空方實體、即時報價須低於 MA15；標記為峰頂/樞紐的入口還須通過已收線三點峰頂驗算。任一資料無效或條件不符即拒絕。
- 紙交易普通出場只有在連續兩根已收線 KC 中軌斜率都反向時，才視為中軌方向已反轉；單根微小斜率反向、走平或證據不足均續抱。緊急硬止損/熔斷沿用既有最高優先級。
- 兩個開倉路徑共用每商品鎖，取得鎖後再交叉檢查兩個帳本，避免檢查完成後另一條路徑在成交前插入開倉。
- 交叉檢查涵蓋 PaperAccount 持倉、平倉鎖、掛單，以及 Step4 持倉狀態、平倉狀態與開倉/平倉進行中標記。
- 使用商品 canonical symbol 作為鎖鍵與比對鍵，避免別名使同一商品取得不同鎖。
- PaperAccount 的中軌續抱 veto 會標記本輪；Symbol Runner 收到標記後立即結束本輪，不再呼叫 Step4。

## 雙帳本分歧與風險提醒

### 目前兩本模擬帳本各自負責什麼

- `PaperAccount` 是舊的通用模擬帳戶，保存自己的 `positions`、`trades`、餘額與 PaperAccount JSON 狀態；`ExecutionManager` 的紙交易路徑會讀寫它。
- `Step4 PositionStateMachine + PaperAccountTracker` 是 Step4 乾跑路徑：狀態機保存策略持倉生命週期，Tracker 保存模擬開平倉成交、費用、損益與餘額，成交歷史寫入 `logs/paper_trades.jsonl`。
- `PAPER_TRADING=true` 時，Engine 使用 `PaperAccount` 作為紙交易帳戶物件，但 Step4 仍另行建立狀態機與 Tracker；因此「物件是紙帳戶」不代表「所有成交共用同一本帳」。目前 UI 的紙交易餘額來源為 Step4 Tracker。
- 這是歷史架構同時保留通用帳戶管線與 Step4 乾跑管線所致。兩者都只屬於模擬帳務；本次另將 `PAPER_TRADING` 加入 live-order kill switch，避免設定誤差讓 Gateway 把紙交易標記送往實盤。

PaperAccount 和 Step4 + PaperAccountTracker 仍各自記錄持倉、成交、費用、餘額與平倉結果；目前沒有單一成交事件或原子化的跨帳本結算。因此仍需留意：

- 一邊開倉或平倉成功、另一邊狀態未更新造成的持倉分歧。
- PaperAccount 與 Tracker 的成交價、數量、手續費及淨損益算法不同。
- 部分平倉只更新執行該次成交的帳本，剩餘數量可能與另一邊不同。
- 各自保存及重啟恢復不是原子操作，JSON/JSONL 寫入失敗或重播狀態可能造成恢復分歧。
- 開倉共用鎖只防止同一執行程序中的併發開倉；不會自動修復既有帳本分歧，也不保證跨程序鎖定或成交後跨帳本同步。
- 本次「中軌方向未反轉先續抱」不取代帳戶級硬止損等緊急風控；例外仍按既有授權處理。
