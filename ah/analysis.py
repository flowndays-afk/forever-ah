"""Series queries, event studies, event<->item correlation map, investment opportunities."""
from __future__ import annotations

import datetime as dt
import math
import sqlite3
import statistics
from collections import defaultdict

from .config import Settings
from .events import Event, Impact, load_events, load_impacts

DAY = 86400


def _date(ts: int) -> dt.date:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).date()


def _q(vals: list[float], q: float) -> float:
    s = sorted(vals)
    if not s:
        raise ValueError
    i = min(len(s) - 1, max(0, round(q * (len(s) - 1))))
    return s[i]


# ---------------------------------------------------------------- queries

def houses(con: sqlite3.Connection) -> list[dict]:
    rows = con.execute("""SELECT h.house_id, h.name, COUNT(s.ts) n, MAX(s.ts) last FROM houses h
                          LEFT JOIN snapshots s USING(house_id) GROUP BY h.house_id ORDER BY h.house_id""").fetchall()
    return [dict(r) for r in rows]


def default_house(con: sqlite3.Connection) -> int | None:
    hs = houses(con)
    return max(hs, key=lambda h: h["n"])["house_id"] if hs else None


def hourly(con, house: int, item: int, since: int, until: int | None = None) -> list[dict]:
    rows = con.execute("""SELECT ts, price, price_src, market_ask, floor_ask, min_ask, trade_price, sold_qty, total_qty
                          FROM item_hourly WHERE house_id=? AND item_id=? AND ts>=? AND ts<=? ORDER BY ts""",
                       (house, item, since, until or 2 ** 62)).fetchall()
    return [dict(r) for r in rows]


def daily(con, house: int, item: int, since: int, until: int | None = None) -> list[dict]:
    by_day: dict[dt.date, list[dict]] = defaultdict(list)
    for r in hourly(con, house, item, since, until):
        if r["price"]:
            by_day[_date(r["ts"])].append(r)
    out = []
    for d in sorted(by_day):
        rs = by_day[d]
        prices = [r["price"] for r in rs]
        out.append({"date": d, "price": statistics.median(prices), "low": _q(prices, 0.1), "high": _q(prices, 0.9),
                    "sold": sum(r["sold_qty"] or 0 for r in rs), "ask": statistics.median(
                        [r["market_ask"] for r in rs if r["market_ask"]] or prices), "hours": len(rs)})
    return out


def latest_price(con, house: int, item: int, now: int) -> float | None:
    rs = [r["price"] for r in hourly(con, house, item, now - 6 * 3600, now) if r["price"]]
    if not rs:  # sparse sources (TSM updates every few hours): take the latest point of the last day
        rs = [r["price"] for r in hourly(con, house, item, now - 24 * 3600, now) if r["price"]][-1:]
    return statistics.median(rs) if rs else None


def _tsm_region_for(con, house: int) -> str | None:
    row = con.execute("SELECT name FROM houses WHERE house_id=?", (house,)).fetchone()
    if row and row[0].endswith("(TSM)"):
        return row[0].split(" ")[0].lower()
    return None


def daily_volume(con, house: int, item: int, since: int, until: int, share: float = 1.0) -> list[dict]:
    """Units sold per day. TSM houses: region soldPerDay x share-of-region; otherwise inferred from snapshots."""
    region = _tsm_region_for(con, house)
    if region:
        rows = con.execute("""SELECT ts, sold_per_day, sale_rate, avg_sale FROM tsm_region
                              WHERE region=? AND item_id=? AND ts BETWEEN ? AND ? ORDER BY ts""",
                           (region, item, since, until)).fetchall()
        return [{"date": _date(r["ts"]), "sold": (r["sold_per_day"] or 0) * share, "sale_rate": r["sale_rate"],
                 "avg_sale": r["avg_sale"], "source": "tsm-region"} for r in rows]
    by_day: dict[dt.date, float] = defaultdict(float)
    for r in hourly(con, house, item, since, until):
        by_day[_date(r["ts"])] += r["sold_qty"] or 0
    return [{"date": d, "sold": v, "sale_rate": None, "avg_sale": None, "source": "inferred"} for d, v in sorted(by_day.items())]


def avg_daily_volume(con, settings: Settings, house: int, item: int, now: int, days: int = 7) -> float:
    share = settings.raw.get("tsm", {}).get("volume_share", 0.25)
    v = daily_volume(con, house, item, now - days * DAY, now, share)
    if not v:
        return 0.0
    if v[0]["source"] == "tsm-region":
        return statistics.mean(x["sold"] for x in v)
    return sum(x["sold"] for x in v) / days


