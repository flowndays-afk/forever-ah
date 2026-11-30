"""MCP server: lets Claude (or any MCP client) query the AH database.

    pip install mcp      # 1.x or 2.x both work
    python mcp_server.py            # stdio transport

Claude Desktop config (claude_desktop_config.json):
    "forever-ah": {"command": "python3", "args": ["/path/to/forever-ah/mcp_server.py"],
                   "env": {"BLIZZARD_CLIENT_ID": "...", "BLIZZARD_CLIENT_SECRET": "..."}}
Set FOREVER_AH_DB to point at a different database (e.g. data/demo.sqlite).
"""
from __future__ import annotations

import datetime as dt
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

try:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server  # noqa: E402
except ImportError:  # mcp 2.x renamed FastMCP -> MCPServer
    from mcp.server.mcpserver import MCPServer as _Server  # noqa: E402

from ah import analysis as A  # noqa: E402
from ah.config import load_settings  # noqa: E402
from ah.db import connect  # noqa: E402
from ah.events import load_events  # noqa: E402

mcp = _Server("forever-ah")
S = load_settings()


def _con():
    p = os.environ.get("FOREVER_AH_DB")
    return connect(Path(p) if p else S.path("storage", "db_path"))


def _now(con) -> int:
    # use the latest snapshot as "now" so a stale/demo DB still answers sensibly
    last = con.execute("SELECT MAX(ts) FROM snapshots").fetchone()[0]
    return int(last or time.time())


def _resolve(item: str | int) -> int:
    s = str(item).strip()
    if s.isdigit():
        return int(s)
    hits = [w for w in S.watchlist if s.lower() in w.name.lower()]
    if not hits:
        raise ValueError(f"关注列表里没有匹配 '{item}' 的物品")
    return hits[0].id


def _g(c) -> float | None:
    return None if c is None else round(c / 10000, 4)


@mcp.tool()
def list_houses() -> list[dict]:
    """List auction houses in the database with snapshot counts."""
    return A.houses(_con())


@mcp.tool()
def list_items() -> list[dict]:
    """List watched items with their tags."""
    return [{"id": w.id, "name": w.name, "tags": w.tags} for w in S.watchlist]


@mcp.tool()
def get_price(item: str, house_id: int | None = None) -> dict:
    """Current robust price (gold) of an item: headline price, market ask, floor, 24h/7d change, volume."""
    con = _con()
    h, iid, now = house_id or A.default_house(con), _resolve(item), _now(con)
    rows = A.hourly(con, h, iid, now - 7 * 86400, now)
    if not rows:
        return {"error": "no data"}
    last = rows[-1]
    def at(sec):
        r = next((r for r in rows if r["ts"] >= now - sec), None)
        return r["price"] if r else None
    p24, p7 = at(86400), rows[0]["price"]
    return {"item_id": iid, "house_id": h, "as_of": dt.datetime.fromtimestamp(last["ts"], dt.timezone.utc).isoformat(),
            "price_g": _g(last["price"]), "price_source": last["price_src"], "market_ask_g": _g(last["market_ask"]),
            "floor_ask_g": _g(last["floor_ask"]), "raw_min_ask_g": _g(last["min_ask"]), "on_sale_qty": last["total_qty"],
            "change_24h": (last["price"] / p24 - 1) if p24 else None, "change_7d": (last["price"] / p7 - 1) if p7 else None,
            "sold_7d": sum(r["sold_qty"] or 0 for r in rows)}


@mcp.tool()
def get_history(item: str, range: str = "7d", house_id: int | None = None) -> list[dict]:
    """Price history in gold. range: '24h' or '7d' (hourly) or '30d' (daily median, p10, p90, units sold)."""
    con = _con()
    h, iid, now = house_id or A.default_house(con), _resolve(item), _now(con)
    if range == "30d":
        return [{"date": d["date"].isoformat(), "median_g": _g(d["price"]), "p10_g": _g(d["low"]),
                 "p90_g": _g(d["high"]), "sold": d["sold"]} for d in A.daily(con, h, iid, now - 30 * 86400, now)]
    hours = 24 if range == "24h" else 168
    return [{"ts": dt.datetime.fromtimestamp(r["ts"], dt.timezone.utc).strftime("%m-%d %H:%M"), "price_g": _g(r["price"]),
             "src": r["price_src"], "market_ask_g": _g(r["market_ask"]), "sold": r["sold_qty"]}
            for r in A.hourly(con, h, iid, now - hours * 3600, now)]


@mcp.tool()
def list_events(days_ahead: int = 45, days_back: int = 30) -> list[dict]:
    """Game events (raid unlocks, Darkmoon Faire, holidays...) from events.toml, incl. estimated recurring ones."""
    today = dt.date.today()
    return [e.to_dict() for e in load_events(S)
            if today - dt.timedelta(days=days_back) <= e.end and e.start <= today + dt.timedelta(days=days_ahead)]


@mcp.tool()
def get_correlation_map(house_id: int | None = None) -> dict:
    """Event x item mapping: prior expected move and realized move (price in event window vs normal)."""
    con = _con()
    return A.correlation_map(con, S, house_id or A.default_house(con), _now(con))


@mcp.tool()
def get_opportunities(house_id: int | None = None, include_unprofitable: bool = False) -> list[dict]:
    """AH investment signals tied to upcoming events: buy-by date, buy limit, target, sell window, size."""
    con = _con()
    out = A.opportunities(con, S, house_id or A.default_house(con), _now(con))
    if not include_unprofitable:
        out = [o for o in out if o["action"] != "不划算"]
    for o in out:
        for k in ("price_now", "baseline_30d", "buy_limit", "target"):
            o[k + "_g"] = _g(o.pop(k))
    return out


@mcp.tool()
def get_intraday_spreads(house_id: int | None = None, only_stable: bool = True) -> dict:
    """Items that are consistently cheaper in the local daytime than in the evening (or the reverse), TSM houses only."""
    con = _con()
    rc = S.raw.get("report", {})
    r = A.intraday_spreads(con, house_id or A.default_house(con), _now(con), tz_offset_h=rc.get("tz_offset_hours", 1),
                           day_hours=tuple(rc.get("day_hours", [8, 17])), eve_hours=tuple(rc.get("eve_hours", [18, 25])))
    if only_stable:
        r["rows"] = [x for x in r["rows"] if x["stable"]]
    return r


@mcp.tool()
def get_us_lead_signals() -> dict:
    """US→EU lead-lag: items whose US price moved in the last 24h but EU hasn't followed yet, with the fitted model."""
    from ah import leadlag
    con = _con()
    return leadlag.signals(con, S, _now(con))


@mcp.tool()
def get_validation() -> dict:
    """How accurate past recommendations were (after their sell windows ended) and the bias corrections now applied."""
    from ah import validate
    con = _con()
    v = validate.summary(con, S, _now(con))
    v["groups"] = v["groups"][:50]
    return v


@mcp.tool()
def poll_now() -> str:
    """Fetch fresh auction snapshots from Blizzard now (needs BLIZZARD_CLIENT_ID/SECRET)."""
    from ah.ingest import poll
    logs: list[str] = []
    poll(S, _con(), log=logs.append)
    return "\n".join(logs) or "done"


if __name__ == "__main__":
    mcp.run()
