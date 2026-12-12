"""Liczenie pozycji, zysku/straty i dziennej wartości portfela.

Metoda średniego kosztu: każde kupno dokłada do kosztu posiadanych sztuk,
a sprzedaż zdejmuje z kosztu tyle, ile wynosi średnia cena zakupu × sprzedane sztuki.
Różnica między ceną sprzedaży a tym kosztem to zysk zrealizowany.

Wycena: mediana ostatnich transakcji na Steamie, a gdy jej nie ma — najniższa oferta.
Przedmiot bez żadnej ceny liczony jest po koszcie zakupu (zysk 0), żeby wykres nie spadał
do zera tuż po dodaniu nowej pozycji.
"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass, field
from datetime import date, timedelta

from . import db


def valuation(median: int | None, lowest: int | None) -> int | None:
    return median if median is not None else lowest


@dataclass
class Holding:
    """Stan jednego przedmiotu po zastosowaniu transakcji."""

    qty: int = 0
    cost: int = 0  # koszt posiadanych sztuk, w groszach
    realized: int = 0  # zysk zrealizowany, w groszach
    bought: int = 0
    sold: int = 0
    spent: int = 0  # łącznie wydane na zakupy
    received: int = 0  # łącznie otrzymane ze sprzedaży

    def apply(self, kind: str, quantity: int, unit_price: int) -> None:
        if kind == "buy":
            self.qty += quantity
            self.cost += quantity * unit_price
            self.bought += quantity
            self.spent += quantity * unit_price
        else:
            sold = min(quantity, self.qty)  # sprzedaż ponad stan jest blokowana przy zapisie
            if sold <= 0:
                return
            removed = round(self.cost * sold / self.qty)
            self.realized += sold * unit_price - removed
            self.cost -= removed
            self.qty -= sold
            self.sold += sold
            self.received += sold * unit_price

    def value_at(self, price: int | None) -> int:
        return self.qty * price if price is not None else self.cost


def oversold(transactions: list[tuple[str, str, int, int]]) -> str | None:
    """Sprawdza listę (data, rodzaj, ilość, id) jednego przedmiotu.

    Zwraca datę, w której sprzedano więcej sztuk, niż było, albo None.
    W tym samym dniu kupna liczą się przed sprzedażami.
    """
    qty = 0
    for day, kind, quantity, _ in sorted(transactions, key=lambda t: (t[0], 0 if t[1] == "buy" else 1, t[3])):
        qty += quantity if kind == "buy" else -quantity
        if qty < 0:
            return day
    return None


@dataclass
class Position:
    item: db.Item
    holding: Holding
    estimated: bool = False  # któraś cena zakupu jest szacunkowa
    tx_count: int = 0

    @property
    def price(self) -> int | None:
        return valuation(self.item.median, self.item.lowest)

    @property
    def price_source(self) -> str | None:
        if self.item.median is not None:
            return "median"
        if self.item.lowest is not None:
            return "lowest"
        return None

    @property
    def qty(self) -> int:
        return self.holding.qty

    @property
    def cost(self) -> int:
        return self.holding.cost

    @property
    def avg_cost(self) -> int | None:
        return round(self.holding.cost / self.holding.qty) if self.holding.qty else None

    @property
    def value(self) -> int | None:
        if not self.holding.qty:
            return 0 if self.tx_count else None
        return self.holding.qty * self.price if self.price is not None else None

    @property
    def unrealized(self) -> int | None:
        if self.value is None or not self.holding.qty:
            return None
        return self.value - self.holding.cost

    @property
    def unrealized_pct(self) -> float | None:
        if self.unrealized is None or self.holding.cost <= 0:
            return None
        return self.unrealized / self.holding.cost

    @property
    def realized(self) -> int:
        return self.holding.realized

    @property
    def watch_only(self) -> bool:
        return self.tx_count == 0

    @property
    def closed(self) -> bool:
        return self.tx_count > 0 and self.holding.qty == 0

    @property
    def tracked(self) -> bool:
        """Czy worker ma pobierać cenę: posiadane albo tylko obserwowane (bez transakcji)."""
        return self.holding.qty > 0 or self.tx_count == 0

    @property
    def weight(self) -> float:
        """Priorytet przy pobieraniu: droższe pozycje odświeżane częściej (logarytmicznie)."""
        value = self.value if self.value else self.holding.cost
        return 1.0 + math.log1p(max(value or 0, 0) / 100)


def positions(conn: sqlite3.Connection) -> list[Position]:
    items = db.list_items(conn)
    by_id = {i.id: Position(item=i, holding=Holding()) for i in items}
    for tx in db.list_transactions(conn):  # posortowane po dacie
        pos = by_id.get(tx.item_id)
        if pos is None:
            continue
        pos.holding.apply(tx.kind, tx.quantity, tx.unit_price)
        pos.tx_count += 1
        pos.estimated = pos.estimated or bool(tx.estimated)
    return list(by_id.values())


def position(conn: sqlite3.Connection, item_id: int) -> Position | None:
    item = db.get_item(conn, item_id)
    if item is None:
        return None
    pos = Position(item=item, holding=Holding())
    for tx in db.list_transactions(conn, item_id):
        pos.holding.apply(tx.kind, tx.quantity, tx.unit_price)
        pos.tx_count += 1
        pos.estimated = pos.estimated or bool(tx.estimated)
    return pos


@dataclass
class Summary:
    value: int = 0  # bieżąca wartość posiadanych przedmiotów
    invested: int = 0  # koszt posiadanych przedmiotów
    realized: int = 0
    positions: int = 0  # pozycje z ilością > 0
    units: int = 0
    unpriced: int = 0  # posiadane bez żadnej ceny (liczone po koszcie)
    estimated: int = 0  # pozycje z szacunkową ceną zakupu
    watch_only: int = 0

    @property
    def unrealized(self) -> int:
        return self.value - self.invested

    @property
    def unrealized_pct(self) -> float | None:
        return self.unrealized / self.invested if self.invested > 0 else None

    @property
    def total_pl(self) -> int:
        return self.unrealized + self.realized


def summarize(items: list[Position]) -> Summary:
    s = Summary()
    for p in items:
        s.realized += p.realized
        if p.watch_only:
            s.watch_only += 1
        if p.qty <= 0:
            continue
        s.positions += 1
        s.units += p.qty
        s.invested += p.cost
        s.value += p.holding.value_at(p.price)
        if p.price is None:
            s.unpriced += 1
        if p.estimated:
            s.estimated += 1
    return s


# ---------- wykres dzienny ----------


@dataclass
class SeriesPoint:
    day: str
    value: int
    invested: int
    realized: int


@dataclass
class _ItemState:
    holding: Holding = field(default_factory=Holding)
    price: int | None = None

    def contribution(self) -> tuple[int, int]:
        return self.holding.value_at(self.price), self.holding.cost


def daily_series(conn: sqlite3.Connection, today: str | None = None) -> list[SeriesPoint]:
    """Wartość portfela i zainwestowana kwota na koniec każdego dnia.

    Zaczyna się od pierwszego dnia, w którym jest jakakolwiek cena. Cena przedmiotu
    przechodzi na kolejne dni, dopóki nie pojawi się nowa.
    """
    closes = db.daily_closes(conn)
    if not closes:
        return []
    today = today or db.today()
    start = closes[0]["day"]
    if start > today:
        return []

    txs = db.list_transactions(conn)
    states: dict[int, _ItemState] = {}
    totals = {"value": 0, "invested": 0, "realized": 0}

    def update(item_id: int, change) -> None:
        st = states.setdefault(item_id, _ItemState())
        old_value, old_cost = st.contribution()
        old_realized = st.holding.realized
        change(st)
        new_value, new_cost = st.contribution()
        totals["value"] += new_value - old_value
        totals["invested"] += new_cost - old_cost
        totals["realized"] += st.holding.realized - old_realized

    # transakcje sprzed pierwszej ceny tworzą stan początkowy
    ti = 0
    txs_sorted = sorted(txs, key=lambda t: (t.date, 0 if t.kind == "buy" else 1, t.id))
    while ti < len(txs_sorted) and txs_sorted[ti].date < start:
        t = txs_sorted[ti]
        update(t.item_id, lambda st, t=t: st.holding.apply(t.kind, t.quantity, t.unit_price))
        ti += 1

    ci = 0
    out: list[SeriesPoint] = []
    day = date.fromisoformat(start)
    last = date.fromisoformat(today)
    while day <= last:
        d = day.isoformat()
        while ti < len(txs_sorted) and txs_sorted[ti].date <= d:
            t = txs_sorted[ti]
            update(t.item_id, lambda st, t=t: st.holding.apply(t.kind, t.quantity, t.unit_price))
            ti += 1
        while ci < len(closes) and closes[ci]["day"] <= d:
            c = closes[ci]
            price = valuation(c["median"], c["lowest"])
            if price is not None:
                update(c["item_id"], lambda st, price=price: setattr(st, "price", price))
            ci += 1
        out.append(SeriesPoint(d, totals["value"], totals["invested"], totals["realized"]))
        day += timedelta(days=1)
    return out
