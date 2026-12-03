# Retention and the scheduled purge

Default retention is **30 days** (`JUSTIKEY_RETENTION_DAYS`). Observations,
their sealed plate crops, and their visual-confirmation rows are deleted
together. Audit entries are never deleted; they record counts and the cutoff,
not plates. `camera_id` and `captured_at` are plaintext until the purge
removes the row.

Disclosure scope defaults are also narrower: **14 days** per authorization
window and **5 disclosures** per approval (`JUSTIKEY_MAX_WINDOW_DAYS`,
`JUSTIKEY_MAX_DISCLOSURES`). Fourteen days covers a recent incident and is
shorter than half the retention window, so one approval cannot sweep the
whole archive; five is enough to open a sighting, re-check it, and review
the crop. Both can be raised by a deployment that has a reason to.

## In-app job

`run_server.py` starts a background thread that purges every
`JUSTIKEY_RETENTION_INTERVAL` seconds (default 3600; `0` turns it off). It
catches up immediately at start. It only runs while the server runs.

## Command

```bash
python3 scripts/enforce_retention.py --db justikey.db            # dry run
python3 scripts/enforce_retention.py --db justikey.db --apply
python3 scripts/enforce_retention.py --db justikey.db --apply --loop 3600
```

### cron

```cron
17 * * * *  cd /opt/justikey && python3 scripts/enforce_retention.py --db /var/lib/justikey/justikey.db --apply
```

### systemd

```ini
# /etc/systemd/system/justikey-retention.service
[Service]
Type=oneshot
WorkingDirectory=/opt/justikey
ExecStart=/usr/bin/python3 scripts/enforce_retention.py --db /var/lib/justikey/justikey.db --apply

# /etc/systemd/system/justikey-retention.timer
[Timer]
OnCalendar=hourly
Persistent=true
[Install]
WantedBy=timers.target
```

`systemctl enable --now justikey-retention.timer`

Backups are outside this: a backup taken before a purge still holds the
purged rows.
