"""
A-Share Sector Strength & Oversold-Turnaround Radar (板块强弱矩阵 & 弱势多日重点关注雷达)
Tracks 10 core industry ETFs to identify:
  1. Strong Leading Sectors (主升强势板块)
  2. Weak-for-Days Watchlist (弱势多日 · 重点关注板块):
     Distinguishes '拐点企稳(可潜伏高低切)' vs '仍在阴跌(继续观察不接飞刀)'
  3. Sector tagging for individual stocks + max-per-sector concentration guard (<=2 per sector)
"""
import concurrent.futures
import math
import re

import numpy as np

import paper_trader as pt

SECTOR_ETFS = [
    ("sh512480", "半导体", "科技进攻"),
    ("sh515880", "通信算力", "科技进攻"),
    ("sh516020", "基础化工", "顺周期/主题"),
    ("sh512400", "有色金属", "顺周期"),
    ("sh516780", "稀土永磁", "顺周期"),
    ("sh512880", "证券金融", "大金融"),
    ("sh512200", "房地产", "顺周期/政策"),
    ("sh512010", "医药生物", "成长/防御"),
    ("sz159928", "主要消费", "消费防御"),
    ("sh512890", "红利低波", "低波底仓"),
]

# Heuristic sector classifier for A-share names (used for max-2-per-sector guard)
SECTOR_PATTERNS = [
    ("半导体", re.compile(r"芯|微|半导体|晶|硅|封测|光刻|北方华创|海光|寒武纪|澜起|韦尔|兆易|卓胜|有研|江化|盛美|华虹|伟测")),
    ("通信算力", re.compile(r"通信|通讯|光迅|中际|新易盛|烽火|移远|浪潮|曙光|神州|拓维|常山|软通|法本|天源|数据|算力|软件|信息|长城|共进|锐捷")),
    ("基础化工", re.compile(r"化工|化学|氟|盐|红太阳|金牛|凯美特|滨化|万华|新材|氯碱|磷|硫|钛|化纤|农药")),
    ("有色金属", re.compile(r"铜|铝|金|银|锌|铅|锂|钴|镍|钨|钼|锡|紫金|洛阳|矿业|有色|金属")),
    ("稀土永磁", re.compile(r"稀土|磁|永磁|北方稀土|金力")),
    ("证券金融", re.compile(r"证券|券商|东财|同花顺|指南针|财富|资本|期货")),
    ("房地产", re.compile(r"地产|置业|保利|万科|招商蛇口|城建|园区")),
    ("医药生物", re.compile(r"药|医|生物|健康|迈瑞|恒瑞|片仔癀|同仁堂|联影|爱尔")),
    ("主要消费", re.compile(r"酒|茅台|五粮液|汾酒|伊利|乳|食品|饮料|家电|格力|美的|海尔|家居|零售|服饰|海澜|石头")),
    ("红利低波", re.compile(r"银行|农商|电力|水电|火电|煤炭|石油|石化|高速|港口|铁路|公路|水务|燃气|红利")),
]


def classify_stock_sector(name: str, sym: str = "") -> str:
    clean_name = re.sub(r"\s+", "", name or "")
    for etf_sym, sec_name, _ in SECTOR_ETFS:
        if sym == etf_sym:
            return sec_name
    for sec_name, pat in SECTOR_PATTERNS:
        if pat.search(clean_name):
            return sec_name
    return "其他成长"


def _fetch_etf_kline(sym, bars=70):
    _, pts = pt.fetch_kline_recent(sym, bars=bars)
    if pts and len(pts) >= 25:
        return sym, pts
    return sym, None


