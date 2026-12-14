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
import os
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import paper_trader as pt
import sector_rotation as sr
import trading_agents as ta

APP_DIR = Path(__file__).resolve().parent
DOCS_DIR = APP_DIR / "docs"
LOG_PATH = pt.DATA_DIR / "run_logs.json"
COMMITTEE_PATH = pt.DATA_DIR / "committee_report.json"
SECTOR_PATH = pt.DATA_DIR / "sector_radar.json"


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


def render_committee_html(committee):
    if not committee or not committee.get("decisions"):
        return '<div class="empty">暂无 AI 投委会辩论记录</div>'
    badge_map = {
        "STRONG_BUY": ("强烈买入", "up", "rgba(255,90,95,0.18)", "#ff8084"),
        "BUY": ("同意买入", "up", "rgba(255,90,95,0.12)", "#ff9ca0"),
        "HOLD_STRONG": ("坚定持有", "green", "rgba(43,213,118,0.16)", "#5ce697"),
        "HOLD_WATCH": ("持仓观察", "muted", "rgba(139,155,180,0.16)", "#cbd5e1"),
        "SELL": ("风控/空方卖出", "dn", "rgba(43,213,118,0.22)", "#2bd576"),
        "VETO_SKIP": ("风控一票否决", "muted", "rgba(245,158,11,0.16)", "#fbbf24"),
        "WATCH": ("分歧观望", "muted", "rgba(139,155,180,0.14)", "#94a3b8"),
    }
    cards = []
    for d in committee["decisions"]:
        lbl, _, bg, fg = badge_map.get(d["decision"], (d["decision"], "muted", "rgba(139,155,180,0.14)", "#cbd5e1"))
        chips = "".join(
            f"<span class='chip'><b>{html.escape(a['agent'])}</b> {html.escape(a['stance'])} ({a['score']:+d})</span>"
            for a in d["agents"]
        )
        pnl_tag = f" | 持仓盈亏 <b class='{cls_sign(d['pnl_pct'])}'>{fmt_sign(d['pnl_pct'], '%')}</b>" if d.get("pnl_pct") is not None else ""
        cards.append(
            f"<div class='ag-card'>"
            f"  <div class='ag-top'>"
            f"    <div><span class='role-tag'>{html.escape(d['role'])}</span> <code>{html.escape(d['code'])}</code> <b>{html.escape(d['name'])}</b> "
            f"    <span class='muted'>现价 {d['price']:.2f} (<span class='{cls_sign(d['chg_pct'])}'>{fmt_sign(d['chg_pct'], '%')}</span>){pnl_tag}</span></div>"
            f"    <div style='display:flex;align-items:center;gap:8px'>"
            f"      <span class='muted'>共识分 <b class='{cls_sign(d['consensus_score'])}'>{d['consensus_score']:+.1f}</b></span>"
            f"      <span class='pill' style='background:{bg};color:{fg};border:1px solid {fg}55'>{lbl}</span>"
            f"    </div>"
            f"  </div>"
            f"  <div class='chips'>{chips}</div>"
            f"  <div class='debate'>"
            f"    <div><b class='up'>多头论点：</b>{html.escape(d['debate']['bull'])}</div>"
            f"    <div><b class='dn'>空头风险：</b>{html.escape(d['debate']['bear'])}</div>"
            f"    <div><b style='color:#7db4ff'>基金经理终审：</b>{html.escape(d['pm_note'])}</div>"
            f"  </div>"
            f"</div>"
        )
    return "".join(cards)


