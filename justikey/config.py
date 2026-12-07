"""Central configuration for the JustiKey prototype.

All settings are read from environment variables so the demo can be
reconfigured without editing code, with safe local-development defaults.
"""
import os

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.environ.get("JUSTIKEY_DB", os.path.join(BASE_DIR, "justikey.db"))

# Session and authorization lifetimes.
SESSION_LIFETIME_SECONDS = int(os.environ.get("JUSTIKEY_SESSION_LIFETIME", 8 * 3600))
PENDING_LOGIN_LIFETIME_SECONDS = int(os.environ.get("JUSTIKEY_PENDING_LIFETIME", 5 * 60))
APPROVAL_VALIDITY_SECONDS = int(os.environ.get("JUSTIKEY_APPROVAL_VALIDITY", 30 * 60))

# Password hashing.
PBKDF2_ITERATIONS = int(os.environ.get("JUSTIKEY_PBKDF2_ITERATIONS", 200_000))

# How long a writer waits for SQLite's write lock before giving up. The
# server is threaded, so concurrent ingest requests do contend.
SQLITE_BUSY_TIMEOUT_SECONDS = float(os.environ.get("JUSTIKEY_SQLITE_TIMEOUT", 10.0))

# Largest request body accepted, for form posts and sensor observations alike.
# 256 KiB leaves room for a short batch of tight plate-region crops (each
# crop is capped at 16 KiB in justikey.crop). A full video frame still will
# not fit, and must not.
MAX_BODY_BYTES = int(os.environ.get("JUSTIKEY_MAX_BODY_BYTES", 256 * 1024))

# Most observations one ingest request may carry. Edge devices reconnecting
# after an outage flush buffered reads in batches.
MAX_BATCH_OBSERVATIONS = int(os.environ.get("JUSTIKEY_MAX_BATCH", 500))

# Only set JUSTIKEY_COOKIE_SECURE=1 when serving over HTTPS (production).
COOKIE_SECURE = os.environ.get("JUSTIKEY_COOKIE_SECURE", "0") == "1"

# --- Encryption at rest ----------------------------------------------------
# Protected observation fields (plate, location) and TOTP secrets are stored
# as AES-256-GCM ciphertext. Supply the key out of band so possession of the
# database alone does not recover plate history; the generated key file is a
# development fallback only.
DATA_KEY_HEX = os.environ.get("JUSTIKEY_DATA_KEY") or None
# New databases are encrypted unless this is explicitly disabled.
ENCRYPT_AT_REST = os.environ.get("JUSTIKEY_ENCRYPT_AT_REST", "1") == "1"

# Refuse to disclose against an approval that carries no valid approver
# signature. Secure by default: an unsigned approval is indistinguishable in
# the database from a forged one. Turning this off is only for upgrading a
# deployment whose existing approvals predate signing -- those approvals must
# be re-approved before they can be used again.
REQUIRE_SIGNED_APPROVALS = os.environ.get("JUSTIKEY_REQUIRE_SIGNED_APPROVALS", "1") == "1"

# --- Per-record sealing (capability model, stage 2) ------------------------
# When enabled, observations are sealed under per-record keys wrapped to a
# disclosure public key: the application can write them but not read them.
# Opening goes through the disclosure service, which requires an approver
# signature. Existing v1 databases keep working until migrated.
SEAL_RECORDS = os.environ.get("JUSTIKEY_SEAL_RECORDS", "1") == "1"
# The private half. In local mode this process loads it, so the split is
# structural rather than enforced; stage 3 moves it out of process.
DISCLOSURE_PRIVATE_KEY = os.environ.get("JUSTIKEY_DISCLOSURE_KEY") or None

