"""Fetch auction dumps and turn them into hourly item statistics."""
from __future__ import annotations

import gzip
import json
import sqlite3
import time
from collections import defaultdict
from pathlib import Path

from .blizzard import Client
from .config import Settings
from .pricing import Listing, ask_metrics, infer_sales, trade_stats


def parse_auctions(payload: dict, watched: set[int]) -> list[Listing]:
    out = []
    for a in payload.get("auctions", []) or []:
        item = a.get("item") or {}
        iid = item.get("id")
        if iid not in watched:
            continue
        qty = int(a.get("quantity") or 1)
        if a.get("unit_price"):
            unit = int(a["unit_price"])
        elif a.get("buyout"):
            unit = int(a["buyout"]) // max(qty, 1)
        else:
            continue  # bid-only, no usable price
        if unit <= 0:
            continue
        out.append(Listing(int(a["id"]), int(iid), qty, unit, a.get("time_left", "")))
    return out


def ingest_snapshot(con: sqlite3.Connection, settings: Settings, house_id: int, ts: int,
                    listings: list[Listing], n_total: int) -> int:
    """Store one house snapshot. Returns number of item rows written."""
    if con.execute("SELECT 1 FROM snapshots WHERE house_id=? AND ts=?", (house_id, ts)).fetchone():
        return 0
    cfg = settings.pricing
    prev_rows = con.execute("SELECT * FROM last_listings WHERE house_id=?", (house_id,)).fetchall()
    prev_ts = prev_rows[0]["ts"] if prev_rows else None
    can_diff = prev_ts is not None and 0 < ts - prev_ts <= cfg.get("max_gap_hours", 2.5) * 3600

    prev_by_item: dict[int, list[Listing]] = defaultdict(list)
    for r in prev_rows:
        prev_by_item[r["item_id"]].append(Listing(r["auction_id"], r["item_id"], r["quantity"], r["unit_price"], r["time_left"]))
    cur_by_item: dict[int, list[Listing]] = defaultdict(list)
    for l in listings:
        cur_by_item[l.item_id].append(l)

    rows = 0
    for iid in settings.item_ids:
        cur = cur_by_item.get(iid, [])
        ask = ask_metrics(cur, cfg)
        tr = trade_stats(infer_sales(prev_by_item.get(iid, []), cur), cfg) if can_diff else \
            {"sold_qty": None, "trade_price": None, "trade_n": 0}
        if ask is None and not tr["sold_qty"]:
            continue
        ask = ask or {k: None for k in ("min_ask", "floor_ask", "market_ask", "median_ask")} | \
            {"total_qty": 0, "n_auctions": 0, "n_outliers": 0}
        if tr["trade_price"] and tr["trade_n"] >= cfg.get("min_trades_for_price", 3):
            price, src = tr["trade_price"], "trade"
        else:
            price, src = ask["market_ask"], "ask"
        con.execute(
            """INSERT OR REPLACE INTO item_hourly VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (house_id, iid, ts, ask["min_ask"], ask["floor_ask"], ask["market_ask"], ask["median_ask"],
             ask["total_qty"], ask["n_auctions"], ask["n_outliers"], tr["sold_qty"], tr["trade_price"],
             tr["trade_n"], price, src),
        )
        rows += 1

    con.execute("DELETE FROM last_listings WHERE house_id=?", (house_id,))
    con.executemany(
        "INSERT INTO last_listings VALUES (?,?,?,?,?,?,?)",
        [(house_id, l.auction_id, l.item_id, l.quantity, l.unit_price, l.time_left, ts) for l in listings],
    )
    con.execute("INSERT INTO snapshots VALUES (?,?,?)", (house_id, ts, n_total))
    con.commit()
    return rows


# ---------------------------------------------------------------- live polling

def _find_houses(index: dict) -> list[dict]:
    for v in index.values():
        if isinstance(v, list) and v and isinstance(v[0], dict) and "id" in v[0]:
            return v
    return []


def list_houses(client: Client, settings: Settings) -> list[dict]:
    api = settings.api
    path = api["auction_index_path"].format(ruleset=api["ruleset_id"])
    status, body, _ = client.get(path, client.ns(api["dynamic_namespace"]))
    if status != 200 or body is None:
        raise RuntimeError(f"拍卖行索引返回 {status}，检查 config.toml 中的 auction_index_path / namespace")
    houses = _find_houses(body)
    inc = [s.lower() for s in settings.raw.get("houses", {}).get("include", [])]
    if inc:
        houses = [h for h in houses if any(s in str(h.get("name", "")).lower() for s in inc)]
    return houses


def poll(settings: Settings, con: sqlite3.Connection, log=print) -> None:
    api = settings.api
    client = Client(api["region"], api["locale"])
    dyn = client.ns(api["dynamic_namespace"])
    raw_dir = settings.path("storage", "raw_dir")
    for h in list_houses(client, settings):
        hid, hname = int(h["id"]), str(h.get("name", h["id"]))
        con.execute("INSERT OR REPLACE INTO houses VALUES (?,?)", (hid, hname))
        last = con.execute("SELECT MAX(ts) FROM snapshots WHERE house_id=?", (hid,)).fetchone()[0]
        payloads = []
        paths = [api["auction_house_path"]] + ([api["commodities_path"]] if api.get("commodities_path") else [])
        lm_seen = None
        for tpl in paths:
            status, body, lm = client.get(tpl.format(ruleset=api["ruleset_id"], house=hid), dyn, if_modified_since=last)
            if status == 304:
                continue
            if status != 200 or body is None:
                log(f"  [{hname}] {tpl} -> {status}")
                continue
            payloads.append(body)
            lm_seen = max(lm_seen or 0, lm or 0) or None
        if not payloads:
            log(f"  [{hname}] 数据未更新，跳过")
            continue
        ts = int(lm_seen or time.time())
        if settings.raw["storage"].get("keep_raw"):
            p = Path(raw_dir) / str(hid) / f"{ts}.json.gz"
            p.parent.mkdir(parents=True, exist_ok=True)
            with gzip.open(p, "wt") as f:
                json.dump(payloads, f)
        listings, n_total = [], 0
        for body in payloads:
            n_total += len(body.get("auctions", []) or [])
            listings += parse_auctions(body, settings.item_ids)
        n = ingest_snapshot(con, settings, hid, ts, listings, n_total)
        log(f"  [{hname}] 快照 {time.strftime('%Y-%m-%d %H:%M', time.gmtime(ts))}Z: 共 {n_total} 条挂单，写入 {n} 个关注物品")
