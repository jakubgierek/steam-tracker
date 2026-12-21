"""Pobieranie cen ze Steam Community Market.

Steam nie ma oficjalnego API do cen z rynku. Używamy endpointu `priceoverview`,
z którego korzysta sama strona rynku — zwraca dla jednego przedmiotu:
najniższą ofertę, medianę ostatnich transakcji i liczbę sprzedaży.

Historia cen (dzienne mediany sprzedaży od pojawienia się przedmiotu na rynku) pochodzi
z `market/actions?q=QueryPriceHistory` — metody nowego rynku Steama (od listopada 2026),
która działa bez logowania. Steam podaje ją w walucie zależnej od kraju adresu IP
(np. USD), bez możliwości wyboru, więc przeliczamy ją kursem NBP (moduł `fx`).

Steam limituje zapytania na adres IP i nie podaje oficjalnych limitów, dlatego:
  * pytamy powoli (domyślnie co ~4-5 s),
  * odpowiedź 429 traktujemy jako sygnał STOP — każde kolejne zapytanie
    w trakcie blokady może ją tylko przedłużyć.
"""

from __future__ import annotations

import json
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import quote, unquote

import requests

from .money import parse_int, parse_price

PRICEOVERVIEW_URL = "https://steamcommunity.com/market/priceoverview/"
ACTIONS_URL = "https://steamcommunity.com/market/actions"
LISTING_URL = "https://steamcommunity.com/market/listings/{appid}/{name}"

# kody walut Steama (ECurrencyCode)
CURRENCY_CODES = {"USD": 1, "GBP": 2, "EUR": 3, "CHF": 4, "PLN": 6}
# waluty, w których Steam może podać historię (i które NBP ma w tabeli A)
STEAM_CURRENCIES = {1: "USD", 2: "GBP", 3: "EUR", 4: "CHF", 6: "PLN", 7: "BRL", 9: "NOK", 20: "CAD", 21: "AUD"}

USER_AGENT = "steam-tracker/0.7 (prywatny tracker cen; github.com/jakubgierek)"


_LISTING_URL = re.compile(r"steamcommunity\.com/market/listings/(\d+)/([^?#]+)", re.IGNORECASE)


def parse_market_url(text: str) -> tuple[int, str] | None:
    """Link do przedmiotu na rynku -> (appid, market_hash_name).

    'https://steamcommunity.com/market/listings/730/AK-47%20%7C%20Redline%20%28Field-Tested%29'
    -> (730, 'AK-47 | Redline (Field-Tested)'). Dla zwykłej nazwy zwraca None.
    """
    match = _LISTING_URL.search(text.strip())
    if not match:
        return None
    return int(match.group(1)), unquote(match.group(2).rstrip("/"))


class RateLimited(Exception):
    """Steam odpowiedział 429 — trzeba przerwać i spróbować za jakiś czas."""


class SteamError(Exception):
    """Błąd połączenia albo nieoczekiwana odpowiedź Steama."""


@dataclass(frozen=True)
class PriceResult:
    found: bool  # False = Steam nie zna przedmiotu o takiej nazwie
    lowest: int | None = None  # najniższa oferta sprzedaży, w groszach
    median: int | None = None  # mediana ostatnich transakcji, w groszach
    volume: int | None = None  # liczba sprzedaży (wg społeczności: ostatnie 24 h)


@dataclass(frozen=True)
class HistoryPoint:
    time: datetime  # początek godziny albo dnia (UTC)
    price: float    # mediana sprzedaży w walucie historii (np. 0.41 USD)
    volume: int | None


@dataclass
class HistoryResult:
    currency: str | None  # np. "USD"; None = Steam nie podał waluty
    ecurrency: int | None
    points: list[HistoryPoint] = field(default_factory=list)
    raw: str = ""  # początek odpowiedzi (do diagnostyki)


_LEGACY_DATE = re.compile(r"^([A-Z][a-z]{2} \d{2} \d{4} \d{2}): \+0$")


def _point(entry) -> HistoryPoint | None:
    """Jeden punkt historii: nowy format {time, price_median, purchases}
    albo stary ["Nov 27 2013 01: +0", 12.767, "1"]."""
    if isinstance(entry, dict):
        ts = entry.get("time", entry.get("timestamp"))
        price = entry.get("price_median", entry.get("median_price", entry.get("price")))
        volume = entry.get("purchases", entry.get("volume", entry.get("count")))
        try:
            ts = float(ts)
            price = float(price)
        except (TypeError, ValueError):
            return None
        if ts > 1e11:  # milisekundy
            ts /= 1000
        when = datetime.fromtimestamp(int(ts), tz=timezone.utc)
    elif isinstance(entry, (list, tuple)) and len(entry) >= 2 and isinstance(entry[0], str):
        match = _LEGACY_DATE.match(entry[0].strip())
        if not match:
            return None
        try:
            when = datetime.strptime(match.group(1), "%b %d %Y %H").replace(tzinfo=timezone.utc)
            price = float(entry[1])
        except (TypeError, ValueError):
            return None
        volume = entry[2] if len(entry) > 2 else None
    else:
        return None
    try:
        volume = int(str(volume).replace(",", "")) if volume is not None else None
    except ValueError:
        volume = None
    if price < 0:
        return None
    return HistoryPoint(when, price, volume)


