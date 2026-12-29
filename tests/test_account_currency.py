import os
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("DATABASE_URL", "sqlite://")

from app.services.firefly import FireflyService


def account(account_id, name, currency):
    return {"id": account_id, "attributes": {"name": name, "currency_code": currency}}


class AccountCurrencyTests(unittest.TestCase):
    def setUp(self):
        self.service = FireflyService()
        self.service.create_account = Mock(return_value={"data": {"id": "99"}})

    def use_accounts(self, *accounts):
        self.service.get_accounts = Mock(return_value=list(accounts))

    def test_account_in_the_same_currency_is_used(self):
        self.use_accounts(account("1", "Joint", "GBP"), account("2", "Joint (EUR)", "EUR"))

        self.assertEqual(self.service.get_or_create_account("Joint", "GBP"), "1")
        self.assertEqual(self.service.get_or_create_account("Joint", "EUR"), "2")
        self.service.create_account.assert_not_called()

    def test_second_currency_gets_its_own_account(self):
        self.use_accounts(account("1", "Joint", "GBP"))

        self.assertEqual(self.service.get_or_create_account("Joint", "EUR"), "99")
        self.service.create_account.assert_called_once_with(
            "Joint (EUR)", "asset", account_role="defaultAsset", currency_code="EUR"
        )

    def test_new_account_is_created_in_the_transaction_currency(self):
        self.use_accounts()

        self.assertEqual(self.service.get_or_create_account("Travel", "EUR"), "99")
        self.service.create_account.assert_called_once_with(
            "Travel", "asset", account_role="defaultAsset", currency_code="EUR"
        )

    def test_separate_account_in_the_wrong_currency_stops_the_import(self):
        self.use_accounts(account("1", "Joint", "GBP"), account("2", "Joint (EUR)", "GBP"))

        with self.assertRaisesRegex(Exception, r"Joint \(EUR\) is not in EUR"):
            self.service.get_or_create_account("Joint", "EUR")
        self.service.create_account.assert_not_called()

    def test_each_transaction_goes_to_the_account_in_its_currency(self):
        self.use_accounts(account("1", "Joint", "GBP"), account("2", "Joint (EUR)", "EUR"))
        transactions = [
            {"amount": 50, "currency": "EUR", "transaction_type": "CREDIT"},
            {"amount": -5, "currency": "GBP", "transaction_type": "DEBIT"},
            {"amount": -3, "transaction_type": "DEBIT"},
            {"amount": 0, "currency": "USD", "transaction_type": "CREDIT"},
        ]

        with patch.object(self.service, "import_transactions") as import_transactions:
            self.service.sync_truelayer_transactions(transactions, "Joint", "My Bank", "wallet", Mock())

        sent = import_transactions.call_args.args[0]
        self.assertEqual(
            [(tx.get("source_id") or tx.get("destination_id"), tx["currency_code"], tx["amount"]) for tx in sent],
            [("2", "EUR", "50"), ("1", "GBP", "5"), ("1", "GBP", "3")],
        )
        self.service.create_account.assert_not_called()


if __name__ == "__main__":
    unittest.main()
