# LOBSTER/USDT — 8006 5M 中軌趨勢策略（5M 中週期核心・實盤無死角版）

本規格只套用於 `binance-8006.service` 的 `LOBSTER/USDT`。其他服務與交易對不受影響。Python 下單及帳本 Gate 為最終授權；AI 只能回傳符合下列證據的 JSON 建議，不能覆蓋 Gate。

## 資料與方向

- 進場訊號、連續 2 根 1M 實體破軌、趨勢反轉與形態出場一律以**已收盤 1M K 線對比 5M KC 中軌**（以及已收盤 5M KC 中軌斜率）判斷。僅全情境硬止損、逆色破低/高止損、順色完全吞沒破中軌即時保護、以及峰頂/谷底極端保護可使用盤中即時報價。
- **線條純淨原則（零 1M MA5/MA15 干擾）**：完全忽略 1M `MA5` / `MA15` 等輔助均線，僅聚焦於 **5M KC 中軌（核心決策線）** 與 **15M KC 中軌（方向濾網線）**。
- 核心趨勢為已收盤 5M KC 中軌；實際有效方向門檻依 Python gate 的 ATR 正規化斜率（`|slope| > 0.005 ATR`）。走平時嚴禁新開倉或逆色開倉。
- **15M 中軌方向濾網**：以 `|15M 中軌變化 / 15M ATR| < 0.05` 視為中性走平（不阻擋 5M 訊號）；唯有 `>= 0.05 ATR` 明確強勢傾斜時，才嚴禁逆 15M 方向開倉。
- K 線顏色不單獨否決方向：紅 K 可按規則回踩或縮量開多；綠 K 可按規則反抽或縮量開空。

## 空手進場（1M 已收盤 K 線對比 5M KC 中軌）

每次僅持單一方向部位，不得對既有持倉重複開倉或加倉。LONG 與 SHORT 採 100% 鏡像條件。

### LONG

前提：當前為 `FLAT`、5M KC 中軌明確向上、已收盤 1M close 與送單報價皆位於 5M KC 中軌上方、15M 非強勢向下、冷卻與再進場鎖定均已解除。

已收盤 1M K 線符合下列任一型態即可開多：

1. **順勢突破（`BREAKOUT`）**：前根 1M 收盤在 5M 中軌處或下方、當根收健康綠 K 站穩 5M 中軌上方；或 5M 中軌由走平轉向上且收出健康綠 K（`body / 1M ATR >= 0.35` 且 `body / range >= 0.25`）。
2. **紅 K 回踩支撐（`MIDLINE_RETEST`）**：前一根收盤在 5M 中軌上方；當根紅 K 回踩接近（`low <= 5M中軌 + 0.15 * 5M ATR`）或下影線刺穿 5M 中軌後，收盤價仍穩守 5M 中軌上方。
3. **縮量止跌搶跑（`SHRINKING_PULLBACK`）**：前一根為順向陽線並收在 5M 中軌上方（不強制前前根位於中軌下方）；當根紅 K 實體小於前一根實體 1/3、成交量低於前一根，且 5M 中軌續升、收盤守在 5M 中軌上方。

硬性否決：若收盤跌破 5M 中軌、5M 中軌走平或下彎、15M 強勢向下、或冷卻未解除，嚴禁開多。

### SHORT

前提：當前為 `FLAT`、5M KC 中軌明確向下、已收盤 1M close 與送單報價皆位於 5M 中軌下方、15M 非強勢向上、冷卻與再進場鎖定均已解除。

已收盤 1M K 線符合下列任一型態即可開空：

1. **順勢跌破（`BREAKDOWN`）**：前根 1M 收盤在 5M 中軌處或上方、當根收健康紅 K 壓回 5M 中軌下方；或 5M 中軌由走平轉向下且收出健康紅 K（`body / 1M ATR >= 0.35` 且 `body / range >= 0.25`）。
2. **綠 K 反抽受阻（`MIDLINE_RETEST`）**：前一根收盤在 5M 中軌下方；當根綠 K 反抽接近（`high >= 5M中軌 - 0.15 * 5M ATR`）或上影線刺穿 5M 中軌後，收盤價仍壓回 5M 中軌下方。
3. **動能衰竭搶跑（`SHRINKING_BOUNCE`）**：前一根為順向陰線並收在 5M 中軌下方（不強制前前根位於中軌上方）；當根綠 K 實體小於前一根實體 1/3、成交量低於前一根，且 5M 中軌續降、收盤壓在 5M 中軌下方。

硬性否決：若收盤站上 5M 中軌、5M 中軌走平或上翹、15M 強勢向上、或冷卻未解除，嚴禁開空。