def _find_points(obj, depth: int = 0):
    """Szuka w odpowiedzi listy punktów historii i kodu waluty (format nie jest udokumentowany)."""
    if depth > 8:
        return None, None
    if isinstance(obj, list):
        if obj and sum(1 for e in obj[:5] if _point(e) is not None) >= min(len(obj), 3):
            return obj, None
        for e in obj:
            pts, cur = _find_points(e, depth + 1)
            if pts is not None:
                return pts, cur
        return None, None
    if isinstance(obj, dict):
        cur = obj.get("ecurrency", obj.get("currency"))
        for key in ("prices", "points", "history", "price_history"):
            if isinstance(obj.get(key), list):
                return obj[key], cur
        for value in obj.values():
            pts, inner = _find_points(value, depth + 1)
            if pts is not None:
                return pts, inner if inner is not None else cur
    return None, None


def parse_history(data) -> HistoryResult:
    points, cur = _find_points(data)
    ecurrency = None
    currency = None
    if isinstance(cur, int) or (isinstance(cur, str) and cur.isdigit()):
        ecurrency = int(cur)
        currency = STEAM_CURRENCIES.get(ecurrency)
    elif isinstance(cur, str) and len(cur) == 3:
        currency = cur.upper()
    out = [p for p in (_point(e) for e in (points or [])) if p is not None]
    out.sort(key=lambda p: p.time)
    return HistoryResult(currency=currency, ecurrency=ecurrency, points=out)


class SteamMarket:
    def __init__(
        self,
        currency: str = "PLN",
        delay: float = 4.0,
        jitter: float = 1.5,
        timeout: float = 15.0,
        retries: int = 2,
        session: requests.Session | None = None,
        sleep=time.sleep,
    ):
        if currency not in CURRENCY_CODES:
            raise ValueError(f"Nieobsługiwana waluta: {currency} (dostępne: {', '.join(CURRENCY_CODES)})")
        self.currency = currency
        self.delay = delay
        self.jitter = jitter
        self.timeout = timeout
        self.retries = retries
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
        self._sleep = sleep
        self._last_request: float | None = None

    def _wait_turn(self) -> None:
        """Pilnuje odstępu między zapytaniami (z losowym rozrzutem)."""
        if self._last_request is not None:
            elapsed = time.monotonic() - self._last_request
            wait = self.delay + random.uniform(0, self.jitter) - elapsed
            if wait > 0:
                self._sleep(wait)
        self._last_request = time.monotonic()

    def price(self, market_hash_name: str, appid: int = 730) -> PriceResult:
        params = {
            "appid": appid,
            "currency": CURRENCY_CODES[self.currency],
            "market_hash_name": market_hash_name,
        }

        for attempt in range(self.retries + 1):
            last_try = attempt == self.retries
            self._wait_turn()

            try:
                res = self.session.get(PRICEOVERVIEW_URL, params=params, timeout=self.timeout)
            except requests.RequestException as err:
                if last_try:
                    raise SteamError(f"brak połączenia ze Steamem ({err.__class__.__name__})") from err
                self._sleep(5 * (attempt + 1))
                continue

            if res.status_code == 429:
                raise RateLimited("Steam: za dużo zapytań (HTTP 429)")

            try:
                data = res.json()
            except ValueError:
                data = None

            # zła nazwa: Steam zwraca {"success": false}, często z kodem 500
            if isinstance(data, dict) and data.get("success") is False:
                return PriceResult(found=False)

            if res.status_code >= 500 or not isinstance(data, dict):
                if last_try:
                    raise SteamError(f"nieoczekiwana odpowiedź Steama (HTTP {res.status_code})")
                self._sleep(5 * (attempt + 1))
                continue

            if res.status_code != 200:
                raise SteamError(f"nieoczekiwana odpowiedź Steama (HTTP {res.status_code})")

            # przedmiot istnieje; brak ofert albo transakcji = brak danego pola
            return PriceResult(
                found=True,
                lowest=parse_price(data.get("lowest_price")),
                median=parse_price(data.get("median_price")),
                volume=parse_int(data.get("volume")),
            )

        raise SteamError("nie udało się pobrać ceny")  # pętla zawsze kończy się wcześniej

    def price_history(self, market_hash_name: str, appid: int = 730) -> HistoryResult:
        """Cała historia sprzedaży przedmiotu: dziennie, a z ostatnich ~30 dni co godzinę.

        Pusta lista punktów = Steam nie zna przedmiotu albo nikt go jeszcze nie sprzedał.
        """
        qp = json.dumps([appid, market_hash_name], ensure_ascii=False, separators=(",", ":"))
        headers = {
            "x-valve-request-type": "queryAction",
            "Referer": LISTING_URL.format(appid=appid, name=quote(market_hash_name, safe="")),
        }
        self._wait_turn()
        try:
            res = self.session.get(ACTIONS_URL, params={"q": "QueryPriceHistory", "qp": qp},
                                   headers=headers, timeout=self.timeout * 2)
        except requests.RequestException as err:
            raise SteamError(f"brak połączenia ze Steamem ({err.__class__.__name__})") from err
        if res.status_code == 429:
            raise RateLimited("Steam: za dużo zapytań (HTTP 429)")
        raw = (res.text or "")[:600]
        try:
            data = res.json()
        except ValueError:
            data = None
        if res.status_code != 200 or data is None:
            raise SteamError(f"historia cen: nieoczekiwana odpowiedź Steama (HTTP {res.status_code})")
        if isinstance(data, dict) and data.get("success") in (False, 0) and not _find_points(data)[0]:
            result = HistoryResult(currency=None, ecurrency=None)
        else:
            result = parse_history(data)
        result.raw = raw
        return result
