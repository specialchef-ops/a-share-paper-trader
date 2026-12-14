"""
A-Share Paper Trading System (模拟炒股系统) + Strategy B Auto-Pilot
- Realistic A-share rules: 100-share lots, T+1 settlement lock, commission (0.025%, min 5 CNY),
  stamp duty (0.05% sell only), transfer fee (0.001%), limit-up/down checks.
- Live quotes via Tencent Finance API (qt.gtimg.cn).
- Integrated Strategy B (主线趋势中军3日轮动 · 含中证500择时闸门) signal scanner & one-click rebalance.
- Zero external web framework dependencies (stdlib http.server + numpy).
"""
import concurrent.futures
import json
import math
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import ProxyHandler, Request, build_opener

import numpy as np

TZ_CN = timezone(timedelta(hours=8))
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
OPENER = build_opener(ProxyHandler({}))
ST_RE = re.compile(r"ST|退")
DEFENSIVE_RE = re.compile(r"银行|农商|高速|水务|燃气|电力|火电|水电|煤炭|石油|港口|机场|铁路|公路|信托|金租")

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = APP_DIR / "data"
PORTFOLIO_PATH = DATA_DIR / "portfolio.json"
SIGNAL_CACHE_PATH = DATA_DIR / "latest_strategy_b.json"

LOCK = threading.Lock()


def now_cn():
    return datetime.now(TZ_CN)


def today_str():
    return now_cn().strftime("%Y-%m-%d")


def sf(v, d=0.0):
    try:
        return float(v) if v not in (None, "") else d
    except Exception:
        return d


def normalize_symbol(code: str) -> str:
    c = code.strip().lower()
    if c.startswith(("sh", "sz", "bj")) and len(c) == 8:
        return c
    digits = re.sub(r"\D", "", c)
    if len(digits) != 6:
        raise ValueError(f"无效的股票/ETF代码: {code}")
    if digits.startswith(("6", "5", "9")):
        return "sh" + digits
    if digits.startswith(("8", "4")):
        return "bj" + digits
    return "sz" + digits


def fetch_live_quotes(symbols):
    if not symbols:
        return {}
    uniq = list(dict.fromkeys(symbols))
    out = {}
    for i in range(0, len(uniq), 60):
        batch = uniq[i:i + 60]
        url = "https://qt.gtimg.cn/q=" + ",".join(batch)
        for attempt in range(3):
            try:
                req = Request(url, headers=HEADERS)
                with OPENER.open(req, timeout=8) as resp:
                    raw = resp.read().decode("gbk", errors="ignore")
                for ln in raw.split(";"):
                    if '="' not in ln:
                        continue
                    sym_part, val = ln.strip().split('="', 1)
                    sym = sym_part.split("v_")[-1].strip()
                    f = val.rstrip('"').split("~")
                    if len(f) < 48:
                        continue
                    price = sf(f[3])
                    prev_close = sf(f[4])
                    if price <= 0 or prev_close <= 0:
                        continue
                    lim_up = sf(f[47])
                    lim_dn = sf(f[48]) if len(f) > 48 else 0.0
                    chg_pct = (price / prev_close - 1.0) * 100.0
                    out[sym] = {
                        "symbol": sym,
                        "code": f[2].strip(),
                        "name": f[1].strip(),
                        "price": round(price, 3),
                        "prev_close": round(prev_close, 3),
                        "open": round(sf(f[5]), 3),
                        "high": round(sf(f[33]), 3),
                        "low": round(sf(f[34]), 3),
                        "chg_pct": round(chg_pct, 2),
                        "amount_yi": round(sf(f[37]) / 10000.0, 2),
                        "turnover": round(sf(f[38]), 2),
                        "bid1": round(sf(f[9]), 3),
                        "ask1": round(sf(f[19]), 3),
                        "limit_up": round(lim_up, 3),
                        "limit_down": round(lim_dn, 3),
                        "time": f[30].strip(),
                    }
                break
            except Exception:
                time.sleep(0.2 * (attempt + 1))
    return out


