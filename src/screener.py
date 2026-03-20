#!/usr/bin/env python3
"""screener —— 为冻结宇宙 50 标的构建异常快照表 + 量化预筛候选。

数据全部来自免 key / 自有渠道：
- 4h K 线（券商B fapi，两书通用）→ 涨跌幅 + 成交量 z-score
- 股息数据（券商B 行情接口）→ 当前股息率 + 近 4 期变化检测
- 融资融券日频（自有本地库）→ 最新余额 + 环比
- Finnhub 财报日历（股票侧，每次 1 个调用）→ 近 3 日财报旗标
- 恐惧贪婪指数（alternative.me，全局 1 个值）

任何单源失败 → 该字段标 None，绝不抛异常拖死整个周期（缺数据 ≠ 假数据）。
输出：rows（50 行快照）+ quant_candidates（量化筛命中的标的集）。
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
POOL_DB = Path(os.environ.get("DATA_DIR", "./data")) / "equity_pool_live.db"

QUOTE_API = "https://api.broker-b.example"
FNG = "https://api.alternative.me/fng/?limit=1"


def _get_json(url: str, timeout: int = 15) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "llm-agents/1"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def load_manifest(path: Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _kline_4h(ticker: str) -> dict[str, Any] | None:
    """最后一根**已闭合** 4h K 线的涨跌幅与量 z-score。"""
    try:
        kl = _get_json(f"{QUOTE_API}/fapi/v1/klines?symbol={ticker}&interval=4h&limit=25")
        closed = kl[:-1]  # 最后一根未闭合，丢弃
        if len(closed) < 10:
            return None
        closes = [float(x[4]) for x in closed]
        vols = [float(x[5]) for x in closed]
        chg = (closes[-1] / closes[-2] - 1.0) * 100.0
        v_prev = vols[-21:-1]
        mu = sum(v_prev) / len(v_prev)
        var = sum((v - mu) ** 2 for v in v_prev) / len(v_prev)
        z = (vols[-1] - mu) / (var ** 0.5) if var > 0 else 0.0
        return {"chg_4h_pct": round(chg, 2), "vol_z": round(z, 2), "close": closes[-1]}
    except Exception:
        return None


def _dividend(ticker: str) -> dict[str, Any] | None:
    """当前股息率 + 近 4 期变化检测。"""
    try:
        cur = _get_json(f"{QUOTE_API}/fapi/v1/premiumIndex?symbol={ticker}")
        rate = float(cur.get("lastDividendYield") or 0.0)
        hist = _get_json(f"{QUOTE_API}/fapi/v1/dividendYield?symbol={ticker}&limit=4")
        signs = [1 if float(h["dividendYield"]) > 0 else -1 for h in hist]
        flip = len(signs) >= 2 and len(set(signs)) > 1
        return {"funding_now": round(rate, 6), "funding_flip": flip}
    except Exception:
        return None


def _dividend_broker(base: str) -> float | None:
    """券商A 股票股票当前股息（公开接口，免 key）。

    休市期间指数冻结，股息率反映市场对「个股→冻结锚收敛」方向的定价，
    是股票个股休市决策的核心变量（2026-11-23 立项）。
    """
    try:
        r = _get_json(f"https://api.broker-a.example/api/v5/public/dividend-yield?instId={base}-CNY-STOCK")
        return float(r["data"][0]["dividendYield"])
    except Exception:
        return None


def _margin_daily(base: str, lookback: int = 4) -> dict[str, Any] | None:
    """自有库的日频 margin_balance（Gate 口径符号 BASE/CNY:CNY）。"""
    try:
        con = sqlite3.connect(f"file:{POOL_DB}?mode=ro", uri=True)
        rows = con.execute(
            "SELECT day_ms, margin_balance FROM margin_daily WHERE symbol = ? "
            "ORDER BY day_ms DESC LIMIT ?", (f"{base}/CNY:CNY", lookback)).fetchall()
        con.close()
        if not rows:
            return None
        vals = [r[1] for r in rows]
        chg = (vals[0] / vals[1] - 1.0) * 100.0 if len(vals) >= 2 and vals[1] else None
        return {"margin_last": round(vals[0], 4), "margin_chg_pct": round(chg, 2) if chg is not None else None,
                "day_ms": rows[0][0]}
    except Exception:
        return None


def _fear_greed() -> dict[str, Any] | None:
    try:
        d = _get_json(FNG)
        d0 = d["data"][0]
        return {"value": int(d0["value"]), "label": d0["value_classification"]}
    except Exception:
        return None


def _earnings_soon(finnhub_key: str, tickers: list[str], days: int = 3) -> dict[str, str]:
    """近 N 日内发布财报的股票（1 个日历调用覆盖全市场）。"""
    out: dict[str, str] = {}
    try:
        today = time.strftime("%Y-%m-%d", time.gmtime())
        end = time.strftime("%Y-%m-%d", time.gmtime(time.time() + days * 86400))
        cal = _get_json(f"https://finnhub.io/api/v1/calendar/earnings"
                        f"?from={today}&to={end}&token={finnhub_key}")
        want = set(tickers)
        for e in cal.get("earningsCalendar", []):
            s = e.get("symbol")
            if s in want:
                out[s] = e.get("date", "?")
    except Exception:
        pass
    return out


def build_snapshot(manifest: dict[str, Any], cfg: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str], dict[str, Any]]:
    """返回 (rows, quant_candidates, global_ctx)。"""
    sc = cfg["screener"]
    fh_key = os.environ.get("FINNHUB_API_KEY", "").strip()
    stock_tickers = [s["symbol"] for s in manifest["stocks"]]
    earnings = _earnings_soon(fh_key, stock_tickers, int(sc["earnings_within_days"])) if fh_key else {}
    fg = _fear_greed()

    # ---- 另类数据（持仓量 + 宏观；先进库再进 prompt，单源失败不影响周期）----
    alt: dict[str, Any] = {}
    if cfg.get("altdata", {}).get("enabled", True):
        try:
            import altdata  # noqa: PLC0415
            alt = altdata.collect(manifest, cfg)
        except Exception:  # noqa: BLE001
            alt = {}
    oi_sum: dict[str, dict[str, Any]] = alt.get("oi") or {}
    macro: dict[str, Any] | None = alt.get("macro")
    stock_sum: dict[str, dict[str, Any]] = alt.get("stocks") or {}
    liq: dict[str, Any] | None = alt.get("liq")
    ad = cfg.get("altdata", {})
    liq_sym_flags: dict[str, str] = {}
    liq_gctx: dict[str, Any] | None = None
    if liq:
        try:
            import altdata as _adm  # noqa: PLC0415
            liq_sym_flags, liq_gctx = _adm.liq_flags(
                liq, {it["symbol"] for it in manifest["stocks"]}, cfg)
        except Exception:  # noqa: BLE001
            pass

    rows: list[dict[str, Any]] = []
    quant_cands: list[str] = []
    for kind, items in (("stock", manifest["stocks"]),):
        for it in items:
            sym, perp = it["symbol"], it["broker_b"]
            row: dict[str, Any] = {"symbol": sym, "kind": kind, "name": it.get("name", ""), "flags": []}
            k = _kline_4h(perp)
            if k:
                row["close"] = k["close"]
                row["chg_4h_pct"] = k["chg_4h_pct"]
                row["vol_z"] = k["vol_z"]
                if abs(k["chg_4h_pct"]) >= float(sc["price_change_abs_pct"]):
                    row["flags"].append(f"4h涨跌{k['chg_4h_pct']:+.1f}%")
                if k["vol_z"] >= float(sc["vol_z_threshold"]):
                    row["flags"].append(f"量z{k['vol_z']:.1f}")
            else:
                if sym in earnings:
                    row["flags"].append(f"财报{earnings[sym]}")
                    row["earnings_date"] = earnings[sym]
                # ---- 正股日线锚（股票原生）----
                s = stock_sum.get(sym)
                if s:
                    row["stock_anchor"] = s["anchor_close"]
                    row["stock_chg_1d_pct"] = s["chg_1d_pct"]
                    row["stock_vol_ratio"] = s["vol_ratio"]
                    if s.get("chg_1d_pct") is not None and \
                            abs(s["chg_1d_pct"]) >= float(ad.get("stock_chg_abs_pct", 3.0)):
                        row["flags"].append(f"正股{s['chg_1d_pct']:+.1f}%")
                    if k and k.get("close"):
                        gap = (k["close"] / s["anchor_close"] - 1.0) * 100.0
                        row["gap_pct"] = round(gap, 2)
                        # 缺口旗标同过量比门：低量缺口≈薄簿噪声，带量缺口≈真实隔夜重定价
                        if abs(gap) >= float(ad.get("gap_abs_pct", 2.0)) \
                            and k.get("vol_z", 0.0) >= float(ad.get("stock_vol_gate_z", 1.0)):
                            row["flags"].append(f"隔夜缺口{gap:+.1f}%")
                # ---- 股息数据（券商A 公开接口）----
                sf = _dividend_broker(sym)
                if sf is not None:
                    row["stock_dividend"] = sf
                # ---- 量比门：大涨跌但量 z 不足（低量漂移）不触发候选 ----
                if k and abs(k["chg_4h_pct"]) >= float(sc["price_change_abs_pct"]) \
                        and k.get("vol_z", 0.0) < float(ad.get("stock_vol_gate_z", 1.0)):
                    row["flags"] = [f for f in row["flags"] if not f.startswith("4h涨跌")]
            # 持仓量数据（20 标的均有券商B行情）
            o = oi_sum.get(sym)
            if o:
                row["oi_usd"] = o["oi_usd"]
                if o.get("chg_4h_pct") is not None:
                    row["oi_chg_4h_pct"] = o["chg_4h_pct"]
                    if abs(o["chg_4h_pct"]) >= float(ad.get("oi_chg_4h_abs_pct", 8.0)):
                        row["flags"].append(f"持仓4h{o['chg_4h_pct']:+.1f}%")
                if o.get("chg_24h_pct") is not None:
                    row["oi_chg_24h_pct"] = o["chg_24h_pct"]
                    if abs(o["chg_24h_pct"]) >= float(ad.get("oi_chg_24h_abs_pct", 15.0)):
                        row["flags"].append(f"持仓24h{o['chg_24h_pct']:+.1f}%")
            if row["flags"]:
                quant_cands.append(sym)
            rows.append(row)
            time.sleep(0.08)  # 券商B 1200w/Min 限速下的小喘息

    gctx: dict[str, Any] = {}
    if fg:
        gctx["fear_greed"] = fg
        if fg["value"] <= 25 or fg["value"] >= 75:
            gctx["fear_greed_alert"] = True
    gctx["earnings_this_window"] = {s: d for s, d in earnings.items()}
    if macro:
        gctx["macro"] = macro
        try:
            import altdata as _ad  # noqa: PLC0415
            alert = _ad.macro_alert(macro, cfg)
            if alert:
                gctx["macro_alert"] = alert
        except Exception:  # noqa: BLE001
            pass
    if liq_gctx:
        gctx["liq"] = liq_gctx
    return rows, quant_cands, gctx


def digest_table(rows: list[dict[str, Any]], gctx: dict[str, Any]) -> str:
    """把 50 行快照压成给 LLM 轻检查看的紧凑文本表。"""
    lines = []
    if gctx.get("fear_greed"):
        lines.append(f"[全局] 恐惧贪婪指数 = {gctx['fear_greed']['value']} ({gctx['fear_greed']['label']})")
    m = gctx.get("macro")
    if m:
        parts = []
        for key, label in (("nasdaq", "纳指"), ("dxy", "DXY"), ("vix", "VIX")):
            if key in m:
                parts.append(f"{label} {m[key]['close']:g}({m[key]['chg_1d_pct']:+.1f}%)")
        if parts:
            lines.append("[宏观] " + " · ".join(parts))
    if gctx.get("earnings_this_window"):
        lines.append(f"[全局] 近3日财报: " + ", ".join(f"{s}({d})" for s, d in gctx["earnings_this_window"].items()))
    if gctx.get("liq"):
        lq = gctx["liq"]
        lines.append(f"[全局] 4h清算 ${lq['total_value_m']}M · {lq['dominant_side']} · {lq['total_count']} 笔")
    for r in rows:
        parts = [f"{r['symbol']}({r['kind']})"]
        if r.get("chg_4h_pct") is not None:
            parts.append(f"4h{r['chg_4h_pct']:+.1f}%")
        if r.get("vol_z") is not None:
            parts.append(f"量z{r['vol_z']:.1f}")
        # 只喂异常字段：股票行的正股锚/缺口仅在触发旗标时出现
        if r.get("stock_chg_1d_pct") is not None and any(f.startswith("正股") for f in r.get("flags") or []):
            parts.append(f"正股1d{r['stock_chg_1d_pct']:+.1f}%")
        if r.get("gap_pct") is not None and any(f.startswith("隔夜缺口") for f in r.get("flags") or []):
            parts.append(f"缺口{r['gap_pct']:+.1f}%")
        if r.get("funding_now") is not None:
            parts.append(f"息{r['funding_now'] * 100:+.3f}%")
        if r.get("margin_last") is not None:
            parts.append(f"两融{r['margin_last']}")
        # 只喂异常字段：持仓量仅在触发旗标时出现（prompt 预算纪律）
        if r.get("oi_chg_4h_pct") is not None and any(f.startswith("持仓") for f in r.get("flags") or []):
            parts.append(f"持仓4h{r['oi_chg_4h_pct']:+.1f}%")
        if r.get("flags"):
            parts.append("旗标:" + ";".join(r["flags"]))
        lines.append(" | ".join(parts))
    return "\n".join(lines)
