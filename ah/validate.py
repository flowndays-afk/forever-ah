"""Prediction log + after-the-fact validation + bias correction.

1. record():   once per (UTC) day, every recommendation (including "不划算") is appended to
               data/predictions/<date>.jsonl — exactly what the dashboard showed that day.
2. evaluate(): when a prediction's sell window is over, look up what the market actually did in
               that window (median price = what you could realistically have sold at) and score it.
3. corrections_for(): per event-kind:tag, the systematic error log(actual / predicted target),
               shrunk toward 0 until there's enough evidence, fed back into opportunities().

Predictions of the same item for the same event made on different days are strongly correlated,
so statistics are computed on (house, item, event) groups, not on raw daily rows.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import statistics
from collections import defaultdict
from pathlib import Path

from .config import Settings

DAY = 86400
BIAS_PRIOR_N = 5  # a correction needs about this many independent (item, event) outcomes to count fully


def _dir(settings: Settings) -> Path:
    raw = settings.raw.get("storage", {})
    p = Path(raw.get("pred_dir", "data/predictions"))
    from .config import ROOT
    return p if p.is_absolute() else ROOT / p


def _d(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


def _ts(d: dt.date) -> int:
    return int(dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc).timestamp())


def load(settings: Settings, until: int | None = None) -> list[dict]:
    out = []
    for p in sorted(_dir(settings).glob("*.jsonl")):
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                if until is None or r["made_at"] <= until:
                    out.append(r)
    return out


def record(con, settings: Settings, now: int, log=print) -> int:
    """Append today's recommendations (once per day per house)."""
    from . import analysis as A
    day = dt.datetime.fromtimestamp(now, dt.timezone.utc).date()
    path = _dir(settings) / f"{day.isoformat()}.jsonl"
    existing = [r for r in load(settings) if r["date"] == day.isoformat()]
    done = {r["house_id"] for r in existing if r.get("kind") != "us_lead"}
    primary = settings.raw.get("tsm", {}).get("region", "eu").upper()
    rows = []
    for h in A.houses(con):
        if h["house_id"] in done or not h["n"]:
            continue
        if str(h["name"]).endswith("(TSM)") and not str(h["name"]).startswith(primary + " "):
            continue  # reference (US) houses: data only, no recommendations
        for o in A.opportunities(con, settings, h["house_id"], now):
            if not o.get("event_id"):
                continue
            rows.append({
                "made_at": now, "date": day.isoformat(), "house_id": h["house_id"], "house": h["name"],
                "item_id": o["item_id"], "item": o["item"], "event_id": o["event_id"], "event": o["event"],
                "kind": o.get("kind"), "tag": o["tag"], "action": o["action"], "phase": o["phase"],
                "price_now": o["price_now"], "buy_limit": o["buy_limit"], "target": o["target"],
                "baseline": o["baseline_30d"], "expected_move": o["expected_move"], "expected_src": o["expected_src"],
                "net_return": o["net_return"], "sell_window": o["sell_window"], "confidence": o["confidence"]})
    # lead-lag signals: once a day, after the US evening (see leadlag.REF_HOUR_UTC)
    from . import leadlag
    hour = dt.datetime.fromtimestamp(now, dt.timezone.utc).hour
    if (settings.raw.get("leadlag", {}).get("enabled", True) and hour >= leadlag.REF_HOUR_UTC
            and not any(r.get("kind") == "us_lead" for r in existing)):
        sig = leadlag.signals(con, settings, now)
        if any(h["rows"] for h in sig["houses"].values()) or sig["houses"]:
            names = {h["house_id"]: h["name"] for h in A.houses(con)}
            for o in leadlag.as_predictions(sig, now):
                rows.append({"made_at": now, "date": day.isoformat(), "house": names.get(o["house_id"], ""),
                             **{k: o[k] for k in ("house_id", "item_id", "item", "event_id", "event", "kind", "tag",
                                                  "action", "phase", "price_now", "buy_limit", "target",
                                                  "expected_move", "expected_src", "net_return", "sell_window",
                                                  "confidence")},
                             "baseline": None})
    if rows:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
    log(f"  记录预测: {len(rows)} 条 → {path.name}" if rows else "  没有新的预测需要记录（今天已记录过，或数据还不够）")
    return len(rows)


def _hit(action: str, realized: float) -> bool | None:
    if action.startswith("买入"):
        return realized > 0
    if action == "不划算":
        return realized < 0.08   # we said "not worth it" — right if buying would indeed not have paid 8%+
    return None


def evaluate(con, settings: Settings, now: int) -> list[dict]:
    """Score every prediction whose sell window has ended by `now`."""
    from . import analysis as A
    cut = settings.pricing.get("ah_cut", 0.05)
    today = dt.datetime.fromtimestamp(now, dt.timezone.utc).date()
    out = []
    cache: dict[tuple, list] = {}
    for p in load(settings, until=now):
        a, b = _d(p["sell_window"][0]), _d(p["sell_window"][1])
        if b >= today:
            continue
        key = (p["house_id"], p["item_id"], p["sell_window"][0], p["sell_window"][1])
        if key not in cache:
            cache[key] = [r["price"] for r in A.hourly(con, p["house_id"], p["item_id"], _ts(a), _ts(b) + DAY - 1) if r["price"]]
            if not cache[key]:  # items outside the watchlist (lead-lag signals): read TSM rows directly
                from .leadlag import _series
                from .tsm import slug_for_house
                slug = slug_for_house(con, p["house_id"])
                if slug:
                    s = _series(con, slug, _ts(a), _ts(b) + DAY - 1).get(p["item_id"])
                    cache[key] = list(s[1]) if s else []
        prices = cache[key]
        if len(prices) < 2:
            out.append({**p, "status": "缺数据"})
            continue
        sell = statistics.median(prices)
        realized = sell * (1 - cut) / p["price_now"] - 1
        out.append({**p, "status": "已验证", "sell_median": sell, "sell_best": A._q(prices, 0.9),
                    "realized_return": realized, "error": realized - p["net_return"],
                    "log_err": math.log(sell / p["target"]), "hit": _hit(p["action"], realized)})
    return out


