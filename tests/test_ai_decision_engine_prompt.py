import asyncio
from core.ai_advisor import LocalAIAdvisor


def test_ai_advisor_fallback_rules():
    async def _run():
        advisor = LocalAIAdvisor("http://127.0.0.1:9999/v1/chat/completions", enabled=False)

        # 1. LONG in upper channel -> HOLD
        res_long_hold = await advisor.evaluate_trading_decision(
            symbol="1000PEPE/USDT",
            macro_trend="BULLISH",
            position_status="LONG",
            entry_price=0.0050,
            current_price=0.0052,
            highest_profit_margin=0.05,
            current_ma3=0.0052,
            current_ma15=0.0051,
            ma3_slope=0.00001,
        )
        assert res_long_hold["action"] == "HOLD"
        assert "強勢續抱" in res_long_hold["reason"]

        # 2. LONG broken below MA15 with negative slope -> CLOSE_LONG
        res_long_exit = await advisor.evaluate_trading_decision(
            symbol="1000PEPE/USDT",
            macro_trend="BULLISH",
            position_status="LONG",
            entry_price=0.0050,
            current_price=0.0049,
            highest_profit_margin=0.05,
            current_ma3=0.0048,
            current_ma15=0.0051,
            ma3_slope=-0.00001,
        )
        assert res_long_exit["action"] == "CLOSE_LONG"

        # 3. SHORT in lower channel -> HOLD
        res_short_hold = await advisor.evaluate_trading_decision(
            symbol="1000PEPE/USDT",
            macro_trend="BEARISH",
            position_status="SHORT",
            entry_price=0.0050,
            current_price=0.0048,
            highest_profit_margin=0.05,
            current_ma3=0.0048,
            current_ma15=0.0049,
            ma3_slope=-0.00001,
        )
        assert res_short_hold["action"] == "HOLD"
        assert "強勢續抱" in res_short_hold["reason"]

        # 4. SHORT broken above MA15 with positive slope -> CLOSE_SHORT
        res_short_exit = await advisor.evaluate_trading_decision(
            symbol="1000PEPE/USDT",
            macro_trend="BEARISH",
            position_status="SHORT",
            entry_price=0.0050,
            current_price=0.0052,
            highest_profit_margin=0.05,
            current_ma3=0.0053,
            current_ma15=0.0051,
            ma3_slope=0.00001,
        )
        assert res_short_exit["action"] == "CLOSE_SHORT"

        # 5. Bullish Flat position but MA3 < MA15 (Triple Veto) -> HOLD
        res_long_veto = await advisor.evaluate_trading_decision(
            symbol="1000PEPE/USDT",
            macro_trend="BULLISH",
            position_status="NONE",
            entry_price=0.0,
            current_price=0.0052,
            highest_profit_margin=0.0,
            current_ma3=0.0049,
            current_ma15=0.0050,
            ma3_slope=0.00001,
        )
        assert res_long_veto["action"] == "HOLD"
        assert "三重否決" in res_long_veto["reason"]

        # 6. Bullish Flat position and MA3 > MA15 and slope > 0 -> OPEN_LONG
        res_long_open = await advisor.evaluate_trading_decision(
            symbol="1000PEPE/USDT",
            macro_trend="BULLISH",
            position_status="NONE",
            entry_price=0.0,
            current_price=0.0052,
            highest_profit_margin=0.0,
            current_ma3=0.0053,
            current_ma15=0.0051,
            ma3_slope=0.00001,
        )
        assert res_long_open["action"] == "OPEN_LONG"

    asyncio.run(_run())


def test_ai_advisor_system_prompt_payload():
    captured_payload = {}

    def fake_request(payload: dict) -> dict:
        nonlocal captured_payload
        captured_payload = payload
        return {
            "choices": [
                {
                    "message": {
                        "content": '{"macro_trend": "BULLISH", "status_label": "大週期牛市 (順勢做多)", "position_state": "LONG", "ma3_slope": 0.00003, "action": "HOLD", "reason": "強勢通道續抱"}'
                    }
                }
            ]
        }

    async def _run():
        advisor = LocalAIAdvisor("http://127.0.0.1:9999/v1/chat/completions", enabled=True, request_fn=fake_request)
        res = await advisor.evaluate_trading_decision(
            symbol="1000PEPE/USDT",
            macro_trend="BULLISH",
            position_status="LONG",
            entry_price=0.0050,
            current_price=0.0052,
            highest_profit_margin=0.05,
            current_ma3=0.0052,
            current_ma15=0.0051,
            ma3_slope=0.00003,
        )

        assert res["action"] == "HOLD"
        system_msg = captured_payload["messages"][0]["content"]
        assert "加密貨幣永續合約 1 分鐘線多空雙向決策引擎規範" in system_msg
        assert "五線共振" in system_msg
        assert "FIVE_LINES_BEARISH_EXIT" in system_msg
        assert "FIVE_LINES_BULLISH_EXIT" in system_msg
        assert "BREAKEVEN_PROTECT" in system_msg
        assert "FORCE_TIME_EXIT" in system_msg
        assert "PEAK_TURN_EXIT_LONG" in system_msg
        assert "CONSOLIDATION_NO_TRADE" in system_msg
        import json
        user_payload = json.loads(captured_payload["messages"][1]["content"])
        for key in (
            "kc_upper_slope",
            "kc_mid_slope",
            "kc_lower_slope",
            "ma5_slope",
            "ma15_slope",
            "five_lines_alignment",
            "candle_body_vs_midband",
            "closed_candle",
        ):
            assert key in user_payload

    asyncio.run(_run())


def test_ai_advisor_qwen_atomic_flip_and_signal_type():
    def fake_request(payload: dict) -> dict:
        return {
            "choices": [
                {
                    "message": {
                        "content": '{"action": "ATOMIC_FLIP_LONG", "signal_type": "TRUE_VALLEY", "reason": "真谷底V型急勾反轉立即平空反手開多", "confidence": 95}'
                    }
                }
            ]
        }

    async def _run():
        advisor = LocalAIAdvisor("http://127.0.0.1:9999/v1/chat/completions", enabled=True, request_fn=fake_request)
        res = await advisor.evaluate_trading_decision(
            symbol="龙虾/USDT",
            macro_trend="BEARISH",
            position_status="SHORT",
            entry_price=0.0150,
            current_price=0.0142,
            highest_profit_margin=0.08,
            current_ma3=0.0143,
            current_ma15=0.0146,
            ma3_slope=0.0001,
            use_engine_prompt=True,
        )

        assert res["action"] == "ATOMIC_FLIP_LONG"
        assert res["signal_type"] == "TRUE_VALLEY"
        assert res["entry_type"] == "TRUE_VALLEY"
        assert res["confidence"] == 95
        assert "真谷底" in res["reason"]

    asyncio.run(_run())
