"""Liczenie pozycji, zysku/straty i dziennej wartości portfela.

Metoda średniego kosztu: każde kupno dokłada do kosztu posiadanych sztuk,
a sprzedaż zdejmuje z kosztu tyle, ile wynosi średnia cena zakupu × sprzedane sztuki.
Różnica między ceną sprzedaży a tym kosztem to zysk zrealizowany.

Wycena (cena „gotówkowa”, czyli ile przedmiot jest wart za prawdziwe pieniądze):
  1. mediana sprzedaży na Skinporcie (moduł `skinport`),
  2. bez ceny na Skinporcie: cena Steama × typowy stosunek Skinport/Steam w portfelu
     (oznaczone jako szacunek),
  3. bez żadnych cen ze Skinporta (np. wyłączony): cena Steama.
Cena Steama to mediana ostatnich transakcji, a gdy jej nie ma — najniższa oferta.
Na wykresie dni sprzed pierwszej ceny ze Skinporta liczymy z historii Steama przeskalowanej
stosunkiem Skinport/Steam z pierwszego dnia, w którym są obie ceny tego przedmiotu.

Przedmiot bez żadnej ceny liczony jest po koszcie zakupu (zysk 0), żeby wykres nie spadał
do zera tuż po dodaniu nowej pozycji.
"""

from __future__ import annotations

import math
import sqlite3
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import date, timedelta
from statistics import median as _median

from . import db


RATIO_MIN, RATIO_MAX = 0.2, 2.0  # stosunek Skinport/Steam spoza tego zakresu to raczej błąd danych


def valuation(median: int | None, lowest: int | None) -> int | None:
    """Cena Steama: mediana transakcji, a bez niej najniższa oferta."""
    return median if median is not None else lowest


def _ratio(cash: int | None, steam: int | None) -> float | None:
    if not cash or not steam:
        return None
    r = cash / steam
    return r if RATIO_MIN <= r <= RATIO_MAX else None


def typical_ratio(pairs) -> float | None:
    """Mediana stosunków Skinport/Steam z par (cena gotówkowa, cena Steama)."""
    ratios = [r for r in (_ratio(c, st) for c, st in pairs) if r is not None]
    return _median(ratios) if ratios else None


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
    cash: sqlite3.Row | None = None  # ostatnia cena ze Skinporta (price, day, volume, win)
    ratio: float | None = None  # typowy stosunek Skinport/Steam w portfelu (do szacunku)

    @property
    def steam_price(self) -> int | None:
        return valuation(self.item.median, self.item.lowest)

    @property
    def steam_source(self) -> str | None:
        if self.item.median is not None:
            return "median"
        if self.item.lowest is not None:
            return "lowest"
        return None

    @property
    def price(self) -> int | None:
        if self.cash is not None:
            return self.cash["price"]
        steam = self.steam_price
        if steam is not None and self.ratio:
            return round(steam * self.ratio)
        return steam

    @property
    def price_source(self) -> str | None:
        """skinport | estimate (Steam × stosunek) | median | lowest (sama cena Steama) | None"""
        if self.cash is not None:
            return "skinport"
        if self.steam_price is not None and self.ratio:
            return "estimate"
        return self.steam_source

    @property
    def steam_value(self) -> int | None:
        if not self.holding.qty:
            return 0 if self.tx_count else None
        return self.holding.qty * self.steam_price if self.steam_price is not None else None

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


def _attach_cash(conn: sqlite3.Connection, positions_: list[Position], all_items: list[db.Item] | None = None) -> None:
    cash = db.latest_cash(conn)
    items = all_items if all_items is not None else [p.item for p in positions_]
    ratio = typical_ratio((cash[i.id]["price"], valuation(i.median, i.lowest)) for i in items if i.id in cash)
    for p in positions_:
        p.cash = cash.get(p.item.id)
        p.ratio = ratio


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
    out = list(by_id.values())
    _attach_cash(conn, out)
    return out