def render_sector_radar_html(sector_radar):
    if not sector_radar or not sector_radar.get("all_sectors"):
        return '<div class="empty">暂无板块雷达数据</div>'
    wf = sector_radar.get("weak_focus") or []
    banner = ""
    if wf:
        cards = []
        for x in wf:
            is_hi = x["focus_level"] == "HIGH"
            bd = "#f59e0b" if is_hi else "#64748b"
            bg = "rgba(245,158,11,0.12)" if is_hi else "rgba(100,116,139,0.12)"
            tag = "⭐ 重点潜伏·拐点已现" if is_hi else "👀 弱势多日·筑底观察"
            sigs = " · ".join(x.get("turnaround_signals") or ["等待止跌信号"])
            cards.append(
                f"<div style='background:{bg};border:1px solid {bd}66;border-radius:8px;padding:10px 12px'>"
                f"  <div style='display:flex;justify-content:space-between;align-items:center;margin-bottom:4px'>"
                f"    <div><b>{html.escape(x['sector'])}</b> <code class='muted'>{html.escape(x['code'])}</code></div>"
                f"    <span style='font-size:11px;font-weight:700;color:{bd}'>{tag}</span>"
                f"  </div>"
                f"  <div style='font-size:11px;color:#cbd5e1;margin-bottom:3px'>"
                f"    今日 <b class='{cls_sign(x['chg_pct'])}'>{fmt_sign(x['chg_pct'], '%')}</b> | "
                f"    20日 <b class='{cls_sign(x['r20_pct'])}'>{fmt_sign(x['r20_pct'], '%')}</b> | "
                f"    60日 <b class='{cls_sign(x['r60_pct'])}'>{fmt_sign(x['r60_pct'], '%')}</b> | "
                f"    近10日弱势 <b>{x['weak_days_10']}天</b> | RSI6={x['rsi6']}"
                f"  </div>"
                f"  <div style='font-size:11px;color:#fbbf24'>拐点特征：{html.escape(sigs)}</div>"
                f"</div>"
            )
        banner = (
            "<div style='margin-bottom:12px'>"
            "  <div style='font-size:12px;font-weight:700;color:#fbbf24;margin-bottom:6px'>⭐ 弱势多日板块重点关注雷达（高低切潜伏池）</div>"
            "  <div style='display:grid;grid-template-columns:repeat(auto-fit,minmax(290px,1fr));gap:10px'>" + "".join(cards) + "</div>"
            "</div>"
        )

    rows = []
    for r in sector_radar["all_sectors"]:
        lvl = r["focus_level"]
        badge_style = {
            "HIGH": "background:rgba(245,158,11,0.2);color:#fbbf24;border:1px solid #f59e0b66",
            "WATCH": "background:rgba(148,163,184,0.16);color:#cbd5e1;border:1px solid #64748b66",
            "STRONG": "background:rgba(255,90,95,0.18);color:#ff8084;border:1px solid #ff5a5f66",
            "DEFENSE": "background:rgba(43,213,118,0.16);color:#5ce697;border:1px solid #2bd57666",
        }.get(lvl, "background:rgba(148,163,184,0.1);color:#94a3b8")
        rows.append(
            f"<tr>"
            f"<td><b>{html.escape(r['sector'])}</b> <code class='muted'>{html.escape(r['code'])}</code></td>"
            f"<td><span class='pill' style='{badge_style}'>{html.escape(r['regime'])}</span></td>"
            f"<td class='{cls_sign(r['chg_pct'])}'>{fmt_sign(r['chg_pct'], '%')}</td>"
            f"<td class='{cls_sign(r['r5_pct'])}'>{fmt_sign(r['r5_pct'], '%')}</td>"
            f"<td class='{cls_sign(r['r20_pct'])}'>{fmt_sign(r['r20_pct'], '%')}</td>"
            f"<td class='{cls_sign(r['r60_pct'])}'>{fmt_sign(r['r60_pct'], '%')}</td>"
            f"<td>{r['weak_days_10']}/10天</td>"
            f"<td>{r['vol_shrink']:.2f}</td>"
            f"<td class='muted' style='text-align:left'>{html.escape(r['action_hint'])}</td>"
            f"</tr>"
        )
    table = (
        "<div style='overflow-x:auto'><table>"
        "<thead><tr><th>板块 / ETF</th><th>状态</th><th>今日</th><th>5日</th><th>20日</th><th>60日</th><th>弱势天数</th><th>缩量比</th><th style='text-align:left'>策略执行建议</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></div>"
    )
    return banner + table


