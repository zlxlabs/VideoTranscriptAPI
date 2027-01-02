"""Unit and cross-boundary tests for scripts/lint/file_size_ratchet.py."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "lint" / "file_size_ratchet.py"
MAKEFILE_PATH = REPO_ROOT / "Makefile"
GATE_QUALITY_PATH = REPO_ROOT / "scripts" / "gate-quality"
MARKER = "FILE-SIZE-RATCHET-EXCEEDED"


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    for key in (
        "GITHUB_ACTIONS",
        "GITHUB_BASE_REF",
        "GITHUB_EVENT_NAME",
        "GITHUB_EVENT_PATH",
        "FILE_SIZE_RATCHET_BASE",
    ):
        env.pop(key, None)
    env["GIT_AUTHOR_NAME"] = "Test User"
    env["GIT_AUTHOR_EMAIL"] = "test@example.com"
    env["GIT_COMMITTER_NAME"] = "Test User"
    env["GIT_COMMITTER_EMAIL"] = "test@example.com"
    if extra:
        env.update(extra)
    return env


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=env or _clean_env(),
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path, branch: str = "main") -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", branch)
    _write_lines(repo / "README.md", 5)
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial commit")
    return repo


def _write_lines(path: Path, count: int, header: list[str] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    if header:
        lines.extend(header)
    remaining = max(0, count - len(lines))
    lines.extend(f"x_{i} = {i}" for i in range(remaining))
    path.write_text("\n".join(lines[:count]) + ("\n" if count > 0 else ""), encoding="utf-8")


def _run_ratchet(
    cwd: Path,
    args: list[str] | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *(args or [])],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=env if env is not None else _clean_env(),
        check=False,
    )


def _install_uv_stub(tmp_path: Path, log_path: Path) -> Path:
    bin_dir = tmp_path / "stub_bin"
    bin_dir.mkdir()
    uv_stub = bin_dir / "uv"
    uv_stub.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{log_path}"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    uv_stub.chmod(0o755)
    return bin_dir


def test_script_is_stdlib_ascii_and_has_no_private_paths() -> None:
    source = SCRIPT_PATH.read_text(encoding="ascii")
    tree = ast.parse(source, filename=str(SCRIPT_PATH))
    allowed = sys.stdlib_module_names | {"__future__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value.startswith("/") and node.value not in {"//", "/*"}:
                raise AssertionError(f"unexpected absolute path literal: {node.value!r}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                assert root in allowed, f"non-stdlib import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            assert node.module is not None
            root = node.module.split(".", 1)[0]
            assert root in allowed, f"non-stdlib import: {node.module}"


def test_current_repo_passes() -> None:
    proc = _run_ratchet(REPO_ROOT, ["--base", "HEAD"])
    assert proc.returncode == 0, proc.stderr
    assert "file-size-ratchet: OK" in proc.stdout
    assert proc.stdout.isascii()
    assert proc.stderr.isascii()


def test_new_production_file_boundary(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    target = repo / "src" / "new_module.py"

    _write_lines(target, 1200)
    ok_proc = _run_ratchet(repo)
    assert ok_proc.returncode == 0, ok_proc.stderr

    _write_lines(target, 1201)
    bad_proc = _run_ratchet(repo)
    assert bad_proc.returncode == 1
    assert MARKER in bad_proc.stderr
    assert "src/new_module.py" in bad_proc.stderr
    assert "1201" in bad_proc.stderr


def test_existing_large_production_file_growth_boundary(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    target = repo / "src" / "large.py"
    _write_lines(target, 1600)
    _git(repo, "add", "src/large.py")
    _git(repo, "commit", "-m", "add large prod file")

    _write_lines(target, 1720)
    ok_proc = _run_ratchet(repo)
    assert ok_proc.returncode == 0, ok_proc.stderr

    _write_lines(target, 1721)
    bad_proc = _run_ratchet(repo)
    assert bad_proc.returncode == 1
    assert MARKER in bad_proc.stderr
    assert "1600 to 1721" in bad_proc.stderr


def test_production_file_crossing_soft_limit_boundary(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    target = repo / "src" / "crossing.py"
    _write_lines(target, 1150)
    _git(repo, "add", "src/crossing.py")
    _git(repo, "commit", "-m", "add near-limit prod file")

    _write_lines(target, 1320)
    ok_proc = _run_ratchet(repo)
    assert ok_proc.returncode == 0, ok_proc.stderr

    _write_lines(target, 1321)
    bad_proc = _run_ratchet(repo)
    assert bad_proc.returncode == 1
    assert MARKER in bad_proc.stderr
    assert "1150 to 1321" in bad_proc.stderr


def test_test_file_soft_limit_and_growth_boundaries(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)

    new_test = repo / "tests" / "unit" / "test_new_big.py"
    _write_lines(new_test, 1500)
    assert _run_ratchet(repo).returncode == 0

    _write_lines(new_test, 1501)
    bad_new = _run_ratchet(repo)
    assert bad_new.returncode == 1
    assert MARKER in bad_new.stderr
    new_test.unlink()

    crossing_test = repo / "src" / "web" / "tests" / "app.test.js"
    _write_lines(crossing_test, 1450)
    _git(repo, "add", "src/web/tests/app.test.js")
    _git(repo, "commit", "-m", "add test file")

    _write_lines(crossing_test, 1750)
    assert _run_ratchet(repo).returncode == 0

    _write_lines(crossing_test, 1751)
    bad_cross = _run_ratchet(repo)
    assert bad_cross.returncode == 1
    assert MARKER in bad_cross.stderr
    assert "1450 to 1751" in bad_cross.stderr

    _write_lines(crossing_test, 1600)
    _git(repo, "add", "src/web/tests/app.test.js")
    _git(repo, "commit", "-m", "grow test file past soft limit")

    _write_lines(crossing_test, 1850)
    assert _run_ratchet(repo).returncode == 0

    _write_lines(crossing_test, 1851)
    bad_large = _run_ratchet(repo)
    assert bad_large.returncode == 1
    assert MARKER in bad_large.stderr
    assert "1600 to 1851" in bad_large.stderr


def test_exemptions_and_binary_and_deleted_and_non_ascii_paths(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    deleted = repo / "src" / "old_huge.py"
    _write_lines(deleted, 2000)
    _git(repo, "add", "src/old_huge.py")
    _git(repo, "commit", "-m", "add old huge file")

    deleted.unlink()
    _write_lines(repo / "tests" / "fixtures" / "huge.py", 2000)
    _write_lines(repo / "src" / "web" / "i18n" / "messages.js", 2000)
    _write_lines(repo / "docs" / "notes.md", 2000)
    _write_lines(repo / "data" / "dump.json", 2000)
    (repo / "src" / "binary_ext.py").write_bytes(b"\x00\xff\xfe\x80" * 500)

    ok_proc = _run_ratchet(repo)
    assert ok_proc.returncode == 0, ok_proc.stderr

    # Generated marker after the header window must not exempt the file.
    late_marker = repo / "src" / "late_marker.py"
    lines = [f"v_{i} = {i}" for i in range(1201)]
    lines[30] = "# @generated"
    late_marker.write_text("\n".join(lines) + "\n", encoding="utf-8")
    bad_late = _run_ratchet(repo)
    assert bad_late.returncode == 1
    assert "src/late_marker.py" in bad_late.stderr
    late_marker.unlink()

    # Non-ASCII filenames must work with -z and emit ASCII-only stderr.
    non_ascii = repo / "src" / "\u6a21\u5757.py"
    _write_lines(non_ascii, 1201)
    bad_utf8 = _run_ratchet(repo)
    assert bad_utf8.returncode == 1
    assert MARKER in bad_utf8.stderr
    assert bad_utf8.stderr.isascii()


def test_base_resolution_rules(tmp_path: Path) -> None:
    # 1. Explicit --base resolves and detects committed changes.
    repo = _init_repo(tmp_path)
    base_sha = _git(repo, "rev-parse", "HEAD")
    _write_lines(repo / "src" / "committed_big.py", 1201)
    _git(repo, "add", "src/committed_big.py")
    _git(repo, "commit", "-m", "add big file")

    bad_explicit = _run_ratchet(repo, ["--base", base_sha])
    assert bad_explicit.returncode == 1
    assert MARKER in bad_explicit.stderr

    # 2. GITHUB_ACTIONS pull_request requires refs/remotes/origin/<GITHUB_BASE_REF>.
    gh_pr_missing = _run_ratchet(
        repo,
        env=_clean_env(
            {
                "GITHUB_ACTIONS": "true",
                "GITHUB_EVENT_NAME": "pull_request",
                "GITHUB_BASE_REF": "main",
            }
        ),
    )
    assert gh_pr_missing.returncode == 1
    assert MARKER in gh_pr_missing.stderr
    assert "refs/remotes/origin/main" in gh_pr_missing.stderr

    _git(repo, "update-ref", "refs/remotes/origin/main", base_sha)
    gh_pr_present = _run_ratchet(
        repo,
        env=_clean_env(
            {
                "GITHUB_ACTIONS": "true",
                "GITHUB_EVENT_NAME": "pull_request",
                "GITHUB_BASE_REF": "main",
            }
        ),
    )
    assert gh_pr_present.returncode == 1
    assert "src/committed_big.py" in gh_pr_present.stderr

    # 3. GITHUB_ACTIONS push requires an event before commit.
    _git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    gh_push = _run_ratchet(
        repo,
        env=_clean_env(
            {
                "GITHUB_ACTIONS": "true",
                "GITHUB_EVENT_NAME": "push",
            }
        ),
    )
    assert gh_push.returncode == 1
    assert MARKER in gh_push.stderr
    assert "--base" in gh_push.stderr

    # 4. Local repo without origin/main or main fails loudly.
    no_main = tmp_path / "no_main"
    no_main.mkdir()
    _git(no_main, "init", "-b", "trunk")
    _write_lines(no_main / "README.md", 3)
    _git(no_main, "add", "README.md")
    _git(no_main, "commit", "-m", "init trunk")

    missing_local = _run_ratchet(no_main)
    assert missing_local.returncode == 1
    assert MARKER in missing_local.stderr
    assert "origin/main" in missing_local.stderr


def test_makefile_lint_executes_ratchet_and_forwards_base(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    base_sha = _git(repo, "rev-parse", "HEAD")
    shutil.copy2(MAKEFILE_PATH, repo / "Makefile")
    target_script = repo / "scripts" / "lint" / "file_size_ratchet.py"
    target_script.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(SCRIPT_PATH, target_script)

    log_path = tmp_path / "uv_make.log"
    bin_dir = _install_uv_stub(tmp_path, log_path)
    env = _clean_env({"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"})

    ok_proc = subprocess.run(
        ["make", "lint"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert ok_proc.returncode == 0, ok_proc.stderr
    assert "ruff check src tests --select F821" in log_path.read_text(encoding="utf-8")
    assert "file-size-ratchet: OK" in ok_proc.stdout

    _write_lines(repo / "src" / "too_big.py", 1201)
    _git(repo, "add", "src/too_big.py")
    _git(repo, "commit", "-m", "commit oversized file")

    bad_proc = subprocess.run(
        ["make", "lint"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        env=_clean_env(
            {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "FILE_SIZE_RATCHET_BASE": base_sha,
            }
        ),
        check=False,
    )
    assert bad_proc.returncode != 0
    assert MARKER in bad_proc.stderr
    assert "src/too_big.py" in bad_proc.stderr


def test_gate_quality_executes_ratchet_and_preserves_red_on_base(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    base_sha = _git(repo, "rev-parse", "HEAD")
    (repo / "config").mkdir(parents=True, exist_ok=True)
    (repo / "config" / "config.example.jsonc").write_text("{}\n", encoding="utf-8")
    gate_copy = repo / "scripts" / "gate-quality"
    target_script = repo / "scripts" / "lint" / "file_size_ratchet.py"
    target_script.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(GATE_QUALITY_PATH, gate_copy)
    gate_copy.chmod(0o755)
    shutil.copy2(SCRIPT_PATH, target_script)

    log_path = tmp_path / "uv_gate.log"
    bin_dir = _install_uv_stub(tmp_path, log_path)
    env = _clean_env({"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"})

    ok_proc = subprocess.run(
        ["bash", "scripts/gate-quality"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert ok_proc.returncode == 0, ok_proc.stderr
    assert "file-size-ratchet: OK" in ok_proc.stdout
    logged = log_path.read_text(encoding="utf-8")
    assert "ruff check src tests --select F821" in logged
    assert "pytest -q -n 4 --dist loadfile tests" in logged

    _write_lines(repo / "src" / "too_big.py", 1201)
    _git(repo, "add", "src/too_big.py")
    _git(repo, "commit", "-m", "commit oversized file")

    bad_proc = subprocess.run(
        ["bash", "scripts/gate-quality"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        env=_clean_env(
            {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "FILE_SIZE_RATCHET_BASE": base_sha,
            }
        ),
        check=False,
    )
    assert bad_proc.returncode == 1
    assert MARKER in bad_proc.stderr
    assert "src/too_big.py" in bad_proc.stderr

    # red-on-base mode must bypass the ratchet and keep its pytest contract.
    junit_path = tmp_path / "junit.xml"
    red_on_base = subprocess.run(
        ["bash", "scripts/gate-quality"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        env=_clean_env(
            {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "GATE_RED_ON_BASE_PYTEST_FILES": "tests/unit/test_example.py\n",
                "GATE_RED_ON_BASE_JUNIT": str(junit_path),
                "FILE_SIZE_RATCHET_BASE": base_sha,
            }
        ),
        check=False,
    )
    assert red_on_base.returncode == 0, red_on_base.stderr
    assert "mode=red_on_base" in red_on_base.stdout
    assert MARKER not in red_on_base.stderr


def test_diverged_branch_uses_merge_base(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    target = repo / "src" / "shared.py"
    _write_lines(target, 1600)
    _git(repo, "add", "src/shared.py")
    _git(repo, "commit", "-m", "add shared prod file")
    base_sha = _git(repo, "rev-parse", "HEAD")

    # Feature branch adds +121 lines over the common ancestor (must fail).
    _git(repo, "checkout", "-b", "feature")
    _write_lines(target, 1721)
    _git(repo, "add", "src/shared.py")
    _git(repo, "commit", "-m", "grow shared by 121 on feature")

    # Target branch advances with an even larger unrelated edit (must not offset feature).
    _git(repo, "checkout", "main")
    _write_lines(target, 1900)
    _git(repo, "add", "src/shared.py")
    _git(repo, "commit", "-m", "grow shared on main")
    _write_lines(repo / "src" / "main_only_new.py", 1500)
    _git(repo, "add", "src/main_only_new.py")
    _git(repo, "commit", "-m", "add unrelated big file on main")
    main_sha = _git(repo, "rev-parse", "HEAD")

    _git(repo, "checkout", "feature")
    bad_proc = _run_ratchet(repo)
    assert bad_proc.returncode == 1
    assert MARKER in bad_proc.stderr
    assert "1600 to 1721" in bad_proc.stderr
    assert "src/main_only_new.py" not in bad_proc.stderr

    # Explicit --base pointing at diverged main must also use merge-base.
    bad_explicit = _run_ratchet(repo, ["--base", main_sha])
    assert bad_explicit.returncode == 1
    assert "1600 to 1721" in bad_explicit.stderr
    assert "src/main_only_new.py" not in bad_explicit.stderr

    # Feature branch with +120 lines passes even though main diverged further.
    _write_lines(target, 1720)
    _git(repo, "add", "src/shared.py")
    _git(repo, "commit", "--amend", "-m", "grow shared by 120 on feature")
    ok_proc = _run_ratchet(repo)
    assert ok_proc.returncode == 0, ok_proc.stderr
    assert "merge-base(main,HEAD)" in ok_proc.stdout
    assert base_sha != main_sha


def test_diverged_unrelated_history_fails_closed(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "--orphan", "orphan-branch")
    _git(repo, "rm", "-rf", ".")
    _write_lines(repo / "README.md", 2)
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "unrelated root")

    proc = _run_ratchet(repo, ["--base", "main"])
    assert proc.returncode == 1
    assert MARKER in proc.stderr
    assert "merge-base" in proc.stderr


def test_push_event_uses_github_event_path_before_sha(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    before_sha = _git(repo, "rev-parse", "HEAD")

    # First commit adds an oversized file; second commit only touches a small file.
    _write_lines(repo / "src" / "earlier_big.py", 1201)
    _git(repo, "add", "src/earlier_big.py")
    _git(repo, "commit", "-m", "first commit with big file")

    _write_lines(repo / "src" / "later_small.py", 10)
    _git(repo, "add", "src/later_small.py")
    _git(repo, "commit", "-m", "second small commit")

    event_file = tmp_path / "push_event.json"
    event_file.write_text(json.dumps({"before": before_sha}), encoding="utf-8")

    # With GITHUB_EVENT_PATH.before, the earlier commit's violation is caught.
    bad_proc = _run_ratchet(
        repo,
        env=_clean_env(
            {
                "GITHUB_ACTIONS": "true",
                "GITHUB_EVENT_NAME": "push",
                "GITHUB_EVENT_PATH": str(event_file),
            }
        ),
    )
    assert bad_proc.returncode == 1
    assert MARKER in bad_proc.stderr
    assert "src/earlier_big.py" in bad_proc.stderr

    for payload in ({"before": "0" * 40}, {"before": "f" * 40}, {}, None):
        event_file.write_text(json.dumps(payload), encoding="utf-8")
        proc = _run_ratchet(repo, env=_clean_env({
            "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "push",
            "GITHUB_EVENT_PATH": str(event_file),
        }))
        assert proc.returncode == 1
        assert MARKER in proc.stderr
        assert "--base" in proc.stderr
    event_file.write_text("invalid json", encoding="utf-8")
    proc = _run_ratchet(repo, env=_clean_env({
        "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "push",
        "GITHUB_EVENT_PATH": str(event_file),
    }))
    assert proc.returncode == 1
    assert MARKER in proc.stderr


def test_generated_marker_only_matches_comment_lines(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)

    # Marker inside a source string literal must NOT exempt the file.
    string_marker = repo / "src" / "string_marker.py"
    _write_lines(string_marker, 1201, header=['TAG = "@generated"'])
    bad_proc = _run_ratchet(repo)
    assert bad_proc.returncode == 1
    assert MARKER in bad_proc.stderr
    assert "src/string_marker.py" in bad_proc.stderr
    string_marker.unlink()

    # Comment markers do not exempt oversized files.
    _write_lines(repo / "src" / "py_gen.py", 1500, header=["  # @generated"])
    _write_lines(repo / "src" / "js_gen.js", 1500, header=["// Code generated by tool"])
    _write_lines(repo / "src" / "css_gen.css", 1500, header=["/*", " * DO NOT EDIT", " */"])
    _write_lines(repo / "src" / "vue_gen.vue", 1500, header=["<!-- @generated -->"])
    _write_lines(repo / "src" / "dne.py", 1500, header=["# DO NOT EDIT"])
    bad = _run_ratchet(repo)
    assert bad.returncode == 1
    assert MARKER in bad.stderr
    for name in ("py_gen.py", "js_gen.js", "css_gen.css", "vue_gen.vue", "dne.py"):
        assert name in bad.stderr


def test_literal_pathspec_handles_glob_metacharacters(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    # Create an existing large file 'src/a.py' and a new file 'src/[a].py' and 'src/a*.py'.
    _write_lines(repo / "src" / "a.py", 1600)
    _git(repo, "add", "src/a.py")
    _git(repo, "commit", "-m", "add src/a.py")

    bracket_file = repo / "src" / "[a].py"
    _write_lines(bracket_file, 1201)
    bad_bracket = _run_ratchet(repo)
    assert bad_bracket.returncode == 1
    assert MARKER in bad_bracket.stderr
    assert "src/[a].py" in bad_bracket.stderr
    assert "new file" in bad_bracket.stderr
    bracket_file.unlink()

    # Also verify exact match when the glob-named file itself exists at base.
    _write_lines(repo / "src" / "b*.py", 1600)
    _write_lines(repo / "src" / "bx.py", 100)
    _git(repo, "add", "src/b*.py", "src/bx.py")
    _git(repo, "commit", "-m", "add literal star and sibling")

    _write_lines(repo / "src" / "b*.py", 1720)
    ok_star = _run_ratchet(repo)
    assert ok_star.returncode == 0, ok_star.stderr

    _write_lines(repo / "src" / "b*.py", 1721)
    bad_star = _run_ratchet(repo)
    assert bad_star.returncode == 1
    assert "src/b*.py" in bad_star.stderr
    assert "1600 to 1721" in bad_star.stderr


def test_pr_merge_commit_fails_when_remote_ref_missing(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-b", "pr-branch")
    _write_lines(repo / "src" / "pr_big.py", 1201)
    _git(repo, "add", "src/pr_big.py")
    _git(repo, "commit", "-m", "add big file on PR branch")

    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "pr-branch", "-m", "merge PR")

    env = _clean_env(
        {
            "GITHUB_ACTIONS": "true",
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_BASE_REF": "main",
        }
    )
    bad_proc = _run_ratchet(repo, env=env)
    assert bad_proc.returncode == 1
    assert MARKER in bad_proc.stderr
    assert "refs/remotes/origin/main" in bad_proc.stderr
    for event in ("pull_request", "pull_request_target"):
        missing = _run_ratchet(repo, env=_clean_env({
            "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": event,
        }))
        assert missing.returncode == 1
        assert MARKER in missing.stderr


def test_renamed_large_file_uses_old_path_baseline(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    old_file = repo / "src" / "legacy_big.py"
    _write_lines(old_file, 1600)
    _git(repo, "add", "src/legacy_big.py")
    _git(repo, "commit", "-m", "add legacy 1600-line file")

    new_file = repo / "src" / "renamed_big.py"
    _git(repo, "mv", "src/legacy_big.py", "src/renamed_big.py")
    _write_lines(new_file, 1610)
    ok_proc = _run_ratchet(repo)
    assert ok_proc.returncode == 0, ok_proc.stderr

    _write_lines(new_file, 1721)
    bad_proc = _run_ratchet(repo)
    assert bad_proc.returncode == 1
    assert MARKER in bad_proc.stderr
    assert "src/renamed_big.py" in bad_proc.stderr
    assert "1600 to 1721" in bad_proc.stderr
