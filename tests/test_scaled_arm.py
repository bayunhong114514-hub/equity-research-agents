#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""B 臂（分段入场）纸面执行自测。

覆盖：第 0 段即时成交、回踩补段、TTL 强撤、no_cash 撤段、绝对 TP/SL（多/空）、
反转整仓撤段、区间参数边界、A 臂（market）回归。
每步后断言现金守恒：cash == init + Σ已实现pnl（账本无未平仓时）。
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SRC))

import executor as EX  # noqa: E402

_TMP = Path(tempfile.mkdtemp(prefix="scaled_test_"))
EX.STATE = _TMP  # 账本写入临时目录，不污染开发 state/


def dec(sym: str, act: str, conf: float = 0.8, tp: float = 6.0, sl: float = 3.0,
        rng=None) -> dict:
    d = {"symbol": sym, "kind": "stock",
         "decision": {"decision": act, "confidence": conf,
                      "take_profit_pct": tp, "stop_loss_pct": sl,
                      "rationale": "test"}}
    if rng is not None:
        d["decision"]["entry_range_pct"] = rng
    return d


class ScaledArmTest(unittest.TestCase):
    def setUp(self):
        for f in _TMP.glob("*"):
            f.unlink()
        self.cfg = json.loads((SRC / "config.json").read_text(encoding="utf-8"))
        self.cfg["scaled"]["ttl_minutes"] = 240

    # ------------------------------------------------------------ 工具 --
    def _mk(self, entry_mode="scaled", book_id="scaled"):
        return EX.PaperExecutor(self.cfg, book_id=book_id, entry_mode=entry_mode)

    def _trades(self, book_id="scaled"):
        suffix = f"_{book_id}" if book_id else ""
        p = EX.STATE / f"paper_trades{suffix}.jsonl"
        if not p.exists():
            return []
        return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines()]

    def _cash_invariant(self, ex: EX.PaperExecutor, init: float = 1000.0):
        """现金守恒：init = cash + Σ未平仓腿保证金 − Σ已平仓腿pnl。
        交易日志 pnl 按 4 位小数落盘 ⇒ 容差 1e-3。"""
        st = ex.state
        open_margin = sum(l["margin"] for p in st["positions"].values()
                          for l in p.get("legs", []))
        closed_pnl = sum(r.get("pnl", 0.0) for r in self._trades("scaled")
                         if r["action"] in ("CLOSE", "TP_HIT", "SL_HIT", "LIQUIDATED"))
        self.assertAlmostEqual(st["cash"] + open_margin - closed_pnl, init,
                               delta=1e-3, msg="现金守恒破坏")
        # equity 公式：cash + Σ腿(margin + 浮动pnl)
        floating = sum(
            EX.PaperExecutor._leg_pnl(p.get("side", "long"), l["qty"], l["entry"],
                                      p["last_price"])
            for p in st["positions"].values() for l in p.get("legs", []))
        self.assertAlmostEqual(st.get("equity", 0.0),
                               st["cash"] + open_margin + floating,
                               delta=1e-3, msg="equity 公式不匹配")  # equity 落盘 round4

    def _legs(self, ex, sym):
        return ex.state["positions"].get(sym, {}).get("legs", [])

    def _pending(self, ex, sym):
        return ex.state["positions"].get(sym, {}).get("pending", [])

    # ------------------------------------------------------------ 用例 --
    def test_01_seg0_immediate_fill(self):
        ex = self._mk()
        res = ex.apply([dec("WMT", "BUY", rng=1.0)], {"WMT": 0.1})
        acts = {a["action"] for a in res["actions"]}
        self.assertIn("OPEN_SCALED", acts)
        self.assertIn("SEG_FILL", acts)
        seg0 = [a for a in res["actions"] if a["action"] == "SEG_FILL"][0]
        self.assertEqual(seg0["seg_i"], 0)
        self.assertEqual(seg0["fill_delay_min"], 0.0)
        self.assertEqual(seg0["favorable_pct"], 0.0)
        self.assertEqual(len(self._legs(ex, "WMT")), 1)
        self.assertEqual(len(self._pending(ex, "WMT")), 9)  # 100u÷1u最低名义=10段
        p = ex.state["positions"]["WMT"]
        self.assertAlmostEqual(p["tp_price"], 0.106, places=10)
        self.assertAlmostEqual(p["sl_price"], 0.097, places=10)
        self._cash_invariant(ex)

    def test_02_dip_fills_more_segments(self):
        ex = self._mk()
        ex.apply([dec("WMT", "BUY", rng=1.0)], {"WMT": 0.1})
        # 回踩到 0.0995：px_1=0.099889…px_4=0.099556 ≥ 0.0995 成交，px_5=0.099444 不成交
        res = ex.apply([], {"WMT": 0.0995})
        fills = [a for a in res["actions"] if a["action"] == "SEG_FILL"]
        self.assertEqual(len(fills), 4, "应补成交 4 段（seg1~seg4）")
        self.assertEqual(len(self._legs(ex, "WMT")), 5)
        self.assertEqual(len(self._pending(ex, "WMT")), 5)
        favs = {a["seg_i"]: a["favorable_pct"] for a in fills}
        self.assertTrue(all(v > 0 for v in favs.values()), "回踩成交应为有利偏移")
        self._cash_invariant(ex)

    def test_03_tp_absolute_closes_whole(self):
        ex = self._mk()
        ex.apply([dec("WMT", "BUY", rng=1.0)], {"WMT": 0.1})
        ex.apply([], {"WMT": 0.0995})          # 5 腿
        res = ex.apply([], {"WMT": 0.107})     # 越过 tp_price=0.106
        tp = [a for a in res["actions"] if a["action"] == "TP_HIT"]
        self.assertEqual(len(tp), 1)
        self.assertEqual(tp[0]["n_legs"], 5)
        self.assertEqual(tp[0]["n_pending_cancelled"], 5)
        self.assertNotIn("WMT", ex.state["positions"])
        self._cash_invariant(ex)
        # 有利性：区间成交的腿在 TP 价下 pnl 应优于单一决策价成交
        self.assertGreater(tp[0]["pnl"], 0)

    def test_04_ttl_expiry(self):
        ex = self._mk()
        ex.apply([dec("WMT", "BUY", rng=1.0)], {"WMT": 0.1})
        # 手术：把所有 pending 的 opened_ts 拨回 25h 前（> TTL 240min），并落盘
        for seg in ex.state["positions"]["WMT"]["pending"]:
            seg["opened_ts"] = time.time() - 25 * 3600
        ex._save()
        res = ex.apply([], {"WMT": 0.1})
        rows = self._trades("scaled")
        ttl_rows = [r for r in rows if r["action"] == "SEG_CANCEL"
                    and r.get("reason") == "ttl_expired"]
        self.assertEqual(len(ttl_rows), 9, "9 个未成交段应全部 TTL 撤销")
        cancels = [a for a in res["actions"] if a["action"] == "SEG_CANCEL"]
        self.assertEqual(len(cancels), 0)  # 确认 actions 不含 SEG_CANCEL（降噪）
        # 第 0 段已成交 → 仓保留 1 腿；pending 清零
        self.assertIn("WMT", ex.state["positions"])
        self.assertEqual(len(self._legs(ex, "WMT")), 1)
        self.assertEqual(len(self._pending(ex, "WMT")), 0)
        self._cash_invariant(ex)

    def test_05_no_cash_cancel(self):
        ex = self._mk()
        ex.apply([dec("WMT", "BUY", rng=1.0)], {"WMT": 0.1})
        ex.state["cash"] = 0.0                   # 现金耗尽
        ex.state["positions"]["WMT"]["legs"] = []
        ex.state["positions"]["WMT"]["pending"] = [
            {**s, "opened_ts": time.time()} for s in ex.state["positions"]["WMT"]["pending"]]
        ex.state["positions"]["WMT"]["pending"].append(
            {"seg_i": 99, "px": 0.1, "qty": 100.0, "notional": 10.0, "margin": 1.0,
             "opened_ts": time.time(), "opened_bj": ""})
        ex._save()
        # 价格跌到区间下沿之下 → 全部段「满足成交条件」→ 逐一因 no_cash 撤销
        ex.apply([], {"WMT": 0.09})
        no_cash = [r for r in self._trades("scaled") if r["action"] == "SEG_CANCEL"
                   and r.get("reason") == "no_cash"]
        self.assertEqual(len(no_cash), 10)
        self.assertNotIn("WMT", ex.state["positions"])
        self._cash_invariant(ex, init=0.0)  # 手术把 cash 置 0，基准随之归零

    def test_06_short_sl_absolute(self):
        ex = self._mk()
        ex.apply([dec("WMT", "SELL", rng=1.0)], {"WMT": 0.1})  # 空头，阶梯向上
        p = ex.state["positions"]["WMT"]
        self.assertEqual(p["side"], "short")
        # 第 0 段（px=决策价 0.1）已被即时成交 → pending 从第 1 段开始
        self.assertEqual(len(self._legs(ex, "WMT")), 1)
        self.assertAlmostEqual(self._pending(ex, "WMT")[0]["px"], 0.1 * (1 + 0.01 / 9),
                               places=12)
        self.assertAlmostEqual(self._pending(ex, "WMT")[-1]["px"], 0.101, places=12)
        self.assertAlmostEqual(p["sl_price"], 0.103, places=12)  # 决策价+3%
        res = ex.apply([], {"WMT": 0.104})                      # 越过 SL
        sl = [a for a in res["actions"] if a["action"] == "SL_HIT"]
        self.assertEqual(len(sl), 1)
        # 同周期语义：价格越过全部阶梯 → 先补成交剩余 9 段，再触发 SL 整仓 → 10 腿
        self.assertEqual(sl[0]["n_legs"], 10)
        self.assertLess(sl[0]["pnl"], 0)
        self.assertNotIn("WMT", ex.state["positions"])
        self._cash_invariant(ex)

    def test_07_reversal_closes_whole_and_cancels(self):
        ex = self._mk()
        ex.apply([dec("WMT", "BUY", rng=1.0)], {"WMT": 0.1})
        self.assertTrue(self._legs(ex, "WMT"))
        self.assertEqual(len(self._pending(ex, "WMT")), 9)
        res = ex.apply([dec("WMT", "SELL")], {"WMT": 0.0995})  # 反转信号
        closes = [a for a in res["actions"] if a["action"] == "CLOSE"]
        self.assertEqual(len(closes), 1)
        self.assertEqual(closes[0]["n_legs"], 1)
        self.assertEqual(closes[0]["n_pending_cancelled"], 9)
        self.assertNotIn("WMT", ex.state["positions"])
        self._cash_invariant(ex)

    def test_08_range_bounds_and_default(self):
        ex = self._mk()
        # 出界（5.0）→ 默认 1.0
        ex.apply([dec("JPM", "BUY", rng=5.0)], {"JPM": 50000.0})
        p = ex.state["positions"]["JPM"]
        self.assertEqual((p["entry_range_pct"], p["range_source"]), (1.0, "default"))
        ex.apply([dec("JPM", "SELL")], {"JPM": 50000.0})  # 平掉
        # 合法 LLM 值 0.3
        ex.apply([dec("JPM", "BUY", rng=0.3)], {"JPM": 50000.0})
        p = ex.state["positions"]["JPM"]
        self.assertEqual((p["entry_range_pct"], p["range_source"]), (0.3, "llm"))
        # 缺省 → 默认
        ex.apply([dec("JPM", "SELL")], {"JPM": 50000.0})
        ex.apply([dec("JPM", "BUY")], {"JPM": 50000.0})
        p = ex.state["positions"]["JPM"]
        self.assertEqual((p["entry_range_pct"], p["range_source"]), (1.0, "default"))
        # JPM 每段名义 7.5u+ → n_seg = floor(100/7.5)=13 → 截到 10 …按约束文件实际值
        self.assertLessEqual(p["n_segments"], self.cfg["scaled"]["max_segments"])
        self._cash_invariant(ex)

    def test_09_a_arm_regression_market_mode(self):
        ex = self._mk(entry_mode="market", book_id="")
        res = ex.apply([dec("WMT", "BUY")], {"WMT": 0.1})
        opens = [a for a in res["actions"] if a["action"] == "OPEN"]
        self.assertEqual(len(opens), 1)
        self.assertEqual(opens[0]["entry"], 0.1)
        self.assertAlmostEqual(opens[0]["notional"], 100.0, places=4)
        self.assertAlmostEqual(ex.state["cash"], 1000.0 - 10.0, places=6)
        res2 = ex.apply([], {"WMT": 0.107})   # TP 6%（留 float 余量）
        self.assertTrue(any(a["action"] == "TP_HIT" for a in res2["actions"]))
        self.assertAlmostEqual(ex.state["cash"], 1000.0 + opens[0]["notional"] * 0.07,
                               places=4)

    def test_10_equity_never_negative_and_summary_shape(self):
        ex = self._mk()
        res = ex.apply([dec("WMT", "BUY", rng=1.0)], {"WMT": 0.1})
        self.assertGreater(res["equity"], 0)
        self.assertIn("n_pending", res)
        self.assertIn("entry_mode", res)
        self.assertEqual(res["entry_mode"], "scaled")
        p = res["positions"]["WMT"]
        for k in ("n_legs", "n_pending", "avg_entry", "decision_price",
                  "range_pct", "tp_price", "sl_price"):
            self.assertIn(k, p)


if __name__ == "__main__":
    unittest.main(verbosity=2)
