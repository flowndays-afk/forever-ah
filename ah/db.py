"""SQLite storage."""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS houses (
    house_id INTEGER PRIMARY KEY,
    name TEXT
);
CREATE TABLE IF NOT EXISTS snapshots (
    house_id INTEGER,
    ts INTEGER,              -- unix seconds (Last-Modified of the dump, or fetch time)
    n_auctions INTEGER,
    PRIMARY KEY (house_id, ts)
);
-- the previous snapshot's listings for watched items, used to infer sales
CREATE TABLE IF NOT EXISTS last_listings (
    house_id INTEGER,
    auction_id INTEGER,
    item_id INTEGER,
    quantity INTEGER,
    unit_price INTEGER,      -- copper
    time_left TEXT,
    ts INTEGER,
    PRIMARY KEY (house_id, auction_id)
);
CREATE TABLE IF NOT EXISTS item_hourly (
    house_id INTEGER,
    item_id INTEGER,
    ts INTEGER,              -- snapshot ts
    min_ask INTEGER,         -- raw cheapest (unfiltered)
    floor_ask INTEGER,       -- robust floor: qty-weighted p10 after outlier removal
    market_ask INTEGER,      -- qty-weighted mean of cheapest `market_share` of clean supply
    median_ask INTEGER,
    total_qty INTEGER,
    n_auctions INTEGER,
    n_outliers INTEGER,
    sold_qty INTEGER,        -- inferred units sold since previous snapshot
    trade_price INTEGER,     -- qty-weighted median price of inferred sales (outliers removed)
    trade_n INTEGER,
    price INTEGER,           -- headline price: trade_price if enough trades else market_ask
    price_src TEXT,          -- 'trade' | 'ask'
    PRIMARY KEY (house_id, item_id, ts)
);
CREATE INDEX IF NOT EXISTS ix_item_hourly_item_ts ON item_hourly(item_id, ts);
CREATE TABLE IF NOT EXISTS item_names (
    item_id INTEGER PRIMARY KEY,
    name TEXT,
    in_forever INTEGER
);
"""


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    from .tsm import SCHEMA as TSM_SCHEMA
    con.executescript(TSM_SCHEMA)
    return con
