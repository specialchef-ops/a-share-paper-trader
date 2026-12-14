"""
A-Share Multi-Agent Trading Engine (TradingAgents + AI Hedge Fund Architecture)
Six specialized agents collaborate on every holding and top candidate:
  1. Technical Analyst (Trend, MA alignment, Momentum, RSI6)
  2. Sentiment & Flow Analyst (Buy/Sell volume ratio, turnover, CSI 500 regime)
  3. Value & Fundamentals Analyst (PE TTM, PB, Dividend yield, Market cap safety)
  4. Bull Researcher vs Bear Researcher (Structured Bull/Bear debate)
  5. Risk Manager (Volatility, Drawdown, 10-day Monte Carlo CVaR, VETO power)
  6. Portfolio Manager (Final consensus score -100..+100 & action decision)

Zero-cost deterministic expert engine by default (works 100% reliably on GitHub Actions),
with optional OpenAI-compatible LLM commentary enhancement if LLM_API_KEY is configured.
"""
import json
import math
import os
import urllib.request
from datetime import datetime, timedelta, timezone

import numpy as np

import paper_trader as pt

TZ_CN = timezone(timedelta(hours=8))


def fetch_rich_quotes(symbols):
    """Fetch extended quote fields including PE, PB, market cap, outer/inner volume."""
    if not symbols:
        return {}
    uniq = list(dict.fromkeys(symbols))
    out = {}
    for i in range(0, len(uniq), 50):
        batch = uniq[i:i + 50]
        url = "https://qt.gtimg.cn/q=" + ",".join(batch)
        try:
            req = urllib.request.Request(url, headers=pt.HEADERS)
            with pt.OPENER.open(req, timeout=8) as resp:
                raw = resp.read().decode("gbk", errors="ignore")
            for ln in raw.split(";"):
                if '="' not in ln:
                    continue
                sym_part, val = ln.strip().split('="', 1)
                sym = sym_part.split("v_")[-1].strip()
                f = val.rstrip('"').split("~")
                if len(f) < 48:
                    continue
                price = pt.sf(f[3])
                pc = pt.sf(f[4])
                if price <= 0 or pc <= 0:
                    continue
                ov, iv = pt.sf(f[7]), pt.sf(f[8])
                buy_ratio = ov / (ov + iv) if (ov + iv) > 0 else 0.5
                pe_ttm = pt.sf(f[39])
                pb = pt.sf(f[46]) if len(f) > 46 else 0.0
                f_mcap = pt.sf(f[44]) if len(f) > 44 else 0.0
                div_yield = pt.sf(f[64]) if len(f) > 64 else 0.0
                out[sym] = {
                    "symbol": sym,
                    "code": f[2].strip(),
                    "name": f[1].strip(),
                    "price": round(price, 3),
                    "prev_close": round(pc, 3),
                    "chg_pct": round((price / pc - 1.0) * 100.0, 2),
                    "amount_yi": round(pt.sf(f[37]) / 10000.0, 2),
                    "turnover": round(pt.sf(f[38]), 2),
                    "buy_ratio": round(buy_ratio, 3),
                    "pe_ttm": round(pe_ttm, 2),
                    "pb": round(pb, 2),
                    "float_mcap_yi": round(f_mcap, 1),
                    "div_yield": round(div_yield, 2),
                }
        except Exception:
            pass
    return out


