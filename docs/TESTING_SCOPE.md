# Testing scope

Justi-key is a **laboratory prototype**. This document is the invitation
to try to break the local demo in this repository — not a license to test
anyone else's cameras, networks, or services.

Please report findings privately, as described in
[SECURITY.md](../SECURITY.md).

## In scope

Good-faith testing of **this repository's local lab demo**, on a machine
you own or are authorized to use, including:

- the guided demo and the local web UI (`scripts/demo.py`,
  `scripts/run_server.py`);
- the ingest API (`POST /ingest` and related source-authentication);
- the edge agent (`scripts/edge_agent.py`) and its on-disk send buffer;
- per-record sealing and the disclosure path (local and, if you run them,
  the separate disclosure and custodian processes);
- the tamper-evident audit ledger, checkpoints, and witness;
- authorization bypass (self-approval, scope escape, expired or replayed
  approvals, reading a plate that was not authorized);
- replay of captured requests (ingest, session, approval, disclosure);
- CSRF, session handling, login throttling, and TOTP reuse / bypass.

Synthetic plates and the public demo accounts in the README are fine to
use. Do not introduce real, identifiable plate data.

## Out of scope

The following are **not authorized** and are not covered by the safe
harbor in [SECURITY.md](../SECURITY.md):

- any real ALPR camera, recorder, or field installation, whether or not it
  is connected to Justi-key;
- Flock Safety, or any other vendor's cameras, portals, APIs, or networks;
- GitHub infrastructure, accounts, or Actions runners;
- social engineering of people or organizations;
- denial-of-service against shared or third-party infrastructure;
- testing systems you do not own and are not authorized to test.

Do not attempt to access, tamper with, or "try" deployed cameras in order
to evaluate this prototype.

## How to spin up the demo

You need **Python 3.10+** and the single dependency in `requirements.txt`.

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
python3 -m pip install -r requirements.txt
python3 scripts/demo.py          # or: make demo
```

That starts a throw-away instance in `./demo_data` (wiped on every run)
and acts out ingest, two-person scoped disclosure, and audit verification
against the real web app. When the story ends, the UI stays at
http://127.0.0.1:8080/login. Demo accounts and how to mint a TOTP code are
in the README. Useful flags: `--no-serve` (run the story and exit; this is
what CI runs), `--port`, `--witness-port`, and `--data-dir`.

To drive the pieces separately:

```bash
python3 scripts/run_server.py --port 8080
python3 scripts/simulator.py --key-id demo-simulator --api-key <signing-secret-printed-by-run_server> --count 30
mkdir -p captures && touch captures/f1.jpg captures/f2.jpg captures/f3.jpg   # the stub never opens them
python3 scripts/edge_agent.py --key-id demo-simulator --api-key <signing-secret> \
    --watch ./captures --camera-id lab-01 --recognizer stub --once
