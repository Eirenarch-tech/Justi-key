"""Edge transport hardening: signed ingest by default, HTTPS only off-box,
certificate pinning, optional mutual TLS, and an encrypted send buffer."""
import datetime
import ipaddress
import json
import os
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import timedelta
from urllib import error, request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import edge_agent as agent  # noqa: E402
from _signing import signed_headers  # noqa: E402
from justikey import config, crypto_store, db, edge_transport as transport  # noqa: E402
from justikey import models, timeutil, webapp  # noqa: E402

SKIP = not crypto_store.CRYPTOGRAPHY_AVAILABLE


def make_cert(common_name="localhost", client=False):
    """A throw-away self-signed certificate and key, as PEM bytes."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    builder = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
               .public_key(key.public_key()).serial_number(x509.random_serial_number())
               .not_valid_before(now - timedelta(minutes=1))
               .not_valid_after(now + timedelta(days=2)))
    if not client:
        builder = builder.add_extension(x509.SubjectAlternativeName([
            x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False)
    cert = builder.sign(key, hashes.SHA256())
    return (cert.public_bytes(serialization.Encoding.PEM),
            key.private_bytes(serialization.Encoding.PEM,
                              serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()))


def good_observation(plate="ABC123"):
    return {"plate": plate, "captured_at": timeutil.to_canonical(timeutil.now()),
            "camera_id": "CAM-1", "confidence": 0.99, "location": "Gate",
            "source_id": "edge", "agreement_count": 3}


class UrlPolicyTest(unittest.TestCase):
    def test_https_is_always_allowed(self):
        transport.check_ingest_url("https://justikey.example")

    def test_plain_http_is_allowed_only_on_this_machine(self):
        for url in ("http://127.0.0.1:8080", "http://localhost:8080", "http://[::1]:8080"):
            transport.check_ingest_url(url)

    def test_plain_http_to_another_host_is_refused(self):
        for url in ("http://10.0.0.5:8080", "http://justikey.example", "http://192.168.1.9"):
            with self.assertRaises(transport.TransportError, msg=url):
                transport.check_ingest_url(url)

    def test_the_lab_flag_is_the_only_way_through(self):
        transport.check_ingest_url("http://10.0.0.5", allow_insecure=True)

    def test_other_schemes_are_refused(self):
        with self.assertRaises(transport.TransportError):
            transport.check_ingest_url("ftp://example.com")

    def test_the_pin_must_be_a_sha256(self):
        with self.assertRaises(transport.TransportError):
            transport.normalize_pin("abcd")
        pin = "ab" * 32
        self.assertEqual(transport.normalize_pin("sha256:" + pin.upper()), pin)


class FlushRefusalsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.buf = agent.Buffer(os.path.join(self.dir, "buf.jsonl"))
        self.buf.add(good_observation())

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_flush_will_not_send_plain_http_off_box(self):
        with self.assertRaises(transport.TransportError):
            agent.flush(self.buf, "http://10.0.0.5:8080", "secret", 10, key_id="gate")
        self.assertEqual(len(self.buf), 1)

    def test_flush_will_not_send_unsigned_by_default(self):
        with self.assertRaises(transport.TransportError):
            agent.flush(self.buf, "http://127.0.0.1:1", "secret", 10)
        self.assertEqual(len(self.buf), 1)


class _ServerTestCase(unittest.TestCase):
    """A real ingest server, in this process, on a throw-away database."""

    tls = False
    client_ca = False

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "justikey.db")
        self._saved = (config.DB_PATH, config.LAB_ALLOW_UNSIGNED_INGEST)
        config.DB_PATH = self.path
        config.LAB_ALLOW_UNSIGNED_INGEST = False
        db.init_db(self.path)
        conn = db.get_connection(self.path)
        sid = models.create_source(conn, "gate", "Gate", auth_mode="hmac")
        self.secret = models.issue_source_credential(conn, sid, "edge")
        bearer = models.create_source(conn, "old-lab", "Old lab", auth_mode="bearer")
        self.bearer_key = models.issue_source_credential(conn, bearer, "old")
        conn.close()

        kwargs = {}
        self.server_pem = None
        if self.tls:
            cert_pem, key_pem = make_cert()
            self.server_pem = os.path.join(self.dir, "server.pem")
            with open(self.server_pem, "wb") as fh:
                fh.write(cert_pem + key_pem)
            kwargs.update(tls_cert=self.server_pem)
            self.server_cert = os.path.join(self.dir, "server-cert.pem")
            with open(self.server_cert, "wb") as fh:
                fh.write(cert_pem)
        if self.client_ca:
            ccert, ckey = make_cert("device-1", client=True)
            self.client_cert = os.path.join(self.dir, "client-cert.pem")
            self.client_key = os.path.join(self.dir, "client-key.pem")
            with open(self.client_cert, "wb") as fh:
                fh.write(ccert)
            with open(self.client_key, "wb") as fh:
                fh.write(ckey)
            kwargs.update(client_ca=self.client_cert)
        self.server = webapp.make_server("127.0.0.1", 0, **kwargs)
        self.port = self.server.server_address[1]
        scheme = "https" if self.tls else "http"
        self.url = f"{scheme}://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        config.DB_PATH, config.LAB_ALLOW_UNSIGNED_INGEST = self._saved
        shutil.rmtree(self.dir, ignore_errors=True)

    def stored(self):
        conn = db.get_connection(self.path)
        try:
            return models.count_events(conn)
        finally:
            conn.close()

    def audit_reasons(self):
        conn = db.get_connection(self.path)
        try:
            rows = conn.execute(
                "SELECT details FROM audit_log WHERE event_type='ingest_denied'").fetchall()
            return [json.loads(r["details"]).get("reason") for r in rows]
        finally:
            conn.close()

    def raw_post(self, body, headers):
        req = request.Request(self.url + "/ingest", data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        for k, v in headers.items():
            req.add_header(k, v)
        try:
            with request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read().decode()
        except error.HTTPError as exc:
            return exc.code, exc.read().decode()

    def batch(self, plate="ABC123"):
        return json.dumps({"observations": [good_observation(plate)]}).encode()


@unittest.skipIf(SKIP, "signing sources require encryption at rest")
class SignedIngestByDefaultTest(_ServerTestCase):
    def test_the_agent_signs_and_the_server_accepts(self):
        buf = agent.Buffer(os.path.join(self.dir, "b.jsonl"))
        buf.add(good_observation())
        sent, remaining = agent.flush(buf, self.url, self.secret, 10, key_id="gate")
        self.assertEqual((sent, remaining), (1, 0))
        self.assertEqual(self.stored(), 1)

    def test_an_unsigned_request_is_refused_by_default(self):
        status, body = self.raw_post(self.batch(), {"X-API-Key": self.bearer_key})
        self.assertEqual(status, 401)
        self.assertIn("signed requests are required", body)
        self.assertEqual(self.stored(), 0)
        self.assertIn("unsigned request refused", self.audit_reasons())

    def test_an_unsigned_request_is_accepted_only_with_the_lab_override(self):
        config.LAB_ALLOW_UNSIGNED_INGEST = True
        status, _ = self.raw_post(self.batch(), {"X-API-Key": self.bearer_key})
        # The override lets the request in, but a bearer key cannot vouch for
        # the sender's agreement_count, so a single read is still discarded.
        self.assertEqual(status, 200)
        self.assertEqual(self.stored(), 0)

    def test_a_signed_source_may_assert_agreement(self):
        body = self.batch()
        status, _ = self.raw_post(body, signed_headers("gate", self.secret, body))
        self.assertEqual(status, 201)

    def test_a_forged_agreement_count_from_a_bearer_key_is_ignored(self):
        config.LAB_ALLOW_UNSIGNED_INGEST = True
        one = good_observation()
        one["agreement_count"] = 99
        body = json.dumps({"observations": [one]}).encode()
        status, text = self.raw_post(body, {"X-API-Key": self.bearer_key})
        self.assertEqual(status, 200)
        self.assertIn('"discarded_low_certainty": 1', text)
        self.assertEqual(self.stored(), 0)

    def test_a_captured_request_cannot_be_replayed(self):
        body = self.batch()
        headers = signed_headers("gate", self.secret, body)
        first, _ = self.raw_post(body, headers)
        second, text = self.raw_post(body, headers)
        self.assertEqual(first, 201)
        self.assertEqual(second, 401)
        self.assertIn("replay", text)
        self.assertEqual(self.stored(), 1)

    def test_an_edited_body_fails_the_signature(self):
        body = self.batch("ABC123")
        headers = signed_headers("gate", self.secret, body)
        status, text = self.raw_post(self.batch("ZZZ999"), headers)
        self.assertEqual(status, 401)
        self.assertIn("signature", text)
        self.assertEqual(self.stored(), 0)

    def test_a_stale_timestamp_is_refused(self):
        body = self.batch()
        headers = signed_headers("gate", self.secret, body)
        old = (timeutil.now() - timedelta(hours=1)).isoformat()
        headers["X-JustiKey-Timestamp"] = old
        status, _ = self.raw_post(body, headers)
        self.assertEqual(status, 401)

    def test_a_rejected_credential_is_held_not_dropped(self):
        buf = agent.Buffer(os.path.join(self.dir, "b.jsonl"))
        buf.add(good_observation())
        sent, remaining = agent.flush(buf, self.url, "wrong-secret", 10, key_id="gate")
        self.assertEqual((sent, remaining), (0, 1))
        self.assertEqual(len(buf), 1)

    def test_each_retry_is_a_fresh_signed_request(self):
        a = signed_headers("gate", self.secret, b"{}")
        b = signed_headers("gate", self.secret, b"{}")
        self.assertNotEqual(a["X-JustiKey-Nonce"], b["X-JustiKey-Nonce"])


def _non_loopback_ip():
    """This machine's outward-facing address, or None if it has none."""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()
    return None if ip.startswith("127.") else ip


