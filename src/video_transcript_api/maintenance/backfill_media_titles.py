"""Preview or backfill legacy media titles without modifying local uploads."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from video_transcript_api.utils.metadata_text import (
    normalize_media_author,
    normalize_media_title,
)


SKIPPED_UNPRESERVED = "BACKFILL-SKIPPED-UNPRESERVED"


def _connect(path, *, read_only=False):
    if read_only:
        connection = sqlite3.connect(
            f"{Path(path).resolve().as_uri()}?mode=ro", uri=True
        )
    else:
        connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    return connection


def _table_report():
    return {
        "changed": 0,
        "by_platform": {},
        "skipped_unpreserved": 0,
        "changes": [],
        "skipped": [],
    }


def _record_change(report, row, key, title, author):
    report["changed"] += 1
    platform = row["platform"] or ""
    report["by_platform"][platform] = report["by_platform"].get(platform, 0) + 1
    report["changes"].append(
        {
            key: row[key],
            "platform": platform,
            "before_title": row["title"],
            "after_title": title,
            "before_author": row["author"],
            "after_author": author,
        }
    )


def _record_skip(report, task_id):
    report["skipped_unpreserved"] += 1
    report["skipped"].append({"task_id": task_id, "reason": SKIPPED_UNPRESERVED})


def _video_cache_changes(connection, *, write):
    report = _table_report()
    descriptions = {}
    rows = connection.execute(
        "SELECT id,platform,media_id,title,author,description "
        "FROM video_cache ORDER BY id"
    )
    for row in rows:
        cache_id = row["id"]
        description = row["description"] or ""
        descriptions[cache_id] = description
        if row["platform"] == "local_upload":
            continue
        title = row["title"] or ""
        author = row["author"] or ""
        normalized_title, normalized_description = normalize_media_title(
            title, description
        )
        normalized_author = normalize_media_author(author)
        if normalized_title == title and normalized_author == author:
            continue
        descriptions[cache_id] = normalized_description
        _record_change(report, row, "id", normalized_title, normalized_author)
        if write:
            connection.execute(
                "UPDATE video_cache SET description=? WHERE id=?",
                (normalized_description, cache_id),
            )
            connection.execute(
                "UPDATE video_cache SET title=?,author=? WHERE id=?",
                (normalized_title, normalized_author, cache_id),
            )
    return report, descriptions


def _matching_cache_ids(task, cache_connection):
    if task["cache_id"] is not None:
        rows = cache_connection.execute(
            "SELECT id FROM video_cache WHERE id=?", (task["cache_id"],)
        )
    else:
        rows = cache_connection.execute(
            "SELECT id FROM video_cache WHERE platform=? AND media_id=?",
            (task["platform"], task["media_id"]),
        )
    return [row["id"] for row in rows]


def _is_preserved(title, cache_ids, descriptions):
    return any(title in descriptions.get(cache_id, "") for cache_id in cache_ids)


def _task_status_changes(connection, descriptions, *, write):
    report = _table_report()
    rows = connection.execute(
        "SELECT task_id,platform,media_id,cache_id,title,author "
        "FROM task_status ORDER BY task_id"
    )
    for row in rows:
        if row["platform"] == "local_upload":
            continue
        title = row["title"] or ""
        author = row["author"] or ""
        normalized_title = normalize_media_title(title, "")[0]
        normalized_author = normalize_media_author(author)
        if normalized_title == title and normalized_author == author:
            continue
        cache_ids = _matching_cache_ids(row, connection)
        if not _is_preserved(title, cache_ids, descriptions):
            _record_skip(report, row["task_id"])
            continue
        _record_change(report, row, "task_id", normalized_title, normalized_author)
        if write:
            connection.execute(
                "UPDATE task_status SET title=?,author=? WHERE task_id=?",
                (normalized_title, normalized_author, row["task_id"]),
            )
    return report


def _audit_changes(cache_connection, audit_connection, descriptions, *, write):
    report = _table_report()
    rows = audit_connection.execute(
        "SELECT task_id,platform,title,author FROM task_audit_snapshots "
        "ORDER BY task_id"
    )
    for row in rows:
        if row["platform"] == "local_upload":
            continue
        title = row["title"] or ""
        author = row["author"] or ""
        normalized_title = normalize_media_title(title, "")[0]
        normalized_author = normalize_media_author(author)
        if normalized_title == title and normalized_author == author:
            continue
        task = cache_connection.execute(
            "SELECT platform,media_id,cache_id FROM task_status WHERE task_id=?",
            (row["task_id"],),
        ).fetchone()
        cache_ids = (
            _matching_cache_ids(task, cache_connection) if task is not None else []
        )
        if not _is_preserved(title, cache_ids, descriptions):
            _record_skip(report, row["task_id"])
            continue
        _record_change(report, row, "task_id", normalized_title, normalized_author)
        if write:
            audit_connection.execute(
                "UPDATE task_audit_snapshots SET title=?,author=? WHERE task_id=?",
                (normalized_title, normalized_author, row["task_id"]),
            )
    return report


def _combined_report(mode, video_cache, task_status, audit):
    tables = {
        "video_cache": video_cache,
        "task_status": task_status,
        "task_audit_snapshots": audit,
    }
    return {
        "mode": mode,
        "changed": sum(table["changed"] for table in tables.values()),
        "skipped_unpreserved": sum(
            table["skipped_unpreserved"] for table in tables.values()
        ),
        "tables": tables,
    }


def preview_backfill(cache_db, audit_db):
    """Return the complete backfill plan while opening both databases read-only."""
    with closing(_connect(cache_db, read_only=True)) as cache_connection:
        video_cache, descriptions = _video_cache_changes(
            cache_connection, write=False
        )
        task_status = _task_status_changes(
            cache_connection, descriptions, write=False
        )
        with closing(_connect(audit_db, read_only=True)) as audit_connection:
            audit = _audit_changes(
                cache_connection,
                audit_connection,
                descriptions,
                write=False,
            )
    return _combined_report("preview", video_cache, task_status, audit)


def _backup_database(source_path, destination_path):
    source_path = Path(source_path)
    destination_path = Path(destination_path)
    if destination_path.exists():
        raise FileExistsError(f"Backup destination already exists: {destination_path}")
    with closing(_connect(source_path, read_only=True)) as source:
        with closing(sqlite3.connect(destination_path)) as destination:
            source.backup(destination)


def apply_backfill(cache_db, audit_db, backup_dir, *, after_backup=None):
    """Back up both databases, then recompute all writes in fresh transactions.

    ``after_backup`` is the test seam for an application update racing the command.
    It runs only after both backups have completed and before either write transaction.
    """
    backup_dir = Path(backup_dir)
    backup_targets = (
        (cache_db, backup_dir / "cache.db"),
        (audit_db, backup_dir / "audit.db"),
    )
    for _source, destination in backup_targets:
        if destination.exists():
            raise FileExistsError(f"Backup destination already exists: {destination}")
    for source, destination in backup_targets:
        _backup_database(source, destination)
    if after_backup is not None:
        after_backup()

    with closing(_connect(cache_db)) as cache_connection:
        with cache_connection:
            cache_connection.execute("BEGIN IMMEDIATE")
            video_cache, descriptions = _video_cache_changes(
                cache_connection, write=True
            )
            task_status = _task_status_changes(
                cache_connection, descriptions, write=True
            )
        descriptions = {
            row["id"]: row["description"] or ""
            for row in cache_connection.execute(
                "SELECT id,description FROM video_cache"
            )
        }
        with closing(_connect(audit_db)) as audit_connection:
            with audit_connection:
                audit_connection.execute("BEGIN IMMEDIATE")
                audit = _audit_changes(
                    cache_connection,
                    audit_connection,
                    descriptions,
                    write=True,
                )
    return _combined_report("apply", video_cache, task_status, audit)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-db", type=Path, required=True)
    parser.add_argument("--audit-db", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--backup-dir", type=Path)
    args = parser.parse_args(argv)
    if args.apply and args.backup_dir is None:
        parser.error("--backup-dir is required with --apply")
    if args.backup_dir is not None and not args.backup_dir.is_dir():
        parser.error("Backup directory does not exist")
    if args.apply:
        report = apply_backfill(args.cache_db, args.audit_db, args.backup_dir)
    else:
        report = preview_backfill(args.cache_db, args.audit_db)
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
