#!/usr/bin/env python3
"""funds_rebalance —— 每班周期末的 券商A 资金再平衡（保底 + 多余进活期理财）。

规则（config.funds，默认值见 config.json）：
- floor_u：交易账户可用 CNY 保底（开仓窗口的资金需求上限）
- 交易账户可用 > floor + min_move_u → 多余部分划到资金账户（18），
  并申购「简单赚币-活期」（CNY 借出，按小时计息，随时赎回）
- 交易账户可用 < floor - min_move_u → 先赎回活期，再把资金账户的钱划回交易账户
- min_move_u：小于该量的划转不做（防尘埃单）

安全与失败语义：
- 需要 API key 具备「资金划转」权限（50120 = 无权限，需用户在 券商A App 里开启）
- 任何失败只写日志（funds_log.jsonl + stdout），绝不影响交易主流程、不推 TG；
  下一班周期自动重试（自愈）
- 账户代码：6=交易账户，18=资金账户
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import ccxt

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
LOG = STATE / "funds_log.jsonl"
CCY = "CNY"
TRADING, FUNDING = "18", "6"          # 券商A 账户代码（实测：18=交易账户，6=资金账户）


def _broker_a() -> "ccxt.broker_a":
    return ccxt.broker_a({
        "apiKey": os.environ.get("BROKER_A_API_KEY", ""),
        "secret": os.environ.get("BROKER_A_API_SECRET", ""),
        "password": os.environ.get("BROKER_A_API_PASSPHRASE", ""),
        "options": {"defaultType": "cash"},
    })


def _log(row: dict[str, Any]) -> None:
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        row["ts_bj"] = time.strftime("%Y-%m-%dT%H:%M:%S+08:00")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _transfer(ex, amt: float, src: str, dst: str) -> str | None:
    """内部划转。返回 None=成功，否则错误信息。"""
    try:
        r = ex.private_post_asset_transfer(
            {"ccy": CCY, "amt": f"{amt:.2f}", "from": src, "to": dst})
        if str(r.get("code")) != "0":
            d = (r.get("data") or [{}])[0]
            return f"{r.get('msg')}/{d.get('sMsg')}"
        return None
    except Exception as e:  # noqa: BLE001
        return f"{type(e).__name__}: {str(e)[:120]}"


def _trade_avail(ex) -> float:
    b = ex.private_get_account_balance({"ccy": CCY})["data"][0]
    d = next((x for x in b.get("details", []) if x["ccy"] == CCY), {})
    return float(d.get("availBal") or 0)


def _dividend_free(ex) -> float:
    try:
        b = ex.private_get_asset_balances({"ccy": CCY})["data"][0]
        return float(b.get("availBal") or 0)
    except Exception:  # noqa: BLE001
        return 0.0


def _savings_balance(ex) -> float:
    """简单赚币-活期 的 CNY 已借出总额。"""
    try:
        r = ex.private_get_finance_savings_balance({"ccy": CCY})
        rows = r.get("data") or []
        return sum(float(x.get("amt") or 0) for x in rows if x.get("ccy") == CCY)
    except Exception:  # noqa: BLE001
        return 0.0


def _lending_rate(ex) -> float | None:
    try:
        r = ex.public_get_finance_savings_lending_rate_summary({"ccy": CCY})
        rows = r.get("data") or []
        # 字段是 estRate（预期利率），没有 "rate" 字段——此前因此申购失败
        return float(rows[0]["estRate"]) if rows else None
    except Exception:  # noqa: BLE001
        return None


def rebalance(fb: dict[str, Any]) -> dict[str, Any]:
    fb = fb or {}
    floor = float(fb.get("floor_u", 60.0))
    min_move = float(fb.get("min_move_u", 5.0))
    earn = bool(fb.get("earn", True))

    ex = _broker_a()
    avail = _trade_avail(ex)
    out: dict[str, Any] = {"avail": avail, "floor": floor, "moves": []}

    if avail > floor + min_move:
        amt = round(avail - floor, 2)
        err = _transfer(ex, amt, TRADING, FUNDING)
        if err:
            out["moves"].append({"dir": "trading->funding", "amt": amt,
                                 "ok": False, "err": err,
                                 "hint": "50120=API key 缺资金划转权限"})
        else:
            out["moves"].append({"dir": "trading->funding", "amt": amt, "ok": True})
            if earn:
                rate = _lending_rate(ex)
                if rate:
                    try:
                        r = ex.private_post_finance_savings_purchase_redempt(
                            {"ccy": CCY, "amt": f"{amt:.2f}",
                             "rate": f"{rate}", "side": "purchase"})
                        ok = str(r.get("code")) == "0"
                        out["moves"].append({"dir": "funding->活期借出",
                                             "amt": amt, "rate": rate, "ok": ok,
                                             "err": None if ok else str(r.get("msg"))})
                    except Exception as e:  # noqa: BLE001
                        out["moves"].append({"dir": "funding->活期借出", "amt": amt,
                                             "ok": False,
                                             "err": f"{type(e).__name__}: {str(e)[:100]}"})
                else:
                    out["moves"].append({"dir": "funding->活期借出", "amt": amt,
                                         "ok": False, "err": "利率查询失败（资金留在资金账户）"})

    elif avail < floor - min_move:
        gap = round(floor - avail, 2)
        if earn:
            bal = _savings_balance(ex)
            if bal > 0:
                rate = _lending_rate(ex)
                amt_r = min(gap, bal)
                if rate:
                    try:
                        r = ex.private_post_finance_savings_purchase_redempt(
                            {"ccy": CCY, "amt": f"{amt_r:.2f}",
                             "rate": f"{rate}", "side": "redempt"})
                        out["moves"].append({"dir": "活期借出赎回", "amt": amt_r,
                                             "ok": str(r.get("code")) == "0",
                                             "err": None if str(r.get("code")) == "0"
                                             else str(r.get("msg"))})
                    except Exception as e:  # noqa: BLE001
                        out["moves"].append({"dir": "活期借出赎回", "amt": amt_r,
                                             "ok": False,
                                             "err": f"{type(e).__name__}: {str(e)[:100]}"})
        funding_free = _dividend_free(ex)
        amt = min(gap, funding_free)
        if amt >= 0.5:
            err = _transfer(ex, amt, FUNDING, TRADING)
            out["moves"].append({"dir": "funding->trading", "amt": amt,
                                 "ok": err is None, "err": err})
        elif funding_free < gap:
            out["moves"].append({"dir": "funding->trading", "amt": 0, "ok": False,
                                 "err": f"资金账户余额不足（{funding_free:.2f}u < 缺口 {gap:.2f}u）"})

    if out["moves"]:
        _log(out)
    return out


if __name__ == "__main__":
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    res = rebalance(cfg.get("live", {}).get("funds", {}))
    print(json.dumps(res, ensure_ascii=False, indent=1))