# Stage 3: point the application at a separate disclosure service. When set,
# the application must hold neither the disclosure private key nor the
# blind-index key -- that is the whole point of moving the service out.
DISCLOSURE_URL = os.environ.get("JUSTIKEY_DISCLOSURE_URL") or None
DISCLOSURE_PUBLIC_KEY = os.environ.get("JUSTIKEY_DISCLOSURE_PUBLIC_KEY") or None
DISCLOSURE_CLIENT_ID = os.environ.get("JUSTIKEY_DISCLOSURE_CLIENT_ID", "justikey-app")
DISCLOSURE_CLIENT_SECRET = os.environ.get("JUSTIKEY_DISCLOSURE_CLIENT_SECRET") or None
DISCLOSURE_TIMEOUT_SECONDS = float(os.environ.get("JUSTIKEY_DISCLOSURE_TIMEOUT", 10.0))
# justikey/transport.py's HttpTransport, and RemoteDisclosureService below,
# are documented as development/process-test transports -- production talks
# to the custodian over vsock instead, which has no network to downgrade to.
# Plain http:// to a non-loopback disclosure/custodian URL is refused unless
# this is set, same as the edge agent's --lab-allow-insecure-http.
DISCLOSURE_ALLOW_INSECURE_HTTP = os.environ.get("JUSTIKEY_DISCLOSURE_ALLOW_INSECURE_HTTP", "0") == "1"

# The blind-index key. Plates are low-entropy, so whoever holds this can
# enumerate them offline against the stored indexes without decrypting
# anything. In remote mode it belongs to the disclosure service alone.
INDEX_KEY_HEX = os.environ.get("JUSTIKEY_INDEX_KEY") or None

# Key-agreement suite for sealing. Named rather than assumed, because the
# suite decides which HSM or KMS can hold the key at all: AWS KMS, Google
# Cloud KMS, Azure Managed HSM and YubiHSM 2 all refuse X25519 for key
# agreement, so a non-exportable key is only purchasable at P-256.
# See docs/stage-5-key-isolation.md.
DISCLOSURE_KEM = os.environ.get("JUSTIKEY_DISCLOSURE_KEM") or None

# --- Custodian (stage 5) ----------------------------------------------------
# When set, the disclosure service does not open records itself: it forwards
# each one to a custodian in its own process and principal, which re-verifies
# the whole disclosure context before agreeing to anything. The custodian then
# owns the approval count and presence nonces, so they are spent once, by the
# component furthest from the attacker -- see docs/stage-5-key-isolation.md.
CUSTODIAN_URL = os.environ.get("JUSTIKEY_CUSTODIAN_URL") or None
CUSTODIAN_CLIENT_ID = os.environ.get("JUSTIKEY_CUSTODIAN_CLIENT_ID", "disclosure-service")
CUSTODIAN_CLIENT_SECRET = os.environ.get("JUSTIKEY_CUSTODIAN_CLIENT_SECRET") or None

# The ingest capability: minting a scope token for an ARBITRARY plate. That is
# the blind-index key's whole capability, so a host holding this secret AND the
# sealed archive can map every row without opening one -- measured at 25 of 25
# records in 0.44s. Set it on the ingest host, which holds no archive, and
# never on the disclosure host.
CUSTODIAN_INGEST_SECRET = os.environ.get("JUSTIKEY_CUSTODIAN_INGEST_SECRET") or None

# --- Scope and retention limits --------------------------------------------
# Widest time window an authorization may request. The approver is expected
# to judge proportionality, but "not unnecessarily broad" should be enforced
# by software rather than left entirely to policy.
#
# 14 days (was 90). Retention is 30 days, so a window wider than that cannot
# contain more data anyway; two weeks covers a typical incident follow-up
# without letting one approval sweep a whole month of one vehicle's movements.
# A wider look is possible by raising this deliberately, which is a
# configuration change a reviewer can see, not a default.
MAX_WINDOW_DAYS = int(os.environ.get("JUSTIKEY_MAX_WINDOW_DAYS", 14))

