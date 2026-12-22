"""Import wielu zakupów naraz z pliku CSV (np. zapisanego z Excela).

Kolumny (średnik, przecinek albo tabulator; nagłówek opcjonalny):

    nazwa;ilość;cena;data;typ;środki;cena_steam
    AK-47 | Redline (Field-Tested);2;52,10;2026-11-03;;steam
    https://steamcommunity.com/market/listings/730/Revolution%20Case;50;4,20;03.11.2026;;gotówka
    Dreams & Nightmares Case;10;7,50;2026-12-01;sprzedaż
    Kilowatt Case;;;;;obserwowany

  * nazwa — dokładna nazwa z rynku Steam albo link do przedmiotu na rynku,
  * ilość i cena za sztukę — razem albo wcale (sama nazwa = tylko obserwowanie ceny),
  * data — RRRR-MM-DD albo DD.MM.RRRR; pusta = dzisiaj,
  * typ — kupno (domyślnie) albo sprzedaż,
  * środki — gotówka albo steam (kupno: czym zapłacone, sprzedaż: gdzie trafiły pieniądze;
    puste = domyślne środki z panelu) albo obserwowany (tylko obserwowanie ceny, bez ilości
    i ceny — to samo co sama nazwa). Stara kolumna „rynek” też działa: csfloat = gotówka,
    steam = środki Steam,
  * cena_steam — opcjonalnie: cena Steama w dniu zakupu, z którą porównany jest zakup;
    pusta = z historii Steama.

Import jest „wszystko albo nic”: przy jakimkolwiek błędzie nic nie jest zapisywane.
"""

from __future__ import annotations

import csv
import io
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime

from . import db, portfolio
from .steam import parse_market_url

HEADER_WORDS = {"nazwa", "name", "przedmiot", "market_hash_name", "item"}
SELL_WORDS = {"sprzedaż", "sprzedaz", "sell", "s", "sprzedano"}
BUY_WORDS = {"", "kupno", "zakup", "buy", "k", "kupiono"}
_AMOUNT = re.compile(r"^\s*\d[\d\s .,]*\s*(zł|zl|pln)?\s*$", re.IGNORECASE)


class InputError(ValueError):
    pass


@dataclass
class Row:
    line: int
    appid: int
    name: str
    kind: str | None  # None = tylko obserwowanie
    quantity: int | None
    unit_price: int | None
    day: str | None
    funds: str | None = None  # cash | steam; None = domyślne
    steam_ref: int | None = None


def parse_name(text: str, default_appid: int = 730) -> tuple[int, str]:
    text = (text or "").strip()
    if not text:
        raise InputError("brak nazwy")
    from_url = parse_market_url(text)
    if from_url:
        return from_url
    if text.lower().startswith(("http://", "https://")):
        raise InputError("to nie jest link do przedmiotu na rynku Steam (…/market/listings/…)")
    return default_appid, text


def parse_amount(text: str) -> int:
    """'52,10' / '52.10' / '1 234,56 zł' / '7' -> grosze."""
    from .money import parse_price

    text = (text or "").strip()
    if not _AMOUNT.match(text):
        raise InputError(f"niepoprawna cena: „{text}”")
    value = parse_price(text)
    if value is None:
        raise InputError(f"niepoprawna cena: „{text}”")
    return value


def parse_quantity(text: str) -> int:
    text = (text or "").strip().replace(" ", "")
    if not text.isdigit() or int(text) <= 0:
        raise InputError(f"niepoprawna ilość: „{text}” (liczba całkowita > 0)")
    return int(text)


def parse_day(text: str, today: str | None = None) -> str:
    text = (text or "").strip()
    today = today or db.today()
    if not text:
        return today
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d-%m-%Y", "%d/%m/%Y", "%Y.%m.%d"):
        try:
            day = datetime.strptime(text, fmt).date()
            break
        except ValueError:
            continue
    else:
        raise InputError(f"niepoprawna data: „{text}” (RRRR-MM-DD albo DD.MM.RRRR)")
    if day.isoformat() > today:
        raise InputError(f"data z przyszłości: {day.isoformat()}")
    if day < date(2010, 1, 1):
        raise InputError(f"za stara data: {day.isoformat()}")
    return day.isoformat()