class _Listener:
    """A raw TCP listener that records every connection and every byte."""

    def __init__(self, host):
        import socket
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((host, 0))
        self.sock.listen(5)
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self.connections = 0
        self.received = b""
        self._stop = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                continue
            self.connections += 1
            conn.settimeout(0.2)
            try:
                self.received += conn.recv(65536)
            except OSError:
                pass
            conn.close()

    def close(self):
        self._stop = True
        self._thread.join(2)
        self.sock.close()


def _redirecting_server(status, location_for):
    """A loopback http server that answers every POST with `status` + Location."""
    import http.server
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            seen.append(dict(self.headers))
            self.send_response(status)
            self.send_header("Location", location_for())
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_POST  # GET clients (public-key fetch, witness read) too

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen


class RefuseRedirectsTest(unittest.TestCase):
    """A 30x from the ingest server must never be followed.

    Following one would skip the URL policy and TLS pinning for the new host
    and re-send the signature headers or bearer key there.
    """

    STATUSES = (301, 302, 303, 307, 308)

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.cleanups = []
        # 127.0.0.2 is a different loopback address: a connection there is
        # still visible to this test, and it is never the ingest URL.
        self.targets = {"loopback-alias": ("127.0.0.2", _Listener("127.0.0.2"))}
        ip = _non_loopback_ip()
        if ip:
            self.targets["non-loopback"] = (ip, _Listener("0.0.0.0"))

    def tearDown(self):
        for _, listener in self.targets.values():
            listener.close()
        for server in self.cleanups:
            server.shutdown()
            server.server_close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def _redirector(self, status, location):
        server, seen = _redirecting_server(status, lambda: location)
        self.cleanups.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}", seen

    def _locations(self):
        for name, (host, listener) in self.targets.items():
            yield f"http-{name}", f"http://{host}:{listener.port}/ingest", listener
            yield f"https-{name}", f"https://{host}:{listener.port}/ingest", listener

    def _request(self, url, headers):
        req = request.Request(url + "/ingest", data=b'{"observations": []}', method="POST")
        req.add_header("Content-Type", "application/json")
        for k, v in headers.items():
            req.add_header(k, v)
        return req

    def _assert_nothing_arrived(self):
        import time
        time.sleep(0.3)
        for name, (_, listener) in self.targets.items():
            self.assertEqual(listener.connections, 0, f"a connection reached {name}")
            self.assertEqual(listener.received, b"", f"bytes reached {name}")

    def test_the_harness_sees_a_redirect_that_the_default_opener_follows(self):
        # Control: stock urllib follows a 302 and the listener hears about it.
        # Without this the "nothing arrived" assertions below prove nothing.
        host, listener = self.targets["loopback-alias"]
        url, _ = self._redirector(302, f"http://{host}:{listener.port}/ingest")
        req = self._request(url, {"X-JustiKey-Key-Id": "gate", "X-API-Key": "SECRETVALUE"})
        try:
            request.urlopen(req, timeout=3).read()
        except (error.URLError, OSError):
            pass
        import time
        time.sleep(0.3)
        self.assertEqual(listener.connections, 1)
        self.assertIn(b"SECRETVALUE", listener.received)

    def test_every_redirect_status_is_refused_for_every_target(self):
        for status in self.STATUSES:
            for label, location, _ in self._locations():
                with self.subTest(status=status, target=label):
                    url, seen = self._redirector(status, location)
                    headers = signed_headers("gate", "s3cret", b'{"observations": []}')
                    with self.assertRaises(transport.TransportError) as ctx:
                        transport.urlopen(self._request(url, headers), 3)
                    self.assertIsInstance(ctx.exception, transport.RedirectRefused)
                    self.assertEqual(len(seen), 1)          # only the configured server
        self._assert_nothing_arrived()

    def test_the_redirect_message_does_not_echo_the_location(self):
        host, listener = self.targets["loopback-alias"]
        url, _ = self._redirector(302, f"http://{host}:{listener.port}/ATTACKERTEXT")
        with self.assertRaises(transport.RedirectRefused) as ctx:
            transport.urlopen(self._request(url, {}), 3)
        self.assertNotIn("ATTACKERTEXT", str(ctx.exception))

    def test_a_signed_send_holds_the_data_and_leaks_no_headers(self):
        for status in self.STATUSES:
            for label, location, _ in self._locations():
                with self.subTest(status=status, target=label):
                    url, seen = self._redirector(status, location)
                    buf = agent.Buffer(os.path.join(self.dir, f"s{status}{label}.jsonl"))
                    buf.add(good_observation())
                    sent, remaining = agent.flush(buf, url, "s3cret", 10, key_id="gate")
                    self.assertEqual((sent, remaining), (0, 1))
                    self.assertEqual(len(buf), 1)           # held, not dropped
                    self.assertEqual(len(seen), 1)
        self._assert_nothing_arrived()
        for _, (_, listener) in self.targets.items():
            self.assertNotIn(b"X-JustiKey", listener.received)

    def test_a_lab_unsigned_send_does_not_leak_the_bearer_key(self):
        for status in self.STATUSES:
            for label, location, _ in self._locations():
                with self.subTest(status=status, target=label):
                    url, seen = self._redirector(status, location)
                    buf = agent.Buffer(os.path.join(self.dir, f"u{status}{label}.jsonl"))
                    buf.add(good_observation())
                    sent, remaining = agent.flush(
                        buf, url, "BEARERSECRET", 10, allow_unsigned=True)
                    self.assertEqual((sent, remaining), (0, 1))
                    self.assertEqual(len(buf), 1)
        self._assert_nothing_arrived()
        for _, (_, listener) in self.targets.items():
            self.assertNotIn(b"BEARERSECRET", listener.received)

    def test_the_opener_has_no_default_redirect_handler(self):
        opener = transport.build_opener()
        redirects = [h for h in opener.handlers
                     if isinstance(h, request.HTTPRedirectHandler)]
        self.assertEqual(len(redirects), 1)
        self.assertIsInstance(redirects[0], transport.NoRedirects)

    def test_the_simulator_refuses_redirects_too(self):
        import simulator
        host, listener = self.targets["loopback-alias"]
        url, _ = self._redirector(302, f"http://{host}:{listener.port}/ingest")
        with self.assertRaises(transport.RedirectRefused):
            simulator.send(url, "k", {"plate": "ABC123"})
        self._assert_nothing_arrived()

    def test_the_simulator_refuses_plain_http_off_the_box(self):
        import simulator
        # 203.0.113.0/24 is TEST-NET-3: the policy check refuses before any
        # connection is attempted.
        with self.assertRaises(transport.TransportError) as ctx:
            simulator.send("http://203.0.113.9:8080", "k", {"plate": "ABC123"},
                           key_id="gate")
        self.assertIn("plain HTTP", str(ctx.exception))
        with self.assertRaises(transport.TransportError):
            simulator.send("ftp://127.0.0.1/", "k", {"plate": "ABC123"})
        # Loopback stays allowed (it reaches the redirector, which then refuses).
        url, _ = self._redirector(302, "http://127.0.0.1:1/x")
        with self.assertRaises(transport.RedirectRefused):
            simulator.send(url, "k", {"plate": "ABC123"})

    def test_the_disclosure_clients_refuse_redirects(self):
        from justikey import disclosure, transport as custodian_transport
        host, listener = self.targets["loopback-alias"]
        for status in self.STATUSES:
            with self.subTest(status=status):
                url, seen = self._redirector(status, f"http://{host}:{listener.port}/x")
                with self.assertRaises(disclosure.DisclosureError):
                    disclosure.fetch_key_info(url)
                with self.assertRaises(disclosure.DisclosureError):
                    disclosure.RemoteDisclosureService(url, "app", "secret")._post("/open", {})
                with self.assertRaises(custodian_transport.TransportError):
                    custodian_transport.HttpTransport(url, "app", "secret").request("open", {})
                self.assertGreaterEqual(len(seen), 1)
        self._assert_nothing_arrived()

    def test_the_witness_clients_refuse_redirects(self):
        import time
        import verify_audit
        from justikey import anchor
        host, listener = self.targets["loopback-alias"]
        url, seen = self._redirector(302, f"http://{host}:{listener.port}/anchors")
        with self.assertRaises(ValueError):
            verify_audit.fetch_witness_anchors(url)
        with self.assertRaises(ValueError):
            verify_audit.fetch_witness_anchors("file:///etc/passwd")
        anchor.submit_to_witness({"seq": 1}, url, timeout=3)
        time.sleep(0.5)
        self.assertEqual(len(seen), 2)      # one GET, one POST: nothing after either
        self._assert_nothing_arrived()

    def test_the_demo_browser_follows_only_its_own_origin(self):
        import demo
        base = "http://127.0.0.1:9000"
        handler = demo._SameOriginRedirects(base)
        req = request.Request(base + "/login", method="POST", data=b"x")
        headers = {}
        self.assertIsNotNone(handler.redirect_request(
            req, None, 303, "See Other", headers, base + "/dashboard"))
        with self.assertRaises(transport.RedirectRefused):
            handler.redirect_request(req, None, 303, "See Other", headers,
                                     "http://127.0.0.2:9000/dashboard")
        with self.assertRaises(transport.RedirectRefused):
            handler.redirect_request(req, None, 303, "See Other", headers,
                                     "http://127.0.0.1:9001/dashboard")


