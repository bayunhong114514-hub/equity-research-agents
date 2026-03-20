#!/usr/bin/env python3
"""venues —— 双所路由与约束（券商A 47 + 券商B独占 3）。

职责：
- 路由表加载（venue_constraints.json：券商A 有券源 → broker_a；否则 → broker_b）
- 按场所取实时价（券商A tickers 1 请求 + 券商B fapi tickers 1 请求，按 venue 分发）
- 下单约束适配：
  - 券商A（张）：qty 换算为张后须为 lotSz 整数倍且 ≥ minSz；名义 = 张数 × ctVal × 价
  - 券商B：qty ≥ minQty 且为 stepSize 整数倍；名义 ≥ minNotional
- 名义额自适应：config 名义 < 该标的最低名义时自动抬升（BTC 类），保证金随之动态化

指标计算（screener）仍用券商B fapi K 线（跨所价差极小，保持指标连续性）；
仅执行价（入场/mark/退出）按 venue 取对应所的价格。
"""

from __future__ import annotations

import json
import math
import urllib.request
from functools import lru_cache
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
CONSTRAINTS_FILE = ROOT / "venue_constraints.json"

BROKER_B_TICKERS = "https://api.broker-b.example/fapi/v1/ticker/price"
BROKER_A_TICKERS = "https://api.broker-a.example/api/v5/market/tickers?instType=STOCK"


@lru_cache(maxsize=1)
def constraints() -> dict[str, Any]:
    return json.loads(CONSTRAINTS_FILE.read_text(encoding="utf-8"))


def venue_of(sym: str) -> str:
    base = sym.split("/")[0]
    return constraints()["symbols"][base]["venue"]


def _get_json(url: str, timeout: int = 10) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "llm-venues/1"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_prices(symbols: set[str] | list[str]) -> dict[str, float]:
    """按 venue 取实时价：券商A 标的走 券商A tickers，券商B标的走 fapi。"""
    symbols = set(symbols)
    by_venue: dict[str, list[str]] = {"broker_a": [], "broker_b": []}
    for s in symbols:
        try:
            by_venue[venue_of(s)].append(s)
        except KeyError:
            continue
    out: dict[str, float] = {}
    if by_venue["broker_b"]:
        data = _get_json(BROKER_B_TICKERS)
        fut = {}
        for x in data:
            try:
                fut[x["symbol"]] = float(x["price"])
            except (ValueError, TypeError, KeyError):
                continue
        for s in by_venue["broker_b"]:
            base = s.split("/")[0]
            if base + "CNY" in fut:
                out[s] = fut[base + "CNY"]
    if by_venue["broker_a"]:
        data = _get_json(BROKER_A_TICKERS)["data"]
        broker_a_px = {}
        for i in data:
            if not i["instId"].endswith("-CNY-STOCK"):
                continue
            try:
                broker_a_px[i["instId"].split("-")[0]] = float(i["last"])
            except (ValueError, TypeError, KeyError):
                continue  # 冷门仓位 last 为空串
        for s in by_venue["broker_a"]:
            base = s.split("/")[0]
            if base in broker_a_px:
                out[s] = broker_a_px[base]
    return out


def min_notional(sym: str, price: float) -> float:
    """该标的在所属所的最低下单名义。"""
    base = sym.split("/")[0]
    c = constraints()["symbols"][base]
    if c["venue"] == "broker_a" and "broker_a" in c:
        return c["broker_a"]["minSz"] * c["broker_a"]["ctVal"] * price
    b = c.get("broker_b") or {}
    return max(float(b.get("minNotional", 0)), float(b.get("minQty", 0)) * price)


def normalize_qty(sym: str, qty: float, price: float) -> tuple[float, float, float] | None:
    """按所规整数量并保证最低名义。返回 (coin_qty, notional, contracts_or_qty)。

    券商A：下单单位是「张」——coin_qty 为张×ctVal 的整数倍，contracts 为下单 sz
    券商B：下单单位是「币」——qty 为 stepSize 整数倍且 ≥ minQty，名义 ≥ minNotional
    无法满足返回 None。
    """
    base = sym.split("/")[0]
    c = constraints()["symbols"][base]
    v = c["venue"]
    if v == "broker_a" and "broker_a" in c:
        ct_val = c["broker_a"]["ctVal"]
        lot = c["broker_a"]["lotSz"] or c["broker_a"]["minSz"]
        min_sz = c["broker_a"]["minSz"]
        contracts = qty / ct_val
        contracts = max(min_sz, math.floor(contracts / lot) * lot)
        coin_qty = contracts * ct_val
        notional = coin_qty * price
        if notional <= 0 or contracts < min_sz:
            return None
        return coin_qty, notional, contracts
    b = c.get("broker_b") or {}
    step = float(b.get("stepSize", 0)) or 0.001
    min_qty = float(b.get("minQty", 0))
    min_not = float(b.get("minNotional", 0))
    need = max(qty, min_qty, (min_not / price if price else 0))
    qty2 = math.ceil(need / step) * step if step else need
    notional = qty2 * price
    if notional < min_not:  # 取整后仍不足 → 向上补一个 step
        qty2 += step
        notional = qty2 * price
    if notional <= 0 or qty2 < min_qty:
        return None
    return qty2, notional, qty2
