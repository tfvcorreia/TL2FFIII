import os
import unittest
from unittest.mock import patch

os.environ.setdefault("DATABASE_URL", "sqlite://")

from fastapi.testclient import TestClient

from app import login, main
from web_client import PASSWORD, logged_in_client

OPEN = {"/login", "/health", "/static"}


class LoginTests(unittest.TestCase):
    def setUp(self):
        for target, name, value in (
            (login.settings, "app_password", PASSWORD),
            (login.asyncio, "sleep", unittest.mock.AsyncMock()),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(main.app, follow_redirects=False)

    def log_in(self, password=PASSWORD, **headers):
        return self.client.post("/login", data={"password": password}, headers=headers)

    def test_every_route_needs_a_login(self):
        checked = 0
        for route in main.app.routes:
            if route.path in OPEN:
                continue
            path = route.path.replace("{provider_id}", "1").replace("{import_id}", "1")
            for method in route.methods - {"HEAD"}:
                response = self.client.request(method, path)
                self.assertEqual(response.status_code, 401 if path.startswith("/api/") else 303, (method, path))
                checked += 1
        self.assertGreater(checked, 30)

    def test_login_opens_the_app_and_logout_closes_it(self):
        response = self.log_in()
        self.assertEqual((response.status_code, response.headers["location"]), (303, "/"))
        self.assertIn("HttpOnly", response.headers["set-cookie"])
        self.assertNotIn("Secure", response.headers["set-cookie"])
        self.assertEqual(self.client.get("/docs").status_code, 200)
        self.client.post("/logout")
        self.assertEqual(self.client.get("/docs").status_code, 303)

    def test_cookie_is_secure_behind_an_https_proxy(self):
        self.assertIn("Secure", self.log_in(Origin="https://testserver").headers["set-cookie"])

    def test_wrong_passwords_are_refused_and_slowed(self):
        for password in ("", "wrong", "pässword", PASSWORD + " "):
            response = self.log_in(password)
            self.assertEqual(response.status_code, 401)
            self.assertNotIn("set-cookie", response.headers)
        self.assertEqual(login.asyncio.sleep.await_count, 4)

    def test_without_a_long_enough_password_nobody_gets_in(self):
        for password in ("", "short"):
            with patch.object(login.settings, "app_password", password):
                self.assertEqual(self.log_in(password).status_code, 401)
                self.client.cookies.set(login.COOKIE, login.new_session())
                self.assertEqual(self.client.get("/api/providers").status_code, 401)
                self.assertIn("APP_PASSWORD", self.client.get("/login").text)

    def test_forged_expired_and_old_sessions_are_refused(self):
        good = login.new_session()
        self.assertTrue(login.session_is_valid(good))
        expires, signature = good.split(".")
        for bad in ("", ".", "x", "x.y", "é.é", f"{int(expires) + 1}.{signature}", f"{expires}."):
            self.assertFalse(login.session_is_valid(bad), bad)
        with patch.object(login.time, "time", return_value=int(expires)):
            self.assertFalse(login.session_is_valid(good))
        for name in ("app_password", "secret_key"):
            with patch.object(login.settings, name, "another long password"):
                self.assertFalse(login.session_is_valid(good), name)

    def test_pages_are_not_kept_by_the_browser(self):
        self.assertEqual(logged_in_client(self).get("/docs").headers["cache-control"], "no-store")


if __name__ == "__main__":
    unittest.main()