@unittest.skipIf(SKIP, "signing sources require encryption at rest")
class StubAgentEndToEndTest(_ServerTestCase):
    """The command TESTING_SCOPE tells testers to run must actually emit a plate."""

    def run_agent(self, *extra, frames=3):
        watch = os.path.join(self.dir, "captures")
        os.makedirs(watch, exist_ok=True)
        for i in range(frames):
            open(os.path.join(watch, f"frame{i}.jpg"), "wb").close()
        env = {k: v for k, v in os.environ.items() if not k.startswith("JUSTIKEY_")}
        return subprocess.run(
            [sys.executable, os.path.join(ROOT, "scripts", "edge_agent.py"),
             "--url", self.url, "--key-id", "gate", f"--api-key={self.secret}",
             "--watch", watch, "--buffer", os.path.join(self.dir, "b.jsonl"),
             "--state", os.path.join(self.dir, "s.json"), "--camera-id", "lab-01",
             "--once", *extra], capture_output=True, text=True, env=env, timeout=60)

    def test_three_stub_frames_emit_one_plate_with_the_default_policy(self):
        out = self.run_agent()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.stored(), 1, out.stdout + out.stderr)

    def test_two_frames_are_not_enough(self):
        out = self.run_agent(frames=2)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.stored(), 0)

    def test_the_varied_stub_still_shows_the_filters_and_sends_nothing(self):
        out = self.run_agent("--stub-mode", "varied")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.stored(), 0)


