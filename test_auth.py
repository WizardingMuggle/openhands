#!/usr/bin/env python3
"""Tests for the one-time-code login on the local bridge.

Run with: python3 -m unittest -v test_auth
"""

from __future__ import annotations

import http.client
import json
import threading
import unittest

import server

CODE = "123456"
EMAIL = "dev@example.com"


class QuietHandler(server.Handler):
    def log_message(self, fmt, *args):  # keep the test output readable
        pass


class OtpLoginTests(unittest.TestCase):
    def setUp(self):
        self.saved = {
            name: getattr(server, name)
            for name in (
                "OTP_RESEND_COOLDOWN",
                "OTP_MAX_PER_WINDOW",
                "OTP_MAX_ATTEMPTS",
                "OTP_TTL_SECONDS",
                "SESSION_TTL_SECONDS",
                "OTP_DEV_MODE",
                "_generate_otp",
                "_deliver_otp",
            )
        }
        server.OTP_CHALLENGES.clear()
        server.SESSIONS.clear()
        server.OTP_REQUESTS.clear()
        server.OTP_RESEND_COOLDOWN = 0
        server.OTP_MAX_PER_WINDOW = 100
        server.OTP_MAX_ATTEMPTS = 5
        server.OTP_TTL_SECONDS = 300
        server.SESSION_TTL_SECONDS = 3600
        server.OTP_DEV_MODE = False
        server._generate_otp = lambda: CODE
        self.delivered: list[tuple[str, str]] = []
        server._deliver_otp = lambda email, code: self.delivered.append((email, code))

        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(5)
        for name, value in self.saved.items():
            setattr(server, name, value)
        server.OTP_CHALLENGES.clear()
        server.SESSIONS.clear()
        server.OTP_REQUESTS.clear()

    def call(self, method: str, path: str, body: dict | None = None, cookie: str | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if cookie:
            headers["Cookie"] = cookie
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        set_cookie = resp.getheader("Set-Cookie")
        conn.close()
        payload = json.loads(raw) if raw else None
        return resp.status, payload, set_cookie

    def request_code(self, email: str = EMAIL) -> dict:
        status, payload, _ = self.call("POST", "/api/auth/request-otp", {"email": email})
        self.assertEqual(status, 202, payload)
        return payload

    def login(self, email: str = EMAIL) -> str:
        challenge = self.request_code(email)
        status, payload, set_cookie = self.call(
            "POST",
            "/api/auth/verify-otp",
            {"challenge_id": challenge["challenge_id"], "code": CODE},
        )
        self.assertEqual(status, 200, payload)
        return set_cookie.split(";", 1)[0]

    # --- page and gating ---------------------------------------------------

    def test_login_page_is_served_without_a_session(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/")
        resp = conn.getresponse()
        body = resp.read().decode()
        conn.close()
        self.assertEqual(resp.status, 200)
        self.assertIn("One-time code", body)
        self.assertIn("Send code", body)

    def test_protected_endpoints_require_a_session(self):
        self.assertEqual(self.call("GET", "/api/status/abc")[0], 401)
        self.assertEqual(self.call("POST", "/api/branches", {"provider": "github", "repo": "a/b"})[0], 401)
        status, payload, _ = self.call("POST", "/api/run", {"repo": "a/b", "user_story": "x"})
        self.assertEqual(status, 401)
        self.assertIn("sign in", payload["error"])

    def test_session_endpoint_is_anonymous_friendly(self):
        status, payload, _ = self.call("GET", "/api/auth/session")
        self.assertEqual(status, 200)
        self.assertEqual(payload["authenticated"], False)
        self.assertIsNone(payload["email"])

    # --- code requests -----------------------------------------------------

    def test_invalid_email_is_rejected(self):
        for email in ("", "nope", "a@b", "two words@example.com"):
            status, payload, _ = self.call("POST", "/api/auth/request-otp", {"email": email})
            self.assertEqual(status, 400, email)
            self.assertIn("email", payload["error"])

    def test_request_delivers_a_code_and_normalizes_email(self):
        payload = self.request_code("  Dev@Example.COM ")
        self.assertEqual(payload["email"], EMAIL)
        self.assertEqual(payload["delivery"], "console")
        self.assertEqual(payload["expires_in"], 300)
        self.assertEqual(len(payload["challenge_id"]), 32)
        self.assertEqual(self.delivered, [(EMAIL, CODE)])
        self.assertNotIn("dev_code", payload)

    def test_dev_mode_returns_the_code(self):
        server.OTP_DEV_MODE = True
        payload = self.request_code()
        self.assertEqual(payload["dev_code"], CODE)

    def test_resend_cooldown_is_enforced(self):
        server.OTP_RESEND_COOLDOWN = 60
        self.request_code()
        status, payload, _ = self.call("POST", "/api/auth/request-otp", {"email": EMAIL})
        self.assertEqual(status, 429)
        self.assertIn("wait", payload["error"])

    def test_request_cap_per_window_is_enforced(self):
        server.OTP_MAX_PER_WINDOW = 2
        self.request_code()
        self.request_code()
        status, _, _ = self.call("POST", "/api/auth/request-otp", {"email": EMAIL})
        self.assertEqual(status, 429)

    def test_new_code_invalidates_the_previous_one(self):
        first = self.request_code()
        second = self.request_code()
        status, _, _ = self.call(
            "POST",
            "/api/auth/verify-otp",
            {"challenge_id": first["challenge_id"], "code": CODE},
        )
        self.assertEqual(status, 401)
        status, _, set_cookie = self.call(
            "POST",
            "/api/auth/verify-otp",
            {"challenge_id": second["challenge_id"], "code": CODE},
        )
        self.assertEqual(status, 200)
        self.assertIn(server.SESSION_COOKIE, set_cookie)

    # --- verification ------------------------------------------------------

    def test_full_login_flow_unlocks_the_api(self):
        challenge = self.request_code()
        status, _, set_cookie = self.call(
            "POST",
            "/api/auth/verify-otp",
            {"challenge_id": challenge["challenge_id"], "code": "000000"},
        )
        self.assertEqual(status, 401)

        status, payload, set_cookie = self.call(
            "POST",
            "/api/auth/verify-otp",
            {"challenge_id": challenge["challenge_id"], "code": CODE},
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["email"], EMAIL)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Strict", set_cookie)
        cookie = set_cookie.split(";", 1)[0]

        status, payload, _ = self.call("GET", "/api/auth/session", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertTrue(payload["authenticated"])
        self.assertEqual(payload["email"], EMAIL)

        # Authenticated requests now reach validation instead of the 401 gate.
        status, payload, _ = self.call(
            "POST", "/api/branches", {"provider": "github", "repo": "not a repo"}, cookie
        )
        self.assertEqual(status, 400, payload)

    def test_code_is_single_use(self):
        challenge = self.request_code()
        body = {"challenge_id": challenge["challenge_id"], "code": CODE}
        self.assertEqual(self.call("POST", "/api/auth/verify-otp", body)[0], 200)
        self.assertEqual(self.call("POST", "/api/auth/verify-otp", body)[0], 401)

    def test_expired_code_is_rejected(self):
        server.OTP_TTL_SECONDS = -1
        challenge = self.request_code()
        status, payload, _ = self.call(
            "POST",
            "/api/auth/verify-otp",
            {"challenge_id": challenge["challenge_id"], "code": CODE},
        )
        self.assertEqual(status, 401)
        self.assertIn("expired", payload["error"])

    def test_too_many_attempts_burns_the_code(self):
        server.OTP_MAX_ATTEMPTS = 2
        challenge = self.request_code()
        wrong = {"challenge_id": challenge["challenge_id"], "code": "000000"}
        self.assertEqual(self.call("POST", "/api/auth/verify-otp", wrong)[0], 401)
        self.assertEqual(self.call("POST", "/api/auth/verify-otp", wrong)[0], 429)
        right = {"challenge_id": challenge["challenge_id"], "code": CODE}
        self.assertEqual(self.call("POST", "/api/auth/verify-otp", right)[0], 401)

    def test_unknown_challenge_is_rejected(self):
        status, payload, _ = self.call(
            "POST", "/api/auth/verify-otp", {"challenge_id": "nope", "code": CODE}
        )
        self.assertEqual(status, 401)
        self.assertIn("invalid", payload["error"])

    # --- sessions ----------------------------------------------------------

    def test_logout_invalidates_the_session(self):
        cookie = self.login()
        status, payload, set_cookie = self.call("POST", "/api/auth/logout", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertFalse(payload["authenticated"])
        self.assertIn("Max-Age=0", set_cookie)
        self.assertEqual(self.call("GET", "/api/auth/session", cookie=cookie)[1]["authenticated"], False)
        self.assertEqual(self.call("POST", "/api/run", {"repo": "a/b", "user_story": "x"}, cookie)[0], 401)

    def test_expired_session_is_rejected(self):
        server.SESSION_TTL_SECONDS = -1
        cookie = self.login()
        status, payload, _ = self.call("GET", "/api/auth/session", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertFalse(payload["authenticated"])

    def test_unknown_endpoint_still_404s(self):
        self.assertEqual(self.call("POST", "/api/nope", {})[0], 404)
        self.assertEqual(self.call("GET", "/api/nope")[0], 404)


if __name__ == "__main__":
    unittest.main()
