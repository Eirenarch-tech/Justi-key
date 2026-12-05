#!/usr/bin/env python3
"""Edge agent: run recognition at the camera, send observations to JustiKey.

This is the device-side half of JustiKey's camera-independent design. The
edge device does one job -- turn frames into plate reads -- and pushes
normalized observations upstream. It holds no policy, answers no queries,
and stores no history beyond its own send buffer. A stolen box yields only
what is still unsent: the buffer is encrypted with a key kept outside the
buffer file, and the device credential is revocable on its own. It is NOT
safe against someone who has the running box (they can read the key and
the signing secret), and until plates are sealed at the edge (docs/
edge-transport.md) the server still receives each plate in the clear over
TLS and seals it on arrival.

RECOGNITION IS PLUGGABLE. JustiKey itself depends on nothing outside the
standard library, so no computer-vision stack ships here. A recognizer is
any callable taking an image path and returning a list of
(plate, confidence) candidates:

    --recognizer stub     deterministic fake reads, for wiring up a pipeline
    --recognizer command  shell out to any CLI recognizer (see --command)

`command` mode is the realistic path: point it at whatever engine a
deployment has chosen and parse that engine's output. Swapping engines
never touches JustiKey.

    # Watch a directory that a camera writes frames into. The agent signs
    # every request with the device's signing secret, and sends only over
    # HTTPS (plain HTTP is refused for any non-loopback address).
    edge_agent.py --url https://justikey.example --key-id gate-north \\
        --api-key SIGNING_SECRET --ca-file ca.pem --watch ./captures \\
        --camera-id gate-north-01

    # Use a real recognizer that prints "PLATE,CONFIDENCE" per line
    edge_agent.py --url https://justikey.example --key-id gate-north \\
        --api-key SIGNING_SECRET --watch ./captures \\
        --recognizer command --command "alpr-cli --json {image}"

OFFLINE BEHAVIOR: reads are buffered to disk and flushed in batches when the
link returns. A camera on a flaky rural connection must not lose
observations, and must not stall waiting for the server.
"""
import argparse
import hashlib
import json
import os
import shlex
import ssl
import subprocess
import sys
import time
from datetime import datetime, timezone
from urllib import error, request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _signing import signed_headers  # noqa: E402
from justikey import confidence as certainty  # noqa: E402
from justikey import edge_transport as transport  # noqa: E402


# ---------------------------------------------------------------------------
# Recognizers
# ---------------------------------------------------------------------------

def stub_recognizer(image_path):
    """Deterministic pseudo-reads derived from the filename ("varied" mode).

    Lets the whole pipeline -- capture, buffer, retry, ingest, audit -- be
    exercised on a laptop with no camera and no CV dependencies. Confidences
    run 0.80-0.99 and the plate changes with every filename, so most reads are
    dropped and none ever repeat: this mode demonstrates the *filters*, not a
    stream. Never represents real recognition.
    """
    digest = hashlib.sha256(os.path.basename(image_path).encode()).hexdigest()
    letters = "".join(chr(ord("A") + int(digest[i:i + 2], 16) % 26) for i in (0, 2, 4))
    digits = "".join(str(int(digest[i:i + 2], 16) % 10) for i in (6, 8, 10))
    confidence = 0.80 + (int(digest[12:14], 16) % 20) / 100.0
    return [(f"{letters}{digits}", round(confidence, 3))]


STABLE_STUB_CONFIDENCE = 0.995


def stable_stub_recognizer(plate):
    """A parked, well-lit "vehicle": the same plate at 0.995 in every frame.

    Any three frames dropped into the watch directory (they may be empty
    files; the stub never opens them) therefore clear the default 0.98
    threshold and the three-frame agreement rule, so the full pipeline emits
    a plate without lowering any policy. Still synthetic.
    """
    def run(image_path):
        return [(plate, STABLE_STUB_CONFIDENCE)]
    return run


