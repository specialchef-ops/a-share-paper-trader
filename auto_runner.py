"""
Cloud Auto-Runner for A-Share Paper Trader (GitHub Actions + GitHub Pages)
- Checks if today is an A-share trading day (via sh000001 quote date)
- Modes:
  * auto: On trading days, runs Strategy B rebalance (if --rebalance) or mark-to-market update
  * rebalance: Scans Strategy B & executes auto-rebalance + generates static docs/index.html
  * mark_to_market: Refreshes quotes, updates equity curve & generates static docs/index.html
  * reset: Resets portfolio to --capital (default 100000) & generates static docs/index.html
"""
import argparse
import html
import json
from pathlib import Path

import paper_trader as pt

APP_DIR = Path(__file__).resolve().parent
DOCS_DIR = APP_DIR / "docs"
LOG_PATH = pt.DATA_DIR / "run_logs.json"


def is_trading_day_today():
    """Verify whether China A-share market traded today using sh000001 timestamp."""
    q = pt.fetch_live_quotes(["sh000001"]).get("sh000001")
    if not q or not q.get("time"):
        return False, "unknown"
    raw_t = q["time"]  # e.g. '20261202161419'
    q_date = f"{raw_t[:4]}-{raw_t[4:6]}-{raw_t[6:8]}" if len(raw_t) >= 8 else raw_t
    return (q_date == pt.today_str()), q_date


def append_run_log(entry):
    pt.DATA_DIR.mkdir(parents=True, exist_ok=True)
    logs = []
    if LOG_PATH.exists():
        try:
            logs = json.loads(LOG_PATH.read_text(encoding="utf-8"))
        except Exception:
            logs = []
    logs.append(entry)
    logs = logs[-60:]
    LOG_PATH.write_text(json.dumps(logs, ensure_ascii=False, indent=2), encoding="utf-8")
    return logs


def fmt_sign(v, suf=""):
    n = float(v or 0.0)
    return f"{'+' if n > 0 else ''}{n:.2f}{suf}"


def cls_sign(v):
    n = float(v or 0.0)
    return "up" if n > 0 else ("dn" if n < 0 else "")


