#!/usr/bin/env python3
"""altdata —— 06 号策略的另类数据源（持仓量 + 宏观三件套）。

设计纪律（2026-10-31 与用户对齐）：
- 先进库、再进 prompt：所有数据先落 data/altdata.db（可回测、可审计），
  禁止 API 直通 LLM；
- 缺数据 ≠ 假数据：任何单源失败返回 None，绝不抛异常拖死周期；
- 只喂异常字段：正常值不进辩论证据，由 screener 的 flag 机制把关。

数据源（全部免 key、零新依赖）：
- 持仓量：券商B fapi /data/holdings（4h 桶，limit=7 → 现/4h前/24h前）
  ★ 注意：持仓量历史从部署时刻起按 4h 桶累积（fapi 该端点仅返回近 ~5 天），
    24h 变化在部署初期可能不可用（点数不足）。
- 宏观三件套：Yahoo chart API 直连（^IXIC 纳指 / DX-Y.NYB 美元指数 / ^VIX），
  日线收盘 + 1 日涨跌。HK 服务器直连可达（2026-10-31 实测）。

未落地的两个源（如实留档）：
- 爆仓/清算：券商B无公开 REST（仅 websocket 采集器，另立项目）；券商A 公开端点 404；
- 个股解锁：DefiLlama emissions 已付费墙化（402）。
"""

from __future__ import annotations

import json
import sqlite3
import time
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "altdata.db"
BJ = timezone(timedelta(hours=8))

YAHOO_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=10d&interval=1d"
MACRO_SYMBOLS = {"nasdaq": "^IXIC", "dxy": "DX-Y.NYB", "vix": "^VIX"}


def _get_json(url: str, timeout: int = 15) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "llm-altdata/1"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _con() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.execute("""CREATE TABLE IF NOT EXISTS oi_4h(
        symbol TEXT, ts_ms INTEGER, oi_coin REAL, oi_usd REAL,
        fetched_at TEXT, PRIMARY KEY(symbol, ts_ms))""")
    con.execute("""CREATE TABLE IF NOT EXISTS macro_daily(
        symbol TEXT, date TEXT, close REAL, fetched_at TEXT,
        PRIMARY KEY(symbol, date))""")
    con.execute("""CREATE TABLE IF NOT EXISTS stock_daily(
        symbol TEXT, date TEXT, close REAL, volume REAL,
        fetched_at TEXT, PRIMARY KEY(symbol, date))""")
    con.execute("""CREATE TABLE IF NOT EXISTS liq_pulse(
        ts_bj TEXT PRIMARY KEY, total_value REAL, long_value REAL,
        short_value REAL, dominant_side TEXT, total_count INTEGER)""")
    return con


def _now_bj() -> str:
    return datetime.now(BJ).isoformat()


def _write(sql: str, rows: list[tuple]) -> None:
    """批量写入并**显式关闭连接**（sqlite3 的 with 只管事务，不关连接——会泄漏句柄）。"""
    con = _con()
    try:
        con.executemany(sql, rows)
        con.commit()
    finally:
        con.close()


# ------------------------------------------------------------------ 持仓量 --
def fetch_oi(ticker_map: dict[str, str]) -> dict[str, dict[str, Any]]:
    """拉全部标的的 持仓量历史（4h 桶），入库并返回每标的摘要。

    ticker_map: {base: ticker}，如 {"BTC": "BTCCNY"}。
    返回 {base: {"oi_usd":…, "chg_4h_pct":…, "chg_24h_pct":…}}（缺失字段为 None）。
    """
    out: dict[str, dict[str, Any]] = {}
    rows_bulk: list[tuple] = []
    for base, bsym in ticker_map.items():
        try:
            hist = _get_json(f"https://api.broker-b.example/data/holdings"
                             f"?symbol={bsym}&period=4h&limit=7")
            if not hist:
                continue
            pts = [(int(p["timestamp"]), float(p["sumOpenInterest"]),
                    float(p["sumOpenInterestValue"])) for p in hist]
            ts_now, coin_now, usd_now = pts[-1]
            chg_4h = (usd_now / pts[-2][2] - 1.0) * 100.0 if len(pts) >= 2 and pts[-2][2] else None
            chg_24h = (usd_now / pts[0][2] - 1.0) * 100.0 if len(pts) >= 7 and pts[0][2] else None
            out[base] = {"oi_usd": usd_now,
                         "chg_4h_pct": round(chg_4h, 2) if chg_4h is not None else None,
                         "chg_24h_pct": round(chg_24h, 2) if chg_24h is not None else None}
            rows_bulk += [(base, ts, c, u, _now_bj()) for ts, c, u in pts]
        except Exception:  # noqa: BLE001 —— 单标的失败不拖死整批
            continue
        time.sleep(0.05)
    if rows_bulk:
        try:
            _write("INSERT OR REPLACE INTO oi_4h VALUES(?,?,?,?,?)", rows_bulk)
        except Exception:  # noqa: BLE001 —— 入库失败不影响本周期使用
            pass
    return out


