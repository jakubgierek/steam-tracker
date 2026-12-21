"""Historia cen ze Steama dla dni, w których worker jeszcze nie pobierał cen.

Worker pobiera historię raz dla każdego przedmiotu, w wolnych chwilach między zwykłymi
zapytaniami. Zapisujemy dzienne mediany sprzedaży od dnia pierwszego zakupu (minimum rok
wstecz) jako ceny ze źródłem `history`, tylko w dni bez własnej ceny workera. Steam podaje
historię w walucie zależnej od kraju serwera, więc przeliczamy ją kursem NBP z danego dnia.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from . import db, fx
from .steam import HistoryResult

MIN_DAYS_BACK = 365  # obserwowane przedmioty i świeże zakupy: przynajmniej rok historii
MARGIN_DAYS = 7  # kilka dni przed pierwszym zakupem, żeby wykres nie zaczynał się od skoku
NONE_RETRY_DAYS = 7  # Steam nie ma historii (nowy przedmiot): spróbuj znowu za tydzień
RETRY_STEPS_MIN = [10, 30, 120, 360, 1440]


@dataclass
class Pending:
    id: int
    appid: int
    name: str
    from_day: str  # od kiedy potrzebujemy historii


def needed_from(first_tx_day: str | None, today: str) -> str:
    year_ago = date.fromisoformat(today) - timedelta(days=MIN_DAYS_BACK)
    start = min(date.fromisoformat(first_tx_day), year_ago) if first_tx_day else year_ago
    return (start - timedelta(days=MARGIN_DAYS)).isoformat()


def pending(conn: sqlite3.Connection, now: datetime, today: str) -> list[Pending]:
    """Przedmioty, dla których trzeba pobrać (albo pobrać jeszcze raz) historię."""
    rows = conn.execute(
        "SELECT i.id, i.appid, i.market_hash_name AS name, i.status, i.history_status, i.history_from, "
        "i.history_next_try, (SELECT MIN(date) FROM transactions t WHERE t.item_id = i.id) AS first_tx "
        "FROM items i WHERE i.status != 'not_found' ORDER BY first_tx IS NULL, first_tx, i.id"
    ).fetchall()
    out = []
    for r in rows:
        want = needed_from(r["first_tx"], today)
        next_try = db.from_iso(r["history_next_try"])
        status = r["history_status"]
        if status in ("error", "none") and next_try and next_try > now:
            continue
        if status == "ok" and r["history_from"] and r["history_from"] <= want:
            continue
        if status == "none" and not next_try:
            continue
        out.append(Pending(r["id"], r["appid"], r["name"], want))
    return out


def counts(conn: sqlite3.Connection, today: str) -> dict:
    total = conn.execute("SELECT COUNT(*) FROM items WHERE status != 'not_found'").fetchone()[0]
    rows = conn.execute(
        "SELECT history_status AS s, COUNT(*) AS n FROM items WHERE status != 'not_found' GROUP BY history_status"
    ).fetchall()
    by = {r["s"]: r["n"] for r in rows}
    return {
        "total": total,
        "ok": by.get("ok", 0),
        "none": by.get("none", 0),
        "error": by.get("error", 0),
        "waiting": len(pending(conn, db.now_utc(), today)),
        "currency": db.get_meta(conn, "history_currency"),
        "days": conn.execute("SELECT COUNT(*) FROM prices WHERE source = 'history'").fetchone()[0],
        "errors": conn.execute(
            "SELECT id, market_hash_name AS name, history_error, history_next_try FROM items "
            "WHERE history_status = 'error' ORDER BY id LIMIT 50"
        ).fetchall(),
    }


def _weighted_median(values: list[tuple[float, int]]) -> float:
    values = sorted(values)
    total = sum(w for _, w in values)
    acc = 0
    for v, w in values:
        acc += w
        if acc * 2 >= total:
            return v
    return values[-1][0]


def daily(result: HistoryResult) -> dict[str, tuple[float, int | None]]:
    """Punkty Steama (dzienne i godzinowe) -> {dzień UTC: (mediana, sprzedaż w tym dniu)}."""
    by_day: dict[str, list[tuple[float, int]]] = {}
    volumes: dict[str, int | None] = {}
    for p in result.points:
        d = p.time.date().isoformat()
        by_day.setdefault(d, []).append((p.price, max(p.volume or 0, 1)))
        if p.volume is not None:
            volumes[d] = (volumes.get(d) or 0) + p.volume
        else:
            volumes.setdefault(d, None)
    return {d: (_weighted_median(v), volumes.get(d)) for d, v in by_day.items()}


def save(conn: sqlite3.Connection, item_id: int, result: HistoryResult, db_currency: str, from_day: str,
         today: str, session=None) -> int:
    """Zapisuje historię (po przeliczeniu waluty). Zwraca liczbę zapisanych dni.

    Dni z ceną pobraną przez workera zostają nietknięte, a dni po ostatniej cenie workera
    pomijamy (bieżąca cena zostaje jego). Dzisiejszy dzień też, bo jeszcze trwa.
    """
    days = {d: v for d, v in daily(result).items() if from_day <= d < today}
    src = result.currency
    if days and src is None:
        raise fx.FxError("Steam nie podał waluty historii")
    if days and src != db_currency:
        fx.ensure_rates(conn, src, min(days), max(days), session)
        fx.ensure_rates(conn, db_currency, min(days), max(days), session)
    conv = fx.Converter(conn, src or db_currency, db_currency)
    live_days = {r[0] for r in conn.execute(
        "SELECT DISTINCT day FROM prices WHERE item_id = ? AND source = 'live'", (item_id,))}
    last_live = max(live_days) if live_days else None
    rows = []
    for d, (price, volume) in sorted(days.items()):
        # tylko luki przed ostatnią ceną workera — bieżącą ceną zostaje zawsze ta z workera
        if d in live_days or (last_live is not None and d > last_live):
            continue
        rate = conv.rate(d)
        if rate is None:
            continue
        cents = round(price * rate * 100)
        if cents <= 0:
            continue
        rows.append((item_id, f"{d}T00:00:00+00:00", d, db_currency, None, cents, volume, "history"))
    with conn:
        conn.execute("DELETE FROM prices WHERE item_id = ? AND source = 'history'", (item_id,))
        conn.executemany(
            "INSERT INTO prices (item_id, fetched_at, day, currency, lowest, median, volume, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    return len(rows)


def mark(conn: sqlite3.Connection, item_id: int, status: str, now: datetime, from_day: str | None = None,
         error: str | None = None, fails: int = 0) -> None:
    if status == "ok":
        next_try = None
    elif status == "none":
        next_try = db.iso(now + timedelta(days=NONE_RETRY_DAYS))
    else:
        next_try = db.iso(now + timedelta(minutes=RETRY_STEPS_MIN[min(fails, len(RETRY_STEPS_MIN)) - 1]))
    with conn:
        conn.execute(
            "UPDATE items SET history_status = ?, history_from = COALESCE(?, history_from), history_at = ?, "
            "history_next_try = ?, history_fails = ?, history_error = ? WHERE id = ?",
            (status, from_day, db.iso(now), next_try, fails, error, item_id),
        )


def fails(conn: sqlite3.Connection, item_id: int) -> int:
    row = conn.execute("SELECT history_fails FROM items WHERE id = ?", (item_id,)).fetchone()
    return row[0] if row else 0


def reset(conn: sqlite3.Connection, item_id: int | None = None) -> int:
    """Kolejka od nowa: worker pobierze historię jeszcze raz."""
    sql = ("UPDATE items SET history_status = NULL, history_from = NULL, history_next_try = NULL, "
           "history_fails = 0, history_error = NULL")
    with conn:
        if item_id is None:
            return conn.execute(sql).rowcount
        return conn.execute(sql + " WHERE id = ?", (item_id,)).rowcount
