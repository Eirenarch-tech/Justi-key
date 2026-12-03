"""Misread protection: only extremely high-certainty plate reads are kept.

Recognizer confidence scores are not calibrated probabilities, and they
depend on the engine that produced them. A high threshold plus multi-read
agreement reduces the chance that a look-alike misread is stored, sealed,
indexed, or acted on. It cannot eliminate misreads.

Defaults are the strictest standard this prototype will apply. Values
below the floor are refused unless JUSTIKEY_LAB_ALLOW_LOW_CONFIDENCE=1 is
set explicitly. A lab override is for exercising the filter and for
legacy fixtures; it is not a production setting.

Every disclosed match is unverified until a person records a visual
confirmation. That confirmation is an attestation that someone looked, not
a finding of guilt or identity. Justi-key does not decide guilt.
"""
import csv
import json
import os
from collections import Counter

# Highest standard this prototype will claim, short of requiring 1.0 (which
# many recognizers never emit). 0.98 means we only keep reads the engine
# itself rates as nearly certain.
DEFAULT_MIN_CONFIDENCE = 0.98
# Not lowerable without an explicit lab override. 0.90 and below is the
# band where character substitutions (O/0, B/8, 1/I) commonly slip through
# commercial ALPR. The floor sits above that band, at "extremely high."
MIN_CONFIDENCE_FLOOR = 0.95
# Same plate string on this many consecutive high-certainty reads before
# the edge emits an observation. A single high-confidence misread is the
# harm we are trying not to store.
DEFAULT_AGREEMENT_READS = 3
# Two is the minimum that is still agreement. Setting 1 disables it and
# requires the lab override.
AGREEMENT_READS_FLOOR = 2

LAB_OVERRIDE_ENV = "JUSTIKEY_LAB_ALLOW_LOW_CONFIDENCE"

REASON_BELOW_THRESHOLD = "below_threshold"
REASON_MISSING = "missing_confidence"
REASON_UNPARSEABLE = "unparseable_confidence"
REASON_INSUFFICIENT_AGREEMENT = "insufficient_agreement"

SCALE_UNIT = "unit"
SCALE_PERCENT = "percent"
SCALES = (SCALE_UNIT, SCALE_PERCENT)

# Common spellings if a source has not named its confidence field.
_DEFAULT_FIELDS = (
    "confidence", "score", "match_score", "confidence_score",
    "plateConfidence", "plate_confidence", "Confidence", "Score",
)


class PolicyConfigError(ValueError):
    """A requested threshold or agreement value is not allowed."""


class LowCertaintyError(ValueError):
    """An observation must not be stored, sealed, or indexed."""


def lab_override_enabled():
    return os.environ.get(LAB_OVERRIDE_ENV, "0") == "1"


def _env_float(name):
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return None
    try:
        return float(raw)
    except ValueError:
        raise PolicyConfigError(f"{name} must be a number, got {raw!r}")


def _env_int(name):
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return None
    try:
        return int(raw)
    except ValueError:
        raise PolicyConfigError(f"{name} must be an integer, got {raw!r}")


def resolve_threshold(requested=None, *, lab_override=None):
    """Return the effective minimum confidence in 0-1.

    `requested` is a per-source or caller value; when omitted, the process
    default (env JUSTIKEY_MIN_CONFIDENCE, else 0.98) is used. Values below
    the floor raise unless the lab override is on.
    """
    if lab_override is None:
        lab_override = lab_override_enabled()
    if requested is None:
        requested = _env_float("JUSTIKEY_MIN_CONFIDENCE")
    if requested is None:
        return DEFAULT_MIN_CONFIDENCE
    try:
        value = float(requested)
    except (TypeError, ValueError):
        raise PolicyConfigError(f"min confidence {requested!r} is not numeric")
    if value > 1.0 or value < 0.0:
        raise PolicyConfigError(f"min confidence {requested!r} is out of range")
    if value < MIN_CONFIDENCE_FLOOR and not lab_override:
        raise PolicyConfigError(
            f"min confidence {value} is below the floor {MIN_CONFIDENCE_FLOOR} "
            f"(set {LAB_OVERRIDE_ENV}=1 to override in the lab)")
    return value