# ------------------------------------------------------- 正股日线锚 --
def _yahoo_bars(sym: str) -> list[dict[str, Any]] | None:
    """Yahoo 日线 bars：[{date, close, volume}]（最后一根可能是盘中实时）。"""
    try:
        d = _get_json(YAHOO_CHART.format(sym=urllib.request.quote(sym, safe="")))
        res = (d.get("chart", {}).get("result") or [{}])[0]
        q0 = res.get("indicators", {}).get("quote", [{}])[0]
        ts = res.get("timestamp") or []
        closes = q0.get("close") or q0.get("closes") or []
        vols = q0.get("volume") or []
        bars = []
        for i, t in enumerate(ts):
            c = closes[i] if i < len(closes) else None
            v = vols[i] if i < len(vols) else None
            if c is None:
                continue
            bars.append({"date": datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d"),
                         "close": float(c), "volume": float(v) if v is not None else None})
        return bars or None
    except Exception:
        return None


def fetch_stock_daily(tickers: list[str]) -> dict[str, dict[str, Any]]:
    """正股日线锚：{ticker: {anchor_close, prev_close, chg_1d_pct, vol_ratio}}。

    - anchor_close = 最后一根 bar 收盘（美股开盘中=实时价；闭市=上一交易日收盘）——
      隔夜缺口语义自动切换：开盘中≈跟踪误差，闭市中=隔夜重定价；
    - vol_ratio = 最后一根成交量 / 前 5 根均量（量比）。
    """
    out: dict[str, dict[str, Any]] = {}
    bulk: list[tuple] = []
    for t in tickers:
        try:
            bars = _yahoo_bars(t)
            if not bars or len(bars) < 2:
                continue
            anchor, prev = bars[-1]["close"], bars[-2]["close"]
            chg_1d = (anchor / prev - 1.0) * 100.0 if prev else None
            vol_now = bars[-1]["volume"]
            v_hist = [b["volume"] for b in bars[-6:-1] if b["volume"]]
            vol_ratio = (vol_now / (sum(v_hist) / len(v_hist))) if vol_now and v_hist else None
            out[t] = {"anchor_close": anchor, "prev_close": prev,
                      "chg_1d_pct": round(chg_1d, 2) if chg_1d is not None else None,
                      "vol_ratio": round(vol_ratio, 2) if vol_ratio else None}
            bulk += [(t, b["date"], b["close"], b["volume"], _now_bj()) for b in bars]
        except Exception:  # noqa: BLE001 —— 单标的失败不拖死整批
            continue
        time.sleep(0.15)  # Yahoo 无官方限速，礼貌间隔
    if bulk:
        try:
            _write("INSERT OR REPLACE INTO stock_daily VALUES(?,?,?,?,?)", bulk)
        except Exception:  # noqa: BLE001
            pass
    return out


# --------------------------------------------------------------- 宏观 --
def _yahoo_last_two(sym: str) -> tuple[float, float] | None:
    """Yahoo chart API 最后两个有效日收盘。"""
    try:
        d = _get_json(YAHOO_CHART.format(sym=urllib.request.quote(sym, safe="")))
        q0 = (d.get("chart", {}).get("result") or [{}])[0] \
            .get("indicators", {}).get("quote", [{}])[0]
        closes = q0.get("close") or q0.get("closes") or []  # 实测键名为 close（单数）
        vals = [float(c) for c in closes if c is not None]
        if len(vals) < 2:
            return None
        return vals[-2], vals[-1]
    except Exception:
        return None


def fetch_macro() -> dict[str, dict[str, Any]] | None:
    """宏观三件套：纳指 / 美元指数 / VIX 的最新收盘与 1 日涨跌。"""
    out: dict[str, dict[str, Any]] = {}
    bulk: list[tuple] = []
    for key, sym in MACRO_SYMBOLS.items():
        pair = _yahoo_last_two(sym)
        if not pair:
            continue
        prev, last = pair
        out[key] = {"close": round(last, 2),
                    "chg_1d_pct": round((last / prev - 1.0) * 100.0, 2)}
        bulk.append((key, time.strftime("%Y-%m-%d"), last, _now_bj()))
    if not out:
        return None
    try:
        _write("INSERT OR REPLACE INTO macro_daily VALUES(?,?,?,?)", bulk)
    except Exception:  # noqa: BLE001
        pass
    return out


# --------------------------------------------------------------- 清算 --
LIQ_URL = os.environ.get("LIQ_COLLECTOR_URL", "")  # self-hosted liquidation collector endpoint


