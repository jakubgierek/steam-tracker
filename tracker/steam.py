"""Pobieranie cen ze Steam Community Market.

Steam nie ma oficjalnego API do cen z rynku. Używamy endpointu `priceoverview`,
z którego korzysta sama strona rynku — zwraca dla jednego przedmiotu:
najniższą ofertę, medianę ostatnich transakcji i liczbę sprzedaży.

Steam limituje zapytania na adres IP i nie podaje oficjalnych limitów, dlatego:
  * pytamy powoli (domyślnie co ~4-5 s),
  * odpowiedź 429 traktujemy jako sygnał STOP — każde kolejne zapytanie
    w trakcie blokady może ją tylko przedłużyć.
"""

from __future__ import annotations

import random
import re
import time
from dataclasses import dataclass
from urllib.parse import unquote

import requests

from .money import parse_int, parse_price

PRICEOVERVIEW_URL = "https://steamcommunity.com/market/priceoverview/"

# kody walut Steama (ECurrencyCode)
CURRENCY_CODES = {"USD": 1, "GBP": 2, "EUR": 3, "CHF": 4, "PLN": 6}

USER_AGENT = "steam-tracker/0.2 (prywatny tracker cen; github.com/jakubgierek)"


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
