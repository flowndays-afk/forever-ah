"""Load config.toml / watchlist.toml / events.toml."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(os.environ.get("FOREVER_AH_HOME", Path(__file__).resolve().parent.parent))


def _load(name: str, fallback: str | None = None) -> dict:
    p = ROOT / name
    if not p.exists() and fallback:
        p = ROOT / fallback
    with open(p, "rb") as f:
        return tomllib.load(f)


@dataclass
class WatchItem:
    id: int
    name: str
    tags: list[str] = field(default_factory=list)


@dataclass
class Settings:
    raw: dict
    watchlist: list[WatchItem]
    events_raw: dict

    @property
    def api(self) -> dict:
        return self.raw["api"]

    @property
    def pricing(self) -> dict:
        return self.raw["pricing"]

    @property
    def analysis(self) -> dict:
        return self.raw["analysis"]

    def path(self, section: str, key: str) -> Path:
        p = Path(self.raw[section][key])
        return p if p.is_absolute() else ROOT / p

    @property
    def item_ids(self) -> set[int]:
        return {w.id for w in self.watchlist}

    def item(self, item_id: int) -> WatchItem | None:
        return next((w for w in self.watchlist if w.id == item_id), None)


def load_settings() -> Settings:
    raw = _load("config.toml", "config.example.toml")
    wl = _load("watchlist.toml")
    items = [WatchItem(int(i["id"]), i.get("name", str(i["id"])), list(i.get("tags", []))) for i in wl.get("item", [])]
    events = _load("events.toml")
    return Settings(raw=raw, watchlist=items, events_raw=events)
