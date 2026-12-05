# Camera-to-Justi-key threat model

A short, researcher-facing account of the path from a camera to Justi-key,
distilled from the current camera-milestone plan. It is honest about what
is true on public `main` today. This is **not** a claim that Justi-key is
deployable, intercept-proof, or compliant with any standard.

The longer, test-backed model of the application, disclosure path, and
audit ledger is in [threat-model.md](threat-model.md). Read that for
findings the suite already measures (blind-index enumeration, disclosure
key concentration, approval forgery, presence, audit truncation, and
others). This page is about the camera link, which that document already
flags as unfinished.

## The claim we want to be able to make

Identifiable plate data should be encrypted before it travels any network
Justi-key does not physically control, and raw frames should never travel
that network at all.

**That claim is not true today.** Sealing happens in the application after
a plaintext plate arrives at `/ingest`. Encrypting at the edge is planned
(the plan is in [edge-transport.md](edge-transport.md)) and is not on `main`. What is on `main` is a hardened path *to* that point:
signed requests, HTTPS off the box, and an encrypted send buffer.

## Residuals on the path today

1. **Plaintext plates at ingest.** The server receives each plate in the
   clear (over TLS if you configure it) and seals it on arrival. A
   compromised application, a debug log, or a TLS-terminating proxy yields
   plates. The architecture model in [threat-model.md](threat-model.md) distinguishes "the application
   cannot decrypt stored observations" (true, when a separate disclosure
   service holds the key) from "the application never has access to the
   plate" (not true today).

2. **The edge box.** The send buffer is now encrypted at rest, with a key
   kept outside the buffer file (environment variable or a key file, never
   in the buffer). That protects a copied buffer file or a decommissioned
   disk. It does **not** protect a box someone has running: they can read
   the key, the device signing secret, and the recognizer's frames in
   memory. If the key file sits beside the buffer (the development
   fallback), a stolen disk gets both. `--delete-after` is recommended and
   optional.

3. **Plaintext video in flight, if you aim a generic IP camera at the
   agent.** Many RTSP or ONVIF deployments are unencrypted or weakly
   authenticated. Anyone on that segment can record faces, plates, and
   surroundings. This prototype does not fix camera-network video
   transport, and it has not been tested against real cameras. The agent
   ships with a stub recognizer.

4. **Plaintext plate events in flight, if an onboard-ALPR camera posts
   straight to Justi-key.** Vendor event pushes often carry plate text,
   crops, and context frames. If that POST goes to Justi-key — or to a
   VMS — the plate is readable on the wire and at the receiver before any
   Justi-key seal exists.

5. **Credentials, replay, and the wire.** The edge agent now signs every
   request (timestamp, nonce, body digest), and ingest refuses unsigned
   requests by default, refuses replays and stale timestamps, and will not
   let a signing source be downgraded to bearer. The agent refuses plain
   HTTP to any non-loopback address, refuses to follow any redirect, and
   supports a private CA, a pinned server public key, and optional mutual
   TLS. What remains: the signing
   secret lives on the box and is as safe as that box; a signature proves
   the sender holds the secret, not that it is a particular physical
   device (a TPM-held device key is future work); and a lab override
   (`JUSTIKEY_LAB_ALLOW_UNSIGNED_INGEST=1`) turns the default off. A
   response lost after the server accepted a batch makes the agent resend
   it under a fresh nonce, so duplicates are possible; observations do not
   yet carry an idempotency key.

6. **A second, unmanaged viewer.** If the same camera also streams to a
   VMS, a cloud ALPR service, or a vendor portal, encrypting the
   Justi-key path would not close the liability. An isolated
   camera-to-edge link only helps if it is the only path that leaves the
   camera.

7. **Stolen-device enumeration, once sealing moves to the edge.** If an
   edge box can compute blind indexes, or can seal in a way that lets it
   probe the archive, a stolen unit becomes the enumeration attack
   described in [threat-model.md](threat-model.md) finding 1. Device keys will need to be revocable,
   unique, and unable to search or decrypt history. This is an open design
   decision, not a solved control.

## What even edge sealing will not solve

A compromised edge box at the moment of capture still sees the frame and
the plate. Moving the recognizer into the camera has the same residual.
Only in-sensor or optical encryption would attack that, and that path is
research-stage hardware, not part of this lab demo.

## How to test this honestly

See [TESTING_SCOPE.md](TESTING_SCOPE.md) and [SECURITY.md](../SECURITY.md).
Test the local demo. Do not test deployed cameras or third-party systems.
