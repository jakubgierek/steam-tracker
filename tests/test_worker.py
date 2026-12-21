import unittest

from tracker import db
from tracker.worker import RETRY_STEPS, Worker, WorkerConfig, status
from tests.helpers import Clock, FakeMarket, PriceResult, RateLimited, SteamError, TempDB


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDB()
        self.conn = self.tmp.connect()
        self.clock = Clock()
        self.config = WorkerConfig(interval=60, min_age_hours=12, history=False, skinport=False)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def worker(self, market):
        return Worker(self.conn, market, self.config, clock=self.clock)

    def buy(self, name, qty, price):
        item_id = db.ensure_item(self.conn, name)
        db.add_transaction(self.conn, item_id, "buy", qty, price, "2026-12-01")
        return item_id

    def run_steps(self, w, seconds):
        """Symuluje pętlę workera przez `seconds` sekund."""
        end = self.clock.now + seconds
        while self.clock.now < end:
            wait = w.step()
            self.clock.advance(min(max(wait, 0.001), max(end - self.clock.now, 0.001)))

    def test_paces_requests_and_respects_min_age(self):
        for i in range(3):
            self.buy(f"Item {i}", 1, 100)
        m = FakeMarket()
        w = self.worker(m)
        self.run_steps(w, 59)
        self.assertEqual(len(m.calls), 1)  # jedno zapytanie na minutę
        self.run_steps(w, 3 * 60)
        self.assertEqual(len(m.calls), 3)  # każdy przedmiot raz
        self.run_steps(w, 6 * 3600)
        self.assertEqual(len(m.calls), 3)  # przed upływem 12 h nic więcej
        self.run_steps(w, 7 * 3600)
        self.assertEqual(len(m.calls), 6)  # po 12 h drugi obieg
        self.assertEqual(db.get_item(self.conn, 1).median, 900)

    def test_new_items_first_then_expensive_more_often(self):
        cheap = self.buy("Cheap", 1, 10)
        expensive = self.buy("Expensive", 1, 100000)
        m = FakeMarket(default=lambda name: PriceResult(True, 10, 10 if name == "Cheap" else 100000, 1))
        w = self.worker(m)
        self.run_steps(w, 180)
        self.assertEqual(sorted(m.calls), ["Cheap", "Expensive"])
        # pauza, aż obie będą do odświeżenia -> najpierw droższa, mimo że tańsza czeka dłużej
        db.set_meta(self.conn, {"worker_paused_until": self.clock.now + 13 * 3600})
        self.run_steps(w, 13 * 3600 + 130)
        calls_after = m.calls[2:]
        self.assertEqual(calls_after[0], "Expensive")
        self.assertIn("Cheap", calls_after)
        self.assertTrue(cheap and expensive)

    def test_new_item_jumps_the_queue(self):
        for i in range(5):
            self.buy(f"Old {i}", 1, 100)
        m = FakeMarket()
        w = self.worker(m)
        self.run_steps(w, 5 * 60)
        self.clock.advance(13 * 3600)
        self.buy("Fresh", 1, 100)
        self.run_steps(w, 61)
        self.assertEqual(m.calls[5], "Fresh")

    def test_error_retries_after_seconds(self):
        item = self.buy("Flaky", 1, 100)
        m = FakeMarket([SteamError("brak połączenia"), SteamError("brak połączenia")])
        w = self.worker(m)
        self.run_steps(w, 1)
        row = db.get_item(self.conn, item)
        self.assertEqual(row.fail_count, 1)
        self.assertIn("brak połączenia", row.last_error)
        self.run_steps(w, RETRY_STEPS[0] + RETRY_STEPS[1] + 120)
        self.assertEqual(len(m.calls), 3)
        row = db.get_item(self.conn, item)
        self.assertEqual((row.fail_count, row.last_error, row.median), (0, None, 900))

    def test_error_streak_pauses_worker(self):
        for i in range(4):
            self.buy(f"I{i}", 1, 100)
        m = FakeMarket([SteamError("x")] * 10)
        w = self.worker(m)
        self.run_steps(w, 150)
        self.assertEqual(len(m.calls), 3)
        st = w.state()
        self.assertEqual(st["error_streak"], 3)
        self.assertGreater(st["paused_until"], self.clock.now)

    def test_rate_limit_pauses_and_slows_down(self):
        for i in range(3):
            self.buy(f"I{i}", 1, 100)
        m = FakeMarket([PriceResult(True, 1, 1, 1), RateLimited("429")])
        w = self.worker(m)
        self.run_steps(w, 61)  # pierwsze ok, drugie (w trakcie ciągłego pobierania) dostaje 429
        st = w.state()
        self.assertEqual(len(m.calls), 2)
        self.assertAlmostEqual(st["paused_until"] - st["last_request_at"], 15 * 60)
        self.assertAlmostEqual(st["slowdown"], 1.5)
        self.run_steps(w, 14 * 60)
        self.assertEqual(len(m.calls), 2)  # w trakcie pauzy cisza
        self.run_steps(w, 2 * 60)
        self.assertEqual(len(m.calls), 3)
        self.assertEqual(db.get_item(self.conn, 2).median, 900)  # ten sam przedmiot ponowiony
        self.run_steps(w, 25)
        self.assertEqual(len(m.calls), 3)  # wolniej: co 90 s zamiast 60 s
        self.run_steps(w, 10)
        self.assertEqual(len(m.calls), 4)

    def test_second_rate_limit_doubles_pause_and_state_survives_restart(self):
        self.buy("A", 1, 100)
        m = FakeMarket([RateLimited("429"), RateLimited("429")])
        w = self.worker(m)
        self.run_steps(w, 15 * 60 + 2)
        st = w.state()
        self.assertEqual(st["ratelimit_streak"], 2)
        self.assertAlmostEqual(st["paused_until"] - st["last_request_at"], 30 * 60)
        # restart: nowy obiekt czyta pauzę z bazy
        m2 = FakeMarket()
        w2 = self.worker(m2)
        self.run_steps(w2, 20 * 60)
        self.assertEqual(m2.calls, [])

    def test_not_found(self):
        item = self.buy("Bad name", 1, 100)
        m = FakeMarket([PriceResult(found=False)])
        w = self.worker(m)
        self.run_steps(w, 5 * 60)
        row = db.get_item(self.conn, item)
        self.assertEqual(row.status, "not_found")
        self.assertEqual(len(m.calls), 1)
        st = status(self.conn, self.config, now=db.from_iso(db.iso(db.now_utc())))
        self.assertEqual(len(st["errors"]), 1)

    def test_empty_answer_is_not_a_price(self):
        item = self.buy("clutch case", 500, 195)
        m = FakeMarket([PriceResult(found=True), PriceResult(True, 210, 205, 900)])
        w = self.worker(m)
        self.run_steps(w, 5 * 60)
        row = db.get_item(self.conn, item)
        self.assertEqual((row.status, row.last_ok_at, row.median), ("no_data", None, None))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0], 0)
        self.assertEqual(len(m.calls), 1)
        self.run_steps(w, 6 * 3600 + 120)  # ponowna próba po 6 h
        row = db.get_item(self.conn, item)
        self.assertEqual((row.status, row.median), ("ok", 205))

    def test_old_empty_prices_are_removed(self):
        item = self.buy("A", 1, 100)
        db.save_price(self.conn, item, "PLN", None, None, None, when=db.from_iso("2026-12-12T08:00:00+00:00"))
        self.conn.execute("UPDATE items SET last_ok_at = '2026-12-12T08:00:00+00:00'")
        self.conn.commit()
        self.assertEqual(db.remove_empty_prices(self.conn), 1)
        self.assertIsNone(db.get_item(self.conn, item).last_ok_at)  # wraca do kolejki jako „bez ceny”

    def test_closed_positions_are_not_fetched_but_watchlist_is(self):
        sold = self.buy("Sold", 1, 100)
        db.add_transaction(self.conn, sold, "sell", 1, 200, "2026-12-02")
        db.ensure_item(self.conn, "Watched")
        m = FakeMarket()
        w = self.worker(m)
        self.run_steps(w, 5 * 60)
        self.assertEqual(m.calls, ["Watched"])

    def test_force_refresh(self):
        item = self.buy("A", 1, 100)
        m = FakeMarket()
        w = self.worker(m)
        self.run_steps(w, 61)
        db.request_refresh(self.conn, item)
        self.run_steps(w, 61)
        self.assertEqual(m.calls, ["A", "A"])

    def test_estimated_zero_price_filled_from_first_price(self):
        item = db.ensure_item(self.conn, "Old")
        db.add_transaction(self.conn, item, "buy", 3, 0, "2026-12-01", estimated=True)
        w = self.worker(FakeMarket())
        self.run_steps(w, 1)
        tx = db.list_transactions(self.conn, item)[0]
        self.assertEqual((tx.unit_price, tx.estimated), (900, 1))

    def test_rate_limit_after_long_silence_does_not_slow_down(self):
        self.buy("A", 1, 100)
        m = FakeMarket([PriceResult(True, 1, 1, 1), RateLimited("429")])
        w = self.worker(m)
        self.run_steps(w, 61)
        self.clock.advance(12 * 3600)  # 12 h ciszy, potem 429 na pierwszym zapytaniu
        self.run_steps(w, 61)
        st = w.state()
        self.assertEqual(len(m.calls), 2)
        self.assertGreater(st["paused_until"], self.clock.now)
        self.assertAlmostEqual(st["slowdown"], 1.0)

    def test_slowdown_recovers_after_quiet_day_despite_isolated_429(self):
        self.buy("A", 1, 100)
        db.set_meta(self.conn, {"worker_slowdown": 3.375, "worker_slowdown_changed_at": self.clock.now - 25 * 3600,
                                "worker_last_ratelimit_at": self.clock.now - 3600})
        w = self.worker(FakeMarket())
        self.run_steps(w, 1)
        self.assertAlmostEqual(w.state()["slowdown"], 2.25)

    def test_slowdown_recovers_after_quiet_day(self):
        self.buy("A", 1, 100)
        db.set_meta(self.conn, {"worker_slowdown": 2.25, "worker_slowdown_changed_at": self.clock.now,
                                "worker_last_ratelimit_at": self.clock.now})
        self.clock.advance(25 * 3600)
        w = self.worker(FakeMarket())
        self.run_steps(w, 1)
        self.assertAlmostEqual(w.state()["slowdown"], 1.5)

    def test_run_until_idle(self):
        for i in range(3):
            self.buy(f"I{i}", 1, 100)
        cfg = WorkerConfig(interval=0, min_age_hours=1, history=False, skinport=False)
        seen = []
        w = Worker(self.conn, FakeMarket([PriceResult(True, 1, 1, 1), RateLimited("429")]), cfg, clock=self.clock)
        code = w.run_until_idle(lambda pos, outcome: seen.append(outcome))
        self.assertEqual((code, seen), (2, ["ok", "ratelimited"]))


if __name__ == "__main__":
    unittest.main()