def fetch_liquidations() -> dict[str, Any] | None:
    """轮询自托管清算采集器的 REST 快照（滚动 4h 窗口）并入库。

    collector 常驻持有三所 ws（券商B/Bybit/券商A），本函数只做 REST 拉取 +
    落库（先进库再进 prompt）；采集器不在线返回 None（源失败 ≠ 假数据）。
    """
    try:
        d = _get_json(LIQ_URL, timeout=8)
    except Exception:
        return None
    s = d.get("summary") or {}
    if not s:
        return None
    rec = {"total_value": float(s.get("totalValue") or 0),
           "long_value": float(s.get("longValue") or 0),
           "short_value": float(s.get("shortValue") or 0),
           "dominant_side": s.get("dominantSide"),
           "total_count": int(s.get("totalCount") or 0),
           "symbols": {st.get("symbol"): {"value": float(st.get("longValue") or 0)
                                          + float(st.get("shortValue") or 0),
                                          "long_value": float(st.get("longValue") or 0),
                                          "short_value": float(st.get("shortValue") or 0)}
                       for st in d.get("symbolStats", [])}}
    try:
        _write("INSERT OR REPLACE INTO liq_pulse VALUES(?,?,?,?,?,?)",
               [(_now_bj(), rec["total_value"], rec["long_value"], rec["short_value"],
                 rec["dominant_side"], rec["total_count"])])
    except Exception:  # noqa: BLE001
        pass
    return rec


def liq_flags(liq: dict[str, Any] | None, universe_bases: set[str],
              cfg: dict[str, Any]) -> tuple[dict[str, str], dict[str, Any] | None]:
    """清算旗标：per-symbol（≥ symbol 阈值）+ 全局（≥ total 阈值）。

    返回 ({base: "清算$X.XM 多痛|空挤|"}, gctx_liq | None)。
    """
    if not liq:
        return {}, None
    ad = cfg.get("altdata", {})
    sym_flags: dict[str, str] = {}
    for base, st in (liq.get("symbols") or {}).items():
        if base not in universe_bases:
            continue
        v = st.get("value") or 0
        if v >= float(ad.get("liq_symbol_value_m", 2.0)) * 1e6:
            side = "多痛" if (st.get("long_value") or 0) >= (st.get("short_value") or 0) else "空挤"
            sym_flags[base] = f"清算${v / 1e6:.1f}M {side}"
    gctx = None
    total = liq.get("total_value") or 0
    if total >= float(ad.get("liq_global_value_m", 20.0)) * 1e6:
        gctx = {"total_value_m": round(total / 1e6, 1),
                "dominant_side": liq.get("dominant_side"),
                "total_count": liq.get("total_count")}
    return sym_flags, gctx


# ----------------------------------------------------------- 周期编排 --
def collect(manifest: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    """每周期调用一次：拉全部源、入库、返回给 screener 的合并摘要。

    返回 {"oi": {base: …}, "macro": {…} | None, "stocks": {ticker: …},
          "liq": {…} | None}；源失败则对应键为空/None。
    """
    items = manifest.get("stocks", [])
    bmap = {it["symbol"]: it["broker_b"] for it in items}
    ad = cfg.get("altdata", {})
    return {"oi": fetch_oi(bmap),
            "macro": fetch_macro(),
            "stocks": fetch_stock_daily([s["symbol"] for s in manifest.get("stocks", [])])
                if ad.get("enabled", True) else {},
            "liq": fetch_liquidations() if ad.get("enabled", True) else None}


def macro_alert(macro: dict[str, Any] | None, cfg: dict[str, Any]) -> dict[str, Any] | None:
    """宏观异常判定（全局旗标，进 gctx）。"""
    if not macro:
        return None
    ad = cfg.get("altdata", {})
    alerts = []
    nas = macro.get("nasdaq", {})
    vix = macro.get("vix", {})
    if nas and abs(nas.get("chg_1d_pct") or 0) >= float(ad.get("macro_nasdaq_move_abs_pct", 2.0)):
        alerts.append(f"纳指{nas['chg_1d_pct']:+.1f}%")
    if vix and (vix.get("close") or 0) >= float(ad.get("macro_vix_level", 25.0)):
        alerts.append(f"VIX {vix['close']:.0f}")
    return {"alerts": alerts} if alerts else None


if __name__ == "__main__":
    m = json.loads((ROOT / "universe_manifest.json").read_text(encoding="utf-8"))
    r = collect(m, {"altdata": {}})
    print("持仓量标的数:", len(r["oi"]))
    for k in list(r["oi"])[:3]:
        print(" ", k, r["oi"][k])
    print("macro:", r["macro"])
