import sqlite3
import unittest
from datetime import datetime, timezone

from tracker import db, importer, portfolio
from tests.helpers import TempDB

UTC = timezone.utc


class HoldingTests(unittest.TestCase):
    def test_average_cost_and_realized(self):
        h = portfolio.Holding()
        h.apply("buy", 2, 1000)  # 2 × 10 zł
        h.apply("buy", 2, 2000)  # 2 × 20 zł -> średnio 15 zł
        self.assertEqual((h.qty, h.cost), (4, 6000))
        h.apply("sell", 1, 2500)  # sprzedaż za 25 zł -> zysk 10 zł
        self.assertEqual((h.qty, h.cost, h.realized), (3, 4500, 1000))
        h.apply("sell", 3, 1000)  # reszta po 10 zł -> strata 15 zł
        self.assertEqual((h.qty, h.cost, h.realized), (0, 0, -500))

    def test_oversold(self):
        txs = [("2026-12-01", "buy", 2, 1), ("2026-12-02", "sell", 1, 2)]
        self.assertIsNone(portfolio.oversold(txs))
        self.assertEqual(portfolio.oversold(txs + [("2026-12-03", "sell", 2, 3)]), "2026-12-03")
        # sprzedaż przed zakupem
        self.assertEqual(portfolio.oversold([("2026-11-30", "sell", 1, 9), ("2026-12-01", "buy", 1, 1)]), "2026-11-30")
        # ten sam dzień: najpierw kupno
        self.assertIsNone(portfolio.oversold([("2026-12-01", "sell", 1, 1), ("2026-12-01", "buy", 1, 2)]))


class PositionsAndSeriesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDB()
        self.conn = self.tmp.connect()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def price(self, item_id, when, median, lowest=None):
        db.save_price(self.conn, item_id, "PLN", lowest, median, 10, when=when)
        self.conn.commit()

    def test_positions_and_summary(self):
        a = db.ensure_item(self.conn, "A")
        b = db.ensure_item(self.conn, "B")
        w = db.ensure_item(self.conn, "Watched")
        db.add_transaction(self.conn, a, "buy", 2, 1500, "2026-12-01")  # po cenie Steama z tamtych dni
        db.add_transaction(self.conn, b, "buy", 1, 5000, "2026-12-01")
        self.price(a, datetime(2026, 12, 2, 10, tzinfo=UTC), 1500, 1600)
        self.price(a, datetime(2026, 12, 3, 10, tzinfo=UTC), None, 1400)  # brak mediany -> najniższa
        items = {p.item.name: p for p in portfolio.positions(self.conn)}
        self.assertEqual(items["A"].price, 1400)
        self.assertEqual(items["A"].price_source, "lowest")
        self.assertEqual(items["A"].unrealized, 2 * 1400 - 3000)
        self.assertIsNone(items["B"].value)  # brak ceny
        self.assertTrue(items["Watched"].watch_only)
        self.assertTrue(items["Watched"].tracked)

        s = portfolio.summarize(list(items.values()))
        self.assertEqual(s.invested, 8000)
        self.assertEqual(s.value, 2800 + 5000)  # B liczony po koszcie
        self.assertEqual(s.unpriced, 1)
        self.assertEqual(s.watch_only, 1)
        self.assertEqual(w, items["Watched"].item.id)

    def test_daily_series(self):
        a = db.ensure_item(self.conn, "A")
        db.add_transaction(self.conn, a, "buy", 2, 1000, "2026-11-20")  # przed pierwszą ceną
        self.price(a, datetime(2026, 12, 1, 8, tzinfo=UTC), 1200)
        self.price(a, datetime(2026, 12, 1, 20, tzinfo=UTC), 1300)  # w dniu: średnia 1250
        b = db.ensure_item(self.conn, "B")
        db.add_transaction(self.conn, b, "buy", 1, 3000, "2026-12-02")  # bez ceny -> po koszcie
        db.add_transaction(self.conn, a, "sell", 1, 2000, "2026-12-03")
        self.price(a, datetime(2026, 12, 4, 9, tzinfo=UTC), 1100)

        series = portfolio.daily_series(self.conn, today="2026-12-05")
        days = [p.day for p in series]
        self.assertEqual(days[0], "2026-11-20")  # od pierwszego zakupu, nie od pierwszej ceny
        self.assertEqual(days[-5:], ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05"])
        self.assertEqual(len(days), 16)
        by_day = {p.day: p for p in series}
        self.assertEqual((by_day["2026-11-20"].value, by_day["2026-11-20"].invested), (2000, 2000))  # bez ceny: koszt
        self.assertEqual((by_day["2026-12-01"].value, by_day["2026-12-01"].invested), (2500, 2000))
        self.assertEqual((by_day["2026-12-02"].value, by_day["2026-12-02"].invested), (2500 + 3000, 5000))
        # sprzedaż 1 szt. po 20 zł, średni koszt 10 zł -> zrealizowane +10 zł
        self.assertEqual(by_day["2026-12-03"].realized, 1000)
        self.assertEqual((by_day["2026-12-03"].value, by_day["2026-12-03"].invested), (1250 + 3000, 1000 + 3000))
        self.assertEqual(by_day["2026-12-05"].value, 1100 + 3000)  # cena przechodzi na kolejne dni

    def test_series_empty_without_prices(self):
        a = db.ensure_item(self.conn, "A")
        db.add_transaction(self.conn, a, "buy", 1, 100, "2026-12-01")
        self.assertEqual(portfolio.daily_series(self.conn, today="2026-12-05"), [])


V1_SCHEMA = """
            CREATE TABLE items (id INTEGER PRIMARY KEY, appid INTEGER NOT NULL DEFAULT 730,
                market_hash_name TEXT NOT NULL, quantity INTEGER NOT NULL CHECK (quantity > 0),
                added_at TEXT NOT NULL, UNIQUE (appid, market_hash_name));
            CREATE TABLE prices (id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                fetched_at TEXT NOT NULL, currency TEXT NOT NULL, lowest INTEGER, median INTEGER, volume INTEGER);
            CREATE INDEX idx_prices_item_time ON prices (item_id, fetched_at);
            INSERT INTO items VALUES (1, 730, 'A', 2, '2026-12-11T22:30:00+00:00');
            INSERT INTO prices VALUES (1, 1, '2026-12-11T22:31:00+00:00', 'PLN', 11623, 11314, 81);
"""


def make_v1(tmp):
    tmp.path.parent.mkdir(parents=True, exist_ok=True)
    old = sqlite3.connect(tmp.path)
    old.executescript(V1_SCHEMA)
    old.close()


class MigrationTests(unittest.TestCase):
    def test_parallel_start_migrates_once(self):
        import threading

        tmp = TempDB()
        make_v1(tmp)
        errors = []

        def open_db():
            try:
                db.connect(tmp.path).close()
            except Exception as err:  # pragma: no cover
                errors.append(err)

        threads = [threading.Thread(target=open_db) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        conn = db.connect(tmp.path)
        self.assertEqual(len(db.list_transactions(conn)), 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0], 1)
        conn.close()
        tmp.cleanup()

    def test_failed_migration_leaves_v1_untouched(self):
        from unittest import mock

        tmp = TempDB()
        make_v1(tmp)
        with mock.patch.object(db, "_create_schema", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                db.connect(tmp.path)
        raw = sqlite3.connect(tmp.path)
        self.assertIn("quantity", [r[1] for r in raw.execute("PRAGMA table_info(items)")])
        self.assertEqual(raw.execute("SELECT COUNT(*) FROM prices").fetchone()[0], 1)
        self.assertEqual(raw.execute("PRAGMA user_version").fetchone()[0], 0)
        raw.close()
        db.connect(tmp.path).close()  # kolejna próba się udaje
        tmp.cleanup()

    def test_v1_database_is_migrated(self):
        tmp = TempDB()
        tmp.path.parent.mkdir(parents=True)
        old = sqlite3.connect(tmp.path)
        old.executescript("""
            CREATE TABLE items (id INTEGER PRIMARY KEY, appid INTEGER NOT NULL DEFAULT 730,
                market_hash_name TEXT NOT NULL, quantity INTEGER NOT NULL CHECK (quantity > 0),
                added_at TEXT NOT NULL, UNIQUE (appid, market_hash_name));
            CREATE TABLE prices (id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                fetched_at TEXT NOT NULL, currency TEXT NOT NULL, lowest INTEGER, median INTEGER, volume INTEGER);
            CREATE INDEX idx_prices_item_time ON prices (item_id, fetched_at);
            INSERT INTO items VALUES (1, 730, 'AK-47 | Redline (Field-Tested)', 2, '2026-12-11T22:30:00+00:00');
            INSERT INTO items VALUES (2, 730, 'Never priced', 5, '2026-12-11T10:00:00+00:00');
            INSERT INTO prices VALUES (1, 1, '2026-12-11T22:31:00+00:00', 'PLN', 11623, 11314, 81);
            INSERT INTO prices VALUES (2, 1, '2026-12-12T09:00:00+00:00', 'PLN', 11800, 11500, 70);
        """)
        old.close()

        conn = db.connect(tmp.path)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
            self.assertTrue((tmp.path.parent / "tracker.db.v1-backup").exists())
            self.assertEqual(db.ensure_currency(conn, None), "PLN")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0], 2)
            # 22:31 UTC 11 grudnia = 23:31 w Polsce -> dzień 11.12; zapis z 12.12 ma dzień 12.12
            days = [r[0] for r in conn.execute("SELECT day FROM prices ORDER BY id")]
            self.assertEqual(days, ["2026-12-11", "2026-12-12"])
            txs = db.list_transactions(conn)
            self.assertEqual([(t.item_id, t.quantity, t.unit_price, t.estimated) for t in txs],
                             [(1, 2, 11314, 1), (2, 5, 0, 1)])
            item = db.get_item(conn, 1)
            self.assertEqual(item.last_ok_at, "2026-12-12T09:00:00+00:00")
            self.assertEqual(item.median, 11500)
            # klucze obce działają po migracji
            db.remove_item(conn, 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0], 0)
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        finally:
            conn.close()
        # drugie otwarcie nic nie psuje
        db.connect(tmp.path).close()
        tmp.cleanup()


class ImporterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDB()
        self.conn = self.tmp.connect()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_parse_and_apply(self):
        text = (
            "﻿nazwa;ilość;cena;data;typ\n"
            "AK-47 | Redline (Field-Tested);2;52,10;2026-11-03\n"
            "https://steamcommunity.com/market/listings/730/Revolution%20Case;50;4,20;03.11.2026\n"
            "AK-47 | Redline (Field-Tested);1;60;2026-12-01;sprzedaż\n"
            "Kilowatt Case\n"
            "\n"
            "# komentarz\n"
        )
        rows, errors = importer.parse_csv(text, today="2026-12-12")
        self.assertEqual(errors, [])
        self.assertEqual(len(rows), 4)
        self.assertEqual((rows[1].name, rows[1].quantity, rows[1].unit_price, rows[1].day),
                         ("Revolution Case", 50, 420, "2026-11-03"))
        self.assertEqual(rows[2].kind, "sell")
        self.assertIsNone(rows[3].kind)
        self.assertEqual(importer.check_rows(self.conn, rows), [])
        res = importer.apply_rows(self.conn, rows)
        self.assertEqual((res.new_items, res.transactions, res.watch_only), (3, 3, 1))

    def test_errors_import_nothing(self):
        text = "A;2;abc;2026-11-03\nB;;5\nC;1;5;2030-01-01\nD;0;5\nE;1;5;;zwrot\nhttps://example.com/x;1;1\n"
        rows, errors = importer.parse_csv(text, today="2026-12-12")
        self.assertEqual(len(errors), 6)
        self.assertTrue(errors[0].startswith("wiersz 1:"))

    def test_oversell_detected(self):
        rows, errors = importer.parse_csv("A;1;5;2026-12-01\nA;2;6;2026-12-02;sprzedaż\n", today="2026-12-12")
        self.assertEqual(errors, [])
        self.assertEqual(len(importer.check_rows(self.conn, rows)), 1)

    def test_export_round_trip(self):
        a = db.ensure_item(self.conn, "AK-47 | Redline (Field-Tested)")
        db.add_transaction(self.conn, a, "buy", 2, 5210, "2026-11-03")
        db.add_transaction(self.conn, a, "sell", 1, 6000, "2026-12-01")
        db.ensure_item(self.conn, "Kilowatt Case")  # obserwowany
        tf2 = db.ensure_item(self.conn, "Mann Co. Supply Crate Key", 440)
        db.add_transaction(self.conn, tf2, "buy", 3, 9, "2026-12-02")
        text = importer.export_csv(self.conn)
        self.assertTrue(text.startswith("\ufeffnazwa;ilość;cena;data;typ"))
        self.assertIn("AK-47 | Redline (Field-Tested);2;52,10;2026-11-03;kupno", text)
        self.assertIn("listings/440/Mann%20Co.%20Supply%20Crate%20Key;3;0,09", text)

        other = TempDB()
        conn2 = other.connect()
        rows, errors = importer.parse_csv(text, today="2026-12-12")
        self.assertEqual(errors, [])
        self.assertEqual(importer.check_rows(conn2, rows), [])
        importer.apply_rows(conn2, rows)

        def snapshot(conn):
            return sorted((p.item.name, p.item.appid, p.qty, p.cost, p.realized, p.watch_only)
                          for p in portfolio.positions(conn))

        self.assertEqual(snapshot(conn2), snapshot(self.conn))
        conn2.close()
        other.cleanup()

    def test_comma_and_tab_delimiters(self):
        rows, errors = importer.parse_csv("A,2,5.50,2026-12-01\n", today="2026-12-12")
        self.assertEqual((errors, rows[0].unit_price), ([], 550))
        rows, errors = importer.parse_csv("A\t2\t5,50\t01.12.2026\n", today="2026-12-12")
        self.assertEqual((errors, rows[0].unit_price, rows[0].day), ([], 550, "2026-12-01"))