def parse_kind(text: str) -> str:
    t = (text or "").strip().lower()
    if t in BUY_WORDS:
        return "buy"
    if t in SELL_WORDS:
        return "sell"
    raise InputError(f"nieznany typ: „{text}” (kupno albo sprzedaż)")


# „csfloat” i podobne zostają z dawnej kolumny „rynek” (zakupy z CSFloata były płacone gotówką)
CASH_WORDS = {"gotówka", "gotowka", "got", "g", "cash", "pln", "zł", "zl", "csfloat", "cs float", "float", "cf", "csf"}
STEAM_WORDS = {"steam", "środki steam", "srodki steam", "portfel", "portfel steam", "wallet", "scm", "s"}
WATCH_WORDS = {"obserwowany", "obserwuj", "obserwowane", "obserwacja", "watch", "watchlist", "o"}


def parse_funds(text: str) -> str | None:
    t = " ".join((text or "").strip().lower().split())
    if not t:
        return None
    if t in CASH_WORDS:
        return "cash"
    if t in STEAM_WORDS:
        return "steam"
    raise InputError(f"nieznane środki: „{text}” (gotówka albo steam)")


def _delimiter(text: str) -> str:
    first = next((line for line in text.splitlines() if line.strip()), "")
    if ";" in first:
        return ";"
    if "\t" in first:
        return "\t"
    return ","


def parse_csv(text: str, today: str | None = None, default_appid: int = 730) -> tuple[list[Row], list[str]]:
    """Zwraca (wiersze, błędy). Błędy mają postać 'wiersz N: opis'."""
    text = text.lstrip("﻿")  # BOM z Excela
    rows: list[Row] = []
    errors: list[str] = []
    reader = csv.reader(io.StringIO(text), delimiter=_delimiter(text))
    for n, cells in enumerate(reader, start=1):
        cells = [c.strip() for c in cells]
        if not any(cells) or cells[0].startswith("#"):
            continue
        if n == 1 and cells[0].lower() in HEADER_WORDS:
            continue
        cells += [""] * (7 - len(cells))
        name, qty, price, day, kind, funds, ref = cells[:7]
        try:
            appid, name = parse_name(name, default_appid)
            watch = funds.strip().lower() in WATCH_WORDS or kind.strip().lower() in WATCH_WORDS
            if watch:
                if qty or price:
                    raise InputError("obserwowany przedmiot nie ma ilości ani ceny (usuń je albo wpisz środki)")
                rows.append(Row(n, appid, name, None, None, None, None))
                continue
            if not qty and not price:
                if kind.strip():
                    raise InputError("sprzedaż wymaga ilości i ceny")
                rows.append(Row(n, appid, name, None, None, None, None))
                continue
            if not qty or not price:
                raise InputError("podaj i ilość, i cenę za sztukę (albo samą nazwę, żeby tylko obserwować)")
            row_kind = parse_kind(kind)
            steam_ref = None
            if ref and row_kind == "buy":
                try:
                    steam_ref = parse_amount(ref)
                except InputError:
                    raise InputError(f"niepoprawna cena Steama w dniu zakupu: „{ref}”")
            rows.append(Row(n, appid, name, row_kind, parse_quantity(qty), parse_amount(price),
                            parse_day(day, today), parse_funds(funds), steam_ref))
        except InputError as err:
            errors.append(f"wiersz {n}: {err}")
    return rows, errors


