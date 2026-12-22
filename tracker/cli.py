"""Steam Tracker — obsługa z terminala.

    python -m tracker buy "AK-47 | Redline (Field-Tested)" 2 52,10 --date 2026-11-03
    python -m tracker sell redline 1 60,00
    python -m tracker show
    python -m tracker worker          # pobieranie cen bez przerwy (na serwerze)
    python -m tracker web             # panel www
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from . import catalog, db, history, importer, portfolio, skinport
from .money import format_money
from .steam import RateLimited, SteamError, SteamMarket
from .worker import Worker, WorkerConfig, status

DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "tracker.db"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_RATE_LIMITED = 2

NAME_HINT = (
    "  Nazwa musi być dokładnie taka jak na rynku Steam po angielsku, razem ze stanem w nawiasie,\n"
    '  np. "AK-47 | Redline (Field-Tested)". Można też wkleić link do przedmiotu na rynku.'
)


def env(name: str, default: str) -> str:
    return os.environ.get(f"STEAM_TRACKER_{name}", default)


# ---------- wyświetlanie ----------


def _short(text: str, width: int) -> str:
    return text if len(text) <= width else text[: width - 1] + "…"


def _signed(cents: int | None, currency: str) -> str:
    if cents is None:
        return "—"
    return ("+" if cents > 0 else "") + format_money(cents, currency)


def _pct(x: float | None) -> str:
    return "—" if x is None else f"{x * 100:+.1f}%".replace(".", ",")


def _local(iso_text: str | None, tz: str) -> str:
    if not iso_text:
        return "—"
    from zoneinfo import ZoneInfo

    return db.from_iso(iso_text).astimezone(ZoneInfo(tz)).strftime("%d.%m %H:%M")


def print_positions(conn, currency: str, tz: str, show_all: bool) -> None:
    items = portfolio.positions(conn)
    shown = [p for p in items if show_all or p.qty > 0 or p.watch_only]
    if not shown:
        print('Brak przedmiotów. Dodaj zakup: python -m tracker buy "AK-47 | Redline (Field-Tested)" 1 52,10')
        return
    shown.sort(key=lambda p: -(p.value or 0))
    name_w = min(46, max(len("Przedmiot"), *(len(p.item.name) for p in shown)))
    header = (f"{'Przedmiot':<{name_w}}  {'Ilość':>5}  {'Śr. zakup':>11}  {'Cena':>11}  "
              f"{'Wartość':>13}  {'Zysk/strata':>13}  {'%':>7}  {'Cena z':>11}")
    print(header)
    print("─" * len(header))
    for p in shown:
        flag = " *" if p.estimated else ("  (obserwowany)" if p.watch_only else "")
        if p.item.status == "not_found":
            flag += "  ! nie ma na Steamie"
        elif p.item.status == "no_data":
            flag += "  ! Steam nie podał ceny"
        if p.price_source == "estimate":
            flag += f"  ≈ Steam × {p.ratio:.2f}".replace(".", ",")
        print(
            f"{_short(p.item.name, name_w):<{name_w}}  {p.qty:>5}  {format_money(p.avg_cost, currency):>11}  "
            f"{format_money(p.price, currency):>11}  {format_money(p.value, currency):>13}  "
            f"{_signed(p.unrealized, currency):>13}  {_pct(p.unrealized_pct):>7}  "
            f"{_local(p.item.fetched_at, tz):>11}{flag}"
        )
    s = portfolio.summarize(items)
    print("─" * len(header))
    note = ("  (Skinport, mediana sprzedaży)" if s.cash_priced
            else "  (Steam × mnożnik, python -m tracker ratio)" if s.cash_estimated else "  (mediana Steam)")
    print(f"Wartość:               {format_money(s.value, currency)}{note}")
    if s.cash_priced or s.cash_estimated:
        print(f"Wartość wg Steama:     {format_money(s.steam_value, currency)}")
    print(f"Zainwestowano:         {format_money(s.invested, currency)}")
    print(f"Zysk/strata:           {_signed(s.unrealized, currency)}  ({_pct(s.unrealized_pct)})")
    if s.realized:
        print(f"Zrealizowany:          {_signed(s.realized, currency)}")
    if s.unpriced:
        print(f"Bez ceny (liczone po koszcie): {s.unpriced}")
    if s.estimated:
        print("* cena zakupu szacunkowa (z etapu 1) — popraw ją w panelu albo: python -m tracker tx")


# ---------- komendy ----------


def _resolve_or_report(conn, name: str, appid: int, force: bool) -> str | None:
    res = catalog.resolve(conn, name, appid)
    if res.name:
        return res.name
    if force:
        return name
    print(f"Nie ma „{name}” w katalogu przedmiotów Steam.", file=sys.stderr)
    if res.suggestions:
        print("Może chodziło o:\n  " + "\n  ".join(res.suggestions), file=sys.stderr)
    print("Dodaj mimo to: --force", file=sys.stderr)
    return None


def cmd_buy_sell(args, conn, currency: str, tz: str) -> int:
    try:
        appid, name = importer.parse_name(args.name, args.appid)
        qty = importer.parse_quantity(args.quantity)
        price = importer.parse_amount(args.price)
        day = importer.parse_day(args.date or "", db.today(tz))
    except importer.InputError as err:
        print(f"Błąd: {err}", file=sys.stderr)
        return EXIT_ERROR

    if args.command == "sell":
        try:
            item = db.find_item(conn, name)
        except db.ItemNotFound:
            print(f"Nie masz przedmiotu „{name}”.", file=sys.stderr)
            return EXIT_ERROR
        except db.AmbiguousItem as err:
            print("Pasuje kilka przedmiotów — podaj dokładniej:\n  " + "\n  ".join(m.name for m in err.matches),
                  file=sys.stderr)
            return EXIT_ERROR
        txs = [(t.date, t.kind, t.quantity, t.id) for t in db.list_transactions(conn, item.id)]
        if portfolio.oversold(txs + [(day, "sell", qty, 10**9)]):
            print("Błąd: sprzedajesz więcej sztuk, niż masz.", file=sys.stderr)
            return EXIT_ERROR
        db.add_transaction(conn, item.id, "sell", qty, price, day, note=args.note, funds=getattr(args, "funds", None))
        print(f"Sprzedaż: {item.name} × {qty} po {format_money(price, currency)} ({day})")
        return EXIT_OK

    name = _resolve_or_report(conn, name, appid, args.force)
    if name is None:
        return EXIT_ERROR
    item_id = db.ensure_item(conn, name, appid)
    db.add_transaction(conn, item_id, "buy", qty, price, day, note=args.note, funds=getattr(args, "funds", None))
    print(f"Zakup: {name} × {qty} po {format_money(price, currency)} ({day})")
    print("Cenę z rynku pobierze worker (albo teraz: python -m tracker update).")
    return EXIT_OK


def cmd_watch(args, conn, *_):
    try:
        appid, name = importer.parse_name(args.name, args.appid)
    except importer.InputError as err:
        print(f"Błąd: {err}", file=sys.stderr)
        return EXIT_ERROR
    name = _resolve_or_report(conn, name, appid, args.force)
    if name is None:
        return EXIT_ERROR
    db.ensure_item(conn, name, appid)
    print(f"Obserwowany: {name}")
    return EXIT_OK


def cmd_remove(args, conn, *_):
    try:
        item = db.find_item(conn, args.name)
    except db.ItemNotFound:
        print(f"Nie ma przedmiotu „{args.name}”.", file=sys.stderr)
        return EXIT_ERROR
    except db.AmbiguousItem as err:
        print("Pasuje kilka przedmiotów:\n  " + "\n  ".join(m.name for m in err.matches), file=sys.stderr)
        return EXIT_ERROR
    if not args.yes:
        print(f"To usunie „{item.name}” razem z transakcjami i historią cen. Dodaj --yes, żeby potwierdzić.")
        return EXIT_ERROR
    db.remove_item(conn, item.id)
    print(f"Usunięto: {item.name}")
    return EXIT_OK


def cmd_rename(args, conn, *_):
    try:
        item = db.find_item(conn, args.old)
        appid, new = importer.parse_name(args.new, None)
    except (db.ItemNotFound, db.AmbiguousItem, importer.InputError) as err:
        print(f"Błąd: {err}", file=sys.stderr)
        return EXIT_ERROR
    appid = appid or item.appid
    new = _resolve_or_report(conn, new, appid, args.force)
    if new is None:
        return EXIT_ERROR
    db.rename_item(conn, item.id, new, appid)
    print(f"{item.name} -> {new}")
    return EXIT_OK


def cmd_catalog(args, conn, *_):
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    try:
        if args.from_dir:
            n = catalog.load_from_dir(conn, args.from_dir)
            for old, new in catalog.normalize_items(conn):
                print(f"Poprawiono nazwę: {old} -> {new}")
        else:
            print("Pobieram katalog przedmiotów…")
            n = catalog.refresh(conn, args.url)
    except catalog.CatalogError as err:
        print(f"Błąd: {err}", file=sys.stderr)
        return EXIT_ERROR
    print(f"Katalog: {n} przedmiotów")
    return EXIT_OK


def cmd_tx(args, conn, currency: str, tz: str) -> int:
    """Lista transakcji (opcjonalnie jednego przedmiotu)."""
    item_id = None
    if args.name:
        try:
            item_id = db.find_item(conn, args.name).id
        except (db.ItemNotFound, db.AmbiguousItem) as err:
            print(f"Błąd: {err}", file=sys.stderr)
            return EXIT_ERROR
    names = {i.id: i.name for i in db.list_items(conn)}
    default = db.default_funds(conn)
    for t in db.list_transactions(conn, item_id):
        kind = "kupno   " if t.kind == "buy" else "sprzedaż"
        mark = "  * szacunkowa" if t.estimated else ""
        funds = "gotówka" if (t.funds or default) == "cash" else "Steam  "
        print(f"#{t.id:<5} {t.date}  {kind}  {t.quantity:>5} × {format_money(t.unit_price, currency):>11}  "
              f"{funds}  {names.get(t.item_id, '?')}{mark}")
    return EXIT_OK


def cmd_history(args, conn, currency: str, tz: str) -> int:
    try:
        item = db.find_item(conn, args.name)
    except db.ItemNotFound:
        print(f"Nie ma przedmiotu „{args.name}”.", file=sys.stderr)
        return EXIT_ERROR
    except db.AmbiguousItem as err:
        print("Pasuje kilka przedmiotów:\n  " + "\n  ".join(m.name for m in err.matches), file=sys.stderr)
        return EXIT_ERROR
    rows = db.price_history(conn, item.id, args.limit)
    print(item.name)
    print(f"{'Pobrano':<12}  {'Najniższa':>11}  {'Mediana':>11}  {'Sprzedaż':>8}")
    for r in rows:
        print(f"{_local(r['fetched_at'], tz):<12}  {format_money(r['lowest'], r['currency']):>11}  "
              f"{format_money(r['median'], r['currency']):>11}  {r['volume'] if r['volume'] is not None else '—':>8}")
    if not rows:
        print("(jeszcze bez cen)")
    return EXIT_OK


def cmd_import(args, conn, currency: str, tz: str) -> int:
    text = Path(args.file).read_text(encoding="utf-8-sig")
    rows, errors = importer.parse_csv(text, db.today(tz))
    errors += importer.resolve_rows(conn, rows, allow_unknown=args.force)
    if not errors:
        errors += importer.check_rows(conn, rows)
    if errors:
        print("Nic nie zaimportowano — popraw błędy:", file=sys.stderr)
        for e in errors:
            print(f"  {e}", file=sys.stderr)
        return EXIT_ERROR
    res = importer.apply_rows(conn, rows)
    print(f"Zaimportowano: {res.transactions} transakcji, {res.new_items} nowych przedmiotów, "
          f"{res.watch_only} obserwowanych.")
    return EXIT_OK


def cmd_export(args, conn, *_):
    text = importer.export_csv(conn)
    if args.file:
        Path(args.file).write_text(text, encoding="utf-8")
        print(f"Zapisano: {args.file}")
    else:
        sys.stdout.write(text.lstrip("\ufeff"))
    return EXIT_OK


def _flag(name: str, default: bool = True) -> bool:
    value = env(name, "1" if default else "0").strip().lower()
    return value not in ("0", "no", "nie", "false", "off")


def _worker_config(args, tz: str) -> WorkerConfig:
    return WorkerConfig(interval=args.interval, min_age_hours=args.min_age, tz=tz,
                        catalog_url=env("CATALOG_URL", catalog.DEFAULT_URL),
                        history=_flag("HISTORY"), skinport=_flag("SKINPORT"),
                        skinport_hours=float(env("SKINPORT_HOURS", "3")))


def cmd_update(args, conn, currency: str, tz: str) -> int:
    """Jednorazowe pobranie cen (np. lokalnie na Windowsie, bez stałego workera)."""
    if args.force:
        db.request_refresh(conn)
    config = WorkerConfig(interval=args.delay, min_age_hours=args.max_age / 60, tz=tz)
    market = SteamMarket(currency=currency, delay=0, jitter=0, retries=1)
    worker = Worker(conn, market, config)
    st = worker.state()
    if st["paused_until"] > worker.clock():
        left = int((st["paused_until"] - worker.clock()) // 60) + 1
        print(f"Steam niedawno zablokował zapytania — poczekaj jeszcze ok. {left} min.", file=sys.stderr)
        return EXIT_RATE_LIMITED

    labels = {"ok": "ok", "not_found": "NIE MA NA STEAMIE", "empty": "BRAK CENY (sprawdź nazwę)", "error": "błąd",
              "ratelimited": "429 — przerywam"}
    done = {"n": 0}

    def report(pos, outcome):
        done["n"] += 1
        item = db.get_item(conn, pos.item.id)
        extra = f"  mediana {format_money(item.median, currency)}" if outcome == "ok" else ""
        if outcome == "error" and item.last_error:
            extra = f"  ({item.last_error})"
        print(f"  {_short(pos.item.name, 50):<50}  {labels[outcome]}{extra}")

    code = worker.run_until_idle(report)
    if done["n"] == 0:
        print(f"Wszystkie ceny są aktualne (młodsze niż {args.max_age} min). Wymuś: --force")
    if code == 2:
        print("Steam: za dużo zapytań. Spróbuj za kilkanaście minut.", file=sys.stderr)
        return EXIT_RATE_LIMITED
    return EXIT_OK if code == 0 else EXIT_ERROR


def cmd_worker(args, conn, currency: str, tz: str) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    market = SteamMarket(currency=currency, delay=0, jitter=0, retries=0)
    Worker(conn, market, _worker_config(args, tz)).run()
    return EXIT_OK


def cmd_web(args, conn, currency: str, tz: str) -> int:
    conn.close()
    import uvicorn

    from .web.app import create_app

    app = create_app(args.db, config=_worker_config(args, tz))
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning", proxy_headers=True)
    return EXIT_OK


def cmd_status(args, conn, currency: str, tz: str) -> int:
    from zoneinfo import ZoneInfo

    st = status(conn, _worker_config(args, tz))
    zone = ZoneInfo(tz)

    def t(dt):
        return dt.astimezone(zone).strftime("%d.%m %H:%M:%S") if dt else "—"

    print(f"Worker:            {'działa' if st['alive'] else 'NIE DZIAŁA'} (ostatni sygnał {t(st['heartbeat'])})")
    if st["paused"]:
        print(f"Pauza do:          {t(st['paused_until'])}")
    print(f"Tempo:             1 zapytanie co {st['interval']:.0f} s (~{st['per_day']} na dobę)")
    print(f"Ostatnie zapytanie {t(st['last_request'])}")
    print(f"Śledzone:          {st['tracked']}  (bez ceny: {st['never']}, cena starsza niż 24 h: {st['stale']}, "
          f"z błędem: {len(st['errors'])})")
    if st["avg_age_hours"] is not None:
        print(f"Wiek cen:          średnio {st['avg_age_hours']:.1f} h, najstarsza {st['max_age_hours']:.1f} h")
    print(f"Pełny obieg:       co ok. {st['cycle_hours']:.1f} h")
    c = st["counts_24h"]
    print(f"Ostatnie 24 h:     {st['requests_24h']} zapytań (ok {c.get('ok', 0)}, historia {c.get('history', 0)}, "
          f"błędy {c.get('error', 0) + c.get('history_error', 0)}, 429: {c.get('ratelimited', 0)})")
    h = history.counts(conn, db.today(tz))
    print(f"Historia cen:      {h['ok']} z {h['total']} przedmiotów (w kolejce {h['waiting']}, błędy {h['error']})"
          + (f", waluta Steama {h['currency']}" if h["currency"] else ""))
    sk = skinport.info(conn)
    print(f"Skinport:          {'ostatnio ' + t(sk['updated_at']) if sk['updated_at'] else 'jeszcze nie pobrano'}"
          f" — z ceną {sk['priced']}, bez sprzedaży {sk['missing']}" + (f"  ! {sk['error']}" if sk["error"] else ""))
    return EXIT_OK


def cmd_backfill(args, conn, currency: str, tz: str) -> int:
    """Historia cen ze Steama: jeden przedmiot od razu (z wynikiem na ekranie) albo wszystkie do kolejki."""
    if args.all:
        n = history.reset(conn)
        print(f"Historia w kolejce dla {n} przedmiotów. Worker pobiera ją przed zwykłym odświeżeniem cen, "
              f"jeden przedmiot na zapytanie (domyślnie co minutę, czyli ok. {n} min).")
        return EXIT_OK
    if not args.name:
        print("Podaj nazwę przedmiotu albo --all.", file=sys.stderr)
        return EXIT_ERROR
    try:
        item = db.find_item(conn, args.name)
    except db.ItemNotFound:
        print(f"Nie ma przedmiotu „{args.name}”.", file=sys.stderr)
        return EXIT_ERROR
    except db.AmbiguousItem as err:
        print("Pasuje kilka przedmiotów:\n  " + "\n  ".join(m.name for m in err.matches), file=sys.stderr)
        return EXIT_ERROR

    market = SteamMarket(currency=currency, delay=0, jitter=0)
    if args.raw:
        try:
            result = market.price_history(item.name, item.appid)
        except (RateLimited, SteamError) as err:
            print(f"Steam: {err}", file=sys.stderr)
            return EXIT_RATE_LIMITED if isinstance(err, RateLimited) else EXIT_ERROR
        print(result.raw)
        print("…" if len(result.raw) >= 600 else "")
        span = f"{result.points[0].time:%Y-%m-%d} – {result.points[-1].time:%Y-%m-%d}" if result.points else "—"
        print(f"Punktów: {len(result.points)}, waluta: {result.currency or '?'} (ecurrency {result.ecurrency}), "
              f"okres: {span}")
        return EXIT_OK

    worker = Worker(conn, market, _worker_config(args, tz))
    st = worker.state()
    if st["paused_until"] > worker.clock():
        left = int((st["paused_until"] - worker.clock()) // 60) + 1
        print(f"Steam niedawno zablokował zapytania — poczekaj jeszcze ok. {left} min.", file=sys.stderr)
        return EXIT_RATE_LIMITED
    first_tx = conn.execute("SELECT MIN(date) FROM transactions WHERE item_id = ?", (item.id,)).fetchone()[0]
    pend = history.Pending(item.id, item.appid, item.name, history.needed_from(first_tx, db.today(tz)))
    outcome = worker.fetch_history(pend, worker.clock(), st)
    row = conn.execute("SELECT history_error FROM items WHERE id = ?", (item.id,)).fetchone()
    days = conn.execute("SELECT COUNT(*), MIN(day), MAX(day) FROM prices WHERE item_id = ? AND source = 'history'",
                        (item.id,)).fetchone()
    if outcome == "history":
        cur = db.get_meta(conn, "history_currency") or "?"
        conv = f", przeliczone z {cur} kursem NBP" if cur != currency else ""
        print(f"{item.name}: zapisano {days[0]} dni historii ({days[1]} – {days[2]}){conv}.")
        return EXIT_OK
    if outcome == "history_none":
        print(f"{item.name}: Steam nie ma historii sprzedaży tego przedmiotu.")
        return EXIT_OK
    if outcome == "ratelimited":
        print("Steam: za dużo zapytań (429). Worker odczeka pauzę i sam spróbuje później.", file=sys.stderr)
        return EXIT_RATE_LIMITED
    print(f"{item.name}: nie udało się — {row['history_error']}", file=sys.stderr)
    print("Surowa odpowiedź Steama: python -m tracker backfill \"<nazwa>\" --raw", file=sys.stderr)
    return EXIT_ERROR


def cmd_skinport(args, conn, currency: str, tz: str) -> int:
    try:
        priced, missing = skinport.refresh(conn, currency, tz=tz)
    except skinport.SkinportError as err:
        print(f"Skinport: {err}", file=sys.stderr)
        return EXIT_ERROR
    print(f"Skinport: ceny dla {priced} przedmiotów.")
    if missing:
        cash = db.latest_cash(conn)
        names = [r["name"] for r in conn.execute(
            "SELECT id, market_hash_name AS name FROM items WHERE appid = 730 ORDER BY name").fetchall()
            if r["id"] not in cash]
        print(f"Bez sprzedaży na Skinporcie (wycena: Steam × typowy stosunek): {missing}")
        for n in names[:15]:
            print(f"  {n}")
    return EXIT_OK


def cmd_ratio(args, conn, *_):
    """Mnożnik zastępczy (dla zakupów za gotówkę bez ceny Steama z dnia zakupu): pokaż, ustaw, „auto”."""
    if args.value:
        if args.value.lower() == "auto":
            with conn:
                conn.execute("DELETE FROM meta WHERE key = ?", (portfolio.MANUAL_RATIO_KEY,))
        else:
            try:
                value = float(args.value.replace(",", "."))
            except ValueError:
                value = 0.0
            if not 0.1 <= value <= 2.0:
                print("Mnożnik musi być liczbą od 0,1 do 2, np. 0,75 (albo „auto”).", file=sys.stderr)
                return EXIT_ERROR
            db.set_meta(conn, {portfolio.MANUAL_RATIO_KEY: round(value, 4)})
        with conn:
            db.bump_revision(conn)
    _print_valuation(conn)
    return EXIT_OK


def _print_valuation(conn) -> None:
    _, r = portfolio.lots(conn)

    def fmt(v):
        return f"{v:.2f}".replace(".", ",") if v else "—"
    print(f"Domyślne środki:         {'gotówka' if r.default_funds == 'cash' else 'środki Steam'}"
          "  (zmiana: python -m tracker funds cash|steam)")
    print(f"Zakupy:                  {r.cash_total} za gotówkę, {r.steam_total} za środki Steam")
    print(f"Gotówka / cena Steama:   {fmt(r.median)}  (mediana z {r.cash_n} zakupów z ceną Steama z dnia zakupu)")
    print(f"Steam / cena Steama:     {fmt(r.steam_median)}  (mediana z {r.steam_n} zakupów)")
    kind = {"manual": "ręczny", "purchases": "mediana zakupów"}.get(r.fallback_kind, "brak")
    print(f"Mnożnik zastępczy:       {fmt(r.fallback)}  ({kind}; dla zakupów za gotówkę bez ceny Steama z tamtego dnia;"
          " ręcznie: python -m tracker ratio 0,75 / auto)")


def cmd_funds(args, conn, *_):
    """Domyślne środki transakcji (dla transakcji bez wpisanych środków)."""
    if args.funds:
        db.set_default_funds(conn, args.funds)
    _print_valuation(conn)
    return EXIT_OK


def cmd_backup(args, conn, *_):
    target_dir = Path(args.dir) if args.dir else Path(args.db).resolve().parent / "backups"
    day = db.today()
    target = db.backup(conn, target_dir / f"tracker-{day}.db")
    old = sorted(target_dir.glob("tracker-*.db"))[: -args.keep] if args.keep > 0 else []
    for f in old:
        f.unlink()
    print(f"Kopia: {target}" + (f" (usunięto starsze: {len(old)})" if old else ""))
    return EXIT_OK


# ---------- argumenty ----------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m tracker", description="Tracker wartości przedmiotów ze Steam Market")
    parser.add_argument("--db", default=env("DB", str(DEFAULT_DB)), help="plik bazy (domyślnie data/tracker.db)")
    parser.add_argument("--currency", default=os.environ.get("STEAM_TRACKER_CURRENCY"),
                        help="waluta nowej bazy: PLN, EUR, USD… (domyślnie PLN)")
    parser.add_argument("--tz", default=env("TZ", db.DEFAULT_TZ), help="strefa czasowa (domyślnie Europe/Warsaw)")
    parser.add_argument("--interval", type=float, default=float(env("INTERVAL", "60")),
                        help="worker: sekundy między zapytaniami (domyślnie 60)")
    parser.add_argument("--min-age", type=float, default=float(env("MIN_AGE_HOURS", "12")),
                        help="worker: przedmiot najczęściej co tyle godzin (domyślnie 12)")
    sub = parser.add_subparsers(dest="command")

    for name, help_text in (("buy", "dodaj zakup"), ("sell", "dodaj sprzedaż")):
        p = sub.add_parser(name, help=help_text, aliases=["add"] if name == "buy" else [])
        p.add_argument("name", help="nazwa z rynku Steam albo link (przy sprzedaży wystarczy fragment)")
        p.add_argument("quantity", help="ilość sztuk")
        p.add_argument("price", help="cena za sztukę, np. 52,10")
        p.add_argument("--date", help="data RRRR-MM-DD albo DD.MM.RRRR (domyślnie dzisiaj)")
        p.add_argument("--note", help="notatka")
        p.add_argument("--appid", type=int, default=730, help="gra (730 = CS2, 440 = TF2, 570 = Dota 2)")
        p.add_argument("--force", action="store_true", help="dodaj także nazwę spoza katalogu")
        p.add_argument("--funds", choices=["cash", "steam"],
                       help="cash = gotówka, steam = środki Steam (kupno: czym zapłacone, sprzedaż: gdzie trafiły "
                            "pieniądze; domyślnie: domyślne środki)")

    p = sub.add_parser("watch", help="obserwuj cenę bez zakupu")
    p.add_argument("name")
    p.add_argument("--appid", type=int, default=730)
    p.add_argument("--force", action="store_true", help="dodaj także nazwę spoza katalogu")

    p = sub.add_parser("rename", help="zmień nazwę przedmiotu (łączy z istniejącym o tej nazwie)")
    p.add_argument("old", help="obecna nazwa (wystarczy fragment)")
    p.add_argument("new", help="nowa nazwa albo link z rynku")
    p.add_argument("--force", action="store_true", help="także nazwa spoza katalogu")

    p = sub.add_parser("catalog", help="pobierz katalog nazw przedmiotów CS2")
    p.add_argument("--url", default=env("CATALOG_URL", catalog.DEFAULT_URL), help="adres plików katalogu")
    p.add_argument("--from-dir", help="wczytaj z lokalnego folderu z plikami JSON")

    p = sub.add_parser("remove", help="usuń przedmiot z transakcjami i historią")
    p.add_argument("name")
    p.add_argument("--yes", action="store_true", help="potwierdzenie")

    p = sub.add_parser("show", help="tabela pozycji z zyskiem/stratą")
    p.add_argument("--all", action="store_true", help="także sprzedane w całości")

    p = sub.add_parser("tx", help="lista transakcji")
    p.add_argument("name", nargs="?")

    p = sub.add_parser("history", help="historia cen przedmiotu")
    p.add_argument("name")
    p.add_argument("--limit", type=int, default=20)

    p = sub.add_parser("import", help="import zakupów z pliku CSV")
    p.add_argument("file")
    p.add_argument("--force", action="store_true", help="dodaj także nazwy spoza katalogu")

    p = sub.add_parser("export", help="eksport transakcji do CSV (format importu)")
    p.add_argument("file", nargs="?", help="plik wynikowy (bez nazwy: wypisz na ekran)")

    p = sub.add_parser("update", help="jednorazowo pobierz ceny, które czekają")
    p.add_argument("--force", action="store_true", help="pobierz wszystkie od nowa")
    p.add_argument("--max-age", type=int, default=60, help="pomiń ceny młodsze niż tyle minut (domyślnie 60)")
    p.add_argument("--delay", type=float, default=4.0, help="sekundy między zapytaniami (domyślnie 4)")

    sub.add_parser("worker", help="pobieraj ceny bez przerwy (usługa na serwerze)")

    p = sub.add_parser("web", help="panel www")
    p.add_argument("--host", default=env("HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(env("PORT", "8080")))

    sub.add_parser("status", help="stan workera")

    p = sub.add_parser("backfill", help="historia cen ze Steama (sprzed uruchomienia workera)")
    p.add_argument("name", nargs="?", help="przedmiot: pobierz jego historię od razu i pokaż wynik")
    p.add_argument("--all", action="store_true", help="pobierz historię wszystkich od nowa (przez workera)")
    p.add_argument("--raw", action="store_true", help="pokaż surową odpowiedź Steama (diagnostyka)")

    sub.add_parser("skinport", help="pobierz teraz ceny gotówkowe ze Skinporta")

    p = sub.add_parser("ratio", help="mnożnik zastępczy wyceny zakupów za gotówkę bez ceny Steama z dnia zakupu")
    p.add_argument("value", nargs="?", help="np. 0,75 — ustaw ręcznie; „auto” — licz z zakupów; bez wartości: pokaż")

    p = sub.add_parser("funds", help="domyślne środki transakcji (cash = gotówka, steam = środki Steam)")
    p.add_argument("funds", nargs="?", choices=["cash", "steam"])

    p = sub.add_parser("backup", help="kopia zapasowa bazy")
    p.add_argument("--dir", default=os.environ.get("STEAM_TRACKER_BACKUP_DIR"),
                   help="folder na kopie (domyślnie backups/ obok bazy)")
    p.add_argument("--keep", type=int, default=14, help="ile ostatnich kopii zostawić (domyślnie 14)")
    return parser


COMMANDS = {
    "buy": cmd_buy_sell, "add": cmd_buy_sell, "sell": cmd_buy_sell, "watch": cmd_watch, "remove": cmd_remove,
    "tx": cmd_tx, "history": cmd_history, "rename": cmd_rename, "catalog": cmd_catalog, "export": cmd_export, "import": cmd_import, "update": cmd_update, "worker": cmd_worker,
    "web": cmd_web, "status": cmd_status, "backup": cmd_backup, "backfill": cmd_backfill, "skinport": cmd_skinport,
    "ratio": cmd_ratio, "funds": cmd_funds,
}


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    args = build_parser().parse_args(argv)
    if args.command == "add":
        args.command = "buy"
    conn = db.connect(args.db, args.tz)
    try:
        currency = db.ensure_currency(conn, args.currency)
    except db.CurrencyMismatch as err:
        print(f"Błąd: {err}", file=sys.stderr)
        return EXIT_ERROR

    try:
        if args.command in (None, "show"):
            print_positions(conn, currency, args.tz, getattr(args, "all", False))
            return EXIT_OK
        return COMMANDS[args.command](args, conn, currency, args.tz)
    finally:
        try:
            conn.close()
        except Exception:
            pass
