"""Liczenie pozycji, zysku/straty i dziennej wartości portfela.

Metoda średniego kosztu: każde kupno dokłada do kosztu posiadanych sztuk,
a sprzedaż zdejmuje z kosztu tyle, ile wynosi średnia cena zakupu × sprzedane sztuki.
Różnica między ceną sprzedaży a tym kosztem to zysk zrealizowany.

Wycena (cena „gotówkowa”, czyli ile przedmiot jest wart za prawdziwe pieniądze):
  1. mediana sprzedaży na Skinporcie (moduł `skinport`), jeśli Skinport jest dostępny,
  2. inaczej cena Steama × mnożnik przedmiotu (oznaczone jako szacunek). Każdy zakup jest
     porównany z ceną Steama z dnia zakupu: mnożnik = cena zakupu / cena Steama wtedy (najwyżej 1).
     Mnożnik przedmiotu to średnia mnożników jego zakupów ważona liczbą sztuk. Zakup bez ceny
     Steama z tamtego dnia: za środki Steam mnożnik 1, za gotówkę mnożnik zastępczy (ręczny
     albo mediana pozostałych zakupów za gotówkę).

Środki: każda transakcja ma środki — gotówka albo portfel Steam (kupno: czym zapłacone,
sprzedaż: gdzie trafiły pieniądze). 1 zł z portfela liczy się jak 1 zł gotówki; środki
służą tylko do pokazania, ile zainwestowałeś gotówki, a ile środków ze Steama.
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


MANUAL_RATIO_KEY = "cash_ratio_manual"
RATIO_LOOKBACK_DAYS = 7  # cena Steama najwyżej tyle dni przed zakupem…
RATIO_LOOKAHEAD_DAYS = 3  # …a gdy jej nie ma — najwyżej tyle dni po zakupie
MIN_FALLBACK_LOTS = 5  # mniej zakupów z własnym mnożnikiem to za mało na mnożnik zastępczy


@dataclass
class Lot:
    """Jeden zakup i jego stosunek do ceny Steama z dnia zakupu."""

    tx_id: int
    item_id: int
    day: str
    quantity: int
    paid: int
    funds: str  # cash | steam (już z domyślnymi środkami)
    steam_then: int | None  # cena Steama z dnia zakupu (albo kilku dni przed)
    own: float | None  # cena zakupu / cena Steama wtedy (najwyżej 1)
    ratio: float | None = None  # mnożnik użyty w wycenie (z zastępczym, gdy brak własnego)
    steam_manual: bool = False  # cena Steama z dnia zakupu wpisana ręcznie
    funds_default: bool = False  # środki nie wpisane przy zakupie — wzięte z domyślnych


@dataclass
class RatioInfo:
    """Jak liczona jest wycena: porównanie zakupów z ceną Steama z dnia zakupu."""

    default_funds: str = "steam"
    fallback: float | None = None  # mnożnik zakupów za gotówkę bez ceny Steama z dnia zakupu
    fallback_kind: str | None = None  # manual | purchases
    manual: float | None = None
    median: float | None = None  # mediana własnych mnożników zakupów za gotówkę
    cash_n: int = 0  # zakupy za gotówkę z ceną Steama z dnia zakupu
    cash_total: int = 0
    steam_n: int = 0  # zakupy za środki Steam z ceną Steama z dnia zakupu
    steam_total: int = 0
    steam_median: float | None = None  # mediana mnożników zakupów za środki Steam

    @property
    def active(self) -> bool:
        return self.cash_total + self.steam_total > 0

    @property
    def total(self) -> int:
        return self.cash_total + self.steam_total

    @property
    def priced(self) -> int:
        return self.cash_n + self.steam_n


def lots(conn: sqlite3.Connection, item_id: int | None = None) -> tuple[list[Lot], RatioInfo]:
    """Zakupy z mnożnikami: cena zakupu / cena Steama z dnia zakupu (najwyżej 1).

    Zakup bez ceny Steama z tamtego dnia (np. historia jeszcze się nie pobrała): za środki
    Steam mnożnik 1 (kupione po cenie Steama), za gotówkę mnożnik zastępczy — ręczny albo
    mediana pozostałych zakupów za gotówkę.
    """
    info = RatioInfo(default_funds=db.default_funds(conn))
    manual = db.get_meta(conn, MANUAL_RATIO_KEY)
    try:
        info.manual = float(manual) if manual else None
    except ValueError:
        info.manual = None
    # cena Steama z dnia zakupu: średnia z najbliższego dnia z ceną — najpierw do tygodnia wstecz,
    # potem do 3 dni po zakupie
    rows = conn.execute(
        "SELECT t.id, t.item_id, t.date, t.quantity, t.unit_price, COALESCE(t.funds, ?) AS funds, "
        "t.funds IS NULL AS funds_default, t.steam_ref, "
        "COALESCE("
        " (SELECT AVG(COALESCE(p.median, p.lowest)) FROM prices p WHERE p.item_id = t.item_id AND p.day = "
        "   (SELECT MAX(q.day) FROM prices q WHERE q.item_id = t.item_id AND q.day <= t.date "
        "    AND q.day >= date(t.date, ?) AND COALESCE(q.median, q.lowest) IS NOT NULL)),"
        " (SELECT AVG(COALESCE(p.median, p.lowest)) FROM prices p WHERE p.item_id = t.item_id AND p.day = "
        "   (SELECT MIN(q.day) FROM prices q WHERE q.item_id = t.item_id AND q.day > t.date "
        "    AND q.day <= date(t.date, ?) AND COALESCE(q.median, q.lowest) IS NOT NULL))"
        ") AS steam "
        "FROM transactions t WHERE t.kind = 'buy' ORDER BY t.date, t.id",
        (info.default_funds, f"-{RATIO_LOOKBACK_DAYS} days", f"+{RATIO_LOOKAHEAD_DAYS} days"),
    ).fetchall()
    out = []
    for r in rows:
        manual = r["steam_ref"] is not None
        steam = r["steam_ref"] if manual else (round(r["steam"]) if r["steam"] is not None else None)
        own = None
        if r["unit_price"] > 0 and steam:
            own = _ratio(r["unit_price"], steam)
            if own is not None:
                own = min(own, 1.0)  # drożej niż na Steamie: wycena nie wyżej niż cena Steama
        out.append(Lot(r["id"], r["item_id"], r["date"], r["quantity"], r["unit_price"], r["funds"],
                       steam, own, steam_manual=manual, funds_default=bool(r["funds_default"])))
    cash = [lot for lot in out if lot.funds == "cash"]
    wallet = [lot for lot in out if lot.funds != "cash"]
    info.cash_total, info.steam_total = len(cash), len(wallet)
    owns = [lot.own for lot in cash if lot.own is not None]
    info.cash_n = len(owns)
    info.median = _median(owns) if owns else None
    wallet_owns = [lot.own for lot in wallet if lot.own is not None]
    info.steam_n = len(wallet_owns)
    info.steam_median = _median(wallet_owns) if wallet_owns else None
    if info.manual:
        info.fallback, info.fallback_kind = info.manual, "manual"
    elif info.median and info.cash_n >= MIN_FALLBACK_LOTS:
        # kilka zakupów to za mało (np. same najnowsze, zanim pobierze się historia) — wtedy bez zastępczego
        info.fallback, info.fallback_kind = info.median, "purchases"
    for lot in out:
        if lot.own is not None:
            lot.ratio = lot.own
        else:
            lot.ratio = info.fallback if lot.funds == "cash" else 1.0
    if item_id is not None:
        out = [lot for lot in out if lot.item_id == item_id]
    return out, info


class _RatioMix:
    """Mnożnik przedmiotu: średnia mnożników zakupów ważona liczbą sztuk."""

    __slots__ = ("q", "qr")

    def __init__(self):
        self.q = 0
        self.qr = 0.0

    def add(self, lot: Lot) -> None:
        if lot.ratio is not None:
            self.q += lot.quantity
            self.qr += lot.quantity * lot.ratio

    @property
    def value(self) -> float | None:
        if not self.q:
            return None
        r = self.qr / self.q
        return None if r > 0.999 else r  # same zakupy na Steamie: zwykła cena Steama


def item_ratios(lot_list: list[Lot]) -> dict[int, float | None]:
    mixes: dict[int, _RatioMix] = {}
    for lot in lot_list:
        mixes.setdefault(lot.item_id, _RatioMix()).add(lot)
    return {item_id: m.value for item_id, m in mixes.items()}


@dataclass
class Holding:
    """Stan jednego przedmiotu po zastosowaniu transakcji.

    Pola *_cash / *_steam dzielą kwoty wg środków (gotówka / portfel Steam). Koszt posiadanych
    sztuk jest wspólny (średni koszt), więc sprzedaż zdejmuje go z obu części proporcjonalnie.
    """

    qty: int = 0
    cost: int = 0  # koszt posiadanych sztuk, w groszach
    realized: int = 0  # zysk zrealizowany, w groszach
    bought: int = 0
    sold: int = 0
    spent: int = 0  # łącznie wydane na zakupy
    received: int = 0  # łącznie otrzymane ze sprzedaży
    cost_cash: int = 0
    cost_steam: int = 0
    spent_cash: int = 0
    spent_steam: int = 0
    received_cash: int = 0
    received_steam: int = 0
    realized_cash: int = 0
    realized_steam: int = 0

    def apply(self, kind: str, quantity: int, unit_price: int, funds: str | None = None) -> None:
        cash = funds == "cash"  # bez podanych środków: portfel Steam
        amount = quantity * unit_price
        if kind == "buy":
            self.qty += quantity
            self.cost += amount
            self.bought += quantity
            self.spent += amount
            if cash:
                self.cost_cash += amount
                self.spent_cash += amount
            else:
                self.cost_steam += amount
                self.spent_steam += amount
        else:
            sold = min(quantity, self.qty)  # sprzedaż ponad stan jest blokowana przy zapisie
            if sold <= 0:
                return
            removed = round(self.cost * sold / self.qty)
            rem_cash = min(max(round(self.cost_cash * sold / self.qty), 0), removed)
            rem_steam = removed - rem_cash
            if rem_steam > self.cost_steam:  # zaokrąglenia: żadna część nie spada poniżej zera
                rem_steam = self.cost_steam
                rem_cash = removed - rem_steam
            gain = sold * unit_price - removed
            self.realized += gain
            self.cost -= removed
            self.cost_cash -= rem_cash
            self.cost_steam -= rem_steam
            self.qty -= sold
            self.sold += sold
            self.received += sold * unit_price
            if cash:
                self.received_cash += sold * unit_price
                self.realized_cash += gain
            else:
                self.received_steam += sold * unit_price
                self.realized_steam += gain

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
    ratio: float | None = None  # mnożnik ceny Steama do szacunku wyceny gotówkowej
    ratio_kind: str | None = None  # lots | None
    funds: tuple = ()  # środki zakupów: ("cash",), ("steam",) albo oba
    pending: int = 0  # zakupy za gotówkę bez ceny Steama z dnia zakupu (czekają na historię)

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


def _attach_cash(conn: sqlite3.Connection, positions_: list[Position], lot_list: list[Lot] | None = None) -> None:
    cash = db.latest_cash(conn)
    if lot_list is None:
        lot_list, _ = lots(conn)
    ratios = item_ratios(lot_list)
    funds: dict[int, set] = {}
    pending: dict[int, int] = {}
    for lot in lot_list:
        funds.setdefault(lot.item_id, set()).add(lot.funds)
        if lot.funds == "cash" and lot.own is None:
            pending[lot.item_id] = pending.get(lot.item_id, 0) + 1
    for p in positions_:
        p.cash = cash.get(p.item.id)
        p.ratio = ratios.get(p.item.id)
        p.ratio_kind = "lots" if p.ratio else None
        p.funds = tuple(sorted(funds.get(p.item.id, ())))
        p.pending = pending.get(p.item.id, 0)


def positions(conn: sqlite3.Connection) -> list[Position]:
    items = db.list_items(conn)
    by_id = {i.id: Position(item=i, holding=Holding()) for i in items}
    default = db.default_funds(conn)
    for tx in db.list_transactions(conn):  # posortowane po dacie
        pos = by_id.get(tx.item_id)
        if pos is None:
            continue
        pos.holding.apply(tx.kind, tx.quantity, tx.unit_price, tx.funds or default)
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
    default = db.default_funds(conn)
    for tx in db.list_transactions(conn, item_id):
        pos.holding.apply(tx.kind, tx.quantity, tx.unit_price, tx.funds or default)
        pos.tx_count += 1
        pos.estimated = pos.estimated or bool(tx.estimated)
    _attach_cash(conn, [pos], lots(conn, item_id)[0])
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
    invested_cash: int = 0  # koszt posiadanych: część zapłacona gotówką
    invested_steam: int = 0  # …i środkami z portfela Steam
    spent_cash: int = 0  # łącznie wydane na zakupy (także sprzedanych sztuk)
    spent_steam: int = 0
    received_cash: int = 0  # łącznie otrzymane ze sprzedaży
    received_steam: int = 0
    realized_cash: int = 0
    realized_steam: int = 0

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
        h = p.holding
        s.realized += p.realized
        s.spent_cash += h.spent_cash
        s.spent_steam += h.spent_steam
        s.received_cash += h.received_cash
        s.received_steam += h.received_steam
        s.realized_cash += h.realized_cash
        s.realized_steam += h.realized_steam
        if p.watch_only:
            s.watch_only += 1
        if p.qty <= 0:
            continue
        s.positions += 1
        s.units += p.qty
        s.invested += p.cost
        s.invested_cash += h.cost_cash
        s.invested_steam += h.cost_steam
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
    invested_cash: int = 0  # część zainwestowanej kwoty zapłacona gotówką
    invested_steam: int = 0  # …i środkami z portfela Steam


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


def _timelines(conn: sqlite3.Connection, item_id: int | None = None) -> dict[int, _Timeline]:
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
    for tl in tls.values():
        if tl.cash:
            tl.ratio = _ratio(tl.cash[0][1], tl.steam_at(tl.cash[0][0]))
    return tls


class _ItemState:
    __slots__ = ("holding", "price", "steam", "cash", "mix")

    def __init__(self):
        self.holding = Holding()
        self.price: int | None = None  # wycena gotówkowa (albo jej szacunek)
        self.steam: int | None = None
        self.cash: int | None = None  # ostatnia cena Skinporta
        self.mix = _RatioMix()  # mnożnik z zakupów do tego dnia

    def effective(self, junction: float | None) -> int | None:
        if self.cash is not None:
            return self.cash
        if self.steam is None:
            return None
        r = junction or self.mix.value
        return round(self.steam * r) if r else self.steam


def daily_series(conn: sqlite3.Connection, today: str | None = None) -> list[SeriesPoint]:
    """Wartość portfela i zainwestowana kwota na koniec każdego dnia.

    Zaczyna się od pierwszego zakupu (albo pierwszej ceny, jeśli jest wcześniejsza).
    Cena przedmiotu przechodzi na kolejne dni, dopóki nie pojawi się nowa. Mnożnik
    przedmiotu (zakupy / cena Steama z dnia zakupu) obejmuje zakupy do danego dnia.
    """
    tls = _timelines(conn)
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
    lot_by_tx = {lot.tx_id: lot for lot in lots(conn)[0]}
    default_funds = db.default_funds(conn)
    junction = {item_id: tl.ratio for item_id, tl in tls.items()}

    # zdarzenia cenowe: (dzień, kolejność, przedmiot, rodzaj, cena) — w tym samym dniu Skinport po Steamie
    events = []
    for item_id, tl in tls.items():
        events += [(d, 0, item_id, "steam", price) for d, price in tl.steam]
        events += [(d, 1, item_id, "cash", price) for d, price in tl.cash]
    events.sort()

    states: dict[int, _ItemState] = {}
    value = invested = realized = steam_total = inv_cash = inv_steam = 0
    ti = ei = 0
    n_tx, n_ev = len(txs), len(events)
    out: list[SeriesPoint] = []
    day = date.fromisoformat(start)
    last = date.fromisoformat(today)
    while day <= last:
        d = day.isoformat()
        while ti < n_tx and txs[ti].date <= d:
            t = txs[ti]
            ti += 1
            st = states.get(t.item_id)
            if st is None:
                st = states[t.item_id] = _ItemState()
            h = st.holding
            old_v, old_s, old_c, old_r = h.value_at(st.price), h.value_at(st.steam), h.cost, h.realized
            old_cc, old_cs = h.cost_cash, h.cost_steam
            h.apply(t.kind, t.quantity, t.unit_price, t.funds or default_funds)
            if t.kind == "buy" and t.id in lot_by_tx:
                st.mix.add(lot_by_tx[t.id])
            st.price = st.effective(junction.get(t.item_id))
            value += h.value_at(st.price) - old_v
            steam_total += h.value_at(st.steam) - old_s
            invested += h.cost - old_c
            realized += h.realized - old_r
            inv_cash += h.cost_cash - old_cc
            inv_steam += h.cost_steam - old_cs
        while ei < n_ev and events[ei][0] <= d:
            _, _, item_id, kind, price = events[ei]
            ei += 1
            st = states.get(item_id)
            if st is None:
                st = states[item_id] = _ItemState()
            h = st.holding
            if not h.qty:  # bez posiadanych sztuk cena nie zmienia wartości — tylko zapamiętujemy
                if kind == "cash":
                    st.cash = price
                else:
                    st.steam = price
                st.price = st.effective(junction.get(item_id))
                continue
            old_v, old_s = h.value_at(st.price), h.value_at(st.steam)
            if kind == "cash":
                st.cash = price
            else:
                st.steam = price
            st.price = st.effective(junction.get(item_id))
            value += h.value_at(st.price) - old_v
            steam_total += h.value_at(st.steam) - old_s
        out.append(SeriesPoint(d, value, invested, realized, steam_total, inv_cash, inv_steam))
        day += timedelta(days=1)
    return out


def item_daily(conn: sqlite3.Connection, item_id: int,
               fallback_ratio: float | None = None) -> tuple[list[dict], dict]:
    """Dzienna historia jednego przedmiotu do wykresu: ceny Steama i wycena gotówkowa.

    Klucze: d (dzień), m (mediana Steam), l (najniższa oferta), n (sprzedaż), h (1 = z historii
    Steama), c (wycena gotówkowa), e (1 = szacunek ze Steama, bo nie było jeszcze ceny Skinporta).
    Drugi element: skąd są dane (od kiedy historia, Skinport, jaki stosunek do szacunku).
    """
    tls = _timelines(conn, item_id)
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
        "ratio_kind": "item" if tl.ratio else ("lots" if ratio else None),
        "has_cash": bool(tl.cash),
        "cash_from": tl.cash[0][0] if tl.cash else None,
        "history_from": hist[0] if hist else None,
        "history_to": hist[-1] if hist else None,
        "live_from": next((d for d in live if d not in set(hist)), None),
        "estimated": any(r["e"] for r in out),
    }
    return out, meta
