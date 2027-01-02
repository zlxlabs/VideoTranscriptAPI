#!/usr/bin/env python3
"""Self-contained single-file size ratchet for VideoTranscriptAPI.

Checks modified and untracked code files against a resolved git base commit:
- Production code files: soft limit 1200 lines, max growth over soft limit +120.
- Test code files: soft limit 1500 lines, max growth over soft limit +250.

Only Python standard library modules are used, and all output is ASCII English.
"""

from __future__ import annotations

import argparse
import fnmatch
import os
from pathlib import Path
import subprocess
import sys

MARKER = "FILE-SIZE-RATCHET-EXCEEDED"

CODE_EXTENSIONS = frozenset(
    {
        ".py",
        ".sh",
        ".bash",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".vue",
        ".svelte",
        ".css",
    }
)

EXCLUDED_DIRS = frozenset(
    {
        "node_modules",
        "dist",
        "build",
        ".venv",
        "venv",
        "vendor",
        "migrations",
        "locales",
        "i18n",
        "fixtures",
        "snapshots",
    }
)

GENERATED_HEADER_LINES = 20
GENERATED_MARKERS = (
    "@generated",
    "Code generated",
    "DO NOT EDIT",
)

TEST_DIR_NAMES = frozenset(
    {
        "tests",
        "test",
        "__tests__",
        "spec",
        "specs",
        "e2e",
    }
)

TEST_FILE_PATTERNS = (
    "test_*.py",
    "*_test.py",
    "conftest.py",
    "*.test.*",
    "*.spec.*",
    "test_*.sh",
    "*_test.sh",
)

PROD_SOFT_LIMIT = 1200
PROD_MAX_GROWTH = 120
TEST_SOFT_LIMIT = 1500
TEST_MAX_GROWTH = 250


class RatchetError(RuntimeError):
    """Raised when the ratchet cannot run reliably (fail-closed)."""


def ascii_safe(value: str) -> str:
    return value.encode("ascii", errors="backslashreplace").decode("ascii")


def run_git(repo_root: Path, args: list[str]) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise RatchetError(f"failed to invoke git: {ascii_safe(str(exc))}") from exc


def find_repo_root(start_dir: Path) -> Path:
    proc = run_git(start_dir, ["rev-parse", "--show-toplevel"])
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RatchetError(f"not a git repository: {ascii_safe(err)}")
    raw_root = proc.stdout.strip()
    if not raw_root:
        raise RatchetError("git rev-parse --show-toplevel returned empty output")
    return Path(raw_root.decode("utf-8", errors="surrogateescape"))


def resolve_commit(repo_root: Path, rev: str) -> str | None:
    proc = run_git(
        repo_root,
        ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}"],
    )
    if proc.returncode != 0:
        return None
    sha = proc.stdout.decode("utf-8", errors="replace").strip()
    return sha or None


def resolve_base_commit(repo_root: Path, explicit_base: str | None) -> tuple[str, str]:
    if explicit_base is not None:
        base_input = explicit_base.strip()
        if not base_input:
            raise RatchetError("explicit --base value is empty")
        sha = resolve_commit(repo_root, base_input)
        if sha is None:
            raise RatchetError(f"cannot resolve explicit --base '{ascii_safe(base_input)}'")
        return sha, base_input

    if os.environ.get("GITHUB_ACTIONS") == "true":
        gh_base_ref = os.environ.get("GITHUB_BASE_REF", "").strip()
        if gh_base_ref:
            ref = f"refs/remotes/origin/{gh_base_ref}"
            sha = resolve_commit(repo_root, ref)
            if sha is None:
                raise RatchetError(
                    f"cannot resolve GitHub Actions base ref '{ascii_safe(ref)}'"
                )
            return sha, ref

        if os.environ.get("GITHUB_EVENT_NAME") == "push":
            sha = resolve_commit(repo_root, "HEAD^1")
            if sha is not None:
                return sha, "HEAD^1"

    for candidate in ("origin/main", "main"):
        sha = resolve_commit(repo_root, candidate)
        if sha is not None:
            return sha, candidate

    raise RatchetError("cannot resolve base commit (tried origin/main, main)")


def collect_changed_paths(repo_root: Path, base_sha: str) -> list[str]:
    seen: set[str] = set()

    diff_proc = run_git(
        repo_root,
        ["diff", "--name-only", "-z", "--diff-filter=d", "--end-of-options", base_sha],
    )
    if diff_proc.returncode != 0:
        err = diff_proc.stderr.decode("utf-8", errors="replace").strip()
        raise RatchetError(
            f"git diff failed against '{ascii_safe(base_sha)}': {ascii_safe(err)}"
        )
    for raw in diff_proc.stdout.split(b"\x00"):
        if raw:
            seen.add(raw.decode("utf-8", errors="surrogateescape"))

    untracked_proc = run_git(
        repo_root,
        ["ls-files", "--others", "--exclude-standard", "-z", "--end-of-options"],
    )
    if untracked_proc.returncode != 0:
        err = untracked_proc.stderr.decode("utf-8", errors="replace").strip()
        raise RatchetError(f"git ls-files failed: {ascii_safe(err)}")
    for raw in untracked_proc.stdout.split(b"\x00"):
        if raw:
            seen.add(raw.decode("utf-8", errors="surrogateescape"))

    return sorted(seen)


