"""Misread protection: high-certainty threshold, agreement, and visual confirmation."""
import json
import os
import shutil
import tempfile
import unittest

from justikey import confidence as certainty, db, models, timeutil
from justikey.confidence import (
    AGREEMENT_READS_FLOOR,
    DEFAULT_AGREEMENT_READS,
    DEFAULT_MIN_CONFIDENCE,
    MIN_CONFIDENCE_FLOOR,
    LowCertaintyError,
    PolicyConfigError,
)

from tests.helpers import approve_signed

def _accept(*args, **kwargs):
    """Ingest as a verified signing source: its agreement_count is believed."""
    return models.accept_observations(*args, agreement_trusted=True, **kwargs)


def _confirmed(conn, event_id):
    """True if a reviewer confirmed this read (the durable review_status)."""
    row = conn.execute(
        "SELECT review_status FROM lpr_events WHERE id=?", (event_id,)).fetchone()
    return row is not None and row["review_status"] == models.DECISION_CONFIRMED



class ThresholdPolicyTest(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in (
            "JUSTIKEY_MIN_CONFIDENCE", "JUSTIKEY_MIN_AGREEMENT_READS",
            certainty.LAB_OVERRIDE_ENV)}
        for k in list(self._saved):
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_defaults_are_the_strict_standard(self):
        self.assertEqual(certainty.resolve_threshold(), 0.98)
        self.assertEqual(certainty.resolve_agreement(), 3)
        self.assertEqual(DEFAULT_MIN_CONFIDENCE, 0.98)
        self.assertEqual(MIN_CONFIDENCE_FLOOR, 0.96)
        self.assertEqual(DEFAULT_AGREEMENT_READS, 3)
        self.assertEqual(AGREEMENT_READS_FLOOR, 2)

    def test_a_stricter_threshold_is_allowed(self):
        self.assertEqual(certainty.resolve_threshold(0.99), 0.99)

    def test_the_floor_itself_is_allowed(self):
        self.assertEqual(certainty.resolve_threshold(0.96), 0.96)

    def test_below_the_floor_is_refused_without_the_lab_override(self):
        with self.assertRaises(PolicyConfigError):
            certainty.resolve_threshold(0.95)
        with self.assertRaises(PolicyConfigError):
            certainty.resolve_threshold(0.90)
        with self.assertRaises(PolicyConfigError):
            certainty.resolve_agreement(1)

    def test_the_lab_override_is_required_to_go_below_the_floor(self):
        os.environ[certainty.LAB_OVERRIDE_ENV] = "1"
        self.assertEqual(certainty.resolve_threshold(0.80), 0.80)
        self.assertEqual(certainty.resolve_agreement(1), 1)

    def test_missing_or_unparseable_scores_are_low_certainty(self):
        self.assertEqual(certainty.parse_score(None)[1], certainty.REASON_MISSING)
        self.assertEqual(certainty.parse_score("n/a")[1], certainty.REASON_UNPARSEABLE)
        self.assertEqual(certainty.parse_score(97, "unit")[1], certainty.REASON_UNPARSEABLE)
        score, reason = certainty.parse_score(97, "percent")
        self.assertIsNone(reason)
        self.assertAlmostEqual(score, 0.97)

    def test_evaluate_requires_agreement_and_a_high_score(self):
        low = certainty.evaluate({"confidence": 0.99, "agreement_count": 3, "plate": "ABC123"})
        # 0.99 is above default; should accept
        self.assertTrue(low["accepted"], low)
        rejected = certainty.evaluate({"confidence": 0.94, "agreement_count": 3})
        self.assertFalse(rejected["accepted"])
        self.assertEqual(rejected["reason"], certainty.REASON_BELOW_THRESHOLD)
        self.assertNotIn("plate", rejected)
        missing = certainty.evaluate({"plate": "ABC123", "agreement_count": 3})
        self.assertEqual(missing["reason"], certainty.REASON_MISSING)
        one = certainty.evaluate({"confidence": 0.99, "agreement_count": 1})
        self.assertEqual(one["reason"], certainty.REASON_INSUFFICIENT_AGREEMENT)


