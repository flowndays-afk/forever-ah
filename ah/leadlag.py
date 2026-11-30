"""US → EU lead-lag ("时间差") analysis.

New content and resets go live at the same moment worldwide — late evening in Europe, afternoon in
the US. US players get a full evening of play before most EU players log in, so US prices usually
react first. Assuming both player bases behave alike, the part of the US move that EU hasn't
mirrored yet is a forecast for EU's next day.

Signal (computed for every liquid item that exists on both sides, same ruleset-faction):
    gap  = log(US_now / US_24h_ago) − log(EU_now / EU_24h_ago)
    pred = β · gap          (expected EU log-change over the next 24 h)

β is fitted on our own history (pooled least squares through the origin over all items and days,
reference time 07:00 UTC = 08:00 CET, i.e. after the US evening) and shrunk toward a prior of 0.5
until there are enough observations. A backtest of past signals is reported alongside.
Signals are also logged in the prediction log (kind "us_lead") and get the same after-the-fact
validation / bias correction as event predictions.
"""
from __future__ import annotations

import bisect
import datetime as dt
import math
import statistics
from collections import defaultdict

from .config import Settings

DAY = 86400
HOUR = 3600
PRIOR_BETA = 0.5
PRIOR_N = 150          # prior counts as this many (item, day) observations
REF_HOUR_UTC = 7       # daily reference time for fitting: 07:00 UTC = 08:00 CET (after the US evening)
MAX_STALE = 12 * HOUR  # a snapshot older than this is not "the price at t"


def _cfg(settings: Settings) -> dict:
    t = settings.raw.get("tsm", {})
    return {"eu": t.get("region", "eu"), "us": t.get("reference_region", "us"),
            "realms": t.get("realms", []), "us_realms": t.get("reference_realms", t.get("realms", []))}


def pairs(con, settings: Settings) -> list[dict]:
    """EU house ↔ US house with the same ruleset-faction slug, if both have data."""
    from .tsm import house_id_for
    c = _cfg(settings)
    have = {s for (s,) in con.execute("SELECT DISTINCT slug FROM tsm_realm")}
    out = []
    for slug in c["realms"]:
        if f"{c['eu']}/{slug}" in have and f"{c['us']}/{slug}" in have:
            out.append({"slug": slug, "eu": f"{c['eu']}/{slug}", "us": f"{c['us']}/{slug}",
                        "eu_house": house_id_for(c["eu"], slug), "us_house": house_id_for(c["us"], slug)})
    return out


def _series(con, full_slug: str, since: int, until: int, k: float = 2.5) -> dict[int, tuple[list[int], list[float]]]:
    """item -> (sorted ts, prices). Price = recent unless it's a spike vs marketValue."""
    by: dict[int, list] = defaultdict(list)
    for iid, ts, rec, mv in con.execute(
            "SELECT item_id, ts, recent, market_value FROM tsm_realm WHERE slug=? AND ts BETWEEN ? AND ? ORDER BY ts",
            (full_slug, since, until)):
        p = rec if (rec and mv and abs(math.log(rec / mv)) <= math.log(k)) else (mv or rec)
        if p:
            by[iid].append((ts, p))
    return {i: ([t for t, _ in v], [p for _, p in v]) for i, v in by.items()}


def _at(s: tuple[list[int], list[float]] | None, t: int) -> float | None:
    if not s:
        return None
    ts, ps = s
    i = bisect.bisect_right(ts, t) - 1
    if i < 0 or t - ts[i] > MAX_STALE:
        return None
    return ps[i]


def _liquid(con, region: str, min_spd: float, min_price: int) -> dict[int, dict]:
    rows = con.execute("SELECT * FROM tsm_region WHERE region=? AND ts=(SELECT MAX(ts) FROM tsm_region WHERE region=?)",
                       (region, region)).fetchall()
    return {r["item_id"]: dict(r) for r in rows
            if (r["sold_per_day"] or 0) >= min_spd and (r["market_value"] or 0) >= min_price}


def _gap(us, eu, t) -> tuple[float, float, float] | None:
    u1, u0, e1, e0 = _at(us, t), _at(us, t - DAY), _at(eu, t), _at(eu, t - DAY)
    if None in (u1, u0, e1, e0):
        return None
    ru, re_ = math.log(u1 / u0), math.log(e1 / e0)
    return ru - re_, ru, re_