def plate_for_camera(camera_id):
    """A fixed synthetic plate per camera id, so runs are repeatable."""
    digest = hashlib.sha256(camera_id.encode()).hexdigest()
    letters = "".join(chr(ord("A") + int(digest[i:i + 2], 16) % 26) for i in (0, 2, 4))
    digits = "".join(str(int(digest[i:i + 2], 16) % 10) for i in (6, 8, 10))
    return f"{letters}{digits}"


def command_recognizer(command):
    """Wrap an external recognizer CLI.

    The command may contain {image}. Output is parsed as JSON when possible
    (a list of {plate, confidence}, or an object with a `results` array),
    otherwise as lines of "PLATE,CONFIDENCE".
    """
    def run(image_path):
        argv = shlex.split(command.replace("{image}", shlex.quote(image_path)))
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"  recognizer failed: {exc!r}", file=sys.stderr)
            return []
        if proc.returncode != 0:
            print(f"  recognizer exited {proc.returncode}: {proc.stderr.strip()[:200]}",
                  file=sys.stderr)
            return []
        return _parse_recognizer_output(proc.stdout)
    return run


def _parse_recognizer_output(text):
    text = text.strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        out = []
        for line in text.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if parts and parts[0]:
                if len(parts) < 2 or parts[1] == "":
                    out.append((parts[0].upper(), None))
                    continue
                try:
                    confidence = float(parts[1])
                except ValueError:
                    out.append((parts[0].upper(), None))
                    continue
                out.append((parts[0].upper(), confidence))
        return out

    if isinstance(data, dict):
        data = data.get("results") or data.get("candidates") or []
    if not isinstance(data, list):
        return []
    out = []
    for item in data:
        if isinstance(item, dict):
            plate = item.get("plate") or item.get("plate_number") or item.get("text")
            if plate:
                if "confidence" not in item and "score" not in item:
                    out.append((str(plate).upper(), None))
                    continue
                try:
                    confidence = float(item.get("confidence", item.get("score")))
                except (TypeError, ValueError):
                    out.append((str(plate).upper(), None))
                    continue
                out.append((str(plate).upper(), confidence))
    return out


# ---------------------------------------------------------------------------
# Store-and-forward buffer
# ---------------------------------------------------------------------------

class ProcessedFrames:
    """Durable record of frames already recognized.

    Without this, restarting the agent re-reads every frame still sitting in
    the watch directory and sends the same vehicle again. Duplicated reads
    would inflate the protected record with observations that never happened
    -- the same car apparently seen several times at one instant -- which is
    both bad evidence and needless retention.

    A frame is keyed by name, size, and modification time, so a genuinely
    re-written file is treated as new.
    """

    def __init__(self, path):
        self.path = path
        self._keys = set()
        if os.path.exists(path):
            try:
                with open(path, "r") as fh:
                    self._keys = set(json.load(fh))
            except (json.JSONDecodeError, OSError, TypeError):
                self._keys = set()

    @staticmethod
    def key(image_path):
        stat = os.stat(image_path)
        return f"{os.path.basename(image_path)}:{stat.st_size}:{int(stat.st_mtime)}"

    def __contains__(self, image_path):
        try:
            return self.key(image_path) in self._keys
        except OSError:
            return False

    def add(self, image_path):
        try:
            self._keys.add(self.key(image_path))
        except OSError:
            pass

    def save(self, watch_dir):
        """Persist, dropping entries for frames that are gone."""
        try:
            present = set()
            for name in os.listdir(watch_dir):
                path = os.path.join(watch_dir, name)
                try:
                    present.add(self.key(path))
                except OSError:
                    continue
            self._keys &= present
            tmp = self.path + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(sorted(self._keys), fh)
            os.replace(tmp, self.path)
        except OSError as exc:
            print(f"  could not persist processed-frame state: {exc!r}", file=sys.stderr)


