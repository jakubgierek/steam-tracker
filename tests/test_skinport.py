"""Wycena gotówkowa: ceny Skinporta, szacunek ze Steama i wykres z obiema wycenami."""

import unittest
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from tracker import db, portfolio, skinport
from tracker.web.app import create_app
from tracker.worker import Worker, WorkerConfig
from tests.helpers import Clock, FakeMarket, TempDB
from tests.test_history import FakeResponse, FakeSession

UTC = timezone.utc


def entry(name, d7=(None, 0), d30=(None, 0), d90=(None, 0), version=None):
    def w(pair):
        return {"min": None, "max": None, "avg": None, "median": pair[0], "volume": pair[1]}
    return {"market_hash_name": name, "version": version, "currency": "PLN",
            "last_24_hours": w((None, 0)), "last_7_days": w(d7), "last_30_days": w(d30), "last_90_days": w(d90)}


def filler(n=150):
    return [entry(f"Filler {i}", d7=(1.0, 5)) for i in range(n)]


class QuoteTests(unittest.TestCase):
    def test_window_needs_enough_sales(self):
        q = skinport.quotes([
            entry("A", d7=(10.0, 5), d30=(11.0, 20)),
            entry("B", d7=(10.0, 1), d30=(12.0, 4)),  # 1 sprzedaż w tygodniu to za mało
            entry("C", d90=(9.0, 1)),
            entry("D"),  # bez sprzedaży
        ])
        self.assertEqual((q["A"].price, q["A"].window), (10.0, "7d"))
        self.assertEqual((q["B"].price, q["B"].window), (12.0, "30d"))
        self.assertEqual((q["C"].price, q["C"].window), (9.0, "90d"))
        self.assertNotIn("D", q)

    def test_phases_without_general_entry(self):
        name = "★ Karambit | Doppler (Factory New)"
        q = skinport.quotes([
            entry(name, d7=(3000.0, 10), version="Phase 1"),
            entry(name, d7=(3200.0, 30), version="Phase 2"),
            entry(name, d7=(9000.0, 3), version="Ruby"),
        ])
        self.assertEqual((q[name].price, q[name].volume), (3200.0, 43))  # mediana ważona sprzedażą
        q = skinport.quotes([entry(name, d7=(3100.0, 50)), entry(name, d7=(9000.0, 3), version="Ruby")])
        self.assertEqual(q[name].price, 3100.0)  # wpis ogólny ma pierwszeństwo

    def test_fetch_request_and_errors(self):
        seen = {}

        def handler(url, params, headers):
            seen.update(url=url, params=params, headers=headers)
            return FakeResponse(200, filler() + [entry("Clutch Case", d7=(1.62, 900))])
        q = skinport.fetch("PLN", FakeSession(handler))
        self.assertEqual(seen["params"], {"app_id": 730, "currency": "PLN"})
        self.assertEqual(seen["headers"]["Accept-Encoding"], "br")
        self.assertEqual(q["Clutch Case"].price, 1.62)
        for status, data in ((429, None), (406, None), (200, [entry("A", d7=(1, 5))])):
            with self.assertRaises(skinport.SkinportError):
                skinport.fetch("PLN", FakeSession(lambda *a, s=status, d=data: FakeResponse(s, d, "")))
        with self.assertRaises(skinport.SkinportError):
            skinport.fetch("XYZ", FakeSession(handler))


class ValuationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDB()
        self.conn = self.tmp.connect()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def item(self, name, qty, cost, steam, day="2026-12-01"):
        item_id = db.ensure_item(self.conn, name)
        db.add_transaction(self.conn, item_id, "buy", qty, cost, day)
        if steam is not None:
            db.save_price(self.conn, item_id, "PLN", steam + 10, steam, 50, when=datetime(2026, 12, 13, 10, tzinfo=UTC))
        self.conn.commit()
        return item_id

    def skinport(self, prices, when=datetime(2026, 12, 21, 10, tzinfo=UTC)):
        data = filler() + [entry(n, d7=(p, 10)) for n, p in prices.items()]
        session = FakeSession(lambda *a: FakeResponse(200, data))
        db.set_meta(self.conn, {"skinport_last_attempt": ""})
        rows = []
        q = skinport.fetch("PLN", session)
        for r in self.conn.execute("SELECT id, market_hash_name AS name FROM items"):
            if r["name"] in q:
                rows.append((r["id"], round(q[r["name"]].price * 100), q[r["name"]].volume, q[r["name"]].window))
        db.save_cash_prices(self.conn, rows, "PLN", when)

    def test_cash_price_estimate_and_steam_value(self):
        a = self.item("A", 2, 700, 1000)
        self.item("B", 1, 1500, 2000)
        c = self.item("C", 4, 50, 100)  # brak na Skinporcie
        self.skinport({"A": 7.50, "B": 16.00})
        by = {p.item.id: p for p in portfolio.positions(self.conn)}
        self.assertEqual((by[a].price, by[a].price_source), (750, "skinport"))
        self.assertEqual(by[a].steam_price, 1000)
        self.assertEqual((by[c].price, by[c].price_source), (100, "median"))  # zakup ze Steama: cena Steama
        s = portfolio.summarize(list(by.values()))
        self.assertEqual(s.value, 2 * 750 + 1600 + 4 * 100)
        self.assertEqual(s.steam_value, 2 * 1000 + 2000 + 4 * 100)
        self.assertEqual((s.cash_priced, s.cash_estimated), (2, 0))
        self.assertEqual(s.invested, 1400 + 1500 + 200)

    def test_without_skinport_it_is_steam(self):
        a = self.item("A", 1, 700, 1000)
        p = portfolio.position(self.conn, a)
        self.assertEqual((p.price, p.price_source), (1000, "median"))

    def test_series_scales_steam_history_to_cash(self):
        a = self.item("A", 2, 700, None, day="2026-12-10")
        for i, steam in enumerate([1000, 1100, 1200]):  # 10, 11, 12 grudnia
            db.save_price(self.conn, a, "PLN", None, steam, 5, when=datetime(2026, 12, 10 + i, 10, tzinfo=UTC))
        self.conn.commit()
        self.skinport({"A": 9.00}, when=datetime(2026, 12, 12, 11, tzinfo=UTC))  # 0,75 × Steam z 12.12
        series = {p.day: p for p in portfolio.daily_series(self.conn, today="2026-12-13")}
        self.assertEqual(series["2026-12-10"].value, 2 * 750)  # 1000 × 0,75
        self.assertEqual(series["2026-12-11"].value, 2 * 825)
        self.assertEqual(series["2026-12-12"].value, 2 * 900)  # w dniu Skinporta: jego cena
        self.assertEqual(series["2026-12-13"].value, 2 * 900)  # przechodzi dalej
        self.assertEqual(series["2026-12-12"].steam, 2 * 1200)
        self.assertEqual(series["2026-12-10"].invested, 1400)

        rows, meta = portfolio.item_daily(self.conn, a)
        self.assertEqual([(r["d"], r["c"], r["e"]) for r in rows],
                         [("2026-12-10", 750, 1), ("2026-12-11", 825, 1), ("2026-12-12", 900, 0)])
        self.assertEqual(meta["cash_from"], "2026-12-12")
        self.assertEqual(meta["ratio_kind"], "item")
        self.assertAlmostEqual(meta["ratio"], 0.75)

    def test_refresh_saves_items_and_counts_missing(self):
        self.item("A", 1, 700, 1000)
        self.item("Nieznany", 1, 100, 100)
        session = FakeSession(lambda *a: FakeResponse(200, filler() + [entry("A", d7=(7.5, 10))]))
        self.assertEqual(skinport.refresh(self.conn, "PLN", session), (1, 1))
        info = skinport.info(self.conn)
        self.assertEqual((info["priced"], info["missing"], info["error"]), (1, 1, None))
        self.assertFalse(skinport.needs_refresh(self.conn, 3, 30))
        db.set_meta(self.conn, {"skinport_refresh_requested": 1})
        self.assertFalse(skinport.needs_refresh(self.conn, 3, 30))  # min. 5 minut przerwy (limit Skinporta)
        db.set_meta(self.conn, {"skinport_last_attempt": db.iso(db.now_utc() - timedelta(minutes=6))})
        self.assertTrue(skinport.needs_refresh(self.conn, 3, 30))

    def test_failed_refresh_keeps_old_prices(self):
        self.item("A", 1, 700, 1000)
        self.skinport({"A": 7.5})
        with self.assertRaises(skinport.SkinportError):
            skinport.refresh(self.conn, "PLN", FakeSession(lambda *a: FakeResponse(500, None, "")))
        self.assertEqual(portfolio.positions(self.conn)[0].price, 750)
        self.assertIn("500", skinport.info(self.conn)["error"])

    def test_worker_refreshes_skinport(self):
        self.item("A", 1, 700, 1000)
        session = FakeSession(lambda *a: FakeResponse(200, filler() + [entry("A", d7=(7.5, 10))]))
        w = Worker(self.conn, FakeMarket(), WorkerConfig(history=False), clock=Clock())
        self.assertTrue(w.maybe_refresh_skinport(session))
        self.assertFalse(w.maybe_refresh_skinport(session))  # najwyżej raz na minutę i co kilka godzin
        self.assertEqual(len(session.calls), 1)
        w2 = Worker(self.conn, FakeMarket(), WorkerConfig(history=False, skinport=False), clock=Clock())
        self.assertFalse(w2.maybe_refresh_skinport(session))


