import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import requests

from tracker import cli, db
from tracker.money import format_money, parse_int, parse_price
from tracker.steam import RateLimited, SteamError, SteamMarket


class FakeResponse:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.headers = {}

    def get(self, url, params=None, timeout=None):
        self.calls.append(params)
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def market(responses, sleeps=None):
    session = FakeSession(responses)
    m = SteamMarket(currency="PLN", delay=0, jitter=0, session=session,
                    sleep=(sleeps.append if sleeps is not None else (lambda s: None)))
    return m, session


OK = {"success": True, "lowest_price": "52,10zł", "volume": "1,097", "median_price": "50,80zł"}


class MoneyTests(unittest.TestCase):
    def test_parse_price(self):
        cases = {
            "12,34zł": 1234,
            "0,13zł": 13,
            "1 234,56 zł": 123456,
            "1 234,56zł": 123456,
            "$1,234.56": 123456,
            "$0.05": 5,
            "215,--€": 21500,
            "$1,234": 123400,
            "12.5": 1250,
            "": None,
            None: None,
            "zł": None,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(parse_price(text), expected)

    def test_parse_int(self):
        self.assertEqual(parse_int("1,097"), 1097)
        self.assertEqual(parse_int("35"), 35)
        self.assertIsNone(parse_int(None))

    def test_format_money(self):
        self.assertEqual(format_money(1234), "12,34 zł")
        self.assertEqual(format_money(123456), "1 234,56 zł")
        self.assertEqual(format_money(5), "0,05 zł")
        self.assertEqual(format_money(None), "—")
        self.assertEqual(format_money(1000, "EUR"), "10,00 €")


class SteamTests(unittest.TestCase):
    def test_success(self):
        m, s = market([FakeResponse(200, OK)])
        r = m.price("AK-47 | Redline (Field-Tested)")
        self.assertTrue(r.found)
        self.assertEqual((r.lowest, r.median, r.volume), (5210, 5080, 1097))
        self.assertEqual(s.calls[0]["currency"], 6)  # PLN
        self.assertEqual(s.calls[0]["appid"], 730)

    def test_no_listings(self):
        m, _ = market([FakeResponse(200, {"success": True, "volume": "3"})])
        r = m.price("Rare item")
        self.assertTrue(r.found)
        self.assertIsNone(r.lowest)
        self.assertEqual(r.volume, 3)

    def test_unknown_name(self):
        m, _ = market([FakeResponse(500, {"success": False})])
        self.assertFalse(m.price("Bad name").found)

    def test_rate_limited_stops_immediately(self):
        m, s = market([FakeResponse(429), FakeResponse(200, OK)])
        with self.assertRaises(RateLimited):
            m.price("X")
        self.assertEqual(len(s.calls), 1)

    def test_retries_server_errors_then_succeeds(self):
        sleeps = []
        m, s = market([FakeResponse(502), requests.ConnectionError("x"), FakeResponse(200, OK)], sleeps)
        self.assertTrue(m.price("X").found)
        self.assertEqual(len(s.calls), 3)
        self.assertIn(5, sleeps)

    def test_gives_up_after_retries(self):
        m, _ = market([FakeResponse(502)] * 3)
        with self.assertRaises(SteamError):
            m.price("X")

    def test_waits_between_requests(self):
        sleeps = []
        session = FakeSession([FakeResponse(200, OK), FakeResponse(200, OK)])
        m = SteamMarket(delay=4, jitter=0, session=session, sleep=sleeps.append)
        m.price("A")
        m.price("B")
        self.assertEqual(len(sleeps), 1)
        self.assertGreater(sleeps[0], 3.5)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "t.db")

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, argv, responses):
        session = FakeSession(responses)
        factory = lambda: SteamMarket(delay=0, jitter=0, session=session, sleep=lambda s: None)
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["--db", self.db_path, *argv], market_factory=factory)
        return code, out.getvalue(), session

    def test_full_flow(self):
        code, out, _ = self.run_cli(["add", "AK-47 | Redline (Field-Tested)", "2"], [FakeResponse(200, OK)])
        self.assertEqual(code, 0)
        self.assertIn("masz 2 szt.", out)

        code, out, _ = self.run_cli(["add", "AK-47 | Redline (Field-Tested)", "1"], [FakeResponse(200, OK)])
        self.assertIn("masz 3 szt.", out)

        code, out, _ = self.run_cli(["add", "Bad name", "1"], [FakeResponse(500, {"success": False})])
        self.assertEqual(code, 1)
        self.assertIn("Steam nie zna", out)

        code, out, _ = self.run_cli(["show"], [])
        self.assertIn("156,30 zł", out)  # 3 x 52,10 zł
        self.assertNotIn("Bad name", out)

        # świeże ceny nie są pobierane ponownie
        code, out, session = self.run_cli(["update"], [])
        self.assertEqual(len(session.calls), 0)
        self.assertIn("świeże", out)

        code, out, session = self.run_cli(["update", "--force"], [FakeResponse(200, dict(OK, lowest_price="60,00zł"))])
        self.assertEqual(len(session.calls), 1)
        self.assertIn("180,00 zł", out)

        code, out, _ = self.run_cli(["history", "redline"], [])
        self.assertIn("60,00 zł", out)
        self.assertIn("52,10 zł", out)

        code, out, _ = self.run_cli(["set", "redline", "1"], [])
        code, out, _ = self.run_cli(["show"], [])
        self.assertIn("60,00 zł", out)

        code, out, _ = self.run_cli(["remove", "redline"], [])
        self.assertIn("Usunięto", out)
        code, out, _ = self.run_cli(["show"], [])
        self.assertIn("Lista jest pusta", out)

    def test_update_stops_on_429(self):
        for name in ("Item A", "Item B", "Item C"):
            self.run_cli(["add", name, "--no-check"], [])
        code, out, session = self.run_cli(
            ["update"], [FakeResponse(200, OK), FakeResponse(429), FakeResponse(200, OK)]
        )
        self.assertEqual(code, 2)
        self.assertEqual(len(session.calls), 2)
        self.assertIn("Przerywam", out)

        conn = db.connect(self.db_path)
        priced = [i for i in db.list_items(conn) if i.lowest is not None]
        conn.close()
        self.assertEqual(len(priced), 1)

    def test_ambiguous_name(self):
        self.run_cli(["add", "AK-47 | Redline (Field-Tested)", "--no-check"], [])
        self.run_cli(["add", "AK-47 | Redline (Minimal Wear)", "--no-check"], [])
        code, out, _ = self.run_cli(["remove", "redline"], [])
        self.assertEqual(code, 1)
        self.assertIn("Pasuje kilka", out)


if __name__ == "__main__":
    unittest.main()