class Buffer:
    """Append-only spool of observations not yet acknowledged.

    With a `cipher`, every line is AES-256-GCM encrypted and the key lives
    outside this file (see edge_transport.load_buffer_key). Without one the
    lines are plain JSON; the command line refuses that unless
    --lab-plaintext-buffer is given. A plaintext line found in an encrypted
    buffer (an upgrade from an older agent) is read once and rewritten
    encrypted the next time the buffer is saved.
    """

    def __init__(self, path, cipher=None):
        self.path = path
        self.cipher = cipher
        self.unreadable = 0
        self._migrated = 0
        self._opaque = []

    def _encode(self, observation):
        if self.cipher is not None:
            return self.cipher.encrypt_line(observation)
        return json.dumps(observation, separators=(",", ":"))

    def add(self, observation):
        with transport.private_open(self.path, "a") as fh:
            fh.write(self._encode(observation) + "\n")

    def read_all(self):
        self.unreadable = 0
        self._migrated = 0
        self._opaque = []
        if not os.path.exists(self.path):
            return []
        out = []
        with open(self.path, "r") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    if line.startswith(transport.LINE_PREFIX):
                        if self.cipher is None:
                            raise ValueError("encrypted line but no key supplied")
                        out.append(self.cipher.decrypt_line(line))
                    else:
                        out.append(json.loads(line))
                        if self.cipher is not None:
                            self._migrated += 1
                except (ValueError, json.JSONDecodeError):
                    # Wrong key, tampering, or a torn write. Counted, never
                    # echoed: the line may be an encrypted plate. An encrypted
                    # line is kept as-is when the file is rewritten, so a
                    # mistyped key cannot destroy undelivered reads.
                    self.unreadable += 1
                    if line.startswith(transport.LINE_PREFIX):
                        self._opaque.append(line)
        if self._migrated:
            print(f"  {self._migrated} plaintext buffer line(s) from an older agent will be "
                  f"rewritten encrypted on the next save", file=sys.stderr)
        return out

    def keep_only(self, remaining):
        """Rewrite the spool, retaining observations still awaiting delivery."""
        tmp = self.path + ".tmp"
        with transport.private_open(tmp, "w") as fh:
            for line in self._opaque:
                fh.write(line + "\n")
            for obs in remaining:
                fh.write(self._encode(obs) + "\n")
        os.replace(tmp, self.path)

    def __len__(self):
        return len(self.read_all())


def _too_old(observation, max_age_seconds):
    if not max_age_seconds:
        return False
    try:
        taken = datetime.fromisoformat(observation["captured_at"])
    except (KeyError, ValueError, TypeError):
        return False
    return (datetime.now(timezone.utc) - taken).total_seconds() > max_age_seconds


