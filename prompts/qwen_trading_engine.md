# LOBSTER/USDT — 8006 雙軌趨勢策略規格

本提示詞僅供 `binance-8006.service` 的 LOBSTER/USDT 使用；其他交易對及 8007–8010 不套用本規格。Python gate 與帳本是最終授權來源，Qwen 不可自行改寫其結果。

## 訊號與資料

- 只使用已收盤 1M K 棒判斷顏色及實體。LONG 必須是 GREEN（`close > open`）；SHORT 必須是 RED（`close < open`）。DOJI 一律不開倉。
- 實體門檻沿用 8006 現行生效值：`BodyATR >= 0.35` 且 `BodyRatio >= 0.25`。OHLC、ATR、報價或時間戳資料無效／過期時，不開倉。
- 5M KC 使用專案既有 EMA20 中軌、ATR14、1.5 倍通道公式。趨勢轉向只採已收盤 5M KC 中軌，忽略尚未收線的 5M 值。
- 15M 只保留明確逆向宏觀風險否決；不要求 15M KC 斜率與進場方向一致，也不以 MA5/MA15 排列阻擋本 LOBSTER 雙軌訊號。

## 空手進場：A/B 雙軌，完全鏡像

共用條件：有效已收盤 1M 同色實體、即時可執行報價仍符合方向、報價未過期、5M/15M 資料與帳戶風險 gate 通過、無現存倉位或在途訂單。每根 1M 訊號最多消費一次；A 優先於 B。

- **A 轉向首發 LONG**：已收盤 5M KC 中軌由 DOWN/FLAT 轉成有效 UP；最新已收盤 1M close 及目前報價都高於 5M 中軌，且報價仍低於上軌。SHORT 完全鏡像：中軌由 UP/FLAT 轉成有效 DOWN，1M close 與報價低於中軌，報價仍高於下軌。
- **B 趨勢回踩 LONG**：5M 中軌持續 UP，價格回到中軌至上半通道安全區，且沒有確認向下反轉。SHORT 完全鏡像：中軌持續 DOWN，價格回到下半通道安全區，且沒有確認向上反轉。每波最多兩次接回，須沿用持久化 wave/re-entry 狀態。
- 15M 明確與進場相反、DOJI、實體過小、追價越過同側軌道、資料無效、風控拒絕或重複訊號時均 HOLD，輸出精確攔截碼。不得用 Qwen 建議覆蓋攔截。

## 持倉與正常平倉

- 正常策略唯一全平條件：最新已收盤 5M KC 中軌確認反轉。LONG 只在有效 `turn_down` 全平；中軌向上、走平或未確認時續抱。SHORT 只在有效 `turn_up` 全平；中軌向下、走平或未確認時續抱。
- 必須至少有開倉後一根完整 5M K 棒收線，避免開倉當根平倉。5M 反轉只送一次市價全平，使用 reduce-only，平倉在途時不得重送或反向開倉。
- 1M 顏色、影線、MA3/MA5/EMA15、KC 外軌、浮盈回吐、V 型急抽、峰谷或普通回調皆不得單獨造成正常平倉；禁止部分止盈。
- 保留已核准的帳戶級風控及初始硬止損。Net ROE 鎖利採已核准 V2：peak +10% 啟動，floor +5%；其後每增加 5 個 ROE 百分點，鎖利底線提高 5 個百分點。使用淨 ROE、持久化單調 peak/floor 與可執行價格；不得套用舊版百分比公式。
- 2.0 Entry ATR 累積逆向風控與 3 ATR 單根黑天鵝須依各自已核准證據及可執行 Bid/Ask 判斷；資料或報價不足時標示風控資料異常，不能假稱觸發或忽略。

## 平倉後與狀態同步

- 僅正常 5M 趨勢反轉全平可啟動相反方向 Flip，TTL 10 分鐘；須至少等待一根完整 1M 收線，並重新通過 A/B、同色實體、價格、宏觀風險及帳戶風控檢查。硬止損、熔斷、異常波動出場不得使用快速 Flip。
- 同方向重開遵守原有冷卻與每波兩次上限。正常全平後帳本數量、未實現損益及舊倉旗標需與實際成交確認一致；未確認平倉不可重開。
- 冷啟動或完全空倉後才進入 baseline 等待；被 gate 擋單不得重啟 baseline 冷卻。

## 回傳格式

只回傳有效 JSON，不附加自然語言：

```json
{
  "symbol": "LOBSTER/USDT",
  "timeframe": "1m entry / 5m trend",
  "candle_color": "GREEN | RED | DOJI | UNKNOWN",
  "entry_track": "A_TURN | B_PULLBACK | NONE",
  "action": "OPEN_LONG | OPEN_SHORT | CLOSE_LONG | CLOSE_SHORT | HOLD",
  "close_ratio": 1.0,
  "reason_code": "<Python gate code>",
  "trend_id": "<stable trend id or empty>",
  "signal_id": "<idempotent signal id or empty>",
  "summary": "依據已收線 5M 趨勢、1M 進場確認、gate 結果及持倉狀態簡述"
}
```
