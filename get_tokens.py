#!/usr/bin/env python3
"""Get the access and refresh token for one bank from TrueLayer.

Run it on your own computer, not on the server. It needs the requests package, and
http://localhost:8080/callback as a redirect URI in your TrueLayer application.
"""
import getpass
import sys
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, quote, urlencode, urlparse

import requests

REDIRECT_URI = "http://localhost:8080/callback"


class CallbackHandler(BaseHTTPRequestHandler):
    """Receives the browser when TrueLayer sends it back"""
    code = None

    def do_GET(self):
        CallbackHandler.code = parse_qs(urlparse(self.path).query).get("code", [None])[0]
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Done. Go back to the terminal." if self.code else b"TrueLayer sent no code. Try again.")

    def log_message(self, format, *args):
        pass  # The address holds the code, so keep it out of the terminal


def main():
    client_id = input("TrueLayer client ID: ").strip()
    client_secret = getpass.getpass("TrueLayer client secret (hidden): ").strip()
    address = "https://auth.truelayer.com/?" + urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "scope": "info accounts balance cards transactions direct_debits standing_orders offline_access",
        "providers": "uk-ob-all",
    }, quote_via=quote)

    with HTTPServer(("localhost", 8080), CallbackHandler) as server:
        print(f"\nChoose your bank and approve access in the browser. If it did not open, go to:\n{address}\n")
        webbrowser.open(address)
        server.handle_request()
    if not CallbackHandler.code:
        sys.exit("TrueLayer sent no code. Try again.")

    response = requests.post("https://auth.truelayer.com/connect/token", data={
        "grant_type": "authorization_code",
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": REDIRECT_URI,
        "code": CallbackHandler.code,
    }, timeout=30)
    if not response.ok:
        sys.exit(f"TrueLayer refused the request: {response.text}")
    tokens = response.json()
    print("Paste these into Add provider. Anyone who has them can read this bank's data.")
    print(f"\nAccess token:\n{tokens['access_token']}\n\nRefresh token:\n{tokens['refresh_token']}")


if __name__ == "__main__":
    main()
