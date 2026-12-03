# Security policy

Justi-key is a **laboratory prototype**, not a deployable product and not a
compliance or certification program. We welcome good-faith security review
of this repository and of the local demo it ships.

## Reporting a vulnerability

Please report vulnerabilities **privately**. Do not open a public GitHub
issue, discussion, or pull request that includes exploit details.

**1. GitHub private vulnerability reporting (preferred once enabled).**
Use the private advisory form at
[https://github.com/Eirenarch-tech/Justi-key/security/advisories/new](https://github.com/Eirenarch-tech/Justi-key/security/advisories/new)
if that page is available. Enabling private vulnerability reporting is a
repository-administrator setting. If the form is not yet enabled, use the
email contact below.

**2. Email.** Until a dedicated security inbox exists, write to
[chrisincorvia@eirenarchgroup.com](mailto:chrisincorvia@eirenarchgroup.com).
Please treat this address as provisional until the project owner confirms it
as the security contact.

In the report, include enough to reproduce the issue: the affected
component (web UI, ingest API, edge agent, sealing or disclosure, audit
ledger, authentication), the version or commit you tested, steps, and the
impact. Do not attach real license-plate data or footage from cameras you
do not own.

## Response expectations

This is a lab prototype maintained by a small team, not a production
security program. We will try to acknowledge a report within **five
business days** (America/Chicago). There is no formal SLA, no bug bounty,
and no promised fix date. If we confirm a vulnerability we will work with
you on a reasonable public-disclosure date.

## Safe harbor

We will not pursue or support civil or criminal action against researchers
who:

- test only the local laboratory demo from this repository, on systems they
  own or are explicitly authorized to test;
- act in good faith, avoid unnecessary privacy harm, and do not destroy
  other people's data;
- report findings privately as described above; and
- give us a reasonable chance to respond before public disclosure.

This safe harbor does **not** cover, and nothing in this repository
authorizes:

- testing, accessing, tampering with, or attacking any deployed ALPR
  camera, network, or system — including Flock Safety or any other
  third-party vendor;
- testing third-party services, accounts, or infrastructure (including
  GitHub);
- social engineering of people or organizations; or
- any activity that is illegal in your jurisdiction.

See [docs/TESTING_SCOPE.md](docs/TESTING_SCOPE.md) for what is in and out
of scope, and [docs/camera-threat-model.md](docs/camera-threat-model.md) plus
[docs/threat-model.md](docs/threat-model.md) for residuals we already know
about.