def hour_profile(con, house: int, items: list[int], now: int, days: int = 30, tz_offset_h: int = 1) -> dict:
    """Average deviation of price from its own ±24h median, by 3-hour slot of the (local) day."""
    out = {}
    for iid in items:
        rows = [r for r in hourly(con, house, iid, now - days * DAY, now) if r["price"]]
        devs: dict[int, list[float]] = defaultdict(list)
        for r in rows:
            nb = [x["price"] for x in rows if abs(x["ts"] - r["ts"]) <= DAY]
            if len(nb) < 3:
                continue
            slot = ((r["ts"] // 3600 + tz_offset_h) % 24) // 3
            devs[slot].append(math.log(r["price"] / statistics.median(nb)))
        allv = [x for v in devs.values() for x in v]
        center = statistics.mean(allv) if allv else 0.0  # remove the item's overall skew so slots compare to each other
        out[iid] = {s: (math.exp(statistics.mean(v) - center) - 1, len(v)) for s, v in devs.items()}
    return out


# ---------------------------------------------------------------- event study

def event_study(days: list[dict], ev: Event, lead: int, lag: int) -> dict | None:
    """Price move into/through an event vs. the pre-event baseline."""
    s = ev.start
    # baseline = "normal" days around the event: up to 3 weeks before the run-up, plus (if the history
    # before is short, e.g. right after launch) the 2 weeks after the event effect has faded
    base = [d["price"] for d in days if s - dt.timedelta(days=lead + 21) <= d["date"] < s - dt.timedelta(days=lead)]
    if len(base) < 7:
        base += [d["price"] for d in days
                 if ev.end + dt.timedelta(days=lag + 3) < d["date"] <= ev.end + dt.timedelta(days=lag + 17)]
    win = [d for d in days if s - dt.timedelta(days=lead) <= d["date"] <= s + dt.timedelta(days=lag)]
    after = [d["price"] for d in days if ev.end + dt.timedelta(days=lag) < d["date"] <= ev.end + dt.timedelta(days=lag + 7)]
    if len(base) < 4 or len(win) < 3:
        return None
    b = statistics.median(base)
    peak = max(win, key=lambda d: d["price"])
    return {
        "baseline": b,
        "impact": statistics.median([d["price"] for d in win]) / b - 1,
        "peak": peak["price"] / b - 1,
        "peak_day": (peak["date"] - s).days,
        "after": (statistics.median(after) / b - 1) if len(after) >= 3 else None,
    }


def _matching(item_tags: list[str], kind: str, impacts: dict[str, dict[str, Impact]]) -> tuple[str, Impact] | None:
    for t in item_tags:
        if t in impacts.get(kind, {}):
            return t, impacts[kind][t]
    return None


def correlation_map(con, settings: Settings, house: int, now: int) -> dict:
    """events x items. Each cell: mapped prior (if any) + realized move (if the event is in the data)."""
    events = load_events(settings)
    impacts = load_impacts(settings)
    today = _date(now)
    first = con.execute("SELECT MIN(ts) FROM item_hourly WHERE house_id=?", (house,)).fetchone()[0] or now
    days_by_item = {w.id: daily(con, house, w.id, first, now) for w in settings.watchlist}
    cells = []
    learned: dict[tuple[str, str], dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    priors: dict[tuple[str, str], float] = {}
    for ev in events:
        if ev.start > today + dt.timedelta(days=settings.analysis.get("horizon_days", 30)) or ev.end < _date(first):
            continue
        for w in settings.watchlist:
            m = _matching(w.tags, ev.kind, impacts)
            lead, lag = (m[1].lead_days, m[1].lag_days) if m else (7, 7)
            realized = None
            if ev.start + dt.timedelta(days=lag) <= today:  # window complete
                realized = event_study(days_by_item[w.id], ev, lead, lag)
            if m and realized:
                learned[(ev.kind, m[0])][ev.id].append(realized["impact"])
                priors[(ev.kind, m[0])] = m[1].prior_pct if m[1].direction == "up" else -m[1].prior_pct
            discovered = (not m) and realized is not None and abs(realized["impact"]) >= 0.15
            if m or discovered:
                cells.append({"event": ev.id, "item": w.id, "tag": m[0] if m else None,
                              "prior": (m[1].prior_pct if m[1].direction == "up" else -m[1].prior_pct) if m else None,
                              "realized": realized["impact"] if realized else None,
                              "peak": realized["peak"] if realized else None,
                              "peak_day": realized["peak_day"] if realized else None,
                              "source": "mapped" if m else "discovered"})
    return {"events": [e.to_dict() for e in events if any(c["event"] == e.id for c in cells)],
            "cells": cells,
            "learned": {f"{k}:{t}": shrink(priors[(k, t)], [statistics.mean(v) for v in evs.values()])
                        for (k, t), evs in learned.items()},
            "learned_n": {f"{k}:{t}": len(evs) for (k, t), evs in learned.items()}}


PRIOR_WEIGHT = 2.0  # the prior counts as this many past events


def shrink(prior: float, observations: list[float], k: float = PRIOR_WEIGHT) -> float:
    """Bayesian-style average: with 0 observations -> prior; with many -> their mean."""
    return (prior * k + sum(observations)) / (k + len(observations))


# ---------------------------------------------------------------- opportunities

def theil_sen(points: list[tuple[float, float]]) -> float:
    """Robust slope (median of pairwise slopes)."""
    sl = [(y2 - y1) / (x2 - x1) for i, (x1, y1) in enumerate(points) for (x2, y2) in points[i + 1:] if x2 != x1]
    return statistics.median(sl) if sl else 0.0


TREND_TAU = 7.0  # days: a trend is extrapolated with this decay so a launch-week slide isn't projected forever


def project(level: float, slope_per_day: float, days_ahead: float) -> float:
    if days_ahead <= 0:
        return level
    return level * math.exp(slope_per_day * TREND_TAU * (1 - math.exp(-days_ahead / TREND_TAU)))


def opportunities(con, settings: Settings, house: int, now: int, with_corrections: bool = True) -> list[dict]:
    cfg, pcfg = settings.analysis, settings.pricing
    cut = pcfg.get("ah_cut", 0.05)
    today = _date(now)
    horizon = today + dt.timedelta(days=cfg.get("horizon_days", 30))
    impacts = load_impacts(settings)
    cmap = correlation_map(con, settings, house, now)
    learned = cmap["learned"]
    from .validate import corrections_for
    corrections = corrections_for(settings, house, now, con=con) if with_corrections else {}
    out = []

    all_events = load_events(settings)
    for w in settings.watchlist:
        days = daily(con, house, w.id, now - 30 * DAY, now)
        cur = latest_price(con, house, w.id, now)
        if not days or not cur:
            continue
        # "normal" price: last 30 days minus the windows of past events that move this item
        windows = []
        for ev in all_events:
            m = _matching(w.tags, ev.kind, impacts)
            if m and ev.start <= today:
                windows.append((ev.start - dt.timedelta(days=m[1].lead_days), ev.end + dt.timedelta(days=m[1].lag_days)))
        normal = [d for d in days if not any(a <= d["date"] <= b for a, b in windows)]
        # young economy: prefer the last 14 "normal" days so launch-week prices don't inflate the baseline
        recent_normal = [d["price"] for d in normal if d["date"] > today - dt.timedelta(days=14)]
        pool = recent_normal if len(recent_normal) >= 5 else [d["price"] for d in normal]
        base = statistics.median(pool if len(pool) >= 5 else [d["price"] for d in days])
        if len(days) < 5:
            # not enough own history yet (e.g. first days of collection): fall back to TSM's own long-run
            # average (`historical`, stored in median_ask for TSM houses) as the "normal" level
            # min(marketValue, historical): for a falling item the older average is inflated by launch prices,
            # for a rising one marketValue may already contain the pre-event run-up
            hist_rows = [min(r[0], r[1]) for r in con.execute(
                "SELECT median_ask, market_ask FROM item_hourly WHERE house_id=? AND item_id=? AND price_src LIKE 'tsm%' "
                "ORDER BY ts DESC LIMIT 3", (house, w.id)) if r[0] and r[1]]
            if hist_rows:
                base = statistics.median(hist_rows)
        # trend over the last 14 normal days (robust). New-game economies deflate fast; a falling trend
        # is projected forward (decaying), a rising one is NOT (it may already be the event run-up).
        tr = [d for d in normal if d["date"] > today - dt.timedelta(days=14)]
        slope = theil_sen([((d["date"] - today).days, math.log(d["price"])) for d in tr]) if len(tr) >= 5 else 0.0
        trend_week = math.exp(slope * 7) - 1
        level_now = statistics.median([d["price"] for d in tr[-3:]]) if len(tr) >= 3 else cur
        recent = hourly(con, house, w.id, now - 7 * DAY, now)
        vol7 = avg_daily_volume(con, settings, house, w.id, now)
        p25 = _q([r["price"] for r in recent if r["price"]] or [cur], 0.25)
        liquid = vol7 >= cfg.get("min_daily_volume", 5)

        for ev in all_events:
            m = _matching(w.tags, ev.kind, impacts)
            if not m:
                continue
            tag, imp = m
            sell_end = ev.start + dt.timedelta(days=imp.lag_days)
            if ev.start > horizon or sell_end < today:
                continue
            buy_by = ev.start - dt.timedelta(days=imp.lead_days)
            key = f"{ev.kind}:{tag}"
            exp = learned.get(key, imp.prior_pct)
            exp_src = f"实测×{cmap['learned_n'][key]}+先验" if key in learned else "先验假设"
            if imp.direction == "down":
                exp = -abs(exp)
            sell_at = ev.start + dt.timedelta(days=1)
            if slope < 0:
                normal_at_event = project(level_now, slope, (sell_at - today).days)
            else:
                normal_at_event = base
            target = normal_at_event * (1 + exp)
            corr = corrections.get(key)
            if corr:  # systematic error measured on past predictions of this kind (see validate.py)
                target *= math.exp(corr["bias"])
                exp_src += f"，已校正{math.exp(corr['bias']) - 1:+.0%}"
            ret = target * (1 - cut) / cur - 1
            if today < buy_by:
                phase = "建仓期"
            elif today < ev.start:
                phase = "上涨期（已过最佳买点）"
            else:
                phase = "卖出窗口"
            if imp.direction == "down":
                action = "提前卖出" if today < ev.start else "观望"
            elif phase == "卖出窗口":
                action = "卖出" if cur >= target * 0.95 else "持有/挂单"
            elif ret >= 0.08 and liquid:
                action = "买入"
            elif ret >= 0.08:
                action = "买入（量小）"
            else:
                action = "不划算"
            conf = (min(1.0, 0.6 + 0.2 * cmap["learned_n"].get(key, 0))) * (1.0 if ev.confidence == "confirmed" else 0.8)
            out.append({
                "item_id": w.id, "item": w.name, "event": ev.name, "event_id": ev.id, "event_start": ev.start.isoformat(),
                "tag": tag, "kind": ev.kind, "phase": phase, "action": action, "buy_by": buy_by.isoformat(),
                "sell_window": [max(ev.start - dt.timedelta(days=2), today).isoformat(), sell_end.isoformat()],
                "price_now": round(cur), "baseline_30d": round(normal_at_event), "premium_now": cur / (base if slope >= 0 else level_now) - 1,
                "trend_week": trend_week,
                "buy_limit": round(min(cur, p25)), "target": round(target), "expected_move": exp,
                "expected_src": exp_src, "net_return": ret, "daily_volume": round(vol7, 1),
                "suggested_qty": int(vol7 * imp.lag_days * cfg.get("max_volume_share", 0.2)),
                "confidence": round(conf, 2), "score": ret * conf if action.startswith("买入") else -1,
            })
            q = out[-1]["suggested_qty"]
            out[-1]["profit_est"] = round((target * (1 - cut) - min(cur, p25)) * q)

        # no-event dip: price well below its own 30-day range with healthy volume
        hist = [r["price"] for r in hourly(con, house, w.id, now - 30 * DAY, now)
                if r["price"] and not any(a <= _date(r["ts"]) <= b for a, b in windows)]
        has_event_buy = any(o["item_id"] == w.id and o["action"].startswith("买入") for o in out)
        if len(hist) >= 20 and liquid and not has_event_buy and trend_week > -0.05 and cur < _q(hist, 0.10):
            ret = base * (1 - cut) / cur - 1
            if ret >= 0.08:
                out.append({"item_id": w.id, "item": w.name, "event": "（无事件）低于 30 天常态", "event_id": None,
                            "event_start": None, "tag": None, "phase": "均值回归", "action": "买入（回调）",
                            "buy_by": today.isoformat(), "sell_window": [today.isoformat(), (today + dt.timedelta(days=14)).isoformat()],
                            "price_now": round(cur), "baseline_30d": round(base), "premium_now": cur / base - 1,
                            "trend_week": trend_week, "buy_limit": round(cur), "target": round(base), "expected_move": 0.0, "expected_src": "统计",
                            "net_return": ret, "daily_volume": round(vol7, 1), "suggested_qty": int(vol7 * 3),
                            "confidence": 0.4, "score": ret * 0.4,
                            "profit_est": round((base * (1 - cut) - cur) * int(vol7 * 3))})
    return sorted(out, key=lambda o: -o["score"])


# ---------------------------------------------------------------- intraday day/evening spreads (TSM houses)

def intraday_spreads(con, house: int, now: int, tz_offset_h: int = 1, days: int = 30, min_days: int = 7,
                     min_spd: float = 100, min_price: int = 1000, cut: float = 0.05,
                     day_hours=(8, 17), eve_hours=(18, 25)) -> dict:
    """For every liquid item in a TSM house: does it trade cheaper in the local daytime than in the
    evening (or the reverse), consistently, by more than the AH cut?

    day  = local [day_hours) ; evening = local [eve_hours) where 24/25 means past midnight (counted
    to the previous day). Per day: log(median evening / median day). Reports mean, median, win rate.
    """
    from .tsm import house_id_for
    region = _tsm_region_for(con, house)
    if not region:
        return {"available_days": 0, "rows": []}
    slug = next((s for (s,) in con.execute("SELECT DISTINCT slug FROM tsm_realm")
                 if s.startswith(region + "/") and house_id_for(region, s.split("/", 1)[1]) == house), None)
    if not slug:
        return {"available_days": 0, "rows": []}
    reg = {r["item_id"]: r for r in con.execute(
        "SELECT * FROM tsm_region WHERE region=? AND ts=(SELECT MAX(ts) FROM tsm_region WHERE region=?)", (region, region))}
    names = dict(con.execute("SELECT item_id, name FROM tsm_items").fetchall())
    since = now - days * DAY
    by_item: dict[int, dict] = defaultdict(lambda: defaultdict(dict))
    all_days = set()
    for iid, ts, p in con.execute("SELECT item_id, ts, recent FROM tsm_realm WHERE slug=? AND ts BETWEEN ? AND ? AND recent > 0",
                                  (slug, since, now)):
        g = reg.get(iid)
        if not g or (g["sold_per_day"] or 0) < min_spd or (g["market_value"] or 0) < min_price:
            continue
        local = dt.datetime.fromtimestamp(ts, dt.timezone.utc) + dt.timedelta(hours=tz_offset_h)
        h, d = local.hour, local.date()
        if day_hours[0] <= h < day_hours[1]:
            by_item[iid][d].setdefault("day", []).append(p)
            all_days.add(d)
        elif eve_hours[0] <= h < min(24, eve_hours[1]):
            by_item[iid][d].setdefault("eve", []).append(p)
        elif h < eve_hours[1] - 24:
            by_item[iid][d - dt.timedelta(days=1)].setdefault("eve", []).append(p)
    rows = []
    for iid, dd in by_item.items():
        sp = [math.log(statistics.median(v["eve"]) / statistics.median(v["day"])) for v in dd.values() if "day" in v and "eve" in v]
        if len(sp) < min_days:
            continue
        m, md = statistics.mean(sp), statistics.median(sp)
        up = sum(x > 0 for x in sp) / len(sp)
        direction = "day_to_eve" if md >= 0 else "eve_to_day"
        gross = math.exp(abs(md)) - 1          # use the median: robust to one-off spikes
        win = up if direction == "day_to_eve" else 1 - up
        net = (1 + gross) * (1 - cut) - 1
        g = reg[iid]
        rows.append({"item_id": iid, "name": names.get(iid, str(iid)), "direction": direction, "median": gross,
                     "mean": math.exp(m if direction == "day_to_eve" else -m) - 1, "win": win, "n": len(sp), "net": net,
                     "market_value": g["market_value"], "sold_per_day": g["sold_per_day"], "sale_rate": g["sale_rate"],
                     "stable": net > 0 and win >= 0.75 and len(sp) >= 10})
    rows.sort(key=lambda r: (-r["stable"], -r["net"] * r["win"]))
    return {"available_days": len(all_days), "min_days": min_days, "rows": rows,
            "day_hours": list(day_hours), "eve_hours": list(eve_hours)}
