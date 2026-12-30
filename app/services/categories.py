import csv
import io
import math
import re
from collections import Counter, defaultdict
from typing import Callable, Dict, Iterable, List, Optional, Tuple

# TrueLayer payment types. Older imports saved them as the category, so they count as no category.
PAYMENT_TYPES = {
    "ATM", "BILL_PAYMENT", "CASH", "CASHBACK", "CHEQUE", "CORRECTION", "CREDIT", "DEBIT", "DIRECT_DEBIT",
    "DIVIDEND", "FEE_CHARGE", "INTEREST", "OTHER", "PURCHASE", "STANDING_ORDER", "TRANSFER", "UNKNOWN",
}


def own_category(split: Dict) -> Optional[str]:
    """The category a person or a rule chose, or None"""
    name = split.get("category_name")
    return name if name and name not in PAYMENT_TYPES else None


def single_withdrawal(group: Dict) -> Optional[Dict]:
    splits = group["attributes"]["transactions"]
    return splits[0] if len(splits) == 1 and splits[0]["type"] == "withdrawal" else None


def words(description: str) -> List[str]:
    return re.findall(r"[^\W\d_]{2,}", description.lower())


def merchant_key(description: str) -> str:
    """The first two words, because banks add a changing town or reference after the name"""
    return " ".join(words(description)[:2])


def read_past_spending(text: str) -> List[List]:
    """
    Read a CSV file with description and category columns into [description, category, times] rows,
    one for each merchant and category
    """
    rows = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    columns = {(name or "").strip().lower(): name for name in rows.fieldnames or []}
    if not {"description", "category"} <= columns.keys():
        raise ValueError("The first row must name a description column and a category column")

    found = {}
    for row in rows:
        description = (row[columns["description"]] or "").strip()[:255]
        category = (row[columns["category"]] or "").strip()
        key = merchant_key(description)
        if key and category:
            found.setdefault((key, category.lower()), [description, category, 0])[2] += 1
    if not found:
        raise ValueError("The file has no rows with both a description and a category")
    return list(found.values())


def category_suggester(
    history: Iterable[Tuple[str, str]], past: List[List], categories: List[str]
) -> Callable[[str], Optional[Dict]]:
    """
    Learn from Firefly's (description, category) pairs, oldest first, and from the imported past spending.
    Returns a function that suggests one of the categories for a description.

    A merchant seen before gets its latest category. Past spending counts as seen before only if the
    merchant was there twice or more, always in one category. Any other name is a guess from its words.
    """
    known = {name.lower(): name for name in categories}
    past = [(text, known[name.lower()], times) for text, name, times in past if name.lower() in known]
    history = [(text, known[name.lower()]) for text, name in history if name.lower() in known]

    by_merchant = defaultdict(list)
    for text, category, times in past:
        by_merchant[merchant_key(text)].append((category, times))
    remembered = {key: seen[0][0] for key, seen in by_merchant.items() if len(seen) == 1 and seen[0][1] > 1}
    remembered.update({merchant_key(text): category for text, category in history})

    # Naive Bayes on the words, counting each merchant once so that frequent shops do not drown the others
    examples = {(merchant_key(text), category): text for text, category in [*((t, c) for t, c, _ in past), *history]}
    merchants = Counter(category for _, category in examples)
    word_counts = defaultdict(Counter)
    for (_, category), text in examples.items():
        word_counts[category].update(features(text))
    vocabulary = {word for counts in word_counts.values() for word in counts}
    totals = {category: sum(counts.values()) for category, counts in word_counts.items()}

    def score(category: str, seen: set) -> float:
        smoothing = 0.3
        return math.log(merchants[category]) + sum(
            math.log((word_counts[category][word] + smoothing) / (totals[category] + smoothing * len(vocabulary)))
            for word in seen
        )

    def suggest(description: str) -> Optional[Dict]:
        category = remembered.get(merchant_key(description))
        if category and merchant_key(description):
            return {"category": category, "seen_before": True}
        seen = features(description) & vocabulary
        if not seen:
            return None
        return {"category": max(merchants, key=lambda name: score(name, seen)), "seen_before": False}

    return suggest


def features(description: str) -> set:
    """Whole words, plus the start of long ones, because banks cut names short"""
    found = words(description)
    return {*found, *(word[:5] for word in found if len(word) > 5)}
