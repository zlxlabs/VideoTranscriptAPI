# coding: utf-8

"""
scripts/gate-quality 的 red-on-base 子集模式契约测试 (gate-hub#2406)。

用 PATH 桩替换 uv:每次调用把 argv 记为 JSON 行,并模拟 pytest 落盘
junitxml、记录调用时 cwd 下 config/config.jsonc 是否在场。断言脚本
实际发出的命令序列、JUnit XML 落盘与退出码传播,不依赖真实 uv 与网络。
"""

import json
import os
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "gate-quality"

FAKE_UV_SOURCE = '''#!/usr/bin/env python3
import json
import os
import sys

argv = sys.argv[1:]
with open(os.environ["GATE_TEST_FAKE_UV_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(argv) + "\\n")
if argv and argv[0] == "run":
    rest = argv[1:]
    if rest and rest[0] == "--frozen":
        rest = rest[1:]
    if rest and rest[:3] == ["--with", "ruff", "ruff"]:
        sys.exit(int(os.environ.get("GATE_TEST_FAKE_RUFF_EXIT", "0")))
    if rest and rest[0] == "pytest":
        junit = ""
        for arg in rest[1:]:
            if arg.startswith("--junitxml="):
                junit = arg.split("=", 1)[1]
        with open(os.environ["GATE_TEST_FAKE_CWD_LOG"], "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "config_jsonc": os.path.exists(os.path.join("config", "config.jsonc")),
            }) + "\\n")
        if junit:
            parent = os.path.dirname(junit)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(junit, "w", encoding="utf-8") as fh:
                fh.write('<?xml version="1.0" encoding="utf-8"?>\\n'
                         '<testsuites><testsuite name="gate-quality-test" tests="1" '
                         'failures="0" errors="0"/></testsuites>\\n')
        sys.exit(int(os.environ.get("GATE_TEST_FAKE_PYTEST_EXIT", "0")))
sys.exit(0)
'''


FAKE_RATCHET_SOURCE = '''#!/usr/bin/env python3
import json
import os
import sys

argv = sys.argv[1:]
with open(os.environ["GATE_TEST_FAKE_RATCHET_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(argv) + "\\n")
sys.exit(int(os.environ.get("GATE_TEST_FAKE_RATCHET_EXIT", "0")))
'''


