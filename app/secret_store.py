import base64
import hashlib
import logging
from functools import lru_cache
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import Text, text
from sqlalchemy.types import TypeDecorator

from app.config import settings

logger = logging.getLogger(__name__)

PREFIX = "encrypted:v1:"
# Anyone who knows the alert address can read the alerts
SECRET_SETTINGS = ("truelayer_client_secret", "firefly_token", "alert_address")
MIN_KEY_LENGTH = 16
# Values this project's own guides have used, so anyone can know them
EXAMPLE_KEYS = {
    "change-this-secret-key", "change-this-in-production", "change-this-to-random-string",
    "generate-a-random-secret-key-here", "GENERATE_RANDOM_STRING_HERE",
}
# Every place a secret is saved: table, column and which rows
SAVED = (
    ("providers", "access_token", "1 = 1"),
    ("providers", "refresh_token", "1 = 1"),
    ("settings", "value", "key IN ('{}')".format("', '".join(SECRET_SETTINGS))),
)


def key_is_set() -> bool:
    return len(settings.secret_key) >= MIN_KEY_LENGTH and settings.secret_key not in EXAMPLE_KEYS


@lru_cache(maxsize=1)
def cipher(secret_key: str) -> Fernet:
    # The salt must never change, or saved tokens can no longer be read
    key = hashlib.scrypt(secret_key.encode(), salt=b"tl2ffiii saved tokens", n=2**14, r=8, p=1, dklen=32)
    return Fernet(base64.urlsafe_b64encode(key))


def encrypt(value: Optional[str]) -> Optional[str]:
    """Encrypt a secret, or leave it as it is while SECRET_KEY is not set"""
    if value is None or not key_is_set():
        return value
    return PREFIX + cipher(settings.secret_key).encrypt(value.encode()).decode()


def decrypt(value: Optional[str]) -> Optional[str]:
    """Read a saved secret. None means that it was encrypted with another SECRET_KEY."""
    if value is None or not value.startswith(PREFIX):
        return value
    if not key_is_set():
        return None
    try:
        return cipher(settings.secret_key).decrypt(value[len(PREFIX):].encode()).decode()
    except InvalidToken:
        return None


class EncryptedText(TypeDecorator):
    """Text that is encrypted in the database and plain in Python"""
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return encrypt(value)

    def process_result_value(self, value, dialect):
        return decrypt(value)


def saved_secrets(connection):
    """Every saved secret as it is in the database: table, column, row and value"""
    for table, column, rows in SAVED:
        for row_id, value in connection.execute(text(f"SELECT id, {column} FROM {table} WHERE {rows}")).all():
            if value:
                yield table, column, row_id, value


def encrypt_saved_secrets(engine):
    """Encrypt secrets that were saved in plain text by earlier versions or without a SECRET_KEY"""
    if not key_is_set():
        logger.warning("SECRET_KEY is not set, is an example or is too short, so saved tokens are not encrypted")
        return
    with engine.begin() as connection:
        plain = [secret for secret in saved_secrets(connection) if not secret[3].startswith(PREFIX)]
        for table, column, row_id, value in plain:
            connection.execute(
                text(f"UPDATE {table} SET {column} = :value WHERE id = :id"), {"value": encrypt(value), "id": row_id}
            )
    if plain:
        logger.info("Encrypted %s saved secrets", len(plain))
        if engine.dialect.name == "sqlite":
            # SQLite keeps old values in unused parts of the file until it is rebuilt
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
                connection.execute(text("VACUUM"))


def secrets_problem(connection) -> Optional[str]:
    """What stops saved secrets from being protected or read: 'unreadable', 'no key' or None"""
    if any(decrypt(value) is None for *_, value in saved_secrets(connection)):
        return "unreadable"
    return None if key_is_set() else "no key"
