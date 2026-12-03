"""Retention: delete observations past their retention period.

One implementation, used by the command (`scripts/enforce_retention.py`, for
cron or a systemd timer) and by the server's periodic job, so the two cannot
drift apart.

A record that no longer exists cannot be disclosed by a future compromise, a
future policy change, or a future subpoena. Deletion is audited: the ledger
records how many observations were removed and the cutoff applied. It never
deletes audit entries -- the record of access outlives the data it describes.

A sealed plate crop lives on the observation row and is deleted with it.
Reviews that reference an observation are deleted first, so a foreign key
cannot keep an expired record on disk.
"""
import threading
from datetime import timedelta

from . import audit, config, db, timeutil


def cutoff_for(days):
    return timeutil.to_canonical(timeutil.now() - timedelta(days=days))


def purge(conn, days, apply=False, actor="retention-job"):
    """Count, and with apply=True delete, observations older than `days`.

    Returns a dict: cutoff, total, expired, deleted, remaining. Writes one
    audit entry only when something was actually deleted.
    """
    if days is None or days <= 0:
        return {"cutoff": None, "total": None, "expired": 0, "deleted": 0,
                "remaining": None, "disabled": True}
    cutoff = cutoff_for(days)
    total = conn.execute("SELECT COUNT(*) c FROM lpr_events").fetchone()["c"]
    expired = conn.execute(
        "SELECT COUNT(*) c FROM lpr_events WHERE captured_at < ?", (cutoff,)).fetchone()["c"]
    result = {"cutoff": cutoff, "total": total, "expired": expired, "deleted": 0,
              "remaining": total, "disabled": False}
    if not expired or not apply:
        return result

    conn.execute(
        "DELETE FROM disclosure_confirmations WHERE event_id IN "
        "(SELECT id FROM lpr_events WHERE captured_at < ?)", (cutoff,))
    conn.execute("DELETE FROM lpr_events WHERE captured_at < ?", (cutoff,))
    remaining = conn.execute("SELECT COUNT(*) c FROM lpr_events").fetchone()["c"]
    # Audited so a purge is reviewable, and so an unexplained drop in the
    # event count has a corresponding entry to account for it.
    audit.append_event(conn, "retention_purge", actor, {
        "retention_days": days, "cutoff": cutoff,
        "deleted": expired, "remaining": remaining,
    })
    result.update(deleted=expired, remaining=remaining)
    return result


def purge_database(db_path, days=None, actor="system:retention"):
    """Open the database, purge once, close. Used by the periodic job."""
    days = config.RETENTION_DAYS if days is None else days
    conn = db.get_connection(db_path)
    try:
        return purge(conn, days, apply=True, actor=actor)
    finally:
        conn.close()


class PeriodicPurge:
    """Background thread that runs the purge on an interval.

    Deliberately simple: one daemon thread, a stoppable wait, and an
    exception guard so a transient database error cannot kill the job
    silently -- it is reported on stderr and retried next interval. This is
    a convenience for a single-process lab run; a deployment with its own
    scheduler should use that (docs/retention.md) and set the interval to 0.
    """

    def __init__(self, db_path, interval_seconds, days=None):
        self.db_path = db_path
        self.interval = interval_seconds
        self.days = days
        self._stop = threading.Event()
        self._thread = None
        self.runs = 0
        self.last_result = None

    def run_once(self):
        try:
            self.last_result = purge_database(self.db_path, self.days)
        except Exception as exc:  # noqa: BLE001 - must not kill the job
            import sys
            print(f"[justikey] retention purge failed: {exc!r}", file=sys.stderr)
            self.last_result = None
        self.runs += 1
        return self.last_result

    def _loop(self):
        # Purge once at start so a server that was down past the cutoff
        # catches up immediately rather than an interval later.
        self.run_once()
        while not self._stop.wait(self.interval):
            self.run_once()

    def start(self):
        if self.interval <= 0 or (self.days if self.days is not None
                                  else config.RETENTION_DAYS) <= 0:
            return None
        self._thread = threading.Thread(target=self._loop, name="retention-purge", daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