def resolve_agreement(requested=None, *, lab_override=None):
    """Return the effective number of agreeing reads required."""
    if lab_override is None:
        lab_override = lab_override_enabled()
    if requested is None:
        requested = _env_int("JUSTIKEY_MIN_AGREEMENT_READS")
    if requested is None:
        return DEFAULT_AGREEMENT_READS
    try:
        value = int(requested)
    except (TypeError, ValueError):
        raise PolicyConfigError(f"min agreement reads {requested!r} is not an integer")
    if value < 1:
        raise PolicyConfigError("min agreement reads must be at least 1")
    if value < AGREEMENT_READS_FLOOR and not lab_override:
        raise PolicyConfigError(
            f"min agreement reads {value} is below the floor {AGREEMENT_READS_FLOOR} "
            f"(set {LAB_OVERRIDE_ENV}=1 to override in the lab)")
    return value


def _get(source, key, default=None):
    if source is None:
        return default
    if hasattr(source, "get"):
        value = source.get(key, default)
    else:
        keys = list(source.keys()) if hasattr(source, "keys") else []
        value = source[key] if key in keys else default
    return default if value is None or value == "" else value


def policy_for_source(source=None):
    """Build the effective policy for a registered source, or the global default."""
    field = _get(source, "confidence_field")
    scale = _get(source, "confidence_scale", SCALE_UNIT)
    if scale not in SCALES:
        raise PolicyConfigError(f"unknown confidence scale {scale!r}; use 'unit' or 'percent'")
    return {
        "field": field or None,
        "scale": scale,
        "min_confidence": resolve_threshold(_get(source, "min_confidence")),
        "min_agreement_reads": resolve_agreement(_get(source, "min_agreement_reads")),
    }


def parse_score(value, scale=SCALE_UNIT):
    """Parse a vendor score into a 0-1 float.

    Returns (score, None) on success, or (None, reason) when the value is
    missing or unparseable. A missing or junk score is low certainty, not a
    default of 0.9.
    """
    if value is None or value == "":
        return None, REASON_MISSING
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None, REASON_UNPARSEABLE
    if scale == SCALE_PERCENT:
        if number < 0.0 or number > 100.0:
            return None, REASON_UNPARSEABLE
        return number / 100.0, None
    if scale == SCALE_UNIT:
        # A number such as 97 under a 0-1 scale is a configuration error,
        # not a high-certainty read. Refuse rather than guess.
        if number < 0.0 or number > 1.0:
            return None, REASON_UNPARSEABLE
        return number, None
    return None, REASON_UNPARSEABLE


def _dig(payload, field):
    if not field or not isinstance(payload, dict):
        return None, False
    if field in payload:
        return payload[field], True
    # Dotted path, e.g. "data.score", for nested vendor payloads.
    if "." in field:
        current = payload
        for part in field.split("."):
            if isinstance(current, dict) and part in current:
                current = current[part]
            else:
                return None, False
        return current, True
    return None, False


def extract_score(payload, field=None, scale=SCALE_UNIT):
    """Pull a confidence score from a raw vendor payload."""
    if field:
        value, found = _dig(payload, field)
        if not found:
            return None, REASON_MISSING
        return parse_score(value, scale)
    if not isinstance(payload, dict):
        return None, REASON_MISSING
    for name in _DEFAULT_FIELDS:
        if name in payload and payload[name] not in (None, ""):
            return parse_score(payload[name], scale)
    # nested_results_v1-style: look at the best candidate if present.
    results = payload.get("results") or payload.get("candidates")
    if isinstance(results, list) and results:
        best = None
        best_score = None
        for item in results:
            if not isinstance(item, dict):
                continue
            for name in ("confidence", "score", "match_score"):
                if name in item and item[name] not in (None, ""):
                    score, reason = parse_score(item[name], scale)
                    if reason is None and (best_score is None or score > best_score):
                        best, best_score = score, score
                    elif reason and best is None:
                        best = (None, reason)
        if isinstance(best, tuple):
            return best
        if best_score is not None:
            return best_score, None
    return None, REASON_MISSING


