"""market_session 单测：美股时段边界与证据块渲染（stdlib unittest）。"""
import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import market_session as MS  # noqa: E402


def et(y, m, d, hh, mm):
    """按美东时间构造 aware datetime（等价 UTC）。"""
    return datetime(y, m, d, hh, mm, tzinfo=MS._ET).astimezone(timezone.utc)


class TestUsMarketState(unittest.TestCase):
    def test_1_open_midweek(self):
        st = MS.us_market_state(et(2026, 11, 18, 10, 0))  # 周三 10:00 ET
        self.assertTrue(st["open"])
        self.assertEqual(st["anchor_age_h"], 0.0)

    def test_2_open_edge_0930(self):
        self.assertTrue(MS.us_market_state(et(2026, 11, 18, 9, 30))["open"])

    def test_3_open_edge_1600(self):
        self.assertFalse(MS.us_market_state(et(2026, 11, 18, 16, 0))["open"])

    def test_4_closed_preopen_weekday(self):
        st = MS.us_market_state(et(2026, 11, 18, 8, 0))  # 周三 08:00
        self.assertFalse(st["open"])
        self.assertAlmostEqual(st["anchor_age_h"], 16.0)  # 周二16:00→周三08:00
        self.assertAlmostEqual(st["hours_to_open"], 1.5, places=6)

    def test_5_weekend_saturday(self):
        st = MS.us_market_state(et(2026, 11, 21, 12, 0))  # 周六 12:00
        self.assertFalse(st["open"])
        self.assertAlmostEqual(st["anchor_age_h"], 20.0)  # 周五16:00→周六12:00
        self.assertAlmostEqual(st["hours_to_open"], 45.5)  # 周一09:30

    def test_6_friday_evening(self):
        st = MS.us_market_state(et(2026, 11, 20, 17, 0))  # 周五 17:00
        self.assertFalse(st["open"])
        self.assertAlmostEqual(st["anchor_age_h"], 1.0)
        self.assertAlmostEqual(st["hours_to_open"], 64.5)  # 周一09:30

    def test_7_monday_morning(self):
        st = MS.us_market_state(et(2026, 11, 23, 8, 0))  # 周一 08:00
        self.assertFalse(st["open"])
        self.assertAlmostEqual(st["anchor_age_h"], 64.0)  # 上周五16:00


class TestSessionBlock(unittest.TestCase):
    def test_1_other_kind_empty(self):
        self.assertEqual(MS.session_block("other", {"gap_pct": 1.0}), "")

    def test_2_stock_closed_full(self):
        row = {"gap_pct": 2.9, "stock_dividend": 0.0333 / 3 / 365}
        txt = MS.session_block("stock", row, et(2026, 11, 21, 12, 0))
        self.assertIn("休市", txt)
        self.assertIn("20 小时前", txt)
        self.assertIn("个股溢价: +2.9%", txt)
        self.assertIn("年化 +3%", txt)
        self.assertIn("距下次开盘约 46 小时", txt)

    def test_3_stock_open(self):
        txt = MS.session_block("stock", {"gap_pct": -0.4}, et(2026, 11, 18, 11, 0))
        self.assertIn("交易中", txt)
        self.assertIn("跟踪误差", txt)
        self.assertNotIn("股息", txt)  # 无 stock_dividend 字段则不渲染

    def test_4_missing_fields_tolerated(self):
        txt = MS.session_block("stock", {}, et(2026, 11, 21, 12, 0))
        self.assertIn("休市", txt)
        self.assertNotIn("个股溢价", txt)
        self.assertNotIn("收敛定价", txt)


class TestAgentsSmoke(unittest.TestCase):
    """agents.run_debate 证据组装冒烟：mock ds，验证 [市场时段] 进证据、prompt 含指导。"""

    def test_evidence_contains_session(self):
        import agents
        seen = []

        class FakeDS:
            def chat(self, messages, purpose="", model="", max_tokens=0):
                seen.append((purpose, json.dumps(messages, ensure_ascii=False)))
                return '{"decision": "HOLD"}', {"prompt_tokens": 1, "completion_tokens": 1}

        row = {"symbol": "AMD", "kind": "stock", "close": 476.0, "chg_4h_pct": 1.2,
               "vol_z": 0.5, "stock_anchor": 480.0, "stock_chg_1d_pct": -3.0,
               "stock_vol_ratio": 1.2, "gap_pct": -0.8, "stock_dividend": 0.0001,
               "flags": ["正股-3.0%"]}
        rec = agents.run_debate("AMD", "stock", row, {"llm": {
            "model_agent": "fake", "model_decision": "fake",
            "agent_max_tokens": 10, "decision_max_tokens": 10}}, FakeDS())
        ev = rec["evidence"]
        tech_call = next(c for p_, c in seen if p_ == "AMD.tech")
        self.assertIn("非实时", tech_call)
        decision_call = next(c for p, c in seen if p == "AMD.decision")
        self.assertIn("[市场时段]", decision_call)
        self.assertIn("收敛概率高", decision_call)  # 层3 指导已在 system prompt
        self.assertTrue(rec["decision"]["decision"] in ("HOLD",))


if __name__ == "__main__":
    unittest.main()
