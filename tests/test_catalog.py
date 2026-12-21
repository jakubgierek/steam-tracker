import json
import tempfile
import unittest
from pathlib import Path

import requests
from fastapi.testclient import TestClient

from tracker import catalog, db, importer
from tracker.web.app import create_app
from tracker.worker import Worker, WorkerConfig
from tests.helpers import Clock, FakeMarket, TempDB

IMG = "https://community.akamai.steamstatic.com/economy/image/abc"

FIXTURE = {
    "skins_not_grouped.json": [
        {"id": "s1", "name": "AK-47 | Redline (Field-Tested)", "market_hash_name": "AK-47 | Redline (Field-Tested)",
         "category": {"name": "Rifles"}, "image": IMG, "description": "x" * 200},
        {"id": "s2", "name": "StatTrak™ AK-47 | Redline (Minimal Wear)",
         "market_hash_name": "StatTrak™ AK-47 | Redline (Minimal Wear)", "category": {"name": "Rifles"}, "image": IMG},
        {"id": "s3", "name": "AWP | Redline (Field-Tested)", "market_hash_name": "AWP | Redline (Field-Tested)",
         "category": {"name": "Sniper Rifles"}, "image": IMG},
        {"id": "s4", "market_hash_name": "★ Karambit | Doppler (Factory New)", "category": {"name": "Knives"},
         "image": IMG},
        {"id": "s5", "market_hash_name": "★ Karambit | Doppler (Factory New)", "category": {"name": "Knives"},
         "image": IMG},  # inna faza, ta sama nazwa
    ],
    "crates.json": [
        {"id": "c1", "market_hash_name": "Clutch Case", "type": "Case", "image": IMG},
        {"id": "c2", "market_hash_name": "Sealed Genesis Terminal", "type": None, "image": IMG},
        {"id": "c3", "name": "Not marketable", "market_hash_name": None},
    ],
    "keys.json": [
        {"id": "k1", "market_hash_name": "Clutch Case Key", "marketable": True},
        {"id": "k2", "market_hash_name": "Old Key", "marketable": False},
    ],
    "tools.json": [{"id": "t1", "name": "Name Tag"}, {"id": "t2", "name": "Storage Unit"}],
}


