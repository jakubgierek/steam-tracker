"""Panel www (FastAPI): wykres wartości portfela, zysk/strata, pozycje, dodawanie zakupów i import CSV.

Uruchamiany na serwerze tylko na 127.0.0.1 — dostęp z zewnątrz przez Cloudflare Tunnel
z Cloudflare Access (logowanie), bez otwierania portów.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .. import __version__, analysis, catalog, db, history, importer, portfolio, skinport
from ..money import _SYMBOLS, format_money
from ..worker import WorkerConfig, status as worker_status

HERE = Path(__file__).resolve().parent

MESSAGES = {
    "added": "Dodano zakup.",
    "watch": "Dodano do obserwowanych — cena pojawi się po najbliższym pobraniu.",
    "tx_added": "Zapisano transakcję.",
    "tx_updated": "Zapisano zmiany.",
    "tx_deleted": "Usunięto transakcję.",
    "item_deleted": "Usunięto przedmiot.",
    "refresh": "Cena zostanie pobrana przy najbliższym zapytaniu workera.",
    "skinport": "Worker pobierze ceny ze Skinporta w ciągu minuty (najczęściej raz na 5 minut).",
    "ratio": "Zapisano mnożnik zastępczy.",
    "ratio_auto": "Mnożnik zastępczy liczy się znowu z Twoich zakupów.",
    "market": "Zapisano domyślny rynek zakupów — wycena przeliczona.",
    "item_market": "Zmieniono rynek wszystkich zakupów tego przedmiotu.",
    "history": "Historia cen w kolejce — worker pobiera ją przed zwykłym odświeżeniem cen, jeden przedmiot na zapytanie.",
    "renamed": "Zmieniono nazwę — cena zostanie pobrana przy najbliższym zapytaniu workera.",
    "catalog": "Worker pobierze katalog przedmiotów w ciągu minuty.",
}


def create_app(db_path: str | Path, config: WorkerConfig | None = None) -> FastAPI:
    config = config or WorkerConfig()
    tz = config.tz
    zone = ZoneInfo(tz)

    conn0 = db.connect(db_path, tz)
    currency = db.ensure_currency(conn0, None)
    conn0.close()
    symbol = _SYMBOLS.get(currency, currency)

    app = FastAPI(title="Steam Tracker", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    cache: dict = {}

    # ---------- formatowanie w szablonach ----------

    def zl(cents):
        return format_money(cents, currency)

    def zl_signed(cents):
        if cents is None:
            return "—"
        return ("+" if cents > 0 else "") + format_money(cents, currency).replace("-", "−")

    def pct(x):
        if x is None:
            return "—"
        return f"{x * 100:+.1f}%".replace(".", ",").replace("-", "−")

    def sign_class(x):
        if x is None or x == 0:
            return ""
        return "pos" if x > 0 else "neg"

    def local_dt(value, fmt="%d.%m.%Y %H:%M"):
        if not value:
            return "—"
        dt = db.from_iso(value) if isinstance(value, str) else value
        return dt.astimezone(zone).strftime(fmt)

    def ago(value):
        if not value:
            return "nigdy"
        dt = db.from_iso(value) if isinstance(value, str) else value
        sec = (db.now_utc() - dt).total_seconds()
        if sec < 0:
            return "za " + ago_text(-sec)
        return ago_text(sec) + " temu"

    def ago_text(sec):
        if sec < 90:
            return f"{int(sec)} s"
        if sec < 5400:
            return f"{int(sec // 60)} min"
        if sec < 48 * 3600:
            return f"{int(sec // 3600)} h"
        return f"{int(sec // 86400)} dni"

    def num(value, digits=1):
        if value is None:
            return "—"
        return f"{value:,.{digits}f}".replace(",", " ").replace(".", ",")

    def pl_date(value):
        return datetime.fromisoformat(value).strftime("%d.%m.%Y") if value else "—"

    def ratio_label(kind):
        return {
            "lots": "Twoje zakupy na CSFloacie: cena zakupu / cena Steama z dnia zakupu",
            "manual": "ustawiony ręcznie",
            "purchases": "mediana Twoich zakupów na CSFloacie",
            "item": "stosunek Skinport/Steam tego przedmiotu",
        }.get(kind, "")

    def listing_url(item):
        return f"https://steamcommunity.com/market/listings/{item.appid}/{quote(item.name, safe='')}"

    def thumb(image, size=64):
        # obrazki z CDN Steama: przyrostek /NNfxNNf daje mniejszą wersję
        return f"{image}/{size}fx{size}f" if image else None

    env = templates.env
    env.filters.update(zl=zl, zl_signed=zl_signed, pct=pct, sign=sign_class, dt=local_dt, ago=ago,
                       pl_date=pl_date, num=num, thumb=thumb)
    env.globals.update(currency=currency, symbol=symbol, listing_url=listing_url, version=__version__,
                       ratio_label=ratio_label)

    # ---------- pomocnicze ----------

    def connect() -> sqlite3.Connection:
        return db.connect(db_path, tz)

    def render(request: Request, name: str, ctx: dict, status_code: int = 200) -> HTMLResponse:
        conn = connect()
        try:
            ctx.setdefault("worker", worker_status(conn, config))
            ctx.setdefault("default_market", db.default_market(conn))
        finally:
            conn.close()
        ctx["msg"] = MESSAGES.get(request.query_params.get("msg", ""))
        ctx["today"] = db.today(tz)
        ctx.setdefault("catalog_info", cat_info)
        return templates.TemplateResponse(request, name, ctx, status_code=status_code)

    def cat_info() -> dict:
        conn = connect()
        try:
            return catalog.info(conn)
        finally:
            conn.close()

    def redirect(url: str) -> RedirectResponse:
        return RedirectResponse(url, status_code=303)

    def series(conn: sqlite3.Connection, summary: portfolio.Summary | None = None) -> list[dict]:
        """Dzienna wartość portfela. Przeliczenie całości trwa chwilę przy długiej historii, więc
        jest w pamięci do zmiany transakcji albo przeszłych cen; dzisiejszy punkt bierzemy
        z bieżącego podsumowania (worker dopisuje ceny co minutę)."""
        today = db.today(tz)
        key = (
            tuple(conn.execute("SELECT COUNT(*), MAX(id) FROM prices WHERE day < ?", (today,)).fetchone()),
            conn.execute("SELECT COUNT(*) FROM cash_prices").fetchone()[0],
            db.get_meta(conn, "tx_rev"),
            today,
        )
        if cache.get("series_key") != key:
            points = portfolio.daily_series(conn, today)
            cache["series"] = [{"d": p.day, "v": p.value, "i": p.invested, "r": p.realized, "s": p.steam}
                               for p in points]
            cache["series_key"] = key
        points = list(cache["series"])
        if points and points[-1]["d"] == today:
            if summary is None:
                summary = portfolio.summarize(portfolio.positions(conn))
            points[-1] = {"d": today, "v": summary.value, "i": summary.invested, "r": summary.realized,
                          "s": summary.steam_value}
        return points

    def sources(conn: sqlite3.Connection) -> dict:
        """Skąd są dane na wykresie portfela (do opisu pod wykresem)."""
        row = conn.execute(
            "SELECT MIN(CASE WHEN source = 'live' THEN day END) AS live_from, "
            "MIN(CASE WHEN source = 'history' THEN day END) AS history_from FROM prices"
        ).fetchone()
        cash_from = conn.execute("SELECT MIN(day) FROM cash_prices").fetchone()[0]
        return {"live_from": row["live_from"], "history_from": row["history_from"], "cash_from": cash_from,
                "history_currency": db.get_meta(conn, "history_currency")}

    @app.middleware("http")
    async def same_origin_posts(request: Request, call_next):
        # formularze tylko z tej samej strony (ochrona przed CSRF)
        if request.method == "POST" and request.headers.get("sec-fetch-site") == "cross-site":
            return PlainTextResponse("Zablokowano: żądanie z innej strony.", status_code=403)
        response = await call_next(request)
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        return response

    # ---------- strony ----------

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        conn = connect()
        try:
            items = portfolio.positions(conn)
            summary = portfolio.summarize(items)
            points = series(conn, summary)
            entries = catalog.lookup_many(conn, [p.item.name for p in items])
            catalog_loaded = catalog.count(conn) > 0
            src = sources(conn)
        finally:
            conn.close()
        items.sort(key=lambda p: (-(p.value or 0), p.item.name.lower()))
        change = None
        if len(points) >= 2:
            a, b = points[-2], points[-1]
            change = (b["v"] - b["i"]) - (a["v"] - a["i"])
        return render(request, "index.html", {
            "items": items, "summary": summary, "series": points, "change": change,
            "closed_count": sum(1 for p in items if p.closed), "entries": entries,
            "catalog_loaded": catalog_loaded, "src": src, "ratio": items[0].ratio if items else None,
            "ratio_kind": items[0].ratio_kind if items else None,
        })

    @app.get("/analysis", response_class=HTMLResponse)
    def analysis_page(request: Request):
        conn = connect()
        try:
            items = portfolio.positions(conn)
            summary = portfolio.summarize(items)
            points = series(conn, summary)
            data = analysis.build(conn, items, points)
        finally:
            conn.close()
        return render(request, "analysis.html", {"summary": summary, "data": data,
                                                 "steam": summary.cash_priced + summary.cash_estimated > 0})

    @app.get("/item/{item_id}", response_class=HTMLResponse)
    def item_page(request: Request, item_id: int):
        return item_view(request, item_id)

    def item_view(request: Request, item_id: int, error: str | None = None, form: dict | None = None,
                  status_code: int = 200, rename_error: str | None = None, rename_form: dict | None = None):
        conn = connect()
        try:
            pos = portfolio.position(conn, item_id)
            if pos is None:
                return render(request, "not_found.html", {}, status_code=404)
            txs = db.list_transactions(conn, item_id)
            prices, price_meta = portfolio.item_daily(conn, item_id, pos.ratio)
            item_lots, lot_info = portfolio.lots(conn, item_id)
            hist_currency = db.get_meta(conn, "history_currency")
            entry = catalog.lookup_many(conn, [pos.item.name]).get(pos.item.name)
            suggestions = []
            if entry is None and pos.item.appid == catalog.CATALOG_APPID and catalog.count(conn):
                suggestions = catalog.did_you_mean(conn, pos.item.name)
            catalog_loaded = catalog.count(conn) > 0
        finally:
            conn.close()
        return render(request, "item.html", {
            "pos": pos, "item": pos.item, "txs": list(reversed(txs)), "prices": prices, "price_meta": price_meta,
            "hist_currency": hist_currency, "lots": {lot.tx_id: lot for lot in item_lots},
            "default_market": lot_info.default_market,
            "error": error, "form": form or {"kind": "buy", "date": db.today(tz)},
            "entry": entry, "suggestions": suggestions, "catalog_loaded": catalog_loaded,
            "rename_error": rename_error, "rename_form": rename_form or {},
        }, status_code=status_code)

    @app.post("/item/{item_id}/rename")
    def rename(request: Request, item_id: int, name: str = Form(""), force: str = Form("")):
        conn = connect()
        try:
            item = db.get_item(conn, item_id)
            if item is None:
                return render(request, "not_found.html", {}, status_code=404)
            try:
                appid, new_name = importer.parse_name(name, item.appid)
            except importer.InputError as err:
                conn.close()
                return item_view(request, item_id, rename_error=str(err), rename_form={"name": name},
                                 status_code=400)
            res = catalog.resolve(conn, new_name, appid)
            if res.name is None and not force:
                conn.close()
                return item_view(request, item_id, rename_error=_unknown_name(new_name, res.suggestions),
                                 rename_form={"name": name, "suggestions": res.suggestions}, status_code=400)
            target = db.rename_item(conn, item_id, res.name or new_name, appid)
        finally:
            conn.close()
        return redirect(f"/item/{target}?msg=renamed")

    @app.post("/item/{item_id}/tx")
    def add_tx(request: Request, item_id: int, kind: str = Form("buy"), quantity: str = Form(""),
               price: str = Form(""), date: str = Form(""), note: str = Form(""), csfloat: str = Form(""),
               steam_ref: str = Form("")):
        form = {"kind": kind, "quantity": quantity, "price": price, "date": date, "note": note, "csfloat": csfloat,
                "steam_ref": steam_ref, "posted": 1}
        conn = connect()
        try:
            if db.get_item(conn, item_id) is None:
                return render(request, "not_found.html", {}, status_code=404)
            try:
                tx = _parse_tx(kind, quantity, price, date, tz)
                ref = _parse_ref(steam_ref)
                existing = [(t.date, t.kind, t.quantity, t.id) for t in db.list_transactions(conn, item_id)]
                if portfolio.oversold(existing + [(tx["day"], tx["kind"], tx["quantity"], 10**9)]):
                    raise importer.InputError("sprzedajesz więcej sztuk, niż masz w tym dniu")
            except importer.InputError as err:
                conn.close()
                return item_view(request, item_id, error=str(err), form=form, status_code=400)
            db.add_transaction(conn, item_id, tx["kind"], tx["quantity"], tx["price"], tx["day"], note=note.strip(),
                               market=_market(tx["kind"], csfloat), steam_ref=ref)
        finally:
            conn.close()
        return redirect(f"/item/{item_id}?msg=tx_added")

    @app.post("/item/{item_id}/market")
    def item_market(item_id: int, market: str = Form("")):
        conn = connect()
        try:
            if market in db.MARKETS and db.get_item(conn, item_id) is not None:
                db.set_item_market(conn, item_id, market)
        finally:
            conn.close()
        return redirect(f"/item/{item_id}?msg=item_market")

    @app.post("/item/{item_id}/refresh")
    def refresh(item_id: int):
        conn = connect()
        try:
            db.request_refresh(conn, item_id)
        finally:
            conn.close()
        return redirect(f"/item/{item_id}?msg=refresh")

    @app.post("/item/{item_id}/delete")
    def delete_item(item_id: int):
        conn = connect()
        try:
            db.remove_item(conn, item_id)
        finally:
            conn.close()
        return redirect("/?msg=item_deleted")

    @app.get("/tx/{tx_id}/edit", response_class=HTMLResponse)
    def edit_tx_page(request: Request, tx_id: int):
        conn = connect()
        try:
            tx = db.get_transaction(conn, tx_id)
            item = db.get_item(conn, tx.item_id) if tx else None
        finally:
            conn.close()
        if tx is None:
            return render(request, "not_found.html", {}, status_code=404)
        conn = connect()
        try:
            market = tx.market or db.default_market(conn)
        finally:
            conn.close()
        form = {"kind": tx.kind, "quantity": str(tx.quantity), "price": format_money(tx.unit_price, currency)
                .replace(" " + symbol, "").replace(" ", ""), "date": tx.date, "note": tx.note or "",
                "csfloat": "1" if market == "csfloat" else "",
                "steam_ref": _fmt_ref(tx.steam_ref)}
        return render(request, "tx_edit.html", {"tx": tx, "item": item, "form": form, "error": None})

    @app.post("/tx/{tx_id}/edit")
    def edit_tx(request: Request, tx_id: int, kind: str = Form("buy"), quantity: str = Form(""),
                price: str = Form(""), date: str = Form(""), note: str = Form(""), csfloat: str = Form(""),
                steam_ref: str = Form("")):
        form = {"kind": kind, "quantity": quantity, "price": price, "date": date, "note": note, "csfloat": csfloat,
                "steam_ref": steam_ref}
        conn = connect()
        try:
            tx = db.get_transaction(conn, tx_id)
            if tx is None:
                return render(request, "not_found.html", {}, status_code=404)
            item = db.get_item(conn, tx.item_id)
            try:
                new = _parse_tx(kind, quantity, price, date, tz)
                ref = _parse_ref(steam_ref)
                others = [(t.date, t.kind, t.quantity, t.id) for t in db.list_transactions(conn, tx.item_id)
                          if t.id != tx_id]
                if portfolio.oversold(others + [(new["day"], new["kind"], new["quantity"], tx_id)]):
                    raise importer.InputError("po tej zmianie sprzedaż przekroczyłaby posiadaną ilość")
            except importer.InputError as err:
                return render(request, "tx_edit.html", {"tx": tx, "item": item, "form": form, "error": str(err)},
                              status_code=400)
            db.update_transaction(conn, tx_id, new["kind"], new["quantity"], new["price"], new["day"], note.strip(),
                                  market=_market(new["kind"], csfloat), steam_ref=ref)
        finally:
            conn.close()
        return redirect(f"/item/{tx.item_id}?msg=tx_updated")

    @app.post("/tx/{tx_id}/delete")
    def delete_tx(request: Request, tx_id: int):
        conn = connect()
        try:
            tx = db.get_transaction(conn, tx_id)
            if tx is None:
                return redirect("/")
            others = [(t.date, t.kind, t.quantity, t.id) for t in db.list_transactions(conn, tx.item_id)
                      if t.id != tx_id]
            if portfolio.oversold(others):
                conn.close()
                return item_view(request, tx.item_id,
                                 error="Nie można usunąć tego zakupu — późniejsza sprzedaż przekroczyłaby "
                                       "posiadaną ilość. Najpierw usuń albo popraw sprzedaż.", status_code=400)
            db.delete_transaction(conn, tx_id)
        finally:
            conn.close()
        return redirect(f"/item/{tx.item_id}?msg=tx_deleted")

    @app.get("/add", response_class=HTMLResponse)
    def add_page(request: Request):
        return render(request, "add.html", {"form": {"date": db.today(tz)}, "error": None})

    @app.post("/add")
    def add(request: Request, name: str = Form(""), quantity: str = Form(""), price: str = Form(""),
            date: str = Form(""), note: str = Form(""), watch: str = Form(""), force: str = Form(""),
            csfloat: str = Form(""), steam_ref: str = Form("")):
        form = {"name": name, "quantity": quantity, "price": price, "date": date, "note": note, "watch": watch,
                "csfloat": csfloat, "steam_ref": steam_ref, "posted": 1}
        conn = connect()
        try:
            try:
                appid, item_name = importer.parse_name(name)
                tx = None if watch else _parse_tx("buy", quantity, price, date, tz)
                ref = None if watch else _parse_ref(steam_ref)
            except importer.InputError as err:
                return render(request, "add.html", {"form": form, "error": str(err)}, status_code=400)
            res = catalog.resolve(conn, item_name, appid)
            if res.name is None and not force:
                form["suggestions"] = res.suggestions
                return render(request, "add.html", {"form": form, "error": _unknown_name(item_name, res.suggestions),
                                                    "unknown": True}, status_code=400)
            item_id = db.ensure_item(conn, res.name or item_name, appid)
            if tx:
                db.add_transaction(conn, item_id, "buy", tx["quantity"], tx["price"], tx["day"], note=note.strip(),
                                   market=_market("buy", csfloat), steam_ref=ref)
        finally:
            conn.close()
        return redirect(f"/item/{item_id}?msg={'watch' if watch else 'added'}")

    @app.get("/import", response_class=HTMLResponse)
    def import_page(request: Request):
        return render(request, "import.html", {"text": "", "errors": [], "result": None, "preview": None})

    @app.post("/import", response_class=HTMLResponse)
    async def import_csv(request: Request, file: UploadFile | None = None, text: str = Form(""),
                         confirm: str = Form(""), force: str = Form("")):
        if file is not None and file.filename:
            raw = await file.read()
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = raw.decode("cp1250")  # CSV z polskiego Excela
        conn = connect()
        try:
            rows, errors = importer.parse_csv(text, db.today(tz))
            if not rows and not errors:
                errors = ["plik jest pusty"]
            errors += importer.resolve_rows(conn, rows, allow_unknown=bool(force))
            if not errors:
                errors += importer.check_rows(conn, rows)
            if errors:
                return render(request, "import.html", {"text": text, "errors": errors, "result": None,
                                                       "preview": None, "force": force}, status_code=400)
            if not confirm:
                return render(request, "import.html", {"text": text, "errors": [], "result": None, "preview": rows,
                                                       "force": force})
            result = importer.apply_rows(conn, rows)
        finally:
            conn.close()
        return render(request, "import.html", {"text": "", "errors": [], "result": result, "preview": None})

    @app.get("/status", response_class=HTMLResponse)
    def status_page(request: Request):
        conn = connect()
        try:
            log_rows = db.recent_log(conn, 80)
            hist = history.counts(conn, db.today(tz))
            sk = skinport.info(conn)
            _, rinfo = portfolio.lots(conn)
        finally:
            conn.close()
        return render(request, "status.html", {"log": log_rows, "config": config, "hist": hist, "sk": sk,
                                               "rinfo": rinfo, "ratio_error": request.query_params.get("err")})

    # ---------- API ----------

    @app.post("/catalog/refresh")
    def catalog_refresh():
        conn = connect()
        try:
            db.set_meta(conn, {"catalog_refresh_requested": 1})
        finally:
            conn.close()
        return redirect("/status?msg=catalog")

    @app.post("/skinport/refresh")
    def skinport_refresh():
        conn = connect()
        try:
            db.set_meta(conn, {"skinport_refresh_requested": 1})
        finally:
            conn.close()
        return redirect("/status?msg=skinport")

    @app.post("/valuation/ratio")
    def set_ratio(ratio: str = Form("")):
        text = ratio.strip().replace(",", ".")
        conn = connect()
        try:
            if not text:
                with conn:
                    conn.execute("DELETE FROM meta WHERE key = ?", (portfolio.MANUAL_RATIO_KEY,))
                    db.bump_revision(conn)  # wykres do przeliczenia
                return redirect("/status?msg=ratio_auto#wycena")
            try:
                value = float(text)
            except ValueError:
                value = 0.0
            if not 0.1 <= value <= 2.0:
                return redirect("/status?err=ratio#wycena")
            db.set_meta(conn, {portfolio.MANUAL_RATIO_KEY: round(value, 4)})
            with conn:
                db.bump_revision(conn)
        finally:
            conn.close()
        return redirect("/status?msg=ratio#wycena")

    @app.post("/valuation/market")
    def set_market(market: str = Form("")):
        conn = connect()
        try:
            if market in db.MARKETS:
                db.set_default_market(conn, market)
        finally:
            conn.close()
        return redirect("/status?msg=market#wycena")

    @app.post("/history/retry")
    def history_retry():
        conn = connect()
        try:
            with conn:
                conn.execute("UPDATE items SET history_next_try = NULL, history_fails = 0 "
                             "WHERE history_status = 'error'")
            db.set_meta(conn, {"worker_history_paused_until": 0})
        finally:
            conn.close()
        return redirect("/status?msg=history")

    @app.get("/api/suggest")
    def api_suggest(q: str = "", limit: int = 12):
        conn = connect()
        try:
            loaded = catalog.count(conn)
            found = catalog.search(conn, q, max(1, min(limit, 30))) if loaded and len(q.strip()) >= 2 else []
        finally:
            conn.close()
        return {"catalog": loaded, "items": [{"name": e.name, "kind": e.kind, "image": thumb(e.image)}
                                             for e in found]}

    @app.get("/export.csv")
    def export():
        conn = connect()
        try:
            text = importer.export_csv(conn)
        finally:
            conn.close()
        filename = f"steam-tracker-{db.today(tz)}.csv"
        return Response(text.encode("utf-8"), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    @app.get("/api/series")
    def api_series():
        conn = connect()
        try:
            return JSONResponse({"currency": currency, "series": series(conn)})
        finally:
            conn.close()

    @app.get("/api/summary")
    def api_summary():
        conn = connect()
        try:
            s = portfolio.summarize(portfolio.positions(conn))
        finally:
            conn.close()
        return {"currency": currency, "value": s.value, "invested": s.invested, "unrealized": s.unrealized,
                "realized": s.realized, "positions": s.positions, "units": s.units,
                "valuation": "skinport" if s.cash_priced else "steam", "steam_value": s.steam_value,
                "priced_skinport": s.cash_priced, "priced_estimate": s.cash_estimated}

    @app.get("/healthz", response_class=PlainTextResponse)
    def healthz():
        return "ok"

    return app


def _unknown_name(name: str, suggestions: list[str]) -> str:
    text = f"Nie ma przedmiotu „{name}” w katalogu Steam."
    if suggestions:
        text += " Może chodziło o jeden z poniższych?"
    else:
        text += " Zacznij pisać nazwę i wybierz ją z podpowiedzi."
    return text


def _market(kind: str, csfloat: str) -> str | None:
    """Checkbox „Kupione na CSFloacie”: zaznaczony = csfloat, odznaczony = steam (sprzedaż: bez rynku)."""
    if kind != "buy":
        return None
    return "csfloat" if csfloat else "steam"


def _parse_ref(text: str) -> int | None:
    """Opcjonalna cena Steama w dniu zakupu (do mnożnika zakupu z CSFloata)."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        return importer.parse_amount(text)
    except importer.InputError:
        raise importer.InputError(f"niepoprawna cena Steama w dniu zakupu: „{text}”")


def _fmt_ref(cents: int | None) -> str:
    return f"{cents // 100},{cents % 100:02d}" if cents else ""


def _parse_tx(kind: str, quantity: str, price: str, day: str, tz: str) -> dict:
    if kind not in ("buy", "sell"):
        raise importer.InputError("nieznany rodzaj transakcji")
    return {
        "kind": kind,
        "quantity": importer.parse_quantity(quantity),
        "price": importer.parse_amount(price),
        "day": importer.parse_day(day, db.today(tz)),
    }
