"""Transport and at-rest protection for the edge agent.

Three small jobs, kept apart from the recognizer and the buffer logic so each
can be tested on its own:

  1. Refuse to send plate data over plain HTTP to anything that is not this
     machine.
  2. Verify the server: the system trust store, a private CA, and/or a pinned
     server public key. Optionally present a client certificate (mutual TLS).
  3. Encrypt the on-disk send buffer with a key that lives outside it.

WHAT THIS DOES NOT DO. It does not seal plates to the disclosure key (the
sealed-at-the-edge step is a separate, larger piece of work; see
docs/edge-transport.md), and it does not protect a box whose operating
system is compromised: malware running as the agent's user can read the key
it needs. The buffer key and the device signing secret are as safe as the
file permissions, the environment, or the secrets manager they come from.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import ipaddress
import json
import os
import ssl
import sys
import urllib.parse
import urllib.request

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class TransportError(RuntimeError):
    """The send was refused by transport policy."""


class RedirectRefused(TransportError):
    """The server answered with a redirect, and the agent will not follow it.

    The request itself went to the configured URL, which passed the URL
    policy; what is refused is the *next* hop. No second request is built, so
    nothing (body or credential headers) reaches the redirect target.
    """


# ---------------------------------------------------------------------------
# 1. Plain HTTP is for this machine only
# ---------------------------------------------------------------------------

def is_loopback_host(host):
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def check_remote_url(url, what, allow_insecure=False, override_hint=None):
    """Return the parsed URL, or raise TransportError.

    The shared host policy behind check_ingest_url and any other outbound
    client in this codebase that must not send anything of its own over a
    network in the clear: https is always allowed; http is allowed only for
    a loopback address (the two ends on one machine, or an SSH/stunnel
    tunnel ending there); anything else needs `allow_insecure`, which must
    come from its own clearly named, off-by-default flag -- never a shared
    one, so turning on one caller's lab mode can never silently also loosen
    another's.
    """
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "https":
        if not parsed.hostname:
            raise TransportError(f"{what} URL has no host: {url!r}")
        return parsed
    if parsed.scheme == "http":
        if is_loopback_host(parsed.hostname) or allow_insecure:
            return parsed
        raise TransportError(
            f"refusing plain HTTP to {parsed.hostname!r} for {what}: this must not cross a "
            "network unencrypted. Use an https:// URL" +
            (f", or {override_hint} for a lab network you control." if override_hint else "."))
    raise TransportError(f"unsupported {what} URL scheme: {url!r}")


def check_ingest_url(url, allow_insecure=False):
    """Return the parsed URL, or raise TransportError.

    https is always allowed. http is allowed only for a loopback address
    (the agent and server on one machine, or an SSH/stunnel tunnel ending
    there). `allow_insecure` exists for a lab network you control; it is a
    deliberate flag, never a default.
    """
    return check_remote_url(
        url, "ingest (plate data must not cross a network unencrypted; see "
        "docs/edge-transport.md)", allow_insecure=allow_insecure,
        override_hint="--lab-allow-insecure-http")


# ---------------------------------------------------------------------------
# 2. Server verification, pinning, optional client certificate
# ---------------------------------------------------------------------------

def normalize_pin(pin):
    """Accept hex, optionally colon-separated or prefixed `sha256:`/`sha256//`."""
    text = (pin or "").strip().lower()
    for prefix in ("sha256:", "sha256//", "sha256="):
        if text.startswith(prefix):
            text = text[len(prefix):]
    text = text.replace(":", "")
    try:
        raw = bytes.fromhex(text)
    except ValueError as exc:
        raise TransportError("pin must be the hex SHA-256 of the server public key") from exc
    if len(raw) != 32:
        raise TransportError("pin must be a 32-byte SHA-256 value")
    return text


def spki_pin_of_der_cert(der):
    """SHA-256 of a certificate's SubjectPublicKeyInfo, as hex.

    The public key is pinned, not the whole certificate, so the server can
    renew its certificate with the same key without breaking every device.
    """
    from cryptography import x509
    cert = x509.load_der_x509_certificate(der)
    spki = cert.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(spki).hexdigest()


def spki_pin_of_pem_file(path):
    from cryptography import x509
    with open(path, "rb") as fh:
        cert = x509.load_pem_x509_certificate(fh.read())
    return spki_pin_of_der_cert(cert.public_bytes(serialization.Encoding.DER))


class TLSSettings:
    """How the agent verifies the server and identifies itself."""

    def __init__(self, ca_file=None, pin_sha256=None, client_cert=None, client_key=None,
                 allow_insecure_http=False):
        self.ca_file = ca_file
        self.pin = normalize_pin(pin_sha256) if pin_sha256 else None
        self.client_cert = client_cert
        self.client_key = client_key
        self.allow_insecure_http = allow_insecure_http
        if client_key and not client_cert:
            raise TransportError("--client-key needs --client-cert")

    def context(self):
        if self.pin and not self.ca_file:
            # The pinned public key is the trust anchor, so chain building
            # adds nothing a self-signed lab certificate could satisfy. The
            # pin is checked after the handshake, below. (Certificate expiry
            # is therefore not enforced in pin-only mode; add --ca-file if
            # you want both.)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        else:
            ctx = ssl.create_default_context(cafile=self.ca_file)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        if self.client_cert:
            ctx.load_cert_chain(self.client_cert, self.client_key or None)
        return ctx


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, pin=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._pin = pin

    def connect(self):
        super().connect()
        if not self._pin:
            return
        der = self.sock.getpeercert(binary_form=True)
        actual = spki_pin_of_der_cert(der) if der else None
        if actual != self._pin:
            self.sock.close()
            raise ssl.SSLError("server public key does not match the pinned key; "
                               "refusing to send")


class _PinnedHandler(urllib.request.HTTPSHandler):
    def __init__(self, context, pin):
        super().__init__(context=context)
        self._ctx, self._pin = context, pin

    def https_open(self, req):
        def factory(host, timeout=None, **_ignored):
            return _PinnedHTTPSConnection(host, timeout=timeout, context=self._ctx, pin=self._pin)
        return self.do_open(factory, req)


class NoRedirects(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect, fail closed.

    urllib's default handler would follow a 30x to any URL without applying
    `check_ingest_url` again, and would re-send our custom headers (the HMAC
    signature headers, or the bearer API key) to the new host. The ingest URL
    is configured by the operator; a server does not get to choose another.

    Passing this subclass to `build_opener` replaces the default
    HTTPRedirectHandler, and every redirect status raises before
    `redirect_request` could build a new request.
    """

    def _refuse(self, req, fp, code, msg, headers):
        # Do not echo the Location value: it is attacker-chosen text.
        raise RedirectRefused(
            f"the server answered HTTP {code} (a redirect); refusing to follow it. "
            "The ingest URL must be the final URL. Nothing was sent to the redirect target.")

    http_error_301 = http_error_302 = http_error_303 = _refuse
    http_error_307 = http_error_308 = _refuse

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RedirectRefused("redirects are refused")


