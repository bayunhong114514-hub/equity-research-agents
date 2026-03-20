#!/usr/bin/env python3
"""executor —— 策略 06 的纸面执行层（券商B fapi 价格、保证金制本地撮合）。

账务模型（v4，多空对称；用户 2026-10-28 拍板 SELL 也可开空）：
- 每笔开仓：保证金 10u × 杠杆 10x = 100u 名义；现金扣保证金
- BUY conf≥门槛：无持仓 → 开多；持空 → 平空反转；持多 → 不加仓
- SELL conf≥门槛：无持仓 → 开空；持多 → 平多反转；持空 → 不加仓
- 止盈止损按 LLM 给的百分比执行（相对入场价；主账本）；影子账本 fixed25：
  固定止损 = 25%保证金÷杠杆（价格 2.5%）、无止盈、持有到反向决策——05 规格等价翻译
- mark 检查顺序（最不利优先）：强平（亏损≥90%保证金）→ 止损 → 止盈
  多头 pnl = qty×(last-entry)；空头 pnl = qty×(entry-last)
- equity = 现金 + Σ(保证金 + 浮动盈亏)
- 检查粒度 = 4h 周期（盘中插针不可见，纸面近似，报告已披露）
- ★ 反转信号（BUY 遇空头 / SELL 遇多头）v1 只平仓不反手，下轮再看（避免单周期双向复杂化）
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

try:
    import fcntl  # Linux：账本并发写串行化（4h 周期 vs 实时监控）
except ImportError:  # Windows 本地开发/测试：单进程，无锁需求
    fcntl = None

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
BJ = timezone(timedelta(hours=8))


class PaperExecutor:
    """exit_mode：
    - "llm_tpsl"（主账本）：开仓挂 LLM 给的 TP/SL，缺省用 config 默认
    - "fixed25"（影子账本）：同一套决策，固定止损 = 25%保证金 ÷ 杠杆（价格 2.5%）、无止盈、
      持有到反向决策——05 研究采纳项在 10x 下的等价翻译
    """

    def __init__(self, cfg: dict[str, Any], exit_mode: str = "llm_tpsl", book_id: str = "",
                 entry_mode: str = "market"):
        """entry_mode：
        - "market"（A 臂，默认）：决策价市价全仓，行为与 v4 完全一致
        - "scaled"（B 臂）：LLM 决策 entry_range_pct 定区间单边宽度，等分 max 段
          限价阶梯（BUY 向下 / SELL 向上，第 0 段钉决策价即时成交）；
          TP/SL 绝对价位锚定决策价、全段共用；未成交段 TTL 强撤（模拟盘专用）
        """
        ex = cfg["execution"]
        self.exit_mode = exit_mode
        self.entry_mode = entry_mode
        self.book_id = book_id
        self.gate = float(ex["confidence_gate"])
        self.notional = float(ex["notional_per_trade"])
        self.leverage = int(ex["leverage"])
        self.margin = float(ex["margin_per_trade"])
        self.liq_ratio = float(ex.get("liq_pnl_ratio", 0.9))
        self.max_pos = int(ex["max_positions"])
        self.init_equity = float(ex["init_equity"])
        self.default_tp = float(ex.get("default_tp_pct", 6.0))
        self.default_sl = float(ex.get("default_sl_pct", 3.0))
        # 影子账本的固定止损：05 规格 25% 是 1x 价格止损，换算到当前杠杆
        self.fixed25_price_pct = 25.0 / self.leverage
        # B 臂分段入场参数（仅 entry_mode="scaled" 用到）
        sc = cfg.get("scaled", {})
        self.sc_max_segments = int(sc.get("max_segments", 10))
        self.sc_ttl_min = float(sc.get("ttl_minutes", 240))
        self.sc_default_range = float(sc.get("default_range_pct", 1.0))
        self.sc_min_range = float(sc.get("min_range_pct", 0.2))
        self.sc_max_range = float(sc.get("max_range_pct", 3.0))
        assert abs(self.margin * self.leverage - self.notional) < 1e-6, \
            "保证金×杠杆 必须等于名义额"
        suffix = f"_{book_id}" if book_id else ""
        self.paper_file = STATE / f"paper{suffix}.json"
        self.trades_file = STATE / f"paper_trades{suffix}.jsonl"
        self.lock_file = STATE / f".paper{suffix}.lock"
        self.state = self._load()

    @contextlib.contextmanager
    def _locked(self):
        """进程间文件锁：4h 周期与实时监控并发写同一账本时串行化（Windows 下跳过）。"""
        if fcntl is None:
            yield
            return
        STATE.mkdir(parents=True, exist_ok=True)
        fd = open(self.lock_file, "w")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            fd.close()

    # ------------------------------------------------------------ 持久化 --
    def _load(self) -> dict[str, Any]:
        if self.paper_file.exists():
            return json.loads(self.paper_file.read_text(encoding="utf-8"))
        return {"version": 4, "book_id": self.book_id, "exit_mode": self.exit_mode,
                "entry_mode": self.entry_mode,
                "init_equity": self.init_equity,
                "cash": self.init_equity, "positions": {}}

    def _save(self) -> None:
        STATE.mkdir(parents=True, exist_ok=True)
        tmp = self.paper_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.paper_file)

    def _trade(self, action: str, sym: str, detail: dict[str, Any]) -> None:
        STATE.mkdir(parents=True, exist_ok=True)
        row = {"ts_bj": datetime.now(BJ).isoformat(), "action": action, "symbol": sym, **detail}
        with open(self.trades_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    # ------------------------------------------------------------ 工具 --
    @staticmethod
    def _pnl(p: dict[str, Any], price: float) -> float:
        """按方向计算盈亏（10x 已含在 qty 里）。"""
        if p.get("side") == "short":
            return p["qty"] * (p["entry"] - price)
        return p["qty"] * (price - p["entry"])

    def _resolve_tpsl(self, dec: dict[str, Any], sym: str) -> tuple[str | None, str, float | None, float, dict[str, Any] | None]:
        """解析止盈止损。影子账本（fixed25）：固定止损、无止盈；主账本：LLM 优先，缺省默认。
        SL×杠杆越过强平线返回拒开（仅主账本会发生——影子 SL 2.5%×10=25% < 90%）。"""
        if self.exit_mode == "fixed25":
            return None, "fixed25", None, self.fixed25_price_pct, None
        tp_src = "llm" if dec.get("take_profit_pct") is not None else "default"
        sl_src = "llm" if dec.get("stop_loss_pct") is not None else "default"
        tp = _num_or_none(dec.get("take_profit_pct"))
        sl = _num_or_none(dec.get("stop_loss_pct"))
        if tp is None:
            tp_src = "default"
            tp = self.default_tp
        if sl is None:
            sl_src = "default"
            sl = self.default_sl
        tp = min(100.0, max(0.1, tp))
        sl = min(50.0, max(0.1, sl))
        if sl * self.leverage / 100.0 >= self.liq_ratio:
            return tp_src, sl_src, tp, sl, {
                "action": "REJECT", "symbol": sym,
                "reason": f"SL {sl}%×{self.leverage}x 已越过强平线，拒开"}
        return tp_src, sl_src, tp, sl, None

    # ---------------------------------------------- B 臂：分段限价入场 --
    @staticmethod
    def _leg_pnl(side: str, qty: float, entry: float, price: float) -> float:
        """单腿盈亏（10x 已含在 qty 里）。"""
        if side == "short":
            return qty * (entry - price)
        return qty * (price - entry)

    def _range_pct(self, dec: dict[str, Any]) -> tuple[float, str]:
        """LLM 决策的入场区间单边宽度（%）。缺省/出界走 config 默认。"""
        v = dec.get("entry_range_pct")
        if v is not None:
            try:
                x = float(str(v).replace("%", "").strip())
                if self.sc_min_range <= x <= self.sc_max_range:
                    return x, "llm"
            except (ValueError, TypeError):
                pass
        return self.sc_default_range, "default"

    def _open_scaled(self, sym: str, side: str, price: float, d: dict[str, Any],
                     actions: list[dict[str, Any]]) -> None:
        """B 臂开仓：等分 max 段限价阶梯。

        - 段价：BUY 自决策价**向下**、SELL **向上**等差排列；第 0 段 = 决策价
          （首次 check_exits 即成交，保证基础敞口）
        - TP/SL：绝对价位锚定决策价，全段共用（LLM 论点位语义）
        - 保证金在**成交时**才扣；现金不足撤该段；未成交段 TTL 强撤
        """
        import venues  # noqa: PLC0415
        if len(self.state["positions"]) >= self.max_pos:
            actions.append({"action": "REJECT", "symbol": sym,
                            "reason": f"持仓数已达上限 {self.max_pos}"})
            return
        conf = float((d.get("decision") or {}).get("confidence") or 0.0)
        tp_src, sl_src, tp, sl, reject = self._resolve_tpsl(d.get("decision") or {}, sym)
        if reject:
            actions.append(reject)
            return
        rng, rng_src = self._range_pct(d.get("decision") or {})
        try:
            venue = venues.venue_of(sym)
        except Exception:
            venue = "broker_b"
        try:
            min_n = venues.min_notional(sym, price)
        except Exception:
            min_n = self.notional
        n_seg = max(1, min(self.sc_max_segments,
                           int(self.notional // max(min_n, 1e-9))))
        pending: list[dict[str, Any]] = []
        for i in range(n_seg):
            off = (rng / 100.0) * (i / (n_seg - 1)) if n_seg > 1 else 0.0
            px = price * (1 - off) if side == "long" else price * (1 + off)
            norm = venues.normalize_qty(sym, (self.notional / n_seg) / px, px)
            if norm is None:
                continue
            qty, seg_notional, _c = norm
            pending.append({"seg_i": i, "px": px, "qty": qty,
                            "notional": seg_notional,
                            "margin": seg_notional / self.leverage,
                            "opened_ts": time.time(),
                            "opened_bj": datetime.now(BJ).isoformat()})
        if not pending:
            actions.append({"action": "REJECT", "symbol": sym, "reason": "分段数量规整失败"})
            return
        if side == "long":
            tp_price, sl_price = price * (1 + tp / 100.0), price * (1 - sl / 100.0)
        else:
            tp_price, sl_price = price * (1 - tp / 100.0), price * (1 + sl / 100.0)
        self.state["positions"][sym] = {
            "kind": d.get("kind"), "side": side, "venue": venue,
            "leverage": self.leverage, "decision_price": price,
            "tp_price": tp_price, "sl_price": sl_price,
            "tp_pct": tp, "sl_pct": sl, "tp_source": tp_src, "sl_source": sl_src,
            "entry_range_pct": rng, "range_source": rng_src, "n_segments": len(pending),
            "decision_conf": conf, "legs": [], "pending": pending,
            "opened_bj": datetime.now(BJ).isoformat(), "last_price": price}
        for seg in pending:
            self._trade("SEG_OPEN", sym, {"side": side, "venue": venue,
                                          "seg_i": seg["seg_i"],
                                          "px": round(seg["px"], 8), "qty": seg["qty"],
                                          "notional": round(seg["notional"], 4),
                                          "margin": round(seg["margin"], 4),
                                          "range_pct": rng, "range_source": rng_src})
        actions.append({"action": "OPEN_SCALED", "symbol": sym, "side": side,
                        "venue": venue, "n_segments": len(pending),
                        "range_pct": rng, "range_source": rng_src,
                        "px_band": f"{pending[0]['px']:.6g}~{pending[-1]['px']:.6g}",
                        "tp_price": round(tp_price, 8), "sl_price": round(sl_price, 8),
                        "tp_source": tp_src, "sl_source": sl_src})

    def _process_pending(self, price_map: dict[str, float],
                         actions: list[dict[str, Any]]) -> None:
        """B 臂待成交段：TTL 强撤 + 限价撮合（60s 价格粒度，纸面近似）。

        成交判定（保守）：buy 限价 = 价格触及 px 即成交（last ≤ px）；
        short 限价 = last ≥ px。fill_delay 与有利偏移落交易日志供 A/B 复盘。
        """
        now = time.time()
        pos: dict[str, Any] = self.state["positions"]
        for sym in list(pos):
            p = pos[sym]
            if not p.get("pending"):
                continue
            price = price_map.get(sym) or p.get("last_price") or 0.0
            if price <= 0:
                continue
            p["last_price"] = price
            still: list[dict[str, Any]] = []
            for seg in p["pending"]:
                age = now - seg["opened_ts"]
                if age > self.sc_ttl_min * 60:
                    self._trade("SEG_CANCEL", sym, {"side": p.get("side"),
                                                    "seg_i": seg["seg_i"],
                                                    "px": round(seg["px"], 8),
                                                    "reason": "ttl_expired"})
                    continue
                filled = (price <= seg["px"]) if p.get("side") == "long" \
                    else (price >= seg["px"])
                if not filled:
                    still.append(seg)
                    continue
                if self.state["cash"] < seg["margin"]:
                    self._trade("SEG_CANCEL", sym, {"side": p.get("side"),
                                                    "seg_i": seg["seg_i"],
                                                    "px": round(seg["px"], 8),
                                                    "reason": "no_cash"})
                    continue
                self.state["cash"] -= seg["margin"]
                delay_min = round(age / 60.0, 1)
                dp = p.get("decision_price") or seg["px"]
                fav = ((dp - seg["px"]) / dp * 100.0 if p.get("side") == "long"
                       else (seg["px"] - dp) / dp * 100.0)
                p.setdefault("legs", []).append({
                    "seg_i": seg["seg_i"], "qty": seg["qty"], "entry": seg["px"],
                    "margin": seg["margin"], "notional": seg["notional"],
                    "filled_ts": now, "fill_delay_min": delay_min,
                    "favorable_pct": round(fav, 3)})
                self._trade("SEG_FILL", sym, {"side": p.get("side"),
                                              "seg_i": seg["seg_i"],
                                              "px": round(seg["px"], 8),
                                              "qty": seg["qty"],
                                              "margin": round(seg["margin"], 4),
                                              "fill_delay_min": delay_min,
                                              "favorable_pct": round(fav, 3)})
                actions.append({"action": "SEG_FILL", "symbol": sym,
                                "side": p.get("side"), "seg_i": seg["seg_i"],
                                "px": seg["px"], "fill_delay_min": delay_min,
                                "favorable_pct": round(fav, 3)})
            p["pending"] = still
            if not p["pending"] and not p.get("legs"):
                pos.pop(sym)

    def _close_whole(self, sym: str, p: dict[str, Any], exit_price: float,
                     action: str) -> dict[str, Any] | None:
        """B 臂整仓退出：平所有腿 + 撤所有待成交段。返回聚合 action（无腿返回 None）。"""
        total_pnl = 0.0
        for leg in p.get("legs", []):
            pnl = self._leg_pnl(p.get("side", "long"), leg["qty"], leg["entry"], exit_price)
            total_pnl += pnl
            self.state["cash"] += leg["margin"] + pnl
            self._trade(action, sym, {"side": p.get("side"), "seg_i": leg.get("seg_i"),
                                      "qty": leg["qty"], "entry": leg["entry"],
                                      "exit": exit_price, "margin": leg["margin"],
                                      "leverage": p.get("leverage"),
                                      "pnl": round(pnl, 4)})
        for seg in p.get("pending", []):
            self._trade("SEG_CANCEL", sym, {"side": p.get("side"), "seg_i": seg["seg_i"],
                                            "px": round(seg["px"], 8),
                                            "reason": "position_closed"})
        if not p.get("legs"):
            return None
        return {"action": action, "symbol": sym, "side": p.get("side"),
                "pnl": round(total_pnl, 4), "exit": exit_price,
                "n_legs": len(p["legs"]),
                "n_pending_cancelled": len(p.get("pending", []))}

    def _open(self, sym: str, side: str, price: float, d: dict[str, Any],
              actions: list[dict[str, Any]]) -> None:
        """统一开仓（多/空，双所路由），含全部守卫。调用前已确认方向与无持仓。"""
        import venues  # noqa: PLC0415 —— 双所路由与约束
        if len(self.state["positions"]) >= self.max_pos:
            actions.append({"action": "REJECT", "symbol": sym,
                            "reason": f"持仓数已达上限 {self.max_pos}"})
            return
        conf = float((d.get("decision") or {}).get("confidence") or 0.0)
        tp_src, sl_src, tp, sl, reject = self._resolve_tpsl(d.get("decision") or {}, sym)
        if reject:
            actions.append(reject)
            return
        # 名义额自适应：config 名义 < 该所最低名义时自动抬升（BTC 类）；保证金随之动态化
        try:
            min_n = venues.min_notional(sym, price)
        except Exception:
            min_n = self.notional
        notional = max(self.notional, min_n)
        margin = notional / self.leverage
        if self.state["cash"] < margin:
            actions.append({"action": "REJECT", "symbol": sym, "reason": "现金不足"})
            return
        # 按所规整数量（券商A 张 / 券商B step），名义随之微调
        norm = venues.normalize_qty(sym, notional / price, price)
        if norm is None:
            actions.append({"action": "REJECT", "symbol": sym, "reason": "数量规整失败"})
            return
        qty, notional, _contracts = norm
        margin = notional / self.leverage
        if self.state["cash"] < margin:
            actions.append({"action": "REJECT", "symbol": sym, "reason": "现金不足"})
            return
        try:
            venue = venues.venue_of(sym)
        except Exception:
            venue = "broker_b"
        self.state["positions"][sym] = {
            "kind": d.get("kind"), "side": side, "venue": venue,
            "qty": qty, "entry": price, "notional": notional, "margin": margin,
            "leverage": self.leverage, "decision_conf": conf,
            "tp_pct": tp, "sl_pct": sl, "tp_source": tp_src, "sl_source": sl_src,
            "opened_bj": datetime.now(BJ).isoformat(), "last_price": price}
        self.state["cash"] -= margin
        self._trade("OPEN", sym, {"side": side, "venue": venue, "qty": qty, "entry": price,
                                  "margin": round(margin, 4), "leverage": self.leverage,
                                  "notional": round(notional, 4),
                                  "tp_pct": tp, "sl_pct": sl,
                                  "tp_source": tp_src, "sl_source": sl_src, "conf": conf})
        actions.append({"action": "OPEN", "symbol": sym, "side": side, "venue": venue,
                        "qty": qty, "entry": price, "margin": round(margin, 4),
                        "leverage": self.leverage, "notional": round(notional, 4),
                        "tp_pct": tp, "sl_pct": sl,
                        "tp_source": tp_src, "sl_source": sl_src})

    def _close(self, sym: str, p: dict[str, Any], exit_price: float, action: str) -> dict[str, Any]:
        pnl = self._pnl(p, exit_price)
        self.state["cash"] += p["margin"] + pnl
        self._trade(action, sym, {"side": p.get("side"), "qty": p["qty"],
                                  "entry": p["entry"], "exit": exit_price,
                                  "margin": p["margin"], "leverage": p["leverage"],
                                  "tp_pct": p.get("tp_pct"), "sl_pct": p.get("sl_pct"),
                                  "pnl": round(pnl, 4)})
        return {"action": action, "symbol": sym, "side": p.get("side"),
                "pnl": round(pnl, 4), "exit": exit_price, "margin": p["margin"]}

    # ------------------------------------------------------------ 主流程 --
    def apply(self, decisions: list[dict[str, Any]], price_map: dict[str, float]) -> dict[str, Any]:
        """应用本轮决策（多空对称开仓 + 挂 TP/SL）+ 退出检查，返回摘要。"""
        with self._locked():
            # 防并发：锁内重载最新账本（监控进程可能刚更新过）
            self.state = self._load()
            actions: list[dict[str, Any]] = []
            pos: dict[str, Any] = self.state["positions"]

            for d in decisions:
                dec = d.get("decision") or {}
                sym, conf = d.get("symbol"), float(dec.get("confidence") or 0.0)
                price = price_map.get(sym)
                if not price or price <= 0:
                    continue
                act = dec.get("decision")
                if conf < self.gate or act not in ("BUY", "SELL"):
                    continue
                p = pos.get(sym)
                want_side = "long" if act == "BUY" else "short"
                if p is None:
                    if self.entry_mode == "scaled":
                        self._open_scaled(sym, want_side, price, d, actions)
                    else:
                        self._open(sym, want_side, price, d, actions)
                elif p.get("side") == want_side:
                    continue  # 方向一致 → 不加仓
                else:
                    # 反转信号：先平旧仓（v1 不同周期反手，下轮再看）
                    if self.entry_mode == "scaled":
                        a = self._close_whole(sym, pos.pop(sym), price, "CLOSE")
                        if a:
                            actions.append(a)
                    else:
                        actions.append(self._close(sym, pos.pop(sym), price, "CLOSE"))

            actions += self.check_exits(price_map)
            return self._summary(actions)

    def check_exits(self, price_map: dict[str, float]) -> list[dict[str, Any]]:
        """mark + 强平/止损/止盈检查（4h 周期与实时监控共用；调用方负责持锁）。

        B 臂（scaled）额外负责：待成交段的 TTL 强撤与限价撮合；
        TP/SL 用**绝对价位**（锚定决策价），逐腿强平。
        """
        actions: list[dict[str, Any]] = []
        pos: dict[str, Any] = self.state["positions"]
        if self.entry_mode == "scaled":
            self._process_pending(price_map, actions)
            for sym in list(pos):
                p = pos[sym]
                if sym in price_map and price_map[sym] > 0:
                    p["last_price"] = price_map[sym]
                last = p["last_price"]
                # ① 逐腿强平（亏损 ≥ 90% 该腿保证金）
                for leg in list(p.get("legs", [])):
                    lpnl = self._leg_pnl(p["side"], leg["qty"], leg["entry"], last)
                    if lpnl <= -leg["margin"] * self.liq_ratio:
                        p["legs"].remove(leg)
                        self.state["cash"] += leg["margin"] + lpnl
                        self._trade("LIQUIDATED", sym,
                                    {"side": p.get("side"), "seg_i": leg.get("seg_i"),
                                     "qty": leg["qty"], "entry": leg["entry"],
                                     "exit": last, "margin": leg["margin"],
                                     "pnl": round(lpnl, 4)})
                        actions.append({"action": "LIQUIDATED", "symbol": sym,
                                        "side": p.get("side"), "seg_i": leg.get("seg_i"),
                                        "pnl": round(lpnl, 4), "exit": last})
                # ② 绝对 TP/SL（锚定决策价，整仓退出；止损优先 = 最不利顺序）
                if p.get("legs"):
                    long_side = p.get("side") == "long"
                    hit_sl = (last <= p["sl_price"]) if long_side else (last >= p["sl_price"])
                    hit_tp = (last >= p["tp_price"]) if long_side else (last <= p["tp_price"])
                    trig = "SL_HIT" if hit_sl else ("TP_HIT" if hit_tp else None)
                    if trig:
                        a = self._close_whole(sym, pos.pop(sym), last, trig)
                        if a:
                            actions.append(a)
                        continue
                if not p.get("legs") and not p.get("pending"):
                    pos.pop(sym)
        else:
            for sym in list(pos):
                p = pos[sym]
                if sym in price_map and price_map[sym] > 0:
                    p["last_price"] = price_map[sym]
                pnl = self._pnl(p, p["last_price"])
                if pnl <= -p["margin"] * self.liq_ratio:
                    actions.append(self._close(sym, pos.pop(sym), p["last_price"], "LIQUIDATED"))
                    continue
                if p.get("side") == "short":
                    sl_level = p["entry"] * (1 + p["sl_pct"] / 100.0)   # 空头：涨过止损线
                    tp_level = p["entry"] * (1 - p["tp_pct"] / 100.0) if p.get("tp_pct") is not None else None
                    hit_sl, hit_tp = p["last_price"] >= sl_level, \
                        (tp_level is not None and p["last_price"] <= tp_level)
                else:
                    sl_level = p["entry"] * (1 - p["sl_pct"] / 100.0)
                    tp_level = p["entry"] * (1 + p["tp_pct"] / 100.0) if p.get("tp_pct") is not None else None
                    hit_sl, hit_tp = p["last_price"] <= sl_level, \
                        (tp_level is not None and p["last_price"] >= tp_level)
                if hit_sl:  # 止损优先于止盈（最不利顺序）
                    actions.append(self._close(sym, pos.pop(sym), p["last_price"], "SL_HIT"))
                    continue
                if hit_tp:
                    actions.append(self._close(sym, pos.pop(sym), p["last_price"], "TP_HIT"))
                    continue

        if self.entry_mode == "scaled":
            equity = self.state["cash"] + sum(
                leg["margin"] + self._leg_pnl(p["side"], leg["qty"], leg["entry"],
                                              p["last_price"])
                for p in pos.values() for leg in p.get("legs", []))
        else:
            equity = self.state["cash"] + sum(
                p["margin"] + self._pnl(p, p["last_price"]) for p in pos.values())
        self.state["equity"] = round(equity, 4)
        self.state["updated_bj"] = datetime.now(BJ).isoformat()
        self._save()
        return actions

    def _summary(self, actions: list[dict[str, Any]]) -> dict[str, Any]:
        if self.entry_mode == "scaled":
            ps: dict[str, Any] = {}
            for s, p in self.state["positions"].items():
                legs = p.get("legs", [])
                qty = sum(l["qty"] for l in legs)
                margin = sum(l["margin"] for l in legs)
                avg = (sum(l["qty"] * l["entry"] for l in legs) / qty) if qty else None
                pnl = sum(self._leg_pnl(p.get("side", "long"), l["qty"], l["entry"],
                                        p["last_price"]) for l in legs)
                ps[s] = {"kind": p.get("kind"), "side": p.get("side"),
                         "n_legs": len(legs), "n_pending": len(p.get("pending", [])),
                         "n_segments": p.get("n_segments"),
                         "qty": qty, "avg_entry": round(avg, 8) if avg else None,
                         "decision_price": p.get("decision_price"),
                         "margin": round(margin, 4),
                         "range_pct": p.get("entry_range_pct"),
                         "range_source": p.get("range_source"),
                         "tp_price": p.get("tp_price"), "sl_price": p.get("sl_price"),
                         "pnl": round(pnl, 2), "last": p.get("last_price"),
                         "opened_bj": str(p.get("opened_bj", ""))[:16]}
            return {"actions": actions, "equity": self.state.get("equity", 0),
                    "cash": round(self.state["cash"], 2),
                    "n_positions": len(ps),
                    "n_pending": sum(v["n_pending"] for v in ps.values()),
                    "entry_mode": self.entry_mode, "leverage": self.leverage,
                    "margin_per_trade": self.margin,
                    "positions": ps}
        return {"actions": actions, "equity": self.state["equity"],
                "cash": round(self.state["cash"], 2),
                "n_positions": len(self.state["positions"]),
                "leverage": self.leverage, "margin_per_trade": self.margin,
                "positions": {s: {"kind": p["kind"], "side": p.get("side", "long"),
                                  "qty": p["qty"], "entry": p["entry"],
                                  "last": p["last_price"], "margin": p["margin"],
                                  "lev": p["leverage"],
                                  "tp_pct": p.get("tp_pct"), "sl_pct": p.get("sl_pct"),
                                  "tp_source": p.get("tp_source"), "sl_source": p.get("sl_source"),
                                  "pnl": round(self._pnl(p, p["last_price"]), 2),
                                  "pnl_vs_margin_pct": round(
                                      self._pnl(p, p["last_price"]) / p["margin"] * 100, 1),
                                  "opened_bj": str(p.get("opened_bj", ""))[:16]}
                              for s, p in self.state["positions"].items()}}


def _num_or_none(v: Any) -> float | None:
    """宽容解析 TP/SL：容忍 '8%' / '8' / 8 / null；出界返回 None（走默认）。"""
    if v is None:
        return None
    try:
        x = float(str(v).replace("%", "").strip())
    except (ValueError, TypeError):
        return None
    return x if 0.1 <= x <= 100 else None