def compute_stock_metrics(sym, pts, quote):
    arr = np.array([[p[1], p[2], p[3], p[4], p[5]] for p in pts], dtype=np.float64)
    O, H, L, C, V = arr[:, 0], arr[:, 1], arr[:, 2], arr[:, 3], arr[:, 4]
    cl = float(C[-1])
    ma5 = float(C[-5:].mean())
    ma10 = float(C[-10:].mean())
    ma20 = float(C[-20:].mean())
    ma20_prev = float(C[-25:-5].mean()) if len(C) >= 25 else ma20
    r3 = float((cl / C[-4] - 1.0) * 100.0) if len(C) >= 4 else 0.0
    r5 = float((cl / C[-6] - 1.0) * 100.0) if len(C) >= 6 else 0.0
    r20 = float((cl / C[-21] - 1.0) * 100.0) if len(C) >= 21 else 0.0

    rets = C[1:] / C[:-1] - 1.0
    r_w, v_w = rets[-20:], V[-20:]
    up_m, dn_m = (r_w > 0), (r_w < 0)
    pv_ratio = float(
        (v_w[up_m].mean() if up_m.any() else 0.0)
        / ((v_w[dn_m].mean() if dn_m.any() else 1e-9) + 1e-9)
    )
    vol20 = float(np.std(r_w) * math.sqrt(242) * 100.0)
    peak20 = np.maximum.accumulate(C[-20:])
    mdd20 = float(((C[-20:] / peak20 - 1.0).min()) * 100.0)

    # RSI(6)
    diff = C[1:] - C[:-1]
    g = np.maximum(diff[-6:], 0.0).mean()
    l = np.maximum(-diff[-6:], 0.0).mean()
    rsi6 = float(100.0 - 100.0 / (1.0 + g / (l + 1e-9)))

    # 10-day Monte Carlo bootstrap (1000 paths, deterministic seed per stock)
    rng = np.random.default_rng(abs(hash(sym)) % (2**31))
    hw = rets[-25:]
    if len(hw) >= 10:
        idx = rng.integers(0, len(hw), size=(1000, 10))
        cum10 = np.prod(1.0 + hw[idx], axis=1) - 1.0
        q05 = np.quantile(cum10, 0.05)
        cvar10 = float(cum10[cum10 <= q05].mean() * 100.0)
        burst8 = float((cum10 >= 0.08).mean() * 100.0)
    else:
        cvar10, burst8 = -15.0, 20.0

    return {
        "close": round(cl, 3),
        "ma5": round(ma5, 3),
        "ma10": round(ma10, 3),
        "ma20": round(ma20, 3),
        "ma20_up": ma20 > ma20_prev,
        "r3": round(r3, 2),
        "r5": round(r5, 2),
        "r20": round(r20, 2),
        "pv_ratio": round(pv_ratio, 2),
        "vol20": round(vol20, 1),
        "mdd20": round(mdd20, 2),
        "rsi6": round(rsi6, 1),
        "cvar10": round(cvar10, 1),
        "burst8": round(burst8, 1),
        **quote,
    }


def _agent_technical(m):
    score = 0
    reasons = []
    if m["close"] > m["ma5"] > m["ma20"] and m["ma20_up"]:
        score += 40
        reasons.append("均线呈多头主升排列(价>MA5>MA20且MA20上行)")
    elif m["close"] > m["ma20"]:
        score += 15
        reasons.append("站稳MA20生命线上方")
    else:
        score -= 35
        reasons.append("跌破MA20趋势转弱")

    if 5.0 <= m["r20"] <= 38.0:
        score += 25
        reasons.append(f"20日涨幅{m['r20']:+.1f}%处于健康主升段")
    elif m["r20"] > 45.0:
        score -= 15
        reasons.append(f"20日涨幅{m['r20']:+.1f}%短期获利盘偏厚")
    elif m["r20"] < -5.0:
        score -= 20
        reasons.append(f"20日走弱({m['r20']:+.1f}%)")

    if m["r5"] > 22.0 or m["rsi6"] > 82.0:
        score -= 25
        reasons.append(f"短线透支(5日{m['r5']:+.1f}%/RSI6={m['rsi6']})")
    elif 35.0 <= m["rsi6"] <= 72.0:
        score += 15
        reasons.append(f"RSI6={m['rsi6']}动能良性未过热")

    score = max(-100, min(100, score))
    stance = "看多" if score >= 25 else ("看空" if score <= -20 else "中性")
    return {"agent": "技术面分析师", "stance": stance, "score": score, "summary": "；".join(reasons)}


def _agent_sentiment(m, regime):
    score = 0
    reasons = []
    if m["pv_ratio"] >= 1.35:
        score += 35
        reasons.append(f"涨跌量比{m['pv_ratio']}，上涨放量下跌缩量锁仓强")
    elif m["pv_ratio"] >= 1.15:
        score += 18
        reasons.append(f"涨跌量比{m['pv_ratio']}，量价配合偏多")
    else:
        score -= 25
        reasons.append(f"涨跌量比仅{m['pv_ratio']}，派发/分歧明显")

    br_pct = m["buy_ratio"] * 100.0
    if br_pct >= 52.0:
        score += 25
        reasons.append(f"主动买盘占优({br_pct:.0f}%)")
    elif br_pct < 45.0:
        score -= 20
        reasons.append(f"主动卖盘偏重(买盘{br_pct:.0f}%)")

    if m["amount_yi"] >= 10.0:
        score += 15
        reasons.append(f"成交{m['amount_yi']:.1f}亿流动性充裕")
    if not regime.get("market_ok", True):
        score -= 25
        reasons.append("大盘中证500择时红灯压制情绪")

    score = max(-100, min(100, score))
    stance = "看多" if score >= 25 else ("看空" if score <= -20 else "中性")
    return {"agent": "资金情绪分析师", "stance": stance, "score": score, "summary": "；".join(reasons)}


