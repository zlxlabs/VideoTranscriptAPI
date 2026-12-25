# SQLite online backups

The script uses SQLite's online backup API, including committed WAL data, and checks
`PRAGMA integrity_check` before publishing each backup. Hard-link publication does
not overwrite existing files. On filesystems without hard links, the script checks
for an existing destination and uses `os.replace`; concurrent writers to the same
output directory can race with that check, so serialize backup jobs there.
Databases are backed up separately, not as a
cross-database transaction. Store copies off-host
with access controls: they contain tokens and potentially sensitive audit data.

From the repository root:

```sh
python scripts/ops/backup_sqlite.py --data-dir ./data --output-dir /srv/vta-backups --keep 30
python scripts/ops/backup_sqlite.py --db ./data/cache/cache.db --db ./data/audit.db --output-dir /srv/vta-backups
python scripts/ops/backup_sqlite.py --verify-only /srv/vta-backups/cache-HASH-TIMESTAMP.sqlite3
```

Without `--db`, both `data-dir/cache/cache.db` and `data-dir/audit.db` must exist;
use explicit `--db` arguments to back up a single database. Verification rejects
empty files and databases without user tables. Without `--keep`, no backups are
deleted. Retention applies separately per resolved source path, identified by a
64-character SHA-256 path digest in the filename, and only to matching
script-generated names. Failures return a nonzero status.

Cron example (use absolute paths and an account with appropriate permissions):

```cron
0 2 * * * cd /opt/VideoTranscriptAPI && /usr/bin/python3 scripts/ops/backup_sqlite.py --data-dir /opt/VideoTranscriptAPI/data --output-dir /srv/vta-backups --keep 30
```

Systemd example `/etc/systemd/system/vta-sqlite-backup.service`:

```ini
[Unit]
Description=VideoTranscriptAPI SQLite backup
[Service]
Type=oneshot
WorkingDirectory=/opt/VideoTranscriptAPI
ExecStart=/usr/bin/python3 scripts/ops/backup_sqlite.py --data-dir /opt/VideoTranscriptAPI/data --output-dir /srv/vta-backups --keep 30
```

`/etc/systemd/system/vta-sqlite-backup.timer`:

```ini
[Unit]
Description=Daily VideoTranscriptAPI SQLite backup
[Timer]
OnCalendar=daily
Persistent=true
[Install]
WantedBy=timers.target
```

Run `systemctl daemon-reload` and `systemctl enable --now vta-sqlite-backup.timer`.
Monitor service failures and test restores regularly.

## Cold restore

1. Stop all application processes accessing the databases. Preserve the existing
   database and its `-wal` and `-shm` files together for investigation.
2. Verify each chosen backup using `--verify-only`. Copy it to the corresponding
   database path, after moving the old database and sidecars out of that directory.
   Restore ownership and permissions for the application account.
3. Run `--verify-only` on each restored database, then start the application and
   check its health and expected records. Never replace an active database.
