"""TradeSkillMaster free public data (no key, no sign-in).

Files (https://tradeskillmaster.com/public-data):
  realm : /forever/{region}/realm/{ruleset-faction}/items.csv
          itemId,name,marketValue,minBuyout,recent,historical,updatedAt     (changes every ~3-12 h)
  region: /forever/{region}/region/items.csv
          itemId,name,marketValue,historical,avgSalePrice,saleRate,soldPerDay,updatedAt   (daily)

`recent` is TSM's market value from the latest scan (already outlier-weighted by TSM), so it is the
finest-grained price available; `minBuyout` is the raw cheapest listing (bait included) and is
kept only for reference.

Because files only change every few hours, poll often (every 10-15 min) and keep each new
`updatedAt` — that captures every TSM snapshot, which is the finest resolution this source allows.
"""
from __future__ import annotations

import csv
import datetime as dt
import gzip
import io
import math
import sqlite3
import urllib.request
import zlib
from pathlib import Path

from .config import Settings

BASE = "https://public-data.tradeskillmaster.com"

SCHEMA = """
CREATE TABLE IF NOT EXISTS tsm_items (item_id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE IF NOT EXISTS tsm_realm (
    slug TEXT, item_id INTEGER, ts INTEGER,
    market_value INTEGER, min_buyout INTEGER, recent INTEGER, historical INTEGER,
    PRIMARY KEY (slug, item_id, ts));
CREATE INDEX IF NOT EXISTS ix_tsm_realm_item ON tsm_realm(item_id, ts);
CREATE TABLE IF NOT EXISTS tsm_region (
    region TEXT, item_id INTEGER, ts INTEGER,
    market_value INTEGER, historical INTEGER, avg_sale INTEGER, sale_rate REAL, sold_per_day REAL,
    PRIMARY KEY (region, item_id, ts));
CREATE INDEX IF NOT EXISTS ix_tsm_region_item ON tsm_region(item_id, ts);
"""


def ensure_schema(con: sqlite3.Connection) -> None:
    con.executescript(SCHEMA)


def house_id_for(region: str, slug: str) -> int:
    """Stable small integer id for a TSM realm file, so it fits the `houses` table."""
    return 10_000 + zlib.crc32(f"{region}/{slug}".encode()) % 90_000