def render_static_dashboard(snap, logs):
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    hist = snap.get("equity_history") or []
    # Build SVG equity curve
    svg_html = '<div class="empty">暂无净值曲线</div>'
    if hist:
        W, H, pad = 760, 150, 16
        vals = [x["nav"] for x in hist]
        min_v, max_v = min(vals) * 0.998, max(vals) * 1.002
        span = max(max_v - min_v, 1.0)
        pts = []
        for i, x in enumerate(hist):
            px = W / 2 if len(hist) == 1 else pad + (i / (len(hist) - 1)) * (W - 2 * pad)
            py = H - pad - ((x["nav"] - min_v) / span) * (H - 2 * pad)
            pts.append(f"{px:.1f},{py:.1f}")
        color = "#ff5a5f" if hist[-1]["ret_pct"] >= 0 else "#2bd576"
        circles = "".join(f'<circle cx="{p.split(",")[0]}" cy="{p.split(",")[1]}" r="3" fill="{color}" />' for p in pts)
        svg_html = (
            f'<svg viewBox="0 0 {W} {H}" width="100%" height="100%" preserveAspectRatio="none">'
            f'<polyline fill="none" stroke="{color}" stroke-width="2.4" points="{" ".join(pts)}" />'
            f"{circles}</svg>"
        )

    # Indices bar
    idx_names = [("sh000001", "上证指数"), ("sh000300", "沪深300"), ("sh000905", "中证500")]
    idx_html = ""
    for k, lbl in idx_names:
        q = (snap.get("indices") or {}).get(k)
        if q:
            idx_html += f'<span class="idx"><b>{lbl}</b> {q["price"]:.2f} <span class="{cls_sign(q["chg_pct"])}">{fmt_sign(q["chg_pct"], "%")}</span></span>'

    # Positions table
    pos_rows = ""
    if not snap["positions"]:
        pos_rows = '<tr><td colspan="9" class="empty">当前空仓（等待交易日定时策略B信号建仓）</td></tr>'
    else:
        for p in snap["positions"]:
            trail = f"<br/>盈 {p['trailing_px']}" if p.get("trailing_px") else ""
            lock_txt = f" (冻{p['locked']})" if p["locked"] > 0 else ""
            pos_rows += (
                f"<tr>"
                f"<td><code>{html.escape(p['code'])}</code></td>"
                f"<td><b>{html.escape(p['name'])}</b></td>"
                f"<td>{p['shares']} / {p['sellable']}{lock_txt}</td>"
                f"<td>{p['avg_cost']:.3f}</td>"
                f"<td><b>{p['price']:.3f}</b></td>"
                f"<td class='{cls_sign(p['chg_pct'])}'>{fmt_sign(p['chg_pct'], '%')}</td>"
                f"<td>¥{p['market_value']:,.2f}</td>"
                f"<td class='{cls_sign(p['pnl'])}'><b>{fmt_sign(p['pnl'])}</b><br/><span class='sub'>{fmt_sign(p['pnl_pct'], '%')}</span></td>"
                f"<td class='muted'>损 {p['stop_loss_px']}{trail}</td>"
                f"</tr>"
            )

    # Strategy B candidates
    sb = snap.get("strategy_b") or {}
    regime = sb.get("regime") or {}
    reg_ok = regime.get("market_ok", True)
    reg_pill = f'<span class="pill {"green" if reg_ok else "red"}">{html.escape(regime.get("label", "待扫描"))}</span>'
    reg_meta = (
        f"最近扫描：{html.escape(sb.get('scanned_at', '--'))} | 中证500：{regime.get('csi500_close', '--')} "
        f"(MA20: {regime.get('csi500_ma20', '--')} / 5日: {fmt_sign(regime.get('csi500_r5_pct', 0), '%')})"
        if sb else "尚无策略B扫描记录"
    )
    sb_rows = ""
    for x in (sb.get("top_picks") or [])[:8]:
        sb_rows += (
            f"<tr><td><code>{html.escape(x['code'])}</code></td><td><b>{html.escape(x['name'])}</b></td>"
            f"<td>{x['price']:.2f}</td><td class='{cls_sign(x['chg_pct'])}'>{fmt_sign(x['chg_pct'], '%')}</td>"
            f"<td class='up'>+{x['r20_pct']:.1f}%</td><td>{x['pv_ratio']}</td><td>{x['score']:.3f}</td><td>{x['stop_loss_px']}</td></tr>"
        )
    if not sb_rows:
        sb_rows = '<tr><td colspan="8" class="empty">暂无候选标的</td></tr>'

    # Trades table
    tr_rows = ""
    for t in (snap.get("trades") or [])[:50]:
        side_cn = "买入" if t["side"] == "BUY" else "卖出"
        side_cls = "up" if t["side"] == "BUY" else "dn"
        rp = "-" if t.get("realized_pnl") is None else f"<span class='{cls_sign(t['realized_pnl'])}'>{fmt_sign(t['realized_pnl'])}</span>"
        tr_rows += (
            f"<tr><td class='muted'>{html.escape(t['time'][5:])}</td>"
            f"<td class='{side_cls}'><b>{side_cn}</b></td>"
            f"<td><code>{html.escape(t['code'])}</code> {html.escape(t['name'])}</td>"
            f"<td>{t['shares']}</td><td>{t['price']:.3f}</td><td>¥{t['amount']:,.2f}</td>"
            f"<td class='muted'>¥{t['fee']:.2f}</td><td>{rp}</td>"
            f"<td class='muted'>{html.escape(t.get('note', ''))}</td></tr>"
        )
    if not tr_rows:
        tr_rows = '<tr><td colspan="9" class="empty">暂无历史成交</td></tr>'

    # Run logs
    log_rows = "".join(
        f"<li><span class='muted'>{html.escape(x['time'])}</span> · <b>{html.escape(x['mode'])}</b> · {html.escape(x['summary'])}</li>"
        for x in reversed(logs[-15:])
    )

    page = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>A股量化模拟实盘 · 云端全自动托管看板</title>
