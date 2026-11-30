"""US → EU lead-lag ("时间差") analysis.

New content and resets go live at the same moment worldwide — late evening in Europe, afternoon in
the US. US players get a full evening of play before most EU players log in, so US prices usually
react first. Assuming both player bases behave alike, the part of the US move that EU hasn't
mirrored yet is a forecast for EU's next day.

Model (every liquid item present on both sides, same ruleset-faction):
    EU next-24h log-change = a · US past-24h log-change + b · EU past-24h log-change
`a` is the US-lead effect (prior 0.5, data takes over as it accumulates); `b` is EU's own reversal,
kept separate so mean reversion isn't mistaken for a lead. Reference time 07:00 UTC = 08:00 CET.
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


def _ols2(rows: list[tuple[float, float, float]]) -> tuple[float, float] | None:
    """y = a·x1 + b·x2 (no intercept)."""
    s11 = sum(x1 * x1 for x1, _, _ in rows); s22 = sum(x2 * x2 for _, x2, _ in rows)
    s12 = sum(x1 * x2 for x1, x2, _ in rows)
    s1y = sum(x1 * y for x1, _, y in rows); s2y = sum(x2 * y for _, x2, y in rows)
    det = s11 * s22 - s12 * s12
    if abs(det) < 1e-12:
        return None
    return (s1y * s22 - s2y * s12) / det, (s2y * s11 - s1y * s12) / det


def fit(con, settings: Settings, now: int, days: int = 45, min_spd: float = 50, min_price: int = 500,
        boot: int = 200) -> dict:
    """Fit  EU_next = a·US_24h + b·EU_24h  on past reference times.

    `a` is the genuine "US leads" effect; `b` captures EU's own reversal (TSM's `recent` is a noisy
    single-scan value, so a jump tends to partly undo itself). Keeping them apart matters: a model on
    the gap (US − EU) alone would happily sell mean reversion as a US lead. A placebo (does EU "lead"
    the US by the same measure?) and a day-clustered bootstrap interval for `a` are reported.
    """
    import random
    c = _cfg(settings)
    liquid = _liquid(con, c["eu"], min_spd, min_price)
    obs: list[tuple[dt.date, float, float, float, float]] = []   # day, rUS, rEU, yEU, yUS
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
                u = us_s.get(iid); e = eu_s.get(iid)
                v = [_at(u, t), _at(u, t - DAY), _at(e, t), _at(e, t - DAY), _at(e, t + DAY), _at(u, t + DAY)]
                if None in v:
                    continue
                r = (math.log(v[0] / v[1]), math.log(v[2] / v[3]), math.log(v[4] / v[2]), math.log(v[5] / v[0]))
                if max(abs(x) for x in r) < 1.5:
                    obs.append((d,) + r)
    n = len(obs)
    est = _ols2([(o[1], o[2], o[3]) for o in obs]) if n >= 30 else None
    placebo = _ols2([(o[2], o[1], o[4]) for o in obs]) if n >= 30 else None
    a_hat, b_hat = est if est else (None, None)
    a = ((PRIOR_BETA * PRIOR_N + a_hat * n) / (PRIOR_N + n)) if a_hat is not None else PRIOR_BETA
    b = (b_hat * n / (PRIOR_N + n)) if b_hat is not None else 0.0
    ci = None
    days_seen = sorted({o[0] for o in obs})
    if est and len(days_seen) >= 5:
        rnd = random.Random(0)
        by = defaultdict(list)
        for o in obs:
            by[o[0]].append((o[1], o[2], o[3]))
        vals = []
        for _ in range(boot):
            r = _ols2([x for d in (rnd.choice(days_seen) for _ in days_seen) for x in by[d]])
            if r:
                vals.append(r[0])
        vals.sort()
        ci = [vals[int(0.025 * len(vals))], vals[int(0.975 * len(vals)) - 1]]
    bt = None
    sig = [o for o in obs if abs(a * o[1] + b * o[2]) >= 0.08]
    if sig:
        bt = {"n": len(sig), "direction_hit": statistics.mean((o[3] > 0) == (a * o[1] + b * o[2] > 0) for o in sig)}
    # "US leads" only if a is clearly positive AND clearly bigger than the placebo (EU "leading" US by the
    # same measure) — otherwise it's just both markets drifting together
    significant = bool(ci and placebo and ci[0] > max(0.0, placebo[0]))
    return {"n": n, "days": len(days_seen), "a": a, "a_hat": a_hat, "a_ci": ci, "b": b, "b_hat": b_hat,
            "placebo_a": placebo[0] if placebo else None, "prior_a": PRIOR_BETA, "prior_n": PRIOR_N,
            "us_lead_significant": significant, "backtest": bt,
            # kept for older callers / dashboard
            "beta": a, "beta_hat": a_hat, "corr": None}


def signals(con, settings: Settings, now: int, min_spd: float = 100, min_price: int = 1000,
            threshold: float = 0.08) -> dict:
    """Current signals for each EU house paired with a US house."""
    from .validate import corrections_for
    c = _cfg(settings)
    cut = settings.pricing.get("ah_cut", 0.05)
    model = fit(con, settings, now)
    a, b = model["a"], model["b"]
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
            us_part, eu_part = a * ru, b * re_
            pred = us_part + eu_part + bias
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
                         "us_part": math.exp(us_part) - 1, "eu_part": math.exp(eu_part) - 1,
                         "driver": "美服领先" if abs(us_part) >= abs(eu_part) else "欧服回调",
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