def flush(buffer, url, api_key, batch_size, timeout=10, key_id=None, tls=None,
          allow_unsigned=False, max_age_seconds=0):
    """Send buffered observations. Returns (sent, remaining).

    Every request is signed (key_id + secret) unless `allow_unsigned` is set
    for a lab server that still accepts bearer keys. The URL is checked first:
    plain HTTP to a non-loopback host raises TransportError and nothing is sent.
    A fresh nonce and timestamp are made for every attempt, so a retry is a new
    signed request, never a replay of an old one.
    """
    tls = tls or transport.TLSSettings()
    transport.check_ingest_url(url, allow_insecure=tls.allow_insecure_http)
    if not key_id and not allow_unsigned:
        raise transport.TransportError(
            "refusing to send an unsigned request: pass --key-id (the server rejects "
            "unsigned ingest by default), or --lab-allow-unsigned for an old lab server")
    pending = buffer.read_all()
    if max_age_seconds:
        fresh = [o for o in pending if not _too_old(o, max_age_seconds)]
        if len(fresh) != len(pending):
            print(f"  discarded {len(pending) - len(fresh)} buffered observation(s) older than "
                  f"the buffer age limit", file=sys.stderr)
            pending = fresh
            buffer.keep_only(pending)
    if not pending:
        return 0, 0
    sent = 0
    while pending:
        batch, rest = pending[:batch_size], pending[batch_size:]
        body = json.dumps({"observations": batch}).encode("utf-8")
        req = request.Request(url.rstrip("/") + "/ingest", data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        if key_id:
            for header, value in signed_headers(key_id, api_key, body).items():
                req.add_header(header, value)
        else:
            req.add_header("X-API-Key", api_key)
        try:
            with transport.urlopen(req, timeout, tls) as resp:
                result = json.loads(resp.read().decode("utf-8"))
        except transport.RedirectRefused as exc:
            # Never followed, never retried to elsewhere. The server did get
            # the batch at the configured URL, so hold it (a resend may
            # duplicate) and say loudly that the ingest URL is wrong or the
            # server is misbehaving.
            print(f"  {exc} {len(pending)} observation(s) held", file=sys.stderr)
            break
        except error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:200]
            if exc.code in (401, 403):
                # Often recoverable: a wrong clock fails the signature window,
                # a rotated secret is fixed in config. Dropping would destroy
                # reads that were never delivered, so hold them (the age limit
                # bounds how long) and say so loudly.
                print(f"  server refused the credential (HTTP {exc.code}): {detail}. "
                      f"{len(pending)} observation(s) held; check the device clock and "
                      f"signing secret", file=sys.stderr)
                break
            if exc.code in (400, 413):
                # The server will never accept these: a malformed batch.
                # Retrying forever would spin and mask the real problem, so
                # drop them and say so loudly.
                print(f"  server rejected {len(batch)} observation(s) permanently "
                      f"(HTTP {exc.code}): {detail}", file=sys.stderr)
                pending = rest
                continue
            print(f"  send failed (HTTP {exc.code}): {detail}", file=sys.stderr)
            break
        except (error.URLError, OSError, json.JSONDecodeError) as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, ssl.SSLError):
                # A certificate or pin failure is not "link down": retrying
                # quietly would hide a possible man-in-the-middle. The request
                # body was never written to the connection.
                print(f"  TLS verification failed ({reason}); {len(pending)} "
                      f"observation(s) held, nothing sent", file=sys.stderr)
            else:
                print(f"  link down ({exc!r}); {len(pending)} observation(s) held",
                      file=sys.stderr)
            break
        sent += result.get("accepted", len(batch))
        pending = rest

    buffer.keep_only(pending)
    return sent, len(pending)


# ---------------------------------------------------------------------------

def observe(image_path, recognizer, camera_id, location, source_label, min_confidence):
    """Recognize one frame, returning (observations, dropped_count).

    Reads with a missing, unparseable, or below-threshold score are
    counted as dropped and never returned. The caller applies multi-read
    agreement before sending anything upstream.
    """
    out = []
    dropped = 0
    for plate, confidence in recognizer(image_path):
        if confidence is None or confidence < min_confidence:
            dropped += 1
            continue
        out.append({
            "plate": plate,
            "captured_at": datetime.fromtimestamp(
                os.path.getmtime(image_path), timezone.utc).isoformat(),
            "camera_id": camera_id,
            "confidence": round(float(confidence), 3),
            "location": location,
            "source_id": source_label,
        })
    return out, dropped