class VendorFieldTest(unittest.TestCase):
    def test_per_source_field_and_percent_scale(self):
        source = {"confidence_field": "score", "confidence_scale": "percent",
                  "min_confidence": 0.98, "min_agreement_reads": 3}
        payload = {"plate": "XYZ999", "score": 99, "agreement_count": 3}
        verdict = certainty.evaluate(payload, source)
        self.assertTrue(verdict["accepted"], verdict)
        self.assertAlmostEqual(verdict["score"], 0.99)

    def test_the_named_field_is_used_even_when_another_score_is_present(self):
        source = {"confidence_field": "alprConfidence", "confidence_scale": "unit",
                  "min_confidence": 0.98, "min_agreement_reads": 3}
        payload = {"confidence": 0.99, "alprConfidence": 0.40, "agreement_count": 3}
        verdict = certainty.evaluate(payload, source)
        self.assertFalse(verdict["accepted"])
        self.assertEqual(verdict["reason"], certainty.REASON_BELOW_THRESHOLD)

    def test_a_percent_score_is_unparseable_on_a_unit_scale(self):
        source = {"confidence_field": "score", "confidence_scale": "unit"}
        verdict = certainty.evaluate({"score": 99, "agreement_count": 3}, source)
        self.assertFalse(verdict["accepted"])
        self.assertEqual(verdict["reason"], certainty.REASON_UNPARSEABLE)


class AgreementTrackerTest(unittest.TestCase):
    def test_emits_once_when_the_streak_first_reaches_three(self):
        tracker = certainty.AgreementTracker(3)
        self.assertIsNone(tracker.observe("cam", "ABC123"))
        self.assertIsNone(tracker.observe("cam", "ABC123"))
        self.assertEqual(tracker.observe("cam", "ABC123"), 3)
        # Further identical frames do not emit another observation.
        self.assertIsNone(tracker.observe("cam", "ABC123"))

    def test_a_different_plate_or_a_reset_breaks_the_streak(self):
        tracker = certainty.AgreementTracker(3)
        tracker.observe("cam", "ABC123")
        tracker.observe("cam", "ABC123")
        self.assertIsNone(tracker.observe("cam", "XYZ999"))
        tracker.observe("cam", "XYZ999")
        self.assertEqual(tracker.observe("cam", "XYZ999"), 3)
        tracker.reset("cam")
        self.assertIsNone(tracker.observe("cam", "XYZ999"))


class IngestFilterTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "justikey.db")
        db.init_db(self.path)
        self.conn = db.get_connection(self.path)
        self.source_id = models.create_source(self.conn, "gate", "Gate")
        self.source = models.get_source(self.conn, self.source_id)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def _obs(self, plate="ABC123", confidence=0.99, agreement=3, **extra):
        row = {"plate": plate, "captured_at": "2026-12-03T12:00:00+00:00",
               "camera_id": "CAM-1", "location": "Gate",
               "confidence": confidence, "agreement_count": agreement}
        row.update(extra)
        return row

    def test_a_high_certainty_agreed_read_is_stored(self):
        accepted, malformed, discarded = _accept(
            self.conn, self.source, [self._obs()])
        self.assertEqual(len(accepted), 1)
        self.assertEqual(malformed, [])
        self.assertEqual(discarded, {})
        self.assertEqual(models.count_events(self.conn), 1)

    def test_low_certainty_reads_are_not_stored_sealed_or_indexed(self):
        batch = [
            self._obs(plate="LOW001", confidence=0.80),
            self._obs(plate="MISS01", **{"confidence": None}),
            {"plate": "BAD001", "captured_at": "2026-12-03T12:00:00+00:00",
             "camera_id": "CAM-1", "confidence": "n/a", "agreement_count": 3},
            self._obs(plate="ONE001", confidence=0.99, agreement=1),
            self._obs(plate="KEEP01", confidence=0.99, agreement=3),
        ]
        # Missing key rather than confidence: None in _obs still sends the key
        batch[1] = {"plate": "MISS01", "captured_at": "2026-12-03T12:00:00+00:00",
                    "camera_id": "CAM-1", "agreement_count": 3}
        accepted, malformed, discarded = _accept(
            self.conn, self.source, batch)
        self.assertEqual(len(accepted), 1)
        self.assertEqual(models.count_events(self.conn), 1)
        self.assertGreaterEqual(sum(discarded.values()), 4)
        self.assertEqual(models.count_low_certainty_rejects(self.conn, self.source_id),
                         sum(discarded.values()))
        # No discarded plate is searchable or present in the clear columns.
        for plate in ("LOW001", "MISS01", "BAD001", "ONE001"):
            self.assertEqual(models.search_events(
                self.conn, plate, "2020-01-01T00:00:00+00:00", "2030-01-01T00:00:00+00:00"), [])
        with open(self.path, "rb") as fh:
            raw = fh.read()
        for plate in (b"LOW001", b"MISS01", b"BAD001", b"ONE001"):
            self.assertNotIn(plate, raw)

    def test_insert_event_itself_refuses_a_low_certainty_read(self):
        with self.assertRaises(LowCertaintyError):
            models.insert_event(
                self.conn, "NOPE99", "2026-12-03T12:00:00+00:00", "CAM-1", 0.5,
                "Gate", "claimed", agreement_count=3)
        with self.assertRaises(LowCertaintyError):
            models.insert_event(
                self.conn, "NOPE99", "2026-12-03T12:00:00+00:00", "CAM-1", 0.99,
                "Gate", "claimed", agreement_count=1)
        self.assertEqual(models.count_events(self.conn), 0)

    def test_third_party_percent_scores_use_the_source_mapping(self):
        sid = models.create_source(
            self.conn, "hik", "Hikvision feed", adapter="flat_epoch_v1",
            confidence_field="score", confidence_scale="percent",
            min_confidence=0.98, min_agreement_reads=3)
        source = models.get_source(self.conn, sid)
        keep = {"plate_number": "HIK001", "timestamp": "2026-12-03T12:00:00Z",
                "camera": "C1", "score": 99, "agreement_count": 3, "site": "Gate"}
        drop = {"plate_number": "HIK002", "timestamp": "2026-12-03T12:01:00Z",
                "camera": "C1", "score": 80, "agreement_count": 3, "site": "Gate"}
        accepted, malformed, discarded = _accept(
            self.conn, source, [keep, drop])
        self.assertEqual(malformed, [])
        self.assertEqual(len(accepted), 1)
        self.assertEqual(discarded, {certainty.REASON_BELOW_THRESHOLD: 1})
        self.assertEqual(models.count_low_certainty_rejects(self.conn, sid), 1)

    def test_a_source_cannot_set_a_threshold_below_the_floor(self):
        with self.assertRaises(PolicyConfigError):
            models.create_source(
                self.conn, "loose", "Loose", min_confidence=0.80)


class AuditLogHasNoPlatesTest(IngestFilterTest):
    def test_ingest_discard_counters_do_not_carry_plate_text(self):
        from justikey import audit
        _accept(self.conn, self.source, [
            {"plate": "SECRET1", "captured_at": "2026-12-03T12:00:00+00:00",
             "camera_id": "CAM-1", "confidence": 0.4, "agreement_count": 3},
        ])
        audit.append_event(self.conn, "ingest_low_certainty", "source:gate", {
            "source_id": self.source_id, "discarded": 1,
            "by_reason": {certainty.REASON_BELOW_THRESHOLD: 1},
        })
        details = self.conn.execute(
            "SELECT details FROM audit_log WHERE event_type='ingest_low_certainty'"
        ).fetchone()["details"]
        self.assertNotIn("SECRET1", details)
        with open(self.path, "rb") as fh:
            raw = fh.read()
        self.assertNotIn(b"SECRET1", raw)


class DatasetAuditTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_json_and_csv_reports_counts_without_plates(self):
        rows = [
            {"plate": "KEEP01", "confidence": 0.99, "agreement_count": 3, "source_id": "vendor-a"},
            {"plate": "DROP01", "confidence": 0.70, "agreement_count": 3, "source_id": "vendor-a"},
            {"plate": "DROP02", "score": 40, "agreement_count": 3, "source_id": "vendor-b"},
        ]
        path = os.path.join(self.dir, "export.json")
        with open(path, "w") as fh:
            json.dump({"observations": rows}, fh)
        summary = certainty.audit_dataset(rows, {"confidence_field": "confidence",
                                                 "confidence_scale": "unit"})
        # third row has no 'confidence' field
        self.assertEqual(summary["accepted"], 1)
        self.assertEqual(summary["discarded"], 2)
        report = certainty.report_text(summary)
        self.assertNotIn("KEEP01", report)
        self.assertNotIn("DROP01", report)
        self.assertIn("vendor-a", report)
        self.assertIn("discarded", report.lower())

        csv_path = os.path.join(self.dir, "export.csv")
        with open(csv_path, "w") as fh:
            fh.write("plate,score,agreement_count,source_id\n")
            fh.write("KEEP02,99,3,vendor-c\n")
            fh.write("DROP03,50,3,vendor-c\n")
        loaded, fmt = certainty.load_dataset(csv_path)
        self.assertEqual(fmt, "csv")
        summary = certainty.audit_dataset(
            loaded, field="score", scale="percent", threshold=0.98, min_agreement=3)
        self.assertEqual(summary["accepted"], 1)
        self.assertEqual(summary["discarded"], 1)
        self.assertNotIn("KEEP02", certainty.report_text(summary))


class VisualConfirmationTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "justikey.db")
        db.init_db(self.path)
        self.conn = db.get_connection(self.path)
        self.requester = models.create_user(self.conn, "officer1", "pw", "requester")
        self.approver = models.create_user(self.conn, "supervisor1", "pw", "approver")
        src = models.create_source(self.conn, "gate", "Gate")
        self.event_id = models.insert_event(
            self.conn, "ABC123", timeutil.to_canonical(timeutil.now()),
            "CAM-1", 0.99, "Gate", "claimed", source_ref=src, agreement_count=3)
        now = timeutil.now()
        from datetime import timedelta
        self.auth_id = models.create_authorization(
            self.conn, "CASE-1", "Warrant 1", "Investigation", "ABC123",
            timeutil.to_canonical(now - timedelta(hours=1)),
            timeutil.to_canonical(now + timedelta(hours=1)),
            self.requester)
        approve_signed(self.conn, self.auth_id, self.approver)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_a_match_is_unverified_until_a_human_confirms(self):
        self.assertEqual(models.confirmation_map(self.conn, self.auth_id), {})
        auth = models.get_authorization(self.conn, self.auth_id)
        self.assertTrue(models.event_in_authorization_scope(self.conn, self.event_id, auth))
        first = models.confirm_visual_review(self.conn, self.auth_id, self.event_id, self.requester)
        self.assertTrue(first)
        self.assertFalse(models.confirm_visual_review(
            self.conn, self.auth_id, self.event_id, self.requester))
        confirmed = models.confirmation_map(self.conn, self.auth_id)
        self.assertIn(self.event_id, confirmed)

    def test_confirmation_is_refused_outside_scope(self):
        auth = models.get_authorization(self.conn, self.auth_id)
        self.assertFalse(models.event_in_authorization_scope(self.conn, 99999, auth))

    def test_a_rejected_misread_cannot_later_be_confirmed(self):
        models.record_visual_review(
            self.conn, self.auth_id, self.event_id, self.requester,
            models.DECISION_REJECTED)
        self.assertFalse(_confirmed(self.conn, self.event_id))
        with self.assertRaises(models.ReviewError):
            models.record_visual_review(
                self.conn, self.auth_id, self.event_id, self.requester,
                models.DECISION_CONFIRMED)