if __name__ == "__main__":
    unittest.main()


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDB()
        self.conn = self.tmp.connect()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_build(self):
        from tracker import analysis
        names = [f"Item {i}" for i in range(12)]
        for i, n in enumerate(names):
            item = db.ensure_item(self.conn, n)
            db.add_transaction(self.conn, item, "buy", 1, 1000, f"2026-0{1 + i % 3}-15",
                               funds="cash" if i % 2 else "steam")
            db.save_price(self.conn, item, "PLN", None, 500 + 200 * i, 5, when=datetime(2026, 12, 20, 10, tzinfo=UTC))
        self.conn.commit()
        items = portfolio.positions(self.conn)
        series = [{"d": p.day, "v": p.value, "i": p.invested, "r": p.realized, "s": p.steam}
                  for p in portfolio.daily_series(self.conn, today="2026-12-21")]
        data = analysis.build(self.conn, items, series)
        self.assertEqual(data["categories"][0]["label"], "Inne")  # bez katalogu
        self.assertEqual(len(data["top"]), 11)  # 10 + „Pozostałe”
        self.assertTrue(data["top"][-1]["label"].startswith("Pozostałe"))
        self.assertAlmostEqual(sum(t["share"] for t in data["top"]), 1.0)
        self.assertEqual([m["month"] for m in data["monthly"]][:3], ["2026-01", "2026-02", "2026-03"])
        self.assertEqual(data["monthly"][0]["spent"], 4 * 1000)
        self.assertEqual([(f["key"], f["invested"], f["buys"]) for f in data["funds"]],
                         [("cash", 6000, 6), ("steam", 6000, 6)])
        self.assertEqual((data["monthly"][0]["spent_cash"], data["monthly"][0]["spent_steam"]), (2000, 2000))
        gains = [b["value"] for b in data["best_worst"]]
        self.assertEqual(gains, sorted(gains, reverse=True))
        self.assertEqual(len(data["daily"]), min(90, len(series) - 1))