def build_opener(tls=None, scheme="http"):
    """The only opener edge code uses: no redirects, pinned TLS for https."""
    handlers = [NoRedirects()]
    if scheme == "https":
        tls = tls or TLSSettings()
        handlers.append(_PinnedHandler(tls.context(), tls.pin))
    return urllib.request.build_opener(*handlers)


def urlopen(req, timeout, tls=None):
    """Open `req` under the transport policy. Raises TransportError first."""
    tls = tls or TLSSettings()
    check_ingest_url(req.full_url, allow_insecure=tls.allow_insecure_http)
    scheme = urllib.parse.urlparse(req.full_url).scheme
    return build_opener(tls, scheme).open(req, timeout=timeout)


def urlopen_no_redirect(req_or_url, timeout):
    """Open an http(s) URL or Request, refusing every redirect.

    The floor every outbound client in this codebase sits on, including those
    that carry no plate data and so have no URL policy of their own (anchor
    checkpoints to the witness). Only http and https are opened: urllib would
    otherwise also open file: and ftp: URLs.
    """
    full_url = req_or_url.full_url if hasattr(req_or_url, "full_url") else req_or_url
    if urllib.parse.urlparse(full_url).scheme not in ("http", "https"):
        raise TransportError(f"unsupported URL scheme: {full_url!r}")
    return urllib.request.build_opener(NoRedirects()).open(req_or_url, timeout=timeout)


