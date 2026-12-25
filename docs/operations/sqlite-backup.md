# SQLite online backups

The script uses SQLite's online backup API, including committed WAL data, and checks
`PRAGMA integrity_check` before publishing each backup. A persistent per-source
advisory lock (`.<prefix>.lock`, retained after unlock to avoid inode races)
serializes the full single-database flow: snapshot, verify, sequence assignment,
atomic `os.replace` publication, and retention pruning. All writers must cooperate
with this lock in a local directory on a platform supporting POSIX `flock` and
atomic rename; `--verify-only` has no `fcntl` dependency and works cross-platform.
Running while the service is online guarantees internal consistency for each
individual SQLite file at its backup moment only; it does not provide a
cross-database transaction or point-in-time pairing with `storage.cache_dir`.
Store copies off-host with access controls: they contain tokens and potentially
sensitive audit data.

> **Warning:** SQLite backups (`cache.db` and `audit.db`) cover database metadata
> and indexes only. They do **not** include the plain-text transcript artifact
> directories under `storage.cache_dir` (default `./data/cache`, configurable in
> `config.jsonc`). Disaster recovery requires backing up and restoring that directory
> alongside the SQLite hot backups.

From the repository root:

```sh
# Default layout only (<data-dir>/cache/cache.db and <data-dir>/audit.db)
python scripts/ops/backup_sqlite.py --data-dir ./data --output-dir /srv/vta-backups --keep 30

# Explicit --db paths (required if config.jsonc customizes storage.cache_dir or storage.audit_db)
python scripts/ops/backup_sqlite.py --db /path/to/cache_dir/cache.db --db /path/to/audit.db --output-dir /srv/vta-backups --keep 30

python scripts/ops/backup_sqlite.py --verify-only /srv/vta-backups/cache-HASH-SEQ-TIMESTAMP.sqlite3
```

The script does **not** read `config.jsonc`. `--data-dir` only matches the default
directory layout (`<data-dir>/cache/cache.db` and `<data-dir>/audit.db`), and both
files must exist when `--db` is omitted. If `config.jsonc` customizes
`storage.cache_dir` (`cache.db` is stored at `<storage.cache_dir>/cache.db`) or
`storage.audit_db`, you must pass explicit
`--db <storage.cache_dir>/cache.db --db <audit_db_path>` arguments. Use explicit
`--db` arguments to back up a single database as well. Verification rejects
empty files and databases without user tables. Without `--keep`, no backups are
deleted. Both the filename stem (capped at 64 bytes to stay well below filesystem
name-length limits) and the 64-character SHA-256 path digest are computed from the
resolved source path, so symlink aliases share one retention set. Retention applies
separately per resolved source path, only to matching script-generated names, and
always preserves the newest backups by sequence, independent of clock and mtime.
Legacy timestamp-only backup names are not pruned. Failures
return a nonzero status.

Cron example (use absolute paths and an account with appropriate permissions;
replace `--data-dir` with explicit `--db <storage.cache_dir>/cache.db --db <audit_db_path>`
if `config.jsonc` overrides either path):

```cron
0 2 * * * cd /opt/VideoTranscriptAPI && /usr/bin/python3 scripts/ops/backup_sqlite.py --data-dir /opt/VideoTranscriptAPI/data --output-dir /srv/vta-backups --keep 30
```

Systemd example `/etc/systemd/system/vta-sqlite-backup.service` (replace `--data-dir`
with explicit `--db <storage.cache_dir>/cache.db --db <audit_db_path>` if
`config.jsonc` overrides either path):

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

## Pairing transcript files and databases

Running `backup_sqlite.py` online only guarantees internal consistency of each
individual SQLite file at its backup moment (including committed WAL). It does
**not** guarantee cross-database transaction consistency, nor does it guarantee
that a separately copied `storage.cache_dir` directory matches the same generation:
normal task reruns switch `files_loc` and immediately delete the old generation
directory, and background cleanup runs on a 24-hour per-process cycle rather than
a fixed calendar window.

There are only two actionable ways to obtain a paired recovery point:

1. **Stopped-service cold backup (recommended):** stop all application and worker
   processes that write to the databases or cache directory, run `backup_sqlite.py`
   and archive `storage.cache_dir` in the same batch, then restart the service.
2. **Same-volume atomic snapshot:** when `cache.db`, `audit.db`, and
   `storage.cache_dir` reside on the same volume supporting atomic snapshots
   (for example LVM, ZFS, Btrfs, or a consistency-grouped cloud volume snapshot),
   take a single snapshot that captures both database files, their `-wal` and
   `-shm` sidecars, and the transcript directory together, then export and verify
   backups from a writable temporary copy of that snapshot. Snapshots of an active
   volume are crash-consistent; validate pairing through regular restore drills.

Daily scheduled online database backups paired with an asynchronous directory sync
are **best-effort** only, not a strict point-in-time paired recovery point.

## Cold restore

> **Warning:** Restoring `cache.db` and `audit.db` alone does not restore
> plain-text transcript files. Back up and restore the transcript artifact
> directories under the configured `storage.cache_dir` together with the SQLite hot backups.

1. Stop all application processes accessing the databases. Preserve the existing
   database and its `-wal` and `-shm` files together for investigation.
2. Verify each chosen backup using `--verify-only`. Copy it to the corresponding
   database path, after moving the old database and sidecars out of that directory.
   Restore the matching transcript artifact directories to `storage.cache_dir` from
   your filesystem backup. Restore ownership and permissions for the application
   account.
3. Run `--verify-only` on each restored database, then start the application and
   check its health, expected records, and transcript files. Never replace an
   active database.
