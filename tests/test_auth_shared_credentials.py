"""
Tests for several torium processes sharing one credentials.json.

The Schibsted refresh token rotates on every use. Each Claude session starts
its own stdio server, so a server must pick up a token that another one has
already rotated instead of replaying the stale copy it holds in memory.

FakeLogin stands in for the three login endpoints and accepts only the newest
refresh token. No network, and the real credentials file is never touched.

Run: python -m unittest tests.test_auth_shared_credentials -v
"""

import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import requests

from torium import auth
from torium.auth import ToriAuth


class FakeLogin:
    def __init__(self, token: str):
        self.valid = token
        self.count = 0
        self.exchange_down = False
        self.delay = 0.0
        self._lock = threading.Lock()

    def post(self, url, **kwargs):
        if url.endswith("/oauth/token"):
            time.sleep(self.delay)
            with self._lock:
                if kwargs["data"]["refresh_token"] != self.valid:
                    return self._response(400, {"error": "invalid_grant"})
                self.count += 1
                self.valid = f"token-{self.count}"
                return self._response(
                    200, {"access_token": "access", "refresh_token": self.valid}
                )
        if url.endswith("/oauth/exchange"):
            if self.exchange_down:
                return self._response(503, {})
            return self._response(200, {"data": {"code": "spid"}})
        return self._response(200, {"token": {"value": f"bearer-{self.count}"}, "userId": 7})

    @staticmethod
    def _response(status, body):
        resp = requests.Response()
        resp.status_code = status
        resp._content = json.dumps(body).encode()
        return resp


class SharedCredentialsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "credentials.json")
        self.login = FakeLogin("token-0")
        env = {k: v for k, v in os.environ.items() if k != "TORI_REFRESH_TOKEN"}
        for patcher in (
            mock.patch.object(auth, "CREDENTIALS_PATH", self.path),
            mock.patch.object(auth.requests, "post", self.login.post),
            mock.patch.dict(os.environ, env, clear=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        auth.save_credentials("token-0", 7)

    def saved_token(self):
        with open(self.path) as f:
            return json.load(f)["refresh_token"]

    def test_uses_token_rotated_by_another_server(self):
        first, second = ToriAuth(), ToriAuth()
        first.refresh()
        self.assertEqual(second.refresh(), "bearer-2")

    def test_simultaneous_refreshes_all_succeed(self):
        self.login.delay = 0.1
        servers = [ToriAuth() for _ in range(4)]
        errors = []

        def run(server):
            try:
                server.refresh()
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=run, args=(s,)) for s in servers]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(self.saved_token(), self.login.valid)

    def test_rotated_token_survives_failure_later_in_login(self):
        server = ToriAuth()
        self.login.exchange_down = True
        with self.assertRaises(requests.HTTPError):
            server.refresh()
        self.assertEqual(self.saved_token(), self.login.valid)
        self.login.exchange_down = False
        self.assertEqual(ToriAuth().refresh(), "bearer-2")

    def test_explicit_token_ignores_credentials_file(self):
        self.login.valid = "remote-user-token"
        server = ToriAuth("remote-user-token", save_on_refresh=False)
        self.assertEqual(server.refresh(), "bearer-1")
        self.assertEqual(self.saved_token(), "token-0")


if __name__ == "__main__":
    unittest.main()
