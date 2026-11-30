"""Synthetic auction-house market used to test the whole pipeline without API credentials.

It plays a toy order book hour by hour (posts, undercuts, cancels, expiries, cheapest-first buyers,
plus deliberate junk: lone 1-copper-ish bait listings and stale 4x overpriced postings) and feeds
each snapshot through exactly the same `ingest_snapshot` used for live data.
"""
from __future__ import annotations

import datetime as dt
import math
import random

from .config import Settings
from .ingest import ingest_snapshot
from .pricing import Listing

G = 10000
H = 3600

# gold price, units sold per day
PARAMS = {
    13446: (1.8, 220), 13444: (2.5, 160), 13510: (45, 8), 13452: (3.5, 90), 13454: (2.2, 80),
    13457: (4.0, 40), 5634: (3.0, 50), 14530: (0.6, 300), 13468: (30, 12), 12360: (18, 25),
    14047: (0.35, 1500), 5134: (0.25, 60), 11407: (0.4, 50), 4582: (0.3, 40), 5117: (0.5, 40),
    11404: (0.6, 30), 19933: (0.45, 30), 11590: (1.2, 25), 15994: (2.5, 15), 9313: (0.3, 40),
}

DMF_NOV = (dt.datetime(2026, 11, 9, tzinfo=dt.timezone.utc), dt.datetime(2026, 11, 15, tzinfo=dt.timezone.utc))
DMF_DEC = dt.datetime(2026, 12, 7, tzinfo=dt.timezone.utc)
RAID = dt.datetime(2026, 12, 9, tzinfo=dt.timezone.utc)


def _bump(t: dt.datetime, start: dt.datetime, end: dt.datetime, lead_d: float, peak: float, decay_d: float) -> float:
    a = start - dt.timedelta(days=lead_d)
    if t < a:
        return 1.0
    if t < start:
        return 1 + peak * (t - a) / (start - a)
    if t <= end:
        return 1 + peak
    x = (t - end) / dt.timedelta(days=decay_d)
    return 1 + peak * math.exp(-x * 3) - 0.05 * min(1, x)  # slight post-event dip


def fair_mult(item_tags: list[str], item_id: int, t: dt.datetime) -> float:
    m = 1.0
    days = (t - dt.datetime(2026, 11, 5, tzinfo=dt.timezone.utc)) / dt.timedelta(days=1)
    if "crafting_mats" in item_tags or "herbs" in item_tags:
        m *= 1 + 0.35 * math.exp(-days / 6)  # launch scarcity fading
    if "dmf_turnin" in item_tags:
        m *= _bump(t, *DMF_NOV, 5, 0.45, 4)
        m *= _bump(t, DMF_DEC, DMF_DEC + dt.timedelta(days=6), 5, 0.45, 4)
    if {"raid_consumables", "raid_flasks", "fire_resist"} & set(item_tags):
        lead = 17 if "fire_resist" not in item_tags else 10
        peak = 0.45 if "fire_resist" in item_tags else 0.30
        m *= _bump(t, RAID, RAID + dt.timedelta(days=6), lead, peak, 7)
    if item_id == 12360 and t > dt.datetime(2026, 11, 28, 6, tzinfo=dt.timezone.utc):
        m *= 0.72  # someone dumping Arcanite Bars
    return m


def run(settings: Settings, con, start: dt.datetime, end: dt.datetime, houses=((2, "Alliance"), (6, "Horde")),
        seed: int = 7, log=print) -> None:
    rnd = random.Random(seed)
    aid = 1_000_000
    for hid, hname in houses:
        con.execute("INSERT OR REPLACE INTO houses VALUES (?,?)", (hid, hname))
        book: dict[int, list] = {w.id: [] for w in settings.watchlist}  # [aid, qty, unit, expires_at]
        walk = {w.id: 1.0 for w in settings.watchlist}
        t = start
        while t <= end:
            ts = int(t.timestamp())
            listings: list[Listing] = []
            for w in settings.watchlist:
                base, vol = PARAMS.get(w.id, (1.0, 30))
                walk[w.id] *= math.exp(rnd.gauss(0, 0.012))
                walk[w.id] = min(1.25, max(0.8, walk[w.id]))
                fair = base * G * walk[w.id] * fair_mult(w.tags, w.id, t) * (1.03 if hid == 6 else 1.0)
                hour_f = 0.6 + 0.8 * math.sin(math.pi * ((t.hour - 6) % 24) / 24) ** 2  # evening peak
                b = book[w.id]
                # expire
                b[:] = [x for x in b if x[3] > ts]
                # sellers post
                stack = 20 if vol > 500 else (5 if vol > 60 else 1)
                for _ in range(max(1, int(rnd.gauss(vol / 24 / stack * 1.1, 1)))):
                    cheapest = min((x[2] for x in b if x[2] > fair * 0.7), default=fair)
                    p = min(cheapest * 0.995, fair * rnd.uniform(0.98, 1.15)) if rnd.random() < 0.5 else fair * rnd.uniform(0.97, 1.2)
                    aid += 1
                    b.append([aid, stack * rnd.choice([1, 1, 2]), max(1, int(p)), ts + rnd.choice([12, 24, 48]) * H])
                # junk: lone bait and stale overpriced
                if rnd.random() < 0.08:
                    aid += 1
                    b.append([aid, 1, int(fair * rnd.uniform(0.05, 0.3)), ts + 2 * H])
                if rnd.random() < 0.15:
                    aid += 1
                    b.append([aid, stack, int(fair * rnd.uniform(2.5, 5)), ts + 48 * H])
                # buyers (cheapest first, reservation price), bait gets sniped only sometimes
                demand = int(rnd.gauss(vol / 24 * hour_f, math.sqrt(vol / 24) + 0.5))
                b.sort(key=lambda x: x[2])
                i = 0
                while demand > 0 and i < len(b):
                    x = b[i]
                    if x[2] > fair * 1.25:
                        break
                    if x[2] < fair * 0.4 and rnd.random() < 0.5:
                        i += 1
                        continue  # bait not yet noticed this hour
                    take = min(demand, x[1])
                    x[1] -= take
                    demand -= take
                    if x[1] == 0:
                        b.pop(i)
                    else:
                        i += 1
                # undercut cancels: some pricey listings get pulled and reposted cheaper
                for x in list(b):
                    if fair * 1.12 < x[2] < fair * 2 and rnd.random() < 0.08:
                        b.remove(x)
                        aid += 1
                        b.append([aid, x[1], int(fair * rnd.uniform(0.99, 1.05)), ts + 24 * H])
                for x in b:
                    rem = (x[3] - ts) / H
                    tl = "SHORT" if rem < 0.5 else "MEDIUM" if rem < 2 else "LONG" if rem < 12 else "VERY_LONG"
                    listings.append(Listing(x[0], w.id, x[1], x[2], tl))
            ingest_snapshot(con, settings, hid, ts, listings, len(listings))
            t += dt.timedelta(hours=1)
        log(f"  模拟 {hname}: 完成")
