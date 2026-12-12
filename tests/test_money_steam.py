import unittest

import requests

from tracker.money import format_money, parse_int, parse_price
from tracker.steam import RateLimited, SteamError, SteamMarket, parse_market_url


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

    def test_parse_market_url(self):
        url = "https://steamcommunity.com/market/listings/730/AK-47%20%7C%20Redline%20%28Field-Tested%29?l=polish"
        self.assertEqual(parse_market_url(url), (730, "AK-47 | Redline (Field-Tested)"))
        self.assertEqual(parse_market_url("https://steamcommunity.com/market/listings/440/Mann%20Co.%20Supply%20Crate%20Key/"),
                         (440, "Mann Co. Supply Crate Key"))
        self.assertIsNone(parse_market_url("AK-47 | Redline (Field-Tested)"))


if __name__ == "__main__":
    unittest.main()
