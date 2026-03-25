#!/usr/bin/env python3
"""run_cycle —— 策略 06 的 4h 周期编排入口。

流程：加载冻结宇宙 → 预筛快照（量化旗标）→ LLM 轻检查点名 → 候选并集
→ 全辩论（仅候选）→ 决策日志 JSONL → 企微推送（有候选或每日汇总时）。

用法：
    python run_cycle.py               # 正常周期
    python run_cycle.py --dry-run     # 只出快照与预筛结果，不调 LLM、不下单
    python run_cycle.py --light-only  # 只跑轻检查（调试用）
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

import ds_client as DS
import screener
import agents as AG

ROOT = Path(__file__).resolve().parent
CFG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
MANIFEST = json.loads((ROOT / CFG["universe_file"]).read_text(encoding="utf-8"))
STATE = ROOT / "state"
BJ = timezone(timedelta(hours=8))


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def _light_check(rows_table: str, gctx: dict[str, Any], cfg: dict[str, Any]) -> list[dict[str, str]]:
    """LLM 轻检查：一次 Flash 调用读全表点名。返回 [{"symbol","reason"}]。"""
    llm = cfg["llm"]
    valid = {r["symbol"] for r in _all_rows_cached}
    prompt = (
        "你是监控助手。下面是 50 个标的的异常快照表。"
        "找出今天值得深入研究的标的（新闻级变化/跨行模式/数字外的异常），"
        "严格输出 JSON：{\"candidates\":[{\"symbol\":\"...\",\"reason\":\"一句话\"}]}。"
        "大多数时候应为空或 1~2 个；没有就返回空列表。只输出 JSON。\n\n" + rows_table)
    content, _ = DS.chat([{"role": "user", "content": prompt}],
                         purpose="light_check", model=llm["model_light"],
                         max_tokens=llm["light_max_tokens"])
    m = re.search(r"\{.*\}", content, re.S)
    if not m:
        return []
    try:
        d = json.loads(m.group(0))
    except json.JSONDecodeError:
        return []
    out = []
    for c in d.get("candidates", [])[:cfg["screener"]["max_candidates"]]:
        s = str(c.get("symbol", "")).upper().split("/")[0]
        if s in valid:
            out.append({"symbol": s, "reason": str(c.get("reason", ""))[:160]})
    return out


_all_rows_cached: list[dict[str, Any]] = []


def main() -> int:
    ap = argparse.ArgumentParser(description="策略 06 · LLM 多智能体 4h 周期")
    ap.add_argument("--dry-run", action="store_true", help="只出快照与预筛，不调 LLM")
    ap.add_argument("--light-only", action="store_true", help="只跑到轻检查")
    args = ap.parse_args()

    now_bj = datetime.now(BJ)
    cycle_id = now_bj.strftime("%Y%m%d_%H%M")
    log(f"=== 周期 {cycle_id} 开始 · 宇宙 {len(MANIFEST['stocks'])} ===")

    # ---- ① 预筛快照 ----
    rows, quant_cands, gctx = screener.build_snapshot(MANIFEST, CFG)
    global _all_rows_cached
    _all_rows_cached = rows
    n_flags = sum(1 for r in rows if r.get("flags"))
    log(f"快照完成：{len(rows)} 标的 · {n_flags} 个有旗标 · 量化候选 {quant_cands}")

    # ---- ② 轻检查 ----
    light_noms: list[dict[str, str]] = []
    if not args.dry_run:
        try:
            light_noms = _light_check(screener.digest_table(rows, gctx), gctx, CFG)
            log(f"轻检查点名: {[(c['symbol'], c['reason'][:30]) for c in light_noms] or '无'}")
        except DS.DsError as e:
            log(f"⚠ 轻检查失败（跳过，不影响量化候选）: {e}")
    if args.dry_run or args.light_only:
        out = {"cycle_id": cycle_id, "quant_candidates": quant_cands,
               "light_nominations": light_noms, "global": gctx,
               "rows_flagged": [r for r in rows if r.get("flags")]}
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    # ---- ③ 候选并集（按旗标数降序 → |4h涨跌| 降序，截断至 max_candidates）----
    row_by_sym = {r["symbol"]: r for r in rows}
    cand_syms: list[str] = []
    for s in quant_cands + [c["symbol"] for c in light_noms]:
        if s not in cand_syms:
            cand_syms.append(s)

    def _rank_key(s: str) -> tuple[int, float]:
        r = row_by_sym.get(s, {})
        return (len(r.get("flags") or []), -abs(float(r.get("chg_4h_pct") or 0.0)))

    cand_syms = sorted(cand_syms, key=_rank_key, reverse=True)[:int(CFG["screener"]["max_candidates"])]
    if not cand_syms:
        log("本轮无候选。")
        _push(cycle_id, [], gctx, cost_note=True)
        return 0
    log(f"候选并集: {cand_syms}")

    # ---- ④ 全辩论 + 决策日志（候选互相独立 → 并发执行，压缩入场延迟）----
    STATE.mkdir(parents=True, exist_ok=True)
    dec_file = STATE / f"decisions_{now_bj.strftime('%Y-%m-%d')}.jsonl"
    light_by_sym = {c["symbol"]: c["reason"] for c in light_noms}
    decisions = _debate_all(cand_syms, row_by_sym, light_by_sym,
                            cycle_id, now_bj, dec_file, gctx)

    # ---- ⑤ 纸面执行（券商B 模拟盘 · 本地撮合；主账本 + 固定25%影子账本）----
    price_map = {r["symbol"]: r["close"] for r in rows if r.get("close")}
    paper: dict[str, Any] | None = None
    if CFG.get("execution", {}).get("enabled"):
        try:
            import executor  # noqa: PLC0415
            ex = executor.PaperExecutor(CFG)
            paper = ex.apply(decisions, price_map)
            if CFG.get("shadow", {}).get("enabled"):
                ex_s = executor.PaperExecutor(CFG, exit_mode="fixed25", book_id="fixed25")
                shadow = ex_s.apply(decisions, price_map)
                paper["shadow_equity"] = shadow["equity"]
                paper["shadow_n"] = shadow["n_positions"]
                log(f"影子账本(固定25%无止盈)权益 {shadow['equity']:,.2f}")
            if CFG.get("scaled", {}).get("enabled"):
                # B 臂分段入场：同决策、LLM 区间限价阶梯、绝对 TP/SL——与 A 臂对照
                ex_sc = executor.PaperExecutor(CFG, book_id="scaled", entry_mode="scaled")
                scaled = ex_sc.apply(decisions, price_map)
                paper["scaled_equity"] = scaled["equity"]
                paper["scaled_n"] = scaled["n_positions"]
                paper["scaled_pending"] = scaled.get("n_pending", 0)
                paper["scaled_actions"] = scaled["actions"]
                log(f"分段B臂权益 {scaled['equity']:,.2f} · 持仓 {scaled['n_positions']}"
                    f" · 待成交段 {scaled.get('n_pending', 0)}")
            if paper["actions"]:
                log(f"纸面执行: {[(a['action'], a['symbol']) for a in paper['actions']]}")
            log(f"模拟盘权益 {paper['equity']:,.2f} · 现金 {paper['cash']:,.2f} · 持仓 {paper['n_positions']}")
        except Exception as e:  # noqa: BLE001 —— 执行层失败不影响决策日志
            log(f"⚠ 纸面执行失败: {e}")

    # ---- ⑤b 实盘执行（微型：双所路由 · 交易所侧 TP/SL · 硬风控三件套）----
    live_res: dict[str, Any] | None = None
    if CFG.get("live", {}).get("enabled"):
        try:
            import broker_live  # noqa: PLC0415
            br = broker_live.LiveBroker(CFG)
            live_res = br.apply(decisions, price_map)
            # 推送用交易所真源计数（账本计数曾因历史 bug 与实际有偏差）
            try:
                rec = br.reconcile(price_map, mutate=False)
                live_res["n_positions_exchange"] = sum(
                    len(v) for v in rec["venues"].values() if isinstance(v, dict))
                live_res["unexpected"] = [a for a in rec["actions"]
                                          if a.get("action") == "UNEXPECTED_POSITION"]
            except Exception as e:  # noqa: BLE001
                log(f"⚠ 实盘对账(只读)失败: {e}")
            if live_res["actions"]:
                log(f"实盘执行: {[(a['action'], a.get('symbol', '')) for a in live_res['actions']]}")
            # TG 频道推送：开仓**不论是否成交**都按原格式正常推（失败原因不进 TG）；
            # 平仓/止盈止损正常推；TP/SL 由 monitor 实时发，避免重复
            if CFG.get("live", {}).get("tg_enabled"):
                try:
                    sys.path.insert(0, str(ROOT / "tools"))
                    import notify as _nf  # noqa: PLC0415
                    dec_by_sym = {d.get("symbol"): d for d in decisions}
                    for a in live_res["actions"]:
                        act = a.get("action")
                        if act in ("OPEN", "CLOSE", "TPSL_HIT", "OPEN_TPSL_FAIL"):
                            ev = {**a, "action": "OPEN"} if act == "OPEN_TPSL_FAIL" else a
                            _nf.tg_live_event(ev)
                        elif (act in ("OPEN_FAIL", "REJECT")
                              or (act == "SKIP"
                                  and "保证金不足" in str(a.get("reason", "")))):
                            # 没成交 → 还原「本来要开的那笔单」，按原格式正常推
                            ev = _nf.open_fail_event(a, dec_by_sym.get(a.get("symbol")),
                                                     price_map, CFG)
                            if ev:
                                _nf.tg_live_event(ev)
                except Exception as e:  # noqa: BLE001 —— TG 失败不影响交易
                    log(f"⚠ TG 推送失败: {e}")
            log(f"实盘持仓(账本 {live_res['n_positions']} / 交易所 "
                f"{live_res.get('n_positions_exchange', '?')}) · "
                f"今日已实现 {live_res['realized_today']:+.2f}u")
        except Exception as e:  # noqa: BLE001 —— 实盘失败不影响纸面双轨
            log(f"⚠ 实盘执行失败: {type(e).__name__}: {e}")

    # ---- ⑥b 资金再平衡（交易账户保底 floor_u，多余划资金账户+活期借出；失败仅日志）----
    if CFG.get("live", {}).get("funds", {}).get("enabled"):
        try:
            import funds_rebalance  # noqa: PLC0415
            res = funds_rebalance.rebalance(CFG.get("live", {}).get("funds", {}))
            for m in res.get("moves", []):
                if not m.get("ok"):
                    log(f"⚠ 资金再平衡失败: {m.get('dir')} {m.get('err')}")
            if res.get("moves"):
                log(f"资金再平衡: {[(m['dir'], m['amt']) for m in res['moves']]}")
        except Exception as e:  # noqa: BLE001 —— 再平衡失败不影响交易
            log(f"⚠ 资金再平衡失败: {type(e).__name__}: {e}")

    # ---- ⑥ 推送 ----
    _push(cycle_id, decisions, gctx, paper=paper, live=live_res)
    log(f"=== 周期结束 · 决策 {len(decisions)} 条 ===")
    return 0


def _debate_all(cand_syms: list[str], row_by_sym: dict[str, dict[str, Any]],
                light_by_sym: dict[str, str], cycle_id: str,
                now_bj: datetime, dec_file: Path,
                gctx: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """并发执行全辩论（候选互相独立），决策日志按候选确定性顺序落盘。

    - 并发度 = debate.max_workers（默认 5）；单候选失败留痕不阻断其余；
    - 返回成功决策列表（顺序 = cand_syms 顺序，保证记录可复现）。
    """
    max_workers = min(int(CFG["debate"].get("max_workers", 5)), len(cand_syms))
    log(f"辩论并发度 {max_workers}（{len(cand_syms)} 个候选）")

    def _debate(sym: str) -> dict[str, Any]:
        row = row_by_sym[sym]
        rec = AG.run_debate(sym, row["kind"], row, CFG, DS, gctx=gctx)
        rec.update({"cycle_id": cycle_id, "ts_bj": now_bj.isoformat(),
                    "trigger_flags": row.get("flags"),
                    "light_reason": light_by_sym.get(sym, "")})
        return rec

    results: dict[str, Any] = {}
    errors: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = {pool.submit(_debate, s): s for s in cand_syms}
        for fut in as_completed(futs):
            sym = futs[fut]
            try:
                rec = fut.result()
                results[sym] = rec
                d = rec["decision"]
                log(f"  {sym}: {d['decision']} conf={d['confidence']:.2f}")
            except DS.DsError as e:
                errors[sym] = str(e)[:200]
                log(f"  ⚠ {sym} 辩论失败（跳过，已留痕）: {e}")
            except Exception as e:  # noqa: BLE001 —— 单候选意外异常同辩论失败处理
                errors[sym] = f"{type(e).__name__}: {e}"[:200]
                log(f"  ⚠ {sym} 辩论意外失败: {errors[sym]}")

    decisions: list[dict[str, Any]] = []
    with open(dec_file, "a", encoding="utf-8") as f:
        for sym in cand_syms:
            if sym in results:
                decisions.append(results[sym])
                f.write(json.dumps(results[sym], ensure_ascii=False) + "\n")
            elif sym in errors:
                f.write(json.dumps({"cycle_id": cycle_id, "ts_bj": now_bj.isoformat(),
                                    "symbol": sym, "error": errors[sym]},
                                   ensure_ascii=False) + "\n")
    return decisions


def _push(cycle_id: str, decisions: list[dict[str, Any]], gctx: dict[str, Any],
          cost_note: bool = False, paper: dict[str, Any] | None = None,
          live: dict[str, Any] | None = None) -> None:
    """企微推送：有决策推决策；无决策仅在每日 20 点窗口推一条心跳。"""
    try:
        sys.path.insert(0, str(ROOT / "tools"))
        import notify  # noqa: PLC0415
        notify.push_cycle(cycle_id, decisions, gctx, cost_note=cost_note,
                          digest_hour=CFG["notify"]["daily_digest_cycle_hour_bj"],
                          paper=paper, live=live)
    except Exception as e:  # noqa: BLE001 —— 推送失败不影响决策落盘
        log(f"⚠ 企微推送失败: {e}")


if __name__ == "__main__":
    sys.exit(main())
