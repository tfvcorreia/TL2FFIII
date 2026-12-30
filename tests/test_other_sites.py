import os
import unittest
from unittest.mock import patch

os.environ.setdefault("DATABASE_URL", "sqlite://")

from fastapi.testclient import TestClient

from app import main


class OtherSiteTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app, base_url="http://192.168.1.10:3000")
        sync = patch.object(main, "scheduled_sync", return_value=[])
        self.sync = sync.start()
        self.addCleanup(sync.stop)

    def status(self, **headers):
        return self.client.post("/api/sync", headers={k.replace("_", "-"): v for k, v in headers.items()}).status_code

    def test_changes_from_other_websites_are_blocked(self):
        for headers in (
            {"Origin": "https://other.example"},
            {"Origin": "http://192.168.1.10:8080"},
            {"Origin": "null"},
            {"Sec_Fetch_Site": "cross-site"},
            {"Sec_Fetch_Site": "same-site", "Origin": "http://192.168.1.10:3000"},
        ):
            self.assertEqual(self.status(**headers), 403, headers)
        self.sync.assert_not_called()

    def test_the_app_itself_and_scripts_still_work(self):
        for headers in (
            {"Origin": "http://192.168.1.10:3000"},
            {"Sec_Fetch_Site": "same-origin", "Origin": "https://name-a-proxy-changed.example"},
            {},
        ):
            self.assertEqual(self.status(**headers), 200, headers)

    def test_every_kind_of_change_is_covered(self):
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            response = self.client.request(method, "/api/providers/1", headers={"Origin": "https://other.example"})
            self.assertEqual(response.status_code, 403, method)

    def test_other_websites_cannot_show_the_app_in_a_frame(self):
        self.assertEqual(self.client.get("/health").headers["X-Frame-Options"], "DENY")


if __name__ == "__main__":
    unittest.main()
