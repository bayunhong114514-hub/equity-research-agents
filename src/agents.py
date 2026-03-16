#!/usr/bin/env python3
"""agents —— 候选标的的多智能体辩论（DeepSeek 编排）。

流程（v1，辩论 1 轮）：
  技术分析师 → 新闻分析师 → 因子分析师（私有融资融券/股息证据）
  → 多头研究员 → 空头研究员 → 交易员（reasoner 决策位）→ 风控经理
所有角色的产出都进 evidence pack，最终写入决策日志。

角色分工铁律：Flash 干活，reasoner 只出现在最终决策位（成本敏感设计）。
新闻源：Finnhub company-news，失败时回退 Google News RSS。
"""

from __future__ import annotations

import json
import re
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any

import ds_client as DS
import market_session

QUOTE_API = "https://api.broker-b.example"


# ---------------------------------------------------------------- 新闻证据 --
def _rss_titles(url: str, limit: int = 6) -> list[str]:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "llm-agents/1"})
        with urllib.request.urlopen(req, timeout=12) as r:
            root = ET.fromstring(r.read())
        out = []
        for item in root.iter("item"):
            t = (item.findtext("title") or "").strip()
            if t:
                out.append(t)
            if len(out) >= limit:
                break
        return out
    except Exception:
        return []


def _finnhub_news(ticker: str, key: str, days_back: int = 3) -> list[str]:
    import datetime
    end = datetime.date.today()
    start = end - datetime.timedelta(days=days_back)
    try:
        req = urllib.request.Request(
            f"https://finnhub.io/api/v1/company-news?symbol={ticker}"
            f"&from={start}&to={end}&token={key}",
            headers={"User-Agent": "llm-agents/1"})
        with urllib.request.urlopen(req, timeout=12) as r:
            items = json.loads(r.read().decode("utf-8"))
        return [(i.get("headline") or "")[:110] for i in items[:6] if i.get("headline")]
    except Exception:
        return []


def gather_news(symbol: str, kind: str, row: dict[str, Any], cfg: dict[str, Any]) -> list[str]:
    import os
    if kind == "stock":
        key = os.environ.get("FINNHUB_API_KEY", "").strip()
        titles = _finnhub_news(symbol, key)
        if not titles:  # Finnhub 失败兜底 Google News
            titles = _rss_titles(f"https://news.google.com/rss/search?q={symbol}+stock&hl=en-US&gl=US&ceid=US:en")
        return titles
    titles = _rss_titles(f"https://news.google.com/rss/search?q={symbol}+stock&hl=en-US&gl=US&ceid=US:en")
    if len(titles) < 3:
        titles += _rss_titles("https://finance.yahoo.com/rss", limit=4)
    return titles[:6]


# ---------------------------------------------------------------- 角色调用 --
def _ask(ds, purpose: str, model: str, system: str, user: str, max_tokens: int) -> str:
    content, _ = ds.chat(
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        purpose=purpose, model=model, max_tokens=max_tokens)
    return content.strip()


