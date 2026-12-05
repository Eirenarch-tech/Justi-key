"""Sealed plate-region crops for visual confirmation, and misread rejection."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta

from justikey import crop, db, models, policy, timeutil
from justikey.crop import CropError, MAX_CROP_HEIGHT, MAX_CROP_WIDTH
from tests.helpers import approve_signed

def _accept(*args, **kwargs):
    """Ingest as a verified signing source: its agreement_count is believed."""
    return models.accept_observations(*args, agreement_trusted=True, **kwargs)


def _confirmed(conn, event_id):
    """True if a reviewer confirmed this read (the durable review_status)."""
    row = conn.execute(
        "SELECT review_status FROM lpr_events WHERE id=?", (event_id,)).fetchone()
    return row is not None and row["review_status"] == models.DECISION_CONFIRMED


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _png(width, height, pixel=b"\x80\x80\x80"):
    """A valid RGB PNG of the given size, for limit tests."""
    rows = [pixel * width for _ in range(height)]
    return crop._png(width, height, rows)


class CropValidationTest(unittest.TestCase):
    def test_a_synthetic_plate_crop_is_a_tight_png(self):
        image = crop.render_plate("DEMO123")
        self.assertEqual(image.media_type, "image/png")
        self.assertLessEqual(image.width, MAX_CROP_WIDTH)
        self.assertLessEqual(image.height, MAX_CROP_HEIGHT)
        self.assertGreaterEqual(image.width / image.height, crop.MIN_ASPECT)
        self.assertLessEqual(len(image.data), crop.MAX_CROP_BYTES)

    def test_a_full_frame_size_is_refused(self):
        frame = _png(401, 160)
        with self.assertRaises(CropError):
            crop.validate(frame, "image/png")

    def test_a_tall_image_is_refused(self):
        # Face-like or scene-like: not a wide plate rectangle.
        tall = _png(100, 80)
        with self.assertRaises(CropError):
            crop.validate(tall, "image/png")

    def test_oversized_bytes_are_refused(self):
        with self.assertRaises(CropError):
            crop.validate(b"\x89PNG\r\n\x1a\n" + b"\x00" * (crop.MAX_CROP_BYTES + 1))

    def test_extract_treats_a_missing_crop_as_optional(self):
        self.assertIsNone(crop.extract({"plate": "ABC123", "confidence": 0.99}))

    def test_extract_accepts_a_data_url(self):
        image = crop.render_plate("ABC123")
        got = crop.extract({"plate_crop": image.as_data_url()})
        self.assertEqual(got.data, image.data)
        self.assertEqual(got.media_type, "image/png")


class SealedCropLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "justikey.db")
        db.init_db(self.path)
        self.conn = db.get_connection(self.path)
        self.requester = models.create_user(self.conn, "officer1", "pw", "requester")
        self.approver = models.create_user(self.conn, "supervisor1", "pw", "approver")
        self.source_id = models.create_source(self.conn, "gate", "Gate")
        self.source = models.get_source(self.conn, self.source_id)
        self.now = timeutil.now()
        self.crop = crop.render_plate("ABC123")
        self.event_id = models.insert_event(
            self.conn, "ABC123", timeutil.to_canonical(self.now),
            "CAM-1", 0.99, "Gate", "claimed", source_ref=self.source_id,
            agreement_count=3, plate_crop=self.crop)
        self.auth_id = models.create_authorization(
            self.conn, "CASE-1", "Warrant 1", "Investigation", "ABC123",
            timeutil.to_canonical(self.now - timedelta(hours=1)),
            timeutil.to_canonical(self.now + timedelta(hours=1)),
            self.requester)
        approve_signed(self.conn, self.auth_id, self.approver)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def _user(self):
        return models.get_user_by_id(self.conn, self.requester)

    def test_the_crop_is_sealed_and_not_stored_in_plaintext(self):
        row = self.conn.execute(
            "SELECT crop_ct, plate, location FROM lpr_events WHERE id=?",
            (self.event_id,)).fetchone()
        self.assertTrue(row["crop_ct"])
        self.assertTrue(models.event_has_crop(row))
        with open(self.path, "rb") as fh:
            raw = fh.read()
        self.assertNotIn(self.crop.data, raw)
        self.assertNotIn(b"ABC123", raw)
        self.assertFalse(_confirmed(self.conn, self.event_id))

    def test_a_low_certainty_read_is_dropped_without_storing_its_crop(self):
        accepted, malformed, discarded = _accept(
            self.conn, self.source, [{
                "plate": "LOW999",
                "captured_at": timeutil.to_canonical(self.now),
                "camera_id": "CAM-1",
                "confidence": 0.50,
                "location": "Gate",
                "source_id": "gate",
                "agreement_count": 3,
                "plate_crop": crop.render_plate("LOW999").as_data_url(),
            }])
        self.assertEqual(accepted, [])
        self.assertEqual(malformed, [])
        self.assertTrue(sum(discarded.values()) >= 1)
        leftover = self.conn.execute(
            "SELECT COUNT(*) c FROM lpr_events WHERE crop_ct IS NOT NULL"
        ).fetchone()["c"]
        # Only the high-certainty setUp event still has a crop.
        self.assertEqual(leftover, 1)

    def test_an_oversized_crop_on_a_high_certainty_read_is_refused(self):
        bad = {
            "plate": "BIG001",
            "captured_at": timeutil.to_canonical(self.now),
            "camera_id": "CAM-1",
            "confidence": 0.99,
            "location": "Gate",
            "source_id": "gate",
            "agreement_count": 3,
            "plate_crop": __import__("base64").b64encode(_png(401, 160)).decode("ascii"),
            "plate_crop_type": "image/png",
        }
        accepted, malformed, discarded = _accept(
            self.conn, self.source, [bad])
        self.assertEqual(accepted, [])
        self.assertEqual(len(malformed), 1)
        self.assertIn("crop", malformed[0]["error"].lower())
        # The plate itself was not stored.
        self.assertIsNone(self.conn.execute(
            "SELECT id FROM lpr_events WHERE camera_id='CAM-1' AND id!=?",
            (self.event_id,)).fetchone())

    def test_the_crop_is_not_opened_by_a_plate_disclosure(self):
        allowed, reason, events = policy.evaluate_disclosure(
            self.conn, self.auth_id, "ABC123", self._user())
        self.assertTrue(allowed, reason)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["plate"], "ABC123")
        self.assertNotIn("image_b64", events[0])
        self.assertNotIn("bytes", events[0])
        self.assertTrue(events[0].get("crop_ct"))  # sealed material may be on the row

    def test_the_crop_cannot_be_opened_before_a_disclosure(self):
        ok, reason, opened = policy.open_plate_crop(
            self.conn, self.auth_id, self.event_id, self._user())
        self.assertFalse(ok)
        self.assertIn(reason, ("disclosure_required", "disclosure_refused"))
        self.assertIsNone(opened)

    def test_the_crop_opens_only_after_disclosure_and_matches_the_original(self):
        allowed, reason, _ = policy.evaluate_disclosure(
            self.conn, self.auth_id, "ABC123", self._user())
        self.assertTrue(allowed, reason)
        ok, reason, opened = policy.open_plate_crop(
            self.conn, self.auth_id, self.event_id, self._user())
        self.assertTrue(ok, reason)
        self.assertTrue(opened["has_crop"])
        self.assertEqual(opened["media_type"], "image/png")
        raw = __import__("base64").b64decode(opened["image_b64"])
        self.assertEqual(raw, self.crop.data)

    def test_a_rejection_marks_the_read_as_a_misread_and_blocks_action(self):
        allowed, reason, _ = policy.evaluate_disclosure(
            self.conn, self.auth_id, "ABC123", self._user())
        self.assertTrue(allowed, reason)
        changed = models.record_visual_review(
            self.conn, self.auth_id, self.event_id, self.requester,
            models.DECISION_REJECTED)
        self.assertTrue(changed)
        self.assertFalse(_confirmed(self.conn, self.event_id))
        row = self.conn.execute(
            "SELECT review_status FROM lpr_events WHERE id=?",
            (self.event_id,)).fetchone()
        self.assertEqual(row["review_status"], models.DECISION_REJECTED)
        with self.assertRaises(models.ReviewError):
            models.record_visual_review(
                self.conn, self.auth_id, self.event_id, self.requester,
                models.DECISION_CONFIRMED)

    def _render(self):
        from types import SimpleNamespace
        from justikey import webapp
        allowed, reason, events = policy.evaluate_disclosure(
            self.conn, self.auth_id, "ABC123", self._user())
        self.assertTrue(allowed, reason)
        h = SimpleNamespace(conn=self.conn, session_row={"csrf_token": "t"})
        return webapp._disclosure_results_page(h, None, self.auth_id, events)

    def test_an_unverified_match_withholds_where_the_vehicle_was(self):
        html = self._render()
        self.assertIn("ABC123", html)               # needed to compare with the crop
        self.assertNotIn(">Gate<", html)            # location stays withheld
        self.assertNotIn(">CAM-1<", html)
        self.assertIn("withheld until confirmed", html)

    def test_a_confirmed_match_shows_camera_and_location(self):
        events = policy.evaluate_disclosure(self.conn, self.auth_id, "ABC123", self._user())
        models.record_visual_review(self.conn, self.auth_id, self.event_id,
                                    self.requester, models.DECISION_CONFIRMED)
        html = self._render()
        self.assertIn(">Gate<", html)
        self.assertIn(">CAM-1<", html)

    def test_a_rejected_misread_is_excluded_from_results_not_just_labelled(self):
        policy.evaluate_disclosure(self.conn, self.auth_id, "ABC123", self._user())
        models.record_visual_review(self.conn, self.auth_id, self.event_id,
                                    self.requester, models.DECISION_REJECTED)
        html = self._render()
        self.assertNotIn("<td>ABC123</td>", html)
        self.assertNotIn(">Gate<", html)
        self.assertIn("excluded from this result", html)

    def test_a_confirmation_is_actionable_until_a_later_rejection(self):
        policy.evaluate_disclosure(self.conn, self.auth_id, "ABC123", self._user())
        models.record_visual_review(
            self.conn, self.auth_id, self.event_id, self.requester,
            models.DECISION_CONFIRMED)
        self.assertTrue(_confirmed(self.conn, self.event_id))
        models.record_visual_review(
            self.conn, self.auth_id, self.event_id, self.requester,
            models.DECISION_REJECTED)
        self.assertFalse(_confirmed(self.conn, self.event_id))

    def test_retention_deletes_the_crop_with_the_read(self):
        policy.evaluate_disclosure(self.conn, self.auth_id, "ABC123", self._user())
        models.record_visual_review(
            self.conn, self.auth_id, self.event_id, self.requester,
            models.DECISION_CONFIRMED)
        # Make the read older than the retention cutoff.
        old = timeutil.to_canonical(timeutil.now() - timedelta(days=400))
        self.conn.execute(
            "UPDATE lpr_events SET captured_at=? WHERE id=?", (old, self.event_id))
        self.conn.close()
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "scripts", "enforce_retention.py"),
             "--db", self.path, "--days", "365", "--apply"],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        conn = db.get_connection(self.path)
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) c FROM lpr_events").fetchone()["c"], 0)
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) c FROM disclosure_confirmations").fetchone()["c"], 0)
        finally:
            conn.close()
        # Re-open for tearDown.
        self.conn = db.get_connection(self.path)


class ThirdPartyOptionalCropTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "justikey.db")
        db.init_db(self.path)
        self.conn = db.get_connection(self.path)
        self.source_id = models.create_source(self.conn, "vendor", "Vendor feed")
        self.source = models.get_source(self.conn, self.source_id)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_a_third_party_read_may_omit_the_crop(self):
        accepted, malformed, discarded = _accept(
            self.conn, self.source, [{
                "plate": "VND001",
                "captured_at": timeutil.to_canonical(timeutil.now()),
                "camera_id": "V-1",
                "confidence": 0.99,
                "location": "Lot",
                "source_id": "vendor",
                "agreement_count": 3,
            }])
        self.assertEqual(malformed, [])
        self.assertEqual(discarded, {})
        self.assertEqual(len(accepted), 1)
        row = self.conn.execute(
            "SELECT crop_ct FROM lpr_events WHERE id=?", (accepted[0],)).fetchone()
        self.assertFalse(row["crop_ct"])


if __name__ == "__main__":
    unittest.main()