def _agent_value(m):
    score = 0
    reasons = []
    pe = m["pe_ttm"]
    if 0 < pe <= 35:
        score += 35
        reasons.append(f"PE(TTM)={pe:.1f}估值合理")
    elif 35 < pe <= 80:
        score += 10
        reasons.append(f"PE(TTM)={pe:.1f}偏成长溢价")
    elif pe > 80 or pe < 0:
        score -= 20
        reasons.append(f"PE(TTM)={pe:.1f}高估值/亏损，全靠景气催化")

    if m["float_mcap_yi"] >= 150:
        score += 20
        reasons.append(f"流通市值{m['float_mcap_yi']:.0f}亿属容量中军")
    elif m["float_mcap_yi"] < 50:
        score -= 10
        reasons.append(f"中小盘({m['float_mcap_yi']:.0f}亿)抗冲击偏弱")

    if m["div_yield"] >= 2.0:
        score += 15
        reasons.append(f"股息率{m['div_yield']:.2f}%具安全垫")

    score = max(-100, min(100, score))
    stance = "看多" if score >= 20 else ("看空" if score <= -15 else "中性")
    return {"agent": "价值基本面分析师", "stance": stance, "score": score, "summary": "；".join(reasons)}


def _agent_risk(m, holding_info, regime):
    veto = False
    veto_reason = ""
    score = 20
    notes = []

    if holding_info:
        pnl_pct = holding_info["pnl_pct"]
        live_px = holding_info.get("price") or m["price"]
        if pnl_pct <= -5.0:
            veto = True
            veto_reason = f"持仓浮亏{pnl_pct:.2f}%已击穿-5%硬止损线，强制清仓"
            score = -90
        elif pnl_pct >= 5.0 and holding_info.get("trailing_px") and live_px <= holding_info["trailing_px"]:
            veto = True
            veto_reason = f"实时价{live_px:.2f}回撤触及移动止盈线({holding_info['trailing_px']})，锁定利润"
            score = -60

    if not veto:
        if m["cvar10"] <= -32.0 or m["vol20"] >= 75.0:
            score -= 40
            notes.append(f"极端波动风险(年化波{m['vol20']:.0f}%/10日CVaR {m['cvar10']:.1f}%)")
            if not holding_info and m["cvar10"] <= -38.0:
                veto = True
                veto_reason = f"10日尾部CVaR({m['cvar10']:.1f}%)过高，否决新开仓"
        else:
            notes.append(f"波动可控(年化波{m['vol20']:.0f}%/CVaR {m['cvar10']:.1f}%)")

        if not regime.get("market_ok", True) and not holding_info:
            veto = True
            veto_reason = "大盘择时红灯，风控官否决新增敞口"
            score -= 40

        if m["mdd20"] <= -15.0:
            score -= 15
            notes.append(f"近20日最大回撤{m['mdd20']:.1f}%")

    stance = "一票否决" if veto else ("通过" if score >= 0 else "谨慎降仓")
    return {
        "agent": "风控官",
        "stance": stance,
        "score": max(-100, min(100, score)),
        "veto": veto,
        "summary": veto_reason if veto else "；".join(notes),
    }


def _bull_bear_debate(m, tech, sent, val, risk):
    bull_pts = []
    bear_pts = []
    for a in (tech, sent, val):
        if a["score"] > 0:
            bull_pts.append(f"[{a['agent']}] {a['summary']}")
        elif a["score"] < 0:
            bear_pts.append(f"[{a['agent']}] {a['summary']}")
    if m["burst8"] >= 28.0:
        bull_pts.append(f"[蒙特卡洛] 10日上冲+8%概率达{m['burst8']:.1f}%")
    if risk["veto"] or risk["score"] < 0:
        bear_pts.append(f"[风控官] {risk['summary']}")
    if not bull_pts:
        bull_pts.append("暂无显著右侧多头催化")
    if not bear_pts:
        bear_pts.append("当前未发现致命破位或流动性风险")
    return {
        "bull": "；".join(bull_pts[:2]),
        "bear": "；".join(bear_pts[:2]),
    }


def _optional_llm_note(item):
    """If LLM_API_KEY is configured, ask OpenAI-compatible endpoint for a 1-sentence PM commentary."""
    api_key = os.environ.get("LLM_API_KEY", "").strip()
    if not api_key:
        return None
    base_url = os.environ.get("LLM_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
    model = os.environ.get("LLM_MODEL", "deepseek-chat")
    prompt = (
        f"你是A股量化对冲基金经理。请用1句简短犀利的中文(<=45字)总结对 {item['name']}({item['code']}) 的最终决策"
        f"[{item['decision']}]：综合分{item['consensus_score']}，多头论点({item['debate']['bull']})，空头论点({item['debate']['bear']})。"
    )
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 90,
        "temperature": 0.3,
    }).encode("utf-8")
    try:
        req = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=body,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            d = json.loads(resp.read().decode("utf-8"))
        return d["choices"][0]["message"]["content"].strip()
    except Exception:
        return None


