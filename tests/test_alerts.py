import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

os.environ.setdefault("DATABASE_URL", "sqlite://")

import requests
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main
from app.database import Base, get_db
from app.models import Provider, SyncLog, SyncState
from web_client import logged_in_client

ADDRESS = "https://ntfy.example/secret-topic"
SENT = Mock(ok=True, is_redirect=False)


class AlertTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(engine)
        self.sessions = sessionmaker(bind=engine)
        self.db = self.sessions()
        self.addCleanup(engine.dispose)
        self.addCleanup(self.db.close)
        post = patch.object(main.requests, "post", return_value=SENT)
        self.post = post.start()
        self.addCleanup(post.stop)
        self.db.add(Provider(name="Bank A", provider_type="accounts", access_token="a", refresh_token="r"))
        main.set_setting(self.db, "alert_address", ADDRESS)

    def log(self, status):
        self.db.add(SyncLog(provider_name="Bank A", status=status, error_message="private details"))
        self.db.commit()

    def add_account(self, account_id, days_ago):
        newest = (datetime.utcnow() - timedelta(days=days_ago)).isoformat()
        self.db.add(SyncState(account_id=account_id, provider_name="Bank A", account_name="Private name",
                              last_sync_timestamp=newest))
        self.db.commit()

    def alerts(self):
        """The alerts that one check sends"""
        self.post.reset_mock()
        main.alert_new_problems(self.db)
        return [call.kwargs["data"].decode() for call in self.post.call_args_list]

    def test_failing_bank_is_sent_once_until_it_recovers(self):
        self.log("error")
        self.assertEqual(self.alerts(), ["Bank A did not fully sync.\nOpen the dashboard for details."])
        self.log("partial")
        self.assertEqual(self.alerts(), [])
        self.log("success")
        self.assertEqual(self.alerts(), [])
        self.log("error")
        self.assertEqual(len(self.alerts()), 1)

    def test_quiet_accounts_are_sent_once_without_their_names(self):
        self.add_account("one", 100)
        self.add_account("two", 100)
        self.add_account("busy", 1)
        self.assertEqual(self.alerts(), ["2 accounts have gone quiet at Bank A.\nOpen the dashboard for details."])
        self.assertEqual(self.alerts(), [])
        self.add_account("three", 100)
        self.assertEqual(self.alerts(), ["1 account has gone quiet at Bank A.\nOpen the dashboard for details."])

    def test_unsent_alert_is_tried_again_and_the_address_is_not_logged(self):
        self.log("error")
        failures = (requests.ConnectionError(ADDRESS), Mock(ok=False, is_redirect=False, status_code=403),
                    Mock(ok=True, is_redirect=True))
        for failure in failures:
            self.post.side_effect = [failure]
            with self.assertLogs(main.logger, "WARNING") as logs:
                self.assertEqual(len(self.alerts()), 1)
            self.assertNotIn("secret-topic", "".join(logs.output))
        self.post.side_effect = None
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(self.alerts(), [])

    def test_nothing_is_sent_without_an_address(self):
        main.set_setting(self.db, "alert_address", "")
        self.log("error")
        self.assertEqual(self.alerts(), [])

    def test_sync_sends_alerts_and_survives_a_broken_check(self):
        with (
            patch.object(main, "SessionLocal", self.sessions),
            patch.object(main, "sync_provider_to_firefly", side_effect=RuntimeError("no")),
        ):
            self.assertEqual(main.scheduled_sync(), ["Bank A: no"])
            self.assertEqual(self.post.call_count, 1)
            with patch.object(main, "account_activity", side_effect=RuntimeError("broken")):
                self.assertEqual(main.scheduled_sync(), ["Bank A: no"])
        self.assertFalse(main.sync_lock.locked())

    def test_settings_save_check_and_test_the_address(self):
        main.app.dependency_overrides[get_db] = lambda: self.db
        self.addCleanup(main.app.dependency_overrides.clear)
        client = logged_in_client(self)

        def send(path, address):
            return client.post(f"/api/settings/{path}", json={"alert_address": address}).status_code

        self.assertEqual(send("alerts", " https://ntfy.example/new "), 200)
        self.assertEqual(client.get("/api/settings").json()["alert_address"], "https://ntfy.example/new")
        for wrong in ("ntfy.example/x", "file:///etc/passwd", "https://a b"):
            self.assertEqual(send("alerts", wrong), 422, wrong)
        self.assertEqual(send("test-alert", ADDRESS), 200)
        self.assertEqual(self.post.call_args.args, (ADDRESS,))
        self.post.return_value = Mock(ok=False, is_redirect=False, status_code=404)
        self.assertEqual(send("test-alert", ADDRESS), 502)
        self.assertEqual(send("alerts", ""), 200)
        self.assertFalse(main.get_setting(self.db, "alert_address"))


if __name__ == "__main__":
    unittest.main()
