import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("DATABASE_URL", "sqlite://")

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import database, main, secret_store
from app.database import back_up_daily, daily_backups, get_db, init_db
from app.models import Provider
from app.services.truelayer import TrueLayerService
from web_client import logged_in_client

KEY = "a secret key only for tests"


class DataTestCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "app.db"
        self.engine = create_engine(f"sqlite:///{self.path}", connect_args={"check_same_thread": False})
        self.addCleanup(self.engine.dispose)
        self.use_key(KEY)

    def use_key(self, key):
        patcher = patch.object(secret_store.settings, "secret_key", key)
        patcher.start()
        self.addCleanup(patcher.stop)

    def session(self):
        db = sessionmaker(bind=self.engine)()
        self.addCleanup(db.close)
        return db

    def save_secrets(self):
        db = self.session()
        db.add(Provider(name="Bank", provider_type="accounts", access_token="plain-access", refresh_token="plain-refresh"))
        main.set_setting(db, "firefly_token", "plain-firefly")
        main.set_setting(db, "truelayer_client_secret", "plain-client")
        main.set_setting(db, "firefly_url", "http://firefly")
        db.close()

    def read_secrets(self):
        db = self.session()
        bank = db.query(Provider).one()
        return [bank.access_token, bank.refresh_token,
                main.get_setting(db, "firefly_token"), main.get_setting(db, "truelayer_client_secret")]


PLAIN = ["plain-access", "plain-refresh", "plain-firefly", "plain-client"]


class EncryptionTests(DataTestCase):
    def test_new_secrets_are_encrypted_in_the_file_and_plain_in_the_app(self):
        init_db(self.engine)
        self.save_secrets()
        self.assertNotIn(b"plain-", self.path.read_bytes())
        self.assertIn(b"http://firefly", self.path.read_bytes())
        self.assertEqual(self.read_secrets(), PLAIN)

    def test_upgrade_encrypts_old_secrets_and_leaves_no_trace_in_the_file(self):
        with patch.object(secret_store.settings, "secret_key", ""):
            init_db(self.engine)
            self.save_secrets()
        self.assertIn(b"plain-refresh", self.path.read_bytes())
        self.assertEqual(self.read_secrets(), PLAIN)

        init_db(self.engine)
        self.assertNotIn(b"plain-", self.path.read_bytes())
        self.assertEqual(self.read_secrets(), PLAIN)
        before = self.path.read_bytes()
        init_db(self.engine)
        self.assertEqual(self.path.read_bytes(), before)

    def test_a_changed_key_is_reported_and_never_destroys_the_tokens(self):
        init_db(self.engine)
        self.save_secrets()
        for key in ("some other secret key", ""):
            with patch.object(secret_store.settings, "secret_key", key):
                init_db(self.engine)
                self.assertEqual(self.read_secrets(), [None] * 4)
                db = self.session()
                self.assertEqual(secret_store.secrets_problem(db), "unreadable")
                bank = db.query(Provider).one()
                with self.assertRaisesRegex(Exception, "SECRET_KEY has changed"):
                    TrueLayerService().get_valid_token(db, bank)
                bank.enabled = not bank.enabled
                db.commit()
                db.close()
        self.assertEqual(self.read_secrets(), PLAIN)
        self.assertIsNone(secret_store.secrets_problem(self.session()))

    def test_example_and_short_keys_are_not_used(self):
        for key in (*secret_store.EXAMPLE_KEYS, "", "short"):
            with patch.object(secret_store.settings, "secret_key", key):
                self.assertEqual(secret_store.encrypt("token"), "token", key)

    def test_dashboard_warns_about_the_key(self):
        init_db(self.engine)
        self.save_secrets()
        main.app.dependency_overrides[get_db] = self.session
        self.addCleanup(main.app.dependency_overrides.clear)
        with patch.object(main, "firefly_service"):
            for key, message in ((KEY, None), ("some other secret key", "cannot be read")):
                with patch.object(secret_store.settings, "secret_key", key):
                    page = logged_in_client(self).get("/").text
                    self.assertEqual("secretsProblem" in page, message is not None)
                    self.assertIn(message or "", page)


class BackupTests(DataTestCase):
    def back_up_on(self, day):
        with patch.object(database, "datetime") as clock:
            clock.utcnow.return_value = main.datetime(2026, 1, day)
            back_up_daily(self.engine)

    def test_one_private_backup_a_day_and_only_the_newest_are_kept(self):
        init_db(self.engine)
        self.save_secrets()
        for day in (1, 1, 2, 3, 4, 5, 6, 7, 8, 9):
            self.back_up_on(day)
        backups = daily_backups(self.engine)
        self.assertEqual([b.name for b in backups], [f"app-2026-01-0{day}.db" for day in range(3, 10)])
        self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)
        self.assertNotIn(b"plain-", backups[0].read_bytes())

    def test_a_backup_can_be_restored(self):
        init_db(self.engine)
        self.save_secrets()
        self.back_up_on(1)
        self.engine.dispose()
        self.path.write_bytes(daily_backups(self.engine)[0].read_bytes())
        init_db(self.engine)
        self.assertEqual(self.read_secrets(), PLAIN)

    def test_a_failed_backup_keeps_the_older_ones_and_is_tried_again(self):
        init_db(self.engine)
        for day in range(1, 8):
            self.back_up_on(day)
        with patch.object(database, "copy_sqlite", side_effect=RuntimeError("damaged")), self.assertLogs(level="ERROR"):
            self.back_up_on(8)
        self.assertEqual(len(daily_backups(self.engine)), 7)
        self.back_up_on(8)
        self.assertTrue(daily_backups(self.engine)[-1].name.endswith("08.db"))

    def test_databases_without_a_file_are_skipped(self):
        memory = create_engine("sqlite://")
        back_up_daily(memory)
        self.assertEqual(daily_backups(memory), [])


if __name__ == "__main__":
    unittest.main()