@unittest.skipIf(SKIP, "needs the cryptography package")
class TlsTest(_ServerTestCase):
    tls = True

    def flush_with(self, tls):
        buf = agent.Buffer(os.path.join(self.dir, "b.jsonl"))
        buf.add(good_observation())
        result = agent.flush(buf, self.url, self.secret, 10, key_id="gate", tls=tls)
        return result, buf

    def test_a_private_ca_file_lets_the_agent_verify_the_server(self):
        (sent, remaining), _ = self.flush_with(
            transport.TLSSettings(ca_file=self.server_cert))
        self.assertEqual((sent, remaining), (1, 0))
        self.assertEqual(self.stored(), 1)

    def test_an_untrusted_certificate_is_refused_and_nothing_is_sent(self):
        (sent, remaining), buf = self.flush_with(transport.TLSSettings())
        self.assertEqual((sent, remaining), (0, 1))
        self.assertEqual(self.stored(), 0)
        self.assertEqual(len(buf), 1)

    def test_pinning_the_server_key_works_without_a_ca(self):
        pin = transport.spki_pin_of_pem_file(self.server_cert)
        (sent, remaining), _ = self.flush_with(transport.TLSSettings(pin_sha256=pin))
        self.assertEqual((sent, remaining), (1, 0))

    def test_a_wrong_pin_is_refused_even_with_a_trusted_ca(self):
        (sent, remaining), _ = self.flush_with(transport.TLSSettings(
            ca_file=self.server_cert, pin_sha256="00" * 32))
        self.assertEqual((sent, remaining), (0, 1))
        self.assertEqual(self.stored(), 0)

    def test_print_pin_matches_the_connection_pin(self):
        out = subprocess.run(
            [sys.executable, os.path.join(ROOT, "scripts", "edge_agent.py"),
             "--print-pin", self.server_cert], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), transport.spki_pin_of_pem_file(self.server_cert))