def write_fixture(directory: Path, extra_items: int = 0) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name, data in FIXTURE.items():
        items = list(data)
        if name == "stickers.json" or (extra_items and name == "skins_not_grouped.json"):
            items += [{"market_hash_name": f"Filler {i}", "category": {"name": "Rifles"}} for i in range(extra_items)]
        (directory / name).write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDB()
        self.conn = self.tmp.connect()
        self.dir = Path(self.tmp.dir.name) / "catalog"
        write_fixture(self.dir)
        catalog.load_from_dir(self.conn, self.dir)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_parse_and_kinds(self):
        names = {r["name"]: r["kind"] for r in self.conn.execute("SELECT name, kind FROM catalog")}
        self.assertEqual(names["Clutch Case"], "Skrzynia")
        self.assertEqual(names["Sealed Genesis Terminal"], "Pojemnik")
        self.assertEqual(names["★ Karambit | Doppler (Factory New)"], "Nóż")
        self.assertEqual(names["Name Tag"], "Narzędzie")
        self.assertNotIn("Storage Unit", names)
        self.assertNotIn("Old Key", names)
        self.assertEqual(len(names), 8)

    def test_search(self):
        def names(q):
            return [e.name for e in catalog.search(self.conn, q)]

        self.assertEqual(names("clutch")[0], "Clutch Case")
        self.assertEqual(names("ak47 redline ft"), ["AK-47 | Redline (Field-Tested)"])
        self.assertEqual(names("st redline mw"), ["StatTrak™ AK-47 | Redline (Minimal Wear)"])
        self.assertEqual(names("karambit fn"), ["★ Karambit | Doppler (Factory New)"])
        self.assertEqual(names("genesis"), ["Sealed Genesis Terminal"])
        self.assertEqual(names("zzz"), [])

    def test_resolve_and_suggestions(self):
        self.assertEqual(catalog.resolve(self.conn, "clutch case").name, "Clutch Case")
        res = catalog.resolve(self.conn, "genesis terminal")
        self.assertIsNone(res.name)
        self.assertEqual(res.suggestions, ["Sealed Genesis Terminal"])
        # inna gra albo pusty katalog: bez sprawdzania
        self.assertEqual(catalog.resolve(self.conn, "Mann Co. Supply Crate Key", 440).name, "Mann Co. Supply Crate Key")

    def test_normalize_merges_duplicates(self):
        lower = db.ensure_item(self.conn, "clutch case")
        proper = db.ensure_item(self.conn, "Clutch Case")
        db.add_transaction(self.conn, lower, "buy", 500, 195, "2026-12-12")
        db.add_transaction(self.conn, proper, "buy", 10, 200, "2026-12-01")
        db.save_price(self.conn, proper, "PLN", 210, 205, 1000)
        self.conn.commit()
        changed = catalog.normalize_items(self.conn)
        self.assertEqual(changed, [("clutch case", "Clutch Case")])
        items = db.list_items(self.conn)
        self.assertEqual([i.name for i in items], ["Clutch Case"])
        self.assertEqual(sum(t.quantity for t in db.list_transactions(self.conn, items[0].id)), 510)
        self.assertEqual(items[0].median, 205)
        self.assertEqual(items[0].force_refresh, 1)

    def test_rename_simple(self):
        item = db.ensure_item(self.conn, "genesis terminal")
        self.conn.execute("UPDATE items SET status = 'not_found', fail_count = 2 WHERE id = ?", (item,))
        self.conn.commit()
        self.assertEqual(db.rename_item(self.conn, item, "Sealed Genesis Terminal"), item)
        row = db.get_item(self.conn, item)
        self.assertEqual((row.name, row.status, row.fail_count), ("Sealed Genesis Terminal", "ok", 0))

    def test_import_resolves_names(self):
        rows, errors = importer.parse_csv("clutch case;5;2\ngenesis terminal;1;1\n", today="2026-12-12")
        self.assertEqual(errors, [])
        errors = importer.resolve_rows(self.conn, rows)
        self.assertEqual(rows[0].name, "Clutch Case")
        self.assertEqual(len(errors), 1)
        self.assertIn("Sealed Genesis Terminal", errors[0])
        self.assertEqual(importer.resolve_rows(self.conn, rows, allow_unknown=True), [])


class FakeResponse:
    def __init__(self, body: bytes, status: int = 200):
        self.body, self.status = body, status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def raise_for_status(self):
        if self.status >= 400:
            raise requests.HTTPError(f"HTTP {self.status}")

    def iter_content(self, size):
        yield self.body


class FakeSession:
    def __init__(self, directory: Path, fail: str | None = None):
        self.directory, self.fail, self.urls = directory, fail, []

    def get(self, url, timeout=None, stream=False):
        self.urls.append(url)
        file = url.rsplit("/", 1)[-1]
        if file == self.fail:
            raise requests.ConnectionError("brak sieci")
        path = self.directory / file
        return FakeResponse(path.read_bytes() if path.exists() else b"", 200 if path.exists() else 404)


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDB()
        self.conn = self.tmp.connect()
        self.dir = Path(tempfile.mkdtemp())
        write_fixture(self.dir, extra_items=1200)
        for file in catalog.FILES:  # brakujące pliki jako puste tablice
            if not (self.dir / file).exists():
                (self.dir / file).write_text("[]", encoding="utf-8")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_refresh_and_failure_keeps_old_catalog(self):
        item = db.ensure_item(self.conn, "clutch case")
        n = catalog.refresh(self.conn, "https://example.test/api/en/", FakeSession(self.dir))
        self.assertGreater(n, 1200)
        self.assertEqual(db.get_item(self.conn, item).name, "Clutch Case")
        with self.assertRaises(catalog.CatalogError):
            catalog.refresh(self.conn, "https://example.test/api/en/", FakeSession(self.dir, fail="crates.json"))
        self.assertEqual(catalog.count(self.conn), n)
        self.assertIn("crates.json", catalog.info(self.conn)["error"])

    def test_too_small_catalog_is_rejected(self):
        small = Path(tempfile.mkdtemp())
        write_fixture(small)
        with self.assertRaises(catalog.CatalogError):
            catalog.download(self.conn, "https://example.test/", FakeSession(small))
        self.assertEqual(catalog.count(self.conn), 0)

    def test_worker_refreshes_empty_catalog_and_on_request(self):
        clock = Clock()
        w = Worker(self.conn, FakeMarket(), WorkerConfig(history=False, skinport=False), clock=clock)
        self.assertTrue(w.maybe_refresh_catalog(FakeSession(self.dir)))
        self.assertFalse(w.maybe_refresh_catalog(FakeSession(self.dir)))  # świeży i sprawdzany max co minutę
        clock.advance(61)
        self.assertFalse(w.maybe_refresh_catalog(FakeSession(self.dir)))  # świeży katalog
        db.set_meta(self.conn, {"catalog_refresh_requested": 1})
        clock.advance(61)
        self.assertTrue(w.maybe_refresh_catalog(FakeSession(self.dir)))
        self.assertEqual(db.get_meta(self.conn, "catalog_refresh_requested"), "0")


class WebCatalogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDB()
        conn = self.tmp.connect()
        directory = Path(self.tmp.dir.name) / "catalog"
        write_fixture(directory)
        catalog.load_from_dir(conn, directory)
        self.bad = db.ensure_item(conn, "genesis terminal")
        db.add_transaction(conn, self.bad, "buy", 1000, 29, "2026-12-12")
        conn.close()
        self.client = TestClient(create_app(self.tmp.path, WorkerConfig()))

    def tearDown(self):
        self.tmp.cleanup()

    def test_suggest(self):
        data = self.client.get("/api/suggest", params={"q": "redline ft"}).json()
        self.assertEqual(data["catalog"], 8)
        self.assertEqual([i["name"] for i in data["items"]],
                         ["AWP | Redline (Field-Tested)", "AK-47 | Redline (Field-Tested)"])
        self.assertTrue(data["items"][0]["image"].endswith("/64fx64f"))
        self.assertEqual(self.client.get("/api/suggest", params={"q": "a"}).json()["items"], [])

    def test_add_normalizes_and_rejects_unknown(self):
        r = self.client.post("/add", data={"name": "clutch case", "quantity": "500", "price": "1,95"},
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        page = self.client.get(r.headers["location"]).text
        self.assertIn("Clutch Case", page)
        r = self.client.post("/add", data={"name": "genesis terminall", "quantity": "1", "price": "1"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("Sealed Genesis Terminal", r.text)
        self.assertIn('name="force"', r.text)
        r = self.client.post("/add", data={"name": "Brand New Case", "quantity": "1", "price": "1", "force": "1"},
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)

    def test_unknown_item_page_offers_rename(self):
        page = self.client.get(f"/item/{self.bad}").text
        self.assertIn("Tej nazwy nie ma w katalogu", page)
        self.assertIn('value="Sealed Genesis Terminal"', page)
        index = self.client.get("/").text
        self.assertIn("? popraw nazwę", index)
        r = self.client.post(f"/item/{self.bad}/rename", data={"name": "Sealed Genesis Terminal"},
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        page = self.client.get(r.headers["location"]).text
        self.assertIn("Zmieniono nazwę", page)
        self.assertNotIn("Tej nazwy nie ma w katalogu", page)
        r = self.client.post(f"/item/{self.bad}/rename", data={"name": "xyz unknown"})
        self.assertEqual(r.status_code, 400)

    def test_status_shows_catalog_and_refresh_request(self):
        self.assertIn("przedmiotów CS2 do podpowiedzi", self.client.get("/status").text)
        r = self.client.post("/catalog/refresh", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        conn = self.tmp.connect()
        self.assertEqual(db.get_meta(conn, "catalog_refresh_requested"), "1")
        conn.close()


if __name__ == "__main__":
    unittest.main()