<style>
  :root {{ --bg:#0b0f17; --panel:#121826; --border:#243047; --text:#e6edf3; --muted:#8b9bb4; --up:#ff5a5f; --dn:#2bd576; --accent:#3b82f6; }}
  * {{ box-sizing:border-box; margin:0; padding:0; }}
  body {{ background:var(--bg); color:var(--text); font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif; font-size:13px; line-height:1.5; }}
  .wrap {{ max-width:1360px; margin:0 auto; padding:18px 20px 44px; }}
  header {{ display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; padding-bottom:14px; border-bottom:1px solid var(--border); margin-bottom:16px; }}
  h1 {{ font-size:19px; font-weight:700; }}
  .badge {{ font-size:11px; padding:2px 9px; border-radius:999px; background:rgba(59,130,246,0.16); color:#7db4ff; border:1px solid rgba(59,130,246,0.35); margin-left:8px; }}
  .indices {{ display:flex; gap:16px; flex-wrap:wrap; font-size:12px; color:var(--muted); }}
  .idx b {{ color:var(--text); }}
  .kpis {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(190px, 1fr)); gap:12px; margin-bottom:16px; }}
  .kpi {{ background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:14px 16px; }}
  .kpi .lbl {{ font-size:11px; color:var(--muted); margin-bottom:4px; }}
  .kpi .val {{ font-size:21px; font-weight:700; font-variant-numeric:tabular-nums; }}
  .kpi .sub {{ font-size:11px; color:var(--muted); margin-top:2px; }}
  .up {{ color:var(--up); }} .dn {{ color:var(--dn); }} .muted {{ color:var(--muted); }} .sub {{ font-size:11px; }}
  .card {{ background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:14px 16px; margin-bottom:16px; }}
  .card-hd {{ display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:10px; padding-bottom:8px; border-bottom:1px solid rgba(36,48,71,0.7); }}
  .card-hd h2 {{ font-size:14px; font-weight:700; }}
  table {{ width:100%; border-collapse:collapse; font-variant-numeric:tabular-nums; }}
  th, td {{ padding:8px; text-align:right; border-bottom:1px solid rgba(36,48,71,0.55); font-size:12px; }}
  th {{ color:var(--muted); font-size:11px; font-weight:600; }}
  th:first-child, td:first-child, th:nth-child(2), td:nth-child(2) {{ text-align:left; }}
  .chart {{ width:100%; height:160px; background:#0d1320; border:1px solid var(--border); border-radius:8px; padding:8px; }}
  .pill {{ display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:600; }}
  .pill.green {{ background:rgba(43,213,118,0.16); color:#5ce697; border:1px solid rgba(43,213,118,0.4); }}
  .pill.red {{ background:rgba(255,90,95,0.16); color:#ff8084; border:1px solid rgba(255,90,95,0.4); }}
  .empty {{ text-align:center; color:var(--muted); padding:18px 0; }}
  ul.logs {{ list-style:none; font-size:12px; display:flex; flex-direction:column; gap:6px; }}
  footer {{ margin-top:20px; font-size:11px; color:var(--muted); text-align:center; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div><h1>A股量化模拟实盘 · 云端全自动托管<span class="badge">GitHub Actions 自动运行</span></h1></div>
    <div class="indices">{idx_html}</div>
  </header>

  <section class="kpis">
    <div class="kpi"><div class="lbl">总资产 (CNY)</div><div class="val">¥{snap['total_equity']:,.2f}</div><div class="sub">初始本金 ¥{snap['initial_capital']:,.2f}</div></div>
    <div class="kpi"><div class="lbl">累计盈亏 / 收益率</div><div class="val {cls_sign(snap['total_pnl'])}">{fmt_sign(snap['total_pnl'])}</div><div class="sub">收益率 {fmt_sign(snap['total_ret_pct'], '%')}</div></div>
    <div class="kpi"><div class="lbl">当日浮动盈亏</div><div class="val {cls_sign(snap['day_pnl'])}">{fmt_sign(snap['day_pnl'])}</div><div class="sub">更新时间 {html.escape(snap['updated_at'])}</div></div>
    <div class="kpi"><div class="lbl">可用现金 / 持仓市值</div><div class="val">¥{snap['cash']:,.2f}</div><div class="sub">持仓市值 ¥{snap['market_value']:,.2f}（仓位 {snap['pos_ratio']:.1f}%）</div></div>
  </section>

  <div class="card">
    <div class="card-hd"><h2>当前持仓明细（严格遵循 T+1 / 100股一手 / 真实税费）</h2><span class="muted">策略B：最多5只等权 · -5%硬止损 · +5%后回撤3.5%移动止盈</span></div>
    <div style="overflow-x:auto"><table>
      <thead><tr><th>代码</th><th>名称</th><th>持仓/可卖</th><th>成本价</th><th>现价</th><th>今日</th><th>市值</th><th>浮动盈亏</th><th>风控参考</th></tr></thead>
      <tbody>{pos_rows}</tbody>
    </table></div>
  </div>

  <div class="card">
    <div class="card-hd"><h2>账户净值走势</h2><span class="muted">自动按交易日记录</span></div>
    <div class="chart">{svg_html}</div>
  </div>

  <div class="card">
    <div class="card-hd"><h2>策略 B 最新主线趋势中军候选池</h2>{reg_pill}</div>
    <div class="muted" style="font-size:12px;margin-bottom:8px">{reg_meta}</div>
    <div style="overflow-x:auto"><table>
      <thead><tr><th>代码</th><th>名称</th><th>现价</th><th>今日</th><th>20日涨幅</th><th>涨跌量比</th><th>综合得分</th><th>-5%止损位</th></tr></thead>
      <tbody>{sb_rows}</tbody>
    </table></div>
  </div>

  <div class="card">
    <div class="card-hd"><h2>历史成交流水（最近50笔）</h2><span class="muted">自动扣除万2.5佣金(最低5元) + 卖出万5印花税 + 过户费</span></div>
    <div style="overflow-x:auto"><table>
      <thead><tr><th>时间</th><th>方向</th><th>标的</th><th>股数</th><th>成交价</th><th>成交额</th><th>费用</th><th>已实现盈亏</th><th>备注</th></tr></thead>
      <tbody>{tr_rows}</tbody>
    </table></div>
  </div>

  <div class="card">
    <div class="card-hd"><h2>云端自动运行日志</h2><span class="muted">每个交易日 14:52 自动调仓 · 15:10 收盘记账</span></div>
    <ul class="logs">{log_rows or '<li class="muted">暂无运行日志</li>'}</ul>
  </div>

  <footer>风险提示：本页面为 A 股量化模拟盘自动运行结果，仅供策略研究与跟踪参考，不构成任何投资建议。</footer>
</div>
</body>
</html>"""
    (DOCS_DIR / "index.html").write_text(page, encoding="utf-8")
    return DOCS_DIR / "index.html"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["rebalance", "mark_to_market", "reset"], default="rebalance")
    parser.add_argument("--capital", type=float, default=100000.0)
    parser.add_argument("--force", action="store_true", help="Run even if today is not a trading day")
    args = parser.parse_args()

    acc = pt.PaperAccount()
    if args.mode == "reset":
        acc.reset(args.capital)
        snap = acc.get_snapshot()
        logs = append_run_log({"time": snap["updated_at"], "mode": "reset", "summary": f"重置初始本金为 ¥{args.capital:,.2f}"})
        out = render_static_dashboard(snap, logs)
        print(f"[RESET] 完成，静态看板已更新: {out}", flush=True)
        return

    traded_today, q_date = is_trading_day_today()
    if not traded_today and not args.force:
        print(f"[SKIP] 今日 ({pt.today_str()}) 非 A 股交易日（最新行情日期 {q_date}），跳过自动调仓。", flush=True)
        snap = acc.get_snapshot()
        logs = append_run_log({"time": snap["updated_at"], "mode": args.mode, "summary": f"非交易日(行情日 {q_date})，仅刷新静态页"})
        render_static_dashboard(snap, logs)
        return

    if args.mode == "rebalance":
        print("[1/3] 扫描策略 B 最新信号...", flush=True)
        sig = pt.scan_strategy_b_signals(top_n=120)
        print(f"[2/3] 执行策略 B 自动调仓 ({sig['regime']['label']})...", flush=True)
        res = pt.execute_strategy_b_rebalance(acc, max_slots=5)
        snap = res["snapshot"]
        summary = "；".join(res["actions"]) if res["actions"] else "无调仓动作"
        logs = append_run_log({"time": snap["updated_at"], "mode": "rebalance", "summary": summary})
        out = render_static_dashboard(snap, logs)
        print(f"[3/3] 调仓完成！总资产 ¥{snap['total_equity']:,.2f} ({fmt_sign(snap['total_ret_pct'], '%')})\n      动作: {summary}\n      看板: {out}", flush=True)
    else:
        snap = acc.get_snapshot()
        summary = f"收盘更新净值 ¥{snap['total_equity']:,.2f} ({fmt_sign(snap['total_ret_pct'], '%')}，当日 {fmt_sign(snap['day_pnl'])})"
        logs = append_run_log({"time": snap["updated_at"], "mode": "mark_to_market", "summary": summary})
        out = render_static_dashboard(snap, logs)
        print(f"[MARK] {summary}\n       看板: {out}", flush=True)


if __name__ == "__main__":
    main()