@unittest.skipIf(SKIP, "needs the cryptography package")
class MutualTlsTest(_ServerTestCase):
    tls = True
    client_ca = True

    def flush_with(self, tls):
        buf = agent.Buffer(os.path.join(self.dir, "b.jsonl"))
        buf.add(good_observation())
        return agent.flush(buf, self.url, self.secret, 10, key_id="gate", tls=tls)

    def test_a_client_without_a_certificate_cannot_connect(self):
        sent, remaining = self.flush_with(transport.TLSSettings(ca_file=self.server_cert))
        self.assertEqual((sent, remaining), (0, 1))
        self.assertEqual(self.stored(), 0)

    def test_a_client_with_the_certificate_is_accepted(self):
        sent, remaining = self.flush_with(transport.TLSSettings(
            ca_file=self.server_cert, client_cert=self.client_cert,
            client_key=self.client_key))
        self.assertEqual((sent, remaining), (1, 0))


@unittest.skipIf(SKIP, "needs the cryptography package")
class EncryptedBufferTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "buf.jsonl")
        self.key = os.urandom(32)
        self.cipher = transport.BufferCipher(self.key)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def raw(self):
        with open(self.path, "rb") as fh:
            return fh.read()

    def test_the_file_holds_no_plate_and_no_key(self):
        buf = agent.Buffer(self.path, self.cipher)
        buf.add(good_observation("SECRET1"))
        raw = self.raw()
        self.assertNotIn(b"SECRET1", raw)
        self.assertNotIn(b"plate", raw)
        self.assertNotIn(self.key.hex().encode(), raw)
        self.assertEqual(agent.Buffer(self.path, self.cipher).read_all()[0]["plate"], "SECRET1")

    def test_the_buffer_file_is_owner_only(self):
        agent.Buffer(self.path, self.cipher).add(good_observation())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_the_wrong_key_reads_nothing_and_destroys_nothing(self):
        agent.Buffer(self.path, self.cipher).add(good_observation("KEEP001"))
        other = agent.Buffer(self.path, transport.BufferCipher(os.urandom(32)))
        self.assertEqual(other.read_all(), [])
        self.assertEqual(other.unreadable, 1)
        other.keep_only([])             # a flush with the wrong key
        right = agent.Buffer(self.path, self.cipher).read_all()
        self.assertEqual([o["plate"] for o in right], ["KEEP001"])

    def test_a_tampered_line_is_skipped(self):
        buf = agent.Buffer(self.path, self.cipher)
        buf.add(good_observation("AAA111"))
        text = self.raw().decode()
        flipped = text[:-6] + ("A" if text[-6] != "A" else "B") + text[-5:]
        with open(self.path, "w") as fh:
            fh.write(flipped)
        self.assertEqual(buf.read_all(), [])
        self.assertEqual(buf.unreadable, 1)

    def test_a_plaintext_buffer_from_an_older_agent_is_migrated(self):
        with open(self.path, "w") as fh:
            fh.write(json.dumps(good_observation("OLD001")) + "\n")
        buf = agent.Buffer(self.path, self.cipher)
        items = buf.read_all()
        self.assertEqual(items[0]["plate"], "OLD001")
        buf.keep_only(items)
        self.assertNotIn(b"OLD001", self.raw())
        self.assertEqual(agent.Buffer(self.path, self.cipher).read_all()[0]["plate"], "OLD001")

    def test_old_observations_are_dropped_by_the_age_limit(self):
        old = good_observation("OLD002")
        old["captured_at"] = (timeutil.now() - timedelta(hours=100)).isoformat()
        buf = agent.Buffer(self.path, self.cipher)
        buf.add(old)
        buf.add(good_observation("NEW002"))
        # Nothing is sent: the URL is loopback and unreachable, so both stay,
        # except that the age limit removes the old one first.
        agent.flush(buf, "http://127.0.0.1:1", "s", 10, key_id="gate",
                    max_age_seconds=72 * 3600, timeout=1)
        self.assertEqual([o["plate"] for o in buf.read_all()], ["NEW002"])


