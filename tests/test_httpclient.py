"""Every outbound HTTP client refuses redirects, fail closed.

A followed 30x re-applies none of the caller's checks and re-sends custom
headers (here: the signature headers) to the new host. For each client, a
local server answers with each redirect status and points at a second listener;
the listener must see no connection and no header.
"""
import os
import re
import sys
import threading
import time
import unittest
from urllib import request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from justikey import anchor, disclosure, httpclient, transport  # noqa: E402
from redirect_harness import Listener, non_loopback_ip, redirecting_server  # noqa: E402

STATUSES = (301, 302, 303, 307, 308)


class _RedirectCase(unittest.TestCase):
    def setUp(self):
        self.servers = []
        self.targets = {"loopback-alias": ("127.0.0.2", Listener("127.0.0.2"))}
        ip = non_loopback_ip()
        if ip:
            self.targets["non-loopback"] = (ip, Listener("0.0.0.0"))

    def tearDown(self):
        for _, listener in self.targets.values():
            listener.close()
        for server in self.servers:
            server.shutdown()
            server.server_close()

    def redirector(self, status, location):
        server, seen = redirecting_server(status, lambda: location)
        self.servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}", seen

    def locations(self):
        for name, (host, listener) in self.targets.items():
            yield f"http-{name}", f"http://{host}:{listener.port}/x"
            yield f"https-{name}", f"https://{host}:{listener.port}/x"

    def assert_nothing_arrived(self):
        time.sleep(0.3)
        for name, (_, listener) in self.targets.items():
            self.assertEqual(listener.connections, 0, f"a connection reached {name}")
            self.assertEqual(listener.received, b"", f"bytes reached {name}")
            self.assertNotIn(b"x-justikey", listener.received.lower())

    def cases(self):
        """(status, label, url, seen) for every status and redirect target."""
        return [(status, label) + self.redirector(status, location)
                for status in STATUSES for label, location in self.locations()]


class DisclosureClientTest(_RedirectCase):
    def client(self, url):
        return disclosure.RemoteDisclosureService(url, "app", "client-secret", timeout=5)

    def test_a_signed_post_that_is_redirected_raises_and_leaks_nothing(self):
        for status, label, url, seen in self.cases():
            with self.subTest(status=status, target=label):
                with self.assertRaises(disclosure.DisclosureError) as ctx:
                    self.client(url)._post("/blind-index", {"plate": "ABC123"})
                self.assertIn("redirected", str(ctx.exception))
                self.assertEqual(len(seen), 1)      # only the configured service
                self.assertIn("x-justikey-signature", {k.lower() for k in seen[0]})   # it *was* signed
        self.assert_nothing_arrived()

    def test_fetching_the_public_key_does_not_follow_a_redirect(self):
        for status, label, url, seen in self.cases():
            with self.subTest(status=status, target=label):
                with self.assertRaises(disclosure.DisclosureError):
                    disclosure.fetch_key_info(url, timeout=5)
                self.assertEqual(len(seen), 1)
        self.assert_nothing_arrived()


class CustodianClientTest(_RedirectCase):
    def test_a_redirected_custodian_request_raises_and_leaks_nothing(self):
        for status, label, url, seen in self.cases():
            with self.subTest(status=status, target=label):
                client = transport.HttpTransport(url, "app", "client-secret", timeout=5)
                with self.assertRaises(transport.TransportError) as ctx:
                    client.request("search-token", {"plate": "ABC123"})
                self.assertIn("redirected", str(ctx.exception))
                self.assertEqual(len(seen), 1)
        self.assert_nothing_arrived()