def run_debate(symbol: str, kind: str, row: dict[str, Any], cfg: dict[str, Any], ds,
               gctx: dict[str, Any] | None = None) -> dict[str, Any]:
    """对一个候选标的跑完整辩论，返回决策记录（含证据与用量）。"""
    llm = cfg["llm"]
    kline_txt = (f"最新收盘 {row.get('close')} · 4h涨跌 {row.get('chg_4h_pct'):+.1f}% · "
                 f"量z {row.get('vol_z')}") if row.get("close") else "K线数据缺失"
    fund_txt = (f"当前股息率 {row.get('funding_now') * 100:+.3f}%") if row.get("funding_now") is not None else "股息缺失"
    margin_txt = (f"融资融券(日频) {row.get('margin_last')}") if row.get("margin_last") is not None else "融资融券缺失"
    oi_txt = ""
    if row.get("oi_chg_4h_pct") is not None:
        oi_txt = (f"持仓量 {row.get('oi_usd', 0) / 1e6:.1f}百万 · "
                  f"4h变化 {row['oi_chg_4h_pct']:+.1f}%"
                  + (f" · 24h变化 {row['oi_chg_24h_pct']:+.1f}%"
                     if row.get("oi_chg_24h_pct") is not None else "")
                  + "（持仓量增=新仓进场，持仓量减=离场/回补）")
    stock_txt = ""
    if row.get("stock_anchor") is not None:
        stock_txt = (f"正股锚 {row['stock_anchor']}（1d {row.get('stock_chg_1d_pct', 0):+.1f}%，"
                     f"量比 {row.get('stock_vol_ratio', '—')}）"
                     + (f" · 个股隔夜缺口 {row['gap_pct']:+.1f}%"
                        f"（正股锚 vs 个股现价：闭市时段缺口=隔夜重定价，盘中缺口=跟踪误差）"
                        if row.get("gap_pct") is not None else ""))
        # ★ 陈旧数据打标（2026-11-23）：闭市时段正股锚是旧收盘价，防止当现价锚
        if kind == "stock":
            st_ms = market_session.us_market_state()
            if not st_ms["open"]:
                stock_txt += f"\n⚠ 上行正股锚为{st_ms['anchor_note']}——不是现价，勿直接当实时价格锚定"
    macro_txt = ""
    if gctx and gctx.get("macro"):
        m = gctx["macro"]
        parts = []
        for key, label in (("nasdaq", "纳指"), ("dxy", "美元指数"), ("vix", "VIX")):
            if key in m:
                parts.append(f"{label} {m[key]['close']:g}({m[key]['chg_1d_pct']:+.1f}%)")
        macro_txt = "宏观背景: " + " · ".join(parts)
        if gctx.get("macro_alert"):
            macro_txt += " ⚠宏观异常"
    flags = "; ".join(row.get("flags") or []) or "无量化旗标（由轻检查提名）"

    # ① 技术分析师
    tech = _ask(ds, f"{symbol}.tech", llm["model_agent"],
                "你是技术分析师。只根据给出的行情数据客观陈述事实与常见技术含义，3 条以内，不猜方向。",
                f"标的 {symbol}（{kind}）。\n行情: {kline_txt}\n{oi_txt}\n{stock_txt}\n量化旗标: {flags}",
                llm["agent_max_tokens"])
    # ② 新闻分析师（2026-11-01 起强制两面解读——治空头偏置：财经头条天然偏负面）
    headlines = gather_news(symbol, kind, row, cfg)
    news = _ask(ds, f"{symbol}.news", llm["model_agent"],
                "你是新闻分析师。逐条评估以下标题对该标的短期（数天）价格的可能影响。"
                "★ 必须分别给出：最强多头解读 1~2 条、最强空头解读 1~2 条——"
                "哪怕标题看起来一边倒，也要认真构造对侧解读；最后指出哪条最重要。",
                f"标的 {symbol}（{kind}）近期标题：\n" + ("\n".join("- " + t for t in headlines) if headlines else "（无新闻返回）"),
                llm["agent_max_tokens"])
    # ③ 因子分析师（私有数据）
    factor = _ask(ds, f"{symbol}.factor", llm["model_agent"],
                  "你是因子分析师，只解读给定的量化因子数据（融资融券比/股息/持仓量），"
                  "依据本策略已验证的规律（融资融券比例反转：极端低=人气冰点=历史做多方向；股息极端=拥挤；"
                  "持仓量与价格同向=趋势健康，背离=动能存疑），3 条以内。",
                  f"标的 {symbol}（{kind}）。\n{fund_txt}\n{margin_txt}\n{oi_txt}\n全局: 恐惧贪婪见系统提示",
                  llm["agent_max_tokens"])

    # ④⑤ 多空辩论（多头开题 → 空头攻击 → ★多头反驳（2026-11-01 起对称化：
    # 原结构里空头拿后手攻击位、多头无答辩，是 BUY 置信度系统性低于 SELL 的来源之一）
    evidence = f"[技术]\n{tech}\n\n[新闻]\n{news}\n\n[因子]\n{factor}"
    if macro_txt:
        evidence += f"\n\n[宏观]\n{macro_txt}"
    # ★ [市场时段]（2026-11-23）：股票个股的时段状态/锚价时效/溢价/收敛定价（层1）
    session_txt = market_session.session_block(kind, row)
    if session_txt:
        evidence += f"\n\n[市场时段]\n{session_txt}"
    bull = _ask(ds, f"{symbol}.bull", llm["model_agent"],
                "你是多头研究员。基于以下证据给出最强的看多理由，3 条以内，允许引用证据中的原文。",
                evidence, llm["agent_max_tokens"])
    bear = _ask(ds, f"{symbol}.bear", llm["model_agent"],
                "你是空头研究员。基于以下证据给出最强的看空理由，3 条以内，特别要戳破多头叙事的漏洞。",
                evidence + f"\n\n[多头观点]\n{bull}", llm["agent_max_tokens"])
    rebuttal = ""
    if cfg.get("debate", {}).get("symmetric_rebuttal", True):
        rebuttal = _ask(ds, f"{symbol}.rebuttal", llm["model_agent"],
                        "你是多头研究员。空头刚才攻击了你的叙事。做一次简短答辩："
                        "指出空头论证中最站不住脚的 1~2 点，并重申你认为依然成立的多头核心逻辑。3 条以内。",
                        evidence + f"\n\n[多头观点]\n{bull}\n\n[空头攻击]\n{bear}",
                        llm["agent_max_tokens"])
    rebuttal_txt = f"\n\n[多头反驳]\n{rebuttal}" if rebuttal else ""

    # ⑥ 交易员（reasoner 决策位）
    decision_raw, usage = ds.chat(
        [{"role": "system", "content":
            "你是交易员。综合技术/新闻/因子证据与多空辩论（含多头的答辩），输出严格 JSON："
            '{"decision":"BUY|SELL|HOLD","confidence":0到1,"size":"small|moderate|large",'
            '"take_profit_pct":正数,"stop_loss_pct":正数,"entry_range_pct":正数,'
            '"rationale":"50字内"}。'
            "take_profit_pct/stop_loss_pct 是相对入场价的百分比幅度（如 5.0 表示 5%），"
            "供执行层挂止盈/止损，必须给出；"
            "entry_range_pct 是分段入场区间的单边宽度百分比（0.2~3.0，可省略，缺省 1.0）："
            "BUY 从现价向下、SELL 从现价向上挂等差限价阶梯分批入场，"
            "越宽则平均入场价可能越优但部分成交风险越高，越窄越接近立即全仓。"
            "若你预期入场后价格立即顺向发展选窄（如 0.2~0.5），"
            "预期先回踩再走选宽（如 1.5~3.0）；依据你对回撤空间的判断决定。"
            "若证据含[市场时段]（美股个股）：休市时段正股锚为陈旧收盘价、开盘前不产生新信息；"
            "个股溢价分两类——正股已重定价而个股未跟上的传导缺口（收敛概率高，为主要依据）"
            "与市场资金流推动的溢价（噪音，开盘未必收敛）；"
            "股息年化绝对值>30%=该收敛方向已拥挤，顺向开仓需计入股息成本；"
            "距下次开盘越近，缺口越可能在开盘时点收敛，周末长持承担周一跳空风险。"
            "置信度不足必须 HOLD。"},
         {"role": "user", "content": evidence + f"\n\n[多头]\n{bull}\n\n[空头]\n{bear}{rebuttal_txt}"}],
        purpose=f"{symbol}.decision", model=llm["model_decision"], max_tokens=llm["decision_max_tokens"])
    decision = _parse_decision(decision_raw)

    # ⑦ 风控经理（Flash，文本性质）
    risk = _ask(ds, f"{symbol}.risk", llm["model_agent"],
                "你是风控经理。针对该决策指出最大风险点与需要监控的信号，2 条以内。"
                "注意：你写的止损只是文字建议，执行层不会采用。",
                f"决策: {json.dumps(decision, ensure_ascii=False)}\n证据: {evidence}",
                llm["agent_max_tokens"])

    return {
        "symbol": symbol, "kind": kind, "flags": row.get("flags") or [],
        "evidence": {"tech": tech, "news": news, "news_titles": headlines,
                     "factor": factor, "bull": bull, "bear": bear,
                     "rebuttal": rebuttal, "risk": risk},
        "decision": decision,
        "decision_usage": {"prompt_tokens": usage.get("prompt_tokens"),
                           "completion_tokens": usage.get("completion_tokens")},
    }