def urlopen_unpinned(req_or_url, timeout, allow_insecure=False):
    """`urlopen`, for a caller with no certificate pin of its own to check.

    Used by the disclosure/custodian HTTP clients, which authenticate each
    request with an HMAC signature rather than negotiating TLS themselves.
    Still refuses plain HTTP to a non-loopback host and still refuses every
    redirect -- the same two checks `urlopen` makes, just without pinning,
    since these callers have no pin to enforce. `req_or_url` may be a
    `urllib.request.Request` (so headers are sent) or a plain URL string.
    """
    full_url = req_or_url.full_url if hasattr(req_or_url, "full_url") else req_or_url
    check_ingest_url(full_url, allow_insecure=allow_insecure)
    return urlopen_no_redirect(req_or_url, timeout)


# ---------------------------------------------------------------------------
# 3. Encrypted send buffer, key outside the file
# ---------------------------------------------------------------------------

BUFFER_KEY_ENV = "JUSTIKEY_EDGE_BUFFER_KEY"
LINE_PREFIX = "jkb1:"
_AAD = b"jk-edge-buffer-v1"
_NONCE = 12


class BufferKeyError(RuntimeError):
    pass


def _parse_key(text):
    try:
        raw = bytes.fromhex(text.strip())
    except ValueError as exc:
        raise BufferKeyError("buffer key must be 64 hex characters") from exc
    if len(raw) != 32:
        raise BufferKeyError("buffer key must be 32 bytes (64 hex characters)")
    return raw


def load_buffer_key(key_file=None, default_key_file=None):
    """Find the buffer key, preferring a secrets manager's environment.

    Order: JUSTIKEY_EDGE_BUFFER_KEY, then `key_file`, then (development
    fallback) a file next to the buffer, created with mode 0600 and a loud
    warning. A key stored beside the buffer protects against a copied
    buffer file or a decommissioned disk, not against someone who has the
    whole box; production should set the environment variable from a
    secrets manager or a TPM-sealed credential.
    """
    env = os.environ.get(BUFFER_KEY_ENV)
    if env:
        return _parse_key(env)
    path = key_file or default_key_file
    if path is None:
        raise BufferKeyError(f"set {BUFFER_KEY_ENV} or pass --buffer-key-file")
    if os.path.exists(path):
        _check_mode(path)
        with open(path, "r") as fh:
            return _parse_key(fh.read())
    if key_file:
        raise BufferKeyError(f"buffer key file not found: {key_file}")
    raw = os.urandom(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(raw.hex() + "\n")
    print(f"[justikey-edge] generated a buffer key at {path}. DEVELOPMENT fallback: a key "
          f"beside the buffer protects a copied buffer file, not a stolen box. In production "
          f"set {BUFFER_KEY_ENV} from a secrets manager.", file=sys.stderr)
    return raw


def _check_mode(path):
    try:
        mode = os.stat(path).st_mode & 0o777
    except OSError:
        return
    if mode & 0o077 and os.name == "posix":
        print(f"[justikey-edge] warning: {path} is readable by other users "
              f"(mode {oct(mode)}); chmod 600 it.", file=sys.stderr)


class BufferCipher:
    """AES-256-GCM over one buffer line at a time.

    Each line gets a fresh random nonce. The associated data is a fixed label,
    so a line from some other file or protocol does not decrypt here. Lines
    are independent, which keeps append cheap; the cost is that truncating
    the file or dropping whole lines is not detected. The server's
    nonce and timestamp checks, not this file, are what prevent replay.
    """

    def __init__(self, key):
        if len(key) != 32:
            raise BufferKeyError("buffer key must be 32 bytes")
        self._aead = AESGCM(key)

    def encrypt_line(self, observation):
        payload = json.dumps(observation, separators=(",", ":")).encode("utf-8")
        nonce = os.urandom(_NONCE)
        blob = nonce + self._aead.encrypt(nonce, payload, _AAD)
        return LINE_PREFIX + base64.b64encode(blob).decode("ascii")

    def decrypt_line(self, line):
        """Return the observation, or raise ValueError if it does not authenticate."""
        if not line.startswith(LINE_PREFIX):
            raise ValueError("not an encrypted buffer line")
        try:
            blob = base64.b64decode(line[len(LINE_PREFIX):], validate=True)
            nonce, ct = blob[:_NONCE], blob[_NONCE:]
            return json.loads(self._aead.decrypt(nonce, ct, _AAD).decode("utf-8"))
        except Exception as exc:  # noqa: BLE001 - any failure is "does not authenticate"
            raise ValueError("buffer line failed authentication") from exc


def private_open(path, mode):
    """open() that creates new files readable by the owner only."""
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if "a" in mode else os.O_TRUNC)
    fd = os.open(path, flags, 0o600)
    return os.fdopen(fd, "w")
