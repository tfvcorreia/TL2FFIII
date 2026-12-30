import asyncio
import hashlib
import hmac
import logging
import time
from functools import lru_cache

from app.config import settings

logger = logging.getLogger(__name__)

COOKIE = "session"
SESSION_SECONDS = 30 * 24 * 60 * 60
MIN_PASSWORD_LENGTH = 12

# Held while a password is checked, so guesses cannot run side by side.
# shortcut: a flood of guesses also slows the owner's login, limit by address if that ever happens
attempt_lock = asyncio.Lock()


def password_is_set() -> bool:
    return len(settings.app_password) >= MIN_PASSWORD_LENGTH


async def password_matches(password: str) -> bool:
    """Check a password, allowing about one wrong guess a second"""
    async with attempt_lock:
        if password_is_set() and hmac.compare_digest(password.encode(), settings.app_password.encode()):
            return True
        logger.warning("Wrong password entered on the login page")
        await asyncio.sleep(1)
        return False


@lru_cache(maxsize=1)
def signing_key(password: str, secret_key: str) -> bytes:
    # Made from the password, so changing the password logs every browser out
    return hashlib.scrypt(password.encode(), salt=secret_key.encode(), n=2**14, r=8, p=1)


def sign(expires: str) -> str:
    key = signing_key(settings.app_password, settings.secret_key)
    return hmac.new(key, expires.encode(), hashlib.sha256).hexdigest()


def new_session() -> str:
    expires = str(int(time.time()) + SESSION_SECONDS)
    return f"{expires}.{sign(expires)}"


def session_is_valid(session: str) -> bool:
    expires, _, signature = session.partition(".")
    return (
        password_is_set()
        and hmac.compare_digest(signature.encode(), sign(expires).encode())
        and int(expires) > time.time()
    )
