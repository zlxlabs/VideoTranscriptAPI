"""Deployment credential jobs must use the production GitHub Environment."""

from pathlib import Path
import re

import yaml


DEPLOY_WORKFLOW = (
    Path(__file__).resolve().parents[2] / ".github" / "workflows" / "deploy.yml"
)
DEPLOYMENT_CREDENTIALS = {
    "SSH_DEPLOY_KEY",
    "KNOWN_HOSTS",
    "ACR_USERNAME",
    "ACR_PASSWORD",
}
CREDENTIAL_REFERENCE = re.compile(
    r"secrets\.({})\b".format("|".join(sorted(DEPLOYMENT_CREDENTIALS)))
)


def _string_values(value):
    if isinstance(value, dict):
        for key, nested_value in value.items():
            yield from _string_values(key)
            yield from _string_values(nested_value)
    elif isinstance(value, list):
        for nested_value in value:
            yield from _string_values(nested_value)
    elif isinstance(value, str):
        yield value


def test_release_train_workflow_contract():
    workflow = yaml.safe_load(DEPLOY_WORKFLOW.read_text(encoding="utf-8"))
    triggers = workflow.get("on", workflow.get(True))
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert triggers["schedule"] == [{"cron": "0 2,14 * * *"}]
    assert workflow["concurrency"] == {
        "group": "video-transcript-api-deploy", "cancel-in-progress": False
    }
    assert workflow["permissions"]["contents"] == "read"
    assert workflow["permissions"]["actions"] == "read"
    assert workflow["env"]["SSH_USER"] == "${{ vars.VTA_DEPLOY_SSH_USER }}"
    assert workflow["env"]["DEPLOY_HOST"] == "${{ vars.VTA_DEPLOY_HOST }}"
    jobs = workflow["jobs"]
    gate = jobs["gate"]
    assert gate["uses"] == "zlxlabs/ci-templates/.github/workflows/release-train-gate.yml@main"
    assert gate["with"] == {
        "environment": "production", "verify_workflow": "quality-main.yml",
        "branch": "main", "host": "${{ vars.VTA_DEPLOY_HOST }}",
        "ssh_user": "${{ vars.VTA_DEPLOY_SSH_USER }}",
        "deploy_dir": "/opt/media/VideoTranscriptAPI", "runner": "self",
        "ci_templates_ref": "main",
        "force_deploy": "${{ github.event_name == 'workflow_dispatch' }}",
    }
    assert gate["secrets"] == {
        name: f"${{{{ secrets.{name} }}}}"
        for name in ("SSH_DEPLOY_KEY", "KNOWN_HOSTS", "TS_AUTHKEY")
    }
    for name, needs in (("pre-flight", "gate"), ("ship", ["gate", "pre-flight"]),
                        ("verify-busy-lock-inode", ["gate", "ship"])):
        assert jobs[name]["needs"] == needs
        assert jobs[name]["if"] == "${{ needs.gate.outputs.should_deploy == 'true' }}"
    ship = jobs["ship"]
    assert ship["uses"] == "zlxlabs/ci-templates/.github/workflows/build-deploy.yml@main"
    assert ship["with"]["ci_templates_ref"] == "main"
    assert ship["with"]["ssh_user"] == "${{ vars.VTA_DEPLOY_SSH_USER }}"
    assert ship["with"]["host"] == "${{ vars.VTA_DEPLOY_HOST }}"
    for name in ("pre-flight", "verify-busy-lock-inode"):
        job = jobs[name]
        assert "DEPLOY_HOST" not in job.get("env", {})
        ssh_steps = [step for step in job["steps"] if '"${SSH_USER}@${DEPLOY_HOST}"' in step.get("run", "")]
        assert len(ssh_steps) == (1 if name == "pre-flight" else 2)
        for step in ssh_steps:
            assert "DEPLOY_HOST" not in step.get("env", {})
            assert '[[ "$DEPLOY_HOST" =~ ^[A-Za-z0-9._-]+$ ]]' in step["run"]
    target = "${{ needs.gate.outputs.target_sha }}"
    assert ship["with"]["deploy_sha"] == target
    verify = next(step for step in jobs["verify-busy-lock-inode"]["steps"] if step.get("id") == "verify")
    assert verify["env"]["GIT_SHA"] == target


def test_jobs_reading_deployment_credentials_use_production_environment():
    workflow = yaml.safe_load(DEPLOY_WORKFLOW.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]

    credential_jobs = {
        job_name: {
            credential
            for value in _string_values(job)
            for credential in CREDENTIAL_REFERENCE.findall(value)
        }
        for job_name, job in jobs.items()
    }
    credential_jobs = {
        job_name: credentials
        for job_name, credentials in credential_jobs.items()
        if credentials
    }

    assert credential_jobs, "workflow has no deployment credential references"
    unbound_jobs = {}
    for job_name, credentials in credential_jobs.items():
        job = jobs[job_name]
        bound_environment = (
            job.get("with", {}).get("environment")
            if "uses" in job
            else job.get("environment")
        )
        if bound_environment != "production":
            unbound_jobs[job_name] = credentials

    assert not unbound_jobs, (
        "jobs reading deployment credentials must bind the production Environment: "
        f"{unbound_jobs}"
    )
