import json
import logging
import requests
from typing import Dict, List, Optional
from datetime import date, datetime
from sqlalchemy.orm import Session
from app.config import settings
from app.models import ImportedTransaction


logger = logging.getLogger(__name__)

# Firefly answers with this error when a rule deletes a transaction as it is stored.
DELETED_BY_RULE_ERROR = "200032: Cannot find transaction"


class FireflyService:
    """Handles all Firefly III API interactions"""
    
    def __init__(self):
        self.base_url = settings.firefly_url.rstrip('/')
        self.token = settings.firefly_token
        self.headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json"
        }
    
    def test_connection(self) -> bool:
        """Test if Firefly III connection is working"""
        try:
            response = requests.get(
                f"{self.base_url}/api/v1/about",
                headers=self.headers,
                timeout=10
            )
            return response.status_code == 200
        except Exception:
            return False
    
    def get_accounts(self, account_type: str = "asset") -> List[Dict]:
        """
        Fetch accounts from Firefly III
        account_type: 'asset', 'expense', 'revenue', etc.
        """
        response = requests.get(
            f"{self.base_url}/api/v1/accounts",
            headers=self.headers,
            params={"type": account_type},
            timeout=30,
        )
        
        if response.status_code != 200:
            raise Exception(f"Failed to fetch Firefly accounts: {response.text}")
        
        data = response.json()
        return data.get("data", [])
    
    def create_account(self, name: str, account_type: str = "asset", **kwargs) -> Dict:
        """
        Create a new account in Firefly III
        """
        payload = {
            "name": name,
            "type": account_type,
            **kwargs
        }
        
        response = requests.post(
            f"{self.base_url}/api/v1/accounts",
            headers=self.headers,
            json=payload,
            timeout=30,
        )
        
        if response.status_code not in [200, 201]:
            raise Exception(f"Failed to create Firefly account: {response.text}")
        
        return response.json()
    
    def get_or_create_account(self, account_name: str, currency: str = "GBP") -> str:
        """
        Get or create the asset account that holds this currency in Firefly III
        Returns the account ID

        Firefly III saves every amount in the account's own currency, without converting it.
        A bank can give wallets in several currencies the same name, so a second currency
        gets its own account, such as "Joint (EUR)".
        """
        accounts = {}
        for account in self.get_accounts("asset"):
            accounts.setdefault(account["attributes"]["name"], account)
        
        for name in (account_name, f"{account_name} ({currency})"):
            account = accounts.get(name)
            if account is None:
                result = self.create_account(name, "asset", account_role="defaultAsset", currency_code=currency)
                return result["data"]["id"]
            if account["attributes"]["currency_code"] == currency:
                return account["id"]
        
        raise Exception(
            f"Firefly III account {name} is not in {currency}. Change its currency, then sync again."
        )
    
    def convert_transaction(
        self,
        truelayer_tx: Dict,
        source_account_id: str,
        provider_name: str,
        account_name: str,
    ) -> Dict:
        """
        Convert TrueLayer transaction format to Firefly III format
        """
        amount = abs(truelayer_tx.get("amount", 0))
        is_withdrawal = truelayer_tx.get("transaction_type") == "DEBIT"
        
        # Prepare transaction for Firefly III
        transaction = {
            "type": "withdrawal" if is_withdrawal else "deposit",
            "date": truelayer_tx.get("timestamp", datetime.utcnow().isoformat()),
            "amount": str(amount),
            "description": truelayer_tx.get("description", "Transaction"),
            "currency_code": truelayer_tx.get("currency", "GBP"),
            "source_id" if is_withdrawal else "destination_id": source_account_id,
        }
        
        # The merchant becomes the expense or revenue account
        merchant = (truelayer_tx.get("merchant_name") or "").strip()
        if merchant:
            transaction["destination_name" if is_withdrawal else "source_name"] = merchant[:255]
        
        # TrueLayer's category is the payment type, such as PURCHASE or TRANSFER,
        # so it is sent as a tag and the category is left to Firefly rules.
        payment_type = truelayer_tx.get("transaction_category")
        if payment_type:
            transaction["tags"] = [payment_type]
        
        # Add external ID to prevent duplicates
        external_id = truelayer_tx.get("transaction_id") or truelayer_tx.get("provider_transaction_id")
        if external_id:
            transaction["external_id"] = external_id
        
        # Add notes with provider info
        transaction["notes"] = f"Provider: {provider_name}\nAccount: {account_name}"
        
        return transaction
    
    def get_transaction(self, transaction_id: str) -> Optional[Dict]:
        """
        Get a stored transaction group, or None if Firefly III no longer has it
        """
        response = requests.get(
            f"{self.base_url}/api/v1/transactions/{transaction_id}",
            headers=self.headers,
            timeout=30,
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()["data"]

    def list_transactions(self, kind: str, start: date, end: date) -> List[Dict]:
        """
        Get every stored transaction group of one type between two dates
        """
        return self.get_every_page("transactions", type=kind, start=str(start), end=str(end))

    def list_names(self, kind: str) -> List[str]:
        """
        Get the name of every category or budget; kind is 'categories' or 'budgets'
        """
        return [item["attributes"]["name"] for item in self.get_every_page(kind)]

    def get_every_page(self, path: str, **params) -> List[Dict]:
        items, page, pages = [], 1, 1
        while page <= pages:
            response = requests.get(
                f"{self.base_url}/api/v1/{path}",
                headers=self.headers,
                params={**params, "limit": 200, "page": page},
                timeout=30,
            )
            response.raise_for_status()
            result = response.json()
            items += result["data"]
            pages = result["meta"]["pagination"]["total_pages"]
            page += 1
        return items

    def set_category(self, group: Dict, category: str, budget: Optional[str] = None) -> bool:
        """
        Set the category of a stored single transaction, and its budget if given
        Returns whether Firefly III made the change
        """
        split = group["attributes"]["transactions"][0]
        wanted = {"category_name": category, **({"budget_name": budget} if budget else {})}
        response = requests.put(
            f"{self.base_url}/api/v1/transactions/{group['id']}",
            headers=self.headers,
            json={
                "apply_rules": False,
                "fire_webhooks": False,
                "transactions": [{"transaction_journal_id": split["transaction_journal_id"], **wanted}],
            },
            timeout=30,
        )
        response.raise_for_status()
        stored = self.get_transaction(group["id"])["attributes"]["transactions"][0]
        return all(stored[field] == value for field, value in wanted.items())

    def make_transfer(self, withdrawal: Dict, destination_id: str) -> bool:
        """
        Turn a stored withdrawal into a transfer to another own account
        Returns whether Firefly III made the change, which it can skip without an error
        """
        split = withdrawal["attributes"]["transactions"][0]
        response = requests.put(
            f"{self.base_url}/api/v1/transactions/{withdrawal['id']}",
            headers=self.headers,
            json={
                "apply_rules": False,
                "fire_webhooks": False,
                "transactions": [{
                    "transaction_journal_id": split["transaction_journal_id"],
                    "type": "transfer",
                    "source_id": split["source_id"],
                    "destination_id": destination_id,
                }],
            },
            timeout=30,
        )
        response.raise_for_status()
        stored = self.get_transaction(withdrawal["id"])["attributes"]["transactions"][0]
        return (stored["type"], stored["source_id"], stored["destination_id"]) == (
            "transfer", split["source_id"], destination_id
        )

    def delete_transaction(self, transaction_id: str) -> None:
        response = requests.delete(
            f"{self.base_url}/api/v1/transactions/{transaction_id}",
            headers=self.headers,
            timeout=30,
        )
        if response.status_code != 404:
            response.raise_for_status()

    def find_transaction(self, external_id: str, account_id: Optional[str] = None) -> Optional[Dict]:
        """
        Find a stored transaction group by external ID, in one Firefly III account if given
        """
        response = requests.get(
            f"{self.base_url}/api/v1/search/transactions",
            headers=self.headers,
            params={"query": f'external_id_is:"{external_id}"'},
            timeout=30,
        )
        response.raise_for_status()
        for group in response.json()["data"]:
            for split in group["attributes"]["transactions"]:
                if split["external_id"] == external_id and (
                    account_id is None or account_id in (split["source_id"], split["destination_id"])
                ):
                    return group
        return None

    def find_transaction_id(self, external_id: str, account_id: str) -> Optional[str]:
        group = self.find_transaction(external_id, account_id)
        return group["id"] if group else None

    def import_transaction(self, transaction: Dict) -> Dict:
        """
        Import a single transaction to Firefly III
        """
        payload = {
            "error_if_duplicate_hash": True,
            "apply_rules": True,
            "transactions": [transaction]
        }
        
        try:
            response = requests.post(
                f"{self.base_url}/api/v1/transactions",
                headers=self.headers,
                json=payload,
                timeout=30,
            )
        except requests.RequestException as e:
            return {"status": "no_response", "message": f"No response from Firefly III: {e}"}
        
        if response.status_code in [200, 201]:
            return {"status": "created", "data": response.json()}
        if response.status_code == 422:
            try:
                error_data = response.json()
            except ValueError:
                error_data = {}
            if "duplicate" in json.dumps(error_data).lower():
                return {"status": "duplicate", "data": error_data}
        elif DELETED_BY_RULE_ERROR in response.text:
            return {"status": "deleted_by_rule"}

        return {
            "status": "error",
            "status_code": response.status_code,
            "message": response.text,
        }

    def import_transactions(
        self,
        transactions: List[Dict],
        provider_name: str,
        source_account_id: str,
        db: Session,
    ) -> Dict:
        """
        Import multiple transactions to Firefly III
        Returns summary of import operation
        """
        summary = {
            "total": len(transactions),
            "created": 0,
            "duplicates": 0,
            "deleted_by_rule": 0,
            "errors": 0,
            "unresolved": 0,
            "untracked": 0,
            "error_details": []
        }

        for tx in transactions:
            external_id = tx.get("external_id")
            imported = None
            if external_id:
                firefly_account_id = tx.get("source_id") or tx.get("destination_id")
                imported = db.query(ImportedTransaction).filter_by(
                    provider_name=provider_name,
                    account_id=source_account_id,
                    external_id=str(external_id),
                ).first()
                if imported and imported.status == "imported":
                    summary["duplicates"] += 1
                    continue

                # Catches imports the local records miss: timeouts, a renamed or
                # reconnected provider, and imports older than those records.
                try:
                    firefly_id = self.find_transaction_id(str(external_id), firefly_account_id)
                except (requests.RequestException, KeyError, ValueError) as e:
                    logger.warning("Could not look up transaction %s in Firefly III: %s", external_id, e)
                    firefly_id = None

                is_new = imported is None
                if is_new:
                    imported = ImportedTransaction(
                        provider_name=provider_name,
                        account_id=source_account_id,
                        external_id=str(external_id),
                        status="processing",
                    )
                    db.add(imported)
                imported.firefly_account_id = firefly_account_id
                if not imported.transaction_details:
                    imported.transaction_details = tx
                if firefly_id:
                    imported.status = "imported"
                    imported.outcome = "duplicate"
                    imported.firefly_transaction_id = firefly_id
                    imported.error_message = None
                db.commit()

                if firefly_id:
                    summary["duplicates"] += 1
                    continue
                if not is_new:
                    # shortcut: an import missing from Firefly needs manual reconciliation, until rule-deleted transactions can be looked up.
                    error_message = (
                        f"Import for provider {provider_name}, account {source_account_id}, "
                        f"transaction {external_id} is unresolved; it was not sent to Firefly again."
                    )
                    logger.error(error_message)
                    summary["errors"] += 1
                    summary["unresolved"] += 1
                    summary["error_details"].append({
                        "transaction": tx,
                        "error": error_message,
                    })
                    continue
            else:
                logger.warning(
                    "TrueLayer transaction for provider %s and account %s has no stable ID; "
                    "persistent duplicate prevention is unavailable.",
                    provider_name,
                    source_account_id,
                )

            result = self.import_transaction(tx)

            if result["status"] == "created":
                summary["created"] += 1
                if not imported:
                    summary["untracked"] += 1
            elif result["status"] == "duplicate":
                summary["duplicates"] += 1
            elif result["status"] == "deleted_by_rule":
                summary["deleted_by_rule"] += 1
            else:
                logger.error("Firefly III did not import transaction %s: %s", external_id, result.get("message"))
                summary["errors"] += 1
                summary["error_details"].append({
                    "transaction": tx,
                    "error": result.get("message")
                })
                if imported and result.get("status_code", 500) < 500:
                    db.delete(imported)
                    db.commit()
                elif imported:
                    imported.error_message = str(result.get("message"))[:500]
                    db.commit()
                if result["status"] == "no_response":
                    # Later transactions would only time out too; the next sync sends them.
                    break
                continue

            if imported:
                imported.status = "imported"
                imported.outcome = result["status"]
                if result["status"] == "created":
                    imported.firefly_transaction_id = result["data"].get("data", {}).get("id")
                db.commit()
        
        return summary
    
    def sync_truelayer_transactions(
        self, 
        truelayer_transactions: List[Dict],
        firefly_account_name: str,
        provider_name: str,
        source_account_id: str,
        db: Session,
    ) -> Dict:
        """
        Sync TrueLayer transactions to Firefly III
        """
        # Firefly III refuses zero amounts, which would fail the account on every sync
        skipped = [tx for tx in truelayer_transactions if tx.get("amount") == 0]
        if skipped:
            logger.info("Skipped %s zero-amount transaction(s) for account %s", len(skipped), firefly_account_name)
        
        to_import = [tx for tx in truelayer_transactions if tx.get("amount") != 0]
        account_ids = {
            currency: self.get_or_create_account(firefly_account_name, currency)
            for currency in sorted({tx.get("currency", "GBP") for tx in to_import})
        }
        
        # Convert transactions
        firefly_transactions = [
            self.convert_transaction(
                tx, account_ids[tx.get("currency", "GBP")], provider_name, firefly_account_name
            )
            for tx in to_import
        ]
        
        # Import to Firefly
        return self.import_transactions(
            firefly_transactions,
            provider_name,
            source_account_id,
            db,
        )
