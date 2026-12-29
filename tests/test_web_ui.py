import os
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import patch

os.environ.setdefault("DATABASE_URL", "sqlite://")

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main
from app.database import Base, get_db
from app.models import ImportedTransaction, Provider, SyncLog, SyncState


class WebUiTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.addCleanup(engine.dispose)
        self.addCleanup(self.db.close)
        main.app.dependency_overrides[get_db] = lambda: self.db
        self.addCleanup(main.app.dependency_overrides.clear)
        firefly = patch.object(main, "firefly_service")
        self.firefly = firefly.start()
        self.firefly.test_connection.return_value = True
        self.addCleanup(firefly.stop)
        self.client = TestClient(main.app)

    def add_provider(self, name, **fields):
        self.db.add(Provider(name=name, provider_type="accounts", access_token="a", refresh_token="r", **fields))
        self.db.commit()

    def add_log(self, name, status, count=0, days_ago=0):
        self.db.add(SyncLog(provider_name=name, status=status, transactions_synced=count,
                            timestamp=datetime.utcnow() - timedelta(days=days_ago)))
        self.db.commit()

    def test_pages_and_static_files_load(self):
        for path in ("/", "/sent", "/settings", "/static/app.css", "/static/app.js"):
            self.assertEqual(self.client.get(path).status_code, 200, path)

    def test_provider_name_cannot_become_code(self):
        self.add_provider("x');alert(1);//\"><script>alert(2)</script>")

        page = self.client.get("/").text

        self.assertNotIn("<script>alert", page)
        self.assertNotIn("onclick", page)

    def test_headline_names_the_provider_whose_latest_sync_failed(self):
        self.add_provider("Bank A")
        self.add_provider("Bank B")
        self.add_log("Bank A", "error", days_ago=1)
        self.add_log("Bank A", "success")
        self.add_log("Bank B", "partial")

        self.assertEqual(main.failing_providers(self.db, self.db.query(Provider).all()), ["Bank B"])
        self.assertIn("Bank B did not fully sync", self.client.get("/").text)

    def test_history_totals_each_day_and_leaves_out_older_ones(self):
        self.add_log("Bank A", "success", 3)
        self.add_log("Bank B", "partial", 2)
        self.add_log("Bank A", "success", 9, days_ago=40)

        history = main.import_history(self.db)

        self.assertEqual(len(history), 30)
        self.assertEqual((history[-1]["count"], history[-1]["failures"]), (5, 1))
        self.assertEqual(sum(day["count"] for day in history), 5)

    def add_import(self, external_id, sent=None, account="tl-1", **fields):
        record = ImportedTransaction(provider_name="Bank A", account_id=account, external_id=external_id,
                                     transaction_details=sent, **{"status": "imported", **fields})
        self.db.add(record)
        self.db.commit()
        return record

    def add_account(self, newest, dates=(), provider="Bank A"):
        self.db.add(SyncState(account_id="tl-1", provider_name=provider, account_name="Daily", last_sync_timestamp=newest))
        for day in dates:
            self.add_import(f"tx-{day}", {"date": f"{day}T10:00:00Z"})
        self.db.commit()

    def quiet_on(self, day):
        return main.account_activity(self.db, date.fromisoformat(day))["tl-1"]["quiet"]

    def test_daily_account_is_quiet_after_a_week(self):
        self.add_provider("Bank A")
        self.add_account("2026-12-05T00:00:00Z", ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-05"])

        self.assertFalse(self.quiet_on("2026-12-12"))
        self.assertTrue(self.quiet_on("2026-12-13"))

    def test_monthly_account_is_not_quiet_between_payments(self):
        self.add_provider("Bank A")
        self.add_account("2026-12-01T00:00:00Z", ["2026-09-01", "2026-10-01", "2026-11-01", "2026-12-01"])

        self.assertFalse(self.quiet_on("2027-01-15"))
        self.assertTrue(self.quiet_on("2027-01-16"))

    def test_account_of_a_paused_provider_is_never_quiet(self):
        self.add_provider("Bank A", enabled=False)
        self.add_account("2020-01-01T00:00:00Z")

        self.assertFalse(self.quiet_on("2026-12-13"))

    def test_dashboard_warns_about_a_quiet_account(self):
        self.add_provider("Bank A")
        self.add_account("2020-01-01T00:00:00Z")
        self.add_log("Bank A", "success")

        page = self.client.get("/").text

        self.assertIn("1 account has gone quiet", page)
        self.assertIn("Quiet for", page)

    def test_sent_page_filters_escapes_and_pages(self):
        self.add_import("bad", {"description": "<script>x</script>", "amount": "5"}, outcome="deleted_by_rule")
        self.add_import("old")
        for i in range(50):
            self.add_import(f"n{i}", {"description": f"Shop {i}", "amount": "1"}, account="tl-2", outcome="created")

        self.assertIn("Page 1 of 2, 52 transactions", self.client.get("/sent").text)
        deleted = self.client.get("/sent?account=tl-1&result=deleted_by_rule").text
        self.assertIn("&lt;script&gt;x", deleted)
        self.assertNotIn("<script>x", deleted)
        self.assertNotIn("Shop", deleted)
        self.assertIn("Details not saved", self.client.get("/sent?account=tl-1").text)
        self.assertIn("Nothing matches", self.client.get("/sent?result=nonsense").text)

    def test_compare_shows_what_rules_changed(self):
        sent = {"type": "withdrawal", "date": "2026-12-01T10:00:00Z", "amount": "5.0", "currency_code": "GBP",
                "description": "Shop", "tags": ["PURCHASE"]}
        record = self.add_import("tx", sent, firefly_transaction_id="9")
        self.firefly.get_transaction.return_value = {"id": "9", "attributes": {"transactions": [
            {**sent, "external_id": "tx", "amount": "5.000000000000", "category_name": "GROCERIES"}]}}

        result = self.client.get(f"/api/imported-transactions/{record.id}/compare").json()

        fields = {field["name"]: (field["sent"], field["stored"]) for field in result["fields"]}
        self.assertEqual(fields["Amount"], ("5.00 GBP", "5.00 GBP"))
        self.assertEqual(fields["Category"], ("", "GROCERIES"))

    def test_compare_reports_missing_transactions_and_failures(self):
        record = self.add_import("tx", outcome="deleted_by_rule", firefly_account_id="42")
        url = f"/api/imported-transactions/{record.id}/compare"
        self.firefly.find_transaction.return_value = None

        self.assertFalse(self.client.get(url).json()["in_firefly"])
        self.firefly.find_transaction.assert_called_with("tx", "42")
        self.firefly.find_transaction.side_effect = main.requests.ConnectionError("secret address")
        self.assertEqual(self.client.get(url).status_code, 502)
        self.assertNotIn("secret", self.client.get(url).text)
        self.assertEqual(self.client.get("/api/imported-transactions/999/compare").status_code, 404)

    def save_firefly(self, url, token):
        return self.client.post("/api/settings/firefly", json={"firefly_url": url, "firefly_token": token})

    def test_empty_token_keeps_the_saved_one_for_the_same_address(self):
        self.save_firefly("http://firefly", "secret")

        self.assertEqual(self.save_firefly("http://firefly/", "").status_code, 200)
        self.assertEqual(main.get_setting(self.db, "firefly_token"), "secret")

    def test_saved_token_is_never_used_for_a_new_address(self):
        self.save_firefly("http://firefly", "secret")

        self.assertEqual(self.save_firefly("http://elsewhere", "").status_code, 400)
        self.assertEqual(main.get_setting(self.db, "firefly_url"), "http://firefly")
        with patch.object(main.requests, "get") as get:
            self.client.post("/api/settings/test-firefly", json={"firefly_url": "http://elsewhere", "firefly_token": ""})
        get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