def position(conn: sqlite3.Connection, item_id: int) -> Position | None:
    item = db.get_item(conn, item_id)
    if item is None:
        return None
    pos = Position(item=item, holding=Holding())
    for tx in db.list_transactions(conn, item_id):
        pos.holding.apply(tx.kind, tx.quantity, tx.unit_price)
        pos.tx_count += 1
        pos.estimated = pos.estimated or bool(tx.estimated)
    _attach_cash(conn, [pos], db.list_items(conn))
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
    steam_value: int = 0  # ta sama wartość po cenach Steama (środki portfela Steam)
    cash_priced: int = 0  # pozycje z ceną ze Skinporta
    cash_estimated: int = 0  # pozycje wycenione szacunkiem (Steam × stosunek)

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
        s.steam_value += p.holding.value_at(p.steam_price)
        if p.price is None:
            s.unpriced += 1
        if p.price_source == "skinport":
            s.cash_priced += 1
        elif p.price_source == "estimate":
            s.cash_estimated += 1
        if p.estimated:
            s.estimated += 1
    return s


# ---------- wykres dzienny ----------


@dataclass
class SeriesPoint:
    day: str
    value: int  # wycena gotówkowa (jak w podsumowaniu)
    invested: int
    realized: int
    steam: int = 0  # wycena po cenach Steama


@dataclass
class _Timeline:
    steam: list[tuple[str, int]] = field(default_factory=list)  # (dzień, cena Steama)
    cash: list[tuple[str, int]] = field(default_factory=list)  # (dzień, cena Skinport)
    ratio: float | None = None  # stosunek Skinport/Steam z pierwszego dnia z obiema cenami

    def steam_at(self, day: str) -> int | None:
        """Cena Steama w danym dniu (ostatnia wcześniejsza, a bez niej pierwsza późniejsza)."""
        if not self.steam:
            return None
        i = bisect_right([d for d, _ in self.steam], day) - 1
        return self.steam[i][1] if i >= 0 else self.steam[0][1]


def _timelines(conn: sqlite3.Connection, item_id: int | None = None) -> tuple[dict[int, _Timeline], float | None]:
    tls: dict[int, _Timeline] = {}
    for iid, day, lowest, median, _volume, _source in db.daily_closes(conn, item_id):  # krotki: szybciej niż Row
        price = median if median is not None else lowest
        if price is not None:
            tl = tls.get(iid)
            if tl is None:
                tl = tls[iid] = _Timeline()
            tl.steam.append((day, price))
    for r in db.cash_rows(conn, item_id):
        tls.setdefault(r["item_id"], _Timeline()).cash.append((r["day"], r["price"]))
    pairs = []
    for tl in tls.values():
        if tl.cash:
            tl.ratio = _ratio(tl.cash[0][1], tl.steam_at(tl.cash[0][0]))
            pairs.append((tl.cash[-1][1], tl.steam_at(tl.cash[-1][0])))
    return tls, typical_ratio(pairs)


@dataclass
class _ItemState:
    holding: Holding = field(default_factory=Holding)
    price: int | None = None  # wycena gotówkowa (albo jej szacunek)
    steam: int | None = None
    cash_active: bool = False

    def contribution(self) -> tuple[int, int, int]:
        return self.holding.value_at(self.price), self.holding.cost, self.holding.value_at(self.steam)