def _groups(evals: list[dict]) -> list[dict]:
    """Collapse daily repeats into one record per (house, item, event): average of its days."""
    g: dict[tuple, list[dict]] = defaultdict(list)
    for e in evals:
        if e["status"] == "已验证":
            g[(e["house_id"], e["item_id"], e["event_id"])].append(e)
    out = []
    for rs in g.values():
        rs.sort(key=lambda r: r["made_at"])
        first = rs[0]
        buys = [r for r in rs if r["action"].startswith("买入")]
        out.append({
            "house": first["house"], "house_id": first["house_id"], "item": first["item"], "item_id": first["item_id"],
            "event": first["event"], "event_id": first["event_id"], "kind": first["kind"], "tag": first["tag"],
            "days": len(rs), "first_date": first["date"], "last_action": rs[-1]["action"],
            "pred_return": statistics.mean(r["net_return"] for r in rs),
            "real_return": statistics.mean(r["realized_return"] for r in rs),
            "pred_target": statistics.mean(r["target"] for r in rs), "sell_median": first["sell_median"],
            "log_err": statistics.mean(r["log_err"] for r in rs),
            "buy_days": len(buys), "buy_hit": (statistics.mean(r["hit"] for r in buys) if buys else None),
            "hit": statistics.mean(r["hit"] for r in rs if r["hit"] is not None) if any(r["hit"] is not None for r in rs) else None,
        })
    return out


def summary(con, settings: Settings, now: int) -> dict:
    evals = evaluate(con, settings, now)
    groups = _groups(evals)
    all_preds = load(settings, until=now)
    pending = sum(1 for p in all_preds if _d(p["sell_window"][1]) >= dt.datetime.fromtimestamp(now, dt.timezone.utc).date())
    by_key: dict[str, list[dict]] = defaultdict(list)
    for g in groups:
        by_key[f"{g['kind']}:{g['tag']}"].append(g)
    keys = []
    for k, gs in sorted(by_key.items()):
        errs = [g["log_err"] for g in gs]
        keys.append({"key": k, "n": len(gs), "bias": statistics.mean(errs),
                     "correction": sum(errs) / (len(errs) + BIAS_PRIOR_N),
                     "pred_return": statistics.mean(g["pred_return"] for g in gs),
                     "real_return": statistics.mean(g["real_return"] for g in gs),
                     "mae": statistics.mean(abs(g["real_return"] - g["pred_return"]) for g in gs)})
    buys = [g for g in groups if g["buy_days"]]
    return {
        "n_predictions": len(all_preds), "n_pending": pending,
        "n_evaluated_rows": sum(e["status"] == "已验证" for e in evals),
        "n_missing": sum(e["status"] == "缺数据" for e in evals),
        "n_groups": len(groups),
        "buy_groups": len(buys),
        "buy_hit_rate": statistics.mean(g["buy_hit"] for g in buys) if buys else None,
        "buy_pred_return": statistics.mean(g["pred_return"] for g in buys) if buys else None,
        "buy_real_return": statistics.mean(g["real_return"] for g in buys) if buys else None,
        "overall_hit_rate": statistics.mean(g["hit"] for g in groups if g["hit"] is not None)
        if any(g["hit"] is not None for g in groups) else None,
        "mae": statistics.mean(abs(g["real_return"] - g["pred_return"]) for g in groups) if groups else None,
        "keys": keys,
        "groups": sorted(groups, key=lambda g: (g["first_date"], g["item"]), reverse=True),
        "first_prediction": min((p["date"] for p in all_preds), default=None),
    }


_CACHE: dict[tuple, dict] = {}


def corrections_for(settings: Settings, house: int, now: int, con=None) -> dict[str, dict]:
    """{ 'raid_unlock:raid_consumables': {'bias': log-factor, 'n': k} } pooled over all houses."""
    if con is None:
        return {}
    preds = load(settings, until=now)
    if not preds:
        return {}
    key = (id(con), now, len(preds))
    if key not in _CACHE:
        s = summary(con, settings, now)
        _CACHE[key] = {k["key"]: {"bias": k["correction"], "n": k["n"]} for k in s["keys"] if k["n"] > 0}
    return _CACHE[key]


def next_check_date(settings: Settings, now: int) -> str | None:
    today = dt.datetime.fromtimestamp(now, dt.timezone.utc).date()
    ends = [_d(p["sell_window"][1]) for p in load(settings, until=now) if _d(p["sell_window"][1]) >= today]
    return (min(ends) + dt.timedelta(days=1)).isoformat() if ends else None
