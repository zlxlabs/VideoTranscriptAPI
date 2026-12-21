"""Cross-boundary contract tests for .github/workflows/deploy.yml (#433, #437).

Parses the real deploy workflow YAML, validates timeout budget derivation,
verifies cleanup of temporary run-38834509231 SSH diagnostics without relaxing
host-key verification, and executes the real extracted remote scripts against
real `flock`, real `stat`, real loopback HTTP `/livez`, and a stub `docker` CLI.
"""

from __future__ import annotations

import http.server
import os
import re
import socketserver
import subprocess
import threading
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "deploy.yml"
ACR_REGISTRY = "crpi-0vsre5argteykh9m.cn-guangzhou.personal.cr.aliyuncs.com"
ACR_NAMESPACE = "zlx-personal"
IMAGE_NAME = "video-transcript-api"
CONTAINER_NAME = "video-transcript-api"
FULL_SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
SHORT_SHA = FULL_SHA[:12]
EXPECTED_SHA_REF = f"{ACR_REGISTRY}/{ACR_NAMESPACE}/{IMAGE_NAME}:{SHORT_SHA}"
GOOD_IMAGE_ID = "sha256:" + "a" * 64
OTHER_IMAGE_ID = "sha256:" + "b" * 64
THIRD_IMAGE_ID = "sha256:" + "c" * 64


def _load_workflow() -> dict:
    return yaml.safe_load(DEPLOY_WORKFLOW.read_text(encoding="utf-8"))


def _get_step(job: dict, *, step_id: str | None = None, name_contains: str | None = None) -> dict:
    for step in job.get("steps", []):
        if step_id is not None and step.get("id") == step_id:
            return step
        if name_contains is not None and name_contains in step.get("name", ""):
            return step
    raise AssertionError(f"Step not found: step_id={step_id!r}, name_contains={name_contains!r}")


def _extract_remote_script(run_script: str) -> str:
    match = re.search(r"<<'REMOTE'[^\n]*\n(.*?)\nREMOTE(?:\n|$)", run_script, re.DOTALL)
    assert match, "Could not extract <<'REMOTE' heredoc from workflow step"
    return match.group(1) + "\n"


def _make_stub_docker(tmp_path: Path, state_env: dict[str, str]) -> tuple[Path, Path]:
    """Create a stateful stub `docker` binary and return (bin_dir, log_path)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log_path = tmp_path / "docker_calls.log"
    state_dir = tmp_path / "stub_docker_state"
    state_dir.mkdir(exist_ok=True)

    for key, val in state_env.items():
        (state_dir / key).write_text(val, encoding="utf-8")

    stub_script = f"""#!/usr/bin/env bash
set -euo pipefail
LOG_FILE="{log_path}"
STATE_DIR="{state_dir}"
printf '%s\\n' "$*" >> "$LOG_FILE"

read_state() {{
  local k="$1"
  if [ -f "${{STATE_DIR}}/$k" ]; then
    cat "${{STATE_DIR}}/$k"
  fi
}}

if [ "$#" -ge 2 ] && [ "$1" = "image" ] && [ "$2" = "inspect" ]; then
  ref="${{@: -1}}"
  if [ "$ref" = "{EXPECTED_SHA_REF}" ]; then
    val="$(read_state sha_ref_id)"
    [ -n "$val" ] || exit 1
    printf '%s\\n' "$val"
    exit 0
  elif [ "$ref" = "{IMAGE_NAME}:latest" ]; then
    val="$(read_state latest_id)"
    [ -n "$val" ] || exit 1
    printf '%s\\n' "$val"
    exit 0
  fi
  exit 1
fi

if [ "$#" -ge 1 ] && [ "$1" = "inspect" ]; then
  target="${{@: -1}}"
  if [ "$target" = "{CONTAINER_NAME}" ]; then
    val="$(read_state container_image)"
    [ -n "$val" ] || exit 1
    switch_after="$(read_state switch_container_on_inspect)"
    if [ -n "$switch_after" ]; then
      printf '%s' "$switch_after" > "${{STATE_DIR}}/container_image"
      rm -f "${{STATE_DIR}}/switch_container_on_inspect"
    fi
    printf '%s\\n' "$val"
    exit 0
  elif [ "$target" = "{IMAGE_NAME}:latest" ]; then
    val="$(read_state latest_id)"
    [ -n "$val" ] || exit 1
    printf '%s\\n' "$val"
    exit 0
  elif [ "$target" = "{EXPECTED_SHA_REF}" ]; then
    val="$(read_state sha_ref_id)"
    [ -n "$val" ] || exit 1
    printf '%s\\n' "$val"
    exit 0
  fi
  exit 1
