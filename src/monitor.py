#!/usr/bin/env python3
"""monitor —— 纸面持仓的实时止盈止损监控（常驻，60s 轮询）。

设计：
- 每 60s 拉一次券商B fapi 全量价格（1 个请求），对**主账本（LLM TP/SL）**与
  **影子账本（fixed25）**逐仓检查 强平/止损/止盈 —— 触发即平仓（复用 executor 逻辑）
- 与 4h 周期（run_cycle）通过文件锁串行化写同一账本（flock，executor._locked）
- 触发时企微推送；无触发静默
- 无持仓时只睡眠不请求（零成本）

对照公平性：两个账本用**同一价格、同一频率**检查退出规则，A/B 差异全部来自退出规则本身。
"""

from __future__ import annotations

import json
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import executor as EX  # noqa: E402
import notify  # noqa: E402
import venues as VD  # noqa: E402

CFG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
INTERVAL_S = 60
LIVE_ENABLED = bool(CFG.get("live", {}).get("enabled"))
_notified: set[str] = set()  # 本进程内已推送过的（类别,标的）——防 60s 重复轰炸


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def _live_watch() -> None:
    """实盘对账（**只读**）：检测交易所侧 TP/SL 触发 / 意外仓位，推送。

    ★ 单一写者原则：live_state.json 只由 4h 周期进程写——monitor 的
    reconcile(mutate=False) 绝不写回（陈旧内存写回会抹掉周期刚开的仓，
    2026-10-31 意外仓位误报的根因）。账本修正由下一班周期的 reconcile 完成。
    """
    if not LIVE_ENABLED:
        return
    try:
        import broker_live as BL  # noqa: PLC0415
        br = BL.LiveBroker(CFG)
        if not br.state.get("positions"):
            return
        syms = set(br.state["positions"])
        prices = VD.fetch_prices(syms)
        rec = br.reconcile(prices, mutate=False)
        # 意外仓位分流：不在冻结宇宙 = 用户手动仓 → 静默（每进程只留一行日志，不推送）；
        # 宇宙内意外仓仍告警（账本漂移信号）；另支持 config 白名单手动豁免。
        ignore = set(CFG.get("live", {}).get("unexpected_ignore", []))
        for a in rec["actions"]:
            if (a.get("action") == "UNEXPECTED_POSITION"
                    and (a.get("manual") or a.get("symbol") in ignore)):
                k = f"MANUAL:{a.get('symbol')}"
                if k not in _notified:
                    _notified.add(k)
                    log(f"意外仓位(手动·静默): {a.get('symbol')} {a.get('side')} "
                        f"{a.get('contracts')}（不推送不入账）")
        rec["actions"] = [a for a in rec["actions"]
                          if not (a.get("action") == "UNEXPECTED_POSITION"
                                  and (a.get("manual")
                                       or a.get("symbol") in ignore))]
        fresh = [a for a in rec["actions"]
                 if a.get("action") in ("TPSL_HIT", "UNEXPECTED_POSITION")
                 and (f"{a['action']}:{a.get('symbol')}" not in _notified)]
        # TPSL_HIT 再加跨进程持久去重（含 entry）：monitor 实时与下一班周期对账
        # 天然各产生一次，24h 内同标的+同入场只推一次（也兜住重启后的重复检测）
        fresh = [a for a in fresh
                 if a.get("action") != "TPSL_HIT"
                 or notify.alert_seen_once(
                     f"TPSL_HIT:{a.get('symbol')}:{a.get('entry')}")]
        # 意外仓位再加跨进程持久去重：同一标的 24h 内只推一次
        #（monitor 实时 + 下一班周期汇总本来会各推一次，2026-11-10 用户要求去重）
        fresh = [a for a in fresh
                 if a.get("action") != "UNEXPECTED_POSITION"
                 or notify.alert_seen_once(f"UNEXPECTED_POSITION:{a.get('symbol')}")]
        if not fresh:
            return
        for a in fresh:
            _notified.add(f"{a['action']}:{a.get('symbol')}")
        lines = [f"## 💵 实盘状态变化 · {time.strftime('%H:%M')}"]
        for a in fresh:
            if a["action"] == "TPSL_HIT":
                approx = "≈" if a.get("approx") else ""
                side = {"long": "多", "short": "空"}.get(a.get("side"), "")
                lines.append(f"🎯 **{a['symbol']}**({side}) 交易所侧 TP/SL 已触发 "
                             f"pnl{approx}{a.get('pnl', 0):+.2f}u @ {a.get('exit')} "
                             f"（账本由下一班周期校正）")
            else:
                lines.append(f"⚠️ 意外仓位 {a['symbol']}: {a.get('side')} "
                             f"{a.get('contracts')}（不在账本中，请人工核查；"
                             f"同仓位不会重复提醒）")
        lines.append(f"账本持仓 {len(br.state['positions'])} · "
                     f"交易所持仓 {sum(len(v) for v in rec['venues'].values() if isinstance(v, dict))}")
        notify._send("\n".join(lines))
        # TG 频道：实盘 TP/SL 实时通知（OPEN/CLOSE 由 4h 周期发，此处不重复）
        if CFG.get("live", {}).get("tg_enabled"):
            for a in fresh:
                if a.get("action") == "TPSL_HIT":
                    notify.tg_live_event(a)
        log(f"实盘变化: {[(a['action'], a.get('symbol')) for a in fresh]}")
    except Exception as e:  # noqa: BLE001 —— 监控进程绝不能死
        log(f"⚠ 实盘对账异常: {type(e).__name__}: {e}")


