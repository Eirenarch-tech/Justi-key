#!/usr/bin/env python3
"""Audit a third-party ALPR dataset and discard low-certainty reads.

Justi-key will not store, seal, or index a read that is below the
confidence floor, is missing a score, cannot be parsed, or lacks the
required multi-read agreement. This command reviews a CSV or JSON export
from another ALPR system and reports counts only — no plate text.

    python3 scripts/audit_confidence.py path/to/export.json
    python3 scripts/audit_confidence.py path/to/export.csv \\
        --field score --scale percent --accepted-out kept.json

Per-source settings can be copied from a registered source:

    python3 scripts/audit_confidence.py export.json --source-key gate-north

The report never prints plates. --accepted-out writes the rows that would
be kept, for a later ingest; discarded rows are not written unless you pass
--discarded-out, and even then they are only written to that file you named,
not to Justi-key.
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from justikey import confidence, config, db, models  # noqa: E402


def main():
    parser = argparse.ArgumentParser(
        description="Audit third-party ALPR data and discard low-certainty reads")
    parser.add_argument("dataset", help="JSON (list or {observations: [...]}) or CSV with a header")
    parser.add_argument("--db", default=config.DB_PATH,
                        help="database, only needed with --source-key")
    parser.add_argument("--source-key", help="use this registered source's confidence settings")
    parser.add_argument("--field", help="payload field that holds the score")
    parser.add_argument("--scale", choices=("unit", "percent"),
                        help="unit is 0-1; percent is 0-100")
    parser.add_argument("--threshold", type=float,
                        help="minimum confidence (cannot go below the floor "
                             "without JUSTIKEY_LAB_ALLOW_LOW_CONFIDENCE=1)")
    parser.add_argument("--min-agreement", type=int, dest="min_agreement",
                        help="required agreeing reads (floor 2 without the lab override)")
    parser.add_argument("--accepted-out", help="write accepted rows (with plates) to this JSON file")
    parser.add_argument("--discarded-out",
                        help="write discarded rows to this JSON file; omitted from the report")
    args = parser.parse_args()

    source = None
    if args.source_key:
        if not os.path.exists(args.db):
            print(f"Database not found: {args.db}", file=sys.stderr)
            sys.exit(2)
        db.init_db(args.db)
        conn = db.get_connection(args.db)
        try:
            source = models.get_source_by_key(conn, args.source_key)
            if source is None:
                print(f"No such source: {args.source_key}", file=sys.stderr)
                sys.exit(2)
            source = dict(source)
        finally:
            conn.close()

    try:
        rows, _fmt = confidence.load_dataset(args.dataset)
        summary = confidence.audit_dataset(
            rows, source, field=args.field, scale=args.scale,
            threshold=args.threshold, min_agreement=args.min_agreement)
    except (OSError, ValueError, json.JSONDecodeError, confidence.PolicyConfigError) as exc:
        print(f"audit failed: {exc}", file=sys.stderr)
        sys.exit(2)

    sys.stdout.write(confidence.report_text(summary))

    if args.accepted_out:
        kept = [rows[i] for i in summary["accepted_indexes"]]
        _write_json(args.accepted_out, kept)
        print(f"  wrote {len(kept)} accepted row(s) to {args.accepted_out}")
    if args.discarded_out:
        dropped = [rows[i] for i in summary["discarded_indexes"]]
        _write_json(args.discarded_out, dropped)
        print(f"  wrote {len(dropped)} discarded row(s) to {args.discarded_out} "
              "(not ingested; review this file yourself)")

    sys.exit(0 if summary["discarded"] == 0 or summary["accepted"] or rows else 0)


def _write_json(path, rows):
    with open(path, "w") as fh:
        json.dump({"observations": rows}, fh, indent=2)
        fh.write("\n")


if __name__ == "__main__":
    main()
