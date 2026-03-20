#!/usr/bin/env python3
"""notify —— 策略 06 的企微推送（读环境变量 WECOM_WEBHOOK_URL）。

push_cycle：有决策推决策摘要；无决策仅在每日指定小时推心跳（防打扰）。
推送失败抛异常由 run_cycle 捕获留痕，绝不影响决策落盘。
"""

from __future__ import annotations

import json
import os
import time
import urllib.request
from typing import Any


def _webhook() -> str:
    env = os.environ.get("WECOM_WEBHOOK_URL", "").strip()
    if not env:
        raise RuntimeError("WECOM_WEBHOOK_URL 未配置")
    return env


def _send(content: str) -> None:
    url = _webhook()
    payload = json.dumps({"msgtype": "markdown",
                          "markdown": {"content": content[:4000]}}).encode("utf-8")
    req = urllib.request.Request(url, data=payload,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        r.read()


def push_cycle(cycle_id: str, decisions: list[dict[str, Any]], gctx: dict[str, Any],
               cost_note: bool = False, digest_hour: int = 20,
               paper: dict[str, Any] | None = None,
               live: dict[str, Any] | None = None) -> None:
    hour = int(time.strftime("%H"))
    if not decisions and not cost_note and hour != digest_hour:
        return  # 静默
    fg = gctx.get("fear_greed")
    lines = [f"## 🤖 LLM 多智能体 · {cycle_id[4:6]}/{cycle_id[6:8]} {cycle_id[9:11]}:{cycle_id[11:13]}"]
    if fg:
        lines.append(f"> 恐惧贪婪 {fg['value']} ({fg['label']})")
    if decisions:
        lines.append("")
        for d in decisions:
            dec = d.get("decision", {})
            conf = float(dec.get("confidence") or 0)
            icon = {"BUY": "🟢", "SELL": "🔴", "HOLD": "⚪"}.get(dec.get("decision"), "⚪")
            lines.append(f"**{icon} {d['symbol']}** ({d['kind']}) {dec.get('decision')} "
                         f"conf={conf:.2f} size={dec.get('size', '-')}")
            if dec.get("rationale"):
                lines.append(f"> {dec['rationale'][:80]}")
            if dec.get("entry_range_pct") is not None:
                lines.append(f"> 分段区间 ±{dec['entry_range_pct']:.1f}%（B臂限价阶梯）")
            if d.get("light_reason"):
                lines.append(f"> 提名: {d['light_reason'][:60]}")
    else:
        lines.append("本轮无候选（量化筛与轻检查均未点名）")
    if paper:
        lines.append("")
        for a in paper.get("actions") or []:
            if a["action"] == "OPEN":
                tp, sl = a.get("tp_pct"), a.get("sl_pct")
                tpsl = (f"TP+{tp:.1f}%({a.get('tp_source', '')}) "
                        f"SL-{sl:.1f}%({a.get('sl_source', '')})"
                        if tp is not None else f"SL-{sl:.1f}%({a.get('sl_source', '')}) 无止盈")
                lines.append(f"📌 开仓 {a['symbol']} 保证金 {a.get('margin', 0):.0f}u×"
                             f"{a.get('leverage', 1)}x @ {a.get('entry')} · {tpsl}")
            elif a["action"] == "CLOSE":
                lines.append(f"✅ 平仓 {a['symbol']} pnl {a.get('pnl', 0):+.2f}u")
            elif a["action"] == "TP_HIT":
                lines.append(f"🎯 止盈 {a['symbol']} pnl {a.get('pnl', 0):+.2f}u")
            elif a["action"] == "SL_HIT":
                lines.append(f"🛑 止损 {a['symbol']} pnl {a.get('pnl', 0):+.2f}u")
            elif a["action"] == "LIQUIDATED":
                lines.append(f"💥 强平 {a['symbol']} pnl {a.get('pnl', 0):+.2f}u")
            elif a["action"] == "REJECT":
                lines.append(f"⛔ 拒绝 {a['symbol']}: {a.get('reason', '')}")
        lines.append(f"💰 模拟盘权益 {paper.get('equity', 0):,.2f} · "
                     f"现金 {paper.get('cash', 0):,.2f} · 持仓 {paper.get('n_positions', 0)}"
                     f"（{paper.get('margin_per_trade', 0):.0f}u×{paper.get('leverage', 1)}x/笔）")
    # B 臂（分段入场，同决策对照）
    sc_actions = paper.get("scaled_actions") if paper else None
    if paper and (sc_actions or paper.get("scaled_equity") is not None):
        lines.append("")
        lines.append("**🧪 ——— 分段B臂（同决策·限价阶梯）———**")
        for a in sc_actions or []:
            act = a.get("action", "")
            sym = a.get("symbol", "")
            if act == "OPEN_SCALED":
                lines.append(f"🧪📌 {sym} {a.get('side', '')} 分 {a.get('n_segments')} 段"
                             f"（区间±{a.get('range_pct', 0):.1f}%·{a.get('range_source', '')}）"
                             f" {a.get('px_band', '')} · TP {a.get('tp_price')} / SL {a.get('sl_price')}")
            elif act == "SEG_FILL":
                lines.append(f"🧪📈 {sym} 第{a.get('seg_i')}段成交 @ {a.get('px')}"
                             f"（延迟 {a.get('fill_delay_min', 0):.0f}min · "
                             f"有利偏移 {a.get('favorable_pct', 0):+.2f}%）")
            elif act in ("CLOSE", "TP_HIT", "SL_HIT", "LIQUIDATED"):
                icon = {"CLOSE": "✅", "TP_HIT": "🎯", "SL_HIT": "🛑", "LIQUIDATED": "💥"}[act]
                legs = a.get("n_legs")
                extra = f"（{legs}腿）" if legs else ""
                lines.append(f"🧪{icon} {sym} {act} pnl {a.get('pnl', 0):+.2f}u{extra}")
            elif act == "REJECT":
                lines.append(f"🧪⛔ 拒绝 {sym}: {a.get('reason', '')}")
        lines.append(f"🧪💰 B臂权益 {paper.get('scaled_equity', 0):,.2f} · "
                     f"持仓 {paper.get('scaled_n', 0)} · 待成交段 {paper.get('scaled_pending', 0)}")
    if live and (live.get("actions") or live.get("n_positions")):
        lines.append("")
        lines.append("**💵 ——— 实盘（微型）———**")
        for a in live.get("actions") or []:
            act = a.get("action", "")
            sym = a.get("symbol", "")
            # 错误/异常类事件：同一 action+symbol 24h 内只推一次（跨进程去重）
            if act in _ALERT_ONCE_TYPES and not alert_seen_once(f"{act}:{sym}"):
                continue
            # TP/SL 触发：monitor 实时与周期对账都会产生，同标的+同入场 24h 只推一次
            if act == "TPSL_HIT" and not alert_seen_once(f"TPSL_HIT:{sym}:{a.get('entry')}"):
                continue
            if act == "OPEN":
                lines.append(f"💵📌 实盘开仓 **{sym}** {a.get('side', '')} "
                             f"{a.get('notional', 0):.1f}u（保证金 {a.get('margin', 0):.1f}u）"
                             f"@ {a.get('entry')} · TP {a.get('tp_price')} / SL {a.get('sl_price')}"
                             f"（{a.get('venue')}·{a.get('tp_source')}/{a.get('sl_source')}）")
            elif act == "CLOSE":
                lines.append(f"💵✅ 实盘平仓 **{sym}** pnl {a.get('pnl', 0):+.2f}u（{a.get('reason')}）")
            elif act == "TPSL_HIT":
                approx = "≈" if a.get("approx") else ""
                lines.append(f"💵🎯 实盘 TP/SL 触发 **{sym}**({a.get('side')}) "
                             f"pnl{approx}{a.get('pnl', 0):+.2f}u")
            elif act == "REJECT":
                lines.append(f"💵⛔ 实盘拒绝 {sym}: {a.get('reason', '')}")
            elif act == "SKIP":
                lines.append(f"💵⏭ 实盘跳过 {sym}: {a.get('reason', '')}")
            elif act in ("OPEN_FAIL", "CLOSE_FAIL", "OPEN_TPSL_FAIL", "RECONCILE_FAIL"):
                lines.append(f"💵❗ 实盘异常 {act} {sym}: {a.get('error', '')[:80]}")
            elif act == "UNEXPECTED_POSITION":
                if a.get("manual"):
                    continue  # 手动仓（不在冻结宇宙）静默
                lines.append(f"💵⚠️ 意外仓位 {sym}: {a.get('side')} {a.get('contracts')}（请人工核查）")
    if live:
        n_unexp = len(live.get("unexpected") or [])
        unexp_txt = f" · ⚠️意外 {n_unexp}" if n_unexp else ""
        lines.append(f"💵 实盘持仓（交易所真源）{live.get('n_positions_exchange', live.get('n_positions', 0))}"
                     f"{unexp_txt} · "
                     f"占用保证金 {live.get('margin_committed', 0):,.1f}u · "
                     f"今日已实现 {live.get('realized_today', 0):+.2f}u")
    today_cost = _today_cost()
    if today_cost is not None:
        lines.append(f"\n今日 LLM 成本: {today_cost:.2f} 元(估)")
    _send("\n".join(lines))


def _today_cost() -> float | None:
    """按 state/llm_cost.jsonl 估算今日人民币成本（DS 峰谷均价近似）。"""
    try:
        p = _cost_path()
        if not p.exists():
            return 0.0
        today = time.strftime("%Y-%m-%d")
        tin = tout = 0
        for line in open(p, encoding="utf-8"):
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not str(r.get("ts", "")).startswith(today):
                continue
            tin += int(r.get("prompt_tokens") or 0)
            tout += int(r.get("completion_tokens") or 0)
        # 近似：输入 0.8元/M + 输出 4.5元/M（空闲档均价量级）
        return tin / 1e6 * 0.8 + tout / 1e6 * 4.5
    except Exception:
        return None


# ------------------------------------------------------------------ Telegram --
def _seen_path():
    from pathlib import Path
    return Path(__file__).resolve().parent.parent / "state" / "alert_seen.json"


def alert_seen_once(key: str, ttl_h: float = 24.0) -> bool:
    """同一错误/异常 key 在 ttl 小时内只推一次（跨进程持久化到 state/alert_seen.json）。

    背景（2026-11-10）：ANTHROPIC 意外仓位被 monitor 与 4h 周期各推一次，
    且错误类事件会随周期反复出现 ⇒ 同 key 24h 去重。返回 True = 允许推送。
    """
    import time as _t
    p = _seen_path()
    now = _t.time()
    try:
        seen = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        seen = {}
    seen = {k: v for k, v in seen.items() if now - v < ttl_h * 3600}  # 清过期
    if key in seen:
        try:
            p.write_text(json.dumps(seen), encoding="utf-8")
        except OSError:
            pass
        return False
    seen[key] = now
    try:
        p.write_text(json.dumps(seen), encoding="utf-8")
    except OSError:
        pass
    return True


_ALERT_ONCE_TYPES = ("SKIP", "REJECT", "OPEN_FAIL", "CLOSE_FAIL",
                     "OPEN_TPSL_FAIL", "RECONCILE_FAIL", "UNEXPECTED_POSITION")


def _tg_conf() -> tuple[str, str]:
    """TG 凭据从环境变量读取。"""
    token = os.environ.get("TG_BOT_TOKEN", "").strip()
    chat = os.environ.get("TG_CHAT_ID", "").strip()
    if not token or not chat:
        raise RuntimeError("telegram.env 缺 TG_BOT_TOKEN 或 TG_CHAT_ID")
    return token, chat


def tg_send(html: str) -> bool:
    """TG 推送（仅实盘账户 OPEN/CLOSE/TP/SL 事件）。失败只留痕，绝不阻塞主流程。"""
    try:
        token, chat = _tg_conf()
        payload = json.dumps({"chat_id": chat, "text": html[:4000],
                              "parse_mode": "HTML"}).encode("utf-8")
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage", data=payload,
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read()
        return True
    except Exception as e:  # noqa: BLE001 —— 推送失败不影响交易主流程
        print(f"[tg_send] 失败: {type(e).__name__}: {e}", flush=True)
        return False


# TG 推送范围（2026-11-10 定稿）：开仓**不论是否成交**都按原格式正常推送；
# 成交与否不影响推送内容，失败原因不写进 TG（只留企微与日志）。
TG_PUSH_ACTS = ("OPEN", "CLOSE")


def open_fail_event(a: dict[str, Any], d: dict[str, Any] | None,
                    price_map: dict[str, float] | None,
                    cfg: dict[str, Any]) -> dict[str, Any] | None:
    """把开仓失败/跳过/拒绝事件还原为「本来要开的那笔单」，供 TG 按原格式推送。

    side/价格取自当班决策（OPEN_TPSL_FAIL 优先用实际成交价），名义额取 live 配置，
    TP/SL 按决策百分比换算成价位。消息格式与正常 OPEN 完全一致（无失败原因）。
    无法还原（缺决策/价格）返回 None。
    """
    import venues  # noqa: PLC0415 —— 调用方已把上级目录放进 sys.path
    sym = a.get("symbol", "")
    dec = (d or {}).get("decision") or {}
    side = {"BUY": "long", "SELL": "short"}.get(str(dec.get("decision", "")).upper())
    price = float(a.get("entry") or 0) or (price_map or {}).get(sym)
    if not side or not price:
        return None
    live = cfg.get("live", {})
    lev = int(live.get("leverage", 10))
    notional = float(a.get("notional") or live.get("target_notional_u", 20.0))
    margin = float(a.get("margin") or notional / lev)
    tp = dec.get("take_profit_pct")
    tp = float(live.get("default_tp_pct", 6.0)) if tp is None else float(str(tp).replace("%", ""))
    sl = dec.get("stop_loss_pct")
    sl = float(live.get("default_sl_pct", 3.0)) if sl is None else float(str(sl).replace("%", ""))
    if side == "long":
        tp_price, sl_price = price * (1 + tp / 100.0), price * (1 - sl / 100.0)
    else:
        tp_price, sl_price = price * (1 - tp / 100.0), price * (1 + sl / 100.0)
    try:
        venue = venues.venue_of(sym)
    except Exception:
        venue = "broker_b"
    return {"action": "OPEN_FAIL", "symbol": sym, "side": side, "venue": venue,
            "entry": price, "notional": notional, "margin": round(margin, 4),
            "tp_price": round(tp_price, 8), "sl_price": round(sl_price, 8)}


def tg_live_event(a: dict[str, Any]) -> bool:
    """实盘账户单事件 → TG。

    开仓**不论是否成交**都按原格式正常推送（成交与否不影响推送内容，
    失败原因不进 TG，只留企微与日志）；意外仓位不进 TG。
    开仓失败同标的 24h 去重，防止重复失败刷屏。
    """
    act = a.get("action")
    sym = a.get("symbol", "")
    now = time.strftime("%m-%d %H:%M")
    side = {"long": "做多", "short": "做空"}.get(a.get("side", ""), str(a.get("side", "")))
    if act == "UNEXPECTED_POSITION":
        print(f"[tg_send] 跳过: {act} {sym}", flush=True)
        return False
    if act == "OPEN_FAIL":
        if not alert_seen_once(f"TG:OPEN_FAIL:{sym}"):
            print(f"[tg_send] 24h 去重，跳过: {sym}", flush=True)
            return False
        # 落到与正常 OPEN 完全相同的格式化分支（无失败原因，原格式）
        a = {**a, "action": "OPEN"}
        act = "OPEN"
    if act == "OPEN":
        lev = int(round(float(a.get("notional", 0)) / max(float(a.get("margin") or 1), 1e-9)))
        tp = a.get("tp_price")
        sl = a.get("sl_price")
        msg = (f"📌 开仓 <b>{sym}</b> {side} · "
               f"{a.get('margin', 0):g}u×{lev}x={a.get('notional', 0):.1f}u @ {a.get('entry')}\n"
               f"TP {tp if tp is not None else '—'} / SL {sl if sl is not None else '—'} · "
               f"{a.get('venue', '')} · {now}(北京)")
    elif act == "CLOSE":
        approx = "≈" if a.get("approx") else ""
        msg = (f"✅ 平仓 <b>{sym}</b> {side} · pnl{approx} {a.get('pnl', 0):+.2f}u "
               f"@ {a.get('exit')} · {now}(北京)")
    if act == "TPSL_HIT":
        approx = "≈" if a.get("approx") else ""
        trig = a.get("trigger")
        if trig == "tp":
            icon = "🎯 止盈"
        elif trig == "sl":
            icon = "🛑 止损"
        else:
            icon = "🛑 止损" if float(a.get("pnl", 0)) < 0 else "🎯 止盈"
        # 同一笔触发（同标的+同入场价）24h 只推一次：monitor 实时与周期对账天然分流，
        # monitor 重启后也不会重复推
        if not alert_seen_once(f"TG:TPSL_HIT:{sym}:{a.get('entry')}"):
            print(f"[tg_send] TPSL 24h 去重，跳过: {sym}", flush=True)
            return False
        msg = (f"{icon} <b>{sym}</b> {side} · pnl{approx} {a.get('pnl', 0):+.2f}u "
               f"@ {a.get('exit')} · {now}(北京)")
        return tg_send(msg)
    return tg_send(msg)


def _cost_path():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    return root / "state" / "llm_cost.jsonl"


if __name__ == "__main__":
    push_cycle(time.strftime("%Y%m%d_%H%M"), [], {}, cost_note=True, digest_hour=99)