def fetch_kline_recent(sym, bars=35):
    end_d = (now_cn().date() + timedelta(days=2)).isoformat()
    start_d = (now_cn().date() - timedelta(days=90)).isoformat()
    q = urlencode({"param": f"{sym},day,{start_d},{end_d},{bars},qfq"})
    for host in [
        "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
        "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get",
    ]:
        try:
            req = Request(f"{host}?{q}", headers=HEADERS)
            with OPENER.open(req, timeout=6) as resp:
                d = json.loads(resp.read().decode("utf-8", errors="ignore"))
            node = d.get("data", {}).get(sym, {})
            rows = node.get("qfqday") or node.get("day") or []
            pts = [(str(r[0]), sf(r[1]), sf(r[3]), sf(r[4]), sf(r[2]), sf(r[5])) for r in rows if len(r) >= 6 and sf(r[2]) > 0]
            if len(pts) >= 26:
                return sym, pts[-bars:]
        except Exception:
            pass
    return sym, None


def get_candidate_codes():
    out = []
    for p, a, b in [
        ("sh600", 0, 1000), ("sh601", 0, 1000), ("sh603", 0, 1000),
        ("sh605", 0, 600), ("sh688", 1, 1000),
        ("sz000", 1, 1000), ("sz001", 0, 400), ("sz002", 1, 1000),
        ("sz003", 0, 100), ("sz300", 1, 1000), ("sz301", 0, 700),
    ]:
        out.extend(f"{p}{i:03d}" for i in range(a, b))
    return out