@unittest.skipIf(SKIP, "needs the cryptography package")
class BufferKeyTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self._env = os.environ.pop(transport.BUFFER_KEY_ENV, None)

    def tearDown(self):
        os.environ.pop(transport.BUFFER_KEY_ENV, None)
        if self._env is not None:
            os.environ[transport.BUFFER_KEY_ENV] = self._env
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_the_environment_wins(self):
        os.environ[transport.BUFFER_KEY_ENV] = "ab" * 32
        self.assertEqual(transport.load_buffer_key(), bytes.fromhex("ab" * 32))

    def test_a_key_file_is_read(self):
        path = os.path.join(self.dir, "k")
        with open(path, "w") as fh:
            fh.write("cd" * 32 + "\n")
        os.chmod(path, 0o600)
        self.assertEqual(transport.load_buffer_key(path), bytes.fromhex("cd" * 32))

    def test_a_missing_explicit_key_file_is_an_error_not_a_new_key(self):
        with self.assertRaises(transport.BufferKeyError):
            transport.load_buffer_key(os.path.join(self.dir, "nope"))

    def test_the_development_fallback_creates_an_owner_only_file_beside_the_buffer(self):
        default = os.path.join(self.dir, "buf.jsonl.key")
        key = transport.load_buffer_key(default_key_file=default)
        self.assertEqual(len(key), 32)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(os.stat(default).st_mode), 0o600)
        self.assertEqual(transport.load_buffer_key(default_key_file=default), key)

    def test_a_malformed_key_is_refused(self):
        os.environ[transport.BUFFER_KEY_ENV] = "not-hex"
        with self.assertRaises(transport.BufferKeyError):
            transport.load_buffer_key()


class CommandLineTest(unittest.TestCase):
    def run_agent(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("JUSTIKEY_")}
        return subprocess.run(
            [sys.executable, os.path.join(ROOT, "scripts", "edge_agent.py"), *args],
            capture_output=True, text=True, env=env, timeout=30)

    def test_plain_http_to_another_host_exits_before_doing_anything(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self.run_agent("--url", "http://10.1.2.3:8080", "--key-id", "g",
                                 "--api-key", "s", "--watch", os.path.join(tmp, "w"),
                                 "--buffer", os.path.join(tmp, "b"), "--once")
            self.assertEqual(out.returncode, 2)
            self.assertIn("refusing plain HTTP", out.stderr)
            self.assertFalse(os.path.exists(os.path.join(tmp, "b")))

    def test_a_key_id_is_required_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self.run_agent("--api-key", "s", "--watch", os.path.join(tmp, "w"), "--once")
            self.assertEqual(out.returncode, 2)
            self.assertIn("--key-id is required", out.stderr)


if __name__ == "__main__":
    unittest.main()
