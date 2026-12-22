"""Historia cen ze Steama (QueryPriceHistory), kursy NBP i uzupełnianie wykresu wstecz."""

import json
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone

from tracker import db, fx, history, portfolio
from tracker.steam import HistoryPoint, HistoryResult, SteamMarket, parse_history
from tracker.worker import Worker, WorkerConfig
from tests.helpers import Clock, FakeMarket, RateLimited, SteamError, TempDB

UTC = timezone.utc


class FakeResponse:
    def __init__(self, status=200, data=None, text=None):
        self.status_code = status
        self._data = data
        self.text = text if text is not None else (json.dumps(data) if data is not None else "")

    def json(self):
        if self._data is None:
            raise ValueError("no json")
        return self._data


class FakeSession:
    def __init__(self, handler):
        self.handler = handler
        self.headers = {}
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, params or {}, headers or {}))
        return self.handler(url, params or {}, headers or {})


def ts(day: str, hour: int = 0) -> int:
    return int(datetime.fromisoformat(day).replace(hour=hour, tzinfo=UTC).timestamp())


def nbp_handler(rates: dict[str, float]):
    """Sztuczne NBP: kurs w dni robocze z tabeli `rates` (dzień -> kurs)."""
    def handler(url, params, headers):
        parts = url.rstrip("/").split("/")
        start, end = parts[-2], parts[-1]
        found = [{"effectiveDate": d, "mid": r} for d, r in sorted(rates.items()) if start <= d <= end]
        if not found:
            return FakeResponse(404, text="404 NotFound - Not Found - Brak danych")
        return FakeResponse(200, {"table": "A", "code": "USD", "rates": found})
    return handler


class ParseTests(unittest.TestCase):
    def test_new_format_inside_wrapper(self):
        data = {"success": 1, "data": {"ecurrency": 1, "prices": [
            {"time": ts("2024-03-02"), "price_median": 0.41, "purchases": 1200},
            {"time": ts("2024-03-01"), "price_median": 0.40, "purchases": 900},
        ]}}
        r = parse_history(data)
        self.assertEqual(r.currency, "USD")
        self.assertEqual([p.time.date().isoformat() for p in r.points], ["2024-03-01", "2024-03-02"])  # posortowane
        self.assertEqual(r.points[1].volume, 1200)

    def test_legacy_format(self):
        r = parse_history({"success": True, "price_prefix": "", "price_suffix": "zł", "prices": [
            ["Nov 27 2013 01: +0", 12.767, "1"], ["Nov 29 2013 01: +0", 12.929, "2"], ["Dec 01 2013 01: +0", 7.777, "1"],
        ]})
        self.assertEqual(len(r.points), 3)
        self.assertEqual(r.points[0].time, datetime(2013, 11, 27, 1, tzinfo=UTC))
        self.assertIsNone(r.currency)

    def test_pln_and_empty(self):
        r = parse_history({"ecurrency": 6, "prices": []})
        self.assertEqual((r.currency, r.points), ("PLN", []))

    def test_request_shape_and_errors(self):
        seen = {}

        def handler(url, params, headers):
            seen.update(url=url, params=params, headers=headers)
            return FakeResponse(200, {"ecurrency": 1, "prices": [{"time": ts("2025-01-01"), "price_median": 2.5,
                                                                   "purchases": 3}]})
        m = SteamMarket(delay=0, jitter=0, session=FakeSession(handler))
        r = m.price_history("★ Karambit | Doppler (Factory New)")
        self.assertEqual(seen["url"], "https://steamcommunity.com/market/actions")
        self.assertEqual(seen["params"]["q"], "QueryPriceHistory")
        self.assertEqual(json.loads(seen["params"]["qp"]), [730, "★ Karambit | Doppler (Factory New)"])
        self.assertEqual(seen["headers"]["x-valve-request-type"], "queryAction")
        self.assertEqual(len(r.points), 1)
        self.assertTrue(r.raw.startswith("{"))

        m = SteamMarket(delay=0, jitter=0, session=FakeSession(lambda *a: FakeResponse(429, text="")))
        with self.assertRaises(RateLimited):
            m.price_history("Clutch Case")
        m = SteamMarket(delay=0, jitter=0, session=FakeSession(lambda *a: FakeResponse(400, [], "[]")))
        with self.assertRaises(SteamError):
            m.price_history("Clutch Case")


class FxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDB()
        self.conn = self.tmp.connect()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_rates_are_cached_and_weekends_use_friday(self):
        rates = {"2024-03-01": 4.00, "2024-03-04": 4.10}  # piątek, poniedziałek
        session = FakeSession(nbp_handler(rates))
        fx.ensure_rates(self.conn, "USD", "2024-03-01", "2024-03-04", session)
        calls = len(session.calls)
        fx.ensure_rates(self.conn, "USD", "2024-03-02", "2024-03-03", session)  # już mamy
        self.assertEqual(len(session.calls), calls)
        conv = fx.Converter(self.conn, "USD", "PLN")
        self.assertEqual(conv.rate("2024-03-02"), 4.00)  # sobota: kurs z piątku
        self.assertEqual(conv.rate("2024-03-04"), 4.10)
        self.assertIsNone(conv.rate("2023-01-01"))  # sprzed pobranego okresu

    def test_long_range_is_split_into_chunks(self):
        session = FakeSession(nbp_handler({"2022-06-01": 4.5, "2023-06-01": 4.2, "2024-06-03": 4.0}))
        fx.ensure_rates(self.conn, "USD", "2022-06-01", "2024-06-30", session)
        self.assertGreaterEqual(len(session.calls), 3)
        for url, _, _ in session.calls:
            start, end = url.rstrip("/").split("/")[-2:]
            self.assertLessEqual((datetime.fromisoformat(end) - datetime.fromisoformat(start)).days, 366)

    def test_cross_rate_and_same_currency(self):
        session = FakeSession(nbp_handler({"2024-03-01": 4.0}))
        fx.ensure_rates(self.conn, "USD", "2024-03-01", "2024-03-01", session)
        with self.conn:
            self.conn.execute("INSERT INTO fx_rates VALUES ('EUR', '2024-03-01', 4.4)")
        self.assertAlmostEqual(fx.Converter(self.conn, "USD", "EUR").rate("2024-03-01"), 4.0 / 4.4)
        self.assertEqual(fx.Converter(self.conn, "PLN", "PLN").rate("2024-03-01"), 1.0)

    def test_errors(self):
        with self.assertRaises(fx.FxError):
            fx.ensure_rates(self.conn, "XYZ", "2024-01-01", "2024-01-02")
        with self.assertRaises(fx.FxError):
            fx.ensure_rates(self.conn, "USD", "2024-01-01", "2024-01-02",
                            FakeSession(lambda *a: FakeResponse(500, text="")))


class SaveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDB()
        self.conn = self.tmp.connect()
        self.item = db.ensure_item(self.conn, "Clutch Case")
        with self.conn:
            self.conn.executemany("INSERT INTO fx_rates VALUES ('USD', ?, ?)",
                                  [("2024-02-28", 4.0), ("2024-03-01", 4.0), ("2024-03-04", 3.9)])
        db.set_meta(self.conn, {"fx_USD_from": "2024-02-01", "fx_USD_to": "2024-03-10"})

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def result(self, points):
        return HistoryResult(currency="USD", ecurrency=1, points=[
            HistoryPoint(datetime.fromisoformat(d).replace(hour=h, tzinfo=UTC), p, v) for d, h, p, v in points])

    def test_converts_and_skips_live_days_and_today(self):
        db.save_price(self.conn, self.item, "PLN", 170, 160, 5, when=datetime(2024, 3, 2, 12, tzinfo=UTC))
        db.save_price(self.conn, self.item, "PLN", 190, 180, 5, when=datetime(2024, 3, 4, 12, tzinfo=UTC))
        self.conn.commit()
        r = self.result([("2024-03-01", 0, 0.40, 100), ("2024-03-02", 0, 0.41, 90), ("2024-03-03", 0, 0.42, 80),
                         ("2024-03-04", 0, 0.50, 70), ("2024-03-05", 0, 0.60, 10)])
        saved = history.save(self.conn, self.item, r, "PLN", "2024-03-01", today="2024-03-06")
        self.assertEqual(saved, 2)  # 02 i 04 mają ceny workera, 05 jest po ostatniej cenie workera
        rows = {r["day"]: r for r in self.conn.execute("SELECT * FROM prices WHERE source = 'history'")}
        self.assertEqual(sorted(rows), ["2024-03-01", "2024-03-03"])
        self.assertEqual(rows["2024-03-01"]["median"], 160)  # 0,40 USD × 4,00
        self.assertEqual(rows["2024-03-03"]["median"], 168)  # niedziela: kurs z piątku
        self.assertIsNone(rows["2024-03-01"]["lowest"])
        self.assertEqual(rows["2024-03-01"]["volume"], 100)
        # bieżąca cena przedmiotu to nadal ta z workera
        self.assertEqual(db.get_item(self.conn, self.item).fetched_at, "2024-03-04T12:00:00+00:00")

    def test_without_worker_prices_saves_until_yesterday(self):
        r = self.result([("2024-03-01", 0, 0.40, 100), ("2024-03-04", 0, 0.50, 70), ("2024-03-05", 0, 0.60, 10)])
        self.assertEqual(history.save(self.conn, self.item, r, "PLN", "2024-03-01", today="2024-03-05"), 2)
        self.assertEqual(db.get_item(self.conn, self.item).median, 195)  # 0,50 × 3,90

    def test_hourly_points_become_one_day(self):
        r = self.result([("2024-03-01", 10, 1.00, 1), ("2024-03-01", 11, 2.00, 10), ("2024-03-01", 12, 3.00, 1)])
        history.save(self.conn, self.item, r, "PLN", "2024-02-01", today="2024-03-05")
        row = self.conn.execute("SELECT median, volume FROM prices WHERE source = 'history'").fetchone()
        self.assertEqual((row["median"], row["volume"]), (800, 12))  # mediana ważona sprzedażą: 2,00 USD

    def test_respects_from_day_and_replaces_old_history(self):
        r = self.result([("2024-02-28", 0, 1.0, 1), ("2024-03-01", 0, 1.0, 1)])
        history.save(self.conn, self.item, r, "PLN", "2024-03-01", today="2024-03-05")
        history.save(self.conn, self.item, r, "PLN", "2024-03-01", today="2024-03-05")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0], 1)

    def test_unknown_currency_is_an_error(self):
        r = HistoryResult(currency=None, ecurrency=None, points=[
            HistoryPoint(datetime(2024, 3, 1, tzinfo=UTC), 1.0, 1)])
        with self.assertRaises(fx.FxError):
            history.save(self.conn, self.item, r, "PLN", "2024-01-01", today="2024-03-05")


class WorkerHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDB()
        self.conn = self.tmp.connect()
        self.clock = Clock(datetime(2026, 12, 12, 9, 0, tzinfo=UTC))
        self.config = WorkerConfig(interval=60, min_age_hours=12, skinport=False)
        self.item = db.ensure_item(self.conn, "Clutch Case")
        db.add_transaction(self.conn, self.item, "buy", 10, 150, "2024-06-15")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def pln_history(self, days=5):
        start = datetime(2024, 6, 10, tzinfo=UTC)
        return HistoryResult(currency="PLN", ecurrency=6, points=[
            HistoryPoint(start + timedelta(days=i), 1.0 + i / 10, 100) for i in range(days)])

    def test_history_comes_after_prices_in_idle_time(self):
        m = FakeMarket()
        m.history_script = [self.pln_history()]
        w = Worker(self.conn, m, self.config, clock=self.clock)
        self.assertEqual(w.step(), 0.0)
        self.assertEqual((len(m.calls), len(m.history_calls)), (1, 0))  # najpierw cena
        wait = w.step()
        self.assertGreater(wait, 0)  # odstęp między zapytaniami obowiązuje też historię
        self.clock.advance(wait)
        w.step()
        self.assertEqual(m.history_calls, ["Clutch Case"])
        days = [r[0] for r in self.conn.execute("SELECT day FROM prices WHERE source = 'history' ORDER BY day")]
        self.assertEqual(days[0], "2024-06-10")  # tydzień przed pierwszym zakupem
        row = self.conn.execute("SELECT history_status, history_from FROM items").fetchone()
        self.assertEqual(row["history_status"], "ok")
        self.assertEqual(row["history_from"], "2024-06-08")
        self.clock.advance(120)
        w.step()
        self.assertEqual(len(m.history_calls), 1)  # raz na przedmiot
        log = db.recent_log(self.conn, 5)
        self.assertEqual(log[0]["outcome"], "history")

        # portfel ma teraz wykres od czerwca 2024
        series = portfolio.daily_series(self.conn, today="2026-12-12")
        self.assertEqual(series[0].day, "2024-06-10")
        june = {p.day: p for p in series}["2024-06-15"]
        self.assertEqual((june.invested, june.value), (1500, 10 * 140))  # cena z 14.06 (1,40 zł) przechodzi dalej

    def test_history_goes_before_routine_refresh(self):
        m = FakeMarket()
        m.history_script = [self.pln_history()]
        w = Worker(self.conn, m, self.config, clock=self.clock)
        now = datetime.fromtimestamp(self.clock.now, tz=UTC)
        db.save_price(self.conn, self.item, "PLN", 160, 150, 5, when=now - timedelta(hours=13))
        with self.conn:
            self.conn.execute("UPDATE items SET last_ok_at = ?", (db.iso(now - timedelta(hours=13)),))
        w.step()
        self.assertEqual((len(m.calls), m.history_calls), (0, ["Clutch Case"]))  # cena 13 h może poczekać
        self.clock.advance(61)
        w.step()
        self.assertEqual(len(m.calls), 1)  # historia pobrana, teraz zwykła cena

    def test_very_old_price_goes_before_history(self):
        m = FakeMarket()
        w = Worker(self.conn, m, self.config, clock=self.clock)
        now = datetime.fromtimestamp(self.clock.now, tz=UTC)
        with self.conn:
            self.conn.execute("UPDATE items SET last_ok_at = ?", (db.iso(now - timedelta(hours=40)),))
        w.step()
        self.assertEqual((len(m.calls), len(m.history_calls)), (1, 0))

    def test_older_purchase_requeues_history(self):
        history.mark(self.conn, self.item, "ok", db.now_utc(), from_day="2024-06-08")
        self.assertEqual(history.pending(self.conn, db.now_utc(), "2026-12-12"), [])
        db.add_transaction(self.conn, self.item, "buy", 1, 100, "2023-01-10")
        items = history.pending(self.conn, db.now_utc(), "2026-12-12")
        self.assertEqual([(p.name, p.from_day) for p in items], [("Clutch Case", "2023-01-03")])

    def test_errors_back_off_and_pause_history(self):
        other = [db.ensure_item(self.conn, f"Case {i}") for i in range(3)]
        m = FakeMarket()
        m.history_script = [SteamError("x")] * 3
        w = Worker(self.conn, m, self.config, clock=self.clock)
        end = self.clock.now + 30 * 60
        while self.clock.now < end:
            self.clock.advance(min(w.step(), 600) + 0.001)
        self.assertEqual(len(m.history_calls), 3)  # po 3 błędach przerwa w historii
        st = self.conn.execute("SELECT history_status, history_next_try FROM items WHERE history_status = 'error'")
        self.assertEqual(len(st.fetchall()), 3)
        self.assertGreater(float(db.get_meta(self.conn, "worker_history_paused_until")), self.clock.now)
        self.assertEqual(len(m.calls), 1 + len(other))  # zwykłe ceny idą dalej

    def test_rate_limit_on_history_pauses_worker(self):
        db.save_price(self.conn, self.item, "PLN", 160, 150, 5)
        db.request_refresh(self.conn)
        with self.conn:
            self.conn.execute("UPDATE items SET force_refresh = 0, last_ok_at = ?", (db.iso(db.now_utc()),))
        m = FakeMarket()
        m.history_script = [RateLimited("429")]
        w = Worker(self.conn, m, self.config, clock=self.clock)
        w.step()
        self.assertEqual(m.history_calls, ["Clutch Case"])
        self.assertGreater(w.state()["paused_until"], self.clock.now)

    def test_no_history_on_steam(self):
        m = FakeMarket()
        w = Worker(self.conn, m, self.config, clock=self.clock)
        with self.conn:
            self.conn.execute("UPDATE items SET last_ok_at = ?", (db.iso(db.now_utc()),))
        w.step()
        row = self.conn.execute("SELECT history_status, history_next_try FROM items").fetchone()
        self.assertEqual(row["history_status"], "none")
        self.assertIsNotNone(row["history_next_try"])

    def test_rename_resets_history(self):
        history.mark(self.conn, self.item, "ok", db.now_utc(), from_day="2024-06-08")
        with self.conn:
            self.conn.execute("INSERT INTO prices (item_id, fetched_at, day, currency, median, source) "
                              "VALUES (?, '2024-06-10T00:00:00+00:00', '2024-06-10', 'PLN', 100, 'history')",
                              (self.item,))
        db.rename_item(self.conn, self.item, "Clutch Case 2")
        row = self.conn.execute("SELECT history_status FROM items").fetchone()
        self.assertIsNone(row["history_status"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0], 0)


