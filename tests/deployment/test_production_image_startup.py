"""Contract tests for production Docker image startup (#432).

Ensures docker/Dockerfile builds only runtime dependencies during `docker build`
and launches the application directly via the prebuilt virtualenv Python binary
without invoking `uv sync` or `uv run` (without `--no-sync`) at container startup.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = REPO_ROOT / "docker" / "Dockerfile"
PYPROJECT = REPO_ROOT / "pyproject.toml"


def _parse_dockerfile_instructions(text: str) -> list[tuple[str, str]]:
    """Parse Dockerfile into logical (INSTRUCTION, argument) pairs."""
    instructions: list[tuple[str, str]] = []
    buffer = ""
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not buffer and (not stripped or stripped.startswith("#")):
            continue
        if stripped.endswith("\\"):
            buffer += raw_line.rstrip()[:-1] + " "
            continue
        logical = (buffer + raw_line).strip()
        buffer = ""
        if not logical or logical.startswith("#"):
            continue
        parts = logical.split(None, 1)
        instr = parts[0].upper()
        arg = parts[1].strip() if len(parts) > 1 else ""
        instructions.append((instr, arg))
    if buffer.strip():
        parts = buffer.strip().split(None, 1)
        instructions.append((parts[0].upper(), parts[1].strip() if len(parts) > 1 else ""))
    return instructions


def _extract_entrypoint_exec(instructions: list[tuple[str, str]]) -> list[str]:
    entrypoints = [arg for instr, arg in instructions if instr == "ENTRYPOINT"]
    assert entrypoints, "docker/Dockerfile must define ENTRYPOINT"
    last_ep = entrypoints[-1]
    assert last_ep.startswith("["), (
        f"ENTRYPOINT must use exec-form JSON array for direct signal delivery, got: {last_ep!r}"
    )
    parsed = json.loads(last_ep)
    assert isinstance(parsed, list) and all(isinstance(item, str) for item in parsed)
    return parsed


def test_dockerfile_entrypoint_uses_prebuilt_venv_without_runtime_uv_sync():
    """Production ENTRYPOINT must not run `uv sync` or unsuppressed `uv run`."""
    assert "pytest" in PYPROJECT.read_text(encoding="utf-8")
    instructions = _parse_dockerfile_instructions(DOCKERFILE.read_text(encoding="utf-8"))

    run_cmds = [arg for instr, arg in instructions if instr == "RUN"]
    assert any(
        "uv sync" in cmd and "--frozen" in cmd and "--no-dev" in cmd
        for cmd in run_cmds
    ), "Dockerfile build stage must run `uv sync --frozen --no-dev`"

    entrypoint = _extract_entrypoint_exec(instructions)
    assert entrypoint[0] != "uv" or "--no-sync" in entrypoint, (
        f"Dockerfile ENTRYPOINT {entrypoint!r} triggers runtime `uv sync` and "
        "attempts to install dev dependencies on container startup"
    )
    assert entrypoint == ["/app/.venv/bin/python", "main.py", "--start"], (
        f"Dockerfile ENTRYPOINT should execute the prebuilt /app/.venv/bin/python "
        f"directly so signals reach PID 1 without uv overhead; got {entrypoint!r}"
    )

    for instr, arg in instructions:
        if instr in {"ENTRYPOINT", "CMD"}:
            assert not re.search(r"\buv\s+sync\b", arg), (
                f"Runtime {instr} must never run uv sync: {arg!r}"
            )
            if re.search(r"\buv\s+run\b", arg):
                assert "--no-sync" in arg, (
                    f"Runtime {instr} invoking `uv run` must pass --no-sync: {arg!r}"
                )


def test_dockerfile_entrypoint_prefix_executes_offline_without_invoking_uv(tmp_path: Path):
    """Execute the Dockerfile ENTRYPOINT prefix offline with a failing `uv` shim."""
    instructions = _parse_dockerfile_instructions(DOCKERFILE.read_text(encoding="utf-8"))
    entrypoint = _extract_entrypoint_exec(instructions)

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    uv_log = tmp_path / "uv_invocations.log"
    uv_shim = fake_bin / "uv"
    uv_shim.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{uv_log}"\n'
        'echo "ERROR: runtime uv invocation forbidden in production container" >&2\n'
        "exit 99\n",
        encoding="utf-8",
    )
    uv_shim.chmod(0o755)

    executable = entrypoint[0]
    if executable == "/app/.venv/bin/python":
        local_venv_python = REPO_ROOT / ".venv" / "bin" / "python"
        assert local_venv_python.exists(), f"Missing local venv python at {local_venv_python}"
        executable = str(local_venv_python)

    cmd_args = [arg for arg in entrypoint[1:] if arg != "--start"]
    if "main.py" in cmd_args:
        cmd_args.append("--help")

    env = {
        "PATH": f"{fake_bin}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "UV_CACHE_DIR": str(tmp_path / "nonexistent-uv-cache"),
        "PIP_NO_INDEX": "1",
    }
    proc = subprocess.run(
        [executable, *cmd_args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert not uv_log.exists(), (
        f"Production entrypoint invoked `uv` at runtime: {uv_log.read_text(encoding='utf-8')}"
    )
    assert proc.returncode == 0, (
        f"Entrypoint offline check failed (rc={proc.returncode}):\n"
        f"stdout={proc.stdout}\nstderr={proc.stderr}"
    )
