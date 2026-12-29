import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

os.environ.setdefault("DATABASE_URL", "sqlite://")

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main
from app.database import Base, get_db
from app.models import Provider, SyncLog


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
        for path in ("/", "/settings", "/static/app.css", "/static/app.js"):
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
