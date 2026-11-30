"""Robust price statistics and sale inference.

The Blizzard API only exposes *current listings*, never completed sales. "Trade price" is
therefore inferred by diffing consecutive hourly snapshots:

* a listing that disappeared while it still had LONG / VERY_LONG time left did not expire
  -> it was bought or cancelled;
* buyers take the cheapest units first, so a disappeared listing only counts as a sale if it was
  not more expensive than listings that are still on the AH (otherwise it was most likely a
  seller cancelling an undercut auction to repost it);
* a commodity listing whose quantity shrank was partially bought.

Asks are cleaned the same way you would do it by eye: drop a lone ultra-cheap posting
(fat-finger / bait) and the overpriced listings nobody will ever buy.
"""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class Listing:
    auction_id: int
    item_id: int
    quantity: int
    unit_price: int   # copper per unit
    time_left: str


# ---------------------------------------------------------------- helpers

def weighted_quantile(values: list[float], weights: list[float], q: float) -> float:
    pairs = sorted(zip(values, weights))
    total = sum(w for _, w in pairs)
    if total <= 0:
        raise ValueError("empty")
    target = q * total
    acc = 0.0
    for v, w in pairs:
        acc += w
        if acc >= target:
            return v
    return pairs[-1][0]


def _robust_center(prices: list[int], qtys: list[int]) -> tuple[float, float]:
    logs = [math.log(p) for p in prices]
    m = weighted_quantile(logs, qtys, 0.5)
    mad = weighted_quantile([abs(x - m) for x in logs], qtys, 0.5)
    return m, max(mad, 0.05)  # floor: ~5% so a perfectly flat market doesn't flag everything


def clean_listings(listings: list[Listing], cfg: dict) -> tuple[list[Listing], list[Listing]]:
    """Returns (clean, outliers)."""
    if len(listings) < 3:
        return list(listings), []
    prices = [l.unit_price for l in listings]
    qtys = [l.quantity for l in listings]
    m, mad = _robust_center(prices, qtys)
    k = cfg.get("mad_k", 3.0)
    median = math.exp(m)
    total_qty = sum(qtys)

    # 1) log-MAD band
    clean, out = [], []
    for l in listings:
        (out if abs(math.log(l.unit_price) - m) > k * mad else clean).append(l)

    # 2) thin ultra-cheap tail that survived (wide MAD markets)
    ratio, share = cfg.get("cheap_lone_ratio", 0.5), cfg.get("cheap_lone_share", 0.02)
    cheap = [l for l in clean if l.unit_price < ratio * median]
    cheap_qty = sum(l.quantity for l in cheap)
    # either a negligible share of supply, or just one or two postings that are clearly not "the market"
    if cheap and (cheap_qty < share * total_qty or (len(cheap) <= 2 and cheap_qty < 0.2 * total_qty)):
        ids = {l.auction_id for l in cheap}
        out += cheap
        clean = [l for l in clean if l.auction_id not in ids]
    return clean, out


def ask_metrics(listings: list[Listing], cfg: dict) -> dict | None:
    if not listings:
        return None
    clean, out = clean_listings(listings, cfg)
    if not clean:
        clean, out = listings, []
    p = [l.unit_price for l in clean]
    w = [l.quantity for l in clean]
    total = sum(w)
    # market_ask: weighted mean over the cheapest `market_share` of clean supply
    share = cfg.get("market_share", 0.15)
    need = max(1, share * total)
    acc, val = 0.0, 0.0
    for price, qty in sorted(zip(p, w)):
        take = min(qty, need - acc)
        val += take * price
        acc += take
        if acc >= need:
            break
    return {
        "min_ask": min(l.unit_price for l in listings),
        "floor_ask": int(weighted_quantile(p, w, 0.10)),
        "market_ask": int(val / acc),
        "median_ask": int(weighted_quantile(p, w, 0.5)),
        "total_qty": sum(l.quantity for l in listings),
        "n_auctions": len(listings),
        "n_outliers": len(out),
    }


# ---------------------------------------------------------------- sales

NOT_EXPIRING = {"LONG", "VERY_LONG"}


def infer_sales(prev: list[Listing], cur: list[Listing], tolerance: float = 0.02) -> list[tuple[int, int]]:
    """Return [(unit_price, qty_sold), ...] for one item between two snapshots."""
    cur_by_id = {l.auction_id: l for l in cur}
    persisting = [cur_by_id[l.auction_id] for l in prev if l.auction_id in cur_by_id]
    # cheapest price that was available before AND is still available now -> nobody bought at or above it
    ceiling = min((l.unit_price for l in persisting), default=None)

    sales: list[tuple[int, int]] = []
    for l in prev:
        now = cur_by_id.get(l.auction_id)
        if now is None:
            if l.time_left not in NOT_EXPIRING:
                continue  # may simply have expired
            if ceiling is not None and l.unit_price > ceiling * (1 + tolerance):
                continue  # pricier than surviving supply -> almost certainly a cancel/repost
            sales.append((l.unit_price, l.quantity))
        elif now.quantity < l.quantity:
            sales.append((l.unit_price, l.quantity - now.quantity))
    return sales


def trade_stats(sales: list[tuple[int, int]], cfg: dict) -> dict:
    if not sales:
        return {"sold_qty": 0, "trade_price": None, "trade_n": 0}
    prices = [p for p, _ in sales]
    qtys = [q for _, q in sales]
    if len(sales) >= 3:
        m, mad = _robust_center(prices, qtys)
        k = cfg.get("mad_k", 3.0)
        kept = [(p, q) for p, q in sales if abs(math.log(p) - m) <= k * mad]
        if kept:
            prices, qtys = [p for p, _ in kept], [q for _, q in kept]
    return {
        "sold_qty": sum(qtys),
        "trade_price": int(weighted_quantile(prices, qtys, 0.5)),
        "trade_n": len(prices),
    }