def _payload_agreement(payload):
    if not isinstance(payload, dict):
        return None
    for name in ("agreement_count", "confirmed_reads", "agreeing_reads"):
        if name in payload and payload[name] not in (None, ""):
            try:
                return int(payload[name])
            except (TypeError, ValueError):
                return None
    return None


def evaluate(payload, source=None, *, confidence=None, agreement_count=None):
    """Decide whether one observation may be stored.

    Returns a dict: accepted (bool), reason (str or None), score, agreement,
    threshold, required_agreement. Never includes a plate.
    """
    policy = policy_for_source(source)
    if confidence is not None:
        score, reason = parse_score(confidence, SCALE_UNIT)
    else:
        score, reason = extract_score(payload, policy["field"], policy["scale"])
    if reason is not None:
        return {
            "accepted": False, "reason": reason, "score": None,
            "agreement": agreement_count, "threshold": policy["min_confidence"],
            "required_agreement": policy["min_agreement_reads"],
        }
    if score < policy["min_confidence"]:
        return {
            "accepted": False, "reason": REASON_BELOW_THRESHOLD, "score": score,
            "agreement": agreement_count, "threshold": policy["min_confidence"],
            "required_agreement": policy["min_agreement_reads"],
        }
    if agreement_count is None:
        agreement_count = _payload_agreement(payload)
    if agreement_count is None:
        return {
            "accepted": False, "reason": REASON_INSUFFICIENT_AGREEMENT, "score": score,
            "agreement": None, "threshold": policy["min_confidence"],
            "required_agreement": policy["min_agreement_reads"],
        }
    try:
        agreement_count = int(agreement_count)
    except (TypeError, ValueError):
        return {
            "accepted": False, "reason": REASON_INSUFFICIENT_AGREEMENT, "score": score,
            "agreement": None, "threshold": policy["min_confidence"],
            "required_agreement": policy["min_agreement_reads"],
        }
    if agreement_count < policy["min_agreement_reads"]:
        return {
            "accepted": False, "reason": REASON_INSUFFICIENT_AGREEMENT, "score": score,
            "agreement": agreement_count, "threshold": policy["min_confidence"],
            "required_agreement": policy["min_agreement_reads"],
        }
    return {
        "accepted": True, "reason": None, "score": score,
        "agreement": agreement_count, "threshold": policy["min_confidence"],
        "required_agreement": policy["min_agreement_reads"],
    }


def check_for_storage(confidence, agreement_count=None, source=None):
    """Raise LowCertaintyError if this must not be written to the store."""
    verdict = evaluate(None, source, confidence=confidence,
                       agreement_count=agreement_count)
    if not verdict["accepted"]:
        raise LowCertaintyError(verdict["reason"])
    return verdict


class AgreementTracker:
    """Require the same plate string on N consecutive high-certainty frames.

    Emits once when the streak first reaches the required count, then stays
    quiet until the plate changes. A dropped (low-certainty or empty) frame
    breaks the streak.
    """

    def __init__(self, required=None):
        self.required = resolve_agreement(required)
        self._streak = {}

    def reset(self, camera_id):
        self._streak.pop(camera_id, None)

    def observe(self, camera_id, plate):
        """Record one high-certainty plate. Return agreement_count or None."""
        prev = self._streak.get(camera_id)
        if prev and prev[0] == plate:
            count = prev[1] + 1
        else:
            count = 1
        self._streak[camera_id] = (plate, count)
        if count == self.required:
            return count
        return None


# ---------------------------------------------------------------------------
# Batch audit of a third-party dataset (no plates in the report)
# ---------------------------------------------------------------------------

