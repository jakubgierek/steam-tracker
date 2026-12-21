"""Ceny z rynku za prawdziwe pieniądze — Skinport.

Ceny na Steamie są w środkach portfela Steam, których nie da się wypłacić, więc są
zwykle o 20–30% wyższe niż na rynkach płacących gotówką (CSFloat, Skinport, BUFF).
Do wyceny portfela bierzemy medianę faktycznych sprzedaży ze Skinporta.

API Skinporta jest publiczne (bez klucza), podaje ceny od razu w PLN i jednym zapytaniem
zwraca wszystkie przedmioty CS2. Limit: 8 zapytań na 5 minut, odpowiedzi są cache'owane
5 minut, a serwer wymaga kompresji Brotli (pakiet `brotli`). Odświeżamy co kilka godzin —
to zupełnie inny serwer niż Steam, więc nie zabiera nic z limitu Steama.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

import requests

from . import db

SALES_URL = "https://api.skinport.com/v1/sales/history"
CURRENCIES = {"AUD", "BRL", "CAD", "CHF", "CNY", "CZK", "DKK", "EUR", "GBP", "HRK", "NOK", "PLN", "RUB",
              "SEK", "TRY", "USD"}
# (pole w odpowiedzi, etykieta, minimalna liczba sprzedaży, żeby mediana coś znaczyła)
WINDOWS = [("last_7_days", "7d", 3), ("last_30_days", "30d", 3), ("last_90_days", "90d", 1)]
USER_AGENT = "steam-tracker (prywatny tracker portfela; github.com/jakubgierek)"


BLOCKED_RETRY_HOURS = 24.0  # Skinport (Cloudflare) blokuje adres serwera — nie pytamy częściej


class SkinportError(Exception):
    def __init__(self, message: str, blocked: bool = False):
        super().__init__(message)
        self.blocked = blocked


@dataclass(frozen=True)
class Quote:
    price: float  # mediana sprzedaży w walucie zapytania
    volume: int
    window: str


def _brotli_available() -> bool:
    for name in ("brotli", "brotlicffi"):
        try:
            __import__(name)
            return True
        except ImportError:
            continue
    return False


def _window(entry: dict) -> Quote | None:
    for key, label, min_volume in WINDOWS:
        w = entry.get(key) or {}
        median, volume = w.get("median"), w.get("volume") or 0
        if median is not None and volume >= min_volume:
            try:
                return Quote(float(median), int(volume), label)
            except (TypeError, ValueError):
                continue
    return None


def quotes(data: list) -> dict[str, Quote]:
    """Odpowiedź /v1/sales/history -> {market_hash_name: Quote}.

    Doppler i podobne mają osobne wpisy na każdą fazę (`version`). Gdy jest wpis ogólny
    (bez fazy), bierzemy jego; inaczej medianę faz ważoną liczbą sprzedaży — nie wiemy,
    jaką fazę masz.
    """
    general: dict[str, Quote] = {}
    variants: dict[str, list[Quote]] = {}
    for entry in data if isinstance(data, list) else []:
        if not isinstance(entry, dict) or not entry.get("market_hash_name"):
            continue
        q = _window(entry)
        if q is None:
            continue
        name = entry["market_hash_name"]
        if entry.get("version"):
            variants.setdefault(name, []).append(q)
        else:
            general[name] = q
    out = dict(general)
    for name, qs in variants.items():
        if name in out:
            continue
        qs = sorted(qs, key=lambda q: q.price)
        total = sum(q.volume for q in qs)
        acc = 0
        for q in qs:
            acc += q.volume
            if acc * 2 >= total:
                out[name] = Quote(q.price, total, qs[-1].window)
                break
    return out


def fetch(currency: str, session: requests.Session | None = None, timeout: float = 60) -> dict[str, Quote]:
    currency = currency.upper()
    if currency not in CURRENCIES:
        raise SkinportError(f"Skinport nie obsługuje waluty {currency}")
    if not _brotli_available():
        raise SkinportError("brak pakietu brotli — uruchom na serwerze: bash deploy/install.sh")
    session = session or requests.Session()
    try:
        res = session.get(
            SALES_URL,
            params={"app_id": 730, "currency": currency},
            headers={"Accept-Encoding": "br", "Accept": "application/json", "User-Agent": USER_AGENT},
            timeout=timeout,
        )
    except requests.RequestException as err:
        raise SkinportError(f"brak połączenia ze Skinportem ({err.__class__.__name__})") from err
    if res.status_code == 429:
        raise SkinportError("Skinport: za dużo zapytań (429) — spróbuję później")
    if res.status_code == 403:
        # strona HTML od Cloudflare zamiast odpowiedzi API: adres IP serwera jest zablokowany
        raise SkinportError("Skinport blokuje zapytania z tego serwera (403 od Cloudflare) — "
                            "ponawiam raz na dobę", blocked=True)
    if res.status_code != 200:
        raise SkinportError(f"Skinport odpowiedział HTTP {res.status_code}")
    try:
        data = res.json()
    except ValueError as err:
        raise SkinportError("nieoczekiwana odpowiedź Skinporta") from err
    if not isinstance(data, list) or len(data) < 100:
        raise SkinportError("Skinport zwrócił podejrzanie mało przedmiotów")
    return quotes(data)


def refresh(conn: sqlite3.Connection, currency: str, session: requests.Session | None = None,
            tz: str = db.DEFAULT_TZ) -> tuple[int, int]:
    """Pobiera ceny i zapisuje je dla przedmiotów CS2 z bazy. Zwraca (z ceną, bez ceny)."""
    now = db.now_utc()
    db.set_meta(conn, {"skinport_last_attempt": db.iso(now), "skinport_refresh_requested": 0})
    try:
        found = fetch(currency, session)
    except SkinportError as err:
        db.set_meta(conn, {"skinport_error": str(err), "skinport_blocked": int(err.blocked)})
        raise
    items = conn.execute("SELECT id, market_hash_name AS name FROM items WHERE appid = 730").fetchall()
    rows, missing = [], 0
    for it in items:
        q = found.get(it["name"])
        if q is None:
            missing += 1
            continue
        rows.append((it["id"], round(q.price * 100), q.volume, q.window))
    db.save_cash_prices(conn, rows, currency, now, tz)
    db.set_meta(conn, {"skinport_updated_at": db.iso(now), "skinport_error": "", "skinport_blocked": 0,
                       "skinport_priced": len(rows), "skinport_missing": missing})
    return len(rows), missing


def needs_refresh(conn: sqlite3.Connection, max_age_hours: float, retry_minutes: float,
                  min_gap_minutes: float = 5) -> bool:
    now = db.now_utc()
    last_attempt = db.from_iso(db.get_meta(conn, "skinport_last_attempt"))
    since_attempt = (now - last_attempt).total_seconds() / 60 if last_attempt else None
    if since_attempt is not None and since_attempt < min_gap_minutes:
        return False  # limit Skinporta: 8 zapytań na 5 minut
    if db.get_meta(conn, "skinport_refresh_requested") == "1":
        return True
    if db.get_meta(conn, "skinport_blocked") == "1":
        return since_attempt is None or since_attempt >= BLOCKED_RETRY_HOURS * 60
    updated = db.from_iso(db.get_meta(conn, "skinport_updated_at"))
    if updated is None or (now - updated).total_seconds() > max_age_hours * 3600:
        return since_attempt is None or since_attempt >= retry_minutes
    return False


def info(conn: sqlite3.Connection) -> dict:
    def num(key):
        try:
            return int(db.get_meta(conn, key) or 0)
        except ValueError:
            return 0
    return {
        "updated_at": db.from_iso(db.get_meta(conn, "skinport_updated_at")),
        "error": db.get_meta(conn, "skinport_error") or None,
        "blocked": db.get_meta(conn, "skinport_blocked") == "1",
        "priced": num("skinport_priced"),
        "missing": num("skinport_missing"),
    }