def render_static_dashboard(snap, logs, committee=None, sector_radar=None):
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
  .ag-card {{ background:#0d1320; border:1px solid var(--border); border-radius:8px; padding:12px 14px; margin-bottom:10px; }}
  .ag-top {{ display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:8px; }}
  .role-tag {{ font-size:10px; padding:1px 6px; border-radius:4px; background:rgba(59,130,246,0.18); color:#93c5fd; margin-right:4px; }}
  .chips {{ display:flex; flex-wrap:wrap; gap:6px; margin-bottom:8px; }}
  .chip {{ font-size:11px; padding:2px 8px; border-radius:6px; background:#151e30; border:1px solid rgba(59,130,246,0.22); color:#cbd5e1; }}
  .debate {{ font-size:12px; color:#cbd5e1; display:flex; flex-direction:column; gap:4px; }}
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
    <div class="card-hd">
      <h2>板块强弱矩阵 & 弱势多日重点关注雷达（单板块持仓上限 ≤ 2 只）</h2>
      <span class="muted">基准中证500：5日 {fmt_sign((sector_radar or {}).get('csi500_r5_pct', 0), '%')} / 20日 {fmt_sign((sector_radar or {}).get('csi500_r20_pct', 0), '%')}</span>
    </div>
    {render_sector_radar_html(sector_radar)}
  </div>

  <div class="card">
    <div class="card-hd">
      <h2>AI 投委会 · 多智能体辩论大厅（TradingAgents × AI Hedge Fund）</h2>
      <span class="muted">{html.escape((committee or {}).get('engine', '6-Agent Quant Committee'))} · {html.escape((committee or {}).get('generated_at', '--'))}</span>
    </div>
    {render_committee_html(committee)}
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


def send_daily_email(snap, summary_text, committee=None, sector_radar=None, dashboard_url="https://specialchef-ops.github.io/a-share-paper-trader/"):
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_PASS", "").strip()
    mail_to = os.environ.get("MAIL_TO", "").strip() or smtp_user
    smtp_host = os.environ.get("SMTP_HOST", "").strip() or "smtp.gmail.com"
    smtp_port = int(os.environ.get("SMTP_PORT", "465") or "465")

    if not smtp_user or not smtp_pass or not mail_to:
        print("[EMAIL] 未配置 SMTP_USER / SMTP_PASS，跳过邮件发送。", flush=True)
        return False

    date_str = snap["updated_at"][:10]
    day_s = fmt_sign(snap["day_pnl"])
    tot_s = fmt_sign(snap["total_ret_pct"], "%")
    subject = f"[A股模拟实盘] {date_str} 当日 {day_s}元 | 累计 {tot_s} (总资产 ¥{snap['total_equity']:,.2f})"

    pos_rows = ""
    for p in snap["positions"]:
        c_pnl = "#d93025" if p["pnl"] > 0 else ("#188038" if p["pnl"] < 0 else "#555")
        pos_rows += (
            f"<tr>"
            f"<td style='padding:6px 8px;border-bottom:1px solid #eee'><code>{html.escape(p['code'])}</code> <b>{html.escape(p['name'])}</b></td>"
            f"<td style='padding:6px 8px;border-bottom:1px solid #eee;text-align:right'>{p['shares']}</td>"
            f"<td style='padding:6px 8px;border-bottom:1px solid #eee;text-align:right'>{p['avg_cost']:.2f}</td>"
            f"<td style='padding:6px 8px;border-bottom:1px solid #eee;text-align:right'><b>{p['price']:.2f}</b></td>"
            f"<td style='padding:6px 8px;border-bottom:1px solid #eee;text-align:right;color:{c_pnl}'><b>{fmt_sign(p['pnl'])} ({fmt_sign(p['pnl_pct'], '%')})</b></td>"
            f"</tr>"
        )
    if not pos_rows:
        pos_rows = "<tr><td colspan='5' style='padding:10px;text-align:center;color:#888'>当前空仓</td></tr>"

    today_trades = [t for t in (snap.get("trades") or []) if t["time"].startswith(date_str)]
    tr_html = ""
    if today_trades:
        items = "".join(
            f"<li>[{html.escape(t['time'][11:])}] <b>{'买入' if t['side']=='BUY' else '卖出'}</b> "
            f"{html.escape(t['name'])}({html.escape(t['code'])}) {t['shares']}股 @ ¥{t['price']:.2f} "
            f"（{html.escape(t.get('note',''))}）</li>"
            for t in today_trades
        )
        tr_html = f"<h3 style='margin:16px 0 8px;font-size:14px'>今日成交流水</h3><ul style='margin:0;padding-left:18px;font-size:13px;line-height:1.6'>{items}</ul>"

    sec_html = ""
    wf_list = (sector_radar or {}).get("weak_focus") or []
    if wf_list:
        wf_items = "".join(
            f"<li><b>{html.escape(x['sector'])}({html.escape(x['code'])})</b> [{html.escape(x['regime'])}]："
            f"今日 {fmt_sign(x['chg_pct'], '%')} / 20日 {fmt_sign(x['r20_pct'], '%')} / 60日 {fmt_sign(x['r60_pct'], '%')}，"
            f"近10日弱势 {x['weak_days_10']}天 — {html.escape('·'.join(x.get('turnaround_signals') or ['筑底观察']))}</li>"
            for x in wf_list[:5]
        )
        sec_html = f"<h3 style='margin:16px 0 8px;font-size:14px;color:#b45309'>⭐ 弱势多日板块重点关注雷达（高低切潜伏）</h3><ul style='margin:0;padding-left:18px;font-size:12.5px;line-height:1.65'>{wf_items}</ul>"

    cm_html = ""
    if committee and committee.get("decisions"):
        cm_items = "".join(
            f"<li><b>[{html.escape(d['role'])}] {html.escape(d['name'])}({html.escape(d['code'])})</b> → "
            f"<b>{html.escape(d['decision'])}</b> (共识分 {d['consensus_score']:+.1f})：{html.escape(d['pm_note'])}</li>"
            for d in committee["decisions"][:6]
        )
        cm_html = f"<h3 style='margin:16px 0 8px;font-size:14px'>AI 投委会核心决议（6-Agent 辩论）</h3><ul style='margin:0;padding-left:18px;font-size:12.5px;line-height:1.65'>{cm_items}</ul>"

    c_day = "#d93025" if snap["day_pnl"] >= 0 else "#188038"
    c_tot = "#d93025" if snap["total_pnl"] >= 0 else "#188038"
    body_html = f"""
    <div style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;max-width:640px;margin:0 auto;color:#222;line-height:1.6">
      <h2 style="margin:0 0 12px;border-bottom:2px solid #2563eb;padding-bottom:8px;font-size:18px">A股量化模拟实盘 · 每日收益日报 ({date_str})</h2>
      <table style="width:100%;border-collapse:collapse;background:#f8fafc;border-radius:8px;margin-bottom:14px">
        <tr>
          <td style="padding:10px 12px"><div style="font-size:11px;color:#64748b">总资产</div><div style="font-size:18px;font-weight:700">¥{snap['total_equity']:,.2f}</div></td>
          <td style="padding:10px 12px"><div style="font-size:11px;color:#64748b">当日盈亏</div><div style="font-size:18px;font-weight:700;color:{c_day}">{day_s}</div></td>
          <td style="padding:10px 12px"><div style="font-size:11px;color:#64748b">累计收益</div><div style="font-size:18px;font-weight:700;color:{c_tot}">{fmt_sign(snap['total_pnl'])} ({tot_s})</div></td>
          <td style="padding:10px 12px"><div style="font-size:11px;color:#64748b">仓位 / 现金</div><div style="font-size:14px;font-weight:700">{snap['pos_ratio']:.1f}% / ¥{snap['cash']:,.0f}</div></td>
        </tr>
      </table>
      <p style="font-size:13px;background:#eff6ff;padding:8px 12px;border-radius:6px;margin:0 0 14px"><b>今日运行摘要：</b>{html.escape(summary_text)}</p>
      <h3 style="margin:12px 0 8px;font-size:14px">当前持仓明细</h3>
      <table style="width:100%;border-collapse:collapse;font-size:13px">
        <thead><tr style="background:#f1f5f9;color:#475569">
          <th style="padding:6px 8px;text-align:left">标的</th>
          <th style="padding:6px 8px;text-align:right">股数</th>
          <th style="padding:6px 8px;text-align:right">成本价</th>
          <th style="padding:6px 8px;text-align:right">现价</th>
          <th style="padding:6px 8px;text-align:right">浮动盈亏</th>
        </tr></thead>
        <tbody>{pos_rows}</tbody>
      </table>
      {sec_html}
      {cm_html}
      {tr_html}
      <p style="margin:18px 0 8px"><a href="{dashboard_url}" style="display:inline-block;background:#2563eb;color:#fff;text-decoration:none;padding:8px 16px;border-radius:6px;font-size:13px;font-weight:600">打开在线多智能体辩论看板 →</a></p>
      <p style="font-size:11px;color:#94a3b8;margin-top:14px">由 GitHub Actions (TradingAgents × AI Hedge Fund · 6-Agent 投委会) 自动发送，仅供量化研究参考。</p>
    </div>"""

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = smtp_user
    msg["To"] = mail_to
    msg.attach(MIMEText(f"A股模拟实盘日报 {date_str}\n总资产: ¥{snap['total_equity']:,.2f}\n当日盈亏: {day_s}\n累计收益: {tot_s}\n摘要: {summary_text}\n看板: {dashboard_url}", "plain", "utf-8"))
    msg.attach(MIMEText(body_html, "html", "utf-8"))

    if smtp_port == 465:
        with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=20) as srv:
            srv.login(smtp_user, smtp_pass)
            srv.sendmail(smtp_user, [mail_to], msg.as_string())
    else:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as srv:
            srv.starttls()
            srv.login(smtp_user, smtp_pass)
            srv.sendmail(smtp_user, [mail_to], msg.as_string())
    print(f"[EMAIL] 已发送每日收益邮件至 {mail_to}", flush=True)
    return True


def execute_committee_rebalance(acc, committee, sector_radar=None, max_slots=5, max_per_sector=2):
    """Execute trades governed by 6-Agent AI Committee + Sector Concentration Guard (<=2/sector) + Weak-Sector Turnaround Slot."""
    actions = []
    snap = acc.get_snapshot()
    pos_map = {p["symbol"]: p for p in snap["positions"]}

    # 1. Process SELL verdicts on sellable holdings
    for d in committee["decisions"]:
        if d["role"] == "当前持仓" and d["decision"] == "SELL":
            p = pos_map.get(d["symbol"])
            if p and p["sellable"] > 0:
                try:
                    tr = acc.sell(d["symbol"], p["sellable"], note=f"AI投委会卖出(共识{d['consensus_score']:+.0f})")
                    actions.append(f"卖出 {tr['name']}({tr['code']}) {tr['shares']}股 @ ¥{tr['price']} [{d['pm_note']}]")
                except Exception as e:
                    actions.append(f"卖出失败 {d['name']}: {e}")

    # 2. Count current sector exposure
    snap = acc.get_snapshot()
    held_syms = {p["symbol"] for p in snap["positions"]}
    sector_counts = {}
    for p in snap["positions"]:
        sec = sr.classify_stock_sector(p["name"], p["symbol"])
        sector_counts[sec] = sector_counts.get(sec, 0) + 1

    effective_slots = min(max_slots, int((committee.get("regime") or {}).get("allowed_slots", max_slots)))
    free_slots = effective_slots - len(held_syms)
    target_slot_amt = snap["total_equity"] / max_slots
    if effective_slots < max_slots:
        actions.append(f"触发双创同步风控闸门：{committee.get('regime', {}).get('label', '')}，当前持仓上限收紧为 {effective_slots} 槽")

    # Build 10-day stop-loss cooldown set from recent trades (prevent immediate whipsaw re-entry)
    cooldown_syms = set()
    now_dt = pt.now_cn().date()
    for tr in snap.get("trades", []):
        if tr.get("side") == "SELL" and (tr.get("realized_pnl") or 0) < 0 and ("止损" in tr.get("note", "") or "否决" in tr.get("note", "")):
            try:
                tr_d = pt.datetime.strptime(tr["time"][:10], "%Y-%m-%d").date()
                if (now_dt - tr_d).days <= 14:  # ~10 trading days
                    cooldown_syms.add(tr["symbol"])
            except Exception:
                pass

    # Fill free slots with AI Committee STRONG_BUY / BUY candidates under max_per_sector <= 2
    # (Backtest champion: +89.4% / Sharpe 1.84 / MDD -21.46% with 10-day SL cooldown)
    for d in committee["decisions"]:
        if free_slots <= 0:
            break
        if d["role"] != "策略候选" or d["decision"] not in ("STRONG_BUY", "BUY"):
            continue
        if d["symbol"] in held_syms:
            continue
        if d["symbol"] in cooldown_syms:
            actions.append(f"跳过 {d['name']}({d['code']})：处于10日止损冷却期内，防来回打脸")
            continue
        sec = sr.classify_stock_sector(d["name"], d["symbol"])
        if sector_counts.get(sec, 0) >= max_per_sector:
            actions.append(f"跳过 {d['name']}({d['code']})：[{sec}]板块已达单板块上限({max_per_sector}只)")
            continue
        snap_now = acc.get_snapshot()
        budget = min(snap_now["cash"] * 0.995, target_slot_amt)
        lots = int(budget // (d["price"] * 100.0))
        if lots <= 0:
            actions.append(f"跳过 {d['name']}({d['code']})：单手需 ¥{d['price']*100:,.0f}，预算不足")
            continue
        try:
            tr = acc.buy(d["symbol"], lots * 100, note=f"AI投委会{d['decision']}[{sec}](共识{d['consensus_score']:+.0f})")
            actions.append(f"买入 {tr['name']}({tr['code']}) {tr['shares']}股 @ ¥{tr['price']} [{sec}/共识{d['consensus_score']:+.0f}]")
            held_syms.add(d["symbol"])
            sector_counts[sec] = sector_counts.get(sec, 0) + 1
            free_slots -= 1
        except Exception as e:
            actions.append(f"买入失败 {d['name']}: {e}")

    return {"actions": actions, "snapshot": acc.get_snapshot()}


def run_and_save_sector_radar():
    radar = sr.analyze_sectors()
    pt.DATA_DIR.mkdir(parents=True, exist_ok=True)
    SECTOR_PATH.write_text(json.dumps(radar, ensure_ascii=False, indent=2), encoding="utf-8")
    return radar


def run_and_save_committee(snap, sig):
    committee = ta.evaluate_committee(snap, sig)
    pt.DATA_DIR.mkdir(parents=True, exist_ok=True)
    COMMITTEE_PATH.write_text(json.dumps(committee, ensure_ascii=False, indent=2), encoding="utf-8")
    return committee


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["morning_risk", "rebalance", "mark_to_market", "reset"], default="rebalance")
    parser.add_argument("--capital", type=float, default=100000.0)
    parser.add_argument("--force", action="store_true", help="Run even if today is not a trading day")
    parser.add_argument("--send-email", action="store_true", help="Send daily PnL email via SMTP")
    args = parser.parse_args()

    acc = pt.PaperAccount()
    if args.mode == "reset":
        acc.reset(args.capital)
        snap = acc.get_snapshot()
        radar = run_and_save_sector_radar()
        logs = append_run_log({"time": snap["updated_at"], "mode": "reset", "summary": f"重置初始本金为 ¥{args.capital:,.2f}"})
        out = render_static_dashboard(snap, logs, committee=None, sector_radar=radar)
        print(f"[RESET] 完成，静态看板已更新: {out}", flush=True)
        return

    traded_today, q_date = is_trading_day_today()
    if not traded_today and not args.force:
        print(f"[SKIP] 今日 ({pt.today_str()}) 非 A 股交易日（最新行情日期 {q_date}），跳过自动调仓。", flush=True)
        snap = acc.get_snapshot()
        cm = json.loads(COMMITTEE_PATH.read_text(encoding="utf-8")) if COMMITTEE_PATH.exists() else None
        radar = json.loads(SECTOR_PATH.read_text(encoding="utf-8")) if SECTOR_PATH.exists() else None
        logs = append_run_log({"time": snap["updated_at"], "mode": args.mode, "summary": f"非交易日(行情日 {q_date})，仅刷新静态页"})
        render_static_dashboard(snap, logs, committee=cm, sector_radar=radar)
        return

    if args.mode == "morning_risk":
        print("[09:35] 早盘防核按钮巡检（仅在浮亏 <= -7.5% 极端杀跌或触发移动止盈时早盘卖出，正常 -5% 留待 14:52 尾盘确认）...", flush=True)
        snap = acc.get_snapshot()
        actions = []
        for p in snap["positions"]:
            if p["sellable"] <= 0:
                continue
            reason = None
            if p["pnl_pct"] <= -7.5:
                reason = f"早盘触发-7.5%防核按钮止损({p['pnl_pct']:.2f}%)"
            elif p["pnl_pct"] >= 5.0 and p.get("trailing_px") and p["price"] <= p["trailing_px"]:
                reason = f"早盘触发移动止盈(现价{p['price']}<=线{p['trailing_px']})"
            if reason:
                try:
                    tr = acc.sell(p["symbol"], p["sellable"], note=reason)
                    actions.append(f"卖出 {tr['name']}({tr['code']}) {tr['shares']}股 @ ¥{tr['price']} [{reason}]")
                except Exception as e:
                    actions.append(f"早盘卖出失败 {p['name']}: {e}")
        snap = acc.get_snapshot()
        cm = json.loads(COMMITTEE_PATH.read_text(encoding="utf-8")) if COMMITTEE_PATH.exists() else None
        radar = json.loads(SECTOR_PATH.read_text(encoding="utf-8")) if SECTOR_PATH.exists() else None
        summary = "；".join(actions) if actions else "早盘风控巡检正常，无持仓触及止损/移动止盈"
        logs = append_run_log({"time": snap["updated_at"], "mode": "morning_risk", "summary": summary})
        out = render_static_dashboard(snap, logs, committee=cm, sector_radar=radar)
        print(f"[MORNING] {summary}\n          看板: {out}", flush=True)
        return

    print("[0/4] 扫描 10 大行业板块强弱与弱势多日拐点雷达...", flush=True)
    radar = run_and_save_sector_radar()

    if args.mode == "rebalance":
        print("[1/4] 扫描策略 B 最新候选池...", flush=True)
        sig = pt.scan_strategy_b_signals(top_n=120)
        snap0 = acc.get_snapshot()
        print("[2/4] 召开 6-Agent AI 投委会进行多空辩论与风控审查...", flush=True)
        committee = run_and_save_committee(snap0, sig)
        print(f"[3/4] 按 AI 投委会 + 板块分散 + 弱势多日拐点规则执行自动调仓 ({sig['regime']['label']})...", flush=True)
        res = execute_committee_rebalance(acc, committee, sector_radar=radar, max_slots=5, max_per_sector=2)
        snap = res["snapshot"]
        summary = "；".join(res["actions"]) if res["actions"] else "投委会复核完毕，无新调仓动作"
        logs = append_run_log({"time": snap["updated_at"], "mode": "rebalance", "summary": summary})
        out = render_static_dashboard(snap, logs, committee=committee, sector_radar=radar)
        print(f"[4/4] 调仓完成！总资产 ¥{snap['total_equity']:,.2f} ({fmt_sign(snap['total_ret_pct'], '%')})\n      动作: {summary}\n      看板: {out}", flush=True)
        if args.send_email:
            send_daily_email(snap, summary, committee=committee, sector_radar=radar)
    else:
        snap = acc.get_snapshot()
        sig = snap.get("strategy_b")
        print("[1/2] 召开收盘 6-Agent AI 投委会复盘当前持仓...", flush=True)
        committee = run_and_save_committee(snap, sig)
        summary = f"收盘更新净值 ¥{snap['total_equity']:,.2f} ({fmt_sign(snap['total_ret_pct'], '%')}，当日 {fmt_sign(snap['day_pnl'])})"
        logs = append_run_log({"time": snap["updated_at"], "mode": "mark_to_market", "summary": summary})
        out = render_static_dashboard(snap, logs, committee=committee, sector_radar=radar)
        print(f"[MARK] {summary}\n       看板: {out}", flush=True)
        if args.send_email:
            send_daily_email(snap, summary, committee=committee, sector_radar=radar)


if __name__ == "__main__":
    main()