def analyze_sectors():
    """Fetch 10 core sector ETFs + CSI 500, compute momentum, oversold depth & turnaround signals."""
    etf_syms = [x[0] for x in SECTOR_ETFS]
    quotes = pt.fetch_live_quotes(etf_syms + ["sh000905"])

    klines = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        for sym, pts in ex.map(lambda s: _fetch_etf_kline(s, 70), etf_syms + ["sh000905"]):
            if pts:
                klines[sym] = pts

    c500_pts = klines.get("sh000905")
    c500_r5 = c500_r20 = 0.0
    if c500_pts and len(c500_pts) >= 21:
        c500_c = np.array([p[4] for p in c500_pts], dtype=np.float64)
        c500_r5 = float((c500_c[-1] / c500_c[-6] - 1.0) * 100.0)
        c500_r20 = float((c500_c[-1] / c500_c[-21] - 1.0) * 100.0)

    rows = []
    for sym, sec_name, group in SECTOR_ETFS:
        pts = klines.get(sym)
        q = quotes.get(sym, {})
        if not pts or len(pts) < 22:
            continue
        arr = np.array([[p[1], p[2], p[3], p[4], p[5]] for p in pts], dtype=np.float64)
        C, V = arr[:, 3], arr[:, 4]
        cl = float(C[-1])
        pc = float(C[-2])
        chg = float((cl / pc - 1.0) * 100.0)
        ma5 = float(C[-5:].mean())
        ma10 = float(C[-10:].mean())
        ma20 = float(C[-20:].mean())
        r3 = float((cl / C[-4] - 1.0) * 100.0)
        r5 = float((cl / C[-6] - 1.0) * 100.0)
        r20 = float((cl / C[-21] - 1.0) * 100.0)
        r60 = float((cl / C[0] - 1.0) * 100.0)

        # Count how many days in last 10 sessions closed below MA20 (persistence of weakness)
        weak_days_10 = 0
        for k in range(max(20, len(C) - 10), len(C)):
            if C[k] < C[k - 19:k + 1].mean():
                weak_days_10 += 1

        # RSI(6)
        diff = C[1:] - C[:-1]
        g = np.maximum(diff[-6:], 0.0).mean()
        l = np.maximum(-diff[-6:], 0.0).mean()
        rsi6 = float(100.0 - 100.0 / (1.0 + g / (l + 1e-9)))

        # Volume shrink vs 10-day peak volume
        vol_shrink = float(V[-1] / (np.max(V[-10:]) + 1e-9))

        # Relative strength vs CSI 500
        rs5 = r5 - c500_r5
        rs20 = r20 - c500_r20
        strength_score = round(0.45 * rs5 + 0.55 * rs20, 2)

        # Classify sector regime with explicit focus on "弱势多日" (exclude sectors already surging >10% in 5d)
        is_weak_multi_day = (
            (r20 <= -2.0)
            and (r5 <= 10.0)
            and (weak_days_10 >= 6 or r20 <= -4.0)
            and sec_name != "红利低波"
        )
        # Turnaround / stabilization signal (not catching falling knives!)
        turnaround_signals = []
        if chg >= 0.0:
            turnaround_signals.append(f"今日逆市/收红({chg:+.2f}%)")
        if cl >= ma5 * 0.995:
            turnaround_signals.append("站回MA5短均线")
        if vol_shrink <= 0.65:
            turnaround_signals.append(f"缩量抛压衰竭(量比{vol_shrink:.2f})")
        if rsi6 <= 38.0 and chg > -0.5:
            turnaround_signals.append(f"RSI6={rsi6:.0f}低位企稳")

        if is_weak_multi_day:
            if len(turnaround_signals) >= 2:
                regime = "弱势多日·拐点潜伏"
                focus_level = "HIGH"
                action_hint = "重点关注！长期弱势后已现企稳/缩量信号，可配1个高低切潜伏槽位"
            else:
                regime = "弱势多日·筑底观察"
                focus_level = "WATCH"
                action_hint = "重点跟踪！已连续弱势多日，等待站回MA5或缩量止跌阳线再出手"
        elif cl > ma20 and strength_score >= 3.0:
            regime = "主升强势"
            focus_level = "STRONG"
            action_hint = "当前领涨主线，优选趋势中军（注意防5日暴涨透支）"
        elif sec_name == "红利低波":
            regime = "低波压舱石"
            focus_level = "DEFENSE"
            action_hint = "低波动防御底仓，适合配1个槽位平滑组合回撤"
        else:
            regime = "震荡轮动"
            focus_level = "NORMAL"
            action_hint = "常规轮动跟踪"

        rows.append({
            "symbol": sym,
            "code": sym[2:],
            "sector": sec_name,
            "group": group,
            "price": round(cl, 3),
            "chg_pct": round(chg, 2),
            "r3_pct": round(r3, 2),
            "r5_pct": round(r5, 2),
            "r20_pct": round(r20, 2),
            "r60_pct": round(r60, 2),
            "weak_days_10": weak_days_10,
            "rsi6": round(rsi6, 1),
            "vol_shrink": round(vol_shrink, 2),
            "strength_score": strength_score,
            "regime": regime,
            "focus_level": focus_level,
            "turnaround_signals": turnaround_signals,
            "action_hint": action_hint,
        })

    rows.sort(key=lambda x: x["strength_score"], reverse=True)
    weak_focus = [r for r in rows if r["focus_level"] in ("HIGH", "WATCH")]
    weak_focus.sort(key=lambda x: (0 if x["focus_level"] == "HIGH" else 1, x["r20_pct"]))
    strong_sectors = [r["sector"] for r in rows if r["focus_level"] == "STRONG"]

    return {
        "updated_at": pt.now_cn().strftime("%Y-%m-%d %H:%M:%S"),
        "csi500_r5_pct": round(c500_r5, 2),
        "csi500_r20_pct": round(c500_r20, 2),
        "strong_sectors": strong_sectors,
        "weak_focus": weak_focus,
        "all_sectors": rows,
    }