def resolve_rows(conn: sqlite3.Connection, rows: list[Row], allow_unknown: bool = False) -> list[str]:
    """Zamienia nazwy na dokładne nazwy z katalogu (np. 'clutch case' -> 'Clutch Case').

    Nazwy spoza katalogu są błędem z podpowiedzią, chyba że allow_unknown.
    """
    from . import catalog

    errors = []
    cache: dict[tuple[int, str], catalog.Resolved] = {}
    for r in rows:
        key = (r.appid, r.name)
        if key not in cache:
            cache[key] = catalog.resolve(conn, r.name, r.appid)
        res = cache[key]
        if res.name:
            r.name = res.name
        elif not allow_unknown:
            hint = f" — może: {', '.join(res.suggestions)}?" if res.suggestions else ""
            errors.append(f"wiersz {r.line}: nie ma „{r.name}” w katalogu przedmiotów Steam{hint}")
    return errors


def check_rows(conn: sqlite3.Connection, rows: list[Row]) -> list[str]:
    """Sprawdza, czy po imporcie żadna sprzedaż nie przekracza posiadanej ilości."""
    errors = []
    per_item: dict[tuple[int, str], list[tuple[str, str, int, int]]] = {}
    for r in rows:
        if r.kind is None:
            continue
        per_item.setdefault((r.appid, r.name), [])
    for key in per_item:
        existing = db.get_item_by_name(conn, key[1], key[0])
        if existing:
            per_item[key] = [(t.date, t.kind, t.quantity, t.id) for t in db.list_transactions(conn, existing.id)]
    for r in rows:
        if r.kind is not None:
            per_item[(r.appid, r.name)].append((r.day, r.kind, r.quantity, 10**9 + r.line))
    for (appid, name), txs in per_item.items():
        bad = portfolio.oversold(txs)
        if bad:
            errors.append(f"{name}: sprzedaż {bad} przekracza posiadaną ilość")
    return errors


def _fmt_amount(cents: int) -> str:
    return f"{cents // 100},{cents % 100:02d}"


def export_csv(conn: sqlite3.Connection) -> str:
    """Wszystkie transakcje (i obserwowane przedmioty) w tym samym formacie, który przyjmuje import.

    Każda transakcja ma wpisane środki (także domyślne), a obserwowane przedmioty — „obserwowany”,
    więc plik da się wczytać z powrotem (np. do nowej bazy) bez zmian i bez zależności od ustawień.
    """
    from urllib.parse import quote

    out = io.StringIO()
    writer = csv.writer(out, delimiter=";", lineterminator="\r\n")
    writer.writerow(["nazwa", "ilość", "cena", "data", "typ", "środki", "cena_steam"])
    items = {i.id: i for i in db.list_items(conn)}
    default_funds = db.default_funds(conn)

    def name_of(item) -> str:
        if item.appid == 730:
            return item.name
        return f"https://steamcommunity.com/market/listings/{item.appid}/{quote(item.name, safe='')}"

    with_tx = set()
    for t in db.list_transactions(conn):
        item = items.get(t.item_id)
        if item is None:
            continue
        with_tx.add(item.id)
        writer.writerow([name_of(item), t.quantity, _fmt_amount(t.unit_price), t.date,
                         "kupno" if t.kind == "buy" else "sprzedaż",
                         "gotówka" if (t.funds or default_funds) == "cash" else "steam",
                         _fmt_amount(t.steam_ref) if t.steam_ref else ""])
    for item in sorted(items.values(), key=lambda i: i.name.lower()):
        if item.id not in with_tx:
            writer.writerow([name_of(item), "", "", "", "", "obserwowany", ""])
    return "\ufeff" + out.getvalue()  # BOM, żeby Excel poprawnie pokazał polskie znaki i ™/★


@dataclass
class ImportResult:
    new_items: int
    transactions: int
    watch_only: int


def apply_rows(conn: sqlite3.Connection, rows: list[Row]) -> ImportResult:
    before = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    tx = watch = 0
    with conn:
        for r in rows:
            item_id = db.ensure_item(conn, r.name, r.appid, commit=False)
            if r.kind is None:
                watch += 1
                continue
            db.add_transaction(conn, item_id, r.kind, r.quantity, r.unit_price, r.day,
                               note="import CSV", commit=False, funds=r.funds, steam_ref=r.steam_ref)
            tx += 1
    after = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    return ImportResult(new_items=after - before, transactions=tx, watch_only=watch)
