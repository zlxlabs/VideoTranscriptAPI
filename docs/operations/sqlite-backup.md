# SQLite online backups

The script uses SQLite's online backup API, including committed WAL data, and checks
`PRAGMA integrity_check` before publishing each backup. Hard-link publication does
not overwrite existing files. On filesystems without hard links, the script reserves
the destination exclusively (`O_CREAT | O_EXCL`), copies the verified backup bytes,
flushes and calls `fsync`, and removes the destination only if writing or `fsync`
fails before completion; existing destinations raise `FileExistsError` without being
overwritten.
Databases are backed up separately, not as a
cross-database transaction. Store copies off-host
with access controls: they contain tokens and potentially sensitive audit data.

> **Warning:** SQLite backups (`cache.db` and `audit.db`) cover database metadata
> and indexes only. They do **not** include the plain-text transcript artifact
> directories under `data/cache/`. Disaster recovery requires backing up and
> restoring `data/cache/` alongside the SQLite hot backups.

From the repository root:

```sh
python scripts/ops/backup_sqlite.py --data-dir ./data --output-dir /srv/vta-backups --keep 30
python scripts/ops/backup_sqlite.py --db ./data/cache/cache.db --db ./data/audit.db --output-dir /srv/vta-backups
python scripts/ops/backup_sqlite.py --verify-only /srv/vta-backups/cache-HASH-TIMESTAMP.sqlite3
```

Without `--db`, both `data-dir/cache/cache.db` and `data-dir/audit.db` must exist;
use explicit `--db` arguments to back up a single database. Verification rejects
empty files and databases without user tables. Without `--keep`, no backups are
deleted. Both the filename stem (capped at 64 bytes to stay well below filesystem
name-length limits) and the 64-character SHA-256 path digest are computed from the
resolved source path, so symlink aliases share one retention set. Retention applies
separately per resolved source path, only to matching script-generated names, and
always preserves the newly published backup even after a clock rollback (keeping up
to `keep - 1` newest remaining backups ordered by `(mtime_ns, name)`). Failures
return a nonzero status.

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

> **Warning:** Restoring `cache.db` and `audit.db` alone does not restore
> plain-text transcript files. Back up and restore the transcript artifact
> directories under `data/cache/` together with the SQLite hot backups.

1. Stop all application processes accessing the databases. Preserve the existing
   database and its `-wal` and `-shm` files together for investigation.
2. Verify each chosen backup using `--verify-only`. Copy it to the corresponding
   database path, after moving the old database and sidecars out of that directory.
   Restore the matching transcript artifact directories under `data/cache/` from
   your filesystem backup. Restore ownership and permissions for the application
   account.
3. Run `--verify-only` on each restored database, then start the application and
   check its health, expected records, and transcript files. Never replace an
   active database.
