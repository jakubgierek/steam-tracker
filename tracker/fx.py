"""Kursy walut NBP (średnie, tabela A) do przeliczania historii cen Steama.

Steam podaje historię w walucie zależnej od kraju serwera (np. USD), a baza liczy się
w swojej walucie (zwykle PLN). Kurs z danego dnia bierzemy z API NBP — bez klucza,
bez limitu, z danymi od 2002 r. Pobrane kursy zostają w tabeli `fx_rates`, więc każdy
okres pobieramy tylko raz. W dni bez kursu (weekendy, święta) obowiązuje ostatni
wcześniejszy kurs, tak jak w księgowości.
"""

from __future__ import annotations

import sqlite3
from bisect import bisect_right
from datetime import date, timedelta

import requests

from . import db

NBP_URL = "https://api.nbp.pl/api/exchangerates/rates/a/{code}/{start}/{end}/"
MAX_DAYS = 366  # NBP oddaje najwyżej 367 dni w jednym zapytaniu
SUPPORTED = {"USD", "EUR", "GBP", "CHF", "BRL", "NOK", "CAD", "AUD"}  # + PLN (bez przeliczania)


class FxError(Exception):
    pass


def _covered(conn: sqlite3.Connection, code: str) -> tuple[str | None, str | None]:
    return db.get_meta(conn, f"fx_{code}_from"), db.get_meta(conn, f"fx_{code}_to")


def _download(code: str, start: date, end: date, session: requests.Session) -> list[tuple[str, float]]:
    out: list[tuple[str, float]] = []
    chunk_start = start
    while chunk_start <= end:
        chunk_end = min(end, chunk_start + timedelta(days=MAX_DAYS - 1))
        url = NBP_URL.format(code=code.lower(), start=chunk_start.isoformat(), end=chunk_end.isoformat())
        try:
            res = session.get(url, params={"format": "json"}, headers={"Accept": "application/json"}, timeout=20)
        except requests.RequestException as err:
            raise FxError(f"brak połączenia z NBP ({err.__class__.__name__})") from err
        if res.status_code == 404:  # w tym okresie nie było żadnego kursu (np. same święta)
            chunk_start = chunk_end + timedelta(days=1)
            continue
        if res.status_code != 200:
            raise FxError(f"NBP odpowiedział HTTP {res.status_code}")
        try:
            rates = res.json()["rates"]
            out += [(r["effectiveDate"], float(r["mid"])) for r in rates]
        except (ValueError, KeyError, TypeError) as err:
            raise FxError("nieoczekiwana odpowiedź NBP") from err
        chunk_start = chunk_end + timedelta(days=1)
    return out


def ensure_rates(conn: sqlite3.Connection, code: str, start: str, end: str,
                 session: requests.Session | None = None) -> None:
    """Dociąga kursy tak, żeby baza miała ciągły okres obejmujący [start, end]."""
    code = code.upper()
    if code == "PLN":
        return
    if code not in SUPPORTED:
        raise FxError(f"nieobsługiwana waluta {code}")
    # tydzień zapasu wstecz: kurs z piątku obowiązuje w weekend i święta na początku okresu
    want_from = date.fromisoformat(start) - timedelta(days=10)
    want_to = min(date.fromisoformat(end), date.fromisoformat(db.today()))
    have_from, have_to = _covered(conn, code)
    ranges: list[tuple[date, date]] = []
    if have_from is None or have_to is None:
        ranges.append((want_from, want_to))
    else:
        hf, ht = date.fromisoformat(have_from), date.fromisoformat(have_to)
        if want_from < hf:
            ranges.append((want_from, hf - timedelta(days=1)))
        if want_to > ht:
            ranges.append((ht + timedelta(days=1), want_to))
    if not ranges:
        return
    session = session or requests.Session()
    rows: list[tuple[str, float]] = []
    for a, b in ranges:
        if a <= b:
            rows += _download(code, a, b, session)
    new_from = min([want_from] + ([date.fromisoformat(have_from)] if have_from else []))
    new_to = max([want_to] + ([date.fromisoformat(have_to)] if have_to else []))
    with conn:
        conn.executemany(
            "INSERT INTO fx_rates (code, day, rate) VALUES (?, ?, ?) "
            "ON CONFLICT (code, day) DO UPDATE SET rate = excluded.rate",
            [(code, d, r) for d, r in rows],
        )
        db.set_meta(conn, {f"fx_{code}_from": new_from.isoformat(), f"fx_{code}_to": new_to.isoformat()})


class Converter:
    """Przelicza kwoty z waluty `src` na `dst` po kursie z danego dnia (przez PLN)."""

    def __init__(self, conn: sqlite3.Connection, src: str, dst: str):
        self.src, self.dst = src.upper(), dst.upper()
        self._tables = {c: self._load(conn, c) for c in {self.src, self.dst} if c != "PLN"}

    @staticmethod
    def _load(conn: sqlite3.Connection, code: str) -> tuple[list[str], list[float]]:
        rows = conn.execute("SELECT day, rate FROM fx_rates WHERE code = ? ORDER BY day", (code,)).fetchall()
        return [r["day"] for r in rows], [r["rate"] for r in rows]

    def _pln(self, code: str, day: str) -> float | None:
        if code == "PLN":
            return 1.0
        days, rates = self._tables[code]
        i = bisect_right(days, day) - 1
        if i < 0:
            return None
        if (date.fromisoformat(day) - date.fromisoformat(days[i])).days > 10:
            return None  # dziura w kursach — lepiej pominąć dzień niż przeliczyć złym kursem
        return rates[i]

    def rate(self, day: str) -> float | None:
        if self.src == self.dst:
            return 1.0
        a, b = self._pln(self.src, day), self._pln(self.dst, day)
        if a is None or b is None:
            return None
        return a / b
