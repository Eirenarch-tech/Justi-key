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
and is not on `main`.

## Residuals on the path today

1. **Plaintext plates in flight and at ingest.** The edge agent buffers
   observations as plaintext JSONL and flushes them to `POST /ingest`. A
   compromised application, a debug log, or a packet capture of the ingest
   path yields plates. The architecture threat model already distinguishes
   "the application cannot decrypt stored observations" (true, when a
   separate disclosure service holds the key) from "the application never
   has access to the plate" (not true today).

2. **Plaintext on the edge box.** The current send buffer is JSONL of
   plates. A stolen or imaged box yields every read since the last
   successful flush, and any frames not yet deleted. `--delete-after` is
   recommended and optional. The recognizer also sees raw frames in
   memory.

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

5. **Credential theft and replay.** The agent's default flush authenticates
   with a bearer `X-API-Key` over HTTP. That is a secret on the wire. HMAC
   signed ingest already exists and is tested (timestamp, nonce, body
   digest; replays and stale timestamps are refused; signing sources
   cannot be downgraded to bearer), but the edge agent imports
   `signed_headers` and never calls it, so it still cannot talk to a
   source configured for HMAC. Signed ingest is still not device
   identity. mTLS or a TPM-held key is future work.

6. **A second, unmanaged viewer.** If the same camera also streams to a
   VMS, a cloud ALPR service, or a vendor portal, encrypting the
   Justi-key path would not close the liability. An isolated
   camera-to-edge link only helps if it is the only path that leaves the
   camera.

7. **Stolen-device enumeration, once sealing moves to the edge.** If an
   edge box can compute blind indexes, or can seal in a way that lets it
   probe the archive, a stolen unit becomes the enumeration attack already
   described in [threat-model.md](threat-model.md). Device keys will need
   to be revocable, unique, and unable to search or decrypt history. This
   is an open design decision, not a solved control.

## What even edge sealing will not solve

A compromised edge box at the moment of capture still sees the frame and
the plate. Moving the recognizer into the camera has the same residual.
Only in-sensor or optical encryption would attack that, and that path is
research-stage hardware, not part of this lab demo.

## How to test this honestly

See [TESTING_SCOPE.md](TESTING_SCOPE.md) and [SECURITY.md](../SECURITY.md).
Test the local demo. Do not test deployed cameras or third-party systems.