# Times one approved authorization may be used before it must be re-approved.
# 0 disables the cap.
#
# 5 (was 25). An approval is for one purpose: one disclosure answers it, and a
# few more cover a retry or a corrected window. Opening a plate crop on the
# confirmation step does not spend a use. A request that needs more has to go
# back to the approver, which is the point of the cap.
MAX_DISCLOSURES_PER_AUTHORIZATION = int(os.environ.get("JUSTIKEY_MAX_DISCLOSURES", 5))

# Observations older than this are purged by scripts/enforce_retention.py and
# by the server's periodic purge job. Indefinite retention of location history
# is itself the harm this system exists to limit. 0 disables purging.
#
# 30 days (was 365). Long enough to follow up a reported incident, short
# enough that the archive is not a year-long location history. Configurable.
RETENTION_DAYS = int(os.environ.get("JUSTIKEY_RETENTION_DAYS", 30))

# How often the running server checks for expired observations, in seconds.
# 0 turns the in-app job off (use cron or a systemd timer instead; see
# docs/retention.md). The job deletes only what retention already says is
# expired, and records a purge in the audit ledger only when it deleted
# something, so an idle hourly check does not fill the ledger.
RETENTION_INTERVAL_SECONDS = int(os.environ.get("JUSTIKEY_RETENTION_INTERVAL", 3600))

# --- Sensor ingest transport -------------------------------------------------
# Unsigned (bearer) ingest is refused by default. A bearer key sits in every
# request, so one captured request is a reusable credential and can be replayed
# or edited in flight. Sensors sign each request instead (HMAC over time,
# nonce, and body; see scripts/_signing.py). This switch exists only so an old
# lab sensor can keep working while it is migrated; set it to 1 knowingly.
LAB_ALLOW_UNSIGNED_INGEST = os.environ.get("JUSTIKEY_LAB_ALLOW_UNSIGNED_INGEST", "0") == "1"

# How far a signed ingest request's timestamp may be from server time. This
# bounds both the replay window and how long spent nonces must be remembered.
INGEST_SIGNATURE_WINDOW_SECONDS = int(os.environ.get("JUSTIKEY_SIGNATURE_WINDOW", 300))

# --- Requester proof-of-presence (stage 4) ---------------------------------
# An approval alone is a bearer capability: whoever holds the row can spend it
# in the requester's name. Requiring the requester to sign each disclosure as
# they ask for it means a compromised application cannot use a stored
# approval on its own. See justikey/presence.py.
#
# "required" refuses any disclosure without a proof. "enrolled" (the default)
# requires one from every requester who has a signing key, so a deployment can
# enrol people without locking out the ones it has not reached yet. "off"
# disables the check.
PRESENCE_MODE = os.environ.get("JUSTIKEY_PRESENCE_MODE", "enrolled")

# How long a freshly signed proof stays usable. Short by design: a captured
# proof should be worth one disclosure in the next minute, not the whole
# remaining life of the authorization.
PRESENCE_TTL_SECONDS = int(os.environ.get("JUSTIKEY_PRESENCE_TTL", 120))

# The longest lifetime the verifier will accept in a proof, whatever the
# proof claims for itself.
PRESENCE_MAX_TTL_SECONDS = int(os.environ.get("JUSTIKEY_PRESENCE_MAX_TTL", 300))

# --- Hardware custody (stage 4) --------------------------------------------
# WebAuthn assertions are bound to a relying party and an origin. Without
# these, a hardware credential cannot be checked, because an assertion for
# some other site would otherwise be indistinguishable from one for this one.
WEBAUTHN_RP_ID = os.environ.get("JUSTIKEY_WEBAUTHN_RP_ID") or None
WEBAUTHN_ORIGIN = os.environ.get("JUSTIKEY_WEBAUTHN_ORIGIN") or None
# User presence (UP) is NOT configurable: an assertion without it is refused
# outright, because "the authenticator produced a signature" with nobody
# touching it is not evidence of anything a human did.
#
# User verification (UV) is the stronger claim -- the enrolled operator
# authenticated *to the authenticator* with a PIN or biometric, rather than
# someone merely touching a token they found. Which roles must clear that bar
# is a deployment decision, so it is per role: a comma-separated list, or
# "all" / "none".
WEBAUTHN_REQUIRE_UV_ROLES = tuple(
    part.strip().lower()
    for part in os.environ.get("JUSTIKEY_WEBAUTHN_REQUIRE_UV", "all").split(",")
    if part.strip())