def main():
    parser = argparse.ArgumentParser(description="JustiKey edge recognition agent")
    parser.add_argument("--url", default="http://127.0.0.1:8080",
                        help="JustiKey base URL. https:// is required for any address that "
                             "is not this machine")
    parser.add_argument("--key-id", help="this device's source key. Every request is signed "
                                         "with it; the server refuses unsigned ingest")
    parser.add_argument("--api-key", help="this device's signing secret (never sent). "
                                          "Prefer the JUSTIKEY_EDGE_SECRET environment variable "
                                          "so it is not in the process list")
    parser.add_argument("--watch", help="directory the camera writes frames into")
    parser.add_argument("--ca-file", help="trust this CA (PEM) for the server certificate")
    parser.add_argument("--pin-sha256", help="pin the server's public key (hex SHA-256 of "
                                             "its SubjectPublicKeyInfo); see --print-pin")
    parser.add_argument("--print-pin", metavar="CERT_PEM",
                        help="print the pin for a server certificate file and exit")
    parser.add_argument("--client-cert", help="client certificate (PEM) for mutual TLS")
    parser.add_argument("--client-key", help="private key for --client-cert")
    parser.add_argument("--buffer-key-file", help="file holding the 64-hex-character buffer "
                                                  "key. Prefer JUSTIKEY_EDGE_BUFFER_KEY from a "
                                                  "secrets manager")
    parser.add_argument("--buffer-max-age-hours", type=float, default=72.0,
                        help="discard unsent observations older than this (0 = never). Keeps a "
                             "device that cannot deliver from holding plates indefinitely")
    parser.add_argument("--lab-plaintext-buffer", action="store_true",
                        help="LAB ONLY: store the send buffer unencrypted")
    parser.add_argument("--lab-allow-unsigned", action="store_true",
                        help="LAB ONLY: send the key instead of signing (the server must set "
                             "JUSTIKEY_LAB_ALLOW_UNSIGNED_INGEST=1)")
    parser.add_argument("--lab-allow-insecure-http", action="store_true",
                        help="LAB ONLY: allow plain http:// to a non-local host")
    parser.add_argument("--camera-id", default="edge-camera-01")
    parser.add_argument("--location", help="human-readable place label")
    parser.add_argument("--source-label", default="justikey-edge-agent")
    parser.add_argument("--recognizer", choices=("stub", "command"), default="stub")
    parser.add_argument("--command", help="recognizer CLI; may contain {image}")
    parser.add_argument("--stub-mode", choices=("stable", "varied"), default="stable",
                        help="stub only. stable (default): the same synthetic plate at "
                             f"{STABLE_STUB_CONFIDENCE} in every frame, so three frames "
                             "emit a read under the default policy. varied: filename-"
                             "derived plates at 0.80-0.99, which shows the filters "
                             "dropping reads and never emits a repeated plate")
    parser.add_argument("--min-confidence", type=float, default=None,
                        help="discard reads below this confidence "
                             f"(default {certainty.DEFAULT_MIN_CONFIDENCE}, "
                             f"floor {certainty.MIN_CONFIDENCE_FLOOR} unless "
                             f"{certainty.LAB_OVERRIDE_ENV}=1)")
    parser.add_argument("--min-agreement", type=int, default=None,
                        help="same plate on this many consecutive high-certainty "
                             f"frames before sending (default {certainty.DEFAULT_AGREEMENT_READS}, "
                             f"floor {certainty.AGREEMENT_READS_FLOOR} unless "
                             f"{certainty.LAB_OVERRIDE_ENV}=1)")
    parser.add_argument("--buffer", default="edge_buffer.jsonl")
    parser.add_argument("--state", default="edge_processed.json",
                        help="record of frames already recognized, so a restart "
                             "does not re-send them")
    parser.add_argument("--batch-size", type=int, default=100)
    parser.add_argument("--interval", type=float, default=2.0, help="seconds between scans")
    parser.add_argument("--once", action="store_true", help="scan once and exit")
    parser.add_argument("--delete-after", action="store_true",
                        help="delete each frame once recognized (recommended: the "
                             "image is more sensitive than the plate read)")
    args = parser.parse_args()
    if args.print_pin:
        print(transport.spki_pin_of_pem_file(args.print_pin))
        return
    if not args.watch:
        parser.error("--watch is required")
    secret = args.api_key or os.environ.get("JUSTIKEY_EDGE_SECRET")
    if not secret:
        parser.error("a signing secret is required: --api-key or JUSTIKEY_EDGE_SECRET")
    if not args.key_id and not args.lab_allow_unsigned:
        parser.error("--key-id is required: every request is signed and the server refuses "
                     "unsigned ingest. (--lab-allow-unsigned is for an old lab server.)")
    try:
        tls = transport.TLSSettings(
            ca_file=args.ca_file, pin_sha256=args.pin_sha256,
            client_cert=args.client_cert, client_key=args.client_key,
            allow_insecure_http=args.lab_allow_insecure_http)
        transport.check_ingest_url(args.url, allow_insecure=tls.allow_insecure_http)
    except transport.TransportError as exc:
        parser.error(str(exc))
    cipher = None
    if args.lab_plaintext_buffer:
        print("LAB ONLY: the send buffer is stored unencrypted.", file=sys.stderr)
    else:
        try:
            cipher = transport.BufferCipher(transport.load_buffer_key(
                args.buffer_key_file, default_key_file=args.buffer + ".key"))
        except transport.BufferKeyError as exc:
            parser.error(str(exc))
    try:
        min_confidence = certainty.resolve_threshold(args.min_confidence)
        min_agreement = certainty.resolve_agreement(args.min_agreement)
    except certainty.PolicyConfigError as exc:
        parser.error(str(exc))
    tracker = certainty.AgreementTracker(min_agreement)

    if args.recognizer == "command":
        if not args.command:
            parser.error("--recognizer command requires --command")
        recognizer = command_recognizer(args.command)
    else:
        if args.stub_mode == "varied":
            recognizer = stub_recognizer
        else:
            recognizer = stable_stub_recognizer(plate_for_camera(args.camera_id))
        print(f"Using the stub recognizer ({args.stub_mode}): reads are synthetic, "
              "not real recognition.", file=sys.stderr)

    os.makedirs(args.watch, exist_ok=True)
    buffer = Buffer(args.buffer, cipher)
    processed = ProcessedFrames(args.state)
    exts = (".jpg", ".jpeg", ".png", ".bmp")

    print(f"Edge agent watching {args.watch} -> {args.url} as camera {args.camera_id}")
    try:
        while True:
            frames = sorted(f for f in os.listdir(args.watch) if f.lower().endswith(exts))
            new_frames = 0
            for name in frames:
                path = os.path.join(args.watch, name)
                if path in processed:
                    continue
                new_frames += 1
                candidates, dropped = observe(
                    path, recognizer, args.camera_id, args.location,
                    args.source_label, min_confidence)
                if dropped:
                    print(f"  dropped {dropped} low-certainty read(s) from {name} "
                          "(no plate stored)")
                if not candidates:
                    tracker.reset(args.camera_id)
                for obs in candidates:
                    agreed = tracker.observe(args.camera_id, obs["plate"])
                    if agreed is None:
                        print(f"  holding a high-certainty read from {name} "
                              f"until {min_agreement} agreeing frames")
                        continue
                    obs["agreement_count"] = agreed
                    buffer.add(obs)
                    print(f"  read {obs['plate']} ({obs['confidence']}, "
                          f"{agreed}-frame agreement) from {name}")
                # Mark processed before any deletion, so a crash between the
                # two re-reads at most one frame rather than losing track.
                processed.add(path)
                if args.delete_after:
                    try:
                        os.remove(path)
                    except OSError as exc:
                        print(f"  could not delete {name}: {exc!r}", file=sys.stderr)
            if new_frames:
                processed.save(args.watch)

            try:
                sent, remaining = flush(
                    buffer, args.url, secret, args.batch_size, key_id=args.key_id, tls=tls,
                    allow_unsigned=args.lab_allow_unsigned,
                    max_age_seconds=int(args.buffer_max_age_hours * 3600))
            except transport.TransportError as exc:
                parser.error(str(exc))
            if buffer.unreadable:
                print(f"  {buffer.unreadable} buffered line(s) could not be read (wrong key or "
                      f"damaged) and were skipped", file=sys.stderr)
            if sent:
                print(f"  delivered {sent} observation(s); {remaining} buffered")

            if args.once:
                break
            time.sleep(args.interval)
    except KeyboardInterrupt:
        remaining = len(buffer)
        print(f"\nStopped. {remaining} observation(s) remain buffered for retry.")


if __name__ == "__main__":
    main()
