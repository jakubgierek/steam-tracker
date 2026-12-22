"""Baza SQLite: przedmioty, transakcje (kupno/sprzedaż), historia cen i stan workera.

Kwoty są w groszach (liczby całkowite). Czasy techniczne są w UTC (ISO 8601),
a daty transakcji i dzień pobrania ceny (`prices.day`) — w lokalnej strefie czasowej.

Ceny Steama mają dwa źródła (`prices.source`): `live` — pobrane przez workera, i `history` —
dzienne mediany z historii Steama dla dni, w których worker jeszcze nie działał.
Ceny z rynku za prawdziwe pieniądze (Skinport) są osobno, w `cash_prices`: jedna na dzień.
"""

from __future__ import annotations

import shutil
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

SCHEMA_VERSION = 7
DEFAULT_TZ = "Europe/Warsaw"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS items (
    id               INTEGER PRIMARY KEY,
    appid            INTEGER NOT NULL DEFAULT 730,
    market_hash_name TEXT    NOT NULL,
    added_at         TEXT    NOT NULL,
    status           TEXT    NOT NULL DEFAULT 'ok',   -- ok | not_found
    last_ok_at       TEXT,                            -- ostatnie udane pobranie ceny (UTC)
    last_try_at      TEXT,                            -- ostatnia próba (UTC)
    next_try_at      TEXT,                            -- nie pytać wcześniej niż (UTC)
    fail_count       INTEGER NOT NULL DEFAULT 0,      -- nieudane próby z rzędu
    last_error       TEXT,
    force_refresh    INTEGER NOT NULL DEFAULT 0,      -- 1 = pobierz jak najszybciej
    history_status   TEXT,                            -- NULL = czeka | ok | none | error
    history_from     TEXT,                            -- od jakiego dnia pobrano historię
    history_at       TEXT,                            -- kiedy (UTC)
    history_next_try TEXT,                            -- po błędzie: nie wcześniej niż (UTC)
    history_fails    INTEGER NOT NULL DEFAULT 0,
    history_error    TEXT,
    UNIQUE (appid, market_hash_name)
);

CREATE TABLE IF NOT EXISTS transactions (
    id          INTEGER PRIMARY KEY,
    item_id     INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    kind        TEXT    NOT NULL CHECK (kind IN ('buy', 'sell')),
    quantity    INTEGER NOT NULL CHECK (quantity > 0),
    unit_price  INTEGER NOT NULL CHECK (unit_price >= 0),  -- za sztukę, w groszach
    date        TEXT    NOT NULL,                          -- YYYY-MM-DD (czas lokalny)
    note        TEXT,
    estimated   INTEGER NOT NULL DEFAULT 0,                -- 1 = cena szacunkowa do poprawienia
    created_at  TEXT    NOT NULL,
    market      TEXT,                                      -- dawny rynek (do wersji 0.7), już nieużywany
    steam_ref   INTEGER,                                   -- cena Steama w dniu zakupu wpisana ręcznie (grosze)
    funds       TEXT                                       -- cash | steam: czym zapłacone / gdzie trafiły pieniądze
);

CREATE INDEX IF NOT EXISTS idx_tx_item_date ON transactions (item_id, date);

CREATE TABLE IF NOT EXISTS prices (
    id          INTEGER PRIMARY KEY,
    item_id     INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    fetched_at  TEXT    NOT NULL,   -- UTC, ISO 8601
    day         TEXT    NOT NULL,   -- YYYY-MM-DD w lokalnej strefie (do wykresu dziennego)
    currency    TEXT    NOT NULL,
    lowest      INTEGER,            -- najniższa oferta, w groszach
    median      INTEGER,            -- mediana transakcji, w groszach
    volume      INTEGER,            -- liczba sprzedaży
    source      TEXT    NOT NULL DEFAULT 'live'   -- live | history
);

CREATE INDEX IF NOT EXISTS idx_prices_item_time ON prices (item_id, fetched_at);
CREATE INDEX IF NOT EXISTS idx_prices_item_day ON prices (item_id, day);

CREATE TABLE IF NOT EXISTS fetch_log (
    id       INTEGER PRIMARY KEY,
    ts       TEXT    NOT NULL,      -- UTC
    item_id  INTEGER,
    outcome  TEXT    NOT NULL,      -- ok | not_found | error | ratelimited
    detail   TEXT
);

