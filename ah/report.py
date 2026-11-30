"""Render a single self-contained HTML dashboard (no external JS/CSS)."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from . import analysis as A
from .config import Settings
from .events import load_events

DAY = 86400


def build_payload(con, settings: Settings, now: int) -> dict:
    hs = A.houses(con)
    names = {r["item_id"]: r["name"] for r in con.execute("SELECT item_id, name FROM item_names WHERE name IS NOT NULL")}
    per_house = {}
    for h in hs:
        hid = h["house_id"]
        items = []
        mode = "api"
        for w in settings.watchlist:
            hr = A.hourly(con, hid, w.id, now - 7 * DAY, now)
            mode = "tsm" if any((r["price_src"] or "").startswith("tsm") for r in hr) else mode
            dy = A.daily(con, hid, w.id, now - 30 * DAY, now)
            if not hr and not dy:
                continue
            items.append({
                "id": w.id, "name": names.get(w.id, w.name), "tags": w.tags,
                "hourly": [[r["ts"], r["price"], r["market_ask"], r["trade_price"], r["sold_qty"], r["total_qty"], r["price_src"], r["min_ask"]] for r in hr],
                "daily": [[d["date"].isoformat(), d["price"], d["low"], d["high"], d["sold"]] for d in dy],
            })
        share = settings.raw.get("tsm", {}).get("volume_share", 0.25)
        for it in items:
            it["volume"] = [[v["date"].isoformat(), round(v["sold"], 1)] for v in
                            A.daily_volume(con, hid, it["id"], now - 30 * DAY, now, share)]
        tz = settings.raw.get("report", {}).get("tz_offset_hours", 1)
        prof = A.hour_profile(con, hid, [it["id"] for it in items], now, 30, tz)
        for it in items:
            it["profile"] = {str(k): [round(v[0], 4), v[1]] for k, v in prof.get(it["id"], {}).items()}
        rc = settings.raw.get("report", {})
        intra = A.intraday_spreads(con, hid, now, tz_offset_h=tz, cut=settings.pricing.get("ah_cut", 0.05),
                                   day_hours=tuple(rc.get("day_hours", [8, 17])), eve_hours=tuple(rc.get("eve_hours", [18, 25])))
        intra["total"], intra["stable_n"] = len(intra["rows"]), sum(r["stable"] for r in intra["rows"])
        intra["rows"] = intra["rows"][:40]
        cmap = A.correlation_map(con, settings, hid, now)
        per_house[str(hid)] = {"name": h["name"], "items": items, "cmap": cmap, "mode": mode, "intraday": intra,
                               "opps": A.opportunities(con, settings, hid, now)}
    # cross-faction comparison (TSM houses of the same region)
    compare = None
    tsm_houses = [h for h in hs if str(h["name"]).endswith("(TSM)")]
    if len(tsm_houses) >= 2:
        cols = [{"id": h["house_id"], "name": h["name"].split("·")[1].replace("(TSM)", "").strip()} for h in tsm_houses]
        rows = []
        for w in settings.watchlist:
            vals = [A.latest_price(con, h["house_id"], w.id, now) for h in tsm_houses]
            if sum(v is not None for v in vals) >= 2:
                ok = [v for v in vals if v]
                rows.append({"id": w.id, "name": names.get(w.id, w.name), "prices": vals, "gap": max(ok) / min(ok) - 1,
                             "cheapest": cols[vals.index(min(ok))]["name"]})
        compare = {"cols": cols, "rows": sorted(rows, key=lambda r: -r["gap"])}
    from . import leadlag as L
    lead = None
    if settings.raw.get("leadlag", {}).get("enabled", True):
        try:
            lead = L.signals(con, settings, now)
        except Exception as e:  # never let an analysis module break the dashboard
            lead = {"error": str(e), "houses": {}, "model": None}
    from . import validate as V
    val = V.summary(con, settings, now)
    val["groups"] = val["groups"][:80]
    val["next_check"] = V.next_check_date(settings, now)
    today = dt.datetime.fromtimestamp(now, dt.timezone.utc).date()
    evs = [e.to_dict() for e in load_events(settings)
           if today - dt.timedelta(days=30) <= e.end and e.start <= today + dt.timedelta(days=45)]
    return {"now": now, "houses": [{"id": h["house_id"], "name": h["name"]} for h in hs],
            "default_house": next((h["house_id"] for h in hs if settings.raw.get("report", {}).get("default_house_contains", "\0")
                                   in str(h["name"]).lower() and str(h["name"]).lower().startswith(
                                       settings.raw.get("tsm", {}).get("region", "eu") + " ")), A.default_house(con)), "per_house": per_house, "events": evs, "compare": compare, "validation": val, "lead": lead,
            "ref_region": settings.raw.get("tsm", {}).get("reference_region"),
            "ah_cut": settings.pricing.get("ah_cut", 0.05),
            "tz_offset": settings.raw.get("report", {}).get("tz_offset_hours", 1)}


def render(con, settings: Settings, now: int, out: Path) -> Path:
    payload = build_payload(con, settings, now)
    html = TEMPLATE.replace("/*__DATA__*/null", json.dumps(payload, ensure_ascii=False, default=str))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    return out


TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>WoW Forever 拍卖行行情</title>
<style>
.viz-root{color-scheme:light;--bg:#f6f6f4;--surface-1:#fff;--border:#e4e4e0;--grid:#ececea;--text-primary:#191919;--text-secondary:#666;
 --series-1:#257de0;--series-2:#f47230;--band:rgba(25,25,25,.06);--div-neg:#257de0;--div-pos:#ec4647;--div-mid:#e9e9e6;
 --good:#008a17;--warn:#b26b00;--bad:#c62f30;--muted:#8a8a85}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])) .viz-root{color-scheme:dark;--bg:#111;--surface-1:#191919;--border:#2c2c2c;--grid:#262626;
 --text-primary:#efefef;--text-secondary:#9c9c9c;--series-1:#338ced;--series-2:#e76624;--band:rgba(255,255,255,.06);--div-neg:#338ced;--div-pos:#eb6263;--div-mid:#2a2a2a;
 --good:#0aac23;--warn:#d28e05;--bad:#eb6263;--muted:#777}}
*{box-sizing:border-box}
body{margin:0;font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
.viz-root{background:var(--bg);color:var(--text-primary);min-height:100vh;padding:24px clamp(12px,3vw,40px) 60px}
h1{font-size:22px;margin:0 0 4px}
h2{font-size:16px;margin:32px 0 10px}
.sub{color:var(--text-secondary);font-size:13px}
.bar{display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin:14px 0 0}
select,input,button{font:inherit;color:inherit;background:var(--surface-1);border:1px solid var(--border);border-radius:8px;padding:5px 10px}
button{cursor:pointer}button.on{background:var(--text-primary);color:var(--surface-1);border-color:var(--text-primary)}
.card{background:var(--surface-1);border:1px solid var(--border);border-radius:12px;padding:16px;overflow:auto}
table{border-collapse:collapse;width:100%;font-size:13px}
th,td{padding:7px 8px;border-bottom:1px solid var(--grid);text-align:left;white-space:nowrap}
th{color:var(--text-secondary);font-weight:500;font-size:12px}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
.pill{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;border:1px solid currentColor}
.a-buy{color:var(--good)}.a-sell{color:var(--series-2)}.a-hold{color:var(--text-secondary)}.a-no{color:var(--muted)}
.pos{color:var(--good)}.neg{color:var(--bad)}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}
.tile .v{font-size:22px;font-weight:600}.tile .k{color:var(--text-secondary);font-size:12px}
.chartwrap{display:grid;grid-template-columns:220px 1fr;gap:16px}
@media(max-width:800px){.chartwrap{grid-template-columns:1fr}}
.items{max-height:520px;overflow:auto;display:flex;flex-direction:column;gap:2px}
.items button{text-align:left;border:none;border-radius:6px;padding:6px 8px;background:transparent}
.items button.on{background:var(--text-primary);color:var(--surface-1)}
.legend{display:flex;gap:16px;font-size:12px;color:var(--text-secondary);margin:6px 0}
.sw{display:inline-block;width:14px;height:2px;vertical-align:middle;margin-right:6px}
svg text{fill:var(--text-secondary);font-size:11px}
.tip{position:fixed;pointer-events:none;background:var(--surface-1);border:1px solid var(--border);border-radius:8px;padding:8px 10px;font-size:12px;box-shadow:0 4px 16px rgba(0,0,0,.12);display:none;z-index:9;white-space:nowrap}
.heat td{text-align:center;min-width:72px;font-variant-numeric:tabular-nums}
.heat td.cell{border:2px solid var(--surface-1);border-radius:6px}
.note{font-size:12px;color:var(--text-secondary);margin-top:8px}
.tl-row{display:grid;grid-template-columns:260px 1fr;align-items:center;gap:10px;font-size:13px;margin:4px 0}
</style>
</head>
<body>
<div class="viz-root">
  <h1>WoW Forever 拍卖行行情</h1>
  <div class="sub" id="stamp"></div>
  <div class="bar"><label>拍卖行 <select id="house"></select></label></div>

  <h2>投资机会</h2>
  <div class="tiles" id="tiles"></div>
  <div class="card" style="margin-top:12px"><table id="opps"></table>
    <div class="note">事件时常态价：价格在下跌的物品，按最近两周的稳健趋势（Theil–Sen）外推到卖出时点，趋势按 7 天衰减；价格在上涨的物品不外推，因为上涨可能已经是事件前的提前反应。目标卖价 = 事件时常态价 ×（1 + 预期涨幅）。净收益 = 目标卖价 ×（1 − 拍卖行手续费）÷ 当前价 − 1。预期涨幅的来源：同类事件已有历史数据时用实测值，没有时用 events.toml 里的先验假设（置信度会相应打折）。建议数量 ≤ 日均成交 × 卖出天数 × 20%，避免自己把价格砸下来。以上只是统计信号，不构成保证。</div>
  </div>

  <div id="cmpWrap" style="display:none"><h2>阵营对比（最新价格）</h2>
  <div class="card"><table id="cmp"></table>
    <div class="note">同一物品在不同阵营拍卖行的最新价格（TSM recent），按差距从大到小排列。要利用价差，需要你在便宜的一边有角色，并有办法把物品转到另一边。</div></div></div>

  <div id="intraWrap" style="display:none"><h2>日内价差（白天买 → 晚上卖，或反过来）</h2>
  <div class="card"><div id="intraMsg" class="sub" style="margin-bottom:8px"></div><table id="intra"></table>
    <div class="note">对每个走量大的物品（全区日售 ≥ 100，单价 ≥ 10s），逐天比较当地白天和晚上的 TSM 最新扫描价，取每天价差的中位数。“稳定”= 扣掉 5% 手续费后仍赚钱、至少 3/4 的天数方向一致、并且至少有 10 天数据。同时比较几百个物品，难免有几个只是巧合；单价低的物品，就算比例高，绝对金额也很小。</div></div></div>

  <div id="leadWrap" style="display:none"><h2>美服领先信号（时间差）</h2>
  <div class="tiles" id="leadTiles"></div>
  <div class="card" style="margin-top:12px"><div id="leadMsg" class="sub" style="margin-bottom:8px"></div><table id="lead"></table>
    <div class="note">新内容和每周重置在全球同时上线：欧洲是深夜，美国是下午，美服玩家先玩一整晚，价格往往先动。模型：欧服明天的涨跌 = a × 美服过去 24 小时涨跌 + b × 欧服过去 24 小时涨跌。a 是真正的“美服领先”效应，b 是欧服自身的回调（TSM 单次扫描价有噪声，涨多了往往会回落）。两者分开估计，以免把回调误当成领先。a 的 95% 区间按天重抽样计算；“反向对照”用同样方法检验欧服是否“领先”美服，正常应接近 0。每天欧洲早上 8 点后，信号会记入预测日志，第二天自动验证。</div></div></div>

  <h2>预测验证</h2>
  <div class="tiles" id="valTiles"></div>
  <div class="card" style="margin-top:12px">
    <div id="valMsg" class="sub" style="margin-bottom:8px"></div>
    <table id="valKeys"></table>
    <div class="note">每天第一次运行时，当天所有建议（包括“不划算”）都会存档到仓库的 data/predictions/。事件卖出窗口结束后，用窗口内的真实中位价（也就是你实际能卖到的价格）逐条打分。同一物品针对同一事件、在不同日期给出的建议高度相关，统计时合并成一条。偏差 = 实际卖价相对预测目标价的平均偏离；校正幅度 = 把偏差向 0 收缩后的值，样本越多越接近真实偏差，之后同类建议的目标价会乘上这个系数。</div>
  </div>
  <div class="card" style="margin-top:12px"><table id="valGroups"></table></div>

  <h2>事件日历（前后 30–45 天）</h2>
  <div class="card" id="timeline"></div>

  <h2>事件 × 物品 关联映射</h2>
  <div class="card"><table class="heat" id="heat"></table>
    <div class="note">实心色块 = 已实测：事件窗口内中位价相对常态的变化。虚线框 = 尚未发生，显示的是先验假设。“数据发现”= 没有预先映射，但价格在事件窗口内明显异动，需人工判断是否只是巧合。</div>
  </div>

  <h2>价格走势</h2>
  <div class="card chartwrap">
    <div><input id="q" placeholder="搜索物品" style="width:100%;margin-bottom:8px"><div class="items" id="items"></div></div>
    <div>
      <div class="bar" style="margin:0 0 6px"><b id="title" style="font-size:15px"></b>
        <span style="flex:1"></span><span id="ranges"></span></div>
      <div class="legend" id="legend"></div>
      <div id="chart"></div>
      <div class="sub" style="margin:10px 0 2px" id="volLabel">推断成交量（件）</div>
      <div id="vol"></div>
      <div class="note" id="chartnote"></div>
      <div class="sub" style="margin:18px 0 2px"><b>日内时段规律</b>：过去 30 天，每个时段的价格相对前后 24 小时中位数的平均偏离（当地时间）</div>
      <div class="legend" id="profLegend"></div>
      <div id="prof"></div>
    </div>
  </div>
</div>
<div class="tip" id="tip"></div>
<script>
const D = /*__DATA__*/null;
const $ = s => document.querySelector(s);
const NOW = D.now;
let house = String(D.default_house ?? (D.houses[0]||{}).id), itemId = null, range = '24h';
const TSM = () => H().mode === 'tsm';
const intradayH = () => TSM()? 48 : 24;

function gold(c){ if(c==null) return '–'; c=Math.round(c); const g=c/10000; if(g>=1) return (g>=100? g.toFixed(0): g.toFixed(2))+'g';
  const s=Math.floor(c/100), cc=c%100; return s? s+'s'+(cc? ' '+cc+'c':'') : cc+'c'; }
const pct = (x,d=0) => x==null? '–' : (x>0?'+':'')+(x*100).toFixed(d)+'%';
const fmtTs = (ts,withDate) => { const d=new Date(ts*1000); const p=n=>String(n).padStart(2,'0');
  return (withDate? (d.getMonth()+1)+'/'+d.getDate()+' ':'')+p(d.getHours())+':'+p(d.getMinutes()); };
const esc = s => String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const H = () => D.per_house[house] || {items:[],opps:[],cmap:{cells:[],events:[]}};

$('#stamp').textContent = '数据截至 ' + new Date(NOW*1000).toLocaleString('zh-CN') + '（每小时更新）';
$('#house').innerHTML = D.houses.map(h=>`<option value="${h.id}" ${String(h.id)===house?'selected':''}>${esc(h.name)}</option>`).join('');
$('#house').onchange = e => { house = e.target.value; renderAll(); };

// ---------------------------------------------------------------- opportunities
function actionClass(a){ return a.startsWith('买入')? 'a-buy' : (a.startsWith('卖出')||a.startsWith('提前卖出'))? 'a-sell' : a==='不划算'? 'a-no':'a-hold'; }
function renderOpps(){
  const o = H().opps;
  const buys = o.filter(x=>x.action.startsWith('买入'));
  const next = D.events.filter(e=>new Date(e.start+'T00:00:00Z').getTime()/1000 >= NOW-86400).sort((a,b)=>a.start<b.start?-1:1)[0];
  const best = buys[0];
  $('#tiles').innerHTML = [
    ['买入信号', buys.length+' 个'],
    ['最佳机会', best? `${esc(best.item)} ${pct(best.net_return)}` : '–'],
    ['下一个事件', next? `${esc(next.name.split('：')[0].split(' · ')[0])} · ${next.start.slice(5)}` : '–'],
    ['卖出/持有提醒', o.filter(x=>/卖出|持有/.test(x.action)).length+' 个'],
  ].map(([k,v])=>`<div class="card tile"><div class="k">${k}</div><div class="v">${v}</div></div>`).join('');
  const rows = o.filter(x=>x.action!=='不划算').concat(o.filter(x=>x.action==='不划算'));
  $('#opps').innerHTML = `<thead><tr><th>物品</th><th>关联事件</th><th>建议</th><th>阶段</th><th class="num">当前价</th><th class="num">两周趋势/周</th><th class="num">事件时常态价</th><th class="num">当前溢价</th>
    <th class="num">买入≤</th><th class="num">目标卖价</th><th class="num">预期净收益</th><th>买入截止</th><th>卖出窗口</th><th class="num">日均成交</th><th class="num">建议数量</th><th class="num">预计利润</th><th>依据</th></tr></thead><tbody>` +
    (rows.length? rows.map(x=>`<tr><td><a href="#" data-item="${x.item_id}">${esc(x.item)}</a></td><td>${esc(x.event)}</td>
      <td><span class="pill ${actionClass(x.action)}">${esc(x.action)}</span></td><td>${esc(x.phase)}</td>
      <td class="num">${gold(x.price_now)}</td><td class="num ${x.trend_week<-0.05?'neg':''}">${pct(x.trend_week)}</td><td class="num">${gold(x.baseline_30d)}</td><td class="num">${pct(x.premium_now)}</td>
      <td class="num">${gold(x.buy_limit)}</td><td class="num">${gold(x.target)}</td>
      <td class="num ${x.net_return>0?'pos':'neg'}">${pct(x.net_return)}</td><td>${(x.buy_by||'').slice(5)}</td>
      <td>${x.sell_window.map(s=>s.slice(5)).join(' → ')}</td><td class="num">${x.daily_volume}</td><td class="num">${x.suggested_qty}</td><td class="num">${x.profit_est>0?gold(x.profit_est):'–'}</td>
      <td>${esc(x.expected_src)} ${pct(x.expected_move)} · 置信 ${x.confidence}</td></tr>`).join('')
     : '<tr><td colspan="17" class="sub">数据还不够，暂无信号</td></tr>') + '</tbody>';
  $('#opps').querySelectorAll('a[data-item]').forEach(a=>a.onclick=e=>{e.preventDefault(); selectItem(+a.dataset.item); $('#title').scrollIntoView({behavior:'smooth'});});
}

// ---------------------------------------------------------------- timeline
function renderTimeline(){
  const day = 86400, t0 = NOW - 30*day, t1 = NOW + 45*day, W = 100;
  const x = t => ((t - t0)/(t1 - t0))*W;
  const evs = D.events.slice().sort((a,b)=>a.start<b.start?-1:1);
  const ts = s => new Date(s+'T00:00:00Z').getTime()/1000;
  let html = `<div class="tl-row"><div></div><div style="position:relative;height:18px;font-size:11px;color:var(--text-secondary)">` +
    [-30,-15,0,15,30].map(d=>`<span style="position:absolute;left:${x(NOW+d*day)}%;transform:translateX(-50%)">${d===0?'今天':(d>0?'+':'')+d+'天'}</span>`).join('') + `</div></div>`;
  for(const e of evs){
    const a = Math.max(0,x(ts(e.start))), b = Math.min(W,x(ts(e.end)+day));
    const past = ts(e.end)+day < NOW;
    html += `<div class="tl-row"><div>${esc(e.name)} <span class="sub">${e.start.slice(5)}–${e.end.slice(5)}${e.confidence==='confirmed'?'':' · 推算'}</span></div>
      <div style="position:relative;height:16px;background:var(--band);border-radius:4px">
        <div style="position:absolute;left:${x(NOW)}%;top:-3px;bottom:-3px;width:2px;background:var(--text-primary)"></div>
        <div title="${esc(e.notes||'')}" style="position:absolute;left:${a}%;width:${Math.max(.8,b-a)}%;top:3px;height:10px;border-radius:4px;
          background:${past?'var(--muted)':'var(--series-1)'};${e.confidence==='confirmed'?'':'opacity:.55'}"></div></div></div>`;
  }
  $('#timeline').innerHTML = html || '<div class="sub">没有事件</div>';
}

// ---------------------------------------------------------------- heatmap
function heatColor(v){ // diverging: blue (down) – gray – red (up), saturates at ±50%
  const t = Math.max(-1, Math.min(1, v/0.5)), a = Math.abs(t);
  const c = t>=0? 'var(--div-pos)':'var(--div-neg)';
  return `color-mix(in oklab, ${c} ${Math.round(a*85)}%, var(--div-mid))`;
}
function renderHeat(){
  const {cells, events} = H().cmap; const items = H().items;
  if(!cells.length){ $('#heat').innerHTML='<tr><td class="sub">暂无</td></tr>'; return; }
  const used = items.filter(i=>cells.some(c=>c.item===i.id));
  const get = (e,i)=>cells.find(c=>c.event===e&&c.item===i);
  $('#heat').innerHTML = `<thead><tr><th>物品</th>${events.map(e=>`<th style="text-align:center;white-space:normal;max-width:120px">${esc(e.name.split('：')[0])}<br><span class="sub">${e.start.slice(5)}</span></th>`).join('')}</tr></thead><tbody>` +
    used.map(i=>`<tr><td style="text-align:left">${esc(i.name)}</td>${events.map(e=>{const c=get(e.id,i.id); if(!c) return '<td></td>';
      if(c.realized!=null) return `<td class="cell" data-tip="${esc(i.name)} × ${esc(e.name)}<br>实测窗口中位: ${pct(c.realized)}<br>峰值: ${pct(c.peak)}（事件第 ${c.peak_day} 天）${c.prior!=null?'<br>先验: '+pct(c.prior):''}${c.source==='discovered'?'<br><b>数据发现，未预先映射</b>':''}"
         style="background:${heatColor(c.realized)};color:var(--text-primary)">${pct(c.realized)}${c.source==='discovered'?' ?':''}</td>`;
      return `<td class="cell" data-tip="${esc(i.name)} × ${esc(e.name)}<br>先验假设: ${pct(c.prior)}（${esc(c.tag)}）" style="border:1px dashed var(--border);color:var(--text-secondary)">${pct(c.prior)}</td>`;}).join('')}</tr>`).join('') + '</tbody>';
  $('#heat').querySelectorAll('[data-tip]').forEach(el=>{ el.onmousemove=ev=>showTip(ev, el.dataset.tip); el.onmouseleave=hideTip; });
}

// ---------------------------------------------------------------- charts
const tip = $('#tip');
function showTip(ev, html){ tip.innerHTML = html; tip.style.display='block';
  const r = tip.getBoundingClientRect(); let x = ev.clientX+14, y = ev.clientY+14;
  if(x+r.width>innerWidth-8) x = ev.clientX-r.width-14; if(y+r.height>innerHeight-8) y = ev.clientY-r.height-14;
  tip.style.left=x+'px'; tip.style.top=y+'px'; }
function hideTip(){ tip.style.display='none'; }

function niceTicks(lo, hi, n=6){ const span = hi-lo || hi || 1; const step0 = span/n; const mag = 10**Math.floor(Math.log10(step0));
  const step = [1,2,2.5,5,10].map(m=>m*mag).find(s=>s>=step0); const out=[]; for(let v=Math.ceil(lo/step)*step; v<=hi+1e-9; v+=step) out.push(v); return out; }

function seriesFor(item){
  if(range==='30d') return item.daily.map(d=>({t:new Date(d[0]+'T12:00:00Z').getTime()/1000, p:d[1], lo:d[2], hi:d[3], v:d[4]}));
  const since = NOW - (range==='24h'? intradayH(): 168)*3600;
  return item.hourly.filter(r=>r[0]>=since).map(r=>({t:r[0], p:r[1], ask:r[2], tr:r[3], v:r[4], q:r[5], src:r[6], mn:r[7]}));
}

function drawChart(item){
  const S = seriesFor(item), el = $('#chart'), vel = $('#vol');
  const W = el.clientWidth || 700, Hh = 280, VH = 70, m = {l:58, r:14, t:10, b:26};
  if(!S.length){ el.innerHTML = vel.innerHTML = '<div class="sub">这个时间段没有数据</div>'; return; }
  const t0 = range==='30d'? NOW-30*86400 : NOW-(range==='24h'?intradayH():168)*3600, t1 = NOW;
  const vals = S.flatMap(s=>[s.p, s.ask, s.lo, s.hi].filter(v=>v!=null));
  let lo = Math.min(...vals), hi = Math.max(...vals);
  // raw min buyout (TSM): show only if it doesn't wreck the scale
  const mnIn = S.filter(s=>s.mn!=null && s.mn>=lo*0.6 && s.mn<=hi*1.2), mnOut = S.filter(s=>s.mn!=null).length - mnIn.length;
  if(range!=='30d' && TSM()) for(const s of mnIn){ lo=Math.min(lo,s.mn); hi=Math.max(hi,s.mn); } const pad=(hi-lo)*0.1 || hi*0.05; lo=Math.max(0,lo-pad); hi+=pad;
  const X = t => m.l + (t-t0)/(t1-t0)*(W-m.l-m.r), Y = v => m.t + (1-(v-lo)/(hi-lo))*(Hh-m.t-m.b);
  const ticks = niceTicks(lo, hi);
  const xt = []; const stepH = range==='24h'? (TSM()? 6*3600 : 4*3600) : range==='7d'? 86400 : 5*86400;
  for(let t=Math.ceil(t0/stepH)*stepH; t<=t1; t+=stepH) xt.push(t);
  const xl = t => range==='24h'? fmtTs(t, TSM() && new Date(t*1000).getHours()===0) : (()=>{const d=new Date(t*1000); return (d.getMonth()+1)+'/'+d.getDate();})();
  const line = (key) => { let d='', pen=false; for(const s of S){ if(s[key]==null){pen=false; continue;} d += (pen?'L':'M')+X(s.t).toFixed(1)+','+Y(s[key]).toFixed(1); pen=true; } return d; };
  const ts = s => new Date(s+'T00:00:00Z').getTime()/1000;
  const bands = D.events.filter(e=>ts(e.end)+86400>t0 && ts(e.start)<t1).map(e=>{const a=Math.max(t0,ts(e.start)), b=Math.min(t1,ts(e.end)+86400);
    return `<rect x="${X(a)}" y="${m.t}" width="${Math.max(1,X(b)-X(a))}" height="${Hh-m.t-m.b}" fill="var(--band)"/><text x="${X(a)+4}" y="${m.t+12}">${esc(e.name.split('：')[0].split(' · ')[0])}</text>`;}).join('');
  let svg = `<svg width="${W}" height="${Hh}" role="img" aria-label="${esc(item.name)} 价格走势">${bands}` +
    ticks.map(v=>`<line x1="${m.l}" x2="${W-m.r}" y1="${Y(v)}" y2="${Y(v)}" stroke="var(--grid)"/><text x="${m.l-8}" y="${Y(v)+4}" text-anchor="end">${gold(v)}</text>`).join('') +
    xt.map(t=>`<text x="${X(t)}" y="${Hh-6}" text-anchor="middle">${xl(t)}</text>`).join('');
  if(range==='30d'){
    const top = S.map(s=>X(s.t)+','+Y(s.hi)).join(' '), bot = S.slice().reverse().map(s=>X(s.t)+','+Y(s.lo)).join(' ');
    svg += `<polygon points="${top} ${bot}" fill="var(--series-1)" opacity=".15"/>`;
  } else {
    svg += `<path d="${line('ask')}" fill="none" stroke="var(--series-2)" stroke-width="1.5" stroke-dasharray="4 3"/>`;
  }
  if(range!=='30d' && TSM()) svg += mnIn.map(s=>`<circle cx="${X(s.t)}" cy="${Y(s.mn)}" r="2.5" fill="var(--text-secondary)" opacity=".5"/>`).join('');
  svg += `<path d="${line('p')}" fill="none" stroke="var(--series-1)" stroke-width="2" stroke-linejoin="round"/>`;
  if(S.length <= 80) svg += S.filter(s=>s.p!=null).map(s=>`<circle cx="${X(s.t)}" cy="${Y(s.p)}" r="3.5" fill="var(--series-1)" stroke="var(--surface-1)" stroke-width="2"/>`).join('');
  const last = S[S.length-1];
  svg += `<circle cx="${X(last.t)}" cy="${Y(last.p)}" r="4" fill="var(--series-1)" stroke="var(--surface-1)" stroke-width="2"/>`;
  svg += `<line id="xh" y1="${m.t}" y2="${Hh-m.b}" stroke="var(--text-secondary)" stroke-width="1" style="display:none"/><circle id="xd" r="4" fill="var(--series-1)" stroke="var(--surface-1)" stroke-width="2" style="display:none"/>`;
  svg += `<rect x="${m.l}" y="${m.t}" width="${W-m.l-m.r}" height="${Hh-m.t-m.b}" fill="transparent" id="hit"/></svg>`;
  el.innerHTML = svg;

  // volume bars (separate chart, own axis)
  let VS = S;
  const showVol = !(TSM() && range==='24h');
  $('#vol').style.display = $('#volLabel').style.display = showVol? '' : 'none';
  if(TSM()){
    VS = (item.volume||[]).map(v=>({t:new Date(v[0]+'T12:00:00Z').getTime()/1000, v:v[1]})).filter(v=>v.t>=t0-43200);
    $('#volLabel').textContent = '日均售出（件，TSM 区域数据 × 本拍卖行份额估计，每天更新一次）';
  } else $('#volLabel').textContent = '推断成交量（件）';
  if(!VS.length) VS=[{t:t1,v:0}];
  const vmax = Math.max(1, ...VS.map(s=>s.v||0)), bw = TSM()? Math.max(2, (W-m.l-m.r)*86400/(t1-t0) - 4) : Math.max(1, (W-m.l-m.r)/S.length - 2);
  const VY = v => 4 + (1 - v/vmax)*(VH-8);
  vel.innerHTML = `<svg width="${W}" height="${VH}"><line x1="${m.l}" x2="${W-m.r}" y1="${VH-4}" y2="${VH-4}" stroke="var(--grid)"/>
    <text x="${m.l-8}" y="12" text-anchor="end">${Math.round(vmax)}</text>` +
    VS.map(s=>`<rect x="${X(s.t)-bw/2}" y="${VY(s.v||0)}" width="${bw}" height="${Math.max(0,VH-4-VY(s.v||0))}" rx="${Math.min(2,bw/2)}" fill="var(--series-1)" opacity=".55"/>`).join('') + '</svg>';

  const hit = el.querySelector('#hit'), xh = el.querySelector('#xh'), xd = el.querySelector('#xd');
  hit.onmousemove = ev => {
    const r = hit.getBoundingClientRect(), t = t0 + (ev.clientX - r.left)/r.width*(t1-t0);
    const s = S.reduce((a,b)=>Math.abs(b.t-t)<Math.abs(a.t-t)?b:a);
    xh.setAttribute('x1',X(s.t)); xh.setAttribute('x2',X(s.t)); xh.style.display='';
    xd.setAttribute('cx',X(s.t)); xd.setAttribute('cy',Y(s.p)); xd.style.display='';
    const head = range==='30d'? new Date(s.t*1000).toLocaleDateString('zh-CN') : fmtTs(s.t,true);
    showTip(ev, range==='30d'
      ? `<b>${head}</b><br>日中位价 ${gold(s.p)}<br>日内区间 ${gold(s.lo)} – ${gold(s.hi)}<br>推断成交 ${s.v} 件`
      : TSM()
      ? `<b>${head}</b>（TSM 快照）<br>最新扫描价 ${gold(s.p)}${s.src==='tsm-mv'?' <span class="sub">(recent 异常，已改用市场价)</span>':''}<br>TSM 市场价 ${gold(s.ask)}<br>原始最低一口价 ${gold(s.mn)}`
      : `<b>${head}</b><br>价格 ${gold(s.p)} <span class="sub">(${s.src==='trade'?'成交推断':'挂单'})</span><br>市场挂单价 ${gold(s.ask)}<br>推断成交价 ${gold(s.tr)}<br>推断成交 ${s.v??'–'} 件 · 在售 ${s.q} 件`);
  };
  hit.onmouseleave = () => { xh.style.display='none'; xd.style.display='none'; hideTip(); };

  $('#legend').innerHTML = range==='30d'
    ? `<span><i class="sw" style="background:var(--series-1)"></i>日中位价</span><span><i class="sw" style="background:var(--series-1);opacity:.3;height:8px"></i>当日 10%–90% 区间</span><span><i class="sw" style="background:var(--band);height:8px"></i>事件期</span>`
    : TSM()
    ? `<span><i class="sw" style="background:var(--series-1)"></i>TSM 最新扫描价（recent，已剔除异常）</span><span><i class="sw" style="border-top:2px dashed var(--series-2);height:0"></i>TSM 市场价（平滑）</span><span><i class="sw" style="background:var(--text-secondary);opacity:.5;height:5px;width:5px;border-radius:50%"></i>原始最低一口价（含诱饵单）${mnOut?` · ${mnOut} 个极端值未画出`:''}</span><span><i class="sw" style="background:var(--band);height:8px"></i>事件期</span>`
    : `<span><i class="sw" style="background:var(--series-1)"></i>价格（成交推断，成交太少时取挂单价）</span><span><i class="sw" style="border-top:2px dashed var(--series-2);height:0"></i>市场挂单价（最便宜 15% 存量）</span><span><i class="sw" style="background:var(--band);height:8px"></i>事件期</span>`;
  const ps = S.map(s=>s.p).filter(Boolean);
  $('#chartnote').textContent = `区间内：${S.length} 个数据点 · 最低 ${gold(Math.min(...ps))} · 最高 ${gold(Math.max(...ps))} · 涨跌 ${pct(ps[ps.length-1]/ps[0]-1,1)}` +
    (TSM()? ' · TSM 免费数据每 3–12 小时才更新一次，这已是该数据源能做到的最细粒度' : ` · 累计推断成交 ${S.reduce((a,s)=>a+(s.v||0),0)} 件`);
  drawProfile(item);
}

function drawProfile(item){
  const el = $('#prof'), W = el.clientWidth || 700, Hh = 170, m = {l:58, r:14, t:10, b:24};
  const slots = [...Array(8).keys()];
  const avg = slots.map(k=>{ const v = H().items.map(i=>i.profile&&i.profile[k]).filter(Boolean); return v.length? v.reduce((a,x)=>a+x[0],0)/v.length : null; });
  const own = slots.map(k=> item.profile && item.profile[k] ? item.profile[k] : null);
  const all = own.map(x=>x&&x[0]).concat(avg).filter(v=>v!=null);
  if(!all.length){ el.innerHTML='<div class="sub">数据还不够</div>'; $('#profLegend').innerHTML=''; return; }
  const ext = Math.max(0.01, ...all.map(Math.abs))*1.15;
  const Y = v => m.t + (1 - (v+ext)/(2*ext))*(Hh-m.t-m.b), gw = (W-m.l-m.r)/8, bw = Math.min(26, gw/2 - 4);
  const ticks = niceTicks(-ext, ext, 4);
  let svg = `<svg width="${W}" height="${Hh}">` + ticks.map(v=>`<line x1="${m.l}" x2="${W-m.r}" y1="${Y(v)}" y2="${Y(v)}" stroke="var(--grid)"/><text x="${m.l-8}" y="${Y(v)+4}" text-anchor="end">${pct(v,1)}</text>`).join('') +
    `<line x1="${m.l}" x2="${W-m.r}" y1="${Y(0)}" y2="${Y(0)}" stroke="var(--text-secondary)"/>`;
  slots.forEach(k=>{
    const cx = m.l + gw*k + gw/2;
    svg += `<text x="${cx}" y="${Hh-6}" text-anchor="middle">${String(k*3).padStart(2,'0')}–${String(k*3+3).padStart(2,'0')}</text>`;
    const bar = (v, x, col, tipTxt) => { if(v==null) return ''; const y0=Y(0), y1=Y(v);
      return `<rect x="${x}" y="${Math.min(y0,y1)}" width="${bw}" height="${Math.max(1,Math.abs(y1-y0))}" rx="2" fill="${col}" data-tip="${tipTxt}"/>`; };
    svg += bar(own[k]&&own[k][0], cx-bw-1, 'var(--series-1)', `${esc(item.name)} · ${k*3}–${k*3+3} 点<br>平均偏离 ${pct(own[k]&&own[k][0],1)}（${own[k]?own[k][1]:0} 个样本）`);
    svg += bar(avg[k], cx+1, 'var(--series-2)', `全部关注物品平均 · ${k*3}–${k*3+3} 点<br>平均偏离 ${pct(avg[k],1)}`);
  });
  el.innerHTML = svg + '</svg>';
  el.querySelectorAll('[data-tip]').forEach(r=>{ r.onmousemove=ev=>showTip(ev, r.dataset.tip); r.onmouseleave=hideTip; });
  $('#profLegend').innerHTML = `<span><i class="sw" style="background:var(--series-1);height:8px"></i>${esc(item.name)}</span><span><i class="sw" style="background:var(--series-2);height:8px"></i>全部关注物品平均</span><span>样本少的时段参考价值有限</span>`;
}

function renderItems(){
  const q = $('#q').value.trim().toLowerCase();
  const items = H().items.filter(i=>!q || i.name.toLowerCase().includes(q) || String(i.id).includes(q));
  if(!H().items.some(i=>i.id===itemId)) itemId = (H().items[0]||{}).id;
  $('#items').innerHTML = items.map(i=>{ const h=i.hourly, p=h.length? h[h.length-1][1]:null, p0=h.find(r=>r[0]>=NOW-86400);
    const ch = p&&p0&&p0[1]? p/p0[1]-1 : null;
    return `<button data-id="${i.id}" class="${i.id===itemId?'on':''}"><div>${esc(i.name)}</div><div class="sub" style="font-size:12px;color:inherit;opacity:.75">${gold(p)} · 24h ${pct(ch,1)}</div></button>`;}).join('');
  $('#items').querySelectorAll('button').forEach(b=>b.onclick=()=>selectItem(+b.dataset.id));
}
function selectItem(id){ itemId = id; renderItems(); const it = H().items.find(i=>i.id===id); if(!it) return;
  $('#title').textContent = it.name; drawChart(it); }
$('#ranges').innerHTML = [['24h','日内'],['7d','周'],['30d','月']].map(([k,l])=>`<button data-r="${k}" class="${k===range?'on':''}">${l}</button>`).join(' ');
$('#ranges').querySelectorAll('button').forEach(b=>b.onclick=()=>{ range=b.dataset.r; $('#ranges').querySelectorAll('button').forEach(x=>x.classList.toggle('on',x===b)); selectItem(itemId); });
$('#q').oninput = renderItems;
addEventListener('resize', ()=>selectItem(itemId));

function renderCompare(){
  const C = D.compare; if(!C || !C.rows.length) return;
  $('#cmpWrap').style.display='';
  $('#cmp').innerHTML = `<thead><tr><th>物品</th>${C.cols.map(c=>`<th class="num">${esc(c.name)}</th>`).join('')}<th class="num">差距</th><th>便宜的一边</th></tr></thead><tbody>` +
    C.rows.map(r=>`<tr><td>${esc(r.name)}</td>${r.prices.map((p,i)=>`<td class="num" style="${C.cols[i].name===r.cheapest?'font-weight:600':''}">${gold(p)}</td>`).join('')}
      <td class="num ${r.gap>=0.2?'pos':''}">${pct(r.gap)}</td><td>${esc(r.cheapest)}</td></tr>`).join('') + '</tbody>';
}
renderCompare();
function renderIntra(){
  const I = H().intraday; if(!I || !TSM()){ $('#intraWrap').style.display='none'; return; }
  $('#intraWrap').style.display='';
  const hh = a => `${String(a[0]).padStart(2,'0')}–${String(a[1]%24).padStart(2,'0')} 点`;
  if(I.available_days < (I.min_days||7) || !I.rows.length){
    $('#intraMsg').textContent = `已有 ${I.available_days} 天的白天数据，至少需要 ${I.min_days||7} 天才能计算（大约两周后结果会比较可信）。白天 = 当地 ${hh(I.day_hours||[8,17])}，晚上 = ${hh(I.eve_hours||[18,25])}。`;
    $('#intra').innerHTML=''; return; }
  $('#intraMsg').textContent = `基于 ${I.available_days} 天数据，共比较 ${I.total} 个物品，其中 ${I.stable_n} 个“稳定”（下表列出前 ${I.rows.length} 个）。白天 = 当地 ${hh(I.day_hours)}，晚上 = ${hh(I.eve_hours)}。`;
  $('#intra').innerHTML = `<thead><tr><th>物品</th><th>做法</th><th class="num">价差（中位）</th><th class="num">价差（平均）</th><th class="num">胜率</th><th class="num">天数</th><th class="num">扣费后</th><th class="num">市场价</th><th class="num">全区日售</th><th class="num">成交率</th><th></th></tr></thead><tbody>` +
    I.rows.map(r=>`<tr><td>${esc(r.name)}</td><td>${r.direction==='day_to_eve'?'白天买 → 晚上卖':'晚上买 → 白天卖'}</td>
      <td class="num">${pct(r.median,1)}</td><td class="num">${pct(r.mean,1)}</td><td class="num">${Math.round(r.win*100)}%</td><td class="num">${r.n}</td>
      <td class="num ${r.net>0?'pos':'neg'}">${pct(r.net,1)}</td><td class="num">${gold(r.market_value)}</td><td class="num">${Math.round(r.sold_per_day)}</td><td class="num">${(r.sale_rate??0).toFixed(2)}</td>
      <td>${r.stable?'<span class="pill a-buy">稳定</span>':''}</td></tr>`).join('') + '</tbody>';
}
function renderValidation(){
  const V = D.validation; if(!V) return;
  const n = x => x==null? '–' : x;
  $('#valTiles').innerHTML = [
    ['已记录预测', `${V.n_predictions} 条` + (V.first_prediction? `<div class="k">从 ${V.first_prediction.slice(5)} 开始</div>`:'')],
    ['待验证', `${V.n_pending} 条` + (V.next_check? `<div class="k">最早 ${V.next_check.slice(5)} 可验证</div>`:'')],
    ['买入建议命中率', V.buy_hit_rate==null? '–' : `${Math.round(V.buy_hit_rate*100)}%<div class="k">${V.buy_groups} 组买入建议</div>`],
    ['买入：预测 vs 实际收益', V.buy_pred_return==null? '–' : `${pct(V.buy_pred_return)} → <span class="${V.buy_real_return>=0?'pos':'neg'}">${pct(V.buy_real_return)}</span>`],
    ['平均绝对误差', V.mae==null? '–' : pct(V.mae).replace('+','')],
  ].map(([k,v])=>`<div class="card tile"><div class="k">${k}</div><div class="v">${v}</div></div>`).join('');
  if(!V.n_groups){
    $('#valMsg').textContent = V.n_predictions? `已经开始记录，第一个事件的卖出窗口结束后（大约 ${V.next_check||'–'}）就会出现第一批验证结果。` : '还没有记录任何预测，下一次运行时会开始记录。';
    $('#valKeys').innerHTML=''; $('#valGroups').innerHTML=''; return;
  }
  $('#valMsg').textContent = `已验证 ${V.n_groups} 组（${V.n_evaluated_rows} 条每日预测）${V.n_missing? `，另有 ${V.n_missing} 条因卖出窗口内缺数据无法验证`:''}。`;
  $('#valKeys').innerHTML = `<thead><tr><th>事件类型 : 物品类别</th><th class="num">样本组数</th><th class="num">预测平均收益</th><th class="num">实际平均收益</th><th class="num">平均绝对误差</th><th class="num">偏差（实际/目标）</th><th class="num">当前校正幅度</th></tr></thead><tbody>` +
    V.keys.map(k=>`<tr><td>${esc(k.key)}</td><td class="num">${k.n}</td><td class="num">${pct(k.pred_return)}</td><td class="num ${k.real_return>=0?'pos':'neg'}">${pct(k.real_return)}</td>
      <td class="num">${pct(k.mae).replace('+','')}</td><td class="num">${pct(Math.exp(k.bias)-1)}</td><td class="num"><b>${pct(Math.exp(k.correction)-1)}</b></td></tr>`).join('') + '</tbody>';
  $('#valGroups').innerHTML = `<thead><tr><th>首次建议</th><th>拍卖行</th><th>物品</th><th>事件</th><th>最后建议</th><th class="num">预测收益</th><th class="num">实际收益</th><th class="num">目标价</th><th class="num">实际卖价（中位）</th><th>结果</th></tr></thead><tbody>` +
    V.groups.map(g=>`<tr><td>${g.first_date.slice(5)}</td><td>${esc(g.house.split('·')[1]||g.house).replace('(TSM)','')}</td><td>${esc(g.item)}</td><td>${esc(g.event.split('：')[0])}</td>
      <td><span class="pill ${actionClass(g.last_action)}">${esc(g.last_action)}</span></td><td class="num">${pct(g.pred_return)}</td>
      <td class="num ${g.real_return>=0?'pos':'neg'}">${pct(g.real_return)}</td><td class="num">${gold(g.pred_target)}</td><td class="num">${gold(g.sell_median)}</td>
      <td>${g.hit==null?'–':(g.hit>=0.5?'✓ 对':'✗ 错')}${g.hit!=null && g.hit>0 && g.hit<1? ` <span class="sub">(${Math.round(g.hit*100)}% 的天数)</span>`:''}</td></tr>`).join('') + '</tbody>';
}
renderValidation();
function renderLead(){
  const L = D.lead; if(!L || !D.ref_region || !L.houses){ $('#leadWrap').style.display='none'; return; }
  const h = L.houses && L.houses[house];
  const eu = (H().name||'');
  $('#leadWrap').style.display='';
  const M = L.model || {};
  const bt = M.backtest, f2 = x => x==null? '–' : (x>=0?'+':'')+x.toFixed(2);
  $('#leadTiles').innerHTML = [
    ['美服领先系数 a', f2(M.a) + `<div class="k">${M.n? `实测 ${f2(M.a_hat)}${M.a_ci? `，95% 区间 [${f2(M.a_ci[0])}, ${f2(M.a_ci[1])}]`:''}` : '还没有历史样本，用先验 0.5'}</div>`],
    ['美服领先是否成立', M.n? (M.us_lead_significant? '<span class="pos">显著</span>' : '尚未证实') + `<div class="k">${M.n} 个样本 / ${M.days||0} 天</div>` : '–'],
    ['欧服自身回调系数 b', f2(M.b) + `<div class="k">负数 = 欧服涨多了第二天会回落</div>`],
    ['反向对照（欧服“领先”美服）', f2(M.placebo_a) + `<div class="k">应接近 0；和 a 差不多大说明 a 只是噪声</div>`],
  ].map(([k,v])=>`<div class="card tile"><div class="k">${k}</div><div class="v">${v}</div></div>`).join('');
  if(L.error){ $('#leadMsg').textContent = '计算出错：' + L.error; $('#lead').innerHTML=''; return; }
  if(!h){ $('#leadMsg').textContent = (/\(TSM\)$/.test(eu) && eu.startsWith(D.ref_region.toUpperCase()))
      ? '这是美服（参考）拍卖行，信号显示在对应的欧服拍卖行下。'
      : '美服数据还不够：需要美服和欧服同一规则集、同一阵营各有至少 24 小时的数据，才能开始计算。'; $('#lead').innerHTML=''; return; }
  const age = t => t? Math.round((NOW-t)/3600)+' 小时前' : '–';
  $('#leadMsg').textContent = `欧服 ${h.slug} ↔ 美服 ${h.slug}。数据新鲜度：美服 ${age(h.us_last)}，欧服 ${age(h.eu_last)}。当前有 ${h.n_signals} 个预测幅度 ≥8% 的信号（下表最多列 40 个）。`;
  $('#lead').innerHTML = h.rows.length? `<thead><tr><th>物品</th><th>建议</th><th class="num">美服 24h</th><th class="num">欧服 24h</th><th class="num">美服贡献</th><th class="num">欧服回调贡献</th><th>主要来源</th><th class="num">预测欧服明天</th><th class="num">扣费后</th><th class="num">欧服现价</th><th class="num">目标价</th><th class="num">估计日成交</th></tr></thead><tbody>` +
    h.rows.map(r=>`<tr><td>${esc(r.name)}</td><td><span class="pill ${r.pred>0?'a-buy':'a-sell'}">${esc(r.action)}</span></td>
      <td class="num">${pct(r.us_change)}</td><td class="num">${pct(r.eu_change)}</td><td class="num">${pct(r.us_part,1)}</td><td class="num">${pct(r.eu_part,1)}</td><td>${esc(r.driver)}</td>
      <td class="num ${r.pred>0?'pos':'neg'}">${pct(r.pred,1)}</td><td class="num">${pct(r.net,1)}</td><td class="num">${gold(r.eu_price)}</td><td class="num">${gold(r.target)}</td><td class="num">${Math.round(r.daily_volume)}</td></tr>`).join('') + '</tbody>'
    : '<tr><td class="sub">目前没有超过阈值的信号</td></tr>';
}
function renderAll(){ renderLead(); renderIntra(); const rb=document.querySelector('#ranges button[data-r="24h"]'); if(rb) rb.textContent = TSM()? '近 48 小时' : '日内';
  renderOpps(); renderTimeline(); renderHeat(); renderItems(); selectItem(itemId); }
renderAll();
</script>
</body>
</html>
"""
