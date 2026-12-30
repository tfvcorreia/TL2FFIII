from unittest.mock import patch

from fastapi.testclient import TestClient

from app import login, main

PASSWORD = "a long test password"


def logged_in_client(case, **options):
    """A client that has logged in; the test password is removed when the test ends"""
    password = patch.object(login.settings, "app_password", PASSWORD)
    password.start()
    case.addCleanup(password.stop)
    return TestClient(main.app, cookies={login.COOKIE: login.new_session()}, **options)
