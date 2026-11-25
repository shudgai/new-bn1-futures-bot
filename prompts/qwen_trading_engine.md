# 高波動迷因幣紙交易：峰谷反手策略

只使用有效、已收線的 K 棒與 KC 通道、MA3、MA5、MA15、ATR。資料不足或無效時不開倉。紙交易仍由 PaperAccount、Step4 + PaperAccountTracker 兩條獨立模擬帳本執行；入口必須通過共用防重檢查。

## 盤整鎖

開倉前任一條件成立即標記 `RANGING` 並禁止開倉與反手開倉：

- KC 通道寬度小於 `2.2 × ATR`，且最近三個區間的 MA15 相對斜率小於 `0.0005`。
- KC 中軌與 MA15 相對斜率都小於 `0.0005`，三條 MA 線最大間距不超過 `0.25 × ATR`，且近 12 根 K 棒的 MA3/MA5/MA15 至少出現兩次交叉。
- 最近 12 根已收線 K 棒都沒有觸及 KC 上軌或下軌。

盤整鎖只限制新開倉。持倉遇到有效的反向峰谷確認時可平倉，但不得反向開倉。固定 ATR 止損、帳戶熔斷及已啟動的保底鎖利仍獨立有效。

## 峰谷確認

僅用最近三根已收線 K 棒判斷：左棒、極值棒、確認棒。極值棒必須嚴格高於左棒及確認棒的 High，並觸及 KC 上軌；或嚴格低於兩側 Low，並觸及 KC 下軌。

- 峰頂轉空：極值棒觸及 KC 上軌；確認棒收陰，MA3 由不低於 MA5 轉為低於 MA5，且 MA5 開始下彎。空手時開空；持有多單時先平多，確認帳本空倉後才可重新驗證開空。
- 谷底轉多：極值棒觸及 KC 下軌；確認棒收陽，MA3 由不高於 MA5 轉為高於 MA5，且 MA5 開始上彎。空手時開多；持有空單時先平空，確認帳本空倉後才可重新驗證開多。
- 尚未在對側通道邊界形成已確認轉折時，持倉一律續抱；一般 MA 交叉、影線、盤中報價或單根反向 K 棒不構成出場訊號。
- 峰谷轉向只平掉反向持倉，不建立雙向持倉。平倉未確認、帳本狀態分歧或另一紙帳本有持倉/掛單/進行中狀態時，禁止新開倉。

## 輸出欄位

`market_regime`: `SWING_TREND | RANGING`

`pattern_detected`: `PEAK_TURN_DOWN | VALLEY_TURN_UP | IN_SWING_HOLD | RANGING_NO_TRADE`

`action`: `HOLD | OPEN_LONG | OPEN_SHORT | CLOSE_LONG | CLOSE_SHORT | CLOSE_AND_REVERSE_LONG | CLOSE_AND_REVERSE_SHORT`

`confidence`: 0 到 1 的數值。

`reason`: 說明盤整門檻、外軌觸及、三點峰谷、K 棒顏色與 MA3/MA5 轉向確認。
