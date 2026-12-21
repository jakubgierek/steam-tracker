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
        self.assertAlmostEqual(by[c].ratio, 0.775)  # mediana z 0,75 i 0,80
        self.assertEqual((by[c].price, by[c].price_source), (78, "estimate"))
        s = portfolio.summarize(list(by.values()))
        self.assertEqual(s.value, 2 * 750 + 1600 + 4 * 78)
        self.assertEqual(s.steam_value, 2 * 1000 + 2000 + 4 * 100)
        self.assertEqual((s.cash_priced, s.cash_estimated), (2, 1))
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
        self.assertIn("Ceny gotówkowe (Skinport)", r.text)
        self.assertIn("Historia cen ze Steama", r.text)
        r = self.client.post("/skinport/refresh", follow_redirects=False)
        self.assertEqual(r.status_code, 303)


if __name__ == "__main__":
    unittest.main()