def read_base_blob(repo_root: Path, base_sha: str, rel_path: str) -> bytes | None:
    tree_proc = run_git(
        repo_root,
        ["ls-tree", "-z", "--end-of-options", base_sha, "--", rel_path],
    )
    if tree_proc.returncode != 0:
        err = tree_proc.stderr.decode("utf-8", errors="replace").strip()
        raise RatchetError(
            f"git ls-tree failed for '{ascii_safe(rel_path)}': {ascii_safe(err)}"
        )
    entries = [entry for entry in tree_proc.stdout.split(b"\x00") if entry]
    if not entries:
        return None
    meta = entries[0].split(b"\t", 1)[0].split()
    if len(meta) < 3 or meta[1] != b"blob":
        return None
    oid = meta[2].decode("ascii", errors="strict")

    blob_proc = run_git(repo_root, ["cat-file", "--end-of-options", "blob", oid])
    if blob_proc.returncode != 0:
        err = blob_proc.stderr.decode("utf-8", errors="replace").strip()
        raise RatchetError(
            f"git cat-file failed for '{ascii_safe(rel_path)}': {ascii_safe(err)}"
        )
    return blob_proc.stdout


def is_excluded_path(rel_path: str) -> bool:
    path = Path(rel_path)
    if any(part in EXCLUDED_DIRS for part in path.parts[:-1]):
        return True
    return path.suffix.lower() not in CODE_EXTENSIONS


def is_test_file(rel_path: str) -> bool:
    path = Path(rel_path)
    if any(part in TEST_DIR_NAMES for part in path.parts[:-1]):
        return True
    name = path.name.lower()
    return any(fnmatch.fnmatch(name, pattern) for pattern in TEST_FILE_PATTERNS)


def is_binary(data: bytes) -> bool:
    return b"\x00" in data


def is_generated(data: bytes) -> bool:
    normalized = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    header_bytes = b"\n".join(
        normalized.split(b"\n", GENERATED_HEADER_LINES)[:GENERATED_HEADER_LINES]
    )
    header_text = header_bytes.decode("utf-8", errors="replace")
    return any(marker in header_text for marker in GENERATED_MARKERS)


def count_lines(data: bytes) -> int:
    if not data:
        return 0
    normalized = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    lines = normalized.count(b"\n")
    if not normalized.endswith(b"\n"):
        lines += 1
    return lines


def check_file(
    rel_path: str,
    old_lines: int | None,
    new_lines: int,
) -> str | None:
    test_file = is_test_file(rel_path)
    kind = "test" if test_file else "prod"
    soft_limit = TEST_SOFT_LIMIT if test_file else PROD_SOFT_LIMIT
    max_growth = TEST_MAX_GROWTH if test_file else PROD_MAX_GROWTH
    safe_path = ascii_safe(rel_path)

    if old_lines is None:
        if new_lines > soft_limit:
            return (
                f"{MARKER}: {safe_path} ({kind}) new file has {new_lines} lines "
                f"(limit {soft_limit})"
            )
        return None

    baseline = max(old_lines, soft_limit)
    growth = new_lines - baseline
    if growth > max_growth:
        return (
            f"{MARKER}: {safe_path} ({kind}) grew from {old_lines} to {new_lines} lines "
            f"(soft limit {soft_limit}, over-limit growth {growth} > +{max_growth})"
        )
    return None


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Enforce single-file line-count ratchet against a git base commit."
    )
    parser.add_argument(
        "--base",
        default=None,
        help="Explicit git commit/ref to compare against (never runs git fetch).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_args(argv)
        repo_root = find_repo_root(Path.cwd())
        base_sha, base_label = resolve_base_commit(repo_root, args.base)
        changed_paths = collect_changed_paths(repo_root, base_sha)

        checked = 0
        violations: list[str] = []

        for rel_path in changed_paths:
            if is_excluded_path(rel_path):
                continue

            full_path = repo_root / rel_path
            if full_path.is_symlink() or not full_path.is_file():
                continue

            try:
                new_data = full_path.read_bytes()
            except OSError as exc:
                raise RatchetError(
                    f"failed to read '{ascii_safe(rel_path)}': {ascii_safe(str(exc))}"
                ) from exc

            if is_binary(new_data) or is_generated(new_data):
                continue

            old_data = read_base_blob(repo_root, base_sha, rel_path)
            if old_data is None or is_binary(old_data):
                old_lines = None
            else:
                old_lines = count_lines(old_data)

            new_lines = count_lines(new_data)
            checked += 1

            violation = check_file(rel_path, old_lines, new_lines)
            if violation is not None:
                violations.append(violation)

        if violations:
            for line in violations:
                print(line, file=sys.stderr)
            return 1

        print(f"file-size-ratchet: OK (checked={checked} base={ascii_safe(base_label)})")
        return 0
    except RatchetError as exc:
        print(f"{MARKER}: error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
