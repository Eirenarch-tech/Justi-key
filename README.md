# JustiKey — Privacy-First ALPR Laboratory Prototype

> **Laboratory prototype.** This is not a deployable system, not a
> legal-compliance certificate, and it comes with no warranty. See
> [Known limitations](#known-limitations-of-this-prototype),
> [SECURITY.md](SECURITY.md), and [License](#license).

JustiKey is a laboratory prototype exploring privacy-first license-plate
recognition (LPR/ALPR) access control. It is built around one principle —
collecting a sensor event should not automatically grant someone the
authority to identify, search, or use that event — but the prototype
**still assumes continuous collection**. Identifiable history is locked
only after ingest. This is an experiment in access control, not a claim
that collection itself has been minimized.

License-plate observations may be ingested continuously. Historical,
identifiable records then stay locked until a request is created and
**approved by a second, distinct login** (a different username;
self-approval is refused). The request names a legal authority, which in
this prototype is a **free-text field an approver attests to, not a
verifiable document**. Use is limited to one plate and a time window —
"narrow" here means at most **14 days** and **5 disclosures** per
approval, unless those defaults are changed — and every step is recorded
in a tamper-evident audit ledger. A hash chain alone cannot detect
deletion of the newest entries until they are checkpointed; an attacker
who also holds the anchor key can forge checkpoints. See
[External anchoring](#external-anchoring-detecting-tail-truncation-after-a-checkpoint).

This repository is a runnable prototype of that architecture. It runs on the
Python standard library with a single dependency — `cryptography`, for
AES-256-GCM encryption at rest — and no external services, so the whole
workflow can be exercised on a laptop.

Justi-key is a public Apache-2.0 laboratory prototype from Eirenarch
Technologies Inc. How to report a vulnerability is in
[SECURITY.md](SECURITY.md).

## Run the demo in 2 minutes

Requires **Python 3.10+**. The data is synthetic, the demo accounts are
public in this README, and nothing here is a deployable system or a
legal-compliance certificate. See
[Known limitations](#known-limitations-of-this-prototype).

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
python3 -m pip install -r requirements.txt   # one dependency: cryptography
python3 scripts/demo.py            # or: scripts/demo.sh   or: make demo
```

That one command starts a throw-away JustiKey and an independent audit witness (in
`./demo_data`, wiped on every run, never your real database) and acts out the whole
idea against the real web app, in about two seconds:

1. **Plates arrive.** 28 synthetic observations from a sample feed plus live traffic
   from the camera simulator are ingested.
2. **The history is sealed.** The demo reads the raw database file and shows that none
   of the plates appear in it; each record is sealed under a disclosure key. In the
   default laptop demo that key is still loaded into the same process, so the
   application can open sealed records.
3. **A two-person, scoped unlock.** `officer1` files a request for one plate in one time
   window and is refused until `supervisor1` signs an approval (password + one-time
   code). `officer1` may then read that plate's four sightings, and nothing else: a
   second plate on the same approval is denied and logged. Self-approval is refused.
4. **The ledger is verified, then attacked.** The independent verifier checks the hash
   chain, the signed checkpoints and the witness. Then, on *copies*, the demo (a) rewrites
   one entry (the chain breaks at that entry) and (b) deletes the disclosure and everything
   after it (the chain still looks fine, but the checkpoints and the witness prove
   entries were removed).

When the story ends the web UI stays up so you can click around:
`http://127.0.0.1:8080/login` with `officer1` / `Requester#2026!`, `supervisor1` /
`Approver#2026!`, `auditor1` / `Auditor#2026!`. Codes for the second factor:
`JUSTIKEY_DB=demo_data/justikey.db python3 scripts/show_totp.py officer1`. Press Ctrl-C to
stop. Useful flags: `--no-serve` (run the story and exit), `--port`, `--witness-port`,
`--data-dir`, and `--screenshots DIR` (needs `pip install playwright` and a Chrome or
Chromium).

| Counts only, no plates | Second person signs | One plate, one window | Ledger verified |
|---|---|---|---|
| ![dashboard](docs/demo/02_dashboard_counts_only.png) | ![approval](docs/demo/03_two_person_approval.png) | ![disclosure](docs/demo/04_scoped_disclosure.png) | ![verify](docs/demo/06_audit_verify.png) |

The story is covered by `tests/test_demo.py`, so it fails the build if any step stops
behaving as described. What the demo does **not** show is as important: the disclosure
key still lives in a file the service reads (see
[docs/threat-model.md](docs/threat-model.md) and
[docs/camera-threat-model.md](docs/camera-threat-model.md)), there is no real
plate recognition (the edge agent ships with a stub), and the WebAuthn browser
ceremonies are not built.

## Known limitations of this prototype

This is a lab prototype, not a deployable system. Read
[docs/threat-model.md](docs/threat-model.md) and
[docs/camera-threat-model.md](docs/camera-threat-model.md) alongside this list — they
state what the architecture does and does not defend against, including
the residuals that survive every control here. A shorter researcher-facing
list is in [docs/TESTING_SCOPE.md](docs/TESTING_SCOPE.md).

**Particularly relevant for reviewers of the camera path:**

- **Plates still leave the edge unsealed.** The edge agent now signs every
  request, refuses plain HTTP to any non-loopback address, can pin the
  server's key, and keeps its send buffer encrypted with a key outside the
  buffer file (see [Edge transport and retention hardening](#edge-transport-and-retention-hardening)).
  But the plate itself is still sent in the clear inside that TLS session,
  and the server seals it on arrival. Sealing plates to the disclosure key
  at the edge, before they travel, is planned and is not on `main` yet. A
  compromised application, a TLS-terminating proxy, or a debug log on the
  server therefore yields plate text, and so does someone who has the
  running edge box (they can read the buffer key and the signing secret).
- **`camera_id` and `captured_at` stay plaintext** on stored observations.
  They are needed to filter and operate the system, and they are not
  sealed.
- **This prototype has not been tested against real cameras.** The edge
  agent ships with a stub recognizer. It is not a deployable access-control
  product and makes no compliance claim.
- **Crop confirmation is not available on the key-custodian path.** With a
  separate key custodian configured, `disclose_crop` raises and the crop
  stays sealed rather than opening by a less safe route. Visual
  confirmation therefore works only with the in-process or remote
  disclosure service, not with the stage-5 custodian.
- **Every outbound HTTP client except the demo's scripted browser (same-origin only) refuses redirects, and refuses plain
  HTTP off the box.** The edge agent, the simulator, the disclosure-service
  clients (`justikey/transport.py`, `justikey/disclosure.py`),
  `justikey/anchor.py` (witness submission) and `scripts/verify_audit.py`
  use a no-redirect opener, so signed headers or a bearer key are never
  re-sent to a host the operator did not configure. Plain `http://` to a
  non-loopback host is refused by every one of them, witness clients
  included — a witness checkpoint is what makes audit-tail truncation
  detectable, and an interceptable or alterable checkpoint undermines
  exactly that — unless its own clearly named, off-by-default lab flag or
  setting allows it (`--lab-allow-insecure-http` for the edge agent;
  `--lab-allow-insecure-witness` or `JUSTIKEY_LAB_ALLOW_INSECURE_WITNESS=1`
  for the witness clients). The one exception is the scripted browser in
  `scripts/demo.py`, which follows a redirect only within its own local
  server's origin and refuses any other.
- **Chunked request bodies are refused.** The web app understands only
  `Content-Length`; a request carrying `Transfer-Encoding` gets a 400 and the
  connection is closed, rather than risk leaving unread bytes that a proxy
  could treat as a smuggled second request. Clients that stream with chunked
  encoding must send a length instead.
- **The login form carries a double-submit CSRF token.** `/login` sets a
  short-lived cookie and a matching hidden field and refuses a POST where they
  differ. Every other state-changing form already used the per-session token.
- **Custodian-mode confirmations open more than one record.** With a key
  custodian, one confirmation opens every new matching record under that
  approval, once each (previously a plate with several matching rows made
  disclosure fail). A replay of an already-opened record, or reuse under a
  different approval, is refused. The non-custodian path stays strictly
  one record per confirmation. The per-approval disclosure cap still applies.
- **`agreement_count` is sender-asserted.** The server believes it only from
  a signed, registered source and ignores it otherwise; it cannot count
  the frames itself. A compromised signing device can claim any agreement.

**On authorization, scope, and retention:**

- **"Two-person" means a second, distinct login.** The data layer refuses
  `requested_by == approver_id`. It does not stop one person who holds both
  passwords, or an operator who can create both accounts.
- **Legal authority is a free-text field** an approver attests to. It is
  not a cryptographically signed or otherwise verifiable warrant document.
- **"Narrow" scope is one plate and a time window, with defaults of 14
  days and 5 disclosures per approval.** Those caps are real and
  configurable. A deployment that raises them can again cover months of
  one plate's history with one approval.
- **Retention defaults to 30 days.** The running server purges expired
  observations hourly on its own, and `scripts/enforce_retention.py` does
  the same from cron or a systemd timer (`docs/retention.md`). The purge
  is audited. Both are off if you set the retention days to 0, and the
  in-app job is off if you set `JUSTIKEY_RETENTION_INTERVAL=0`.
  `camera_id` and `captured_at` are plaintext, so they are deleted on the
  same schedule, not hidden in the meantime.

**Not implemented, and needed before real plate data:**

- **The WebAuthn browser ceremonies.** Assertion verification, the custody
  layer and credential enrolment are built and tested; the registration and
  assertion pages that would let a user enrol and use a security key through
  the web interface are not. Hardware custody works today only for a
  deployment that obtains the registration values by other means.
- **The disclosure key in hardware.** It is a file the service reads into
  memory. An HSM or KMS that performs the key agreement itself, and re-checks
  scope before doing so, is the next concentration of risk to break up
  (threat-model finding 2).
- **Hardware-bound device identity for sensor ingest.** Sensors sign with
  a per-source HMAC secret, and mutual TLS is available, but neither is
  bound to a physical device: a copied secret works anywhere. A TPM or
  secure-element key is not built.
- **Enterprise identity** — FIDO2/WebAuthn, CAC/PIV, or an IdP — in place of
  local accounts with TOTP.
- **Asymmetric anchor signatures and WORM or transparency-log anchoring.**
  The prototype ships HMAC checkpoints plus an independent witness, so a
  party holding the anchor key can forge checkpoints.
- **Ingest rate limiting.** Login throttling exists; the ingest endpoints
  have none, so a caller with a bad credential can still drive audit writes.
- **Legal holds, multi-tenancy, intrusion monitoring, and incident-response
  tooling.**
- **A durable job to prune spent TOTP records.** Sessions are purged
  opportunistically at login; `used_totp` rows accumulate.

**Implemented, but read the caveat:**

- **Proof of presence.** The requester signs each disclosure, so a stored
  approval is no longer enough on its own *when a requester key is
  enrolled*. With a software key the attacker's window narrows to moments
  the requester is actually working rather than closing entirely. With
  hardware it would close — a WebAuthn authenticator never exports its
  private key — but the browser registration and assertion ceremonies are
  not implemented, so the web interface today collects the requester's
  password and signs with a software key. See the WebAuthn bullet under
  **Not implemented** above. If no requester key is enrolled, a genuine
  stored approval can still be replayed.

- **Keys outside the database.** Data, index, anchor and disclosure keys can
  all be supplied from a secrets manager, and under v3 the disclosure and
  index keys live in a separate service. The development fallback writes a
  key file beside the database and says so on stderr every time.
- **Login lockout.** Accounts lock after repeated failures and the lockout is
  audited. It is per-username, so it does not stop password spraying across
  many accounts.

## Security

Good-faith testing of the **local lab demo** is welcome. Please report
vulnerabilities privately — see [SECURITY.md](SECURITY.md) for how to
reach us, what response time you can expect from a lab prototype, and the
safe-harbor terms (the local demo only; never deployed cameras or
third-party systems).

- [Testing scope](docs/TESTING_SCOPE.md) — what is in and out of scope,
  how to spin up the demo, and known issues you should not re-report as
  new.
- [Camera-to-Justi-key threat model](docs/camera-threat-model.md) — residuals on
  the camera path, including that plates still leave the edge unsealed.
- [Architecture threat model](docs/threat-model.md) — findings the test
  suite already measures.

## Running the server yourself

The guided demo above is the supported entry point. To start the pieces
separately, after the same venv install:

```bash
python3 scripts/run_server.py --port 8080
# in another terminal, after noting the key id and signing secret the server printed:
python3 scripts/simulator.py --key-id demo-simulator --api-key <signing-secret> --count 30
```

Open http://127.0.0.1:8080/login. The first `run_server.py` run prints the
same demo accounts as the guided demo. TOTP codes for a database created
this way in the current directory:

```bash
python3 scripts/show_totp.py officer1
```

If you just ran `scripts/demo.py`, the database is under `demo_data/`
instead:

```bash
JUSTIKEY_DB=demo_data/justikey.db python3 scripts/show_totp.py officer1
```

Optionally run an independent audit witness alongside the server, so
deletion of the audit tail becomes provable rather than merely suspected:

```bash
python3 scripts/witness_server.py --port 8090 --store witness.jsonl
JUSTIKEY_WITNESS_URL=http://127.0.0.1:8090 python3 scripts/run_server.py --port 8080
```

Use `--reset` to wipe the database and start over:
`python3 scripts/run_server.py --reset`.

## Demonstration workflow

1. `officer1` signs in (password, then TOTP) and creates an authorization
   naming a case number, a legal authority (a free-text field, not a
   verifiable warrant document), an investigative purpose, a single target
   plate, and a bounded time window. The request sits in `pending` state —
   nothing is disclosable yet.
2. `officer1` cannot approve their own request: the UI hides the control,
   and the server independently rejects it even if the request were forged.
   "Two-person" here means a second, distinct login, not a second human
   the system can verify.
3. `supervisor1` signs in separately, reviews the request, and approves it
   with their password and a fresh TOTP code. The password unlocks their
   signing key, so the approval is signed rather than merely recorded.
   Approval is valid for ~30 minutes.
4. `officer1` can now search — but only for the exact plate named in the
   authorization, and only within the authorized time window. Any other
   plate, a stale/expired authorization, or an authorization belonging to
   someone else is denied and logged.
5. `auditor1` signs in and can review every event in the hash-chained audit
   ledger, publish a checkpoint of the ledger head, and run an integrity
   check from the UI or the command line:

```bash
python3 scripts/verify_audit.py justikey.db
python3 scripts/verify_audit.py justikey.db --witness http://127.0.0.1:8090
```

`verify_audit.py` deliberately re-implements every check from scratch
against the raw stored files, rather than importing the server's own audit
module — an independent verifier, not a callback into the code that wrote
the ledger. It reports three layers: the hash chain, the local anchor log,
and an independent witness (see
[External anchoring](#external-anchoring-detecting-tail-truncation-after-a-checkpoint)).

## Architecture

```
justikey/
  config.py      settings (paths, lifetimes, cookie flags) via env vars
  db.py          SQLite schema and connection helper
  crypto_utils.py  PBKDF2 password hashing, RFC 6238 TOTP, session tokens
  timeutil.py    canonical UTC timestamps for lexicographic window compares
  audit.py       hash-chained audit ledger (append + verify)
  models.py      data access: users, sessions, events, authorizations
  anchor.py      signed checkpoints making tail truncation detectable
  adapters.py    vendor payload translation into one canonical observation
  crypto_store.py AES-256-GCM field encryption and keyed blind index
  approvals.py   approver signing keys and signed authorization statements
  sealing.py     per-record seal with a public key, open with the private one
  kem.py         named key-agreement suites for jk-seal-v4 envelopes
  disclosure.py  the only path that opens a sealed record (local or remote)
  policy.py      disclosure policy engine — the only path to protected data
  custody.py     software and WebAuthn proof envelopes over one statement
  presence.py    requester proof-of-presence at disclosure
  webauthn.py    WebAuthn assertion verification (browser ceremonies not built)
  registry.py    versioned approver/requester registries the service owns
  servicekit.py  shared HTTP, ledger, and registry plumbing for the services
  custodian.py   the key holder that authorizes the unwrap operation
  transport.py   custodian framing: HTTP in development, vsock in an enclave
  enclave.py     enclave-side handling of a KMS CiphertextForRecipient
  templates.py   minimal HTML templating (all interpolation is escaped)
  webapp.py      http.server-based router, auth flow, CSRF, all routes
  seed.py        deterministic demo accounts + sensor API key

scripts/
  demo.py           guided one-command demo (also scripts/demo.sh, make demo)
  run_server.py     start the app (seeds demo data on first run)
  simulator.py      synthetic ALPR observation generator (no camera needed)
  show_totp.py      dev helper: current TOTP code for a demo account
  anchor_audit.py   publish a checkpoint of the ledger head on demand
  witness_server.py independent witness holding its own copy of checkpoints
  manage_sources.py register, rotate, suspend, and revoke sensor feeds
  edge_agent.py     device-side recognition with store-and-forward buffering
  audit_confidence.py  review a third-party ALPR CSV/JSON export and discard low-certainty reads
  encrypt_store.py  migrate a plaintext database to encryption at rest
  enforce_retention.py delete observations past their retention period
  seal_store.py     migration ceremonies: v1 -> v3, and the v3 -> v4 reseal
  manage_keys.py    enrol hardware authenticators; export the service registries
  disclosure_server.py the disclosure service, as its own process and principal
  custodian_server.py  the custodian: verifies the whole context, then agrees once
                       (--transport vsock inside a Nitro enclave)
  capability_poc.py standalone capability-model demonstration
  verify_audit.py   independent verifier: chain + anchors + witness

tests/
  test_totp.py        TOTP + password hashing correctness
  test_totp_replay.py single-use enforcement for TOTP codes
  test_audit.py       hash-chain integrity, including tamper detection
  test_policy.py      disclosure policy: ownership, approval, expiry, plate match
  test_timeutil.py    canonical timestamps; window filtering across vendor formats
  test_concurrency.py no audit entry lost under concurrent append; atomic approval
  test_anchor.py      truncation, rewrite, and forged-anchor detection
  test_verify_cli.py  the standalone verifier's own reimplementation of the checks
  test_sources.py     authenticated provenance, revocation isolation, migration
  test_adapters.py    vendor translation, timestamps, confidence, candidates
  test_edge_agent.py  buffering, once-only recognition, recognizer parsing
  test_encryption.py  plaintext absent from disk, AAD binding, key handling
  test_enforcement.py scope breadth, disclosure caps, lockout, retention
  test_signed_ingest.py request signing, replay refusal, need-to-know
  test_approval_signing.py post-approval tampering, forgery, receipts
  test_sealing.py     envelope binding, scoped disclosure, index-key withholding
  test_reseal_v4.py   v3 -> v4 reseal under a new suite and recipient key
  test_ceremony.py    v1 -> v3 migration ceremony refusals and checks
  test_disclosure_limits.py service-side disclosure caps
  test_presence.py    requester presence required; stolen approval is not enough
  test_webauthn.py    assertion verification against a synthetic authenticator
  test_registry.py    registry replacement and rollback detection
  test_custodian.py   stage 5 key isolation; no unrestricted ECDH oracle
  test_custodian_process.py custodian over its real HTTP transport
  test_transport.py   vsock/HTTP framing is not authorization
  test_index_oracle.py custodian /index must not mint tokens for arbitrary plates
  test_demo.py        the guided demo's whole story, end to end
```

## Storage formats: v1, v2, v3 (new envelopes are jk-seal-v4)

How an observation is protected at rest has changed several times, and the
differences are not cosmetic — they are different answers to *who can read
this*. A database records its store mode in `meta.encryption_mode`, and
`crypto_store.encryption_mode(conn)` reports it. **New databases are created
with `encryption_mode=v3`.** That is the store-level split: the application
holds a disclosure public key, and the index key belongs with the disclosure
service. New observations in those databases are written as `jk-seal-v4`
envelopes (`sealing.FORMAT_VERSION`, default suite P-256-ECDH).
`jk-seal-v3` remains readable but is never written. A v3→v4 reseal re-wraps
existing envelopes without changing `encryption_mode`.

| Mode | Protection | Who can read a stored plate |
|---|---|---|
| `none` | plaintext columns | anyone with the file |
| `v1` | AES-256-GCM fields, one root key held by the application | the application, at will |
| `v2` | per-record sealing under a disclosure public key | only the disclosure key holder — in `local` mode, still this process |
| `v3` | v2 plus full envelope binding, with the index key moved out of the application | only the separate disclosure service |

The rest of this section describes v1, because a database created before the
split still uses it and the migration path has to be documented. For how v2
and v3 actually work, see [Per-record sealing](#per-record-sealing-the-application-cannot-decrypt-stored-observations-when-disclosure-is-separate)
and [Running the service separately](#running-the-service-separately-stage-3).

### Legacy v1 encryption architecture

Every other control in JustiKey governs *access*: who asked, who approved,
how narrow the scope was. None of them help if someone simply takes the
database file. A stolen backup, a decommissioned disk, or a copied volume
would yield the entire location history with no authorization, no approval,
and no audit entry -- defeating every control at once.

v1 answers exactly that threat and no other. Plate and location values, and
TOTP secrets, are stored as AES-256-GCM ciphertext
(`justikey/crypto_store.py`). Exact-plate search still works because each
observation also carries a **blind index**: a keyed HMAC of the normalized
plate. Lookups match on the index, so the query never handles plaintext;
values are decrypted only for rows the policy engine has already authorized.

Two keys, derived from one root by HKDF with distinct labels, so the index
key can never decrypt and the encryption key can never build lookup values:

```
root ─┬─ HKDF("justikey:field-encryption:v1") → AES-256-GCM key
      └─ HKDF("justikey:blind-index:v1")      → HMAC-SHA256 index key
```

Each ciphertext is bound by AAD to its capture time and camera, so someone
with write access to the database cannot move a plate ciphertext onto a
different time to fabricate a sighting -- the tag check fails. A wrong key is
detected at startup against a stored canary and refused, rather than silently
writing records that can never be read back.

**Why this is not enough, and what v3 changes.** Both keys come from one
root, and the application holds that root. So a compromised application can
decrypt every record, and — worse — can derive the index key and enumerate
the plate space offline: plates are low-entropy enough that a measured run
recovered three of them in 23.7 seconds. Under v3 the application holds
neither key. It seals against a public key it cannot invert, asks the
disclosure service for scope tokens over an authenticated, rate-limited,
logged channel, and `crypto_store.resolve_index_key()` refuses outright to
produce an index key in remote mode. See
[threat-model.md](docs/threat-model.md) finding 1.

### Key custody is the whole point

A key sitting beside the database protects against a stolen file and nothing
more. Supply it out of band so possession of the database alone is not
enough:

```bash
JUSTIKEY_DATA_KEY=$(openssl rand -hex 32) python3 scripts/run_server.py
```

The generated `*.data-key` file is a development fallback and says so on
stderr every time it is created.

### Migrating `none` → v1

A database created before encryption holds plaintext. `init_db` deliberately
will **not** switch it over on its own -- a half-encrypted store is worse
than either state, because callers cannot tell which rows are protected. The
migration is explicit, transactional, and audited:

```bash
python3 scripts/encrypt_store.py --db justikey.db            # dry run
python3 scripts/encrypt_store.py --db justikey.db --apply
```

Back up first, and be sure the key is one you will still have tomorrow.
Losing it means losing every protected record; that is what encryption means,
and it cuts both ways.

Migrating v1 → v3 is a different and heavier operation, because it ends with
destroying a key that currently opens everything. It is a ceremony, not a
command: see [Migrating v1 -> v3](#migrating-v1---v3-a-ceremony-not-a-command).

### Residual exposure under v1, stated plainly

Listed for the sake of anyone still running a v1 database. The first two
carry over to v3; the third and fourth are what the split removes.

- **The blind index is deterministic.** An attacker holding the database can
  tell that two rows concern the same (still unknown) vehicle and count how
  often it was seen. That is inherent to searchable encryption; removing it
  would mean giving up authorized lookup entirely. *(Carries over to v3.)*
- **camera_id and captured_at stay plaintext.** They are needed to operate
  the system and to bind the AAD. With the blind index they reveal movement
  patterns of an unidentified vehicle, not its identity. *(Carries over to
  v3.)*
- **A running server holds the key.** This protects data at rest, not against
  a live host compromise. *(Removed in v3: the application holds only a
  public key.)*
- **The index key is derivable from the data key**, so a compromised
  application can enumerate the plate space offline and silently. *(Removed
  in v3: the index key lives in the disclosure service and is never derived
  in the application.)*

## Approver-signed authorizations

Approval used to be a status column. Anyone able to write to the database
could flip it — or, more quietly, leave the approval alone and change what it
authorizes. Swapping `target_plate` on an already-approved row yields a
different vehicle's history under a real approval with a real approver's
name on it, and nothing notices.

Approvals are now signed (`justikey/approvals.py`). The approver holds an
Ed25519 key whose private half is wrapped under their password, so approval
requires password **and** TOTP, and the server can only sign while the
approver is actually present. The signed statement covers the case, legal
authority, purpose, target plate, window, requester, approver, and expiry.

Before any disclosure the policy engine rebuilds that statement from the
row's *current* values and verifies it. Live, against a direct database edit:

```
row now says: plate=ZZZ999 status=approved approved_by=2
  (a real approver, a real approval, pointed at a different vehicle)

DENIED: This authorization's approval signature does not match its
        current contents. It may have been altered after approval.
```

An approval also produces a portable receipt — statement, signature, and the
approver's public key — verifiable by a third party without access to the
database.

**What this does not yet do.** The data key still opens every record, so a
server compromised *at the moment an approver is signing* could misuse that
moment. Closing that needs the disclosure service in
[docs/capability-model.md](docs/capability-model.md), demonstrated end to end
by `scripts/capability_poc.py`. What signing buys today is that approvals
cannot be forged for periods when no approver was present, and cannot be
altered afterwards.

**Upgrading:** approvals predating signing are refused by default
(`JUSTIKEY_REQUIRE_SIGNED_APPROVALS=0` to bridge a migration; re-approve
outstanding authorizations). A wrong signature is refused either way.

## Per-record sealing: the application cannot decrypt stored observations (when disclosure is separate)

That claim holds only when the disclosure service runs as its own process
(`JUSTIKEY_DISCLOSURE_URL` is set; see [Running the service separately](#running-the-service-separately-stage-3)).
The default laptop demo and `scripts/run_server.py` use `local` mode: the
private key and index key are loaded into the application process, which can
therefore open sealed records. The split in that mode is structural rather
than enforced.

Encryption at rest protects a database file that has left the building. It
does nothing against the application itself, which under v1 held one key that
opened every observation — so the policy engine was the only thing between a
compromised process and the whole archive.

Each observation is now sealed under its own record key, and that key is
wrapped to a **disclosure public key** (`justikey/sealing.py`). The write path
holds only the public half:

```
encryption mode : v2
plate column    : ''
sealed record   : LVY+Pam6an7uYs0kq5dY1tgVO8RkJr3U3cWH...
wrapped key     : cr4zaLrjPqNh+82BQtcAj5jNxTSVYGRwQ0X4...

search_events returned 1 row(s)
plate value visible to the application: ''
data key cannot open it: WrongKeyError
```

Opening goes through the disclosure service (`justikey/disclosure.py`), which
verifies the approver's signature and **re-derives scope from the signed
statement** rather than trusting the caller's selection — a caller that has
been compromised is precisely the one whose filtering cannot be believed.
Scope is checked against the blind index, so an out-of-scope record is never
opened in the act of deciding not to disclose it.

Handed *every* row in the database, the service still opens only the one the
approval covers.

### Running the service separately (stage 3)

```bash
python3 scripts/disclosure_server.py --port 8090 \
    --key-file service.key --index-key "$INDEX_KEY" \
    --client-secret "$CLIENT_SECRET" --approvers approvers.json \
    --ledger disclosure-audit.db --max-disclosures 25
```

The application then gets the public key and the client secret, and **neither
private key**:

```bash
JUSTIKEY_DISCLOSURE_URL=http://disclosure-host:8090 \
JUSTIKEY_DISCLOSURE_PUBLIC_KEY=<public key> \
JUSTIKEY_DISCLOSURE_CLIENT_SECRET=<secret> python3 scripts/run_server.py
```

With the web application fully compromised — database, environment,
arbitrary SQL, code execution:

| Attempt | Result |
|---|---|
| Read plate/location columns | empty; sealed |
| Decrypt with the application's data key | refused (`WrongKeyError`) |
| Find a disclosure private key on the host | none present |
| Derive the index key and enumerate offline | refused |
| Forge an approval with an attacker's key | refused: the service holds its own approver registry |
| Replay a captured authenticated request | refused: transport nonces are spent once |
| Reuse a genuine approval past its cap | refused: the service counts uses, not the caller |

The service keeps its own hash-chained ledger, and its writes are serialized
so concurrent disclosures cannot fork the chain. It deliberately does not log
the plate in a scope-token request: doing so would rebuild the archive it
exists to protect. The same database holds the state the service owns rather
than trusts: how many times each approval has been spent, and which transport
nonces have been seen.

In `local` mode (no `JUSTIKEY_DISCLOSURE_URL`) the private key and index key
live in the application process, so the split is structural rather than
enforced. That mode is for development.

**Availability becomes a safety property.** With the disclosure key absent,
lawful access stops — correctly — and stops legibly:

```
with the disclosure key present : Disclosed records (1)
with the disclosure key removed : The disclosure service is unavailable, so these
                                  records cannot be opened. Records stay sealed;
                                  no partial disclosure occurs.
key restored                    : Disclosed records (1)
```

### Migrating v3 -> v4: re-wrapping to the custodian's key

```bash
python3 scripts/seal_store.py reseal-v4 --db justikey.db \
    --target-public-key <hex from the custodian's KMS key>          # dry run
python3 scripts/seal_store.py reseal-v4 --db justikey.db \
    --target-public-key <hex> --apply
```

Unlike the v1 migration this **destroys nothing**. The old disclosure key
stays valid for anything not yet resealed, so the store is openable at every
point during the run and an interruption costs a retry rather than an
archive. Batched, resumable, and a no-op on a second run.

Rehearsed against a 5,013-record store built by the pre-v4 code: three live
case files returned 3, 3 and 4 records before the reseal and the same 3, 3
and 4 afterwards; TOTP and sensor secrets untouched; new ingest sealed as v4;
the old X25519 key opened nothing; the chain verified. Two bugs surfaced
doing it, both now covered by tests — the ceremony hit a raw SQLite error on
a v3 store (which has no `seal_kem` column, because there was only one
suite), and `JUSTIKEY_DISCLOSURE_KEM` was honoured when *reading* a store's
suite but ignored when *creating* its key, so a store configured as X25519
got a P-256 key and then read itself as X25519.

### Migrating v1 -> v3: a ceremony, not a command

The last step of this migration destroys a key that currently opens every
record, so it is not one command. Each step is separate, checkable, and
recorded:

```bash
python3 scripts/seal_store.py plan --db justikey.db
python3 scripts/seal_store.py migrate --db justikey.db --approver supervisor1
python3 scripts/seal_store.py verify --db justikey.db
python3 scripts/seal_store.py rekey-credentials --db justikey.db
python3 scripts/seal_store.py destroy-legacy-key --db justikey.db \
    --confirm "destroy the legacy key for justikey.db"
```

`migrate` reseals every observation under its own key, rebuilds every blind
index (the index key changes with the format), and then opens a sample back
out **through the real disclosure path** — search, scope check, service,
envelope — comparing each one against what went in. A migration that wrote an
index the search path cannot reproduce would leave a store that is intact,
verified by every other measure, and permanently unfindable; this is the
check that catches it. It runs while the legacy key is still there, so a
failure is recoverable.

Each step appends to a manifest (`<db>.ceremony.json`): counts before and
after, a digest over every sealed record, the disclosure key id, what the
sample check proved, and key fingerprints. The manifest is a convenience, not
the evidence — its digest goes into the hash-chained audit ledger at every
step, so an altered manifest is detectable against a chain that is itself
externally anchored.

**Two things building this turned up.** First, the v1 root key does not only
protect observations: users' TOTP secrets and sensors' HMAC signing secrets
hang off it too. Sealing the observations moves only the first out of its
reach, so destroying the key at that point would lock every user out of their
second factor and break every signed feed. Hence `rekey-credentials`, which
moves that material onto a fresh key, and hence `destroy-legacy-key`
refusing until it has been run.

Second, the ceremony can only *finish* against a separated disclosure
service. In local mode the application derives the blind-index key from the
same root as the data key, so rotating that root silently rotates the index
key and orphans every stored index — and repairing it would mean resealing
every record, which requires opening them, which under v3 the application
cannot do. `rekey-credentials` checks for that coupling and refuses rather
than producing a store that verifies clean and can never be searched again.
Standing up the service is not an optional hardening step here; it is what
makes the last two steps possible.

## Proof of presence: a stored approval is not enough when a requester key is enrolled

Through stage 3 the disclosure service checks that an approval is genuine,
unexpired, in scope and within its count. Every one of those is equally true
of a request a **compromised application** sends on its own, using an
approval lifted from its own database and the string `requester="officer1"`.
The scope bounds held. Nothing proved the officer was there.

So the requester now signs each disclosure at the moment they ask for it —
not the authorization, which was the approver's signature made earlier, but
*this request*:

```
{"v", "approval_nonce", "statement_digest", "requester", "requester_key_id",
 "request_nonce", "issued_at", "expires_at"}
```

Every field carries weight. `approval_nonce` and `statement_digest` bind the
proof to one approval and to the exact scope the approver signed, so it
cannot be moved onto another approval or onto one whose row was edited after
signing. `request_nonce` is spent once by the service, so one confirmation
buys one disclosure — or, in custodian mode only, opens the matching
records under one approval, once each (the non-custodian path stays strictly
one-shot). A replay of an already-opened record is refused either way, and a
replay under a different approval always is, confirmation or not. The lifetime is capped by the
verifier rather than claimed by the caller — otherwise a compromised
application would simply issue itself one good for a year.

Measured against the attack it exists to stop:

```
no requester key enrolled : approval replayed with nobody present -> OPENED
key enrolled              : refused - this disclosure needs proof that the
                            requester is present; an approval on its own is
                            not sufficient
requester actually present: OPENED (custody: software)
that proof replayed       : refused - already been used
that proof on another approval: refused - made for a different approval
```

### Hardware custody

A password-wrapped key has a fixed ceiling: it passes through this process,
so an attacker already inside gets it at that moment — and keeps it. A
WebAuthn authenticator never exports its private key, so the attacker gets
only the operations a present human physically confirmed, and none
afterwards.

Both are the same proof envelope, so there is one verification path rather
than two sets of bugs:

```
{"alg": "ed25519",  "sig": "<hex>"}                         software
{"alg": "webauthn", "authenticator_data": ..., ...}         hardware
```

The challenge the authenticator signs is the **digest of the exact statement
being authorized**, so an assertion is good for that statement and no other.
User presence is required unconditionally and has no off switch; user
verification (PIN or biometric — the enrolled operator, not whoever picked
the token up) is required per role via `JUSTIKEY_WEBAUTHN_REQUIRE_UV`,
defaulting to every role.
Verification (`justikey/webauthn.py`) checks the signature, the ceremony
type, the challenge, the origin, the RP id, the user-present and
user-verified flags, and the signature counter — each a separate attack, each
a separate refusal. COSE keys are decoded in-module for ES256 and Ed25519
rather than through a CBOR dependency that would parse attacker-supplied
input.

Enrolling hardware **raises** the bar rather than adding to it:

```
attacker knows the password and forges a software proof:
  refused - this principal is enrolled with a hardware authenticator,
            so a software signature is not accepted
```

```bash
python3 scripts/manage_keys.py list --db justikey.db
python3 scripts/manage_keys.py enrol --db justikey.db --user officer1 \
    --credential-id <base64url> --public-key <base64url COSE> --label "YubiKey 5"
python3 scripts/manage_keys.py export --db justikey.db \
    --approvers approvers.json --requesters requesters.json
```

The service reads those registries on its own host and never asks the
application, which is what stops a compromised application choosing whose
keys count:

```bash
python3 scripts/disclosure_server.py --port 8090 ... \
    --approvers approvers.json --requesters requesters.json \
    --presence-mode required
```

`--presence-mode enrolled` (the default) requires a proof from every
requester who has a key, so a deployment can enrol people gradually;
`required` refuses any disclosure without one.

**What an assertion proves, exactly.** That the enrolled authenticator
participated, that a user was present at it, and — where UV is required —
that the operator authenticated to the authenticator. It does **not** prove
the person understood the transaction: a commodity security key has no
display, so what the human reads is a browser prompt rendered by software
that may itself be the compromised component. Only a trusted-display
authenticator would close that. The scope binding is what limits the damage:
a confirmation obtained under false pretences is still worth one disclosure,
inside a scope an approver independently signed.

**Registry integrity.** The registries are versioned, and the service commits
each version and digest to its own ledger. A registry whose contents changed
without the version moving, or whose version went backwards, refuses to start
the service — the two shapes a swapped or rolled-back registry takes. This is
detection, not prevention: an attacker who owns the service host owns its
ledger too. See [threat-model.md](docs/threat-model.md) finding 7.

**Not built:** the browser pages that run the WebAuthn registration and
assertion ceremonies. Verification and enrolment are complete and tested
against a synthetic authenticator (`tests/authenticator.py`) that produces
byte-exact assertions; what is missing is the front door to them. The web
interface today collects the requester's password and signs with their
software key. See [threat-model.md](docs/threat-model.md) finding 5 for
exactly how far each custody gets you.

## Key isolation: the custodian

A non-exportable key in an HSM stops the key being stolen and does nothing
about the second half of the problem. A compromised disclosure service holds
every row's `ephemeral_pub` and credentials to call the KMS; one call per
record decrypts the archive while the key never leaves the hardware. **Raw
ECDH is the unrestricted oracle.**

    KMS protects the key.  The custodian protects the operation.

So `scripts/custodian_server.py` runs as its own process and principal, and
offers two routes and no third:

```
POST /index   a scope token, so the custodian re-derives scope itself
POST /open    ONE record, after verifying the whole disclosure context
```

There is no `/derive`, no `/agree`, no `/unwrap` — a test asserts those
return 404. `/open` takes one record rather than a list, because batching
would let a caller hand over the table and have the custodian sort out which
ones it likes, which is the oracle's shape with extra steps.

Before agreeing to anything it independently re-checks registry versions,
envelope well-formedness, suite, recipient key, the approver's signature,
scope re-derived from **its own** index key, the requester's proof of
presence, freshness, single use, and remaining capacity — then spends the
approval count and the presence nonce in one transaction.

```bash
python3 scripts/custodian_server.py --port 8091 \
    --client-secret "$CUSTODIAN_SECRET" --index-key "$INDEX_KEY" \
    --approvers approvers.json --requesters requesters.json \
    --ledger custodian-audit.db \
    --kms-key-arn arn:aws:kms:...:key/... --attestation-file /run/attestation.bin
```

The application then holds **no private key and no index key**:

```bash
JUSTIKEY_CUSTODIAN_URL=http://custodian-host:8091 \
JUSTIKEY_CUSTODIAN_CLIENT_SECRET=<secret> \
JUSTIKEY_DISCLOSURE_PUBLIC_KEY=<public key> python3 scripts/run_server.py
```

`service_for` installs an opener that *cannot open* — it raises rather than
working — so a code path that ever reaches it fails loudly. And the custodian
owns the spending: the disclosure service still runs every check it ran
before, because a second opinion is the point, but two components both
spending would halve every cap and leave the ledgers disagreeing.

Measured through the real transport, ten sealed records, one genuine approval
naming one of them, replayed against every row:

```
opened: ['SECRET99']
custodian ledger: 1 open_granted, 9 open_refused, chain verifies
plate anywhere in that ledger: no
```

**On Nitro** the custodian runs inside the enclave and the parent proxies over
vsock; `--attestation-file` goes to KMS as `Recipient`, so the secret is
encrypted to the enclave and the parent never sees it, and the key policy can
require the enclave measurement. `GET /publickey` reports `"attested"`, and an
unattested custodian prints a startup notice saying plainly that the
configuration does not meet the objective — a development setup should not
be mistaken for an attested lab enclave.

### The scope-token oracle, and why `/index` had to change

Moving the blind-index key into the enclave is not the same as moving its
capability. While the custodian would answer `index(plate)` for any plate, a
compromised parent holding the archive could ask for a token per candidate
and map every sealed row without opening one — **measured at 25 of 25
records, 100% correct, in 0.44 seconds**.

So the capability is split, not just the key:

| Operation | Answers for | Caller |
|---|---|---|
| `index` | any plate | ingest credential only; an attested custodian refuses to offer it |
| `search-token` | exactly the plate an approver signed for | disclosure credential |

`search-token` verifies the approval before a token exists and spends
nothing, so `open` remains the single transactional point. After the split
the same attack grants 0 tokens in 270 attempts. Mapping the archive now
needs both the ingest capability (on a host holding no archive) and the
archive (which has no such capability). See
[threat-model.md](docs/threat-model.md) finding 7.

### Transport: vsock in a lab Nitro enclave

```
CustodianClient
    ├── HttpTransport     development and process tests
    └── VsockTransport    lab Nitro enclave
```

vsock is the only channel between an enclave and its parent, and the enclave
has no external network and no persistent storage. That is real isolation —
and **not** authorization: once the parent is in the threat model it holds
whatever transport credential the parent holds, and a CID only says which
side of a socket someone is on. Authorization stays entirely with the
approver signature, the presence proof, scope, registry versions, nonce and
cap state, and record identity.

The transport owns framing: a length prefix with a ceiling checked *before*
allocation, read deadlines, bounded concurrency (a refusal, not a queue), one
request per connection, and unknown fields refused rather than ignored. Both
transports call one dispatch function, so they cannot drift in what they
accept.

**An attested custodian refuses to start a TCP listener** and exits 4 —
tested as a real subprocess. Development may use HTTP; it just may not claim
to be attested.

| vsock attack | Result |
|---|---|
| `derive` / `agree` / `unwrap` / `decrypt` | refused: unknown operation |
| `open` with multiple records | refused: exactly one record |
| completed `open` frame replayed verbatim | refused: proof already used |
| oversized / truncated / malformed frames | refused before allocation; no hang |
| stale `CiphertextForRecipient` reused | refused: not this operation's key |

The archive attack re-run over the framed path gives the same answer as over
HTTP — swapping transport must not move record selection out of the
custodian.

### The recipient path

The NSM signs the attestation document; it does **not** decrypt anything. The
enclave generates an RSA-2048 keypair per KMS operation, the NSM attests to
its public key, KMS encrypts the secret to it and returns an empty
`SharedSecret`, and the enclave decrypts with a private key that never left
its memory. `CiphertextForRecipient` is a CMS `EnvelopedData` (RFC 5652) —
RSA-OAEP-SHA-256 over a content key, AES-256-CBC content — and the stand-in
produces genuine DER so the parser is tested against the real format.

**Lab notes, not a production guide:**
[nitro-deployment-runbook.md](docs/nitro-deployment-runbook.md) records how
the custodian was exercised against AWS Nitro Enclaves in a lab setting
(parent instance, EIF build and PCR measurements, the KMS key policy
pinned to `kms:RecipientAttestation:ImageSha384`, vsock-proxy, a
twelve-test acceptance suite, and a migration sequence). It is not a claim
that Justi-key is ready to run with real plate data.

Five of those tests — parent calls KMS directly, no `Recipient`, modified
EIF, wrong PCR, and `SharedSecret` empty on an attested response — **have no
local equivalent that means anything** and must be recorded as AWS evidence
separately from the local suite. `tests/fake_kms.py` is a program this
project wrote to agree with this project.

One principle from that review generalises past KMS and is recorded in
[threat-model.md](docs/threat-model.md): **a control expressed only in policy
that the same principal can rewrite is not an independent control against
that principal.** The disclosure cap, the key registries, the blind-index
capability and the audit chain all became real controls by being *moved*
somewhere the adversary under consideration cannot reach — not by being
written more carefully.

The runbook is also explicit that the KMS administration boundary is *not*
in the key policy: `kms:PutKeyPolicy` is a path to future cryptographic
access, so a principal that can rewrite the policy can grant itself use of
the key. Making that separation real needs an SCP or equivalent governance
above the account, plus alarms on policy changes.

**Not built:** the NSM attestation request needs the device; the vsock round
trip needs a kernel with vsock routing (this one binds listeners but has no
`vsock_loopback`); the KMS behaviour is exercised against a stand-in
implementing the documented policy semantics, not against AWS. Each is a
named refusal or a stated gap rather than a stub. See
[stage-5-key-isolation.md](docs/stage-5-key-isolation.md).

## Limits enforced in software, not policy

The stated goal is to turn privacy requirements into enforceable
architecture. These were previously human expectations only:

| Control | Setting | Default |
|---|---|---|
| Maximum authorization time window | `JUSTIKEY_MAX_WINDOW_DAYS` | 14 days |
| Disclosures per approval | `JUSTIKEY_MAX_DISCLOSURES` / `--max-disclosures` | 5 |
| Proof-of-presence mode | `JUSTIKEY_PRESENCE_MODE` / `--presence-mode` | enrolled |
| Proof-of-presence lifetime | `JUSTIKEY_PRESENCE_TTL` | 120s |
| Roles needing hardware user verification | `JUSTIKEY_WEBAUTHN_REQUIRE_UV` | all |
| Failed sign-ins before lockout | `JUSTIKEY_MAX_FAILED_LOGINS` | 5 |
| Lockout duration | `JUSTIKEY_LOCKOUT_SECONDS` | 900 |
| Observation retention | `JUSTIKEY_RETENTION_DAYS` | 30 days |

**Scope breadth.** A request wider than the default **14 days** (or
spanning years) is refused before anyone can approve it, and the limit is
re-checked at disclosure time -- a check applied only at creation could be
bypassed by any path that edits an authorization afterwards. Fourteen days
is a cap, not a tight investigative window, and a deployment can raise it.

**Disclosure cap.** One approval no longer authorizes unlimited re-querying
inside its window — and the count that enforces that is kept by the
*disclosure service*, not by the application. This matters because the
application is the component assumed compromised: it holds every approval
row, so it can replay a genuine signed approval straight at `/disclose` and
never run its own check. The service claims a use from
`disclosure.UsageStore` — keyed by the approval's nonce, inside a
`BEGIN IMMEDIATE` transaction, in its own database — before it opens
anything, so the sixth attempt (with the default cap of 5) is refused whatever the
caller says about the first five, restarts do not reset the count, and concurrent requests cannot both slip
past the last slot. The application keeps its own count too, but only so the
honest path can refuse early with a specific message.

A signed request to the service is also single-use: `X-JustiKey-Nonce` is
spent once, so a captured authenticated request cannot be resent inside the
clock-skew window. See [threat-model.md](docs/threat-model.md) finding 5 for
what remains — within a live approval's scope, window and remaining count, a
compromised application can still act in a requester's name.

**Oversight is itself audited.** Reading the audit log and running an
integrity check are recorded. The ledger names every plate ever
investigated, so the one role able to see everything must not be the one role
nobody can review.

**Brute force.** PBKDF2's cost bounds an attacker's guess rate but never
stops it; accounts now lock after repeated failures, and the lockout is
audited.

**Retention.** Indefinite retention of location history is itself the harm
this system exists to limit, and deletion is the only control that gets
stronger with time -- a record that no longer exists cannot be disclosed by a
future compromise or a future policy change. Purges are audited, and audit
entries outlive the data they describe.

```bash
python3 scripts/enforce_retention.py --db justikey.db            # dry run
python3 scripts/enforce_retention.py --db justikey.db --apply    # delete now
```

The default is 30 days. The server also runs this itself every hour
(`JUSTIKEY_RETENTION_INTERVAL`), and `docs/retention.md` has a crontab line
and a systemd timer for deployments that prefer their own scheduler.

## Integrating other LPR systems

JustiKey's privacy architecture is indifferent to who made the camera, which
only works if every upstream format is reduced to one canonical observation
at the trust boundary. Integration therefore has two halves: **who is
sending** (identity) and **what they sent** (translation).

### Sources: authenticated identity, independent revocation

Every camera, edge device, or upstream ALPR system is a registered *source*
with its own credential:

```bash
python3 scripts/manage_sources.py register gate-north "North gate camera" \
    --adapter justikey --operator "in-house"
python3 scripts/manage_sources.py list
python3 scripts/manage_sources.py rotate gate-north      # new key, retire old
python3 scripts/manage_sources.py suspend gate-north     # pause a feed
python3 scripts/manage_sources.py revoke gate-north      # cut one vendor off
```

Two properties matter and neither is cosmetic:

**Revocation is per-source.** Cutting off one vendor leaves every other feed
running. A single shared ingest key cannot do this — revoking it stops
everything, so in practice nobody revokes it.

**Provenance is proven, not claimed.** The source an observation is
attributed to comes from the credential it authenticated with. A payload may
still carry the vendor's own feed name; it is stored as `source_id` (a claim,
kept for troubleshooting) and never becomes identity. The authenticated
source is `source_ref`, and it is what audit attribution and provenance use.
Ingest audit entries read `source:gate-north` because that source proved it,
not because the payload said so.

Credentials are separate rows from source identity, so a key can be rotated
or one of several revoked without disturbing the feed's history.

### Adapters: one observation shape

Each source declares the payload format it speaks, and `justikey/adapters.py`
translates it. Three ship today:

| adapter | shape |
|---|---|
| `justikey` | JustiKey's native observation |
| `flat_epoch_v1` | flat fields, epoch timestamps, 0–100 score |
| `nested_results_v1` | recognizer output with a ranked `results` array |

Adapters normalize the things that silently corrupt a scoped search:
timestamps become one fixed-width UTC form regardless of epoch-millis, `Z`
suffix, or offset; confidence becomes 0.0–1.0 whether the vendor sent a
fraction or a percentage, and a missing or unparseable score is left blank
so ingest can drop it as low certainty rather than inventing 0.9. For `nested_results_v1`, only the winning candidate
is stored — keeping rejected guesses about a vehicle would widen the
protected record for no investigative benefit.

Sending the wrong format for a source's adapter is rejected with a 400 rather
than silently mangled.

**These are reference patterns, not certified vendor integrations.** The two
generic adapters model the payload shapes that dominate in practice. A real
vendor adapter needs that vendor's specification and captured sample
payloads, and should ship with fixtures of those samples in the test suite.
Add one with `@adapter("name")` and set the source's `adapter` column.


### Misread protection

A common harm of ALPR is that a low-certainty or unstable read of someone
else's plate leads to that person being stopped or questioned. JustiKey
drops those reads instead of storing them.

**Defaults:**

- Minimum confidence **0.98**. The floor is **0.96**: you cannot configure a
  lower threshold unless `JUSTIKEY_LAB_ALLOW_LOW_CONFIDENCE=1` is set
  explicitly. 0.90 and below is the band where character substitutions
  (O/0, B/8, 1/I) commonly appear; the floor sits above that band. The
  default is stricter still, because many engines will emit 0.98 and we
  would rather drop a true read than store a look-alike.
- Multi-read agreement of **3** consecutive high-certainty reads of the
  same plate string before the edge agent emits an observation. The floor
  is **2** (the minimum that is still agreement). A single read is not
  accepted without the lab override. **The agreement count is
  sender-asserted.** The server sees one read at a time and cannot count the
  frames behind it, so `/ingest` believes an `agreement_count` only from a
  registered source that authenticated with a verified signed request. On
  any other path (a bearer key, an unsigned lab request) the number is
  ignored, the read counts as one, and it is discarded. A signing source
  that lies about agreement is still believed: the signature proves who
  sent it, not that the frames existed.
- A missing or unparseable score is treated as low certainty and discarded.
  The adapter no longer invents a default of 0.9.
- Every disclosed match is marked **unverified** until a person records a
  visual confirmation against the sealed plate-region crop, when one was
  stored. That confirmation is an attestation that someone compared the
  read to the crop, not a finding of guilt or identity. JustiKey does not
  decide guilt, and no action should be taken on an unverified match. Until a reviewer
  confirms, the disclosure page shows the plate, time and confidence (what
  the reviewer needs to compare with the crop) but **withholds camera,
  location and source**. A rejection marks the read as a misread and
  **excludes it from every later disclosure result** (it is counted, not
  shown). This is enforced in the disclosure results page; there is no
  other export path in the web app. Anyone with access to the database and
  the keys can call the Python functions directly and bypass it. It does not
  stop a person who copies the plate and time down by hand.

The filter runs at the edge agent **and** at `POST /ingest`, including
third-party ALPR feeds. A per-source mapping names which payload field
holds the score, whether it is a 0–1 unit or a 0–100 percentage, and a
per-source threshold that still cannot go below the floor. Discarded reads
are counted per source in the dashboard and in the audit ledger; the
ledger entry has no plate text, and the plate is never sealed or indexed.

To review an export from another ALPR system without ingesting it:

```bash
python3 scripts/audit_confidence.py path/to/export.json
python3 scripts/audit_confidence.py path/to/export.csv --field score --scale percent
```

The report is counts only. `--accepted-out` writes the rows that would be
kept, if you want to ingest them later.

**This reduces misreads; it cannot eliminate them.** Confidence scores are
produced by the recognizer, are not calibrated probabilities, and are not
comparable across engines. Agreement and a high threshold cut down
transient OCR flicker and low-certainty look-alikes. They are not a
guarantee that a stored plate is the vehicle that was there, and they do
not make a disclosed match into evidence of guilt.

**Scoped plate-region crop.** A tight crop of the plate, not a full frame
and not a scene, may be stored with a high-certainty read so a reviewer
can catch residual misreads that still pass the 0.98 threshold. The crop
is sealed under the same disclosure key and record identity as the plate,
in a separate envelope, so opening a disclosure does not also open the
image. It is unsealed only after a two-person scoped disclosure, only on
the confirmation step, and every view is written to the audit ledger
(without the image bytes). It is deleted with the observation when
retention runs. Third-party feeds may supply a crop optionally, under the
same limits (PNG or JPEG, at most 400×160 px and 16 KiB, and a wide
plate-like aspect ratio). An attached crop that exceeds those limits
refuses the whole observation, so a full frame is not silently dropped
while the plate is kept. If no crop is supplied, review is still against
the disclosed text.

This is a privacy tradeoff. Even a tight plate crop can show a sliver of
the vehicle, a bumper sticker, or, if a feed sends a sloppy crop, more
than a plate. Size and shape limits cannot prove a third-party image is
only a plate. Raw frames and context images are still not accepted.

### Batch ingest and intermittent links

`/ingest` accepts either a single observation or
`{"observations": [...]}`. Each item is translated independently: valid ones
are stored, invalid ones are reported per-index and audited, so one
malformed read does not discard a whole batch. Batching is what lets an edge
device flush a backlog after an outage.

### The federation hazard — read before building outbound query

Several commercial ALPR networks expose *search* APIs, and "let investigators
query them from JustiKey too" is the obvious next feature. Built naively it
would undo the access-control claim this prototype is exploring.

Every control here — the warrant record, the second approver, the plate and
time scope, the audit entry — governs the local event store. An outbound
query to a third-party network that skipped those checks would let anyone
with a JustiKey login obtain exactly the history JustiKey exists to protect,
while the audit ledger recorded nothing. JustiKey would become a laundering
layer that makes unaccountable search look accountable.

If federated query is built, it must be strictly harder than local search,
never easier:

- An outbound query requires an approved, unexpired authorization, checked by
  the same policy engine, before any request leaves the building.
- The remote query is constrained to the authorized plate and time window;
  the authorization is the only thing that can widen it.
- The request *and* its response are audited — including a query that
  returned nothing, since a null result still reveals that someone asked.
- Results are held under the same scope and expiry as local records, not
  cached into a parallel store that outlives the authorization.
- Each federated network is a peer with its own credential and its own
  revocation, exactly as inbound sources are.

None of this is implemented. It is written down because the safe design and
the naive one look similar at the API layer and diverge completely in what
they permit.

## The lab edge agent (not a camera product)

The edge agent (`scripts/edge_agent.py`) is the device-side half, and it runs
today:

```bash
python3 scripts/edge_agent.py --url https://justikey.example --key-id gate-north \
    --api-key SIGNING_SECRET --ca-file ca.pem --watch ./captures \
    --camera-id gate-north-01 --delete-after
```

It watches a directory the camera writes frames into, recognizes plates,
buffers observations to disk, and flushes them in batches when the link
returns. A frame is recognized once and only once — tracked across restarts,
because re-reading frames would invent observations that never happened.

**Recognition is pluggable.** JustiKey depends on nothing outside the
standard library, so no CV stack ships here. `--recognizer stub` produces
deterministic fake reads so the whole pipeline can be exercised without a
camera. `--recognizer command` shells out to any engine and parses its output
(JSON or `PLATE,CONFIDENCE` lines). Swapping engines never touches JustiKey.

The device holds no policy, answers no queries, and keeps no history beyond
its send buffer. Its credential is revocable on its own, and it cannot
search the archive. The send buffer is encrypted at rest, but the plate is
still sent unsealed inside TLS and sealed by the server on arrival — see
[Known limitations](#known-limitations-of-this-prototype),
[Edge transport and retention hardening](#edge-transport-and-retention-hardening),
and [docs/camera-threat-model.md](docs/camera-threat-model.md). Prefer `--delete-after`
in the lab — the frame is more sensitive than the plate read.

### Edge transport and retention hardening

What the edge-to-server path does now, and what it still does not do. The
full detail, with commands, is in [docs/edge-transport.md](docs/edge-transport.md)
and [docs/retention.md](docs/retention.md).

- **Every request is signed.** The agent signs a timestamp, a fresh nonce,
  and the body with the device's signing secret; the secret is never sent.
  Ingest **refuses unsigned requests by default** and refuses replays, edited
  bodies, and stale timestamps. `JUSTIKEY_LAB_ALLOW_UNSIGNED_INGEST=1` turns
  that off for an old lab sensor; new sources default to signing.
- **HTTPS off the box.** The agent refuses `http://` to anything that is not
  loopback. `--ca-file` trusts a private CA, `--pin-sha256` pins the server's
  public key, and `--client-cert`/`--client-key` add mutual TLS (the server
  takes `--tls-cert`, `--tls-key`, `--client-ca`). A certificate or pin
  failure holds the data and sends nothing. Redirects from the ingest server
  are refused, never followed.
- **Encrypted send buffer.** Buffered observations are AES-256-GCM
  encrypted, with the key in `JUSTIKEY_EDGE_BUFFER_KEY` or a separate key
  file, never in the buffer. Unsent observations older than 72 hours are
  discarded.
- **Not done.** Plates are not sealed at the edge, so the server still sees
  each plate on arrival. A signing secret is not hardware-bound. A response
  lost after the server accepted a batch can cause a duplicate on resend.
  See [docs/camera-threat-model.md](docs/camera-threat-model.md).

### What camera hardware would involve (lab notes)

The honest split: the agent can already watch a directory, buffer
observations, and flush them signed over HTTPS with an encrypted buffer —
but it still sends each plate unsealed inside that session, and the signing
secret is not bound to hardware. That privacy work is **not** done.
Recognition and optics are a genuine, separate engineering effort, and
this prototype has not been tested against real cameras. The hard parts
of a real camera would be optics and ML, not the JustiKey interface.

- **Optics dominate.** Plates are retroreflective, so IR illumination and a
  matched IR-pass filter matter more than sensor megapixels. A short exposure
  is needed to freeze a moving vehicle, which forces the illuminator to be
  strong. Fixed focus at a known distance and a narrow field of view beat a
  wide general-purpose lens.
- **Compute.** A Raspberry Pi 5 class board handles a single lane at modest
  frame rates; heavier detector plus OCR models want something like a Jetson
  Orin Nano. Decide the frame budget before choosing models.
- **Recognition.** Plate detection then OCR, as two stages. Accuracy is an
  iterative grind against motion blur, skew, weather, night glare, and
  regional plate formats — not a one-time integration.
- **Licensing.** Check the license of any engine before you bundle it into
  something you distribute; some well-known ALPR engines are AGPL.
- **Field reality.** Mounting angle, enclosure heat, lens cleaning, and power
  determine real-world accuracy at least as much as the model does.

A sensible lab order is: prove the pipeline end-to-end with the stub
recognizer (this is what the repo does today; the default stub emits one
synthetic plate at 0.995 in every frame, so any three frames produce a
read, and `--stub-mode varied` shows the filters dropping reads instead), swap in an off-the-shelf
engine behind `--recognizer command` and measure accuracy on footage you
are authorized to use, and only then decide whether custom hardware and a
custom model are worth considering. None of that makes this prototype a
camera product.

### Collection is continuous; access is locked after ingest

Sensors (or the simulator) authenticate with an API key and POST
observations to `/ingest`. Ingestion never makes a plate searchable by
itself, but the prototype still collects continuously — the lock is on
access after ingest, not on collection. The dashboard shows only aggregate
counts (total events, pending/active authorizations); there is no page
that lists plate history.

### Two-person authorization

"Two-person" means a second, distinct login. `models.approve_authorization()`
and the `/authorizations/<id>/approve` route both hard-block a user
approving their own request (`requested_by == approver_id`) — this is
enforced in the data layer, not just hidden in the UI, and is covered by
`tests/test_policy.py`. The check does not prove a second human was
involved: one person who holds both passwords, or an operator who can
create both accounts, satisfies it.

### Strong authentication

- PBKDF2-HMAC-SHA256 password hashing (200,000 iterations, random salt).
- RFC 6238 TOTP, required at login and again before approving a request.
- TOTP codes are single-use per security context, so one code cannot
  approve two requests inside the same 30-second step.
- Login spends the same PBKDF2 work whether or not the username exists, so
  response time does not turn the login form into a username oracle.
- Random 256-bit session tokens; only a SHA-256 hash of the token is
  stored server-side.
- HttpOnly, `SameSite=Lax` session cookies (add `JUSTIKEY_COOKIE_SECURE=1`
  when serving over HTTPS).
- CSRF tokens bound to the session, required on every state-changing POST.
- `Cache-Control: no-store` on every response, so disclosed records are
  never written to a browser or proxy cache.

### Narrowly scoped disclosure

"Narrow" means one plate and a time window, with software caps of **14
days** and **5 disclosures** per approval (see
[Limits enforced in software, not policy](#limits-enforced-in-software-not-policy)).
Those are the defaults, not a smaller operational practice.

Every search re-checks all conditions at request time
(`justikey/policy.py`): the authorization exists, belongs to the requester,
is approved, has not expired, the searched plate exactly matches the
authorized target plate, and only observations inside the authorized time
window are returned. Approval expires ~30 minutes after being granted
(`JUSTIKEY_APPROVAL_VALIDITY`), after which a fresh authorization is
required.

Scoping is only as trustworthy as the time comparison behind it. Because
the ingest API is deliberately camera-independent, it receives whatever
ISO-8601 flavor a vendor emits, and timestamps are range-compared as text
in SQLite. Every timestamp is therefore normalized at the trust boundary to
one fixed-width UTC form (`justikey/timeutil.py`), so lexicographic order
always equals chronological order. Without that, a `Z` suffix or a naive
timestamp sorts outside a window it genuinely falls inside, and an
investigator holding a valid warrant silently receives incomplete results.

### Tamper-evident audit ledger

Every sensitive action — logins (success/failure), authorization requests,
approvals, denials, self-approval attempts, denied searches, successful
disclosures, and sensor ingestion — is appended to `audit_log` with a
SHA-256 hash over its own fields *and* the previous entry's hash. Altering
or deleting any row breaks the chain from that point forward, which
`scripts/verify_audit.py` and the in-app `/audit/verify` page both detect.

Appends are wrapped in a `BEGIN IMMEDIATE` transaction. The server is
threaded, so reading the chain head and writing the next link has to be one
atomic step; otherwise two concurrent appends compute the same sequence
number, one loses the uniqueness race, and the entry is dropped while the
surviving chain still verifies clean — a silent hole in exactly the record
the ledger exists to keep. Verification also checks for sequence gaps, not
just hash continuity, since removing a whole entry leaves the remaining
links internally consistent.

### External anchoring: detecting tail truncation after a checkpoint

A hash chain proves no entry was *modified*, but not that none was *removed
from the end*. Deleting the newest entries leaves a shorter chain that
still verifies perfectly — so the record an attacker most wants to erase,
the one covering what they just did, is exactly the one the chain alone
cannot protect.

Anchoring makes truncation *after a published checkpoint* detectable, by
periodically publishing a signed checkpoint of the chain head
(`justikey/anchor.py`). Verification then compares the ledger against the
highest checkpoint: a ledger shorter than something already witnessed
proves entries were deleted. It does not close the gap: entries written
since the last checkpoint can still be removed without contradiction.

Each checkpoint carries two values. `hash` is a plain SHA-256 over its
fields, so anyone can check that checkpoints link together and match the
ledger without holding any secret. `mac` is an HMAC-SHA256 proving the
checkpoint was issued by this system and not forged by whoever rewrote the
ledger. Checkpoints chain to each other too, so one cannot be quietly
removed from the middle.

Checkpoints go to two places, and **they are not equally strong**:

| destination | protects against | defeated by |
|---|---|---|
| local anchor log (`*.anchors.jsonl`) | deleting ledger rows | an attacker who also rewrites the log and holds the signing key |
| independent witness (`scripts/witness_server.py`) | deleting ledger rows *and* rewriting the local log | nothing the JustiKey host alone can do |

The witness is the control that actually works against a host-level
adversary, because its records are out of reach. Run one and point JustiKey
at it:

```bash
python3 scripts/witness_server.py --port 8090 --store witness.jsonl
JUSTIKEY_WITNESS_URL=http://127.0.0.1:8090 python3 scripts/run_server.py
```

The witness only appends. It accepts an identical re-submission but returns
409 on a *different* checkpoint at a sequence it already holds, so history
cannot be quietly replaced.

Anchors are written automatically every `JUSTIKEY_ANCHOR_INTERVAL` entries
(default 25), on demand from the audit page, or from cron:

```bash
python3 scripts/anchor_audit.py --db justikey.db --witness http://127.0.0.1:8090
```

Verification reports all three layers:

```bash
python3 scripts/verify_audit.py justikey.db --witness http://127.0.0.1:8090
```

Deleting the last 8 entries produces exactly the split the design predicts —
the chain sees nothing wrong, the anchors prove what is missing:

```
  chain   : OK, 22 entries, no tampering detected
  anchors : FAILED: ledger ends at seq=22 but seq=30 was already anchored:
            8 entries have been removed
  witness : FAILED: ledger ends at seq=22 but seq=30 was already anchored:
            8 entries have been removed
```

**Anchor-key custody matters, but the usual example is not off-host.** By
default the signing key is generated beside the database, which an attacker
who can rewrite the ledger can usually also read — that fallback raises the
bar but does not hold against host compromise. Supplying the key out of band
keeps it off the database's disk and lets auditors hold their own copy, but
the command below still places the key in the process environment (and
typically the launching shell's history). It does not keep the key off the
host:

```bash
JUSTIKEY_ANCHOR_KEY=$(openssl rand -hex 32) python3 scripts/run_server.py
```

With the key held independently, an attacker who deletes the tail *and*
forges a replacement anchor log is caught on both counts: the forged log
fails signature verification, and the witness proves the deletion.

**Remaining limitation:** anchoring bounds how much can be erased
undetected, it does not reduce it to zero. Entries written since the last
checkpoint are still truncatable without contradiction, so the interval sets
the exposure window. Shorten it, and treat the audit page's "entries since
last checkpoint" figure as the live measure of that gap. Leaving the lab
would additionally require asymmetric signatures (so verifiers need only a
public key) and an anchor on WORM storage or a public transparency log.

## Running the tests

```bash
python3 -m unittest discover -s tests -v
```

## License

Apache License 2.0 — see [LICENSE](LICENSE) and [NOTICE](NOTICE).

Two things the licence does not do, stated here because this project is about
not overclaiming: it grants no warranty, and it is not an assurance that
running JustiKey satisfies any jurisdiction's requirements for ALPR
collection, retention, or disclosure. Those are questions for your own
counsel.