python3 -m unittest discover -s tests -v
```

The default stub is a parked, well-lit car: the same synthetic plate at
0.995 in every frame. It needs **three frames** (the agreement rule) and then
emits one read, with no policy lowered. `--stub-mode varied` instead makes
filename-derived plates at 0.80-0.99, which shows the filters dropping
reads and never emits a repeated plate. Both are synthetic, not recognition.

`--reset` on `run_server.py` wipes the database. Do not point the demo at
a database that holds real observations.

## Known limitations (please do not re-report these as new)

These are already disclosed. A report that only restates one of them is
still welcome if you have a *new* way it can be abused, but the limitation
itself is not a surprise.

- **Plates leave the edge unsealed.** The edge agent signs its requests,
  refuses plain HTTP off the box, and keeps its send buffer encrypted, but
  the plate is still sent in the clear inside TLS and the application
  seals it on arrival. Encrypting plates on the device, before they
  travel, is planned and is not on `main` yet. A compromised application,
  a TLS-terminating proxy, a debug log, or someone with the running edge
  box (who can read the buffer key and signing secret) therefore yields
  plate text. See [camera-threat-model.md](camera-threat-model.md).
- **Sealing happens after ingest, not at the camera.** With a separated
  disclosure service, the application cannot decrypt *stored* observations.
  That is a different claim from "the application never sees the plate."
  Only the first is true today, and only when disclosure is actually
  separated. In the default laptop demo the disclosure key is still loaded
  into the same process.
- **No TLS in the laptop demo, and no hardware device identity.** Ingest
  requires signed requests by default (HMAC over time, nonce, and body;
  nonces are spent, so replays are refused), and the edge agent refuses
  plain HTTP to any non-loopback address. The laptop demo itself runs
  over loopback HTTP. Mutual TLS is available but optional, and neither
  the signing secret nor a client certificate is bound to a TPM, so a
  copied secret works from anywhere. A lab override
  (`JUSTIKEY_LAB_ALLOW_UNSIGNED_INGEST=1`) re-enables bearer keys.
- **"Two-person" means two logins.** The requester and the approver must
  be different usernames. Nothing stops one person who holds both
  passwords, or an operator who can create both accounts.
- **Legal authority is a free-text field.** An approver attests to it; it
  is not a verified or signed warrant document.
- **Retention is 30 days by default, and the purge is only as good as its
  schedule.** The running server purges expired observations on its own
  every hour (`JUSTIKEY_RETENTION_INTERVAL`, `0` turns it off) and
  `scripts/enforce_retention.py` does the same from cron or a systemd
  timer (see [retention.md](retention.md)); a database you do not run the
  server against is not purged. `camera_id` and `captured_at` are
  plaintext until the purge deletes the row. Audit entries are kept.
- **Every outbound HTTP client except the demo's scripted browser (same-origin only) refuses redirects, and refuses plain
  HTTP off the box.** The edge agent, the simulator, the disclosure clients
  (`transport.py`, `disclosure.py`), `anchor.py` and `verify_audit.py` use a
  no-redirect opener and refuse plain `http://` to a non-loopback host —
  witness clients included, each behind its own off-by-default lab flag
  (`--lab-allow-insecure-witness` / `JUSTIKEY_LAB_ALLOW_INSECURE_WITNESS=1`
  for `anchor.py` and `verify_audit.py`). `demo.py`'s scripted browser
  follows a redirect only within its own local server's origin.
- **Chunked request bodies are refused** (HTTP 400, connection closed): the web
  app understands only `Content-Length`.
- **The login form uses a double-submit CSRF token**; other forms use the
  per-session token.
- **Custodian mode: one confirmation opens every new matching record under
  one approval, once each.** The non-custodian path stays one record per
  confirmation; replays are refused in both.
- **`agreement_count` is sender-asserted.** Ingest believes it only from a
  registered source with a verified signature, and treats it as one read
  otherwise (so the read is discarded). A signing device that lies about it
  is still believed.
- **Crop confirmation is not available on the key-custodian path**
  (`disclose_crop` raises). It works with the in-process and remote
  disclosure service only.
- **Unverified matches withhold camera, location and source; rejected
  misreads are excluded from results.** That is enforced on the disclosure
  results page, not in the sealed storage, and it does not stop someone
  copying the plate and time by hand. There is no other export path in the
  web app, but anyone with database and key access can call the Python
  functions directly.
- **No ingest rate limit.** Login is throttled; `/ingest` is not, so a
  caller with a bad credential can still drive audit writes.
- **Disclosure key is a file the service reads into memory**, not a key
  that never leaves an HSM or KMS.
- **WebAuthn browser ceremonies are not built.** Verification and
  enrolment helpers exist; the web UI still collects a password and signs
  with a software key.
- **Blind-index enumeration is a known residual.** Plates are low-entropy.
  Whoever can query or hold the index key can grind the plate space. In
  remote mode this is online, rate-limited, and logged; it is not
  eliminated. Tokenization at the sensor is the intended direction and is
  not implemented.
- **The hash chain alone cannot detect deletion of the newest audit
  entries** until they are checkpointed. An attacker who also holds the
  anchor key can forge checkpoints. The independent witness exists to
  close that gap; the window since the last checkpoint remains.
- **Demo accounts, passwords, and TOTP helpers are public** in the README
  on purpose. They are for the local lab demo, not a deployed system.
- **This is not deployable, not certified, and not tested against real
  cameras.** The edge agent ships with a stub recognizer. There is no
  compliance claim.

The longer list lives in the README under
[Known limitations](../README.md#known-limitations-of-this-prototype),
and the measured application findings live in
[threat-model.md](threat-model.md).
