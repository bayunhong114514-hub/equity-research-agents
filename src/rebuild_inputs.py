#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""rebuild_inputs —— 从决策记录重建 06 策略每次 LLM 调用的完整输入（system+user）。

可精确重建的调用（输入全部来自决策记录 + 代码模板）：
  news / bull / bear / rebuttal / decision / risk
不可重建（原始行情行未入库，跳过并记录）：
  tech / factor 的 user prompt、light_check（快照表未入库）

已知缺口（README 同步说明）：
  - [宏观] 段（nasdaq/dxy/vix）未入库：11-01 起若当班有宏观上下文，
    实际输入会在 [因子] 后多一段 [宏观]，重建版缺失该段
  - 决策 system prompt 于 11-09 加入 entry_range_pct 行：更早的记录当时用的
    是旧模板（重建统一用当前模板，逐字节一致仅对 11-09 之后的记录成立）

用法：
    python tools/rebuild_inputs.py            # 全部日期
    python tools/rebuild_inputs.py --since 2026-11-09
输出：replay/llm_inputs_YYYY-MM-DD.jsonl + replay/_summary.json + replay/README.md
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent          # 06_llm_agents/
STATE = HERE / "state"
OUT = HERE / "replay"
CFG = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
LLM = CFG["llm"]
SYM_REBUTTAL = bool(CFG.get("debate", {}).get("symmetric_rebuttal", True))

# ---- 角色 system prompts（逐字取自 agents.py 当前版本）----
SYS_TECH = "你是技术分析师。只根据给出的行情数据客观陈述事实与常见技术含义，3 条以内，不猜方向。"
SYS_NEWS = ("你是新闻分析师。逐条评估以下标题对该标的短期（数天）价格的可能影响。"
            "★ 必须分别给出：最强多头解读 1~2 条、最强空头解读 1~2 条——"
            "哪怕标题看起来一边倒，也要认真构造对侧解读；最后指出哪条最重要。")
SYS_FACTOR = ("你是因子分析师，只解读给定的量化因子数据（融资融券比/股息/持仓量），"
              "依据本策略已验证的规律（融资融券比例反转：极端低=人气冰点=历史做多方向；股息极端=拥挤；"
              "持仓量与价格同向=趋势健康，背离=动能存疑），3 条以内。")
SYS_BULL = "你是多头研究员。基于以下证据给出最强的看多理由，3 条以内，允许引用证据中的原文。"
SYS_BEAR = "你是空头研究员。基于以下证据给出最强的看空理由，3 条以内，特别要戳破多头叙事的漏洞。"
SYS_REBUTTAL = ("你是多头研究员。空头刚才攻击了你的叙事。做一次简短答辩："
                "指出空头论证中最站不住脚的 1~2 点，并重申你认为依然成立的多头核心逻辑。3 条以内。")
SYS_DECISION = (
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
    "置信度不足必须 HOLD。")
SYS_RISK = ("你是风控经理。针对该决策指出最大风险点与需要监控的信号，2 条以内。"
            "注意：你写的止损只是文字建议，执行层不会采用。")


def evidence_of(ev: dict) -> str:
    """与 run_debate 一致的证据包拼装（宏观段缺失，见 README）。"""
    return (f"[技术]\n{ev['tech']}\n\n[新闻]\n{ev['news']}\n\n[因子]\n{ev['factor']}")


