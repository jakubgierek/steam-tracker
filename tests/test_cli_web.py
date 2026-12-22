import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from unittest import mock

from fastapi.testclient import TestClient

from tracker import cli, db
from tracker.web.app import create_app
from tracker.worker import WorkerConfig
from tests.helpers import FakeMarket, PriceResult, RateLimited, TempDB


def run_cli(*args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(list(args))
    return code, out.getvalue(), err.getvalue()


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDB()
        self.db = str(self.tmp.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_flow(self):
        code, out, _ = run_cli("--db", self.db, "buy", "AK-47 | Redline (Field-Tested)", "2", "52,10", "--date", "2026-11-03")
        self.assertEqual(code, 0)
        self.assertIn("52,10 zł", out)
        run_cli("--db", self.db, "add", "AK-47 | Redline (Field-Tested)", "1", "60")
        code, out, _ = run_cli("--db", self.db, "sell", "redline", "1", "70,00")
        self.assertEqual(code, 0)
        code, _, err = run_cli("--db", self.db, "sell", "redline", "5", "70,00")
        self.assertEqual(code, 1)
        self.assertIn("więcej", err)

        market = FakeMarket([PriceResult(True, 6000, 5500, 80)])
        with mock.patch.object(cli, "SteamMarket", return_value=market):
            code, out, _ = run_cli("--db", self.db, "update", "--delay", "0")
        self.assertEqual(code, 0)
        self.assertIn("mediana 55,00 zł", out)

        code, out, _ = run_cli("--db", self.db, "show")
        self.assertIn("Zainwestowano", out)
        # 3 kupione za 164,20 -> śr. 54,73; po sprzedaży 1 zostaje koszt 109,47; 2 × 55 = 110 -> +0,53
        self.assertIn("110,00 zł", out)
        self.assertIn("+0,53 zł", out)

        code, out, _ = run_cli("--db", self.db, "tx")
        self.assertEqual(out.count("\n"), 3)

    def test_update_stops_on_429(self):
        run_cli("--db", self.db, "watch", "A")
        run_cli("--db", self.db, "watch", "B")
        market = FakeMarket([RateLimited("429")])
        with mock.patch.object(cli, "SteamMarket", return_value=market):
            code, _, err = run_cli("--db", self.db, "update", "--delay", "0")
            self.assertEqual(code, 2)
            self.assertEqual(len(market.calls), 1)
            code, _, err = run_cli("--db", self.db, "update", "--delay", "0")
            self.assertEqual(code, 2)  # nadal pauza — żadnego zapytania
            self.assertEqual(len(market.calls), 1)

    def test_import_and_backup(self):
        csv_path = self.tmp.path.parent / "zakupy.csv"
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        csv_path.write_text("nazwa;ilość;cena;data\nA;2;1,50;2026-12-01\nB;1;3;01.12.2026\n", encoding="utf-8")
        code, out, _ = run_cli("--db", self.db, "import", str(csv_path))
        self.assertEqual(code, 0)
        self.assertIn("2 transakcji", out)
        code, out, _ = run_cli("--db", self.db, "backup", "--keep", "3")
        self.assertEqual(code, 0)
        self.assertTrue(list((self.tmp.path.parent / "backups").glob("tracker-*.db")))

    def test_remove_needs_yes(self):
        run_cli("--db", self.db, "watch", "Thing")
        code, out, _ = run_cli("--db", self.db, "remove", "thing")
        self.assertEqual(code, 1)
        code, out, _ = run_cli("--db", self.db, "remove", "thing", "--yes")
        self.assertEqual(code, 0)

    def test_currency_is_fixed(self):
        run_cli("--db", self.db, "watch", "A")
        code, _, err = run_cli("--db", self.db, "--currency", "EUR", "show")
        self.assertEqual(code, 1)
        self.assertIn("PLN", err)


class WebTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDB()
        conn = self.tmp.connect()
        a = db.ensure_item(conn, "AK-47 | Redline (Field-Tested)")
        db.add_transaction(conn, a, "buy", 2, 5000, "2026-12-01")
        db.save_price(conn, a, "PLN", 5600, 5500, 80, when=datetime(2026, 12, 10, 12, tzinfo=timezone.utc))
        db.save_price(conn, a, "PLN", 5900, 5800, 75, when=datetime(2026, 12, 11, 12, tzinfo=timezone.utc))
        conn.commit()
        conn.close()
        self.item_id = a
        self.client = TestClient(create_app(self.tmp.path, WorkerConfig()))

    def tearDown(self):
        self.tmp.cleanup()

    def test_dashboard(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("116,00 zł", r.text)  # 2 × 58
        self.assertIn("+16,00 zł", r.text)
        self.assertIn('id="series-data"', r.text)
        self.assertIn("Worker nie działa", r.text)
        data = self.client.get("/api/series").json()
        self.assertEqual(data["series"][0]["d"], "2026-12-01")  # od pierwszego zakupu
        self.assertEqual(data["series"][-1]["v"], 11600)

    def test_analysis_page(self):
        r = self.client.get("/analysis")
        self.assertEqual(r.status_code, 200)
        for text in ("Zysk / strata w czasie", "Zmiana dzienna", "Zakupy w miesiącach", "Podział wg kategorii",
                     "Największe pozycje", "Najlepsze i najgorsze", "Gotówka czy środki Steam", "Gotówka i środki Steam w czasie", 'id="analysis-data"'):
            self.assertIn(text, r.text)
        self.assertIn('href="/analysis"', self.client.get("/").text)

    def test_item_page_and_transactions(self):
        r = self.client.get(f"/item/{self.item_id}")
        self.assertEqual(r.status_code, 200)
        self.assertIn('id="price-data"', r.text)

        r = self.client.post(f"/item/{self.item_id}/tx", data={"kind": "sell", "quantity": "5", "price": "60",
                                                               "date": "2026-12-11"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("więcej sztuk", r.text)

        r = self.client.post(f"/item/{self.item_id}/tx", data={"kind": "sell", "quantity": "1", "price": "60,00",
                                                               "date": "2026-12-11"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        r = self.client.get(f"/item/{self.item_id}?msg=tx_added")
        self.assertIn("Zapisano transakcję", r.text)
        self.assertIn("+10,00 zł", r.text)  # zrealizowany: 60 - 50

        conn = self.tmp.connect()
        buy = [t for t in db.list_transactions(conn, self.item_id) if t.kind == "buy"][0]
        conn.close()
        # usunięcie zakupu, po którym sprzedaż przekroczyłaby stan, jest blokowane
        r = self.client.post(f"/tx/{buy.id}/delete")
        self.assertEqual(r.status_code, 400)
        r = self.client.get(f"/tx/{buy.id}/edit")
        self.assertIn('value="50,00"', r.text)
        r = self.client.post(f"/tx/{buy.id}/edit", data={"kind": "buy", "quantity": "3", "price": "45",
                                                         "date": "2026-12-01"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)

    def test_add_and_import(self):
        r = self.client.post("/add", data={
            "name": "https://steamcommunity.com/market/listings/730/Revolution%20Case",
            "quantity": "10", "price": "4,20", "date": "2026-12-05"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        r = self.client.post("/add", data={"name": "", "quantity": "1", "price": "1"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/add", data={"name": "Kilowatt Case", "watch": "1"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)

        csv_text = "A;2;1,50;2026-12-01\nB;x;1\n"
        r = self.client.post("/import", data={"text": csv_text})
        self.assertEqual(r.status_code, 400)
        self.assertIn("wiersz 2", r.text)
        r = self.client.post("/import", files={"file": ("z.csv", "A;2;1,50;2026-12-01\n".encode("cp1250"))})
        self.assertIn("Importuj", r.text)  # podgląd
        r = self.client.post("/import", data={"text": "A;2;1,50;2026-12-01\n", "confirm": "1"})
        self.assertIn("Zaimportowano 1 transakcji", r.text)
        self.assertEqual(self.client.get("/api/summary").json()["positions"], 3)

    def test_export_download(self):
        r = self.client.get("/export.csv")
        self.assertEqual(r.status_code, 200)
        self.assertIn("attachment", r.headers["content-disposition"])
        self.assertIn("AK-47 | Redline (Field-Tested);2;50,00;2026-12-01;kupno", r.content.decode("utf-8-sig"))

    def test_status_and_cross_site_post(self):
        self.assertEqual(self.client.get("/status").status_code, 200)
        r = self.client.post(f"/item/{self.item_id}/delete", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(r.status_code, 403)
        r = self.client.post(f"/item/{self.item_id}/delete", headers={"Sec-Fetch-Site": "same-origin"},
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(self.client.get(f"/item/{self.item_id}").status_code, 404)


if __name__ == "__main__":
    unittest.main()