def _parse_decision(raw: str) -> dict[str, Any]:
    """从 reasoner 回复中抠 JSON（容忍 markdown 包裹）；TP/SL 强制数值化。"""
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        return {"decision": "HOLD", "confidence": 0.0, "size": "small",
                "take_profit_pct": None, "stop_loss_pct": None,
                "rationale": f"解析失败原文: {raw[:120]}"}
    try:
        d = json.loads(m.group(0))
        d["decision"] = str(d.get("decision", "HOLD")).upper()
        if d["decision"] not in ("BUY", "SELL", "HOLD"):
            d["decision"] = "HOLD"
        d["confidence"] = min(1.0, max(0.0, float(d.get("confidence") or 0)))
        d["take_profit_pct"] = _num_or_none(d.get("take_profit_pct"))
        d["stop_loss_pct"] = _num_or_none(d.get("stop_loss_pct"))
        # 入场区间单边宽度（%）：出界/缺失置 None（执行层走默认），原始值保留供日志
        d["entry_range_pct_raw"] = d.get("entry_range_pct")
        d["entry_range_pct"] = _num_or_none(d.get("entry_range_pct"))
        return d
    except Exception:
        return {"decision": "HOLD", "confidence": 0.0, "size": "small",
                "take_profit_pct": None, "stop_loss_pct": None,
                "rationale": f"解析异常原文: {raw[:120]}"}


def _num_or_none(v: Any) -> float | None:
    """容忍 '3.5%' / '3.5' / 3.5 / null 等输入。"""
    if v is None:
        return None
    try:
        x = float(str(v).replace("%", "").strip())
        return x if 0.1 <= x <= 100 else None
    except (ValueError, TypeError):
        return None
