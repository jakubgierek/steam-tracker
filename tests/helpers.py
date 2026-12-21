"""Wspólne narzędzia testów: tymczasowa baza, sztuczny Steam i sztuczny zegar."""

from __future__ import annotations

import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from tracker import db
from tracker.steam import HistoryResult, PriceResult, RateLimited, SteamError


class TempDB:
    def __init__(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "data" / "tracker.db"

    def connect(self) -> sqlite3.Connection:
        conn = db.connect(self.path)
        db.ensure_currency(conn, "PLN")
        return conn

    def cleanup(self):
        self.dir.cleanup()


class FakeMarket:
    """Zwraca kolejne wyniki ze skryptu: PriceResult, wyjątek albo funkcję(nazwa) -> wynik."""

    def __init__(self, script=None, default=None):
        self.currency = "PLN"
        self.script = list(script or [])
        self.default = default if default is not None else PriceResult(True, lowest=1000, median=900, volume=5)
        self.calls: list[str] = []
        self.history_calls: list[str] = []
        self.history_script: list = []

    def price_history(self, name, appid=730):
        self.history_calls.append(name)
        r = self.history_script.pop(0) if self.history_script else HistoryResult(currency=None, ecurrency=None)
        if callable(r) and not isinstance(r, HistoryResult):
            r = r(name)
        if isinstance(r, Exception):
            raise r
        return r

    def price(self, name, appid=730):
        self.calls.append(name)
        r = self.script.pop(0) if self.script else self.default
        if callable(r) and not isinstance(r, PriceResult):
            r = r(name)
        if isinstance(r, Exception):
            raise r
        return r


class Clock:
    def __init__(self, start: datetime | None = None):
        self.now = (start or datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)).timestamp()

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


__all__ = ["TempDB", "FakeMarket", "Clock", "PriceResult", "RateLimited", "SteamError"]
