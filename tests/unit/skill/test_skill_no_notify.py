import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace


_SKILL_SCRIPT = (
    Path(__file__).resolve().parents[3] / "skill" / "scripts" / "videotranscript.py"
)


class _Response:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def getcode(self):
        return 200

    def read(self):
        return json.dumps(
            {"code": 202, "data": {"task_id": "task-fixture", "view_token": "view-fixture"}}
        ).encode()


def test_submit_no_notify_sends_none_without_environment_webhooks(monkeypatch):
    spec = importlib.util.spec_from_file_location("skill_no_notify", _SKILL_SCRIPT)
    skill = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(skill)
    monkeypatch.setenv("VIDEO_TRANSCRIPT_API_BASE_URL", "http://skill-test.invalid")
    monkeypatch.setenv("VIDEO_TRANSCRIPT_API_TOKEN", "fixture-token")
    monkeypatch.setenv("VIDEO_TRANSCRIPT_API_WECHAT_WEBHOOK", "fixture-wechat")
    monkeypatch.setenv("VIDEO_TRANSCRIPT_API_FEISHU_WEBHOOK", "fixture-feishu")
    sent = []

    def fake_urlopen(request, timeout):
        sent.append((request, timeout))
        return _Response()

    monkeypatch.setattr(skill.urlrequest, "urlopen", fake_urlopen)
    args = skill._build_parser().parse_args(
        ["submit", "https://example.invalid/video", "--no-notify", "--format", "json"]
    )

    assert skill.cmd_submit(args) == 0
    request, _timeout = sent[0]
    payload = json.loads(request.data.decode("utf-8"))
    assert payload == {"url": "https://example.invalid/video", "notify": "none"}
    assert "wechat_webhook" not in payload
    assert "feishu_webhook" not in payload


def _load_fresh_skill():
    spec = importlib.util.spec_from_file_location("skill_submit_env", _SKILL_SCRIPT)
    skill = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(skill)
    return skill


def _capture_submit_payload(monkeypatch, argv, *, fake_home: Path):
    skill = _load_fresh_skill()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(
        skill.os.path,
        "expanduser",
        lambda p: str(fake_home) + p[1:] if p.startswith("~") else p,
    )
    sent = []

    def fake_urlopen(request, timeout):
        sent.append((request, timeout))
        return _Response()

    monkeypatch.setattr(skill.urlrequest, "urlopen", fake_urlopen)
    rc = skill.main(["submit", "https://fixture.invalid/video", "--format", "json", *argv])
    assert rc == 0
    assert len(sent) == 1
    req, _ = sent[0]
    return json.loads(req.data.decode("utf-8"))


def test_submit_bare_shell_env_file_and_precedence_contract(monkeypatch, tmp_path):
    """Five-way webhook precedence from bare shell (.hermes/.env) through --no-notify."""
    for key in (
        "VIDEO_TRANSCRIPT_API_BASE_URL",
        "VIDEO_TRANSCRIPT_API_TOKEN",
        "VIDEO_TRANSCRIPT_API_WECHAT_WEBHOOK",
        "VIDEO_TRANSCRIPT_API_FEISHU_WEBHOOK",
        "VIDEO_TRANSCRIPT_API_PUBLIC_URL",
    ):
        monkeypatch.delenv(key, raising=False)

    # 1. Missing config files + no webhook env -> only url
    empty_home = tmp_path / "empty_home"
    empty_home.mkdir()
    monkeypatch.setenv("VIDEO_TRANSCRIPT_API_BASE_URL", "http://fixture.invalid")
    monkeypatch.setenv("VIDEO_TRANSCRIPT_API_TOKEN", "fixture-token")
    payload_missing = _capture_submit_payload(monkeypatch, [], fake_home=empty_home)
    assert payload_missing == {"url": "https://fixture.invalid/video"}

    # 2. Bare shell (nothing in process env; defaults only in ~/.hermes/.env)
    hermes_home = tmp_path / "hermes_home"
    hermes_dir = hermes_home / ".hermes"
    hermes_dir.mkdir(parents=True)
    (hermes_dir / ".env").write_text(
        "\n".join(
            [
                "VIDEO_TRANSCRIPT_API_BASE_URL=http://fixture.invalid",
                "VIDEO_TRANSCRIPT_API_TOKEN=hermes-token",
                "VIDEO_TRANSCRIPT_API_WECHAT_WEBHOOK=https://fixture.invalid/hermes-wechat",
                "VIDEO_TRANSCRIPT_API_FEISHU_WEBHOOK=https://fixture.invalid/hermes-feishu",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("VIDEO_TRANSCRIPT_API_BASE_URL", raising=False)
    monkeypatch.delenv("VIDEO_TRANSCRIPT_API_TOKEN", raising=False)
    payload_bare = _capture_submit_payload(monkeypatch, [], fake_home=hermes_home)
    assert payload_bare == {
        "url": "https://fixture.invalid/video",
        "wechat_webhook": "https://fixture.invalid/hermes-wechat",
        "feishu_webhook": "https://fixture.invalid/hermes-feishu",
    }

    # 3. Process env > config file
    monkeypatch.setenv(
        "VIDEO_TRANSCRIPT_API_WECHAT_WEBHOOK", "https://fixture.invalid/proc-wechat"
    )
    payload_proc = _capture_submit_payload(monkeypatch, [], fake_home=hermes_home)
    assert payload_proc["wechat_webhook"] == "https://fixture.invalid/proc-wechat"
    assert payload_proc["feishu_webhook"] == "https://fixture.invalid/hermes-feishu"

    # 4. Explicit CLI args > process env & config file
    payload_cli = _capture_submit_payload(
        monkeypatch,
        [
            "--webhook",
            "https://fixture.invalid/cli-wechat",
            "--feishu-webhook",
            "https://fixture.invalid/cli-feishu",
        ],
        fake_home=hermes_home,
    )
    assert payload_cli["wechat_webhook"] == "https://fixture.invalid/cli-wechat"
    assert payload_cli["feishu_webhook"] == "https://fixture.invalid/cli-feishu"

    # 5. --no-notify has highest priority over CLI args, process env, and .env
    payload_no_notify = _capture_submit_payload(
        monkeypatch,
        [
            "--webhook",
            "https://fixture.invalid/cli-wechat",
            "--feishu-webhook",
            "https://fixture.invalid/cli-feishu",
            "--no-notify",
        ],
        fake_home=hermes_home,
    )
    assert payload_no_notify == {
        "url": "https://fixture.invalid/video",
        "notify": "none",
    }
