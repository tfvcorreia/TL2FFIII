import os
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("DATABASE_URL", "sqlite://")

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main
from app.database import Base, get_db
from app.models import ImportedTransaction
from app.services import firefly as firefly_module
from app.services.firefly import FireflyService
from app.services.transfers import suggest_transfers
from web_client import logged_in_client


def group(kind, group_id, day, amount="25.00", account=None, **fields):
    own, other = ("source", "destination") if kind == "withdrawal" else ("destination", "source")
    account = account or ("1" if kind == "withdrawal" else "2")
    return {"id": group_id, "attributes": {"transactions": [{
        "transaction_journal_id": group_id, "type": kind, "date": f"{day}T00:00:00+00:00", "amount": amount,
        "currency_code": "GBP", "description": f"{kind} {group_id}", "external_id": f"ext-{group_id}",
        f"{own}_id": account, f"{own}_name": f"Account {account}", f"{own}_type": "Asset account",
        f"{other}_id": "9", f"{other}_name": "Cash", f"{other}_type": "Cash account", **fields,
    }]}}


def out(*args, **fields):
    return group("withdrawal", *args, **fields)


def into(*args, **fields):
    return group("deposit", *args, **fields)


def pairs(withdrawals, deposits, dismissed=()):
    return [(p["withdrawal_id"], p["deposit_id"]) for p in suggest_transfers(withdrawals, deposits, dismissed)]


class MatchingTests(unittest.TestCase):
    def test_matches_up_to_three_days_apart_in_either_order(self):
        self.assertEqual(pairs([out("w", "2026-12-10")], [into("d", "2026-12-13", "25.000000000000")]), [("w", "d")])
        self.assertEqual(pairs([out("w", "2026-12-10")], [into("d", "2026-12-07")]), [("w", "d")])
        self.assertEqual(pairs([out("w", "2026-12-10")], [into("d", "2026-12-14")]), [])

    def test_leaves_out_what_cannot_be_a_transfer(self):
        paid = out("w", "2026-12-10")
        for deposit in (
            into("d", "2026-12-10", "25.01"),
            into("d", "2026-12-10", account="1"),
            into("d", "2026-12-10", currency_code="EUR"),
            into("d", "2026-12-10", tags=["INTEREST"]),
            into("d", "2026-12-10", category_name="INTEREST"),
            into("d", "2026-12-10", reconciled=True),
            into("d", "2026-12-10", destination_type="Loan"),
        ):
            self.assertEqual(pairs([paid], [deposit]), [])
        split = into("d", "2026-12-10")
        split["attributes"]["transactions"] *= 2
        self.assertEqual(pairs([paid], [split]), [])

    def test_each_side_is_used_once_and_the_closest_day_wins(self):
        found = pairs(
            [out("w1", "2026-12-10"), out("w2", "2026-12-12")],
            [into("d1", "2026-12-12"), into("d2", "2026-12-10")],
        )
        self.assertEqual(found, [("w2", "d1"), ("w1", "d2")])

    def test_money_through_a_middle_account_is_not_joined_end_to_end(self):
        names = {"1": "Everyday", "2": "Alex Smith", "3": "Shared Household"}
        found = pairs(
            [
                out("w1", "2026-12-10", account="1", source_name=names["1"], description="ALEX SMITH"),
                out("w2", "2026-12-10", account="2", source_name=names["2"], description="To Shared Household"),
            ],
            [
                into("d3", "2026-12-10", account="3", destination_name=names["3"], description="From ALEX SMITH"),
                into("d2", "2026-12-10", account="2", destination_name=names["2"], description="Top-up"),
            ],
        )
        self.assertEqual(sorted(found), [("w1", "d2"), ("w2", "d3")])

    def test_dismissed_pair_leaves_both_sides_free_for_others(self):
        found = pairs([out("w", "2026-12-10")], [into("d1", "2026-12-10"), into("d2", "2026-12-11")], ["w-d1"])
        self.assertEqual(found, [("w", "d2")])


