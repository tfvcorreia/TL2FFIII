import os
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("DATABASE_URL", "sqlite://")

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main
from app.database import Base, get_db
from app.services import firefly as firefly_module
from app.services.categories import category_suggester, read_past_spending
from app.services.firefly import FireflyService
from web_client import logged_in_client

CATEGORIES = ["GROCERIES", "RESTAURANTS", "TRAVEL"]


def paid(group_id, description, category=None, day="2026-12-10", **fields):
    return {"id": group_id, "attributes": {"transactions": [{
        "transaction_journal_id": f"j{group_id}", "type": "withdrawal", "date": f"{day}T00:00:00+00:00",
        "amount": "12.50", "currency_code": "GBP", "description": description, "source_name": "Everyday",
        "category_name": category, "budget_name": None, **fields,
    }]}}


class SuggestionTests(unittest.TestCase):
    def suggest(self, description, history=(), past=()):
        found = category_suggester(history, list(past), CATEGORIES)(description)
        return found and (found["category"], found["seen_before"])

    def test_latest_choice_for_a_merchant_wins_whatever_follows_its_name(self):
        history = [("GREEN SHOP 12 LEEDS", "TRAVEL"), ("GREEN SHOP 98 YORK", "GROCERIES")]
        self.assertEqual(self.suggest("Green Shop 7 Hull", history), ("GROCERIES", True))

    def test_past_spending_is_remembered_only_when_repeated_and_consistent(self):
        def past(*rows):
            return read_past_spending("Description,Category\n" + "\n".join(rows))

        self.assertEqual(self.suggest("Blue Cafe", past=past("Blue Cafe,Travel", "Blue Cafe,travel")), ("TRAVEL", True))
        self.assertEqual(self.suggest("Blue Cafe", past=past("Blue Cafe,Travel")), ("TRAVEL", False))
        mixed = past("Blue Cafe,Travel", "Blue Cafe,Travel", "Blue Cafe,Groceries")
        self.assertFalse(self.suggest("Blue Cafe", past=mixed)[1])
        twice = past("Blue Cafe,Travel", "Blue Cafe,Travel")
        self.assertEqual(self.suggest("Blue Cafe", [("Blue Cafe", "RESTAURANTS")], twice), ("RESTAURANTS", True))

    def test_new_merchant_is_guessed_from_shared_words(self):
        history = [("Corner Pizza", "RESTAURANTS"), ("Fast Pizza", "RESTAURANTS"), ("City Airport", "TRAVEL")]
        self.assertEqual(self.suggest("Best Pizza", history), ("RESTAURANTS", False))

    def test_no_suggestion_without_evidence(self):
        self.assertIsNone(self.suggest("Best Pizza"))
        self.assertIsNone(self.suggest("12345", [("67890", "TRAVEL")]))
        self.assertIsNone(self.suggest("Vet", [("Vet", "A category deleted from Firefly")]))

    def test_unusable_files_are_refused(self):
        for text in ("", "name,label\nx,y", "description,category\n,\n123,Travel"):
            with self.assertRaises(ValueError):
                read_past_spending(text)
        self.assertEqual(
            read_past_spending('\ufeffCategory,Date,Description\nTravel,1,"Air, Bus"'), [["Air, Bus", "Travel", 1]]
        )


class FireflyCategoryTests(unittest.TestCase):
    def test_sends_only_the_category_and_reports_an_ignored_change(self):
        service, group = FireflyService(), paid("1", "Shop")
        with patch.object(firefly_module.requests, "put") as put:
            service.get_transaction = Mock(return_value=group)
            self.assertFalse(service.set_category(group, "TRAVEL"))
            service.get_transaction.return_value = paid("1", "Shop", "TRAVEL")
            self.assertTrue(service.set_category(group, "TRAVEL"))
            self.assertEqual(
                put.call_args.kwargs["json"],
                {"apply_rules": False, "fire_webhooks": False,
                 "transactions": [{"transaction_journal_id": "j1", "category_name": "TRAVEL"}]},
            )
            self.assertFalse(service.set_category(group, "TRAVEL", "Travel"))


class CategoryPageTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.addCleanup(engine.dispose)
        self.addCleanup(self.db.close)
        main.app.dependency_overrides[get_db] = lambda: self.db
        self.addCleanup(main.app.dependency_overrides.clear)
        main.earlier_categories.cache_clear()
        self.addCleanup(main.earlier_categories.cache_clear)
        firefly = patch.object(main, "firefly_service")
        self.firefly = firefly.start()
        self.addCleanup(firefly.stop)
        self.recent = [
            paid("1", "Green Shop <script>x</script>"), paid("2", "Old import", "PURCHASE"), paid("3", "Done", "TRAVEL"),
        ]
        self.earlier = [paid("9", "Green Shop", "GROCERIES", "2026-01-01")]
        self.firefly.list_transactions.side_effect = [self.recent, self.earlier, self.recent, self.recent]
        self.names = {"categories": [*CATEGORIES, "PURCHASE"], "budgets": ["Groceries", "Bills"]}
        self.firefly.list_names.side_effect = self.names.get
        self.firefly.set_category.return_value = True
        self.client = logged_in_client(self)

    def save(self, group, category="GROCERIES"):
        self.firefly.get_transaction.return_value = group
        return self.client.post("/api/categories", json={"transaction_id": 1, "category": category})

    def test_page_lists_only_payments_without_a_category_and_changes_nothing(self):
        page = self.client.get("/categories").text

        self.assertIn('data-id="1"', page)
        self.assertIn('data-id="2"', page)
        self.assertNotIn('data-id="3"', page)
        self.assertIn('<option value="GROCERIES" selected>', page)
        self.assertIn("Seen before", page)
        self.assertNotIn('value="PURCHASE"', page)
        self.assertNotIn("<script>x", page)
        self.firefly.set_category.assert_not_called()

    def test_earlier_payments_are_read_once_a_day(self):
        self.client.get("/categories")
        self.assertIn("Seen before", self.client.get("/categories").text)
        self.assertEqual(self.firefly.list_transactions.call_count, 3)

    def test_page_explains_when_firefly_cannot_be_read(self):
        self.firefly.list_names.side_effect = main.requests.ConnectionError("secret address")

        page = self.client.get("/categories")

        self.assertEqual(page.status_code, 200)
        self.assertIn("Could not read your payments", page.text)
        self.assertNotIn("secret", page.text)

    def test_saving_sets_the_budget_with_the_same_name(self):
        group = paid("1", "Shop", "PURCHASE")
        self.assertEqual(self.save(group).json()["budget"], "Groceries")
        self.firefly.set_category.assert_called_once_with(group, "GROCERIES", "Groceries")

    def test_saving_keeps_an_existing_budget_and_never_invents_one(self):
        self.save(paid("1", "Shop", budget_name="Bills"))
        self.save(paid("1", "Shop"), "TRAVEL")
        self.assertEqual([call.args[2] for call in self.firefly.set_category.call_args_list], [None, None])

    def test_changed_payment_or_unknown_category_is_refused(self):
        split = paid("1", "Shop")
        split["attributes"]["transactions"] *= 2
        for group in (None, split, paid("1", "Shop", "TRAVEL"), paid("1", "Shop", type="transfer")):
            self.assertEqual(self.save(group).status_code, 409)
        for category in ("Typo", "PURCHASE"):
            self.assertEqual(self.save(paid("1", "Shop"), category).status_code, 422)
        self.firefly.set_category.assert_not_called()

    def test_unconfirmed_save_is_reported_without_details(self):
        self.firefly.set_category.return_value = False
        self.assertEqual(self.save(paid("1", "Shop")).status_code, 502)
        self.firefly.set_category.side_effect = main.requests.Timeout("secret address")
        response = self.save(paid("1", "Shop"))
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("secret", response.text)

    def test_imported_spending_is_used_and_a_bad_file_keeps_it(self):
        def send(text):
            return self.client.post("/api/categories/past", json={"csv": text})

        self.assertEqual(send("description,category\nOld import,Travel\nOld import,Travel").json()["merchants"], 1)
        self.assertEqual(send("wrong,columns\na,b").status_code, 422)
        page = self.client.get("/categories").text
        self.assertIn('<option value="TRAVEL" selected>', page)
        self.assertIn("Learning from 1 imported merchants", page)


if __name__ == "__main__":
    unittest.main()
