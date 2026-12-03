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
python3 scripts/simulator.py --api-key <printed-by-run_server> --count 30
python3 scripts/edge_agent.py --api-key KEY --watch ./captures \
    --camera-id lab-01 --delete-after --recognizer stub
python3 -m unittest discover -s tests -v
```

`--reset` on `run_server.py` wipes the database. Do not point the demo at
a database that holds real observations.

## Known limitations (please do not re-report these as new)

These are already disclosed. A report that only restates one of them is
still welcome if you have a *new* way it can be abused, but the limitation
itself is not a surprise.

- **Plates leave the edge in plaintext today.** The edge agent buffers
  observations as plaintext JSONL and sends them to `/ingest` in the
  clear. The application then seals the record. Encrypting plates on the
  device, before they travel, is planned and is not on `main` yet. A
  packet capture of the ingest path, a debug log, or a stolen send buffer
  therefore yields plate text. See [THREAT_MODEL.md](THREAT_MODEL.md).
- **Sealing happens after ingest, not at the camera.** With a separated
  disclosure service, the application cannot decrypt *stored* observations.
  That is a different claim from "the application never sees the plate."
  Only the first is true today, and only when disclosure is actually
  separated. In the default laptop demo the disclosure key is still loaded
  into the same process.
- **No ingest TLS or device identity in the laptop demo.** Sensors
  authenticate with a per-source bearer API key or HMAC signed ingest, not
  mTLS or a TPM-held device key. Bearer keys are secrets on the wire.
  HMAC signed ingest (already tested in the suite) spends nonces and
  refuses replays; the edge agent does not send signed requests yet.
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