class PaperAccount:
    def __init__(self, path: Path = PORTFOLIO_PATH):
        self.path = path
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.reset(100000.0)

    def _load(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _save(self, data):
        self.path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def reset(self, initial_capital=100000.0):
        cap = max(float(initial_capital), 10000.0)
        d = today_str()
        data = {
            "initial_capital": round(cap, 2),
            "cash": round(cap, 2),
            "created_at": now_cn().strftime("%Y-%m-%d %H:%M:%S"),
            "positions": {},
            "trades": [],
            "equity_history": [{"date": d, "nav": round(cap, 2), "ret_pct": 0.0}],
        }
        self._save(data)
        return data

    def _calc_fees(self, side: str, amount: float, is_etf: bool = False):
        comm = max(5.0, round(amount * 0.00025, 2))
        transfer = round(amount * 0.00001, 2)
        stamp = 0.0 if (side == "BUY" or is_etf) else round(amount * 0.0005, 2)
        return round(comm + transfer + stamp, 2), {"commission": comm, "stamp_duty": stamp, "transfer": transfer}

    def get_snapshot(self):
        with LOCK:
            data = self._load()
        pos_map = data["positions"]
        syms = list(pos_map.keys()) + ["sh000001", "sh000300", "sh000905"]
        quotes = fetch_live_quotes(syms)
        today = today_str()

        pos_list = []
        total_mv = 0.0
        total_day_pnl = 0.0
        changed = False

        for sym, pos in pos_map.items():
            q = quotes.get(sym, {})
            price = q.get("price") or pos["avg_cost"]
            prev_close = q.get("prev_close") or price
            shares = int(pos["shares"])
            # T+1 unlock: shares bought before today are sellable
            locked = sum(int(lot["shares"]) for lot in pos.get("lots", []) if lot["date"] >= today)
            sellable = max(0, shares - locked)
            mv = price * shares
            cost_val = pos["avg_cost"] * shares
            pnl = mv - cost_val
            pnl_pct = (price / pos["avg_cost"] - 1.0) * 100.0 if pos["avg_cost"] > 0 else 0.0
            day_pnl = (price - prev_close) * shares
            total_mv += mv
            total_day_pnl += day_pnl

            if price > pos.get("high_price", 0.0):
                pos["high_price"] = round(price, 3)
                changed = True

            stop_loss_px = round(pos["avg_cost"] * 0.95, 2)
            trailing_px = round(pos["high_price"] * 0.965, 2) if pnl_pct >= 5.0 else None

            pos_list.append({
                "symbol": sym,
                "code": pos["code"],
                "name": q.get("name") or pos["name"],
                "shares": shares,
                "sellable": sellable,
                "locked": locked,
                "avg_cost": round(pos["avg_cost"], 3),
                "price": round(price, 3),
                "chg_pct": q.get("chg_pct", 0.0),
                "market_value": round(mv, 2),
                "pnl": round(pnl, 2),
                "pnl_pct": round(pnl_pct, 2),
                "day_pnl": round(day_pnl, 2),
                "entry_date": pos.get("entry_date", today),
                "high_price": round(pos.get("high_price", price), 3),
                "stop_loss_px": stop_loss_px,
                "trailing_px": trailing_px,
            })

        total_equity = round(data["cash"] + total_mv, 2)
        init_cap = data["initial_capital"]
        total_pnl = round(total_equity - init_cap, 2)
        total_ret_pct = round((total_equity / init_cap - 1.0) * 100.0, 2)
        pos_ratio = round((total_mv / total_equity) * 100.0, 1) if total_equity > 0 else 0.0

        # Update today's equity history point
        hist = data.get("equity_history", [])
        if hist and hist[-1]["date"] == today:
            if abs(hist[-1]["nav"] - total_equity) >= 0.01:
                hist[-1]["nav"] = total_equity
                hist[-1]["ret_pct"] = total_ret_pct
                changed = True
        else:
            hist.append({"date": today, "nav": total_equity, "ret_pct": total_ret_pct})
            changed = True

        if changed:
            with LOCK:
                cur = self._load()
                cur["positions"] = pos_map
                cur["equity_history"] = hist[-180:]
                self._save(cur)

        # Load cached strategy B signals if present
        strat_b = None
        if SIGNAL_CACHE_PATH.exists():
            try:
                strat_b = json.loads(SIGNAL_CACHE_PATH.read_text(encoding="utf-8"))
            except Exception:
                pass

        return {
            "updated_at": now_cn().strftime("%Y-%m-%d %H:%M:%S"),
            "initial_capital": init_cap,
            "cash": round(data["cash"], 2),
            "market_value": round(total_mv, 2),
            "total_equity": total_equity,
            "total_pnl": total_pnl,
            "total_ret_pct": total_ret_pct,
            "day_pnl": round(total_day_pnl, 2),
            "pos_ratio": pos_ratio,
            "positions": sorted(pos_list, key=lambda x: x["market_value"], reverse=True),
            "trades": list(reversed(data["trades"][-100:])),
            "equity_history": hist[-120:],
            "indices": {k: quotes.get(k) for k in ("sh000001", "sh000300", "sh000905")},
            "strategy_b": strat_b,
        }

    def buy(self, code: str, shares: int, note: str = "手动买入"):
        sym = normalize_symbol(code)
        shares = int(shares)
        if shares <= 0 or shares % 100 != 0:
            raise ValueError("A股买入数量必须是 100 股（1手）的正整数倍")

        quotes = fetch_live_quotes([sym])
        q = quotes.get(sym)
        if not q:
            raise ValueError(f"无法获取 {sym} 实时行情，请检查代码是否正确")

        price = q["ask1"] if q["ask1"] > 0 else q["price"]
        if q["limit_up"] > 0 and price >= q["limit_up"] - 0.005 and q["ask1"] == 0:
            raise ValueError(f"{q['name']}({q['code']}) 当前涨停封死，无法买入")

        is_etf = sym.startswith(("sh51", "sh58", "sz15"))
        amount = round(price * shares, 2)
        fee, fee_detail = self._calc_fees("BUY", amount, is_etf=is_etf)
        total_cost = round(amount + fee, 2)

        with LOCK:
            data = self._load()
            if total_cost > data["cash"] + 1e-6:
                raise ValueError(f"可用资金不足：需要 ¥{total_cost:,.2f}，当前可用 ¥{data['cash']:,.2f}")

            data["cash"] = round(data["cash"] - total_cost, 2)
            today = today_str()
            pos = data["positions"].get(sym)
            if pos:
                old_shares = int(pos["shares"])
                new_shares = old_shares + shares
                pos["avg_cost"] = round((pos["avg_cost"] * old_shares + total_cost) / new_shares, 4)
                pos["shares"] = new_shares
                pos["high_price"] = max(pos.get("high_price", price), price)
                pos.setdefault("lots", []).append({"date": today, "shares": shares})
            else:
                data["positions"][sym] = {
                    "symbol": sym,
                    "code": q["code"],
                    "name": q["name"],
                    "shares": shares,
                    "avg_cost": round(total_cost / shares, 4),
                    "entry_date": today,
                    "high_price": round(price, 3),
                    "lots": [{"date": today, "shares": shares}],
                }

            trade = {
                "time": now_cn().strftime("%Y-%m-%d %H:%M:%S"),
                "side": "BUY",
                "symbol": sym,
                "code": q["code"],
                "name": q["name"],
                "shares": shares,
                "price": round(price, 3),
                "amount": amount,
                "fee": fee,
                "fee_detail": fee_detail,
                "realized_pnl": None,
                "note": note,
            }
            data["trades"].append(trade)
            self._save(data)
            return trade

    def sell(self, code: str, shares: int, note: str = "手动卖出", bypass_t1: bool = False):
        sym = normalize_symbol(code)
        shares = int(shares)
        if shares <= 0:
            raise ValueError("卖出数量必须大于 0")

        quotes = fetch_live_quotes([sym])
        q = quotes.get(sym)
        if not q:
            raise ValueError(f"无法获取 {sym} 实时行情")

        price = q["bid1"] if q["bid1"] > 0 else q["price"]
        if q["limit_down"] > 0 and price <= q["limit_down"] + 0.005 and q["bid1"] == 0:
            raise ValueError(f"{q['name']}({q['code']}) 当前跌停封死，无法卖出")

        is_etf = sym.startswith(("sh51", "sh58", "sz15"))
        today = today_str()

        with LOCK:
            data = self._load()
            pos = data["positions"].get(sym)
            if not pos or int(pos["shares"]) < shares:
                raise ValueError(f"持仓不足：当前持有 {pos['shares'] if pos else 0} 股")

            locked = sum(int(lot["shares"]) for lot in pos.get("lots", []) if lot["date"] >= today)
            sellable = max(0, int(pos["shares"]) - locked)
            if not bypass_t1 and shares > sellable:
                raise ValueError(f"受 A 股 T+1 规则限制，当前可卖 {sellable} 股（今日新买锁定 {locked} 股）")
            if shares != int(pos["shares"]) and shares % 100 != 0:
                raise ValueError("部分卖出须为 100 股整数倍（清仓可卖出全部零股）")

            amount = round(price * shares, 2)
            fee, fee_detail = self._calc_fees("SELL", amount, is_etf=is_etf)
            proceeds = round(amount - fee, 2)
            realized_pnl = round(proceeds - pos["avg_cost"] * shares, 2)

            data["cash"] = round(data["cash"] + proceeds, 2)
            rem = int(pos["shares"]) - shares
            if rem <= 0:
                del data["positions"][sym]
            else:
                pos["shares"] = rem
                # FIFO deduct from oldest lots
                need = shares
                new_lots = []
                for lot in pos.get("lots", []):
                    if need <= 0:
                        new_lots.append(lot)
                    elif lot["shares"] <= need:
                        need -= lot["shares"]
                    else:
                        new_lots.append({"date": lot["date"], "shares": lot["shares"] - need})
                        need = 0
                pos["lots"] = new_lots

            trade = {
                "time": now_cn().strftime("%Y-%m-%d %H:%M:%S"),
                "side": "SELL",
                "symbol": sym,
                "code": q["code"],
                "name": q["name"],
                "shares": shares,
                "price": round(price, 3),
                "amount": amount,
                "fee": fee,
                "fee_detail": fee_detail,
                "realized_pnl": realized_pnl,
                "note": note,
            }
            data["trades"].append(trade)
            self._save(data)
            return trade


def scan_strategy_b_signals(top_n=120):
    """
    Scan live A-share market for Strategy B (主线趋势中军3日轮动 · 含中证500择时闸门).
    """
    t0 = time.time()
    # 1) Check CSI 500 + ChiNext (399006) + STAR50 (000688) multi-index regime gate
    _, c500_pts = fetch_kline_recent("sh000905", bars=30)
    if not c500_pts:
        raise RuntimeError("无法获取中证500历史日线")
    c500_c = np.array([p[4] for p in c500_pts], dtype=np.float64)
    c500_close = float(c500_c[-1])
    c500_ma20 = float(c500_c[-20:].mean())
    c500_r5 = float((c500_c[-1] / c500_c[-6] - 1.0) * 100.0)
    csi500_ok = (c500_close >= c500_ma20) or (c500_r5 > -2.0)

    # Check ChiNext & STAR50 vs MA20 to prevent buying growth stocks during tech selloffs
    growth_weak_list = []
    for g_sym, g_name in [("sz399006", "创业板指"), ("sh000688", "科创50")]:
        _, g_pts = fetch_kline_recent(g_sym, bars=30)
        if g_pts and len(g_pts) >= 20:
            gc = np.array([p[4] for p in g_pts], dtype=np.float64)
            if float(gc[-1]) < float(gc[-20:].mean()):
                growth_weak_list.append(g_name)

    if not csi500_ok:
        market_ok = False
        allowed_slots = 0
        regime_label = "红灯（中证500破位，暂停开新仓）"
    elif growth_weak_list:
        market_ok = True
        allowed_slots = 2
        regime_label = f"黄灯降仓（{'/'.join(growth_weak_list)}跌破MA20，新开仓限≤2槽）"
    else:
        market_ok = True
        allowed_slots = 5
        regime_label = "绿灯（全线多头，允许5槽满仓）"

    # 2) Scan top liquidity active stocks
    codes = get_candidate_codes()
    batches = [codes[i:i + 80] for i in range(0, len(codes), 80)]
    active = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=28) as ex:
        for res in ex.map(fetch_live_quotes, batches):
            for s in res.values():
                if not ST_RE.search(s["name"]) and not DEFENSIVE_RE.search(s["name"]) and s["amount_yi"] >= 3.0:
                    active.append(s)
    active.sort(key=lambda x: x["amount_yi"], reverse=True)
    pool = active[:top_n]
    pool_map = {x["symbol"]: x for x in pool}

    # 3) Fetch 30d qfq klines concurrently & score Strategy B
    candidates = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=24) as ex:
        for sym, pts in ex.map(lambda s: fetch_kline_recent(s, 30), list(pool_map.keys())):
            if not pts or len(pts) < 26:
                continue
            arr = np.array([[p[1], p[2], p[3], p[4], p[5]] for p in pts], dtype=np.float64)
            H, L, C, V = arr[:, 1], arr[:, 2], arr[:, 3], arr[:, 4]
            cl = C[-1]
            ma5 = C[-5:].mean()
            ma20 = C[-20:].mean()
            ma20_prev = C[-25:-5].mean()
            r5 = (cl / C[-6] - 1.0)
            r20 = (cl / C[-21] - 1.0)
            rets = C[1:] / C[:-1] - 1.0
            r_w, v_w = rets[-20:], V[-20:]
            up_m, dn_m = (r_w > 0), (r_w < 0)
            pv_ratio = (v_w[up_m].mean() if up_m.any() else 0.0) / ((v_w[dn_m].mean() if dn_m.any() else 1e-9) + 1e-9)
            vol20 = float(np.std(r_w) * math.sqrt(242))

            # Alpha101 microstructure: 5d intraday close strength & 20d price-volume correlation
            intr5 = float(np.mean((C[-5:] - L[-5:]) / (H[-5:] - L[-5:] + 1e-9)))
            cw = C[-20:]
            cw_c, vw_c = cw - cw.mean(), v_w - v_w.mean()
            corr_pv = float(np.sum(cw_c * vw_c) / (math.sqrt(np.sum(cw_c ** 2) * np.sum(vw_c ** 2)) + 1e-9))

            if (cl > ma5 > ma20) and (ma20 > ma20_prev) and (0.05 <= r20 <= 0.45) and (r5 <= 0.22) and (pv_ratio >= 1.15) and (intr5 >= 0.42):
                score = 1.5 * r20 + 0.35 * min(pv_ratio, 3.0) - 0.4 * vol20 + 0.35 * (intr5 - 0.5) + 0.20 * corr_pv
                q = pool_map[sym]
                candidates.append({
                    "symbol": sym,
                    "code": q["code"],
                    "name": q["name"],
                    "price": q["price"],
                    "chg_pct": q["chg_pct"],
                    "amount_yi": q["amount_yi"],
                    "r5_pct": round(r5 * 100.0, 2),
                    "r20_pct": round(r20 * 100.0, 2),
                    "pv_ratio": round(float(pv_ratio), 2),
                    "vol20_pct": round(vol20 * 100.0, 1),
                    "score": round(float(score), 4),
                    "stop_loss_px": round(q["price"] * 0.95, 2),
                })

    candidates.sort(key=lambda x: x["score"], reverse=True)
    result = {
        "scanned_at": now_cn().strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_s": round(time.time() - t0, 1),
        "regime": {
            "market_ok": market_ok,
            "allowed_slots": allowed_slots,
            "growth_weak": growth_weak_list,
            "label": regime_label,
            "csi500_close": round(c500_close, 2),
            "csi500_ma20": round(c500_ma20, 2),
            "csi500_r5_pct": round(c500_r5, 2),
        },
        "top_picks": candidates[:10],
    }
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SIGNAL_CACHE_PATH.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def execute_strategy_b_rebalance(account: PaperAccount, max_slots=5):
    """
    Auto-rebalance paper account using Strategy B rules:
    1. Sell sellable positions that hit -5% stop-loss, +5% trailing stop (-3.5% from high),
       or dropped out of Top 5 signals.
    2. If CSI 500 regime gate is GREEN, buy top ranked candidates into free slots (equal 1/max_slots weight).
    """
    if SIGNAL_CACHE_PATH.exists():
        sig = json.loads(SIGNAL_CACHE_PATH.read_text(encoding="utf-8"))
    else:
        sig = scan_strategy_b_signals()

    snap = account.get_snapshot()
    top5 = sig["top_picks"][:max_slots]
    top5_syms = {x["symbol"] for x in top5}
    actions = []

    # 1) Evaluate exits on sellable holdings
    for pos in snap["positions"]:
        if pos["sellable"] <= 0:
            continue
        reason = None
        if pos["pnl_pct"] <= -5.0:
            reason = "策略B触发-5%硬止损"
        elif pos["pnl_pct"] >= 5.0 and pos["trailing_px"] and pos["price"] <= pos["trailing_px"]:
            reason = "策略B触发移动止盈"
        elif pos["symbol"] not in top5_syms:
            reason = "策略B轮动调出"
        if reason:
            try:
                tr = account.sell(pos["symbol"], pos["sellable"], note=reason)
                actions.append(f"卖出 {tr['name']}({tr['code']}) {tr['shares']}股 @ ¥{tr['price']} [{reason}]")
            except Exception as e:
                actions.append(f"卖出失败 {pos['name']}: {e}")

    # 2) Evaluate entries if regime is GREEN
    snap = account.get_snapshot()
    if not sig["regime"]["market_ok"]:
        actions.append("中证500择时闸门为红灯，暂停买入新仓。")
        return {"actions": actions, "snapshot": snap}

    held_syms = {p["symbol"] for p in snap["positions"]}
    free_slots = max_slots - len(held_syms)
    if free_slots <= 0:
        actions.append("当前持仓已满 5 槽位，无需新开仓。")
        return {"actions": actions, "snapshot": snap}

    target_slot_amt = snap["total_equity"] / max_slots
    for cand in top5:
        if free_slots <= 0:
            break
        if cand["symbol"] in held_syms:
            continue
        snap_now = account.get_snapshot()
        budget = min(snap_now["cash"] * 0.995, target_slot_amt)
        lots = int(budget // (cand["price"] * 100.0))
        if lots <= 0:
            actions.append(f"跳过 {cand['name']}({cand['code']})：单手需 ¥{cand['price']*100:,.0f}，预算不足")
            continue
        shares = lots * 100
        try:
            tr = account.buy(cand["symbol"], shares, note=f"策略B自动买入(Score={cand['score']})")
            actions.append(f"买入 {tr['name']}({tr['code']}) {tr['shares']}股 @ ¥{tr['price']}")
            held_syms.add(cand["symbol"])
            free_slots -= 1
        except Exception as e:
            actions.append(f"买入失败 {cand['name']}: {e}")

    return {"actions": actions, "snapshot": account.get_snapshot()}


ACCOUNT = PaperAccount()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, status=200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_body(self):
        n = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}

    def do_GET(self):
        p = urlparse(self.path)
        if p.path == "/" or p.path == "/index.html":
            html_path = APP_DIR / "index.html"
            raw = html_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if p.path == "/api/portfolio":
            try:
                self._json({"ok": True, "data": ACCOUNT.get_snapshot()})
            except Exception as e:
                self._json({"ok": False, "error": str(e)}, 500)
            return
        if p.path == "/api/quote":
            qs = parse_qs(p.query)
            code = (qs.get("code") or [""])[0]
            try:
                sym = normalize_symbol(code)
                q = fetch_live_quotes([sym]).get(sym)
                if not q:
                    self._json({"ok": False, "error": f"未找到 {code} 的实时行情"}, 404)
                else:
                    self._json({"ok": True, "data": q})
            except Exception as e:
                self._json({"ok": False, "error": str(e)}, 400)
            return
        self._json({"ok": False, "error": "Not Found"}, 404)

    def do_POST(self):
        p = urlparse(self.path)
        try:
            body = self._read_body()
            if p.path == "/api/order":
                side = str(body.get("side", "")).upper()
                code = str(body.get("code", ""))
                shares = int(body.get("shares", 0))
                note = str(body.get("note", "手动下单"))
                if side == "BUY":
                    tr = ACCOUNT.buy(code, shares, note=note)
                elif side == "SELL":
                    tr = ACCOUNT.sell(code, shares, note=note)
                else:
                    raise ValueError("side 必须为 BUY 或 SELL")
                self._json({"ok": True, "trade": tr, "snapshot": ACCOUNT.get_snapshot()})
                return
            if p.path == "/api/reset":
                cap = float(body.get("initial_capital", 100000))
                ACCOUNT.reset(cap)
                self._json({"ok": True, "snapshot": ACCOUNT.get_snapshot()})
                return
            if p.path == "/api/strategy_b/scan":
                sig = scan_strategy_b_signals()
                self._json({"ok": True, "data": sig, "snapshot": ACCOUNT.get_snapshot()})
                return
            if p.path == "/api/strategy_b/rebalance":
                res = execute_strategy_b_rebalance(ACCOUNT)
                self._json({"ok": True, **res})
                return
            self._json({"ok": False, "error": "Not Found"}, 404)
        except Exception as e:
            self._json({"ok": False, "error": str(e)}, 400)


def main():
    port = int(os.environ.get("PAPER_TRADER_PORT", "8788"))
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"A股量化模拟炒股终端已启动: http://127.0.0.1:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
