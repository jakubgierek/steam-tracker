"""Baza SQLite: lista przedmiotów z ilościami i historia pobranych cen."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id               INTEGER PRIMARY KEY,
    appid            INTEGER NOT NULL DEFAULT 730,
    market_hash_name TEXT    NOT NULL,
    quantity         INTEGER NOT NULL CHECK (quantity > 0),
    added_at         TEXT    NOT NULL,
    UNIQUE (appid, market_hash_name)
);

CREATE TABLE IF NOT EXISTS prices (
    id          INTEGER PRIMARY KEY,
    item_id     INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    fetched_at  TEXT    NOT NULL,   -- czas UTC w ISO 8601
    currency    TEXT    NOT NULL,
    lowest      INTEGER,            -- najniższa oferta, w groszach
    median      INTEGER,            -- mediana transakcji, w groszach
    volume      INTEGER             -- liczba sprzedaży
);

CREATE INDEX IF NOT EXISTS idx_prices_item_time ON prices (item_id, fetched_at);
"""


@dataclass
class Item:
    id: int
    appid: int
    name: str
    quantity: int
    lowest: int | None = None
    median: int | None = None
    volume: int | None = None
    fetched_at: str | None = None
    currency: str | None = None


class ItemNotFound(Exception):
    pass


class AmbiguousItem(Exception):
    def __init__(self, matches: list[Item]):
        self.matches = matches
        super().__init__(", ".join(m.name for m in matches))


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: str | Path) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


_LATEST_SQL = """
SELECT i.id, i.appid, i.market_hash_name AS name, i.quantity,
       p.lowest, p.median, p.volume, p.fetched_at, p.currency
FROM items i
LEFT JOIN prices p ON p.id = (
    SELECT id FROM prices WHERE item_id = i.id ORDER BY fetched_at DESC, id DESC LIMIT 1
)
"""


def list_items(conn: sqlite3.Connection) -> list[Item]:
    rows = conn.execute(_LATEST_SQL + " ORDER BY i.market_hash_name COLLATE NOCASE").fetchall()
    return [Item(**dict(r)) for r in rows]


def find_item(conn: sqlite3.Connection, query: str, appid: int | None = None) -> Item:
    """Dokładna nazwa, a jeśli jej nie ma — jednoznaczny fragment nazwy (bez rozróżniania wielkości liter)."""
    items = [i for i in list_items(conn) if appid is None or i.appid == appid]
    exact = [i for i in items if i.name == query]
    if exact:
        return exact[0]
    partial = [i for i in items if query.lower() in i.name.lower()]
    if len(partial) == 1:
        return partial[0]
    if not partial:
        raise ItemNotFound(query)
    raise AmbiguousItem(partial)


def add_item(conn: sqlite3.Connection, name: str, quantity: int, appid: int = 730) -> tuple[int, int]:
    """Dodaje przedmiot albo zwiększa jego ilość. Zwraca (id, nowa ilość)."""
    with conn:
        conn.execute(
            """INSERT INTO items (appid, market_hash_name, quantity, added_at) VALUES (?, ?, ?, ?)
               ON CONFLICT (appid, market_hash_name) DO UPDATE SET quantity = quantity + excluded.quantity""",
            (appid, name, quantity, now_utc()),
        )
    row = conn.execute(
        "SELECT id, quantity FROM items WHERE appid = ? AND market_hash_name = ?", (appid, name)
    ).fetchone()
    return row["id"], row["quantity"]


def set_quantity(conn: sqlite3.Connection, item_id: int, quantity: int) -> None:
    with conn:
        conn.execute("UPDATE items SET quantity = ? WHERE id = ?", (quantity, item_id))


def remove_item(conn: sqlite3.Connection, item_id: int) -> None:
    with conn:
        conn.execute("DELETE FROM items WHERE id = ?", (item_id,))


def save_price(conn: sqlite3.Connection, item_id: int, currency: str, lowest, median, volume) -> None:
    with conn:
        conn.execute(
            "INSERT INTO prices (item_id, fetched_at, currency, lowest, median, volume) VALUES (?, ?, ?, ?, ?, ?)",
            (item_id, now_utc(), currency, lowest, median, volume),
        )


def items_due(conn: sqlite3.Connection, max_age_minutes: int, currency: str) -> list[Item]:
    """Przedmioty bez ceny w danej walucie albo z ceną starszą niż max_age_minutes — najstarsze najpierw."""
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=max_age_minutes)
    due = []
    for item in list_items(conn):
        if item.fetched_at is None or item.currency != currency:
            due.append(item)
        elif datetime.fromisoformat(item.fetched_at) < cutoff:
            due.append(item)
    return sorted(due, key=lambda i: i.fetched_at or "")


def price_history(conn: sqlite3.Connection, item_id: int, limit: int = 20) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT fetched_at, currency, lowest, median, volume FROM prices WHERE item_id = ? "
        "ORDER BY fetched_at DESC, id DESC LIMIT ?",
        (item_id, limit),
    ).fetchall()