class FundsTests(unittest.TestCase):
    """Rynek zakupu: Steam = cena Steama, CSFloat = cena Steama × (cena zakupu / cena Steama z dnia zakupu)."""

    def setUp(self):
        self.tmp = TempDB()
        self.conn = self.tmp.connect()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def steam(self, item_id, day, price, source="history"):
        with self.conn:
            self.conn.execute("INSERT INTO prices (item_id, fetched_at, day, currency, median, source) "
                              "VALUES (?, ?, ?, 'PLN', ?, ?)", (item_id, f"{day}T12:00:00+00:00", day, price, source))

    def item(self, name, now=None):
        item_id = db.ensure_item(self.conn, name)
        if now is not None:
            db.save_price(self.conn, item_id, "PLN", now + 5, now, 10, when=datetime(2026, 12, 20, 10, tzinfo=UTC))
            self.conn.commit()
        return item_id

    def test_high_heat_example(self):
        hh = self.item("Sticker | High Heat", now=227)
        self.steam(hh, "2025-03-10", 252)
        db.add_transaction(self.conn, hh, "buy", 100, 177, "2025-03-10", funds="cash")
        p = portfolio.position(self.conn, hh)
        self.assertAlmostEqual(p.ratio, 177 / 252)
        self.assertEqual((p.price, p.price_source, p.steam_price), (159, "estimate", 227))
        self.assertEqual(p.value, 100 * 159)
        lot = portfolio.lots(self.conn, hh)[0][0]
        self.assertEqual((lot.funds, lot.steam_then), ("cash", 252))

    def test_every_purchase_is_compared_with_steam_of_that_day(self):
        a = self.item("A", now=200)
        self.steam(a, "2025-03-10", 100)
        db.add_transaction(self.conn, a, "buy", 1, 75, "2025-03-10")  # środki Steam (domyślne), też porównany
        p = portfolio.position(self.conn, a)
        self.assertEqual((p.price, p.price_source, p.ratio), (150, "estimate", 0.75))
        b = self.item("B", now=200)
        self.steam(b, "2025-03-10", 100)
        db.add_transaction(self.conn, b, "buy", 1, 100, "2025-03-10", funds="steam")  # po cenie Steama
        self.assertEqual((portfolio.position(self.conn, b).price, portfolio.position(self.conn, b).ratio), (200, None))

    def test_funds_do_not_change_valuation(self):
        a = self.item("A", now=200)
        self.steam(a, "2025-03-10", 100)
        db.add_transaction(self.conn, a, "buy", 2, 50, "2025-03-10", funds="cash")
        db.add_transaction(self.conn, a, "buy", 2, 100, "2025-03-10", funds="steam")
        p = portfolio.position(self.conn, a)
        self.assertAlmostEqual(p.ratio, 0.75)  # (2 × 0,5 + 2 × 1) / 4
        self.assertEqual(p.price, 150)
        self.assertEqual((p.holding.cost_cash, p.holding.cost_steam), (100, 200))
        self.assertEqual(p.funds, ("cash", "steam"))

    def test_fallback_for_lot_without_steam_price(self):
        db.set_default_funds(self.conn, "cash")
        c = self.item("C", now=1000)
        db.add_transaction(self.conn, c, "buy", 1, 500, "2025-03-10")  # brak ceny Steama z tamtego dnia
        w = self.item("W", now=1000)
        db.add_transaction(self.conn, w, "buy", 1, 500, "2025-03-10", funds="steam")  # j.w., ale ze Steama
        for n, paid in (("A", 70), ("B", 80)):
            i = self.item(n, now=100)
            self.steam(i, "2025-03-10", 100)
            db.add_transaction(self.conn, i, "buy", 1, paid, "2025-03-10")
        _, info = portfolio.lots(self.conn)
        self.assertEqual((info.cash_n, info.fallback), (2, None))  # 2 zakupy to za mało na zastępczy
        self.assertEqual(portfolio.position(self.conn, c).price, 1000)  # do czasu historii: cena Steama
        for n, paid in (("D", 75), ("E", 75), ("F", 75)):
            i = self.item(n, now=100)
            self.steam(i, "2025-03-09", 100)  # dzień przed zakupem
            db.add_transaction(self.conn, i, "buy", 1, paid, "2025-03-10")
        lots, info = portfolio.lots(self.conn)
        self.assertAlmostEqual(info.median, 0.75)
        self.assertEqual((info.cash_n, info.cash_total, info.steam_total, info.fallback_kind), (5, 6, 1, "purchases"))
        self.assertEqual(portfolio.position(self.conn, c).price, 750)
        self.assertEqual(portfolio.position(self.conn, w).price, 1000)  # środki Steam bez ceny z tamtego dnia: ×1
        db.set_meta(self.conn, {portfolio.MANUAL_RATIO_KEY: 0.6})
        self.assertEqual(portfolio.position(self.conn, c).price, 600)
        self.assertEqual(portfolio.position(self.conn, self.conn.execute(
            "SELECT id FROM items WHERE market_hash_name = 'A'").fetchone()[0]).price, 70)  # własny mnożnik zostaje

    def test_price_a_few_days_after_purchase_counts(self):
        a = self.item("A", now=200)
        self.steam(a, "2026-12-14", 100)  # worker zaczął pobierać 2 dni po zakupie
        db.add_transaction(self.conn, a, "buy", 1, 70, "2026-12-12", funds="cash")
        self.assertAlmostEqual(portfolio.position(self.conn, a).ratio, 0.7)

    def test_never_above_steam(self):
        a = self.item("A", now=100)
        self.steam(a, "2025-03-10", 100)
        db.add_transaction(self.conn, a, "buy", 1, 130, "2025-03-10", funds="cash")
        p = portfolio.position(self.conn, a)
        self.assertEqual((p.price, p.ratio), (100, None))

    def test_series_uses_lots_bought_so_far(self):
        a = self.item("A")
        for day in ("2025-03-01", "2025-03-02", "2025-03-03", "2025-03-04"):
            self.steam(a, day, 100)
        db.add_transaction(self.conn, a, "buy", 1, 100, "2025-03-01", funds="steam")
        db.add_transaction(self.conn, a, "buy", 1, 50, "2025-03-03", funds="cash")
        series = {x.day: x for x in portfolio.daily_series(self.conn, today="2025-03-04")}
        self.assertEqual(series["2025-03-02"].value, 100)  # tylko pierwszy zakup
        self.assertEqual(series["2025-03-03"].value, 2 * 75)  # mnożnik (1 + 0,5) / 2
        self.assertEqual(series["2025-03-03"].steam, 200)
        self.assertEqual(series["2025-03-03"].invested, 150)
        self.assertEqual((series["2025-03-02"].invested_cash, series["2025-03-02"].invested_steam), (0, 100))
        self.assertEqual((series["2025-03-03"].invested_cash, series["2025-03-03"].invested_steam), (50, 100))

    def test_cash_and_steam_split_with_sales(self):
        a = self.item("A", now=200)
        db.add_transaction(self.conn, a, "buy", 3, 100, "2025-03-01", funds="cash")
        db.add_transaction(self.conn, a, "buy", 1, 100, "2025-03-02", funds="steam")
        db.add_transaction(self.conn, a, "sell", 2, 150, "2025-03-05", funds="steam")  # na portfel Steam
        b = self.item("B", now=200)
        db.add_transaction(self.conn, b, "buy", 1, 333, "2025-03-01", funds="steam")
        db.add_transaction(self.conn, b, "sell", 1, 300, "2025-03-06", funds="cash")  # sprzedane za gotówkę
        p = portfolio.position(self.conn, a)
        h = p.holding
        self.assertEqual((h.cost, h.cost_cash, h.cost_steam), (200, 150, 50))  # koszt zdjęty proporcjonalnie
        self.assertEqual((h.spent_cash, h.spent_steam, h.received_steam, h.realized_steam), (300, 100, 300, 100))
        s = portfolio.summarize(portfolio.positions(self.conn))
        self.assertEqual((s.invested, s.invested_cash, s.invested_steam), (200, 150, 50))
        self.assertEqual((s.spent_cash, s.spent_steam), (300, 433))
        self.assertEqual((s.received_cash, s.received_steam), (300, 300))
        self.assertEqual((s.realized_cash, s.realized_steam, s.realized), (-33, 100, 67))
        series = portfolio.daily_series(self.conn, today="2025-03-07")
        self.assertEqual((series[-1].invested_cash, series[-1].invested_steam), (150, 50))
        self.assertEqual(series[-1].invested_cash + series[-1].invested_steam, series[-1].invested)

    def test_split_never_goes_negative_with_rounding(self):
        h = portfolio.Holding()
        h.apply("buy", 3, 1, "cash")
        h.apply("buy", 3, 2, "steam")
        for _ in range(6):
            h.apply("sell", 1, 1, "cash")
            self.assertGreaterEqual(h.cost_cash, 0)
            self.assertGreaterEqual(h.cost_steam, 0)
            self.assertEqual(h.cost_cash + h.cost_steam, h.cost)
        self.assertEqual((h.qty, h.cost, h.cost_cash, h.cost_steam), (0, 0, 0, 0))

    def test_migration_from_market_to_funds(self):
        import sqlite3
        self.conn.close()
        raw = sqlite3.connect(self.tmp.path)
        raw.execute("INSERT INTO items (appid, market_hash_name, added_at) VALUES (730, 'A', '2025-01-01')")
        item = raw.execute("SELECT id FROM items WHERE market_hash_name = 'A'").fetchone()[0]
        for market, kind in (("csfloat", "buy"), ("steam", "buy"), (None, "buy"), (None, "sell")):
            raw.execute("INSERT INTO transactions (item_id, kind, quantity, unit_price, date, created_at, market) "
                        "VALUES (?, ?, 1, 100, '2025-01-02', '2025-01-02', ?)", (item, kind, market))
        raw.execute("UPDATE transactions SET funds = NULL")
        raw.execute("INSERT INTO meta (key, value) VALUES ('default_market', 'csfloat') "
                    "ON CONFLICT (key) DO UPDATE SET value = excluded.value")
        raw.execute("DELETE FROM meta WHERE key = 'default_funds'")
        raw.execute("PRAGMA user_version = 6")
        raw.commit()
        raw.close()
        self.conn = self.tmp.connect()  # migracja do wersji 7
        self.assertEqual([t.funds for t in db.list_transactions(self.conn)], ["cash", "steam", None, None])
        self.assertEqual(db.default_funds(self.conn), "cash")
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)

    def test_panel_forms_and_csv(self):
        a = self.item("Clutch Case", now=200)
        self.steam(a, "2025-03-10", 100)
        self.conn.close()
        client = TestClient(create_app(self.tmp.path, WorkerConfig()))
        client.post(f"/item/{a}/tx", data={"kind": "buy", "quantity": "2", "price": "0,80", "date": "2025-03-10",
                                            "funds": "cash"})
        client.post(f"/item/{a}/tx", data={"kind": "buy", "quantity": "2", "price": "1,00", "date": "2025-03-10",
                                            "funds": "steam"})
        client.post(f"/item/{a}/tx", data={"kind": "sell", "quantity": "1", "price": "1,50", "date": "2025-03-11",
                                            "funds": "steam"})
        r = client.get(f"/item/{a}")
        self.assertIn("×0,80", r.text)
        self.assertIn(">Gotówka<", r.text)
        self.assertIn(">Steam<", r.text)
        conn = self.tmp.connect()
        self.assertEqual([t.funds for t in db.list_transactions(conn)], ["cash", "steam", "steam"])
        tx = db.list_transactions(conn)[1].id
        conn.close()
        self.assertIn('value="steam" checked', client.get(f"/tx/{tx}/edit").text)
        client.post(f"/tx/{tx}/edit", data={"kind": "buy", "quantity": "2", "price": "1,00", "date": "2025-03-10",
                                            "note": "", "funds": "cash"})
        r = client.post("/valuation/funds", data={"funds": "cash"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        r = client.get("/status")
        self.assertIn("2 za gotówkę, 0 za środki Steam", r.text)
        r = client.get("/")
        self.assertIn("gotówka <b>2,70 zł</b>", r.text)  # 3,60 zł kosztu (wszystko gotówką) − 1/4 przy sprzedaży
        self.assertIn("Steam <b>0,00 zł</b>", r.text)
        text = client.get("/export.csv").text
        self.assertIn("nazwa;ilość;cena;data;typ;środki", text)
        self.assertIn("Clutch Case;2;0,80;2025-03-10;kupno;gotówka", text)
        self.assertIn("Clutch Case;1;1,50;2025-03-11;sprzedaż;steam", text)
        r = client.post("/import", data={"text": "Clutch Case;1;0,90;2025-03-10;;steam\nClutch Case;1;0,70;2025-03-10;;xyz"})
        self.assertIn("nieznane środki", r.text)
        r = client.get("/add")
        self.assertIn('value="cash" checked', r.text)  # domyślne środki: gotówka
        r = client.get("/analysis")
        self.assertIn("Gotówka czy środki Steam", r.text)
        self.conn = self.tmp.connect()

    def test_csv_watch_rule_and_explicit_funds_in_export(self):
        from tracker import importer
        rows, errors = importer.parse_csv(
            "Kilowatt Case;;;;;obserwowany\nRecoil Case;;;;obserwuj\nClutch Case;1;0,50;2025-01-01;;Obserwowany\n"
            "Fracture Case;2;0,40;2025-01-01;;csfloat\nGallery Case;1;3,00;2025-01-01\n"
            "Revolution Case;1;2,00;2025-01-01;;Gotówka\nKilowatt Case;3;1,00;2025-01-01;;portfel steam", "2026-12-21")
        self.assertEqual([(r.name, r.kind, r.funds) for r in rows],
                         [("Kilowatt Case", None, None), ("Recoil Case", None, None),
                          ("Fracture Case", "buy", "cash"), ("Gallery Case", "buy", None),
                          ("Revolution Case", "buy", "cash"), ("Kilowatt Case", "buy", "steam")])
        self.assertEqual(len(errors), 1)
        self.assertIn("obserwowany przedmiot nie ma ilości", errors[0])
        importer.apply_rows(self.conn, rows)
        db.set_default_funds(self.conn, "cash")
        text = importer.export_csv(self.conn)
        self.assertIn("Gallery Case;1;3,00;2025-01-01;kupno;gotówka", text)  # domyślne środki wpisane wprost
        self.assertIn("Recoil Case;;;;;obserwowany", text)
        rows2, errors2 = importer.parse_csv(text, "2026-12-21")
        self.assertEqual(errors2, [])
        self.assertEqual(sorted((r.name, r.kind, r.funds) for r in rows2),
                         sorted([("Fracture Case", "buy", "cash"), ("Gallery Case", "buy", "cash"),
                                 ("Revolution Case", "buy", "cash"), ("Kilowatt Case", "buy", "steam"),
                                 ("Recoil Case", None, None)]))

    def test_item_badges_and_bulk_funds(self):
        a = self.item("A", now=200)
        self.steam(a, "2025-03-10", 100)
        db.add_transaction(self.conn, a, "buy", 1, 70, "2025-03-10", funds="cash")
        db.add_transaction(self.conn, a, "buy", 1, 100, "2025-03-10", funds="steam")
        b = self.item("B", now=200)
        db.add_transaction(self.conn, b, "buy", 1, 70, "2024-01-10", funds="cash")  # bez historii
        by = {p.item.id: p for p in portfolio.positions(self.conn)}
        self.assertEqual((by[a].funds, by[a].pending), (("cash", "steam"), 0))
        self.assertEqual((by[b].funds, by[b].pending), (("cash",), 1))
        self.conn.close()
        client = TestClient(create_app(self.tmp.path, WorkerConfig()))
        r = client.get("/")
        self.assertNotIn("CSFloat", r.text)
        self.assertIn("czeka na historię", r.text)
        r = client.post(f"/item/{a}/funds", data={"funds": "cash"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.conn = self.tmp.connect()
        self.assertEqual({t.funds for t in db.list_transactions(self.conn, a)}, {"cash"})
        self.assertAlmostEqual(portfolio.position(self.conn, a).ratio, 0.85)  # wycena bez zmian

    def test_manual_steam_price_from_purchase_day(self):
        a = self.item("Sticker | X", now=165)
        self.steam(a, "2025-06-01", 372)  # historia mówi 3,72 zł
        tx = db.add_transaction(self.conn, a, "buy", 500, 197, "2025-06-01", funds="cash")
        self.assertAlmostEqual(portfolio.position(self.conn, a).ratio, 197 / 372)
        self.conn.close()
        client = TestClient(create_app(self.tmp.path, WorkerConfig()))
        r = client.get(f"/item/{a}")
        self.assertIn("Steam wtedy: <span class=\"nowrap\">3,72 zł</span>", r.text)
        r = client.post(f"/tx/{tx}/edit", data={"kind": "buy", "quantity": "500", "price": "1,97",
                                                 "date": "2025-06-01", "note": "", "funds": "cash",
                                                 "steam_ref": "2,85"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        r = client.get(f"/item/{a}")
        self.assertIn("Steam wtedy: <span class=\"nowrap\">2,85 zł</span> (ręcznie)", r.text)
        self.assertIn("×0,69", r.text)
        self.assertIn('value="2,85"', client.get(f"/tx/{tx}/edit").text)
        r = client.post(f"/tx/{tx}/edit", data={"kind": "buy", "quantity": "500", "price": "1,97",
                                                 "date": "2025-06-01", "note": "", "funds": "cash", "steam_ref": "abc"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("cena Steama w dniu zakupu", r.text)
        self.conn = self.tmp.connect()
        p = portfolio.position(self.conn, a)
        self.assertAlmostEqual(p.ratio, 197 / 285)
        self.assertEqual(p.price, round(165 * 197 / 285))
        from tracker import importer
        text = importer.export_csv(self.conn)
        self.assertIn("Sticker | X;500;1,97;2025-06-01;kupno;gotówka;2,85", text)
        rows, errors = importer.parse_csv("Sticker | Y;1;1,00;2025-06-01;;csfloat;1,50\nSticker | Z;1;1,00;2025-06-01;;;x",
                                          "2026-12-21")
        self.assertEqual(rows[0].steam_ref, 150)
        self.assertIn("cena Steama w dniu zakupu", errors[0])

    def test_daily_price_is_the_average_of_the_day(self):
        a = self.item("A")
        db.save_price(self.conn, a, "PLN", None, 100, 1, when=datetime(2026, 12, 15, 8, tzinfo=UTC))
        db.save_price(self.conn, a, "PLN", None, 120, 1, when=datetime(2026, 12, 15, 20, tzinfo=UTC))
        self.conn.commit()
        closes = db.daily_closes(self.conn, a)
        self.assertEqual([(c["day"], c["median"]) for c in closes], [("2026-12-15", 110)])

    def test_routes_for_fallback_ratio(self):
        self.conn.close()
        client = TestClient(create_app(self.tmp.path, WorkerConfig()))
        r = client.post("/valuation/ratio", data={"ratio": "5"}, follow_redirects=False)
        self.assertIn("err=ratio", r.headers["location"])
        client.post("/valuation/ratio", data={"ratio": "0,8"})
        self.assertIn("Licz z zakupów", client.get("/status").text)
        client.post("/valuation/ratio", data={"ratio": ""})
        self.assertNotIn("Licz z zakupów", client.get("/status").text)
        self.conn = self.tmp.connect()

    def test_blocked_skinport_retries_once_a_day(self):
        self.item("A", now=200)
        blocked = FakeSession(lambda *a: FakeResponse(403, None, "<html>Cloudflare</html>"))
        with self.assertRaises(skinport.SkinportError) as ctx:
            skinport.refresh(self.conn, "PLN", blocked)
        self.assertTrue(ctx.exception.blocked)
        self.assertTrue(skinport.info(self.conn)["blocked"])
        db.set_meta(self.conn, {"skinport_last_attempt": db.iso(db.now_utc() - timedelta(hours=2))})
        self.assertFalse(skinport.needs_refresh(self.conn, 3, 30))
        db.set_meta(self.conn, {"skinport_last_attempt": db.iso(db.now_utc() - timedelta(hours=25))})
        self.assertTrue(skinport.needs_refresh(self.conn, 3, 30))


class WebTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDB()
        conn = self.tmp.connect()
        a = db.ensure_item(conn, "Clutch Case")
        db.add_transaction(conn, a, "buy", 10, 150, "2024-05-01")
        db.save_price(conn, a, "PLN", 230, 220, 900, when=datetime(2026, 12, 20, 10, tzinfo=UTC))
        with conn:
            conn.execute("INSERT INTO prices (item_id, fetched_at, day, currency, median, volume, source) "
                         "VALUES (?, '2024-05-02T00:00:00+00:00', '2024-05-02', 'PLN', 160, 400, 'history')", (a,))
        db.save_cash_prices(conn, [(a, 170, 800, "7d")], "PLN", datetime(2026, 12, 21, 9, tzinfo=UTC))
        db.set_meta(conn, {"history_currency": "USD"})
        conn.close()
        self.item_id = a
        self.client = TestClient(create_app(self.tmp.path, WorkerConfig()))

    def tearDown(self):
        self.tmp.cleanup()

    def test_dashboard_uses_cash_value(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("17,00 zł", r.text)  # 10 × 1,70
        self.assertIn("Wycena gotówkowa", r.text)
        self.assertIn("na Steamie 22,00 zł", r.text)
        self.assertIn("historii sprzedaży Steama", r.text)
        self.assertIn("przeliczone z USD kursem NBP", r.text)
        data = self.client.get("/api/series").json()["series"]
        self.assertEqual(data[0]["d"], "2024-05-01")
        self.assertEqual(data[-1]["v"], 1700)
        self.assertEqual(data[-1]["s"], 2200)
        summary = self.client.get("/api/summary").json()
        self.assertEqual((summary["value"], summary["steam_value"], summary["valuation"]), (1700, 2200, "skinport"))

    def test_item_page_and_status(self):
        r = self.client.get(f"/item/{self.item_id}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Cena na Steamie", r.text)
        self.assertIn("Skinport, mediana 7d", r.text)
        self.assertIn("historii sprzedaży Steama", r.text)
        r = self.client.get("/status")
        self.assertIn("Wycena i środki", r.text)
        self.assertIn("Historia cen ze Steama", r.text)
        r = self.client.post("/skinport/refresh", follow_redirects=False)
        self.assertEqual(r.status_code, 303)


if __name__ == "__main__":
    unittest.main()