def evaluate_committee(snap, strat_b_sig):
    """
    Run the 6-agent AI Investment Committee across all current holdings + top Strategy B candidates.
    Returns structured committee report ready for auto-trading, web dashboard, and daily email.
    """
    regime = (strat_b_sig or {}).get("regime") or {"market_ok": True, "label": "绿灯（允许开仓）"}
    holdings_map = {p["symbol"]: p for p in snap.get("positions", [])}
    cand_syms = [x["symbol"] for x in ((strat_b_sig or {}).get("top_picks") or [])[:6]]
    all_syms = list(dict.fromkeys(list(holdings_map.keys()) + cand_syms))
    if not all_syms:
        return {
            "generated_at": pt.now_cn().strftime("%Y-%m-%d %H:%M:%S"),
            "engine": "Multi-Agent Expert Engine (6 Roles)",
            "regime": regime,
            "decisions": [],
        }

    rich_q = fetch_rich_quotes(all_syms)
    decisions = []

    for sym in all_syms:
        q = rich_q.get(sym)
        if not q:
            continue
        _, pts = pt.fetch_kline_recent(sym, bars=32)
        if not pts or len(pts) < 22:
            continue
        m = compute_stock_metrics(sym, pts, q)
        h_info = holdings_map.get(sym)

        tech = _agent_technical(m)
        sent = _agent_sentiment(m, regime)
        val = _agent_value(m)
        risk = _agent_risk(m, h_info, regime)
        debate = _bull_bear_debate(m, tech, sent, val, risk)

        # Portfolio Manager weighted consensus (-100..+100)
        consensus = round(0.40 * tech["score"] + 0.30 * sent["score"] + 0.15 * val["score"] + 0.15 * risk["score"], 1)

        if risk["veto"]:
            decision = "SELL" if h_info else "VETO_SKIP"
            pm_note = f"风控官行使一票否决：{risk['summary']}"
        elif h_info:
            if consensus <= -15:
                decision = "SELL"
                pm_note = f"多空辩论空方占优(共识分{consensus})，建议逢高兑现/调出"
            elif consensus >= 20:
                decision = "HOLD_STRONG"
                pm_note = f"趋势与量价共振(共识分{consensus})，继续持有让利润奔跑"
            else:
                decision = "HOLD_WATCH"
                pm_note = f"短期震荡分歧(共识分{consensus})，守住-5%止损位观察"
        else:
            if consensus >= 35:
                decision = "STRONG_BUY"
                pm_note = f"投委会高度共识通过(共识分{consensus})，列为优先建仓目标"
            elif consensus >= 18:
                decision = "BUY"
                pm_note = f"多方胜出且风控通过(共识分{consensus})，可按等权槽位建仓"
            else:
                decision = "WATCH"
                pm_note = f"多空分歧偏大(共识分{consensus})，暂列观察不盲目追买"

        item = {
            "symbol": sym,
            "code": m["code"],
            "name": m["name"],
            "role": "当前持仓" if h_info else "策略候选",
            "price": m["close"],
            "chg_pct": m["chg_pct"],
            "pnl_pct": h_info["pnl_pct"] if h_info else None,
            "consensus_score": consensus,
            "decision": decision,
            "pm_note": pm_note,
            "debate": debate,
            "agents": [tech, sent, val, risk],
            "metrics": {
                "r5": m["r5"], "r20": m["r20"], "pv_ratio": m["pv_ratio"],
                "rsi6": m["rsi6"], "cvar10": m["cvar10"], "burst8": m["burst8"],
            },
        }
        llm_txt = _optional_llm_note(item)
        if llm_txt:
            item["pm_note"] = llm_txt
        decisions.append(item)

    decisions.sort(key=lambda x: (0 if x["role"] == "当前持仓" else 1, -x["consensus_score"]))
    engine_label = "Multi-Agent + LLM" if os.environ.get("LLM_API_KEY") else "6-Agent Quant Committee (Zero-Cost)"
    return {
        "generated_at": pt.now_cn().strftime("%Y-%m-%d %H:%M:%S"),
        "engine": engine_label,
        "regime": regime,
        "decisions": decisions,
    }
