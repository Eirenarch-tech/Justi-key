# Edge transport: what the edge agent does now, and what it does not

This is a lab prototype. Nothing here is a compliance claim, and none of it
has been tested against real cameras. The threat residuals are in
[camera-threat-model.md](camera-threat-model.md).

## Signed requests (on by default)

The edge agent signs every `POST /ingest` with the existing HMAC scheme
(`scripts/_signing.py`): a timestamp, a fresh random nonce, and a digest of
the body, keyed by the device's signing secret. The secret is never sent.
`/ingest` refuses a request that is unsigned, replayed (nonces are spent),
edited in flight (body digest), stale (timestamp window), or from a signing
source presented as a bearer key.

```bash
python3 scripts/manage_sources.py register --help   # new sources default to hmac
python3 scripts/edge_agent.py --url https://justikey.example \
    --key-id gate-north --api-key "$SIGNING_SECRET" --watch ./captures
```

`JUSTIKEY_LAB_ALLOW_UNSIGNED_INGEST=1` (server) and `--lab-allow-unsigned`
(agent) allow the old bearer-key request for a lab sensor. On that path the
sender's `agreement_count` is **ignored** (see below), so a bearer-only
sensor's single reads are discarded.

**`agreement_count` is sender-asserted.** The server sees one read at a time
and cannot count the frames behind it. It believes the number only from a
registered source with a verified signature. A compromised signing device can
claim any count.

## HTTPS off the box

The agent refuses plain `http://` to anything but loopback. `--lab-allow-
insecure-http` is the only way through, and it is for a lab network.

| Need | Agent flag | Server flag |
|---|---|---|
| Trust a private CA | `--ca-file ca.pem` | `run_server.py --tls-cert server.pem --tls-key server.key` |
| Pin the server's public key | `--pin-sha256 <hex>` (`edge_agent.py --print-pin server.pem` prints it) | |
| Mutual TLS (optional) | `--client-cert c.pem --client-key c.key` | `--client-ca ca.pem` |

A certificate or pin failure sends nothing and keeps the data buffered.

**Redirects are refused.** If the ingest server answers with a redirect
(301, 302, 303, 307 or 308), the agent raises an error, builds no second
request, and keeps the batch buffered. A followed redirect would skip the
HTTPS and pinning checks for the new host and re-send the signature headers
(or the bearer key in lab-unsigned mode) there. The ingest URL has to be the
final URL. The batch did reach the configured server, so a resend after the
URL is fixed may duplicate it.

**All outbound clients refuse redirects**, not just the edge agent: the
simulator, the disclosure-service and custodian clients (which send signed
headers), the witness submitter, and `scripts/verify_audit.py`. They share
`justikey/httpclient.py`; the verifier carries its own copy so it imports
nothing from the application it checks. The one exception is
`scripts/demo.py`, which plays a browser against the app's own UI and follows
a redirect only within the same scheme, host and port. A test greps the repo
and fails if any module opens a URL with urllib's default handlers.

**Pin-only TLS (`--pin-sha256` without `--ca-file`) does not check the
certificate's expiry**, and does not check its hostname or chain either:
the pinned public key is the only trust anchor. An expired certificate whose
key matches the pin is accepted. Add `--ca-file` if you want chain, hostname
and expiry checked as well as the pin.

A pin survives certificate renewal if the key is reused, and breaks if it is
not: plan the rotation.

## Encrypted send buffer

Buffered observations are AES-256-GCM encrypted line by line. The key is 64
hex characters, taken from `JUSTIKEY_EDGE_BUFFER_KEY` or `--buffer-key-file`,
and it is never written into the buffer. If you give neither, the agent
creates an owner-only key file beside the buffer, which protects a copied
buffer file but not a stolen disk. Production should supply the key from a
secrets manager, or later from a TPM. A wrong key reads nothing and
destroys nothing; a tampered line is skipped. A plaintext buffer from an
older agent is migrated on the next flush. Observations older than 72 hours
(`--buffer-max-age-hours`) are dropped rather than sent late.

What this does not do: protect a running box (the key and signing secret
are in its memory and environment), or protect the plate once it reaches
the server.

## Deferred: sealing plates at the edge (Tier A, part c)

Plates are still sent unsealed inside TLS and sealed by the server. The plan:

1. Give the agent the disclosure **public** key (never the private key) and
   have it seal `{plate, location}` with the existing `sealing` envelope
   code, bound to the sighting's record identity, before buffering.
2. Ingest stores the envelope without ever holding the plaintext. This
   means the server can no longer compute the blind index itself.
3. **Unindexed until disclosure.** Without a server-side blind index,
   search by plate is not available; a disclosure scans the authorized time
   window and the disclosure service opens candidates. That is slower and
   needs the window cap that is now 14 days. Do **not** let the device
   compute blind indexes: a stolen device would become the enumeration
   oracle described in [threat-model.md](threat-model.md) finding 1.
4. Add per-device keys that are revocable and cannot search or decrypt.
