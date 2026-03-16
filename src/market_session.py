#!/usr/bin/env python3
"""market_session —— 美股交易时段状态与股票个股的「休市溢价」上下文。

背景（2026-11-23 立项）：券商A/券商B股票股票在美股休市期间指数冻结于最后收盘价，
个股价格 = 冻结收盘价 + 市场资金流溢价。休市时段正股锚不再产生新信息，
而个股与锚的偏离（缺口）与股票股票股息率（市场对收敛的定价）才是决策依据。
本模块把「时段状态 / 锚价时效 / 溢价 / 收敛定价」结构化喂给辩论流程，
治两类病：①LLM 把陈旧收盘价当现价锚；②把市场资金流溢价误读成必然收敛。

纯函数设计：us_market_state 接受注入的 now，便于单测；外部数据失败 → 字段缺失，
绝不抛异常拖死周期（缺数据 ≠ 假数据）。
美股常规时段：周一至周五 09:30–16:00 ET（zoneinfo 自动处理冬夏令时）；
联邦假日不单独建模（假日按「休市待开盘」的保守语义处理，与周末同构，无害）。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

try:
    from zoneinfo import ZoneInfo
    _ET = ZoneInfo("America/New_York")
except Exception:  # noqa: BLE001 —— 无 tzdata 时退化为固定冬令时（误差仅夏令时段）
    _ET = timezone(timedelta(hours=-5))

WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def us_market_state(now: datetime | None = None) -> dict[str, Any]:
    """美股开/闭市状态与锚价时效。

    返回: open / et_now / et_weekday_txt / hours_to_open / next_open_txt /
          anchor_age_h(锚价时效小时; 开盘中≈0) / anchor_note
    """
    now = now or datetime.now(timezone.utc)
    et = now.astimezone(_ET)
    mins = et.hour * 60 + et.minute
    open_now = et.weekday() < 5 and (9 * 60 + 30 <= mins < 16 * 60)

    out: dict[str, Any] = {
        "open": open_now,
        "et_now": et,
        "et_weekday_txt": WEEKDAY_CN[et.weekday()],
        "et_txt": et.strftime("%H:%M"),
    }

    if open_now:
        out["anchor_age_h"] = 0.0
        out["anchor_note"] = "盘中，正股锚≈实时价"
        return out

    # ---- 闭市：下一次开盘（跳过周末；假日按保守语义顺延）----
    d = et.replace(hour=9, minute=30, second=0, microsecond=0)
    while d <= et or d.weekday() >= 5:
        d += timedelta(days=1)
        d = d.replace(hour=9, minute=30)
    out["hours_to_open"] = (d - et).total_seconds() / 3600.0
    out["next_open_txt"] = f"{WEEKDAY_CN[d.weekday()]} {d.strftime('%H:%M')} ET"

    # ---- 闭市：上一次收盘（最近一个已走完的交易日 16:00 ET）----
    c = et.replace(hour=16, minute=0, second=0, microsecond=0)
    if c > et:  # 今天还没走到 16:00 → 收盘在昨天或更早
        c -= timedelta(days=1)
    while c.weekday() >= 5:
        c -= timedelta(days=1)
    age_h = (et - c).total_seconds() / 3600.0
    out["anchor_age_h"] = age_h
    out["anchor_note"] = f"约 {age_h:.0f} 小时前（{WEEKDAY_CN[c.weekday()]}收盘）的收盘价，非实时"
    return out


def session_block(kind: str, row: dict[str, Any],
                  now: datetime | None = None) -> str:
    """股票个股的 [市场时段] 证据块；非股票返回空串。

    需要 row 提供可选字段: gap_pct（个股现价相对正股锚 %）、stock_dividend（券商A 个股股息率）
    """
    if kind != "stock":
        return ""
    st = us_market_state(now)
    lines: list[str] = []
    if st["open"]:
        lines.append(f"美股状态: 交易中（美东{st['et_weekday_txt']} {st['et_txt']}）——正股锚≈实时价，"
                     "个股与锚的偏离=跟踪误差")
    else:
        lines.append(f"美股状态: 休市（美东{st['et_weekday_txt']} {st['et_txt']}）"
                     f"· 距下次开盘约 {st['hours_to_open']:.0f} 小时（{st['next_open_txt']}）")
        lines.append(f"正股锚价时效: {st['anchor_note']}——休市期间正股不再产生新价格信息")
    gap = row.get("gap_pct")
    if gap is not None:
        lines.append(f"个股溢价: {gap:+.1f}%（个股现价相对正股锚）")
    fr = row.get("stock_dividend")
    if fr is not None:
        ann = fr * 3 * 365 * 100
        lines.append(f"收敛定价: 股票股票股息 {fr * 100:+.3f}%/8h（年化 {ann:+.0f}%）——"
                     "正=个股溢价/多头拥挤，收敛方向偏下；负=折价/空头拥挤，收敛方向偏上；"
                     "绝对值越大收敛压力越强")
    return "\n".join(lines)