def daily_series(conn: sqlite3.Connection, today: str | None = None) -> list[SeriesPoint]:
    """Wartość portfela i zainwestowana kwota na koniec każdego dnia.

    Zaczyna się od pierwszego zakupu (albo pierwszej ceny, jeśli jest wcześniejsza).
    Cena przedmiotu przechodzi na kolejne dni, dopóki nie pojawi się nowa.
    """
    tls, global_ratio = _timelines(conn)
    if not tls:
        return []
    today = today or db.today()
    txs = sorted(db.list_transactions(conn), key=lambda t: (t.date, 0 if t.kind == "buy" else 1, t.id))
    firsts = [tl.steam[0][0] for tl in tls.values() if tl.steam] + [tl.cash[0][0] for tl in tls.values() if tl.cash]
    if txs:
        firsts.append(txs[0].date)
    start = min(firsts)
    if start > today:
        return []

    # zdarzenia cenowe: (dzień, kolejność, przedmiot, rodzaj, cena) — w tym samym dniu Skinport po Steamie
    events = []
    for item_id, tl in tls.items():
        events += [(d, 0, item_id, "steam", price) for d, price in tl.steam]
        events += [(d, 1, item_id, "cash", price) for d, price in tl.cash]
    events.sort()

    states: dict[int, _ItemState] = {}

    ratios = {item_id: (tl.ratio or global_ratio) for item_id, tl in tls.items()}
    value = invested = realized = steam_total = 0

    ti = ei = 0
    n_tx, n_ev = len(txs), len(events)
    out: list[SeriesPoint] = []
    day = date.fromisoformat(start)
    last = date.fromisoformat(today)
    while day <= last:
        d = day.isoformat()
        while ti < n_tx and txs[ti].date <= d:
            t = txs[ti]
            st = states.get(t.item_id)
            if st is None:
                st = states[t.item_id] = _ItemState()
            old_v, old_c, old_s = st.contribution()
            old_r = st.holding.realized
            st.holding.apply(t.kind, t.quantity, t.unit_price)
            new_v, new_c, new_s = st.contribution()
            value += new_v - old_v
            invested += new_c - old_c
            steam_total += new_s - old_s
            realized += st.holding.realized - old_r
            ti += 1
        while ei < n_ev and events[ei][0] <= d:
            _, _, item_id, kind, price = events[ei]
            ei += 1
            st = states.get(item_id)
            if st is None:
                st = states[item_id] = _ItemState()
            h = st.holding
            if kind == "cash":
                new_price = price
                st.cash_active = True
            else:
                if h.qty:
                    steam_total += h.qty * price - (h.qty * st.steam if st.steam is not None else h.cost)
                st.steam = price
                if st.cash_active:
                    continue
                ratio = ratios[item_id]
                new_price = round(price * ratio) if ratio else price
            if h.qty:
                value += h.qty * new_price - (h.qty * st.price if st.price is not None else h.cost)
            st.price = new_price
        out.append(SeriesPoint(d, value, invested, realized, steam_total))
        day += timedelta(days=1)
    return out


def item_daily(conn: sqlite3.Connection, item_id: int,
               fallback_ratio: float | None = None) -> tuple[list[dict], dict]:
    """Dzienna historia jednego przedmiotu do wykresu: ceny Steama i wycena gotówkowa.

    Klucze: d (dzień), m (mediana Steam), l (najniższa oferta), n (sprzedaż), h (1 = z historii
    Steama), c (wycena gotówkowa), e (1 = szacunek ze Steama, bo nie było jeszcze ceny Skinporta).
    Drugi element: skąd są dane (od kiedy historia, Skinport, jaki stosunek do szacunku).
    """
    tls, _ = _timelines(conn, item_id)
    tl = tls.get(item_id, _Timeline())
    ratio = tl.ratio or fallback_ratio
    closes = {c["day"]: c for c in db.daily_closes(conn, item_id)}
    cash = dict(tl.cash)
    out = []
    current_cash = None
    for d in sorted(set(closes) | set(cash)):
        c = closes.get(d)
        steam = valuation(c["median"], c["lowest"]) if c is not None else None
        row = {"d": d, "m": c["median"] if c else None, "l": c["lowest"] if c else None,
               "n": c["volume"] if c else None, "h": 1 if c is not None and c["source"] == "history" else 0}
        if d in cash:
            current_cash = cash[d]
        if current_cash is not None:
            row["c"], row["e"] = current_cash, 0
        elif steam is not None and ratio:
            row["c"], row["e"] = round(steam * ratio), 1
        else:
            row["c"], row["e"] = None, 0
        out.append(row)
    hist = [r["d"] for r in out if r["h"]]
    live = [r["d"] for r in out if r["m"] is not None or r["l"] is not None]
    meta = {
        "ratio": ratio,
        "ratio_kind": "item" if tl.ratio else ("portfolio" if ratio else None),
        "cash_from": tl.cash[0][0] if tl.cash else None,
        "history_from": hist[0] if hist else None,
        "history_to": hist[-1] if hist else None,
        "live_from": next((d for d in live if d not in set(hist)), None),
        "estimated": any(r["e"] for r in out),
    }
    return out, meta