def _run_gate_quality(
    tmp_path,
    files_env=None,
    junit_env=None,
    pytest_exit=0,
    ruff_exit=0,
    ratchet_exit=0,
):
    """Run scripts/gate-quality in tmp_path with uv and file_size_ratchet stubs.

    Pre-populates config/config.example.jsonc and scripts/lint/file_size_ratchet.py
    and returns (proc, uv_calls, cwd_events, ratchet_calls).
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    shim = bin_dir / "uv"
    shim.write_text(FAKE_UV_SOURCE, encoding="utf-8")
    shim.chmod(0o755)
    ratchet_shim = tmp_path / "scripts" / "lint" / "file_size_ratchet.py"
    ratchet_shim.parent.mkdir(parents=True, exist_ok=True)
    ratchet_shim.write_text(FAKE_RATCHET_SOURCE, encoding="utf-8")
    ratchet_shim.chmod(0o755)
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "config.example.jsonc").write_text("{}", encoding="utf-8")
    uv_log = tmp_path / "uv-log.jsonl"
    cwd_log = tmp_path / "cwd-log.jsonl"
    ratchet_log = tmp_path / "ratchet-log.jsonl"
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env["GATE_TEST_FAKE_UV_LOG"] = str(uv_log)
    env["GATE_TEST_FAKE_CWD_LOG"] = str(cwd_log)
    env["GATE_TEST_FAKE_RATCHET_LOG"] = str(ratchet_log)
    env["GATE_TEST_FAKE_PYTEST_EXIT"] = str(pytest_exit)
    env["GATE_TEST_FAKE_RUFF_EXIT"] = str(ruff_exit)
    env["GATE_TEST_FAKE_RATCHET_EXIT"] = str(ratchet_exit)
    env.pop("GATE_RED_ON_BASE_PYTEST_FILES", None)
    env.pop("GATE_RED_ON_BASE_JUNIT", None)
    env.pop("FILE_SIZE_RATCHET_BASE", None)
    if files_env is not None:
        env["GATE_RED_ON_BASE_PYTEST_FILES"] = files_env
    if junit_env is not None:
        env["GATE_RED_ON_BASE_JUNIT"] = junit_env
    proc = subprocess.run(
        [str(SCRIPT)], cwd=tmp_path, env=env, capture_output=True, text=True,
    )
    calls = []
    if uv_log.exists():
        calls = [json.loads(line) for line in uv_log.read_text(encoding="utf-8").splitlines()]
    cwd_events = []
    if cwd_log.exists():
        cwd_events = [json.loads(line) for line in cwd_log.read_text(encoding="utf-8").splitlines()]
    ratchet_calls = []
    if ratchet_log.exists():
        ratchet_calls = [json.loads(line) for line in ratchet_log.read_text(encoding="utf-8").splitlines()]
    return proc, calls, cwd_events, ratchet_calls


def test_red_on_base_runs_only_selected_files_with_junitxml(tmp_path):
    """子集模式:只跑指定文件,JUnit XML 落盘,config.jsonc 临时在场且退出清理。"""
    junit = tmp_path / "out" / "junit.xml"
    proc, calls, cwd_events, ratchet_calls = _run_gate_quality(
        tmp_path,
        files_env="tests/test_a.py\ntests/sub/test_b.py\n",
        junit_env=str(junit),
    )
    assert proc.returncode == 0, proc.stderr
    assert calls == [
        ["sync", "--frozen"],
        ["run", "--frozen", "pytest", "-q", f"--junitxml={junit}", "--",
         "tests/test_a.py", "tests/sub/test_b.py"],
    ]
    assert ratchet_calls == []
    ET.parse(junit)
    assert "gate-quality: mode=red_on_base selected=2 tests=tests/test_a.py tests/sub/test_b.py" in proc.stdout
    assert cwd_events == [{"config_jsonc": True}]
    assert not (tmp_path / "config" / "config.jsonc").exists()


def test_red_on_base_propagates_pytest_failure_and_keeps_junit(tmp_path):
    """子集失败:pytest 非零退出码原样传播,JUnit XML 仍保留供对照。"""
    junit = tmp_path / "junit.xml"
    proc, calls, _, ratchet_calls = _run_gate_quality(
        tmp_path,
        files_env="tests/test_x.py\n",
        junit_env=str(junit),
        pytest_exit=1,
    )
    assert proc.returncode == 1
    assert calls == [
        ["sync", "--frozen"],
        ["run", "--frozen", "pytest", "-q", f"--junitxml={junit}", "--", "tests/test_x.py"],
    ]
    assert ratchet_calls == []
    ET.parse(junit)


@pytest.mark.parametrize(
    ("files_env", "junit_env"),
    [
        ("", "SET"),  # 类1: 空文件列表
        ("\n  \n", "SET"),  # 类1: 纯空白行同样判空
        ("/abs/test_a.py\n", "SET"),  # 类2: pytest 文件为绝对路径
        ("tests/../test_a.py\n", "SET"),  # 类3: pytest 文件含 ..
        ("tests/test_a.py\n", None),  # 类4: JUnit 路径未设置
        ("tests/test_a.py\n", ""),  # 类5: JUnit 路径为空串
        ("tests/test_a.py\n", "relative/junit.xml"),  # 类6: JUnit 路径非绝对
    ],
)
def test_red_on_base_rejects_invalid_input(tmp_path, files_env, junit_env):
    """6 类非法输入一律 fail-loud:stderr 带统一前缀,退出 2,不落任何产物。"""
    junit = tmp_path / "out" / "junit.xml"
    if junit_env == "SET":
        junit_env = str(junit)
    proc, calls, _, ratchet_calls = _run_gate_quality(tmp_path, files_env=files_env, junit_env=junit_env)
    assert proc.returncode == 2
    assert "gate-quality: red_on_base input invalid:" in proc.stderr
    assert calls == [["sync", "--frozen"]]
    assert ratchet_calls == []
    assert not junit.exists()
    assert not (tmp_path / "config" / "config.jsonc").exists()


def test_normal_mode_without_red_on_base_env_matches_make_test(tmp_path):
    """常规模式:等价 make lint + make test,config.jsonc 临时补齐并在退出时清理。"""
    proc, calls, cwd_events, ratchet_calls = _run_gate_quality(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert calls == [
        ["sync", "--frozen"],
        ["run", "--with", "ruff", "ruff", "check", "src", "tests", "--select", "F821"],
        ["run", "--frozen", "pytest", "-q", "-n", "4", "--dist", "loadfile", "tests"],
    ]
    assert ratchet_calls == [[]]
    assert cwd_events == [{"config_jsonc": True}]
    assert not (tmp_path / "config" / "config.jsonc").exists()


def test_normal_mode_fails_fast_when_lint_fails(tmp_path):
    """Normal mode: ruff failure exits non-zero immediately without running pytest."""
    proc, calls, cwd_events, ratchet_calls = _run_gate_quality(tmp_path, ruff_exit=1)
    assert proc.returncode == 1
    assert calls == [
        ["sync", "--frozen"],
        ["run", "--with", "ruff", "ruff", "check", "src", "tests", "--select", "F821"],
    ]
    assert ratchet_calls == []
    assert cwd_events == []
    assert not (tmp_path / "config" / "config.jsonc").exists()


def test_normal_mode_fails_fast_when_ratchet_fails(tmp_path):
    """Normal mode: file-size-ratchet failure exits non-zero immediately without running pytest."""
    proc, calls, cwd_events, ratchet_calls = _run_gate_quality(tmp_path, ratchet_exit=1)
    assert proc.returncode == 1
    assert calls == [
        ["sync", "--frozen"],
        ["run", "--with", "ruff", "ruff", "check", "src", "tests", "--select", "F821"],
    ]
    assert ratchet_calls == [[]]
    assert cwd_events == []
    assert not (tmp_path / "config" / "config.jsonc").exists()


def test_normal_mode_preserves_preexisting_config(tmp_path):
    """已存在 config.jsonc 时脚本不得覆盖或删除。"""
    config_dir = tmp_path / "config"
    config_dir.mkdir(exist_ok=True)
    config = config_dir / "config.jsonc"
    config.write_text('{"pre": true}', encoding="utf-8")
    proc, calls, cwd_events, ratchet_calls = _run_gate_quality(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert calls == [
        ["sync", "--frozen"],
        ["run", "--with", "ruff", "ruff", "check", "src", "tests", "--select", "F821"],
        ["run", "--frozen", "pytest", "-q", "-n", "4", "--dist", "loadfile", "tests"],
    ]
    assert ratchet_calls == [[]]
    assert cwd_events == [{"config_jsonc": True}]
    assert config.read_text(encoding="utf-8") == '{"pre": true}'
