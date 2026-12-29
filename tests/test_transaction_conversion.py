import os
import unittest

os.environ.setdefault("DATABASE_URL", "sqlite://")

from app.services.firefly import FireflyService, reconciliation_details


def convert(**fields):
    return FireflyService().convert_transaction(
        {"amount": -5, "timestamp": "2026-07-01T10:00:00Z", **fields}, "42", "My Bank", "Current Account"
    )


class TransactionConversionTests(unittest.TestCase):
    def test_payment_type_is_sent_as_tag_only(self):
        transaction = convert(transaction_type="DEBIT", transaction_category="PURCHASE")

        self.assertEqual(transaction["tags"], ["PURCHASE"])
        self.assertNotIn("category_name", transaction)
        self.assertEqual(reconciliation_details(transaction)["tags"], ["PURCHASE"])

    def test_merchant_is_the_destination_of_a_withdrawal(self):
        transaction = convert(transaction_type="DEBIT", merchant_name=" Corner Shop ")

        self.assertEqual(transaction["source_id"], "42")
        self.assertEqual(transaction["destination_name"], "Corner Shop")
        self.assertNotIn("source_name", transaction)

    def test_merchant_is_the_source_of_a_deposit(self):
        transaction = convert(transaction_type="CREDIT", merchant_name="Corner Shop")

        self.assertEqual(transaction["destination_id"], "42")
        self.assertEqual(transaction["source_name"], "Corner Shop")
        self.assertNotIn("destination_name", transaction)

    def test_missing_optional_fields_are_left_out(self):
        for merchant in (None, "", "  "):
            transaction = convert(transaction_type="DEBIT", merchant_name=merchant)

            self.assertNotIn("destination_name", transaction)
            self.assertNotIn("tags", transaction)

    def test_notes_name_the_provider_and_account(self):
        self.assertEqual(convert()["notes"], "Provider: My Bank\nAccount: Current Account")


if __name__ == "__main__":
    unittest.main()