CREATE INDEX IF NOT EXISTS idx_fetch_log_ts ON fetch_log (ts);

CREATE TABLE IF NOT EXISTS catalog (
    name        TEXT PRIMARY KEY,   -- market_hash_name, dokładnie jak na rynku Steam
    name_lower  TEXT NOT NULL,
    search      TEXT NOT NULL,      -- tekst do wyszukiwania (małe litery, skróty stanów itd.)
    kind        TEXT,
    image       TEXT
);

CREATE INDEX IF NOT EXISTS idx_catalog_lower ON catalog (name_lower);

CREATE TABLE IF NOT EXISTS cash_prices (
    item_id     INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    day         TEXT    NOT NULL,   -- YYYY-MM-DD (czas lokalny)
    fetched_at  TEXT    NOT NULL,   -- UTC
    currency    TEXT    NOT NULL,
    price       INTEGER NOT NULL,   -- mediana sprzedaży, w groszach
    volume      INTEGER,            -- liczba sprzedaży w oknie
    win         TEXT,               -- okno mediany: 7d | 30d | 90d
    source      TEXT    NOT NULL DEFAULT 'skinport',
    PRIMARY KEY (item_id, day)
);

CREATE TABLE IF NOT EXISTS fx_rates (
    code  TEXT NOT NULL,   -- USD, EUR… (kurs średni NBP, tabela A)
    day   TEXT NOT NULL,   -- YYYY-MM-DD
    rate  REAL NOT NULL,   -- ile PLN za 1 jednostkę
    PRIMARY KEY (code, day)
);
"""

# kolumny dodane w kolejnych wersjach — starsza baza dostaje je przez ALTER TABLE
_ADDED_COLUMNS = [
    ("items", "history_status", "TEXT"),
    ("items", "history_from", "TEXT"),
    ("items", "history_at", "TEXT"),
    ("items", "history_next_try", "TEXT"),
    ("items", "history_fails", "INTEGER NOT NULL DEFAULT 0"),
    ("items", "history_error", "TEXT"),
    ("prices", "source", "TEXT NOT NULL DEFAULT 'live'"),
    ("transactions", "market", "TEXT"),
    ("transactions", "steam_ref", "INTEGER"),
    ("transactions", "funds", "TEXT"),
]

# Środki transakcji: kupno — czym zapłacone, sprzedaż — gdzie trafiły pieniądze.
FUNDS = ("cash", "steam")  # gotówka | portfel Steam
FUNDS_LABELS = {"cash": "gotówka", "steam": "środki Steam"}
DEFAULT_FUNDS_KEY = "default_funds"
_OLD_DEFAULT_MARKET_KEY = "default_market"


# ---------- modele ----------


@dataclass
class Item:
    id: int
    appid: int
    name: str
    added_at: str
    status: str = "ok"
    last_ok_at: str | None = None
    last_try_at: str | None = None
    next_try_at: str | None = None
    fail_count: int = 0
    last_error: str | None = None
    force_refresh: int = 0
    lowest: int | None = None
    median: int | None = None
    volume: int | None = None
    fetched_at: str | None = None


@dataclass
class Transaction:
    id: int
    item_id: int
    kind: str
    quantity: int
    unit_price: int
    date: str
    note: str | None = None
    estimated: int = 0
    created_at: str = ""
    market: str | None = None  # dawny rynek (do wersji 0.7), nieużywany
    steam_ref: int | None = None  # cena Steama w dniu zakupu wpisana ręcznie
    funds: str | None = None  # cash | steam; None = domyślne środki


class ItemNotFound(Exception):
    pass


class AmbiguousItem(Exception):
    def __init__(self, matches: list[Item]):
        self.matches = matches
        super().__init__(", ".join(m.name for m in matches))


class CurrencyMismatch(Exception):
    pass


# ---------- czas ----------


def now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def from_iso(text: str | None) -> datetime | None:
    if not text:
        return None
    dt = datetime.fromisoformat(text)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def local_day(dt: datetime, tz: str = DEFAULT_TZ) -> str:
    return dt.astimezone(ZoneInfo(tz)).date().isoformat()


def today(tz: str = DEFAULT_TZ) -> str:
    return local_day(now_utc(), tz)


# ---------- połączenie i migracje ----------


def connect(path: str | Path, tz: str = DEFAULT_TZ) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 15000")
    try:
        _migrate(conn, path, tz)
    except Exception:
        conn.close()
        raise
    _wal(conn)  # worker i panel jednocześnie
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _wal(conn: sqlite3.Connection) -> None:
    """Tryb WAL. Przy jednoczesnym pierwszym starcie workera i panelu przełączenie trybu potrafi od razu
    zwrócić „database is locked” (bez czekania busy_timeout) — wtedy krótko ponawiamy."""
    for attempt in range(100):
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as err:
            if "locked" not in str(err) or attempt == 99:
                conn.close()
                raise
            time.sleep(0.05)


def _create_schema(conn: sqlite3.Connection) -> None:
    # bez executescript(): ono samo zatwierdza transakcję, a migracja musi być niepodzielna
    for statement in SCHEMA.split(";"):
        if statement.strip():
            conn.execute(statement)


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


def _add_missing_columns(conn: sqlite3.Connection) -> None:
    for table, column, ddl in _ADDED_COLUMNS:
        if column not in _columns(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def _migrate(conn: sqlite3.Connection, path: Path, tz: str) -> None:
    if conn.execute("PRAGMA user_version").fetchone()[0] >= SCHEMA_VERSION:
        return

    # worker i panel mogą wystartować razem — migrację robi tylko pierwszy, drugi czeka na blokadę
    conn.execute("PRAGMA foreign_keys = OFF")  # inaczej przebudowa tabel skasowałaby historię cen
    conn.execute("BEGIN IMMEDIATE")
    try:
        old_version = conn.execute("PRAGMA user_version").fetchone()[0]
        if old_version >= SCHEMA_VERSION:
            conn.execute("COMMIT")
            return
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "items" in tables and "quantity" in _columns(conn, "items"):
            backup = path.with_name(path.name + ".v1-backup")
            if not backup.exists():
                shutil.copy2(path, backup)  # kopia bezpieczeństwa bazy z etapu 1
            _migrate_v1(conn, tz)
        else:
            _create_schema(conn)
            _add_missing_columns(conn)
        if old_version < 7:
            _migrate_funds(conn)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def _migrate_funds(conn: sqlite3.Connection) -> None:
    """Wersja 0.8: zamiast rynku zakupu (CSFloat/Steam) — środki (gotówka/portfel Steam).

    Zakup z CSFloata był płacony gotówką, zakup na Steamie — środkami z portfela Steam.
    Domyślny rynek staje się domyślnymi środkami. Działa wewnątrz transakcji z _migrate().
    """
    if "market" in _columns(conn, "transactions"):
        conn.execute("UPDATE transactions SET funds = CASE market WHEN 'csfloat' THEN 'cash' "
                     "WHEN 'steam' THEN 'steam' END WHERE funds IS NULL AND market IN ('csfloat', 'steam')")
    old = conn.execute("SELECT value FROM meta WHERE key = ?", (_OLD_DEFAULT_MARKET_KEY,)).fetchone()
    have = conn.execute("SELECT 1 FROM meta WHERE key = ?", (DEFAULT_FUNDS_KEY,)).fetchone()
    if old and not have and old["value"] in ("csfloat", "steam"):
        conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)",
                     (DEFAULT_FUNDS_KEY, "cash" if old["value"] == "csfloat" else "steam"))


def _migrate_v1(conn: sqlite3.Connection, tz: str) -> None:
    """Etap 1 miał ilość zapisaną przy przedmiocie i nie znał cen zakupu.

    Każdy przedmiot dostaje jedną transakcję kupna z tą ilością. Ceną zakupu zostaje
    pierwsza pobrana cena (mediana, a bez niej najniższa oferta), oznaczona jako
    szacunkowa — do poprawienia w panelu. Działa wewnątrz transakcji z _migrate().
    """
    old_items = conn.execute("SELECT id, appid, market_hash_name, quantity, added_at FROM items").fetchall()
    old_prices = conn.execute(
        "SELECT id, item_id, fetched_at, currency, lowest, median, volume FROM prices ORDER BY id"
    ).fetchall()

    conn.execute("ALTER TABLE items RENAME TO items_v1")
    conn.execute("ALTER TABLE prices RENAME TO prices_v1")
    conn.execute("DROP INDEX IF EXISTS idx_prices_item_time")
    _create_schema(conn)

    currencies = set()
    last_ok: dict[int, str] = {}
    for p in old_prices:
        fetched = from_iso(p["fetched_at"])
        conn.execute(
            "INSERT INTO prices (id, item_id, fetched_at, day, currency, lowest, median, volume) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (p["id"], p["item_id"], iso(fetched), local_day(fetched, tz), p["currency"],
             p["lowest"], p["median"], p["volume"]),
        )
        currencies.add(p["currency"])
        last_ok[p["item_id"]] = iso(fetched)

    created = iso(now_utc())
    for it in old_items:
        conn.execute(
            "INSERT INTO items (id, appid, market_hash_name, added_at, last_ok_at) VALUES (?, ?, ?, ?, ?)",
            (it["id"], it["appid"], it["market_hash_name"], it["added_at"], last_ok.get(it["id"])),
        )
        first = conn.execute(
            "SELECT median, lowest FROM prices WHERE item_id = ? ORDER BY fetched_at, id LIMIT 1", (it["id"],)
        ).fetchone()
        unit = 0
        if first is not None:
            unit = first["median"] if first["median"] is not None else (first["lowest"] or 0)
        conn.execute(
            "INSERT INTO transactions (item_id, kind, quantity, unit_price, date, note, estimated, created_at) "
            "VALUES (?, 'buy', ?, ?, ?, ?, 1, ?)",
            (it["id"], it["quantity"], unit, local_day(from_iso(it["added_at"]), tz),
             "z etapu 1 — uzupełnij cenę zakupu", created),
        )

    if len(currencies) == 1:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('currency', ?)", (currencies.pop(),))

    conn.execute("DROP TABLE prices_v1")
    conn.execute("DROP TABLE items_v1")


# ---------- meta / stan ----------


def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn: sqlite3.Connection, values: dict[str, object]) -> None:
    with conn:
        conn.executemany(
            "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            [(k, str(v)) for k, v in values.items()],
        )


def ensure_currency(conn: sqlite3.Connection, requested: str | None) -> str:
    """Baza ma jedną walutę, ustaloną przy pierwszym użyciu."""
    stored = get_meta(conn, "currency")
    if stored is None:
        stored = (requested or "PLN").upper()
        set_meta(conn, {"currency": stored})
    elif requested and requested.upper() != stored:
        raise CurrencyMismatch(f"baza jest w walucie {stored}, a podano {requested.upper()}")
    return stored


def bump_revision(conn: sqlite3.Connection) -> None:
    """Zmienia się przy każdej zmianie transakcji — panel wie wtedy, że trzeba przeliczyć wykres."""
    conn.execute(
        "INSERT INTO meta (key, value) VALUES ('tx_rev', '1') "
        "ON CONFLICT (key) DO UPDATE SET value = CAST(value AS INTEGER) + 1"
    )


# ---------- przedmioty ----------

_ITEM_SQL = """
SELECT i.id, i.appid, i.market_hash_name AS name, i.added_at, i.status, i.last_ok_at, i.last_try_at,
       i.next_try_at, i.fail_count, i.last_error, i.force_refresh,
       p.lowest, p.median, p.volume, p.fetched_at
