import os
import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("DATABASE_URL", "sqlite://")

import requests
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main
from app.database import Base, init_db
from app.models import ImportedTransaction, Provider, SyncLog, SyncState
from app.services.firefly import FireflyService
from app.services.truelayer import AccountSyncError, TrueLayerService


def firefly_response(status_code, body=None, text=""):
    response = Mock(status_code=status_code, text=text)
    response.json.return_value = body or {}
    if status_code >= 400:
        response.raise_for_status.side_effect = requests.HTTPError(str(status_code))
    return response


def search_result(external_id="tx-1", source_id="42", destination_id="7"):
    return firefly_response(200, {"data": [{
        "id": "99",
        "attributes": {"transactions": [{
            "external_id": external_id,
            "source_id": source_id,
            "destination_id": destination_id,
        }]},
    }]})


CREATED = firefly_response(200, {"data": {"id": "99"}})
NOT_FOUND = firefly_response(200, {"data": []})
DELETED_BY_RULE = firefly_response(500, text=(
    '{"message":"Internal Firefly III Exception: 200032: Cannot find transaction. '
    'Possibly, a rule deleted this transaction after its creation."}'
))


class DatabaseTestCase(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        Base.metadata.create_all(self.engine)
        self.session_factory = sessionmaker(bind=self.engine)
        self.db = self.session_factory()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()


class ImportOutcomeTests(DatabaseTestCase):
    def run_import(self, post, get=NOT_FOUND, ids=("tx-1",), provider="Bank"):
        transactions = [
            {"external_id": i, "type": "withdrawal", "source_id": "42", "amount": "1"} for i in ids
        ]
        with (
            patch("app.services.firefly.requests.post", side_effect=post) as self.post,
            patch("app.services.firefly.requests.get", side_effect=[get] * len(ids)),
        ):
            return FireflyService().import_transactions(transactions, provider, "tl-1", self.db)

    def record(self):
        return self.db.query(ImportedTransaction).filter_by(external_id="tx-1").one()

    def test_created_import_stores_firefly_ids(self):
        self.run_import([CREATED])

        self.assertEqual(self.record().firefly_transaction_id, "99")
        self.assertEqual(self.record().firefly_account_id, "42")
        self.assertEqual(self.record().outcome, "created")
        self.assertEqual(self.record().transaction_details["external_id"], "tx-1")

    def test_transaction_deleted_by_a_rule_counts_as_handled(self):
        result = self.run_import([DELETED_BY_RULE])

        self.assertEqual((result["errors"], result["deleted_by_rule"]), (0, 1))
        self.assertEqual(self.record().outcome, "deleted_by_rule")
        self.assertEqual(self.record().status, "imported")

    def test_other_server_errors_stay_unresolved_with_their_message(self):
        result = self.run_import([firefly_response(500, text="Database is down")])

        self.assertEqual(result["errors"], 1)
        self.assertEqual(self.record().status, "processing")
        self.assertEqual(main.list_unresolved_transactions(self.db)[0]["error_message"], "Database is down")

    def test_timeout_stops_the_batch_and_next_sync_finds_the_transaction(self):
        result = self.run_import([requests.ReadTimeout("too slow")], ids=("tx-1", "tx-2"))

        self.assertEqual(result["errors"], 1)
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(self.record().status, "processing")
        self.assertIn("too slow", self.record().error_message)

        result = self.run_import([], get=search_result())

        self.assertEqual((result["errors"], result["duplicates"]), (0, 1))
        self.assertEqual(self.record().status, "imported")
        self.assertIsNone(self.record().error_message)
        self.post.assert_not_called()

    def test_renamed_provider_does_not_import_again(self):
        self.run_import([CREATED])
        result = self.run_import([], get=search_result(), provider="Renamed Bank")

        self.assertEqual(result["duplicates"], 1)
        self.post.assert_not_called()

    def test_lookup_ignores_other_accounts_and_other_ids(self):
        for found in (search_result(source_id="1", destination_id="2"), search_result(external_id="tx-10")):
            with patch("app.services.firefly.requests.get", return_value=found):
                self.assertIsNone(FireflyService().find_transaction_id("tx-1", "42"))

    def test_failed_lookup_does_not_block_a_new_import(self):
        result = self.run_import([CREATED], get=firefly_response(500))

        self.assertEqual(result["created"], 1)


class ProviderSyncTests(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.provider = Provider(
            name="Bank", provider_type="accounts", access_token="a", refresh_token="r"
        )
        self.db.add(self.provider)
        self.db.commit()

        service = TrueLayerService()
        service.get_valid_token = Mock(return_value="a")
        service.get_accounts = Mock(return_value=[
            {"account_id": "bad", "display_name": "Bad"},
            {"account_id": "good", "display_name": "Good"},
        ])
        service.get_transactions = Mock(return_value=[
            {"transaction_id": "tx", "timestamp": "2026-07-02T10:00:00Z"}
        ])
        self.service = service

    @staticmethod
    def import_account(account_id, _name, _transactions):
        if account_id == "bad":
            return {"created": 2, "errors": 1, "unresolved": 1}
        return {"created": 3, "errors": 0}

    def test_failing_account_does_not_block_later_accounts(self):
        with self.assertRaises(AccountSyncError) as raised:
            self.service.sync_provider(self.db, self.provider, self.import_account)

        self.assertEqual(raised.exception.summary["accounts_processed"], 1)
        self.assertEqual(raised.exception.summary["transactions_synced"], 5)
        state = self.db.query(SyncState).one()
        self.assertEqual((state.account_id, state.last_sync_timestamp), ("good", "2026-07-02T10:00:00Z"))

    def test_zero_amount_transactions_are_skipped_and_the_account_completes(self):
        def transaction(tx_id, amount, day):
            return {"transaction_id": tx_id, "amount": amount, "transaction_type": "DEBIT",
                    "timestamp": f"2026-07-0{day}T10:00:00Z"}

        firefly = FireflyService()
        self.service.get_accounts = Mock(return_value=[{"account_id": "joint", "display_name": "Joint"}])
        self.service.get_transactions = Mock(return_value=[
            transaction("paid", -5.0, 1), transaction("check-1", 0, 2), transaction("check-2", 0.0, 3),
        ])

        with (
            patch.object(firefly, "get_or_create_account", return_value="42"),
            patch("app.services.firefly.requests.get", return_value=NOT_FOUND),
            patch("app.services.firefly.requests.post", return_value=firefly_response(201, {"data": {"id": "99"}})) as post,
        ):
            summary = self.service.sync_provider(
                self.db, self.provider,
                lambda account_id, name, batch: firefly.sync_truelayer_transactions(
                    batch, name, "Bank", account_id, self.db),
            )

        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.kwargs["json"]["transactions"][0]["external_id"], "paid")
        self.assertEqual(summary["transactions_synced"], 1)
        self.assertEqual(self.db.query(SyncState).one().last_sync_timestamp, "2026-07-03T10:00:00Z")

    def test_partial_sync_is_logged_and_reported(self):
        def sync(db, provider):
            return self.service.sync_provider(db, provider, self.import_account)

        with (
            patch.object(main, "SessionLocal", self.session_factory),
            patch.object(main, "sync_provider_to_firefly", sync),
            self.assertRaises(HTTPException) as raised,
        ):
            main.manual_sync()

        self.assertEqual(raised.exception.status_code, 500)
        self.assertIn("unresolved import(s) for account Bad", raised.exception.detail)
        log = self.db.query(SyncLog).one()
        self.assertEqual((log.status, log.transactions_synced), ("partial", 5))
        self.assertFalse(main.sync_lock.locked())

    def test_overlapping_syncs_are_refused(self):
        with main.sync_lock:
            self.assertIsNone(main.scheduled_sync())
            for sync in (main.manual_sync, lambda: main.sync_provider(self.provider.id, self.db)):
                with self.assertRaises(HTTPException) as raised:
                    sync()
                self.assertEqual(raised.exception.status_code, 409)


class StartupTests(DatabaseTestCase):
    def test_saved_sync_interval_survives_a_restart(self):
        main.set_setting(self.db, "sync_interval", 15)
        scheduler = Mock(running=False)

        with (
            patch.object(main, "SessionLocal", self.session_factory),
            patch.object(main, "init_db"),
            patch.object(main, "scheduler", scheduler),
        ):
            main.startup_event()

        trigger = scheduler.add_job.call_args.kwargs["trigger"]
        self.assertEqual(trigger.interval.total_seconds(), 15 * 60)

    def test_upgrade_backs_up_the_database_once(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "app.db"
            connection = sqlite3.connect(path)
            connection.execute(
                "CREATE TABLE imported_transactions (id INTEGER PRIMARY KEY, external_id VARCHAR)"
            )
            connection.execute("INSERT INTO imported_transactions (external_id) VALUES ('old')")
            connection.commit()
            connection.close()

            engine = create_engine(f"sqlite:///{path}")
            init_db(engine)
            init_db(engine)
            engine.dispose()

            backups = list(Path(folder).glob("*.before-upgrade-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)
            backup = sqlite3.connect(backups[0])
            columns = [row[1] for row in backup.execute("PRAGMA table_info(imported_transactions)")]
            rows = backup.execute("SELECT external_id FROM imported_transactions").fetchall()
            backup.close()
            self.assertEqual((columns, rows), (["id", "external_id"], [("old",)]))


if __name__ == "__main__":
    unittest.main()