def fit(con, settings: Settings, now: int, days: int = 45, min_spd: float = 50, min_price: int = 500) -> dict:
    """Walk over past reference times, collect (gap, EU next-24h change) pairs, fit β, backtest."""
    c = _cfg(settings)
    liquid = _liquid(con, c["eu"], min_spd, min_price)
    xs, ys = [], []
    for p in pairs(con, settings):
        us_s = _series(con, p["us"], now - (days + 2) * DAY, now)
        eu_s = _series(con, p["eu"], now - (days + 2) * DAY, now)
        d0 = dt.datetime.fromtimestamp(now - days * DAY, dt.timezone.utc).date()
        for k in range(days):
            d = d0 + dt.timedelta(days=k)
            t = int(dt.datetime(d.year, d.month, d.day, REF_HOUR_UTC, tzinfo=dt.timezone.utc).timestamp())
            if t + DAY > now:
                break
            for iid in liquid:
                g = _gap(us_s.get(iid), eu_s.get(iid), t)
                e2 = _at(eu_s.get(iid), t + DAY)
                e1 = _at(eu_s.get(iid), t)
                if g and e2 and e1 and abs(g[0]) < 1.5:
                    xs.append(g[0])
                    ys.append(math.log(e2 / e1))
    n = len(xs)
    sxx = sum(x * x for x in xs)
    beta_hat = sum(x * y for x, y in zip(xs, ys)) / sxx if sxx > 0 else None
    beta = ((PRIOR_BETA * PRIOR_N + beta_hat * n) / (PRIOR_N + n)) if beta_hat is not None else PRIOR_BETA
    # backtest: big gaps only
    sig = [(x, y) for x, y in zip(xs, ys) if abs(x) >= 0.10]
    bt = None
    if sig:
        same = [(y > 0) == (x > 0) for x, y in sig]
        follow = [y / x for x, y in sig]  # fraction of the gap EU actually closed next day
        bt = {"n": len(sig), "direction_hit": statistics.mean(same), "median_follow": statistics.median(follow),
              "avg_eu_move_up": statistics.mean([y for x, y in sig if x > 0]) if any(x > 0 for x, _ in sig) else None,
              "avg_eu_move_down": statistics.mean([y for x, y in sig if x < 0]) if any(x < 0 for x, _ in sig) else None}
    corr = None
    if n >= 10 and statistics.pstdev(xs) > 0 and statistics.pstdev(ys) > 0:
        corr = statistics.correlation(xs, ys)
    return {"n": n, "beta_hat": beta_hat, "beta": beta, "prior_beta": PRIOR_BETA, "prior_n": PRIOR_N,
            "corr": corr, "backtest": bt}


def signals(con, settings: Settings, now: int, min_spd: float = 100, min_price: int = 1000,
            threshold: float = 0.08) -> dict:
    """Current signals for each EU house paired with a US house."""
    from .validate import corrections_for
    c = _cfg(settings)
    cut = settings.pricing.get("ah_cut", 0.05)
    model = fit(con, settings, now)
    beta = model["beta"]
    corr = corrections_for(settings, 0, now, con=con).get("us_lead:daily")
    bias = corr["bias"] if corr else 0.0
    liquid = _liquid(con, c["eu"], min_spd, min_price)
    names = dict(con.execute("SELECT item_id, name FROM tsm_items").fetchall())
    share = settings.raw.get("tsm", {}).get("volume_share", 0.25)
    out = {"model": model, "bias_correction": bias, "houses": {}}
    for p in pairs(con, settings):
        us_s = _series(con, p["us"], now - 2 * DAY - MAX_STALE, now)
        eu_s = _series(con, p["eu"], now - 2 * DAY - MAX_STALE, now)
        us_last = max((s[0][-1] for s in us_s.values() if s[0]), default=None)
        eu_last = max((s[0][-1] for s in eu_s.values() if s[0]), default=None)
        rows = []
        for iid, g in liquid.items():
            gp = _gap(us_s.get(iid), eu_s.get(iid), now)
            if not gp:
                continue
            gap, ru, re_ = gp
            pred = beta * gap + bias
            eu_now = _at(eu_s.get(iid), now)
            if pred > 0:
                action = "今天在欧服买，明天卖" if math.exp(pred) * (1 - cut) - 1 >= threshold else None
                net = math.exp(pred) * (1 - cut) - 1
            else:
                action = "欧服可能下跌：先卖/别买" if pred <= -threshold else None
                net = math.exp(pred) - 1
            if not action:
                continue
            rows.append({"item_id": iid, "name": names.get(iid, str(iid)), "us_change": math.exp(ru) - 1,
                         "eu_change": math.exp(re_) - 1, "gap": gap, "pred": math.exp(pred) - 1, "net": net,
                         "eu_price": eu_now, "target": eu_now * math.exp(pred), "action": action,
                         "daily_volume": (g["sold_per_day"] or 0) * share, "sale_rate": g["sale_rate"]})
        rows.sort(key=lambda r: -abs(r["pred"]))
        out["houses"][str(p["eu_house"])] = {"slug": p["slug"], "us_house": p["us_house"], "rows": rows[:40],
                                             "n_signals": len(rows), "us_last": us_last, "eu_last": eu_last}
    return out


def as_predictions(sig: dict, now: int) -> list[dict]:
    """Shape lead-lag buy signals like event predictions so validate.py can log & score them."""
    day = dt.datetime.fromtimestamp(now, dt.timezone.utc).date()
    tomorrow = (day + dt.timedelta(days=1)).isoformat()
    out = []
    for hid, h in sig["houses"].items():
        for r in h["rows"]:
            if not r["action"].startswith("今天"):
                continue
            out.append({"house_id": int(hid), "item_id": r["item_id"], "item": r["name"],
                        "event_id": f"us-lead-{day.isoformat()}", "event": "美服领先信号", "kind": "us_lead",
                        "tag": "daily", "action": "买入", "phase": "时间差", "price_now": round(r["eu_price"]),
                        "buy_limit": round(r["eu_price"]), "target": round(r["target"]), "baseline_30d": None,
                        "expected_move": r["pred"], "expected_src": "美服领先", "net_return": r["net"],
                        "sell_window": [tomorrow, tomorrow], "confidence": None})
    return out