fi

if [ "$#" -ge 2 ] && [ "$1" = "images" ]; then
  exit 0
fi

if [ "$#" -ge 3 ] && [ "$1" = "exec" ] && [ "$2" = "{CONTAINER_NAME}" ]; then
  shift 2
  if [ "$1" = "test" ] && {{ [ "$2" = "-e" ] || [ "$2" = "-f" ]; }}; then
    lock_exists="$(read_state container_lock_exists)"
    [ "$lock_exists" = "1" ] || exit 1
    exit 0
  fi
  if [ "$1" = "stat" ]; then
    # Optional mid-way container switch simulation triggered during stat
    switch_to="$(read_state switch_container_on_stat)"
    if [ -n "$switch_to" ]; then
      printf '%s' "$switch_to" > "${{STATE_DIR}}/container_image"
    fi
    read_state container_inode
    exit 0
  fi
fi

if [ "$#" -eq 3 ] && [ "$1" = "tag" ]; then
  src="$2"
  dst="$3"
  if [ "$dst" = "{IMAGE_NAME}:latest" ]; then
    printf '%s' "$src" > "${{STATE_DIR}}/latest_id"
  fi
  exit 0
fi

if [ "$#" -ge 3 ] && [ "$1" = "compose" ] && [ "$2" = "up" ]; then
  latest="$(read_state latest_id)"
  printf '%s' "$latest" > "${{STATE_DIR}}/container_image"
  exit 0
fi

