# SQLite online backups

The script uses SQLite's online backup API, including committed WAL data, and checks
`PRAGMA integrity_check` before publishing each backup. A persistent per-source
advisory lock (`.<prefix>.lock`, retained after unlock to avoid inode races)
serializes the full single-database flow: snapshot, verify, sequence assignment,
atomic `os.replace` publication, and retention pruning. All writers must cooperate
with this lock in a local directory on a platform supporting POSIX `flock` and
atomic rename; `--verify-only` has no `fcntl` dependency and works cross-platform.
Running while the service is online guarantees internal consistency of `cache.db`,
including its task, cache, and audit tables, at the backup moment. It does not
provide a point-in-time pairing with the transcript files.
Store copies off-host with access controls: they contain tokens and potentially
sensitive audit data.

> **Warning:** SQLite backups cover database metadata and indexes only. They do
> **not** include the plain-text transcript artifact
> directories under `storage.cache_dir` (default `./data/cache`, configurable in
> `config.jsonc`). Disaster recovery requires backing up and restoring that directory
> alongside the SQLite hot backups.

From the repository root:

```sh
# Default layout (<data-dir>/cache/cache.db)
python scripts/ops/backup_sqlite.py --data-dir ./data --output-dir /srv/vta-backups --keep 30

# Explicit path if config.jsonc customizes storage.cache_dir
python scripts/ops/backup_sqlite.py --db /path/to/cache_dir/cache.db --output-dir /srv/vta-backups --keep 30

python scripts/ops/backup_sqlite.py --verify-only /srv/vta-backups/cache-HASH-SEQ-TIMESTAMP.sqlite3
```

The script does **not** read `config.jsonc`. `--data-dir` requires only
`<data-dir>/cache/cache.db`; it also copies `<data-dir>/audit.db` if present and
no `--legacy-audit-db` is supplied. If `config.jsonc` customizes
`storage.cache_dir`, use `--db <storage.cache_dir>/cache.db`.
Verification rejects empty files and databases without user tables. Without
`--keep`, no backups are
deleted. Both the filename stem (capped at 64 bytes to stay well below filesystem
name-length limits) and the 64-character SHA-256 path digest are computed from the
resolved source path, so symlink aliases share one retention set. Retention applies
separately per resolved source path, only to matching script-generated names, and
always preserves the newest backups by sequence, independent of clock and mtime.
Legacy timestamp-only backup names are not pruned. Failures
return a nonzero status.

### Upgrading from split databases

Stop the old application and back up both databases before the first start of
this version. Audit logs, task snapshots, and LLM usage now live in `cache.db`.
`storage.audit_db` identifies only the legacy import source; the previous default
was `data/audit.db`. The import reads committed SQLite data, including any WAL,
and records completion in `cache.db`. Do not point an older writer at the same
files during migration.

If the old `config.jsonc` set a custom `storage.audit_db`, pass that exact file
as `--legacy-audit-db` so the backup includes the migration source, not an
unrelated `data/audit.db`. The option works with `--data-dir` or explicit `--db`;
a missing explicit source fails the backup. With an explicit `--db`, include the
legacy path explicitly even if it used the old default.

```sh
python scripts/ops/backup_sqlite.py --db /path/to/cache_dir/cache.db \
  --legacy-audit-db /path/to/old-audit.sqlite3 --output-dir /srv/vta-backups
```

Keep the original `audit.db` as a read-only backup until you have verified the
import. The service does not update or delete it. A normal restore of a
post-migration `cache.db` does not require the legacy `audit.db`. For a
pre-migration restore, restore both matching databases before starting this
version so the legacy data can be imported.

Cron example (use absolute paths and an account with appropriate permissions;
replace `--data-dir` with explicit `--db <storage.cache_dir>/cache.db`
if `config.jsonc` overrides the cache directory):

```cron
0 2 * * * cd /opt/VideoTranscriptAPI && /usr/bin/python3 scripts/ops/backup_sqlite.py --data-dir /opt/VideoTranscriptAPI/data --output-dir /srv/vta-backups --keep 30
```

Systemd example `/etc/systemd/system/vta-sqlite-backup.service` (replace `--data-dir`
with explicit `--db <storage.cache_dir>/cache.db` if the cache directory is customized):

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

Running `backup_sqlite.py` online does **not** guarantee that a separately copied
`storage.cache_dir` directory matches the same generation:
normal task reruns switch `files_loc` and immediately delete the old generation
directory, and background cleanup runs on a 24-hour per-process cycle rather than
a fixed calendar window.

Consistency has three tiers. Only the first is a strict paired recovery point.

1. **Stopped-service cold backup — the only strict paired recovery point.**
   Stop every application and worker process that writes the databases or
   `storage.cache_dir`, and confirm those processes have exited. In that same
   quiescent batch, run `backup_sqlite.py` and archive the `storage.cache_dir`
   tree, or take the volume snapshot only after the writers have stopped.
   Then restart the service.
2. **Active-volume atomic snapshot — crash-consistent only, not a strict
   paired recovery point.** Taking an LVM, ZFS, Btrfs, or cloud snapshot of a
   live volume that holds `cache.db`, its `-wal` and `-shm`
   sidecars, and `storage.cache_dir` captures one filesystem instant. It does
   **not** mean in-flight application operations have finished (writing a new
   generation, updating `video_cache`, or deleting an old generation). Do not
   treat that snapshot as a strict application-level paired restore point. Use
   it only to shorten downtime, and only together with restore drills and
   manual checks. Export and verify from a writable temporary copy.
3. **Online SQLite hot backup plus asynchronous directory sync — best-effort.**
   `backup_sqlite.py` keeps each SQLite file internally consistent and nothing
   more. A later copy of `storage.cache_dir` may not be the same generation as
   the database backup. This is not a point-in-time paired recovery point.

## Cold restore

> **Warning:** Restoring `cache.db` alone does not restore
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
