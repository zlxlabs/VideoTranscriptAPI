#!/usr/bin/env python3
"""Create consistent, verified SQLite backups without stopping the application."""

import argparse
from contextlib import closing, contextmanager
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone


def verify(connection, path):
    if path.stat().st_size == 0:
        raise RuntimeError(f"Empty database: {path}")
    result = connection.execute("PRAGMA integrity_check").fetchall()
    if result != [("ok",)]:
        raise RuntimeError(f"integrity_check failed: {result}")
    count = connection.execute(
        "SELECT count(*) FROM sqlite_master WHERE type='table' AND substr(name, 1, 7) != 'sqlite_'"
    ).fetchone()[0]
    if not count:
        raise RuntimeError(f"Database has no user tables: {path}")


def open_readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


@contextmanager
def acquire_publish_lock(lock_path):
    try:
        import fcntl
    except ImportError as exc:
        raise RuntimeError(
            "Backup publication requires POSIX flock (fcntl); --verify-only works cross-platform."
        ) from exc
    with open(lock_path, "a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def backup(source, output, keep, prefix):
    pattern = re.compile(re.escape(prefix) + r"(\d{8,})-\d{8}T\d{12}Z\.sqlite3\Z")
    with acquire_publish_lock(output / f".{prefix}.lock"):
        fd, temporary = tempfile.mkstemp(prefix=f".{prefix}", suffix=".tmp", dir=output)
        os.close(fd)
        try:
            with closing(open_readonly(source)) as src, closing(sqlite3.connect(temporary)) as dst:
                src.backup(dst)
            with closing(open_readonly(Path(temporary))) as check:
                verify(check, Path(temporary))
            existing = [(int(match.group(1)), p) for p in output.iterdir()
                        if (match := pattern.fullmatch(p.name)) and p.is_file()]
            seq = max((number for number, _ in existing), default=0) + 1
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            destination = output / f"{prefix}{seq:08d}-{timestamp}.sqlite3"
            if destination.exists():
                raise FileExistsError(f"Backup already exists: {destination}")
            os.replace(temporary, destination)
            print(f"Backup created: {ascii(str(destination))}")
            if keep is not None:
                existing.sort(key=lambda item: item[0], reverse=True)
                for _, old in existing[keep - 1:]:
                    old.unlink()
                    print(f"Removed: {ascii(str(old))}")
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", action="append", type=Path)
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument(
        "--legacy-audit-db", type=Path, help="Include the configured legacy audit database before upgrading"
    )
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--keep", type=int)
    parser.add_argument("--verify-only", type=Path)
    args = parser.parse_args()
    if args.keep is not None and args.keep < 1:
        parser.error("--keep must be at least 1")
    if args.verify_only:
        with closing(open_readonly(args.verify_only)) as conn:
            verify(conn, args.verify_only)
        print(f"Integrity check passed: {ascii(str(args.verify_only))}")
        return
    if args.output_dir is None:
        parser.error("--output-dir is required for backups")
    sources = args.db
    if sources is None:
        sources = [args.data_dir / "cache" / "cache.db"]
        legacy = args.data_dir / "audit.db"
        if args.legacy_audit_db is None and legacy.is_file():
            sources.append(legacy)
    if args.legacy_audit_db is not None:
        sources.append(args.legacy_audit_db)
    for source in sources:
        if not source.is_file():
            raise FileNotFoundError(f"Database not found: {source}")
    targets = []
    seen_prefixes = {}
    for source in sources:
        resolved = source.resolve()
        stem_bytes = os.fsencode(resolved.stem)
        if len(stem_bytes) > 64:
            stem = stem_bytes[:64].decode("utf-8", "ignore") or "db"
        else:
            stem = resolved.stem
        digest = hashlib.sha256(os.fsencode(resolved)).hexdigest()
        prefix = f"{stem}-{digest}-"
        existing = seen_prefixes.get(prefix)
        if existing is not None and existing != resolved:
            raise ValueError(
                f"Backup prefix collision between {existing} and {resolved}: {prefix}"
            )
        seen_prefixes[prefix] = resolved
        targets.append((resolved, prefix))
    args.output_dir.mkdir(parents=True, exist_ok=True)
    for resolved, prefix in targets:
        backup(resolved, args.output_dir, args.keep, prefix)


if __name__ == "__main__":
    try:
        main()
    except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
        print(f"Error: {ascii(str(exc))}", file=sys.stderr)
        sys.exit(1)