echo "unexpected stub docker call: $*" >&2
exit 2
"""
    docker_bin = bin_dir / "docker"
    docker_bin.write_text(stub_script, encoding="utf-8")
    docker_bin.chmod(0o755)
    return bin_dir, log_path


def _prepare_deploy_state(tmp_path: Path) -> tuple[Path, Path, str]:
    deploy_dir = tmp_path / "deploy"
    state_dir = deploy_dir / ".deploy-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_file = state_dir / "busy.lock"
    if not lock_file.exists():
        lock_file.write_text("", encoding="utf-8")
    inode = str(os.stat(lock_file).st_ino)
    return deploy_dir, lock_file, inode


def test_no_temporary_run_38834509231_diagnostics_and_strict_ssh_host_checking():
    """Temporary run-38834509231 ssh -v / keyscan diagnostics must be removed."""
    raw = DEPLOY_WORKFLOW.read_text(encoding="utf-8")
    assert "38834509231" not in raw
    assert "TEMP DIAGNOSTIC" not in raw
    assert "ssh-keyscan" not in raw
    assert "known_hosts entries:" not in raw
    assert "StrictHostKeyChecking=no" not in raw
    assert "UserKnownHostsFile=/dev/null" not in raw

    workflow = _load_workflow()
    for job_name in ("pre-flight", "verify-busy-lock-inode"):
        job = workflow["jobs"][job_name]
        for step in job["steps"]:
            run_text = step.get("run", "")
            for line in run_text.splitlines():
                if "SSH_OPTS=" in line:
                    assert not re.search(r"(^|\s)-v(\s|\"|$)", line), (
                        f"Verbose -v flag left in {job_name} SSH_OPTS: {line!r}"
                    )
                    assert "BatchMode=yes" in line
            if "Set up SSH" in step.get("name", ""):
                assert "known_hosts" in run_text


def test_rollback_timeout_budget_derived_and_strictly_within_job_timeout():
    """Sub-budgets must derive from a single total timeout, enforce verify timeout, and serialize deploys."""
    workflow = _load_workflow()
    concurrency = workflow.get("concurrency", {})
    assert concurrency.get("cancel-in-progress") is False
    group = concurrency.get("group", "")
    assert isinstance(group, str) and group and "${{" not in group

    job = workflow["jobs"]["verify-busy-lock-inode"]
    verify_step = _get_step(job, step_id="verify")
    assert verify_step.get("timeout-minutes") == 2, (
        "verify step must enforce timeout-minutes: 2 so it cannot starve Rollback"
    )

    timeout_minutes = job["timeout-minutes"]
    job_env = job.get("env", {})

    assert str(job_env.get("JOB_TIMEOUT_MINUTES")) == str(timeout_minutes), (
        "JOB_TIMEOUT_MINUTES in job.env must match job timeout-minutes"
    )

    required_keys = (
        "JOB_TIMEOUT_MINUTES",
        "VERIFY_STEP_BUDGET_SECONDS",
        "ROLLBACK_SSH_DOCKER_BUDGET_SECONDS",
        "ROLLBACK_PROBE_ATTEMPTS",
        "ROLLBACK_PROBE_CURL_TIMEOUT_SECONDS",
        "ROLLBACK_PROBE_INTERVAL_SECONDS",
        "ROLLBACK_HEADROOM_SECONDS",
    )
    for key in required_keys:
        assert key in job_env, f"Missing budget env var {key} in verify-busy-lock-inode"

    total_s = int(timeout_minutes) * 60
    verify_s = int(job_env["VERIFY_STEP_BUDGET_SECONDS"])
    assert verify_s >= int(verify_step["timeout-minutes"]) * 60
    rollback_ops_s = int(job_env["ROLLBACK_SSH_DOCKER_BUDGET_SECONDS"])
    probe_s = int(job_env["ROLLBACK_PROBE_ATTEMPTS"]) * (
        int(job_env["ROLLBACK_PROBE_CURL_TIMEOUT_SECONDS"])
        + int(job_env["ROLLBACK_PROBE_INTERVAL_SECONDS"])
    )
    headroom_s = int(job_env["ROLLBACK_HEADROOM_SECONDS"])
    derived_flock_s = total_s - verify_s - rollback_ops_s - probe_s - headroom_s

    assert derived_flock_s > 0
    assert headroom_s > 0
    assert verify_s + rollback_ops_s + derived_flock_s + probe_s < total_s

    rollback_step = _get_step(job, name_contains="Rollback")
    remote_script = _extract_remote_script(rollback_step["run"])
    assert "flock -w 600" not in remote_script, (
        "Rollback script must derive flock wait from total budget instead of hardcoding 600"
    )
    assert "JOB_TIMEOUT_MINUTES" in remote_script
    assert "flock -w " in remote_script


def _run_verify_script(
    tmp_path: Path,
    docker_state: dict[str, str],
    extra_env: dict[str, str] | None = None,
    extra_bin_setup: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    workflow = _load_workflow()
    verify_step = _get_step(workflow["jobs"]["verify-busy-lock-inode"], step_id="verify")
    remote_script = _extract_remote_script(verify_step["run"])

    deploy_dir, _, inode = _prepare_deploy_state(tmp_path)
    state = {"container_lock_exists": "1", "container_inode": inode, **docker_state}
    bin_dir, log_path = _make_stub_docker(tmp_path, state)
    if extra_bin_setup:
        for name, content in extra_bin_setup.items():
            tool_path = bin_dir / name
            tool_path.write_text(content, encoding="utf-8")
            tool_path.chmod(0o755)
    env = {
        "PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "DEPLOY_DIR": str(deploy_dir),
        "CONTAINER_NAME": CONTAINER_NAME,
        "IMAGE_NAME": IMAGE_NAME,
        "ACR_REGISTRY": ACR_REGISTRY,
        "ACR_NAMESPACE": ACR_NAMESPACE,
        "GIT_SHA": FULL_SHA,
        **(extra_env or {}),
    }
    proc = subprocess.run(
        ["bash", "-s"],
        input=remote_script,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    return proc, deploy_dir, log_path


def test_verify_writes_exact_sha_anchor_when_all_match(tmp_path: Path):
    """Exact ACR SHA tag + latest + running container + inode match writes anchor."""
    proc, deploy_dir, log_path = _run_verify_script(
        tmp_path,
        {
            "sha_ref_id": GOOD_IMAGE_ID,
            "latest_id": GOOD_IMAGE_ID,
            "container_image": GOOD_IMAGE_ID,
        },
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    calls = log_path.read_text(encoding="utf-8")
    assert EXPECTED_SHA_REF in calls, (
        f"verify script never inspected exact upstream SHA ref {EXPECTED_SHA_REF}:\n{calls}"
    )
    anchor_file = deploy_dir / ".deploy-state" / "last_verified_good"
    assert anchor_file.read_text(encoding="utf-8") == f"{GOOD_IMAGE_ID}\n"


def test_verify_fails_without_writing_anchor_when_sha_tag_missing(tmp_path: Path):
    """Missing exact ACR SHA tag must fail with deploy_anchor_sha_mismatch and not write anchor."""
    deploy_dir, _, _ = _prepare_deploy_state(tmp_path)
    anchor_file = deploy_dir / ".deploy-state" / "last_verified_good"
    anchor_file.write_text(f"{OTHER_IMAGE_ID}\n", encoding="utf-8")

    proc, _, _ = _run_verify_script(
        tmp_path,
        {
            "sha_ref_id": "",
            "latest_id": OTHER_IMAGE_ID,
            "container_image": OTHER_IMAGE_ID,
        },
    )
    assert proc.returncode != 0
    assert "deploy_anchor_sha_mismatch" in proc.stdout + proc.stderr
    assert "verify_rollback_eligible=true" not in proc.stdout
    assert anchor_file.read_text(encoding="utf-8") == f"{OTHER_IMAGE_ID}\n"


def test_verify_fails_without_writing_anchor_when_latest_mismatches_sha(tmp_path: Path):
    """When latest and running container match each other but not the SHA tag, fail without anchor update."""
    proc, deploy_dir, _ = _run_verify_script(
        tmp_path,
        {
            "sha_ref_id": GOOD_IMAGE_ID,
            "latest_id": OTHER_IMAGE_ID,
            "container_image": OTHER_IMAGE_ID,
        },
    )
    anchor_file = deploy_dir / ".deploy-state" / "last_verified_good"
    assert proc.returncode != 0
    assert "deploy_anchor_sha_mismatch" in proc.stdout + proc.stderr
    assert "verify_rollback_eligible=true" not in proc.stdout
    assert not anchor_file.exists()


def test_verify_fails_without_writing_anchor_when_container_switches_midway(tmp_path: Path):
    """If the running container changes mid-verify before anchor write, fail, do not write anchor, and revoke rollback."""
    proc, deploy_dir, _ = _run_verify_script(
        tmp_path,
        {
            "sha_ref_id": GOOD_IMAGE_ID,
            "latest_id": GOOD_IMAGE_ID,
            "container_image": GOOD_IMAGE_ID,
            "switch_container_on_stat": THIRD_IMAGE_ID,
        },
    )
    anchor_file = deploy_dir / ".deploy-state" / "last_verified_good"
    assert proc.returncode != 0
    assert "deploy_anchor_sha_mismatch" in proc.stdout + proc.stderr
    eligible_lines = [
        line for line in proc.stdout.splitlines() if line.startswith("verify_rollback_eligible=")
    ]
    assert not eligible_lines or eligible_lines[-1] == "verify_rollback_eligible=false"
    assert not anchor_file.exists()


def test_verify_anchor_write_serializes_under_deploy_anchor_lock_and_fails_on_contention(
    tmp_path: Path,
):
    """Anchor write must take deploy-anchor.lock and fail cleanly if lock is held."""
    deploy_dir, _, _ = _prepare_deploy_state(tmp_path)
    anchor_file = deploy_dir / ".deploy-state" / "last_verified_good"
    anchor_file.write_text(f"{OTHER_IMAGE_ID}\n", encoding="utf-8")
    anchor_lock = deploy_dir / ".deploy-state" / "deploy-anchor.lock"
    anchor_lock.write_text("", encoding="utf-8")

    locker = subprocess.Popen(
        ["bash", "-c", f'exec 9<"{anchor_lock}"; flock -x 9; echo LOCKED; sleep 4'],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert locker.stdout is not None
        assert locker.stdout.readline().strip() == "LOCKED"
        proc, _, _ = _run_verify_script(
            tmp_path,
            {
                "sha_ref_id": GOOD_IMAGE_ID,
                "latest_id": GOOD_IMAGE_ID,
                "container_image": GOOD_IMAGE_ID,
            },
            extra_env={"DEPLOY_ANCHOR_LOCK_TIMEOUT_SECONDS": "1"},
        )
    finally:
        locker.terminate()
        locker.wait(timeout=5)

    assert proc.returncode != 0
    assert "deploy_anchor_lock_failed" in proc.stdout + proc.stderr
    assert anchor_file.read_text(encoding="utf-8") == f"{OTHER_IMAGE_ID}\n"
    eligible_lines = [
        line for line in proc.stdout.splitlines() if line.startswith("verify_rollback_eligible=")
    ]
    assert not eligible_lines or eligible_lines[-1] == "verify_rollback_eligible=false"


def test_verify_stat_failure_after_identity_check_preserves_rollback_eligibility(
    tmp_path: Path,
):
    """If host `stat` fails under set -e after SHA identity passes, rollback_eligible=true and expected_sha_image still emit."""
    proc, deploy_dir, _ = _run_verify_script(
        tmp_path,
        {
            "sha_ref_id": GOOD_IMAGE_ID,
            "latest_id": GOOD_IMAGE_ID,
            "container_image": GOOD_IMAGE_ID,
        },
        extra_bin_setup={
            "stat": "#!/bin/sh\necho 'stat: simulated permission error' >&2\nexit 1\n"
        },
    )
    anchor_file = deploy_dir / ".deploy-state" / "last_verified_good"
    assert proc.returncode != 0
    assert not anchor_file.exists()
    eligible_lines = [
        line for line in proc.stdout.splitlines() if line.startswith("verify_rollback_eligible=")
    ]
    assert eligible_lines and eligible_lines[-1] == "verify_rollback_eligible=true"
    assert f"verify_expected_sha_image={GOOD_IMAGE_ID}" in proc.stdout.splitlines()


def test_rollback_gating_refuses_unrelated_container_and_allows_inode_failure(tmp_path: Path):
    """Rollback must require verified SHA identity (rollback_eligible=true + expected_sha_image) before invoking SSH."""
    workflow = _load_workflow()
    job = workflow["jobs"]["verify-busy-lock-inode"]
    rollback_step = _get_step(job, name_contains="Rollback")
    assert workflow["env"]["DEPLOY_HOST"] == "${{ vars.VTA_DEPLOY_HOST }}"
    assert workflow["jobs"]["gate"]["with"]["host"] == workflow["env"]["DEPLOY_HOST"]
    assert workflow["jobs"]["ship"]["with"]["host"] == workflow["env"]["DEPLOY_HOST"]
    assert "DEPLOY_HOST" not in job.get("env", {})
    assert "DEPLOY_HOST" not in rollback_step["env"]

    assert "steps.verify.outputs.rollback_eligible" in rollback_step["run"]
    assert (
        rollback_step["env"].get("EXPECTED_SHA_IMAGE")
        == "${{ steps.verify.outputs.expected_sha_image }}"
    )

    _, _, inode = _prepare_deploy_state(tmp_path)
    proc, _, _ = _run_verify_script(
        tmp_path,
        {
            "sha_ref_id": GOOD_IMAGE_ID,
            "latest_id": GOOD_IMAGE_ID,
            "container_image": GOOD_IMAGE_ID,
            "container_inode": str(int(inode) + 1),
        },
    )
    assert proc.returncode != 0
    assert "verify_rollback_eligible=true" in proc.stdout
    assert f"verify_expected_sha_image={GOOD_IMAGE_ID}" in proc.stdout

    # Execute runner-side rollback script with rollback_eligible=false and a failing ssh shim
    bin_dir = tmp_path / "ssh_shim_bin"
    bin_dir.mkdir(exist_ok=True)
    ssh_log = tmp_path / "ssh_invoked.log"
    ssh_shim = bin_dir / "ssh"
    ssh_shim.write_text(
        f'#!/bin/sh\necho "$*" >> "{ssh_log}"\nexit 99\n',
        encoding="utf-8",
    )
    ssh_shim.chmod(0o755)
    runner_script = (
        rollback_step["run"]
        .replace("${{ steps.verify.outcome }}", "failure")
        .replace("${{ steps.verify.outputs.rollback_eligible }}", "false")
        .replace("${{ steps.verify.outputs.expected_sha_image }}", "")
    )
    runner_env = {
        "PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "HOME": str(tmp_path),
        "SSH_USER": "deployuser",
        **{k: str(v) for k, v in job["env"].items()},
        **{k: str(v) for k, v in rollback_step["env"].items()},
        "EXPECTED_SHA_IMAGE": "",
        "DEPLOY_HOST": "fixture.invalid",
    }
    gate_proc = subprocess.run(
        ["bash", "-s"],
        input=runner_script,
        env=runner_env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert gate_proc.returncode == 0
    assert not ssh_log.exists(), "Rollback invoked SSH despite rollback_eligible=false"


def test_rollback_refuses_when_container_changes_after_verification_under_busy_lock(
    tmp_path: Path,
):
    """After acquiring busy.lock, Rollback must re-verify container .Image == EXPECTED_SHA_IMAGE before docker tag/compose up."""
    workflow = _load_workflow()
    job = workflow["jobs"]["verify-busy-lock-inode"]
    rollback_step = _get_step(job, name_contains="Rollback")
    remote_script = _extract_remote_script(rollback_step["run"])

    deploy_dir, _, inode = _prepare_deploy_state(tmp_path)
    (deploy_dir / ".deploy-state" / "last_verified_good").write_text(
        f"{GOOD_IMAGE_ID}\n", encoding="utf-8"
    )
    bin_dir, log_path = _make_stub_docker(
        tmp_path,
        {
            "sha_ref_id": OTHER_IMAGE_ID,
            "latest_id": OTHER_IMAGE_ID,
            "container_image": OTHER_IMAGE_ID,
            "switch_container_on_inspect": THIRD_IMAGE_ID,
            "container_lock_exists": "1",
            "container_inode": inode,
        },
    )
    env = {
        "PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "DEPLOY_DIR": str(deploy_dir),
        "CONTAINER_NAME": CONTAINER_NAME,
        "IMAGE_NAME": IMAGE_NAME,
        "EXPECTED_SHA_IMAGE": OTHER_IMAGE_ID,
        "JOB_TIMEOUT_MINUTES": "1",
        "VERIFY_STEP_BUDGET_SECONDS": "5",
        "ROLLBACK_SSH_DOCKER_BUDGET_SECONDS": "5",
        "ROLLBACK_DOCKER_TIMEOUT_SECONDS": "3",
        "ROLLBACK_PROBE_ATTEMPTS": "1",
        "ROLLBACK_PROBE_CURL_TIMEOUT_SECONDS": "1",
        "ROLLBACK_PROBE_INTERVAL_SECONDS": "1",
        "ROLLBACK_HEADROOM_SECONDS": "47",
        "ROLLBACK_HEALTHCHECK_URL": "http://127.0.0.1:1/livez",
    }
    proc = subprocess.run(
        ["bash", "-s"],
        input=remote_script,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode != 0
    assert "rollback_aborted_target_changed" in proc.stdout + proc.stderr
    calls = log_path.read_text(encoding="utf-8")
    assert "tag " not in calls
    assert "compose up" not in calls


def test_rollback_real_flock_busy_timeout_defers_without_docker_mutation(tmp_path: Path):
    """Held shared flock beyond derived rollback budget emits rollback_deferred_busy without touching docker."""
    workflow = _load_workflow()
    job = workflow["jobs"]["verify-busy-lock-inode"]
    rollback_step = _get_step(job, name_contains="Rollback")
    remote_script = _extract_remote_script(rollback_step["run"])

    deploy_dir, lock_file, inode = _prepare_deploy_state(tmp_path)
    (deploy_dir / ".deploy-state" / "last_verified_good").write_text(
        f"{GOOD_IMAGE_ID}\n", encoding="utf-8"
    )
    bin_dir, log_path = _make_stub_docker(
        tmp_path,
        {
            "sha_ref_id": OTHER_IMAGE_ID,
            "latest_id": OTHER_IMAGE_ID,
            "container_image": OTHER_IMAGE_ID,
            "container_lock_exists": "1",
            "container_inode": inode,
        },
    )

    # Hold real shared lock for 4s while derived flock wait = 60 - 5 - 5 - 2 - 47 = 1s
    locker = subprocess.Popen(
        ["bash", "-c", f'exec 9<"{lock_file}"; flock -s 9; echo LOCKED; sleep 4'],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert locker.stdout is not None
        assert locker.stdout.readline().strip() == "LOCKED"
        env = {
            "PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
            "DEPLOY_DIR": str(deploy_dir),
            "CONTAINER_NAME": CONTAINER_NAME,
            "IMAGE_NAME": IMAGE_NAME,
            "EXPECTED_SHA_IMAGE": OTHER_IMAGE_ID,
            "JOB_TIMEOUT_MINUTES": "1",
            "VERIFY_STEP_BUDGET_SECONDS": "5",
            "ROLLBACK_SSH_DOCKER_BUDGET_SECONDS": "5",
            "ROLLBACK_DOCKER_TIMEOUT_SECONDS": "3",
            "ROLLBACK_PROBE_ATTEMPTS": "1",
            "ROLLBACK_PROBE_CURL_TIMEOUT_SECONDS": "1",
            "ROLLBACK_PROBE_INTERVAL_SECONDS": "1",
            "ROLLBACK_HEADROOM_SECONDS": "47",
            "ROLLBACK_HEALTHCHECK_URL": "http://127.0.0.1:1/livez",
        }
        proc = subprocess.run(
            ["bash", "-s"],
            input=remote_script,
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
    finally:
        locker.terminate()
        locker.wait(timeout=5)

    assert proc.returncode != 0
    assert "rollback_deferred_busy" in proc.stdout + proc.stderr
    assert "after 1s wait" in proc.stdout + proc.stderr
    calls = log_path.read_text(encoding="utf-8")
    assert "tag " not in calls
    assert "compose up" not in calls


def test_rollback_real_flock_succeeds_after_lock_release_and_probes_livez(tmp_path: Path):
    """Rollback acquires real flock once released, retags/composes, and hits livez probe."""
    workflow = _load_workflow()
    job = workflow["jobs"]["verify-busy-lock-inode"]
    rollback_step = _get_step(job, name_contains="Rollback")
    remote_script = _extract_remote_script(rollback_step["run"])

    deploy_dir, lock_file, inode = _prepare_deploy_state(tmp_path)
    (deploy_dir / ".deploy-state" / "last_verified_good").write_text(
        f"{GOOD_IMAGE_ID}\n", encoding="utf-8"
    )
    bin_dir, log_path = _make_stub_docker(
        tmp_path,
        {
            "sha_ref_id": OTHER_IMAGE_ID,
            "latest_id": OTHER_IMAGE_ID,
            "container_image": OTHER_IMAGE_ID,
            "container_lock_exists": "1",
            "container_inode": inode,
        },
    )

    probe_hits: list[str] = []

    class _LivezHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            probe_hits.append(self.path)
            if len(probe_hits) == 1:
                self.send_response(503)
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, format, *args):  # noqa: A002
            pass

    class _ReuseAddrTCPServer(socketserver.TCPServer):
        allow_reuse_address = True

    server = _ReuseAddrTCPServer(("127.0.0.1", 0), _LivezHandler)
    port = server.server_address[1]
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    # Hold shared lock briefly (0.4s), then release; derived flock wait = 60 - 5 - 5 - 4 - 43 = 3s
    locker = subprocess.Popen(
        ["bash", "-c", f'exec 9<"{lock_file}"; flock -s 9; echo LOCKED; sleep 0.4'],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert locker.stdout is not None
        assert locker.stdout.readline().strip() == "LOCKED"
        env = {
            "PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
            "DEPLOY_DIR": str(deploy_dir),
            "CONTAINER_NAME": CONTAINER_NAME,
            "IMAGE_NAME": IMAGE_NAME,
            "EXPECTED_SHA_IMAGE": OTHER_IMAGE_ID,
            "JOB_TIMEOUT_MINUTES": "1",
            "VERIFY_STEP_BUDGET_SECONDS": "5",
            "ROLLBACK_SSH_DOCKER_BUDGET_SECONDS": "5",
            "ROLLBACK_DOCKER_TIMEOUT_SECONDS": "3",
            "ROLLBACK_PROBE_ATTEMPTS": "3",
            "ROLLBACK_PROBE_CURL_TIMEOUT_SECONDS": "1",
            "ROLLBACK_PROBE_INTERVAL_SECONDS": "1",
            "ROLLBACK_HEADROOM_SECONDS": "41",
            "ROLLBACK_HEALTHCHECK_URL": f"http://127.0.0.1:{port}/livez",
        }
        proc = subprocess.run(
            ["bash", "-s"],
            input=remote_script,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
    finally:
        locker.wait(timeout=5)
        server.shutdown()
        server.server_close()

    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert f"rollback ok: container redeployed on last good image {GOOD_IMAGE_ID}" in proc.stdout
    calls = log_path.read_text(encoding="utf-8")
    assert f"tag {GOOD_IMAGE_ID} {IMAGE_NAME}:latest" in calls
    assert "compose up -d" in calls
    assert probe_hits == ["/livez", "/livez"]
