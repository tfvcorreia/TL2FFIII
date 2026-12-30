import re
from datetime import date
from decimal import Decimal
from typing import Dict, List, Optional

# Banks can record the two sides of one transfer on different days, in either order
MAX_DAYS_APART = 3

# TrueLayer payment types that never move money between a person's own accounts
NEVER_TRANSFERS = {"ATM", "CASH", "CHEQUE", "DIVIDEND", "FEE_CHARGE", "INTEREST", "PURCHASE"}


def one_sided(group: Dict, kind: str) -> Optional[Dict]:
    """The single split of a withdrawal or deposit that could be half of a transfer, or None"""
    splits = group["attributes"]["transactions"]
    split = splits[0]
    own_side = "source" if kind == "withdrawal" else "destination"
    if (
        len(splits) != 1
        or split["type"] != kind
        or split[f"{own_side}_type"] != "Asset account"
        or split.get("reconciled")
        or NEVER_TRANSFERS & {*(split.get("tags") or []), split.get("category_name")}
    ):
        return None
    return split


def days_apart(withdrawal: Dict, deposit: Dict) -> Optional[int]:
    """Days between the two sides if they could be one transfer, or None"""
    paid, received = one_sided(withdrawal, "withdrawal"), one_sided(deposit, "deposit")
    if (
        not paid
        or not received
        or paid["source_id"] == received["destination_id"]
        or paid["currency_code"] != received["currency_code"]
        or Decimal(paid["amount"]) != Decimal(received["amount"])
    ):
        return None
    days = abs((date.fromisoformat(paid["date"][:10]) - date.fromisoformat(received["date"][:10])).days)
    return days if days <= MAX_DAYS_APART else None


def name_match(text: str, account_name: str) -> float:
    """Share of the account name's words that the text mentions, from 0 to 1"""
    words = set(re.findall(r"\w{3,}", account_name.lower()))
    return len(words & set(re.findall(r"\w{3,}", text.lower()))) / len(words) if words else 0


def named_accounts(paid: Dict, received: Dict) -> float:
    """How well each side's description names the account on the other side, from 0 to 2"""
    return (
        name_match(paid["description"], received["destination_name"])
        + name_match(received["description"], paid["source_name"])
    )


def pair_key(withdrawal_id: str, deposit_id: str) -> str:
    return f"{withdrawal_id}-{deposit_id}"


def suggest_transfers(withdrawals: List[Dict], deposits: List[Dict], dismissed: List[str]) -> List[Dict]:
    """
    Pair each withdrawal with at most one deposit. Newest pair first.

    Money often passes through a third account on the same day, so the dates alone would join
    the first account to the last one. Descriptions that name the other account go first.
    """
    candidates = []
    for withdrawal in withdrawals:
        for deposit in deposits:
            days = days_apart(withdrawal, deposit)
            if days is not None and pair_key(withdrawal["id"], deposit["id"]) not in dismissed:
                named = named_accounts(one_sided(withdrawal, "withdrawal"), one_sided(deposit, "deposit"))
                candidates.append((-named, days, withdrawal, deposit))
    candidates.sort(key=lambda candidate: candidate[:2])

    used, pairs = set(), []
    for _, days, withdrawal, deposit in candidates:
        if used.isdisjoint({withdrawal["id"], deposit["id"]}):
            used |= {withdrawal["id"], deposit["id"]}
            pairs.append({
                "withdrawal_id": withdrawal["id"],
                "deposit_id": deposit["id"],
                "days": days,
                "paid": withdrawal["attributes"]["transactions"][0],
                "received": deposit["attributes"]["transactions"][0],
            })
    return sorted(pairs, key=lambda pair: pair["paid"]["date"], reverse=True)
