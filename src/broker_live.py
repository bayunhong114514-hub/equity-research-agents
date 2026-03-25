#!/usr/bin/env python3
"""broker_live —— 策略 06 的实盘执行通道（双所：券商B fapi + 券商A STOCK）。

设计（阶段二：微型实盘）：
- ccxt 统一接入；venue 路由沿用 venue_constraints.json（47 券商A + 3 券商B独占）
- 入场：市价单；杠杆 10x **逐仓**（isolated）——单笔最大损失结构性地钉在保证金上
- TP/SL：入场成交后挂**交易所侧** reduce-only 触发单（不依赖轮询；60s 监控降级为兜底）
- 硬风控三件套：
  ① 日亏熔断：当日已实现亏损 ≥ daily_loss_limit_u → 拒绝一切新开仓（平仓不受限）
  ② 总敞口上限：Σ 未平名义 ≤ max_total_notional_u
  ③ 单笔上限：notional ≤ max_notional_per_trade_u
- 账本独立：state/live_state.json + live_trades.jsonl（与纸面账本互不污染）
- ★ 安全默认：本模块只在 execution.mode == "live" 时被 run_cycle 调用；
  mode == "paper"（当前）下任何下单函数都不会执行。

密钥来源（$CONFIG_DIR/，systemd 注入）：
- broker_a.env：BROKER_A_API_KEY / BROKER_A_API_SECRET / BROKER_A_API_PASSPHRASE
- broker_b.env：BROKER_B_API_KEY / BROKER_B_API_SECRET
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
LIVE_STATE = STATE / "live_state.json"
LIVE_TRADES = STATE / "live_trades.jsonl"
BJ = timezone(timedelta(hours=8))


class LiveBrokerError(RuntimeError):
    pass


class LiveBroker:
    def __init__(self, cfg: dict[str, Any]):
        live = cfg["live"]
        self.leverage = int(live.get("leverage", 10))
        self.target_notional = float(live.get("target_notional_u", 100.0))
        self.daily_loss_limit = float(live["daily_loss_limit_u"])
        self.max_total_notional = float(live["max_total_notional_u"])
        self.max_notional_per_trade = float(live["max_notional_per_trade_u"])
        # 与纸面执行同源的语义参数（gate / TP-SL 默认）
        ex_cfg = cfg.get("execution", {})
        self.gate = float(ex_cfg.get("confidence_gate", 0.6))
        self.default_tp = float(live.get("default_tp_pct", ex_cfg.get("default_tp_pct", 6.0)))
        self.default_sl = float(live.get("default_sl_pct", ex_cfg.get("default_sl_pct", 3.0)))
        self.max_positions = int(ex_cfg.get("max_positions", 10))
        self.state = self._load()
        self._ex: dict[str, Any] = {}

    # ------------------------------------------------------------ 持久化 --
    def _load(self) -> dict[str, Any]:
        if LIVE_STATE.exists():
            st = json.loads(LIVE_STATE.read_text(encoding="utf-8"))
        else:
            st = {"version": 2, "realized_by_date": {}, "trades_n": 0}
        st.setdefault("positions", {})   # sym -> {side, qty, entry, margin, notional, tp_price, sl_price, venue, opened_bj, conf}
        return st

    def _save(self) -> None:
        STATE.mkdir(parents=True, exist_ok=True)
        tmp = LIVE_STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(LIVE_STATE)

    def _trade(self, action: str, sym: str, detail: dict[str, Any]) -> None:
        STATE.mkdir(parents=True, exist_ok=True)
        row = {"ts_bj": datetime.now(BJ).isoformat(), "action": action, "symbol": sym, **detail}
        with open(LIVE_TRADES, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    # ------------------------------------------------------------ 交易所 --
    def exchange(self, venue: str):
        if venue in self._ex:
            return self._ex[venue]
        import ccxt
        import os
        if venue == "broker_a":
            ex = ccxt.broker_a({
                "apiKey": os.environ.get("BROKER_A_API_KEY", ""),
                "secret": os.environ.get("BROKER_A_API_SECRET", ""),
                "password": os.environ.get("BROKER_A_API_PASSPHRASE", ""),
                "enableRateLimit": True,
            })
            ex.options["defaultType"] = "cash"
        elif venue == "broker_b":
            ex = ccxt.broker_b({
                "apiKey": os.environ.get("BROKER_B_API_KEY", ""),
                "secret": os.environ.get("BROKER_B_API_SECRET", ""),
                "enableRateLimit": True,
            })
        else:
            raise LiveBrokerError(f"未知 venue: {venue}")
        ex.set_sandbox_mode(False)
        self._ex[venue] = ex
        return ex

    def _ccxt_symbol(self, sym: str, venue: str) -> str:
        base = sym.split("/")[0]
        return f"{base}/CNY:CNY"  # ccxt 统一符号（两所同构）

    def _setup_leverage(self, venue: str, ccymsym: str) -> None:
        """逐仓 + 10x（幂等：已设置会抛重复设置错误，吞掉；真实失败必须留痕）。

        ★ 券商A 单币种保证金账户：set_leverage(mgnMode=isolated) 只是预设 isolated
        模式的杠杆，仓位模式由**开仓单的 tdMode** 决定（默认 cross）——见 open_position。
        """
        ex = self.exchange(venue)

        def _idem(e: Exception) -> bool:
            s = str(e)
            return ("-4046" in s or "No need to change" in s
                    or "50011" in s or "50012" in s)

        try:
            if venue == "broker_b":
                try:
                    ex.set_margin_mode("isolated", ccymsym)
                except Exception as e:  # noqa: BLE001
                    if not _idem(e):
                        print(f"[broker_live] {ccymsym} 券商B逐仓设置失败: {e}")
                try:
                    ex.set_leverage(self.leverage, ccymsym)
                except Exception as e:  # noqa: BLE001
                    if not _idem(e):
                        print(f"[broker_live] {ccymsym} 券商B杠杆设置失败: {e}")
            else:  # 券商A：long_short_mode 下杠杆按 (instId, posSide, mgnMode) 三元组设置，
                  # 多空两个方向都要设（51000 Parameter posSide error 实证）
                for ps in ("long", "short"):
                    try:
                        ex.set_leverage(self.leverage, ccymsym,
                                        params={"mgnMode": "isolated", "posSide": ps})
                    except Exception as e:  # noqa: BLE001
                        if not _idem(e):
                            print(f"[broker_live] {ccymsym} 券商A isolated 杠杆设置失败({ps}): {e}")
        except Exception as e:  # noqa: BLE001 —— 杠杆设置失败不阻塞（可能已设置）
            print(f"[broker_live] 杠杆设置警告 {ccymsym}: {e}")

    # ------------------------------------------------------------ 风控 --
    def _realized_today(self) -> float:
        today = datetime.now(BJ).strftime("%Y-%m-%d")
        return float(self.state.get("realized_by_date", {}).get(today, 0.0))

    def _record_realized(self, pnl: float) -> None:
        today = datetime.now(BJ).strftime("%Y-%m-%d")
        rb = self.state.setdefault("realized_by_date", {})
        rb[today] = round(rb.get(today, 0.0) + pnl, 4)
        # 只保留最近 7 天
        cutoff = (datetime.now(BJ) - timedelta(days=7)).strftime("%Y-%m-%d")
        self.state["realized_by_date"] = {k: v for k, v in rb.items() if k >= cutoff}

    def _risk_block(self, total_notional: float, add_notional: float) -> str | None:
        if self._realized_today() <= -self.daily_loss_limit:
            return f"日亏熔断（今日已实现 {self._realized_today():.2f} ≤ -{self.daily_loss_limit}）"
        if total_notional + add_notional > self.max_total_notional:
            return (f"总敞口超限（{total_notional:.0f}+{add_notional:.0f} "
                    f"> {self.max_total_notional:.0f}）")
        return None

    _universe_cache: set[str] | None = None

    @classmethod
    def _universe(cls) -> set[str]:
        """冻结宇宙（20 只股票代码）。不在宇宙里的意外仓 = 用户手动仓，静默处理。"""
        if cls._universe_cache is None:
            try:
                mf = json.loads((ROOT / "universe_manifest.json").read_text(encoding="utf-8"))
                cls._universe_cache = {e["symbol"] for e in mf["stocks"]}
            except Exception:  # noqa: BLE001 —— 读不到清单时退回「全部告警」（保守）
                cls._universe_cache = set()
        return cls._universe_cache

    def _venue_available(self, venue: str) -> float:
        """该所仓位账户可用 CNY（开仓前保证金预检）。查询失败返回 inf 不阻断
        （真正的下单失败仍有 OPEN_FAIL 兜底 + 孤儿仓自愈）。"""
        try:
            b = self.exchange(venue).fetch_balance()
            balance = b.get("CNY") or {}
            return float(balance.get("free") or 0)
        except Exception as e:  # noqa: BLE001
            print(f"[broker_live] {venue} 可用余额预检失败（放行）: {e}")
            return float("inf")

    def _algo_state(self, venue: str, inst_id: str, algo_id: str | None) -> str | None:
        """查 券商A 算法单状态（effective=已触发成交 / canceled=未触发已撤）。
        查不到/失败返回 None（调用方回退到市价近似）。"""
        if not algo_id:
            return None
        try:
            r = self.exchange(venue).fetch2(
                "trade/orders-algo-history", "private", "GET",
                {"ordType": "conditional", "instId": inst_id, "algoId": algo_id})
            data = r.get("data") or []
            return data[0].get("state") if data else None
        except Exception as e:  # noqa: BLE001
            print(f"[broker_live] algo 单状态查询失败 {algo_id}: {str(e)[:80]}")
            return None

    # ------------------------------------------------------------ 下单 --
    def open_position(self, sym: str, side: str, price_hint: float,
                      tp_pct: float, sl_pct: float, conf: float,
                      constraints: dict[str, Any]) -> dict[str, Any]:
        """市价开仓（多/空）+ 交易所侧 TP/SL 触发单。返回执行记录。"""
        import venues
        # 守卫①：本地账本已有该标的仓位 → 不重复开（重试安全的闸门）
        if sym in self.state.get("positions", {}):
            return {"action": "SKIP", "symbol": sym,
                    "reason": "账本已有持仓（防重复开仓）"}
        venue = venues.venue_of(sym)
        ccymsym = self._ccxt_symbol(sym, venue)
        ex = self.exchange(venue)
        # 守卫②c：决策价与执行所现价一致性（★同名不同标的防线，2026-11-20 QNT 事故：
        # 决策端券商B价 142.79 vs 券商A 同名仓位 28.01，差 5.1 倍，SL/TP 全部错锚→爆仓风险）
        try:
            last_px = float(ex.fetch_ticker(ccymsym)["last"] or 0)
        except Exception as e:  # noqa: BLE001 —— 查价失败不阻塞（开仓后核验兜底）
            print(f"[broker_live] {sym} 守卫②c 查价失败（放行）: {e}")
            last_px = 0.0
        if last_px > 0 and price_hint > 0 and abs(last_px / price_hint - 1) > 0.05:
            return {"action": "REJECT", "symbol": sym,
                    "reason": (f"决策价 {price_hint} 与 {venue} 现价 {last_px} 偏差 "
                               f"{(last_px / price_hint - 1) * 100:+.1f}% ≥5%"
                               "（疑似同名不同标的/数据源异常），拒开")}
        # 守卫②：交易所侧真源复查（state 与现实漂移时的最后防线）
        try:
            real = [p for p in ex.fetch_positions([ccymsym]) if (p.get("contracts") or 0) != 0]
            if real:
                return {"action": "SKIP", "symbol": sym,
                        "reason": f"交易所属所已有 {sym} 持仓，拒绝重复开仓"}
        except Exception as e:  # noqa: BLE001 —— 查不到持仓时保守放行（后续 reconcile 兜底）
            print(f"[broker_live] {sym} 交易所持仓预检失败（放行）: {e}")

        # 名义额：max(目标名义, 交易所最低)，且不超过单笔上限
        min_n = venues.min_notional(sym, price_hint)
        notional = max(min_n, self.target_notional)
        notional = min(notional, self.max_notional_per_trade)
        if notional < min_n:  # 上限低于交易所最低（配置错误），以最低为准
            notional = min_n
        # 总敞口：从交易所实际持仓取（真源）
        open_notional = self._total_open_notional(venue, ccymsym)
        block = self._risk_block(open_notional, notional)
        if block:
            return {"action": "REJECT", "symbol": sym, "reason": block}

        # 守卫②b：该所可用保证金预检——手动仓占用余额导致的 -2019 在这里安静跳过
        # （SKIP 留痕优于 OPEN_FAIL 告警轰炸；2026-11-10 M 失败的根因）
        need = notional / self.leverage
        avail = self._venue_available(venue)
        if avail < need * 1.2:
            return {"action": "SKIP", "symbol": sym,
                    "reason": f"{venue} 可用保证金不足（{avail:.2f}u < 需 {need * 1.2:.2f}u，"
                              f"可能被手动仓占用）"}

        # 数量规整 + 最低名义
        norm = venues.normalize_qty(sym, notional / price_hint, price_hint)
        if norm is None:
            return {"action": "REJECT", "symbol": sym, "reason": "数量规整失败"}
        qty, notional, contracts = norm

        self._setup_leverage(venue, ccymsym)
        order_side = "buy" if side == "long" else "sell"
        params: dict[str, Any] = {}
        if venue == "broker_a":
            params["posSide"] = side  # long_short_mode 双向持仓
            # ★ 单币种保证金账户（acctLv=2）：仓位模式由开仓单 tdMode 决定，
            #   不带默认 cross（2026-11-15 实证：4 个仓全是 cross）。逐仓封顶单仓损失。
            params["tdMode"] = "isolated"
        if venue == "broker_b":
            # 账户为 Hedge Mode（-4061 实证）：必须带 positionSide
            params["positionSide"] = "LONG" if side == "long" else "SHORT"
        # ★ 下单单位：券商A=张(contracts)，券商B=币(qty)
        order_qty = contracts if venue == "broker_a" else qty
        adopted = False
        try:
            order = ex.create_order(ccymsym, "market", order_side, order_qty, None, params)
            fill_price = float(order.get("average") or order.get("price") or price_hint)
        except Exception as e:  # noqa: BLE001
            # ★ 响应丢失 ≠ 未成交：查交易所真源，已成交则入账自愈（孤儿仓根因之一）
            try:
                real = [p for p in ex.fetch_positions([ccymsym]) if (p.get("contracts") or 0) != 0]
            except Exception:
                real = []
            if not real:
                return {"action": "OPEN_FAIL", "symbol": sym,
                        "error": f"下单失败且交易所无仓位: {str(e)[:120]}"}
            contracts = float(real[0].get("contracts") or 0)
            if venue == "broker_a":
                ct_val = venues.constraints()["symbols"][sym.split("/")[0]]["broker_a"]["ctVal"]
                qty = contracts * ct_val
            else:
                qty = contracts
            fill_price = float(real[0].get("entryPrice") or price_hint)
            notional = qty * fill_price
            adopted = True
        margin = notional / self.leverage

        # ★ 开仓后核验（一次 fetch 两用：逐仓模式 + 真实成交价——
        #   fill_price 绝不允许用 price_hint 兜底入账，QNT 事故根因之一）
        try:
            vp = [p for p in ex.fetch_positions([ccymsym]) if (p.get("contracts") or 0) != 0]
        except Exception as e:  # noqa: BLE001
            print(f"[broker_live] {sym} 开仓核验失败: {e}")
            vp = []
        if vp:
            mm = (vp[0].get("marginMode") or "").lower()
            if mm != "isolated":
                print(f"[broker_live] ⚠ {sym} 仓位实际 marginMode="
                      f"{vp[0].get('marginMode')}（期望 isolated，逐仓封顶未生效）")
            real_entry = float(vp[0].get("entryPrice") or 0)
            if real_entry > 0 and fill_price > 0 and abs(real_entry / fill_price - 1) > 0.05:
                print(f"[broker_live] ⚠ {sym} 交易所成交价 {real_entry} vs 回报价 "
                      f"{fill_price} 偏离>5%，改用交易所真实价入账")
            if real_entry > 0:
                fill_price = real_entry
                notional = qty * fill_price
                margin = notional / self.leverage
        else:
            print(f"[broker_live] ⚠ {sym} 下单回报成功但查无仓位——监控/对账将兜底")

        # 交易所侧 TP/SL（reduce-only 触发单）
        exit_side = "sell" if side == "long" else "buy"
        sl_price = fill_price * (1 - sl_pct / 100.0) if side == "long" \
            else fill_price * (1 + sl_pct / 100.0)
        tp_price = fill_price * (1 + tp_pct / 100.0) if side == "long" \
            else fill_price * (1 - tp_pct / 100.0)
        tp_id = sl_id = None
        try:
            if venue == "broker_b":
                pos_side = "LONG" if side == "long" else "SHORT"
                sl_o = ex.create_order(ccymsym, "STOP_MARKET", exit_side, qty, None,
                                       params={"stopPrice": round(sl_price, 8),
                                               "positionSide": pos_side})
                tp_o = ex.create_order(ccymsym, "TAKE_PROFIT_MARKET", exit_side, qty, None,
                                       params={"stopPrice": round(tp_price, 8),
                                               "positionSide": pos_side})
                sl_id, tp_id = sl_o.get("id"), tp_o.get("id")
            else:  # 券商A：条件单（reduce-only），单位=张；tdMode 须与持仓模式一致
                sl_o = ex.create_order(ccymsym, "market", exit_side, contracts, None,
                                       params={"stopLossPrice": round(sl_price, 8),
                                               "reduceOnly": True,
                                               "posSide": side,
                                               "tdMode": "isolated"})
                tp_o = ex.create_order(ccymsym, "market", exit_side, contracts, None,
                                       params={"takeProfitPrice": round(tp_price, 8),
                                               "reduceOnly": True,
                                               "posSide": side,
                                               "tdMode": "isolated"})
                sl_id, tp_id = sl_o.get("id"), tp_o.get("id")
        except Exception as e:  # noqa: BLE001 —— TP/SL 挂单失败必须立刻可见（裸仓！）
            # 仓位已存在：入账（无 TP/SL 标记），由监控兜底盯退出
            self.state["positions"][sym] = {
                "side": side, "qty": qty, "entry": fill_price,
                "margin": round(margin, 4), "notional": round(notional, 4),
                "tp_price": None, "sl_price": None, "venue": venue,
                "conf": conf, "opened_bj": datetime.now(BJ).isoformat()}
            self._save()
            self._trade("TPSL_FAIL", sym, {"error": str(e)[:200], "position": side})
            return {"action": "OPEN_TPSL_FAIL", "symbol": sym, "side": side,
                    "qty": qty, "entry": fill_price, "notional": notional,
                    "margin": margin, "error": str(e)[:200]}

        self.state["positions"][sym] = {
            "side": side, "qty": qty, "entry": fill_price,
            "margin": round(margin, 4), "notional": round(notional, 4),
            "tp_price": round(tp_price, 8), "sl_price": round(sl_price, 8),
            "venue": venue, "conf": conf, "adopted": adopted,
            "opened_bj": datetime.now(BJ).isoformat()}
        self._trade("OPEN", sym, {"side": side, "venue": venue, "qty": qty,
                                  "entry": fill_price, "margin": round(margin, 4),
                                  "notional": round(notional, 4), "adopted": adopted,
                                  "tp_price": round(tp_price, 8),
                                  "sl_price": round(sl_price, 8),
                                  "tp_id": tp_id, "sl_id": sl_id, "conf": conf})
        self._save()
        return {"action": "OPEN", "symbol": sym, "side": side, "venue": venue,
                "qty": qty, "entry": fill_price, "notional": notional,
                "margin": round(margin, 4), "adopted": adopted,
                "tp_price": round(tp_price, 8),
                "sl_price": round(sl_price, 8), "sl_id": sl_id, "tp_id": tp_id}

    def close_position(self, sym: str, side: str, price_hint: float,
                       reason: str = "CLOSE") -> dict[str, Any]:
        import venues
        venue = venues.venue_of(sym)
        ccymsym = self._ccxt_symbol(sym, venue)
        ex = self.exchange(venue)
        # 撤掉该标的挂着的 TP/SL 触发单，避免平仓后残留
        # ★ 券商B条件单已迁移 Algo API：普通 openOrders 查不到，必须走 fapiPrivate Algo 端点
        try:
            if venue == "broker_b":
                algos = ex.fapiPrivateGetOpenAlgoOrders({})
                orders_list = algos if isinstance(algos, list) else algos.get("orders", [])
                bn_sym = ccymsym.replace(":CNY", "CNY")
                for o in orders_list:
                    if o.get("symbol") == bn_sym and o.get("algoId"):
                        try:
                            ex.fapiPrivateDeleteAlgoOrder({"algoId": o["algoId"]})
                        except Exception:
                            pass
            else:
                ex.cancel_all_orders(ccymsym, params={"ordType": "conditional"})
                ex.cancel_all_orders(ccymsym, params={"ordType": "oco"})
            ex.cancel_all_orders(ccymsym)  # 兜底：普通挂单
        except Exception:
            pass
        pos = ex.fetch_positions([ccymsym])
        amt, real_side, mgn_mode = None, None, None
        for p in pos:
            contracts = float(p.get("contracts") or 0)
            if contracts > 0:
                amt = contracts
                real_side = "long" if p.get("side") in ("long", "buy") else "short"
                mgn_mode = p.get("marginMode")  # 过渡期可能仍有 cross 存量仓
                break
        if not amt:
            return {"action": "NO_POSITION", "symbol": sym}
        exit_side = "sell" if real_side == "long" else "buy"
        params = {"reduceOnly": True}
        if venue == "broker_a":
            params["posSide"] = real_side
            # tdMode 必须与持仓模式匹配（不匹配会拒单）；账本缺省按 isolated
            params["tdMode"] = mgn_mode or "isolated"
        if venue == "broker_b":
            params["positionSide"] = "LONG" if real_side == "long" else "SHORT"
        order = ex.create_order(ccymsym, "market", exit_side, amt, None, params)
        fill = float(order.get("average") or order.get("price") or price_hint)
        # 已实现盈亏入账（用账本 entry；账本缺失时用交易所 entryPrice）
        entry_ref = None
        if sym in self.state.get("positions", {}):
            entry_ref = float(self.state["positions"][sym].get("entry") or 0) or None
        if entry_ref is None:
            entry_ref = float(pos[0].get("entryPrice") or 0) or fill
        pnl = (fill - entry_ref) * amt if real_side == "long" \
            else (entry_ref - fill) * amt
        self._record_realized(pnl)
        self.state.get("positions", {}).pop(sym, None)
        self._save()
        self._trade("CLOSE", sym, {"side": real_side, "qty": amt, "exit": fill,
                                   "entry_ref": entry_ref, "pnl": round(pnl, 4),
                                   "reason": reason})
        return {"action": "CLOSE", "symbol": sym, "qty": amt, "exit": fill,
                "pnl": round(pnl, 4), "venue": venue, "reason": reason,
                "side": real_side}

    def _total_open_notional(self, venue: str, exclude: str | None = None) -> float:
        try:
            pos = self.exchange(venue).fetch_positions()
            return sum(abs(float(p.get("notional") or 0))
                       for p in pos if p.get("symbol") != exclude)
        except Exception:
            return 0.0  # 拿不到敞口时不阻断（由 max_notional_per_trade 单笔兜底）

    def reconcile(self, price_map: dict[str, float] | None = None,
                  mutate: bool = True) -> dict[str, Any]:
        """对账 + 交易所侧 TP/SL 触发检测。返回 {"venues":…, "actions":[…]}。

        - mutate=True（默认，仅 4h 周期调用）：账本有/交易所无 → TP/SL 已触发，
          以账本 entry 与最新价近似盈亏（标 approx），入账并清掉账本仓位；
        - ★ mutate=False（monitor 60s 对账用）：**只读**——检测并报告，绝不改账本。
          单一写者原则：live_state.json 只允许周期进程写，monitor 的陈旧内存
          写回会把周期刚开的仓从账本里抹掉（2026-10-31 意外仓位误报的根因）。
        - 交易所有/账本无 → 意外仓位告警（两种模式都只报不动）。
        """
        import venues
        actions: list[dict[str, Any]] = []
        out: dict[str, Any] = {"venues": {}, "actions": actions}
        by_venue: dict[str, list[str]] = {"broker_a": [], "broker_b": []}
        for sym in list(self.state.get("positions", {})):
            try:
                by_venue[venues.venue_of(sym)].append(sym)
            except KeyError:
                continue
        for venue in ("broker_a", "broker_b"):
            try:
                pos = self.exchange(venue).fetch_positions()
            except Exception as e:  # noqa: BLE001 —— 单所故障不阻断另一所
                out["venues"][venue] = {"error": str(e)[:120]}
                continue
            live = {p["symbol"].split("/")[0]: p
                    for p in pos if (p.get("contracts") or 0) != 0}
            out["venues"][venue] = {
                b: {"side": p.get("side"), "contracts": p.get("contracts"),
                    "notional": p.get("notional"), "entry": p.get("entryPrice"),
                    "liq": p.get("liquidationPrice")}
                for b, p in live.items()}
            # ① TP/SL 触发检测：账本有、交易所无
            for sym in list(by_venue[venue]):
                if sym in live:
                    # ①b 账本 entry vs 交易所真实 entry 背离自愈
                    # （账本记录污染/同名标的防线；mutate 才修——单一写者原则）
                    try:
                        real_entry = float(live[sym].get("entryPrice") or 0)
                        led_entry = float(self.state["positions"][sym].get("entry") or 0)
                    except Exception:  # noqa: BLE001
                        continue
                    if (real_entry > 0 and led_entry > 0
                            and abs(real_entry / led_entry - 1) > 0.05):
                        actions.append({"action": "ENTRY_DRIFT", "symbol": sym,
                                        "ledger": led_entry, "exchange": real_entry,
                                        "readonly": not mutate})
                        if mutate:
                            self.state["positions"][sym]["entry"] = real_entry
                            self._trade("CORRECTION", sym, {
                                "note": "账本 entry 与交易所 entryPrice 背离>5%，改用交易所价",
                                "entry_old": led_entry, "entry_real": real_entry})
                    continue
                rec = self.state["positions"][sym]  # 不 pop——由 mutate 决定
                exit_px = (price_map or {}).get(sym)
                if not exit_px:
                    try:
                        exit_px = float(self.exchange(venue).fetch_ticker(
                            f"{sym}/CNY:CNY")["last"])
                    except Exception:  # noqa: BLE001
                        exit_px = rec["entry"]
                # ★ exit 价与标签由**实际触发的 TP/SL 单**决定，不用检测时市价：
                #   触发后价格可能大幅回落（2026-11-10 BTW：SL@1.1984 成交，
                #   检测时市价 1.1091 → pnl 虚增 1.52u、止盈/止损标反）
                inst_id = f"{sym}-CNY-STOCK"
                trigger = "unknown"
                if rec.get("sl_id") and self._algo_state(
                        venue, inst_id, rec["sl_id"]) == "effective":
                    exit_px, trigger = float(rec.get("sl_price") or exit_px), "sl"
                elif rec.get("tp_id") and self._algo_state(
                        venue, inst_id, rec["tp_id"]) == "effective":
                    exit_px, trigger = float(rec.get("tp_price") or exit_px), "tp"
                direction = 1 if rec["side"] == "long" else -1
                pnl = (exit_px - rec["entry"]) * rec["qty"] * direction
                if not mutate:
                    actions.append({"action": "TPSL_HIT", "symbol": sym,
                                    "side": rec["side"], "exit": exit_px,
                                    "entry": rec["entry"], "trigger": trigger,
                                    "pnl": round(pnl, 4), "approx": True,
                                    "readonly": True})
                    continue
                self.state["positions"].pop(sym)
                self._record_realized(pnl)
                self._trade("CLOSE", sym, {"side": rec["side"], "qty": rec["qty"],
                                           "exit": exit_px, "entry_ref": rec["entry"],
                                           "pnl": round(pnl, 4), "approx": True,
                                           "reason": "EXCHANGE_TPSL_HIT"})
                actions.append({"action": "TPSL_HIT", "symbol": sym,
                                "side": rec["side"], "exit": exit_px,
                                "entry": rec["entry"], "trigger": trigger,
                                "pnl": round(pnl, 4), "approx": True})
            # ② 意外仓位：交易所有、账本无
            for b, p in live.items():
                sym_full = f"{b}/CNY:CNY"
                if b not in self.state.get("positions", {}) and sym_full not in self.state.get("positions", {}):
                    actions.append({"action": "UNEXPECTED_POSITION", "symbol": b,
                                    "side": p.get("side"), "contracts": p.get("contracts"),
                                    "notional": p.get("notional"),
                                    "manual": b not in self._universe()})
        if mutate:
            self._save()
        return out

    # ------------------------------------------------------ 决策分发（4h 周期）--
    def apply(self, decisions: list[dict[str, Any]],
              price_map: dict[str, float]) -> dict[str, Any]:
        """与 PaperExecutor.apply 同语义的实盘决策分发（多空对称）。

        - conf ≥ gate 且 BUY/SELL 才行动；同向已持仓 → 不加仓；
        - 反向信号 → 市价平仓（TP/SL 撤销在 close_position 内完成）；
        - 开仓的 TP/SL 用 LLM 决策值（缺省用 live.default_*）挂交易所侧触发单；
        - 先 reconcile 同步交易所现实（处理周期内触发的 TP/SL）。
        """
        import venues
        actions: list[dict[str, Any]] = []
        try:
            rec = self.reconcile(price_map)
            actions += rec["actions"]
        except Exception as e:  # noqa: BLE001 —— 对账失败不阻断决策分发
            actions.append({"action": "RECONCILE_FAIL", "error": str(e)[:120]})

        pos = self.state.get("positions", {})
        n_opened = 0
        for d in decisions:
            dec = d.get("decision") or {}
            sym = d.get("symbol")
            conf = float(dec.get("confidence") or 0.0)
            act = dec.get("decision")
            price = price_map.get(sym)
            if not price or price <= 0 or conf < self.gate or act not in ("BUY", "SELL"):
                continue
            want_side = "long" if act == "BUY" else "short"
            p = pos.get(sym)
            if p is not None:
                if p.get("side") == want_side:
                    continue  # 同向不加仓
                # 反转：先平旧仓（本轮不开新，下轮再看——与纸面 v1 语义一致）
                try:
                    actions.append(self.close_position(sym, p["side"], price,
                                                       reason="REVERSE"))
                except Exception as e:  # noqa: BLE001
                    actions.append({"action": "CLOSE_FAIL", "symbol": sym,
                                    "error": str(e)[:120]})
                continue
            # 无持仓 → 开仓（仓位上限守卫）
            if len(pos) >= self.max_positions:
                actions.append({"action": "REJECT", "symbol": sym,
                                "reason": f"实盘持仓数已达上限 {self.max_positions}"})
                continue
            tp = _num_or_none(dec.get("take_profit_pct"))
            sl = _num_or_none(dec.get("stop_loss_pct"))
            tp_src = "llm" if tp is not None else "default"
            sl_src = "llm" if sl is not None else "default"
            tp = min(100.0, max(0.1, tp if tp is not None else self.default_tp))
            sl = min(50.0, max(0.1, sl if sl is not None else self.default_sl))
            if sl * self.leverage / 100.0 >= 0.9:  # SL×杠杆越过 ~强平线 → 拒开
                actions.append({"action": "REJECT", "symbol": sym,
                                "reason": f"SL {sl}%×{self.leverage}x 越过强平线，拒开"})
                continue
            try:
                r = self.open_position(sym, want_side, price, tp, sl, conf, {})
                r["tp_source"], r["sl_source"] = tp_src, sl_src
            except Exception as e:  # noqa: BLE001 —— 单笔失败不影响其余决策
                r = {"action": "OPEN_FAIL", "symbol": sym, "error": str(e)[:160]}
            actions.append(r)
            if r.get("action") == "OPEN":
                n_opened += 1
        equity_approx = sum(
            (float(p.get("margin") or 0)) for p in pos.values())
        return {"actions": actions, "n_positions": len(pos),
                "n_opened": n_opened,
                "margin_committed": round(equity_approx, 2),
                "realized_today": round(self._realized_today(), 2)}


def _num_or_none(v: Any) -> float | None:
    """宽容解析 LLM 给的 TP/SL（容忍 "8%" 字符串/None/越界值）。"""
    if v is None:
        return None
    try:
        if isinstance(v, str):
            v = v.strip().rstrip("%")
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not (0.1 <= f <= 99.0):
        return None
    return f


def conf_of(d: dict[str, Any]) -> float:
    return float(d.get("confidence") or 0.0)


if __name__ == "__main__":
    print("broker_live：被 run_cycle 在 execution.mode == 'live' 时调用；"
          "本模块单独运行无副作用（仅可导入）。")