FROM items i
LEFT JOIN prices p ON p.id = (
    SELECT id FROM prices WHERE item_id = i.id ORDER BY fetched_at DESC, id DESC LIMIT 1
)
"""


def list_items(conn: sqlite3.Connection) -> list[Item]:
    rows = conn.execute(_ITEM_SQL + " ORDER BY i.market_hash_name COLLATE NOCASE").fetchall()
    return [Item(**dict(r)) for r in rows]


def get_item(conn: sqlite3.Connection, item_id: int) -> Item | None:
    row = conn.execute(_ITEM_SQL + " WHERE i.id = ?", (item_id,)).fetchone()
    return Item(**dict(row)) if row else None


def get_item_by_name(conn: sqlite3.Connection, name: str, appid: int = 730) -> Item | None:
    row = conn.execute(_ITEM_SQL + " WHERE i.appid = ? AND i.market_hash_name = ?", (appid, name)).fetchone()
    return Item(**dict(row)) if row else None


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


def ensure_item(conn: sqlite3.Connection, name: str, appid: int = 730, commit: bool = True) -> int:
    """Zwraca id przedmiotu; dodaje go, jeśli go nie ma."""
    conn.execute(
        "INSERT INTO items (appid, market_hash_name, added_at) VALUES (?, ?, ?) "
        "ON CONFLICT (appid, market_hash_name) DO NOTHING",
        (appid, name, iso(now_utc())),
    )
    if commit:
        conn.commit()
    return conn.execute(
        "SELECT id FROM items WHERE appid = ? AND market_hash_name = ?", (appid, name)
    ).fetchone()["id"]


def rename_item(conn: sqlite3.Connection, item_id: int, new_name: str, appid: int | None = None) -> int:
    """Zmienia nazwę przedmiotu. Jeśli przedmiot o nowej nazwie już jest, łączy oba w jeden
    (transakcje i historia cen przechodzą do niego). Zwraca id przedmiotu po zmianie."""
    row = conn.execute("SELECT appid FROM items WHERE id = ?", (item_id,)).fetchone()
    if row is None:
        raise ItemNotFound(str(item_id))
    appid = appid if appid is not None else row["appid"]
    other = conn.execute(
        "SELECT id FROM items WHERE appid = ? AND market_hash_name = ?", (appid, new_name)
    ).fetchone()
    with conn:
        if other is not None and other["id"] != item_id:
            target = other["id"]
            for table in ("transactions", "prices", "fetch_log"):
                conn.execute(f"UPDATE {table} SET item_id = ? WHERE item_id = ?", (target, item_id))
            conn.execute("DELETE FROM cash_prices WHERE item_id = ?", (item_id,))
            conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
            conn.execute(
                "UPDATE items SET force_refresh = 1, next_try_at = NULL, status = 'ok', fail_count = 0, "
                "last_error = NULL WHERE id = ?",
                (target,),
            )
            # dwie historie Steama nakładają się — pobierzemy ją od nowa dla połączonego przedmiotu
            conn.execute("DELETE FROM prices WHERE item_id = ? AND source = 'history'", (target,))
        else:
            target = item_id
            conn.execute(
                "UPDATE items SET market_hash_name = ?, appid = ?, status = 'ok', fail_count = 0, next_try_at = NULL, "
                "last_error = NULL, force_refresh = 1 WHERE id = ?",
                (new_name, appid, item_id),
            )
            conn.execute("DELETE FROM prices WHERE item_id = ? AND source = 'history'", (target,))
        conn.execute(
            "UPDATE items SET history_status = NULL, history_from = NULL, history_at = NULL, "
            "history_next_try = NULL, history_fails = 0, history_error = NULL WHERE id = ?",
            (target,),
        )
        if other is None or other["id"] == item_id:
            # ceny Skinporta były dla starej nazwy — przyjdą nowe przy najbliższym odświeżeniu
            conn.execute("DELETE FROM cash_prices WHERE item_id = ?", (target,))
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('skinport_refresh_requested', '1') "
            "ON CONFLICT (key) DO UPDATE SET value = '1'"
        )
        bump_revision(conn)
    return target


def remove_item(conn: sqlite3.Connection, item_id: int) -> None:
    with conn:
        conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
        bump_revision(conn)


def request_refresh(conn: sqlite3.Connection, item_id: int | None = None) -> None:
    """Oznacza przedmiot (albo wszystkie), żeby worker pobrał cenę jak najszybciej."""
    with conn:
        if item_id is None:
            conn.execute("UPDATE items SET force_refresh = 1, next_try_at = NULL")
        else:
            conn.execute("UPDATE items SET force_refresh = 1, next_try_at = NULL WHERE id = ?", (item_id,))


# ---------- transakcje ----------


def list_transactions(conn: sqlite3.Connection, item_id: int | None = None) -> list[Transaction]:
    sql = "SELECT * FROM transactions"
    args: tuple = ()
    if item_id is not None:
        sql += " WHERE item_id = ?"
        args = (item_id,)
    rows = conn.execute(sql + " ORDER BY date, id", args).fetchall()
    return [Transaction(**dict(r)) for r in rows]


def get_transaction(conn: sqlite3.Connection, tx_id: int) -> Transaction | None:
    row = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
    return Transaction(**dict(row)) if row else None


def add_transaction(
    conn: sqlite3.Connection,
    item_id: int,
    kind: str,
    quantity: int,
    unit_price: int,
    day: str | date,
    note: str | None = None,
    estimated: bool = False,
    commit: bool = True,
    funds: str | None = None,
    steam_ref: int | None = None,
) -> int:
    cur = conn.execute(
        "INSERT INTO transactions (item_id, kind, quantity, unit_price, date, note, estimated, created_at, funds, "
        "steam_ref) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (item_id, kind, quantity, unit_price, str(day), note or None, int(estimated), iso(now_utc()),
         funds if funds in FUNDS else None, steam_ref if kind == "buy" and steam_ref else None),
    )
    bump_revision(conn)
    if commit:
        conn.commit()
    return cur.lastrowid


def update_transaction(
    conn: sqlite3.Connection, tx_id: int, kind: str, quantity: int, unit_price: int, day: str, note: str | None,
    funds: str | None = None, steam_ref: int | None = None,
) -> None:
    with conn:
        conn.execute(
            "UPDATE transactions SET kind = ?, quantity = ?, unit_price = ?, date = ?, note = ?, estimated = 0, "
            "funds = ?, steam_ref = ? WHERE id = ?",
            (kind, quantity, unit_price, day, note or None, funds if funds in FUNDS else None,
             steam_ref if kind == "buy" and steam_ref else None, tx_id),
        )
        bump_revision(conn)


def set_item_funds(conn: sqlite3.Connection, item_id: int, funds: str) -> int:
    """Ustawia środki wszystkich zakupów przedmiotu. Zwraca liczbę zmienionych zakupów."""
    if funds not in FUNDS:
        raise ValueError(funds)
    with conn:
        n = conn.execute("UPDATE transactions SET funds = ? WHERE item_id = ? AND kind = 'buy'",
                         (funds, item_id)).rowcount
        bump_revision(conn)
    return n


def default_funds(conn: sqlite3.Connection) -> str:
    value = get_meta(conn, DEFAULT_FUNDS_KEY)
    return value if value in FUNDS else "steam"


def set_default_funds(conn: sqlite3.Connection, funds: str) -> None:
    if funds not in FUNDS:
        raise ValueError(funds)
    set_meta(conn, {DEFAULT_FUNDS_KEY: funds})
    with conn:
        bump_revision(conn)


def delete_transaction(conn: sqlite3.Connection, tx_id: int) -> None:
    with conn:
        conn.execute("DELETE FROM transactions WHERE id = ?", (tx_id,))
        bump_revision(conn)


# ---------- ceny ----------


def save_price(
    conn: sqlite3.Connection, item_id: int, currency: str, lowest, median, volume,
    when: datetime | None = None, tz: str = DEFAULT_TZ,
) -> None:
    when = when or now_utc()
    conn.execute(
        "INSERT INTO prices (item_id, fetched_at, day, currency, lowest, median, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (item_id, iso(when), local_day(when, tz), currency, lowest, median, volume),
    )


def remove_empty_prices(conn: sqlite3.Connection) -> int:
    """Usuwa zapisy bez żadnej ceny (wersja 0.2 zapisywała tak puste odpowiedzi Steama).

    Przedmiot, który przez to traci jedyną cenę, wraca do kolejki jako „bez ceny”.
    """
    with conn:
        cur = conn.execute("DELETE FROM prices WHERE lowest IS NULL AND median IS NULL")
        if cur.rowcount:
            conn.execute(
                "UPDATE items SET last_ok_at = (SELECT MAX(fetched_at) FROM prices "
                "WHERE prices.item_id = items.id AND source = 'live')"
            )
    return cur.rowcount


def price_history(conn: sqlite3.Connection, item_id: int, limit: int | None = None) -> list[sqlite3.Row]:
    sql = ("SELECT fetched_at, day, currency, lowest, median, volume, source FROM prices WHERE item_id = ? "
           "ORDER BY fetched_at DESC, id DESC")
    args: tuple = (item_id,)
    if limit:
        sql += " LIMIT ?"
        args += (limit,)
    return conn.execute(sql, args).fetchall()


def daily_closes(conn: sqlite3.Connection, item_id: int | None = None) -> list[sqlite3.Row]:
    """Średnia cena Steama każdego przedmiotu w każdym dniu (worker pobiera ją do 2× dziennie;
    dni z historii Steama mają jedną dzienną medianę sprzedaży)."""
    where, args = ("WHERE item_id = ?", (item_id,)) if item_id is not None else ("", ())
    return conn.execute(
        "SELECT item_id, day, CAST(ROUND(AVG(lowest)) AS INTEGER) AS lowest, "
        "CAST(ROUND(AVG(median)) AS INTEGER) AS median, MAX(volume) AS volume, MIN(source) AS source "
        f"FROM prices {where} GROUP BY item_id, day ORDER BY day, item_id",
        args,
    ).fetchall()


# ---------- ceny gotówkowe (Skinport) ----------


def save_cash_prices(conn: sqlite3.Connection, rows: list[tuple[int, int, int | None, str]], currency: str,
                     when: datetime | None = None, tz: str = DEFAULT_TZ) -> None:
    """rows: (item_id, cena w groszach, liczba sprzedaży, okno). Jedna cena na dzień — nowsza zastępuje."""
    when = when or now_utc()
    day = local_day(when, tz)
    with conn:
        conn.executemany(
            "INSERT INTO cash_prices (item_id, day, fetched_at, currency, price, volume, win) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (item_id, day) DO UPDATE SET "
            "fetched_at = excluded.fetched_at, currency = excluded.currency, price = excluded.price, "
            "volume = excluded.volume, win = excluded.win",
            [(item_id, day, iso(when), currency, price, volume, win) for item_id, price, volume, win in rows],
        )


def cash_rows(conn: sqlite3.Connection, item_id: int | None = None) -> list[sqlite3.Row]:
    where, args = ("WHERE item_id = ?", (item_id,)) if item_id is not None else ("", ())
    return conn.execute(
        f"SELECT item_id, day, fetched_at, price, volume, win FROM cash_prices {where} ORDER BY day, item_id", args
    ).fetchall()


def latest_cash(conn: sqlite3.Connection) -> dict[int, sqlite3.Row]:
    rows = conn.execute(
        "SELECT c.item_id, c.day, c.fetched_at, c.price, c.volume, c.win FROM cash_prices c "
        "JOIN (SELECT item_id, MAX(day) AS day FROM cash_prices GROUP BY item_id) m "
        "ON m.item_id = c.item_id AND m.day = c.day"
    ).fetchall()
    return {r["item_id"]: r for r in rows}


# ---------- log pobrań ----------


def log_fetch(conn: sqlite3.Connection, when: datetime, item_id: int | None, outcome: str, detail: str | None = None) -> None:
    conn.execute(
        "INSERT INTO fetch_log (ts, item_id, outcome, detail) VALUES (?, ?, ?, ?)",
        (iso(when), item_id, outcome, detail),
    )


def recent_log(conn: sqlite3.Connection, limit: int = 50) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT l.ts, l.outcome, l.detail, l.item_id, i.market_hash_name AS name FROM fetch_log l "
        "LEFT JOIN items i ON i.id = l.item_id ORDER BY l.id DESC LIMIT ?",
        (limit,),
    ).fetchall()


def log_counts_since(conn: sqlite3.Connection, since: datetime) -> dict[str, int]:
    rows = conn.execute(
        "SELECT outcome, COUNT(*) AS n FROM fetch_log WHERE ts >= ? GROUP BY outcome", (iso(since),)
    ).fetchall()
    return {r["outcome"]: r["n"] for r in rows}


def prune_log(conn: sqlite3.Connection, older_than: datetime) -> None:
    with conn:
        conn.execute("DELETE FROM fetch_log WHERE ts < ?", (iso(older_than),))


# ---------- kopia zapasowa ----------


def backup(conn: sqlite3.Connection, target: str | Path) -> Path:
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    dest = sqlite3.connect(target)
    try:
        conn.backup(dest)
    finally:
        dest.close()
    return target