class MigrationV4Tests(unittest.TestCase):
    def test_v4_database_gets_market_column(self):
        tmp = TempDB()
        try:
            conn = db.connect(tmp.path)
            item = db.ensure_item(conn, "A")
            db.add_transaction(conn, item, "buy", 1, 100, "2025-01-01")
            conn.execute("ALTER TABLE transactions DROP COLUMN market")
            conn.execute("ALTER TABLE transactions DROP COLUMN funds")
            conn.execute("PRAGMA user_version = 4")
            conn.commit()
            conn.close()
            conn = db.connect(tmp.path)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
            self.assertIsNone(db.list_transactions(conn)[0].market)
            self.assertIsNone(db.list_transactions(conn)[0].funds)
            conn.close()
        finally:
            tmp.cleanup()


class MigrationTests(unittest.TestCase):
    def test_v3_database_gets_new_columns(self):
        tmp = TempDB()
        try:
            tmp.path.parent.mkdir(parents=True, exist_ok=True)
            raw = sqlite3.connect(tmp.path)
            raw.executescript("""
                CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE items (id INTEGER PRIMARY KEY, appid INTEGER NOT NULL DEFAULT 730,
                    market_hash_name TEXT NOT NULL, added_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'ok',
                    last_ok_at TEXT, last_try_at TEXT, next_try_at TEXT, fail_count INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT, force_refresh INTEGER NOT NULL DEFAULT 0, UNIQUE (appid, market_hash_name));
                CREATE TABLE prices (id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL, fetched_at TEXT NOT NULL,
                    day TEXT NOT NULL, currency TEXT NOT NULL, lowest INTEGER, median INTEGER, volume INTEGER);
                INSERT INTO items (id, market_hash_name, added_at) VALUES (1, 'A', '2026-12-13T10:00:00+00:00');
                INSERT INTO prices VALUES (1, 1, '2026-12-13T10:00:00+00:00', '2026-12-13', 'PLN', 110, 100, 5);
                PRAGMA user_version = 3;
            """)
            raw.close()
            conn = db.connect(tmp.path)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
            self.assertEqual(conn.execute("SELECT source FROM prices").fetchone()[0], "live")
            self.assertIsNone(conn.execute("SELECT history_status FROM items").fetchone()[0])
            conn.execute("SELECT * FROM cash_prices").fetchall()
            conn.execute("SELECT * FROM fx_rates").fetchall()
            self.assertEqual(db.get_item(conn, 1).median, 100)
            conn.close()
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
