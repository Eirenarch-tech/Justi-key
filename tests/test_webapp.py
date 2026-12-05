"""The HTTP handler itself, driven over a real socket.

Nothing else in the suite sends a raw, non-Content-Length request or checks
CSRF enforcement from the HTTP side rather than by reading the code -- which
is exactly how two real bugs shipped unnoticed: the original logout-CSRF
break (PR #3), and an HTTP request-smuggling gap where Transfer-Encoding was
silently accepted with an empty body, leaving unread chunk bytes to
desynchronize the next request on a reused keep-alive connection.
"""
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.cookiejar import CookieJar
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from justikey import config, db, models, seed, webapp  # noqa: E402


class WebappTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "justikey.db")
        self._saved_db = config.DB_PATH
        config.DB_PATH = self.path
        self.addCleanup(setattr, config, "DB_PATH", self._saved_db)

        db.init_db(self.path)
        seed.seed(self.path)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), webapp.Handler)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def raw_connection(self):
        return socket.create_connection(("127.0.0.1", self.port), timeout=5)

    def opener(self):
        jar = CookieJar()
        return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar)), jar

    def get(self, opener, path):
        with opener.open(self.base + path, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")

    def post(self, opener, path, fields):
        data = urllib.parse.urlencode(fields).encode()
        req = urllib.request.Request(self.base + path, data=data, method="POST")
        try:
            with opener.open(req, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")


import urllib.error  # noqa: E402
import urllib.parse  # noqa: E402


class TestTransferEncodingIsRefused(WebappTest):
    def test_a_chunked_post_is_rejected_before_it_can_desync_the_connection(self):
        """The regression test for the smuggling bug: a chunked POST must be
        refused outright, and must not leave unread bytes on the connection
        for the next request to be misparsed against."""
        conn = self.raw_connection()
        self.addCleanup(conn.close)
        request = (
            b"POST /healthz HTTP/1.1\r\n"
            b"Host: localhost\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"Content-Type: text/plain\r\n"
            b"\r\n"
            b"5\r\nhello\r\n0\r\n\r\n"
            b"GET /healthz HTTP/1.1\r\n"
            b"Host: localhost\r\n\r\n"
        )
        conn.sendall(request)
        conn.settimeout(3)
        chunks = []
        try:
            while True:
                data = conn.recv(4096)
                if not data:
                    break
                chunks.append(data)
        except socket.timeout:
            pass
        response = b"".join(chunks).decode("utf-8", errors="replace")
        self.assertIn("400", response.split("\r\n", 1)[0])
        self.assertIn("Transfer-Encoding", response)
        # The smuggled second request must never have been parsed and
        # answered on this same connection.
        self.assertNotIn("/dashboard", response)
        self.assertEqual(response.count("HTTP/1.1"), 1,
                         "a second response means the connection desynced")


class TestCsrfIsEnforced(WebappTest):
    def _logged_in_opener(self):
        opener, jar = self.opener()
        _, login_html = self.get(opener, "/login")
        login_token = re.search(
            r'name="login_csrf_token" value="([^"]+)"', login_html).group(1)
        self.post(opener, "/login", {
            "username": "officer1", "password": "Requester#2026!",
            "login_csrf_token": login_token})
        _, totp_html = self.get(opener, "/login/totp")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', totp_html).group(1)
        from justikey import crypto_utils
        conn = db.get_connection(self.path)
        try:
            user = models.get_user_by_username(conn, "officer1")
            secret = models.totp_secret_for(conn, user)
        finally:
            conn.close()
        code = crypto_utils.totp_now(secret)
        status, body = self.post(opener, "/login/totp", {"csrf_token": csrf, "code": code})
        self.assertEqual(status, 200)
        self.assertIn("Dashboard", body)
        return opener

    def test_logout_without_a_csrf_token_is_refused(self):
        opener = self._logged_in_opener()
        status, body = self.post(opener, "/logout", {})
        self.assertEqual(status, 403)
        self.assertIn("CSRF", body)

    def test_logout_with_the_real_token_succeeds(self):
        opener = self._logged_in_opener()
        _, dash = self.get(opener, "/dashboard")
        token = re.search(r'name="csrf_token" value="([^"]+)"', dash).group(1)
        status, _ = self.post(opener, "/logout", {"csrf_token": token})
        self.assertEqual(status, 200)

    def test_login_without_the_login_csrf_cookie_is_refused(self):
        """A cross-site POST carries no cookie of its own to match, so a
        forged login attempt (login CSRF) must not complete."""
        opener, jar = self.opener()
        status, body = self.post(opener, "/login", {
            "username": "officer1", "password": "Requester#2026!",
            "login_csrf_token": "forged-value-with-no-matching-cookie"})
        self.assertEqual(status, 200)
        self.assertIn("timed out", body)
        self.assertEqual(len(jar), 1)          # only the fresh login_csrf cookie
        # And no session was actually started.
        status, body = self.get(opener, "/dashboard")
        self.assertIn("Sign in", body)

    def test_login_with_the_real_double_submit_token_proceeds(self):
        """urllib follows the 302 automatically, landing on the TOTP step --
        which is itself proof the password check passed."""
        opener, jar = self.opener()
        _, login_html = self.get(opener, "/login")
        token = re.search(r'name="login_csrf_token" value="([^"]+)"', login_html).group(1)
        status, body = self.post(opener, "/login", {
            "username": "officer1", "password": "Requester#2026!",
            "login_csrf_token": token})
        self.assertEqual(status, 200)
        self.assertIn("Two-factor verification", body)


if __name__ == "__main__":
    unittest.main()