class FireflyTransferTests(unittest.TestCase):
    def test_reads_every_page(self):
        answers = [Mock(json=Mock(return_value={"data": [n], "meta": {"pagination": {"total_pages": 2}}})) for n in (1, 2)]
        with patch.object(firefly_module.requests, "get", side_effect=answers) as get:
            self.assertEqual(FireflyService().list_transactions("deposit", "2026-12-01", "2026-12-31"), [1, 2])
        self.assertEqual([call.kwargs["params"]["page"] for call in get.call_args_list], [1, 2])

    def test_reports_a_change_firefly_ignored(self):
        service, withdrawal = FireflyService(), out("w", "2026-12-10")
        with patch.object(firefly_module.requests, "put") as put:
            service.get_transaction = Mock(return_value=withdrawal)
            self.assertFalse(service.make_transfer(withdrawal, "2"))
            service.get_transaction.return_value = out("w", "2026-12-10", type="transfer", destination_id="2")
            self.assertTrue(service.make_transfer(withdrawal, "2"))
        self.assertFalse(put.call_args.kwargs["json"]["apply_rules"])


class TransferPageTests(unittest.TestCase):
    pair = {"withdrawal_id": "w", "deposit_id": "d"}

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
        self.addCleanup(firefly.stop)
        self.stored = {"w": out("w", "2026-12-10"), "d": into("d", "2026-12-10", description="<script>x</script>")}
        self.firefly.get_transaction.side_effect = self.stored.get
        self.firefly.list_transactions.side_effect = lambda kind, *_: [self.stored["w" if kind == "withdrawal" else "d"]]
        self.firefly.make_transfer.return_value = True
        self.client = logged_in_client(self)

    def join(self):
        return self.client.post("/api/transfers", json=self.pair)

    def test_page_suggests_without_changing_anything(self):
        page = self.client.get("/transfers").text

        self.assertIn('data-withdrawal="w" data-deposit="d"', page)
        self.assertNotIn("<script>x", page)
        self.firefly.make_transfer.assert_not_called()
        self.firefly.delete_transaction.assert_not_called()

    def test_page_explains_when_firefly_cannot_be_read(self):
        self.firefly.list_transactions.side_effect = main.requests.ConnectionError("secret address")

        page = self.client.get("/transfers")

        self.assertEqual(page.status_code, 200)
        self.assertIn("Could not read your transactions", page.text)
        self.assertNotIn("secret", page.text)

    def test_joining_keeps_a_record_so_the_deposit_is_not_sent_again(self):
        self.db.add(ImportedTransaction(provider_name="Bank", account_id="a", external_id="ext-d", status="imported",
                                        outcome="created", firefly_transaction_id="d"))
        self.db.commit()

        self.assertEqual(self.join().status_code, 200)

        self.firefly.make_transfer.assert_called_once_with(self.stored["w"], "2")
        self.firefly.delete_transaction.assert_called_once_with("d")
        record = self.db.query(ImportedTransaction).one()
        self.assertEqual((record.status, record.outcome, record.firefly_transaction_id), ("imported", "joined", "w"))
        self.assertIn("Joined into a transfer", self.client.get("/sent").text)

    def test_deposit_is_deleted_only_after_the_transfer_is_confirmed(self):
        self.firefly.make_transfer.return_value = False
        self.assertEqual(self.join().status_code, 502)
        self.firefly.make_transfer.side_effect = main.requests.Timeout("secret address")
        self.assertNotIn("secret", self.join().text)
        self.firefly.delete_transaction.assert_not_called()

    def test_changed_or_missing_side_is_refused(self):
        self.stored["d"] = into("d", "2026-12-10", "30.00")
        self.assertEqual(self.join().status_code, 409)
        del self.stored["d"]
        self.assertEqual(self.join().status_code, 409)
        self.firefly.make_transfer.assert_not_called()

    def test_failed_delete_names_the_transaction_left_behind(self):
        self.firefly.delete_transaction.side_effect = main.requests.ConnectionError()

        response = self.join()

        self.assertEqual(response.status_code, 502)
        self.assertIn("transaction d may still be there", response.json()["detail"])

    def test_join_waits_for_a_running_sync(self):
        with main.sync_lock:
            self.assertEqual(self.join().status_code, 409)
        self.assertEqual(self.join().status_code, 200)

    def test_dismissed_pair_can_be_brought_back(self):
        self.client.post("/api/transfers/dismiss", json=self.pair)
        page = self.client.get("/transfers").text
        self.assertNotIn("data-withdrawal", page)
        self.assertIn("1 hidden as not a transfer", page)

        self.client.delete("/api/transfers/dismissed")
        self.assertIn("data-withdrawal", self.client.get("/transfers").text)


if __name__ == "__main__":
    unittest.main()
