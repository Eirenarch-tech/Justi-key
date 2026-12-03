#!/usr/bin/env python3
"""Delete observations past their retention period.

Indefinite retention of location history is itself the harm JustiKey exists
to limit. Every control here narrows *who* may look and *when*; none of them
shrink what is available to look at. A record that no longer exists cannot
be disclosed by a future compromise, a future policy change, or a future
subpoena, so deletion is the only control that gets stronger with time.

Deletion is audited: the ledger records how many observations were removed
and the cutoff applied, so a purge is itself reviewable. It never deletes
audit entries -- the record of access outlives the data it describes.

    python3 scripts/enforce_retention.py --db justikey.db          # dry run
    python3 scripts/enforce_retention.py --db justikey.db --apply
    python3 scripts/enforce_retention.py --db justikey.db --days 14 --apply
    python3 scripts/enforce_retention.py --db justikey.db --apply --loop 3600

The default is JUSTIKEY_RETENTION_DAYS (30). Run it on a schedule: a
retention policy nobody executes is not a policy. docs/retention.md has a
crontab line and a systemd timer. The running server also does this on its
own every JUSTIKEY_RETENTION_INTERVAL seconds unless that is set to 0.
"""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from justikey import config, db, retention  # noqa: E402


def run_once(path, days, apply, actor, quiet=False):
    conn = db.get_connection(path)
    try:
        result = retention.purge(conn, days, apply=apply, actor=actor)
    finally:
        conn.close()
    if quiet and not result["deleted"]:
        return result
    print(f"Retention: {days} days (cutoff {result['cutoff'][:19]}Z)")
    print(f"  observations held   : {result['total']}")
    print(f"  past retention      : {result['expired']}")
    if not result["expired"]:
        print("  nothing to delete.")
    elif not apply:
        print("\n  Dry run. Re-run with --apply to delete them.")
    else:
        print(f"  deleted             : {result['deleted']}")
        print(f"  remaining           : {result['remaining']}")
        print("  recorded in the audit ledger.")
    return result


def main():
    parser = argparse.ArgumentParser(description="Apply the JustiKey retention policy")
    parser.add_argument("--db", default=config.DB_PATH)
    parser.add_argument("--days", type=int, default=config.RETENTION_DAYS,
                        help="retain observations captured within this many days "
                             f"(default {config.RETENTION_DAYS}, from JUSTIKEY_RETENTION_DAYS)")
    parser.add_argument("--apply", action="store_true",
                        help="actually delete; without this it only reports")
    parser.add_argument("--loop", type=int, default=0, metavar="SECONDS",
                        help="keep running, purging every SECONDS (needs --apply). "
                             "Prefer cron or a systemd timer where you have one.")
    parser.add_argument("--actor", default=os.environ.get("USER", "retention-job"))
    args = parser.parse_args()

    if args.days <= 0:
        print("Retention is disabled (days <= 0); nothing to do.")
        return
    if not os.path.exists(args.db):
        print(f"Database not found: {args.db}")
        sys.exit(2)
    if args.loop and not args.apply:
        parser.error("--loop deletes on a schedule, so it requires --apply")

    run_once(args.db, args.days, args.apply, args.actor)
    while args.loop:
        try:
            time.sleep(args.loop)
        except KeyboardInterrupt:
            break
        run_once(args.db, args.days, True, args.actor, quiet=True)


if __name__ == "__main__":
    main()