def load_dataset(path):
    """Load observations from a JSON or CSV file. Returns (rows, format)."""
    lower = path.lower()
    if lower.endswith(".csv"):
        with open(path, newline="") as fh:
            rows = [dict(r) for r in csv.DictReader(fh)]
        return rows, "csv"
    with open(path) as fh:
        data = json.load(fh)
    if isinstance(data, dict) and isinstance(data.get("observations"), list):
        return data["observations"], "json"
    if isinstance(data, list):
        return data, "json"
    raise ValueError("dataset must be a JSON list, an object with an "
                     "'observations' array, or a CSV with a header row")


def audit_dataset(rows, source=None, *, field=None, scale=None, threshold=None,
                  min_agreement=None):
    """Review a list of vendor payloads. Returns a summary with no plates."""
    settings = {}
    if source:
        settings.update({
            "confidence_field": source.get("confidence_field") if hasattr(source, "get") else None,
            "confidence_scale": source.get("confidence_scale") if hasattr(source, "get") else None,
            "min_confidence": source.get("min_confidence") if hasattr(source, "get") else None,
            "min_agreement_reads": source.get("min_agreement_reads") if hasattr(source, "get") else None,
        })
    if field:
        settings["confidence_field"] = field
    if scale:
        settings["confidence_scale"] = scale
    if threshold is not None:
        settings["min_confidence"] = threshold
    if min_agreement is not None:
        settings["min_agreement_reads"] = min_agreement
    policy = policy_for_source(settings)

    reasons = Counter()
    accepted_indexes = []
    discarded_indexes = []
    by_source = {}
    for index, item in enumerate(rows):
        if not isinstance(item, dict):
            reasons[REASON_UNPARSEABLE] += 1
            discarded_indexes.append(index)
            continue
        verdict = evaluate(item, settings)
        label = None
        if isinstance(item, dict):
            label = item.get("source_id") or item.get("source") or item.get("source_key")
        bucket = by_source.setdefault(label or "(unspecified)", Counter())
        if verdict["accepted"]:
            reasons["accepted"] += 1
            bucket["accepted"] += 1
            accepted_indexes.append(index)
        else:
            reasons[verdict["reason"]] += 1
            bucket[verdict["reason"]] += 1
            discarded_indexes.append(index)
    discarded = sum(reasons[r] for r in reasons if r != "accepted")
    return {
        "total": len(rows),
        "accepted": reasons["accepted"],
        "discarded": discarded,
        "by_reason": dict(reasons),
        "by_source": {key: dict(val) for key, val in by_source.items()},
        "threshold": policy["min_confidence"],
        "required_agreement": policy["min_agreement_reads"],
        "scale": policy["scale"],
        "field": policy["field"],
        "accepted_indexes": accepted_indexes,
        "discarded_indexes": discarded_indexes,
        "lab_override": lab_override_enabled(),
    }


def report_text(summary):
    """Human-readable audit report. Contains no plate text."""
    lines = [
        "Justi-key confidence audit (no plate content)",
        f"  total rows:              {summary['total']}",
        f"  accepted:                {summary['accepted']}",
        f"  discarded (low certainty): {summary['discarded']}",
        f"  threshold:               {summary['threshold']:.2f}",
        f"  required agreeing reads: {summary['required_agreement']}",
        f"  scale:                   {summary['scale']}",
        f"  field:                   {summary['field'] or '(auto)'}",
        "  by reason:",
    ]
    for reason, count in sorted(summary["by_reason"].items()):
        lines.append(f"    {reason}: {count}")
    if summary["by_source"]:
        lines.append("  by source (counts only):")
        for name, counts in sorted(summary["by_source"].items()):
            parts = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
            lines.append(f"    {name}: {parts}")
    if summary.get("lab_override"):
        lines.append(f"  note: {LAB_OVERRIDE_ENV}=1 is set; the floor is not being enforced.")
    lines.append("  Confidence scores depend on the recognizer. Discarding low-certainty")
    lines.append("  reads reduces misreads; it cannot eliminate them.")
    return "\n".join(lines) + "\n"
