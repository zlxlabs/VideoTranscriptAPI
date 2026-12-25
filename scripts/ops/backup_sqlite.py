#!/usr/bin/env python3
"""Create consistent, verified SQLite backups without stopping the application."""

import argparse
import errno
from contextlib import closing
import hashlib
import os
from pathlib import Path
import re
import shutil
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


def backup(source, output, keep, prefix):
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    destination = output / f"{prefix}{timestamp}.sqlite3"
    fd, temporary = tempfile.mkstemp(prefix=f".{prefix}", suffix=".tmp", dir=output)
    os.close(fd)
    try:
        with closing(open_readonly(source)) as src, closing(sqlite3.connect(temporary)) as dst:
            src.backup(dst)
        with closing(open_readonly(Path(temporary))) as check:
            verify(check, Path(temporary))
        try:
            os.link(temporary, destination)
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS, errno.EXDEV):
                raise
            dest_fd = os.open(
                destination,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0),
                0o600,
            )
            try:
                with os.fdopen(dest_fd, "wb") as dst, open(temporary, "rb") as src_file:
                    shutil.copyfileobj(src_file, dst)
                    dst.flush()
                    os.fsync(dst.fileno())
            except BaseException:
                try:
                    os.unlink(destination)
                except OSError:
                    pass
                raise
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    print(f"Backup created: {ascii(str(destination))}")
    if keep is not None:
        pattern = re.compile(re.escape(prefix) + r"\d{8}T\d{12}Z\.sqlite3\Z")
        existing = [
            p
            for p in output.iterdir()
            if pattern.fullmatch(p.name) and p.is_file() and p.name != destination.name
        ]
        existing.sort(key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
        for old in existing[keep - 1:]:
            old.unlink()
            print(f"Removed: {ascii(str(old))}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", action="append", type=Path)
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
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
    sources = args.db if args.db is not None else [args.data_dir / "cache" / "cache.db", args.data_dir / "audit.db"]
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