def calls_for(rec: dict) -> list[dict]:
    """从一条决策记录重建各角色的 (purpose, model, max_tokens, system, user, output)。

    output = DeepSeek 当时对该次调用的实际回复（决策记录中留存的产出全文）；
    decision 调用另带 decision_json 与 tokens 用量。
    """
    sym, kind = rec["symbol"], rec.get("kind", "")
    ev = rec["evidence"]
    evidence = evidence_of(ev)
    bull, bear = ev["bull"], ev["bear"]
    rebuttal = ev.get("rebuttal", "")
    rebuttal_txt = f"\n\n[多头反驳]\n{rebuttal}" if rebuttal else ""
    headlines = ev.get("news_titles") or []
    m_agent = LLM["model_agent"]
    usage = rec.get("decision_usage") or {}

    calls = [{
        "purpose": "news", "model": m_agent, "max_tokens": LLM["agent_max_tokens"],
        "system": SYS_NEWS, "output": ev["news"],
        "user": (f"标的 {sym}（{kind}）近期标题：\n"
                 + ("\n".join("- " + t for t in headlines) if headlines else "（无新闻返回）")),
    }, {
        "purpose": "bull", "model": m_agent, "max_tokens": LLM["agent_max_tokens"],
        "system": SYS_BULL, "user": evidence, "output": bull,
    }, {
        "purpose": "bear", "model": m_agent, "max_tokens": LLM["agent_max_tokens"],
        "system": SYS_BEAR, "user": evidence + f"\n\n[多头观点]\n{bull}", "output": bear,
    }]
    if rebuttal or SYM_REBUTTAL:
        calls.append({
            "purpose": "rebuttal", "model": m_agent,
            "max_tokens": LLM["agent_max_tokens"],
            "system": SYS_REBUTTAL,
            "user": evidence + f"\n\n[多头观点]\n{bull}\n\n[空头攻击]\n{bear}",
            "output": rebuttal,
        })
    calls.append({
        "purpose": "decision", "model": LLM["model_decision"],
        "max_tokens": LLM["decision_max_tokens"],
        "system": SYS_DECISION,
        "user": evidence + f"\n\n[多头]\n{bull}\n\n[空头]\n{bear}{rebuttal_txt}",
        "output": json.dumps(rec.get("decision"), ensure_ascii=False),
        "decision_json": rec.get("decision"),
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
    })
    calls.append({
        "purpose": "risk", "model": m_agent, "max_tokens": LLM["agent_max_tokens"],
        "system": SYS_RISK,
        "user": f"决策: {json.dumps(rec.get('decision'), ensure_ascii=False)}\n证据: {evidence}",
        "output": ev["risk"],
    })
    # 逐调用验证：决策记录中的各组件必须 verbatim 出现在重建输入里
    checks = {
        "news": [f"标的 {sym}（{kind}）近期标题"] + [t for t in headlines[:1]],
        "bull": [ev["tech"], ev["news"], ev["factor"]],
        "bear": [bull],
        "rebuttal": [bear] if rebuttal else [],
        "decision": [bull, bear] + ([rebuttal] if rebuttal else []),
        "risk": [json.dumps(rec.get("decision"), ensure_ascii=False)],
    }
    for c in calls:
        c["verify_containment"] = all(s in c["user"] for s in checks[c["purpose"]] if s)
    return calls


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default=None, help="只重建该日期（含）之后")
    args = ap.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    files = sorted(STATE.glob("decisions_*.jsonl"))
    if args.since:
        files = [f for f in files if f.name.split("_")[1][:10] >= args.since]
    if not files:
        print("没有找到决策记录文件")
        return 1

    total = skipped = bad_verify = 0
    per_day: dict[str, dict[str, int]] = {}
    for f in files:
        day = f.name.split("_")[1][:10]
        out_lines: list[str] = []
        for line in f.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            if rec.get("error"):        # 辩论失败的留痕行，无输入可重建
                skipped += 1
                continue
            ts_bj = rec.get("ts_bj", "")
            base = {"ts_bj": ts_bj, "cycle_id": rec.get("cycle_id"),
                    "symbol": rec.get("symbol"), "kind": rec.get("kind"),
                    "trigger_flags": rec.get("trigger_flags"),
                    "template_note": ("当前模板" if day >= "2026-11-09"
                                      else "11-09 前旧模板（决策 system 缺 entry_range_pct 行）")}
            for c in calls_for(rec):
                row = {**base, **c}
                if not c["verify_containment"]:
                    bad_verify += 1
                out_lines.append(json.dumps(row, ensure_ascii=False))
            total += len(calls_for(rec))
            d = per_day.setdefault(day, {"records": 0, "calls": 0})
            d["records"] += 1
            d["calls"] += len(calls_for(rec))
        (OUT / f"llm_inputs_{day}.jsonl").write_text(
            "\n".join(out_lines) + ("\n" if out_lines else ""), encoding="utf-8")

    summary = {"total_calls": total, "skipped_error_records": skipped,
               "verify_failures": bad_verify, "per_day": per_day,
               "known_gaps": [
                   "宏观段 [宏观]（nasdaq/dxy/vix）未入库，重建缺失（11-01 起当班有宏观时实际输入多一段）",
                   "tech/factor 两角色的 user prompt 依赖原始行情行（未入库），不可重建",
                   "light_check 的快照表未入库，不可重建",
                   "11-09 之前的记录按当前模板重建，与当时实际输入有模板差异",
               ]}
    (OUT / "_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"重建完成：{total} 次调用 · 跳过辩论失败记录 {skipped} · "
          f"containment 校验失败 {bad_verify}")
    print(f"输出目录：{OUT}")
    for day, d in sorted(per_day.items()):
        print(f"  {day}: 记录 {d['records']} · 调用 {d['calls']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