def require_user_verification(role):
    """Whether this role's hardware assertions must carry the UV flag."""
    if "none" in WEBAUTHN_REQUIRE_UV_ROLES:
        return False
    if "all" in WEBAUTHN_REQUIRE_UV_ROLES:
        return True
    return (role or "").lower() in WEBAUTHN_REQUIRE_UV_ROLES

# --- Brute-force resistance ------------------------------------------------
MAX_FAILED_LOGINS = int(os.environ.get("JUSTIKEY_MAX_FAILED_LOGINS", 5))
LOCKOUT_SECONDS = int(os.environ.get("JUSTIKEY_LOCKOUT_SECONDS", 900))

# Genesis hash for the audit hash chain (seq 0, no prior entry).
GENESIS_HASH = "0" * 64

# --- Audit anchoring -------------------------------------------------------
# A hash chain cannot detect truncation of its own tail: deleting the most
# recent entries leaves a shorter but perfectly valid chain. Anchoring
# publishes signed checkpoints of the chain head to storage the database
# cannot reach, so a missing tail becomes provable.
#
# Leave these unset to derive the anchor log and key from the database path
# (justikey.db -> justikey.anchors.jsonl, justikey.anchor-key). Setting them
# explicitly is how a real deployment puts the anchor log on separate
# storage and the key in a secrets manager.
ANCHOR_PATH = os.environ.get("JUSTIKEY_ANCHOR_PATH") or None
ANCHOR_KEY_FILE = os.environ.get("JUSTIKEY_ANCHOR_KEY_FILE") or None
# Hex-encoded key supplied directly, so the signing key never has to touch
# this host's disk. Takes precedence over the key file.
ANCHOR_KEY_HEX = os.environ.get("JUSTIKEY_ANCHOR_KEY") or None

# Write a checkpoint every N audit entries. 0 disables automatic anchoring
# (anchors can still be created on demand from the CLI or the audit page).
ANCHOR_INTERVAL_ENTRIES = int(os.environ.get("JUSTIKEY_ANCHOR_INTERVAL", 25))

# Optional independent witness. Anchors are also POSTed here, to a service
# outside this application's trust domain -- the control that actually makes
# tail truncation detectable. See scripts/witness_server.py.
WITNESS_URL = os.environ.get("JUSTIKEY_WITNESS_URL") or None
WITNESS_TIMEOUT_SECONDS = float(os.environ.get("JUSTIKEY_WITNESS_TIMEOUT", 5.0))
# A remote witness is the control that makes tail truncation detectable, so
# the checkpoint that proves it must not itself be interceptable or
# alterable in transit: plain http:// is refused for anything but a loopback
# witness. Off by default, like every other --lab-* escape hatch in this
# codebase; a deployment that genuinely needs it says so explicitly.
WITNESS_ALLOW_INSECURE_HTTP = os.environ.get("JUSTIKEY_LAB_ALLOW_INSECURE_WITNESS", "0") == "1"

INGEST_API_KEY_HEADER = "X-API-Key"

SESSION_COOKIE_NAME = "jk_session"
PENDING_COOKIE_NAME = "jk_pending"

# --- Misread protection ----------------------------------------------------
# Recognizer confidence is not a calibrated probability and depends on the
# engine. Defaults live in justikey.confidence: 0.98 threshold (floor 0.96)
# and 3 agreeing reads (floor 2). JUSTIKEY_LAB_ALLOW_LOW_CONFIDENCE=1 is
# required to go below a floor. See justikey/confidence.py.