def _ts(s: str) -> int:
    return int(dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


def _int(v):
    return int(float(v)) if v not in (None, "", "null") else None


def _float(v):
    return float(v) if v not in (None, "", "null") else None


def fetch(path: str) -> str:
    req = urllib.request.Request(BASE + path, headers={"User-Agent": "forever-ah/1.0 (personal use)"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read()
    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    return data.decode("utf-8")


# ---------------------------------------------------------------- ingest

def ingest_realm_csv(con, settings: Settings, region: str, slug: str, text: str) -> int | None:
    """Store one realm snapshot. Returns its ts, or None if already stored."""
    rows = list(csv.DictReader(io.StringIO(text)))
    if not rows:
        return None
    ts = _ts(rows[0]["updatedAt"])
    if con.execute("SELECT 1 FROM tsm_realm WHERE slug=? AND ts=? LIMIT 1", (f"{region}/{slug}", ts)).fetchone():
        return None
    con.executemany("INSERT OR REPLACE INTO tsm_items VALUES (?,?)", [(int(r["itemId"]), r["name"]) for r in rows])
    con.executemany(
        "INSERT OR IGNORE INTO tsm_realm VALUES (?,?,?,?,?,?,?)",
        [(f"{region}/{slug}", int(r["itemId"]), ts, _int(r["marketValue"]), _int(r["minBuyout"]), _int(r["recent"]),
          _int(r["historical"])) for r in rows])
    _materialize(con, settings, region, slug, ts, {int(r["itemId"]): r for r in rows})
    con.commit()
    return ts


def ingest_region_csv(con, region: str, text: str) -> int | None:
    rows = list(csv.DictReader(io.StringIO(text)))
    if not rows:
        return None
    ts = _ts(rows[0]["updatedAt"])
    if con.execute("SELECT 1 FROM tsm_region WHERE region=? AND ts=? LIMIT 1", (region, ts)).fetchone():
        return None
    con.executemany("INSERT OR IGNORE INTO tsm_items VALUES (?,?)", [(int(r["itemId"]), r["name"]) for r in rows])
    con.executemany(
        "INSERT OR IGNORE INTO tsm_region VALUES (?,?,?,?,?,?,?,?)",
        [(region, int(r["itemId"]), ts, _int(r["marketValue"]), _int(r["historical"]), _int(r["avgSalePrice"]),
          _float(r["saleRate"]), _float(r["soldPerDay"])) for r in rows])
    con.commit()
    return ts


def _materialize(con, settings: Settings, region: str, slug: str, ts: int, rows: dict[int, dict]) -> None:
    """Write watched items into the generic item_hourly table used by analysis/report.

    price = TSM `recent`, unless it is wildly off TSM's own (smoothed) marketValue — then it is
    treated as a thin-market spike and marketValue is used instead.
    """
    k = settings.raw.get("tsm", {}).get("spike_ratio", 2.5)
    hid = house_id_for(region, slug)
    con.execute("INSERT OR REPLACE INTO houses VALUES (?,?)", (hid, f"{region.upper()} · {slug} (TSM)"))
    con.execute("INSERT OR IGNORE INTO snapshots VALUES (?,?,?)", (hid, ts, len(rows)))
    for iid in settings.item_ids:
        r = rows.get(iid)
        if not r:
            continue
        mv, recent = _int(r["marketValue"]), _int(r["recent"])
        if recent and mv and abs(math.log(recent / mv)) <= math.log(k):
            price, src = recent, "tsm"
        else:
            price, src = (mv or recent), "tsm-mv"
        if not price:
            continue
        con.execute(
            "INSERT OR REPLACE INTO item_hourly VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (hid, iid, ts, _int(r["minBuyout"]), None, mv, _int(r["historical"]), None, None, None,
             None, None, 0, price, src))


def rematerialize(con, settings: Settings) -> None:
    """Rebuild item_hourly from stored TSM rows (e.g. after editing the watchlist)."""
    slugs = [r[0] for r in con.execute("SELECT DISTINCT slug FROM tsm_realm")]
    for full in slugs:
        region, slug = full.split("/", 1)
        for (ts,) in con.execute("SELECT DISTINCT ts FROM tsm_realm WHERE slug=?", (full,)).fetchall():
            rows = {r["item_id"]: {"marketValue": r["market_value"], "recent": r["recent"], "minBuyout": r["min_buyout"],
                                   "historical": r["historical"]}
                    for r in con.execute("SELECT * FROM tsm_realm WHERE slug=? AND ts=?", (full, ts))}
            _materialize(con, settings, region, slug, ts, rows)
    con.commit()


# ---------------------------------------------------------------- polling / backfill

def _save_raw(settings: Settings, sub: str, ts: int, text: str) -> None:
    """Keep each new snapshot as <region>/realm/<slug>/<epoch>.csv.gz or <region>/region/<epoch>.csv.gz."""
    if not settings.raw["storage"].get("keep_raw", True):
        return
    p = settings.path("storage", "raw_dir") / "tsm" / sub / f"{ts}.csv.gz"
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(p, "wt") as f:
            f.write(text)


def poll(settings: Settings, con, log=print) -> None:
    cfg = settings.raw.get("tsm", {})
    _poll_region(settings, con, cfg.get("region", "eu"), cfg.get("realms", ["normal-alliance"]), log)
    ref = cfg.get("reference_region")
    if ref:  # US data for the lead-lag (时间差) analysis
        _poll_region(settings, con, ref, cfg.get("reference_realms", cfg.get("realms", [])), log)


def slug_for_house(con, house_id: int) -> str | None:
    for (s,) in con.execute("SELECT DISTINCT slug FROM tsm_realm"):
        region, slug = s.split("/", 1)
        if house_id_for(region, slug) == house_id:
            return s
    return None


def _poll_region(settings: Settings, con, region: str, realms: list[str], log) -> None:
    for slug in realms:
        text = fetch(f"/forever/{region}/realm/{slug}/items.csv")
        ts = ingest_realm_csv(con, settings, region, slug, text)
        if ts:
            _save_raw(settings, f"{region}/realm/{slug}", ts, text)
        log(f"  TSM {region}/{slug}: " + (f"新快照 {dt.datetime.fromtimestamp(ts, dt.timezone.utc):%m-%d %H:%M}Z" if ts else "未更新"))
    text = fetch(f"/forever/{region}/region/items.csv")
    ts = ingest_region_csv(con, region, text)
    if ts:
        _save_raw(settings, f"{region}/region", ts, text)
    log(f"  TSM {region} 区域数据: " + (f"新快照 {dt.datetime.fromtimestamp(ts, dt.timezone.utc):%m-%d %H:%M}Z" if ts else "未更新"))


def import_archive(settings: Settings, con, root: Path, region: str, log=print) -> None:
    """Backfill from saved snapshots. Two layouts:
      ours:     <region>/realm/<slug>/<epoch>.csv.gz  and  <region>/region/<epoch>.csv.gz
      external: realm/<slug>/<epoch>.csv(.gz) and region/<region>/... (single region, given by `region`)
    """
    root = Path(root)
    for sub in sorted(p for p in root.iterdir() if p.is_dir() and (p / "realm").is_dir() and p.name not in ("realm", "region")) \
            if root.is_dir() else []:
        n = m = 0
        for p in sorted((sub / "realm").glob("*/*.csv*")):
            n += ingest_realm_csv(con, settings, sub.name, p.parent.name, gzip.open(p, "rt").read()) is not None
        for p in sorted((sub / "region").glob("*.csv*")):
            m += ingest_region_csv(con, sub.name, gzip.open(p, "rt").read()) is not None
        log(f"  导入 {sub.name}: {n} 个拍卖行快照、{m} 个区域快照")
    if not (root / "realm").is_dir():
        return
    n = 0
    for p in sorted((root / "realm").glob("*/*.csv*")):
        text = gzip.open(p, "rt").read() if p.suffix == ".gz" else p.read_text()
        n += ingest_realm_csv(con, settings, region, p.parent.name, text) is not None
    m = 0
    for p in sorted((root / "region").glob("*/*.csv*")):
        text = gzip.open(p, "rt").read() if p.suffix == ".gz" else p.read_text()
        m += ingest_region_csv(con, p.parent.name, text) is not None
    log(f"  导入 {n} 个拍卖行快照、{m} 个区域快照")


def find_items(con, query: str, limit: int = 30) -> list[tuple]:
    return con.execute(
        """SELECT i.item_id, i.name, r.market_value, r.sold_per_day FROM tsm_items i
           LEFT JOIN tsm_region r ON r.item_id=i.item_id AND r.ts=(SELECT MAX(ts) FROM tsm_region)
           WHERE i.name LIKE ? ORDER BY r.sold_per_day DESC LIMIT ?""", (f"%{query}%", limit)).fetchall()