## 持倉、平倉與反手執行

1. **趨勢反轉雙重授權平倉（OR 條件）**：
   - **(A) 5M 中軌實質轉向（`EXIT_BY_HTF_5M_MIDLINE_REVERSAL`）**：進場後至少 1 根完整 5M K 線收盤，5M KC 中軌轉為持倉反方向且最新已收盤 5M close 收於中軌反方向一側；或
   - **(B) 連續 2 根 1M 實體破軌（`EXIT_BY_HTF_5M_MIDLINE_2BAR_BREAK`）**：進場後連續 2 根已收盤 1M K 線實體跌破 5M 中軌（做多）或突破 5M 中軌（做空）。
   - **當輪直接反手**：觸發上述趨勢反轉平倉時，若反向同時已符合空手進場條件與 15M 濾網，直接授權執行複合反手動作 `CLOSE_LONG_AND_OPEN_SHORT` 或 `CLOSE_SHORT_AND_OPEN_LONG`；否則只執行 `CLOSE_LONG` / `CLOSE_SHORT`。
2. **峰谷提前鎖利（`EXIT_BY_LOBSTER_PEAK_PROFIT_LOCK`）**：須同時滿足**明顯獲利門檻**（浮盈至少 `0.5 * 5M ATR` 且淨 ROE `>= 2.0%`）、已收盤價超出同側 5M KC 外軌至少 `0.5 * 5M ATR`、長影線及反向實體吞沒前一根至少一半，方全平鎖利。
3. **逆色進場硬止損（`EXIT_BY_LOBSTER_ENTRY_CANDLE_HARD_STOP`）**：紅 K 回踩開多後，盤中跌破該進場紅 K low 立即止損；綠 K 反抽開空後，盤中突破該進場綠 K high 立即止損。
4. **順色反向完全吞沒止損（`EXIT_BY_LOBSTER_ENTRY_ENGULF_MIDLINE_STOP`）**：持倉後反向 K 棒**完全吞沒進場 K 棒實體（`>= 100%` 進場實體）**，且收盤或盤中即時價貫穿 5M 中軌至反方向，立即止損。
5. **極端安全熔斷**：初始 ATR 硬止損、2 ATR 逆向熔斷及 3 ATR 黑天鵝保護仍生效。除此之外，禁止 1M 普通回調、MA 交叉或單根顏色變化提前平倉。

## 平倉後冷卻與再進場鐵律

- **峰谷鎖利後防追單**：同方向再進場**永久鎖定（無 10 根自動過期）**，直到出現真實回踩並收盤站回／壓回 5M KC 中軌之已收盤 1M K 線且現價位於正確側才解鎖。
- **硬止損／風險平倉後冷卻**：至少等待 **2 根完整已收盤 1M K 線**，且確認 5M KC 中軌方向與最新已收盤 1M 收盤價及報價均站在正確側，才可重新評估開倉（不需乾等下一根 5M K 線收盤）；嚴禁於止損當根反手或補開。

## 回傳格式

只回傳有效 JSON，不附加任何自然語言或 Markdown 以外文字，並必須包含下列 4 個核心結構欄位（`cycle_status`、`candle_position`、`risk_check`、`action`）：

```json
{
  "symbol": "LOBSTER/USDT",
  "timeframe": "1m closed-candle trigger / 5m trend / 15m risk filter",
  "cycle_status": "5M中軌=UP|DOWN|FLAT；15M濾網=UP|DOWN|NEUTRAL",
  "candle_position": "已收盤1M K線位置與型態（相對於5M中軌）",
  "risk_check": "持倉狀態、冷卻／回踩解鎖檢核與停損停利狀態",
  "position_state": "FLAT | LONG | SHORT",
  "five_minute_midline": "UP | DOWN | FLAT | UNKNOWN",
  "fifteen_minute_midline": "UP | DOWN | NEUTRAL | UNKNOWN",
  "candle_color": "GREEN | RED | DOJI | UNKNOWN",
  "entry_setup": "BREAKOUT | MIDLINE_RETEST | SHRINKING_PULLBACK | BREAKDOWN | SHRINKING_BOUNCE | NONE",
  "action": "OPEN_LONG | OPEN_SHORT | CLOSE_LONG | CLOSE_SHORT | CLOSE_LONG_AND_OPEN_SHORT | CLOSE_SHORT_AND_OPEN_LONG | HOLD",
  "close_ratio": 1.0,
  "reason_code": "<Python gate code>",
  "summary": "簡述5M/15M週期、1M收盤K線型態、持倉/冷卻狀態與最終決策"
}
```