class WitnessClientsTest(_RedirectCase):
    def test_the_anchor_submitter_does_not_follow_a_redirect(self):
        import io
        import contextlib
        for status, label, url, seen in self.cases():
            with self.subTest(status=status, target=label):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    anchor.submit_to_witness({"seq": 1}, url, timeout=5)
                    deadline = time.time() + 5
                    while not seen and time.time() < deadline:
                        time.sleep(0.05)
                    time.sleep(0.2)
                self.assertEqual(len(seen), 1)
                self.assertIn("witness submission failed", err.getvalue())
        self.assert_nothing_arrived()

    def test_the_independent_verifier_does_not_follow_a_redirect(self):
        import verify_audit
        for status, label, url, seen in self.cases():
            with self.subTest(status=status, target=label):
                with self.assertRaises(verify_audit.RedirectRefused):
                    verify_audit.fetch_witness_anchors(url, timeout=5)
                self.assertEqual(len(seen), 1)
        self.assert_nothing_arrived()

    def test_the_verifiers_private_handler_matches_the_shared_one(self):
        # verify_audit imports nothing from the app, so it carries a copy.
        import verify_audit
        for status in STATUSES:
            for handler, error in ((verify_audit._NoRedirects(), verify_audit.RedirectRefused),
                                   (httpclient.NoRedirects(), httpclient.RedirectRefused)):
                with self.assertRaises(error):
                    getattr(handler, f"http_error_{status}")(None, None, status, "", {})
                with self.assertRaises(error):
                    handler.redirect_request(None, None, status, "", {}, "http://x/")


class SameOriginRedirectsTest(_RedirectCase):
    """The demo plays a browser: it may follow redirects within the app only."""

    def test_a_cross_origin_redirect_is_refused_and_nothing_arrives(self):
        for status, label, url, seen in self.cases():
            with self.subTest(status=status, target=label):
                opener = httpclient.build_opener(httpclient.SameOriginRedirects())
                with self.assertRaises(httpclient.RedirectRefused):
                    opener.open(request.Request(url + "/login", data=b"a=b", method="POST"), timeout=5)
                self.assertEqual(len(seen), 1)
        self.assert_nothing_arrived()

    def test_a_same_origin_redirect_is_followed(self):
        import http.server

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/start":
                    self.send_response(303)
                    self.send_header("Location", "/dashboard")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    body = b"landed"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            def log_message(self, *a):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        opener = httpclient.build_opener(httpclient.SameOriginRedirects())
        with opener.open(f"http://127.0.0.1:{server.server_address[1]}/start", timeout=5) as r:
            self.assertEqual(r.read(), b"landed")


class SharedHelperTest(unittest.TestCase):
    def test_the_default_handler_is_replaced(self):
        for opener in (httpclient.build_opener(),
                       httpclient.build_opener(request.HTTPCookieProcessor())):
            redirects = [h for h in opener.handlers
                         if isinstance(h, request.HTTPRedirectHandler)]
            self.assertEqual(len(redirects), 1)
            self.assertIsInstance(redirects[0], httpclient.NoRedirects)


class NoStockUrlopenLeftTest(unittest.TestCase):
    """Grep the repo: no module may open a URL with urllib's default handlers."""

    # These build their own opener on purpose; each says why where it does.
    OWN_OPENER = {"justikey/httpclient.py", "justikey/edge_transport.py",
                  "scripts/verify_audit.py"}
    CALL = re.compile(r"(?<![\w.])((?:\w+\.)*)(urlopen|build_opener)\(")

    def test_every_call_goes_through_a_refusing_opener(self):
        offenders = []
        for base in ("justikey", "scripts"):
            for dirpath, _, files in os.walk(os.path.join(ROOT, base)):
                for name in files:
                    if not name.endswith(".py"):
                        continue
                    path = os.path.join(dirpath, name)
                    rel = os.path.relpath(path, ROOT).replace(os.sep, "/")
                    if rel in self.OWN_OPENER:
                        continue
                    with open(path, encoding="utf-8") as fh:
                        for lineno, line in enumerate(fh, 1):
                            code = line.split("#", 1)[0]
                            if code.lstrip().startswith(("def ", "class ")):
                                continue
                            for m in self.CALL.finditer(code):
                                prefix = m.group(1).rstrip(".")
                                if prefix.split(".")[-1] not in ("httpclient", "transport"):
                                    offenders.append(f"{rel}:{lineno}: {code.strip()}")
        self.assertEqual(offenders, [])

    def test_the_own_opener_modules_install_a_refusing_handler(self):
        for rel in self.OWN_OPENER - {"justikey/httpclient.py"}:
            with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
                self.assertIn("NoRedirects", fh.read(), rel)


if __name__ == "__main__":
    unittest.main()