def main() -> int:
    log(f"监控启动 · 间隔 {INTERVAL_S}s · 主账本(LLM TP/SL) + 影子账本(fixed25)"
        + (" + 分段B臂(scaled)" if CFG.get("scaled", {}).get("enabled") else "")
        + " · 双所价格路由"
        + (" · 实盘对账 ON" if LIVE_ENABLED else ""))
    while True:
        try:
            _live_watch()
            books = [EX.PaperExecutor(CFG),
                     EX.PaperExecutor(CFG, exit_mode="fixed25", book_id="fixed25")]
            if CFG.get("scaled", {}).get("enabled"):
                books.append(EX.PaperExecutor(CFG, book_id="scaled", entry_mode="scaled"))
            syms: set[str] = set()
            for b in books:
                syms |= set(b.state.get("positions") or {})
            if not syms:
                time.sleep(INTERVAL_S)
                continue
            prices = VD.fetch_prices(syms)  # 按 venue 取所内价格（券商A/券商B各 1 请求）
            for b in books:
                if not b.state.get("positions"):
                    continue
                with b._locked():
                    acts = b.check_exits(prices)
                hits = [a for a in acts
                        if a["action"] in ("TP_HIT", "SL_HIT", "LIQUIDATED")]
                if hits:
                    tag = {"": "主", "fixed25": "影子", "scaled": "分段B"}.get(
                        b.book_id, b.book_id or "?")
                    lines = [f"## ⚡ {tag}账本实时退出 · {time.strftime('%H:%M')}"]
                    for a in hits:
                        icon = {"TP_HIT": "🎯", "SL_HIT": "🛑", "LIQUIDATED": "💥"}[a["action"]]
                        side = {"long": "多", "short": "空"}.get(a.get("side"), "")
                        lines.append(f"{icon} **{a['symbol']}**({side}) {a['action']} "
                                     f"pnl {a.get('pnl', 0):+.2f}u @ {a.get('exit')}")
                    eq = b.state.get("equity")
                    if eq is not None:
                        lines.append(f"💰 {tag}账本权益 {eq:,.2f}")
                    notify._send("\n".join(lines))
                    log(f"触发退出: {[(a['action'], a['symbol']) for a in hits]}")
        except Exception as e:  # noqa: BLE001 —— 监控进程绝不能死
            log(f"⚠ 轮询异常: {type(e).__name__}: {e}")
        time.sleep(INTERVAL_S)


if __name__ == "__main__":
    sys.exit(main())
