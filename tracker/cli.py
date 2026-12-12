"""Tracker cen Steam — obsługa z terminala.

    python -m tracker add "AK-47 | Redline (Field-Tested)" 2
    python -m tracker update
    python -m tracker show
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime
from pathlib import Path

from . import db
from .money import format_money
from .steam import RateLimited, SteamError, SteamMarket

DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "tracker.db"
DEFAULT_CURRENCY = os.environ.get("STEAM_TRACKER_CURRENCY", "PLN").upper()

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_RATE_LIMITED = 2

NAME_HINT = (
    "  Nazwa musi być dokładnie taka jak na rynku Steam po angielsku, razem ze stanem w nawiasie,\n"
    '  np. "AK-47 | Redline (Field-Tested)", "StatTrak™ M4A1-S | Hyper Beast (Minimal Wear)".'
)


# ---------- wyświetlanie ----------


def _short(text: str, width: int) -> str:
    return text if len(text) <= width else text[: width - 1] + "…"


def _local_time(iso: str | None) -> str:
    if not iso:
        return "—"
    return datetime.fromisoformat(iso).astimezone().strftime("%d.%m %H:%M")


def _value(item: db.Item, use_median: bool = False) -> int | None:
    unit = item.median if use_median else (item.lowest if item.lowest is not None else item.median)
    return None if unit is None else unit * item.quantity


def print_table(items: list[db.Item], currency: str) -> None:
    if not items:
        print('Lista jest pusta. Dodaj przedmiot: python -m tracker add "AK-47 | Redline (Field-Tested)" 1')
        return

    name_w = min(48, max(len("Przedmiot"), *(len(i.name) for i in items)))
    header = (
        f"{'Przedmiot':<{name_w}}  {'Ilość':>5}  {'Najniższa':>12}  {'Mediana':>12}  "
        f"{'Wartość':>14}  {'Sprzedaż':>8}  {'Pobrano':>11}"
    )
    print(header)
    print("─" * len(header))

    total = 0
    total_median = 0
    missing = 0
    for item in items:
        value = _value(item)
        value_median = _value(item, use_median=True)
        total += value or 0
        total_median += value_median or 0
        missing += value is None
        print(
            f"{_short(item.name, name_w):<{name_w}}  {item.quantity:>5}  "
            f"{format_money(item.lowest, item.currency or currency):>12}  "
            f"{format_money(item.median, item.currency or currency):>12}  "
            f"{format_money(value, item.currency or currency):>14}  "
            f"{(item.volume if item.volume is not None else '—'):>8}  "
            f"{_local_time(item.fetched_at):>11}"
        )

    print("─" * len(header))
    print(f"{'RAZEM (wg najniższej oferty)':<{name_w + 37}}  {format_money(total, currency):>14}")
    print(f"{'RAZEM (wg mediany transakcji)':<{name_w + 37}}  {format_money(total_median, currency):>14}")
    if missing:
        print(f"\nUwaga: {missing} przedm. bez ceny — uruchom: python -m tracker update")


# ---------- komendy ----------


def cmd_add(args, conn, market_factory) -> int:
    name = args.name.strip()
    if args.quantity < 1:
        print("Ilość musi być większa od zera.")
        return EXIT_ERROR

    result = None
    if not args.no_check:
        print(f"Sprawdzam na Steam: {name} ...")
        try:
            result = market_factory().price(name, args.appid)
        except RateLimited:
            print("Steam chwilowo blokuje zapytania (429) — dodaję bez sprawdzania nazwy.")
        except SteamError as err:
            print(f"Nie udało się sprawdzić ({err}) — dodaję bez sprawdzania nazwy.")
        else:
            if not result.found:
                print(f"Steam nie zna przedmiotu: {name}\n{NAME_HINT}")
                print("  Jeśli na pewno jest dobra, dodaj z --no-check.")
                return EXIT_ERROR

    item_id, quantity = db.add_item(conn, name, args.quantity, args.appid)
    if result is not None and result.found:
        db.save_price(conn, item_id, args.currency, result.lowest, result.median, result.volume)
        print(f"Dodano: {name} — masz {quantity} szt., najniższa oferta {format_money(result.lowest, args.currency)}")
    else:
        print(f"Dodano: {name} — masz {quantity} szt.")
    return EXIT_OK


def _find(conn, query: str):
    try:
        return db.find_item(conn, query)
    except db.ItemNotFound:
        print(f"Nie ma na liście: {query}")
    except db.AmbiguousItem as err:
        print(f"Pasuje kilka przedmiotów — podaj dokładniejszą nazwę:")
        for match in err.matches:
            print(f"  - {match.name}")
    return None


def cmd_set(args, conn, market_factory) -> int:
    item = _find(conn, args.name)
    if item is None:
        return EXIT_ERROR
    if args.quantity <= 0:
        db.remove_item(conn, item.id)
        print(f"Usunięto: {item.name}")
    else:
        db.set_quantity(conn, item.id, args.quantity)
        print(f"{item.name}: ilość ustawiona na {args.quantity}")
    return EXIT_OK


def cmd_remove(args, conn, market_factory) -> int:
    item = _find(conn, args.name)
    if item is None:
        return EXIT_ERROR
    db.remove_item(conn, item.id)
    print(f"Usunięto: {item.name} (razem z historią cen)")
    return EXIT_OK


def cmd_update(args, conn, market_factory) -> int:
    items = db.list_items(conn) if args.force else db.items_due(conn, args.max_age, args.currency)
    if not items:
        print(f"Wszystkie ceny są świeże (młodsze niż {args.max_age} min). Wymuś odświeżenie: --force")
        print_table(db.list_items(conn), args.currency)
        return EXIT_OK

    market = market_factory()
    eta = round(len(items) * (market.delay + market.jitter / 2))
    print(f"Pobieram ceny {len(items)} przedm. (ok. {eta} s)...\n")

    exit_code = EXIT_OK
    for n, item in enumerate(items, 1):
        prefix = f"[{n}/{len(items)}] {_short(item.name, 50)}"
        try:
            result = market.price(item.name, item.appid)
        except RateLimited:
            print(f"{prefix}: Steam blokuje zapytania (429).")
            print("Przerywam, żeby nie przedłużać blokady. Reszta pobierze się przy następnym uruchomieniu — najlepiej za kilka godzin.")
            exit_code = EXIT_RATE_LIMITED
            break
        except SteamError as err:
            print(f"{prefix}: błąd — {err}")
            exit_code = EXIT_ERROR
            continue

        if not result.found:
            print(f"{prefix}: Steam nie zna tej nazwy (popraw ją: python -m tracker remove ... i add ...)")
            exit_code = EXIT_ERROR
            continue

        db.save_price(conn, item.id, args.currency, result.lowest, result.median, result.volume)
        print(f"{prefix}: {format_money(result.lowest, args.currency)}")

    print()
    print_table(db.list_items(conn), args.currency)
    return exit_code


def cmd_show(args, conn, market_factory) -> int:
    print_table(db.list_items(conn), args.currency)
    return EXIT_OK


def cmd_history(args, conn, market_factory) -> int:
    item = _find(conn, args.name)
    if item is None:
        return EXIT_ERROR
    rows = db.price_history(conn, item.id, args.limit)
    if not rows:
        print(f"{item.name}: brak pobranych cen.")
        return EXIT_OK
    print(f"{item.name} — ostatnie {len(rows)} pomiarów\n")
    print(f"{'Pobrano':<12}  {'Najniższa':>12}  {'Mediana':>12}  {'Sprzedaż':>8}")
    for r in rows:
        print(
            f"{_local_time(r['fetched_at']):<12}  {format_money(r['lowest'], r['currency']):>12}  "
            f"{format_money(r['median'], r['currency']):>12}  {(r['volume'] if r['volume'] is not None else '—'):>8}"
        )
    return EXIT_OK


# ---------- parser ----------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m tracker", description="Tracker cen przedmiotów ze Steam Community Market.")
    parser.add_argument("--db", default=os.environ.get("STEAM_TRACKER_DB", str(DEFAULT_DB)), help="plik bazy SQLite")
    parser.add_argument("--currency", default=DEFAULT_CURRENCY, help="waluta: PLN (domyślnie), EUR, USD, GBP, CHF")
    parser.add_argument("--delay", type=float, default=4.0, help="odstęp między zapytaniami do Steama w sekundach (domyślnie 4)")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("add", help="dodaj przedmiot albo zwiększ jego ilość")
    p.add_argument("name", help='dokładna nazwa z rynku Steam, w cudzysłowie')
    p.add_argument("quantity", type=int, nargs="?", default=1, help="ile sztuk dodać (domyślnie 1)")
    p.add_argument("--appid", type=int, default=730, help="ID gry (730 = Counter-Strike 2)")
    p.add_argument("--no-check", action="store_true", help="nie sprawdzaj nazwy na Steamie")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("set", help="ustaw dokładną ilość (0 = usuń)")
    p.add_argument("name")
    p.add_argument("quantity", type=int)
    p.set_defaults(func=cmd_set)

    p = sub.add_parser("remove", help="usuń przedmiot z listy")
    p.add_argument("name")
    p.set_defaults(func=cmd_remove)

    p = sub.add_parser("update", help="pobierz aktualne ceny ze Steama")
    p.add_argument("--max-age", type=int, default=60, help="pomiń ceny młodsze niż tyle minut (domyślnie 60)")
    p.add_argument("--force", action="store_true", help="pobierz wszystko, nawet świeże ceny")
    p.set_defaults(func=cmd_update)

    p = sub.add_parser("show", help="pokaż listę z cenami i wartością")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("history", help="historia cen jednego przedmiotu")
    p.add_argument("name")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_history)

    return parser


def main(argv: list[str] | None = None, market_factory=None) -> int:
    # polskie znaki i ™ w konsoli Windows
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    args = build_parser().parse_args(argv)
    args.currency = args.currency.upper()
    if args.command is None:
        args.func = cmd_show

    if market_factory is None:
        def market_factory():
            return SteamMarket(currency=args.currency, delay=args.delay)

    conn = db.connect(args.db)
    try:
        return args.func(args, conn, market_factory)
    finally:
        conn.close()
