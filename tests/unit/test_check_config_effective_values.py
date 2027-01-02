"""#147: ``main.py --check-config`` 输出 9 个白名单 LLM 参数的生效值与来源。

背景：#147 记录了「分段阈值有三套取值」（dataclass 默认 / from_dict 字面量 /
示例推荐值 / 生产实测值），注释当契约已经骗不到人。本模块锁的是
``--check-config`` 末行 JSON 的**行为**：

1. 输出恰好 9 个白名单键，每个带 ``value`` + ``source``；
2. ``value`` 与真实解析器 ``LLMConfig.from_dict`` 的取值逐字段相等
   （不允许第二套手算默认值）；
3. ``source`` 复刻 ``from_dict`` 的真实分支——裸 ``dict.get(key, default)``
   的 8 个键「键存在即 config」：显式 ``null`` 也算 config 且 value 原样为
   ``null``；``structured_fallback_strategy`` 走真值派生，命中派生分支才标
   ``derived``；
4. 凭据 sentinel（api_key / base_url / webhook / token）不出现在 stdout/stderr；
5. 进程边界由真实 subprocess + 真实 stdout JSON 冒烟锁定，值/来源矩阵在进程内
   直调真实 load_and_validate_config 与 main.py._llm_effective_values。
"""

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from video_transcript_api.api.context import ConfigError, load_and_validate_config
from video_transcript_api.llm.core.config import LLMConfig


PROJECT_ROOT = Path(__file__).resolve().parents[2]
MAIN_PY = PROJECT_ROOT / "main.py"


def _load_main_module():
    spec = importlib.util.spec_from_file_location("vta_main_check_config", MAIN_PY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_MAIN_MODULE = _load_main_module()

# 白名单 9 项，顺序按 from_dict 里的分组，不为凑数增删。
WHITELIST_FIELDS = (
    "enable_threshold",
    "segment_size",
    "max_segment_size",
    "min_chunk_length",
    "max_chunk_length",
    "preferred_chunk_length",
    "calibration_concurrent_limit",
    "structured_calibration_for_plain",
    "structured_fallback_strategy",
)

# 裸 dict.get(key, default) 的 8 项：键存在（含显式 null）即为 config。
PLAIN_GET_FIELDS = WHITELIST_FIELDS[:-1]

SENTINEL_API_KEY = "SENTINEL-LLM-API-KEY-4f1c9a"
SENTINEL_BASE_URL = "http://127.0.0.1:1/SENTINEL-BASE-URL-4f1c9a/v1"
SENTINEL_WEBHOOK = "SENTINEL-WECOM-WEBHOOK-4f1c9a"
SENTINEL_TIKHUB_KEY = "SENTINEL-TIKHUB-KEY-4f1c9a"
SENTINEL_AUTH_TOKEN = "SENTINEL-API-AUTH-TOKEN-4f1c9a"


def _base_config(tmp_path: Path) -> dict:
    """最小可通过校验的配置。storage/log 路径全部落在 tmp_path，避免任何
    真实运行期目录/日志被写；base_url 指向关闭端口，任何误发的请求都会失败
    而不是打到外部。"""
    return {
        "api": {
            "host": "127.0.0.1",
            "port": 8000,
            "auth_token": SENTINEL_AUTH_TOKEN,
        },
        "concurrent": {"max_workers": 1, "queue_size": 2, "llm_max_workers": 1},
        "storage": {
            "cache_dir": str(tmp_path / "cache"),
            "workspace_dir": str(tmp_path / "workspace"),
            "temp_dir": str(tmp_path / "temp"),
            "audit_db": str(tmp_path / "audit.db"),
        },
        "web": {"base_url": "http://localhost:8000"},
        "llm": {
            "api_key": SENTINEL_API_KEY,
            "base_url": SENTINEL_BASE_URL,
            "calibrate_model": "calibrate-model",
            "summary_model": "summary-model",
        },
        "wechat": {"webhook": SENTINEL_WEBHOOK},
        "tikhub": {"enabled": False, "api_key": SENTINEL_TIKHUB_KEY},
        "log": {"file": str(tmp_path / "app.log")},
    }


def test_startup_config_rejects_legacy_funasr_section(tmp_path):
    config = _base_config(tmp_path)
    config["funasr"] = {"server_url": "ws://localhost:8767"}
    path = tmp_path / "config.jsonc"
    path.write_text(json.dumps(config), encoding="utf-8")

    with pytest.raises(ConfigError, match=r"funasr\.server_url.*funasr_spk_server"):
        load_and_validate_config(path)


@pytest.mark.parametrize("send_terms", [True, False, "true", 1, None])
def test_startup_config_requires_boolean_funasr_send_terms(tmp_path, send_terms):
    config = _base_config(tmp_path)
    config["funasr_spk_server"] = {"send_terms": send_terms}
    path = tmp_path / "config.jsonc"
    path.write_text(json.dumps(config), encoding="utf-8")

    if isinstance(send_terms, bool):
        assert load_and_validate_config(path)["funasr_spk_server"]["send_terms"] is send_terms
    else:
        with pytest.raises(ConfigError, match=r"funasr_spk_server\.send_terms must be a boolean"):
            load_and_validate_config(path)


def _clean_env(tmp_path: Path) -> dict:
    """无会话身份的最小环境：不给任何 PI_LEAD_SESSION / 代理变量，
    并隔离 VTAPI_USERS_JSON 避免读取仓库根目录真实 config/users.json。"""
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(Path(os.environ.get("HOME", "/tmp"))),
        "LANG": "C.UTF-8",
        "VTAPI_USERS_JSON": str(tmp_path / "isolated_users.json"),
    }


def _write_config(tmp_path: Path, llm_section: dict) -> tuple[Path, dict]:
    config = _base_config(tmp_path)
    config["llm"] = {**config["llm"], **llm_section}
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    return config_path, config


def _run_check_config(tmp_path: Path, llm_section: dict):
    """真实 subprocess 跑 main.py --check-config，返回 CompletedProcess。
    argv 用绝对路径（main.py 与 Python 入口都是绝对路径），cwd 固定项目根，
    env 是干净最小集。"""
    config_path, config = _write_config(tmp_path, llm_section)

    env = _clean_env(tmp_path)
    assert "PI_LEAD_SESSION" not in env
    argv = [
        sys.executable,
        str(MAIN_PY),
        "--check-config",
        "--config",
        str(config_path),
    ]
    assert os.path.isabs(argv[0]) and os.path.isabs(argv[1]), argv
    assert os.path.isabs(argv[-1]), argv

    return subprocess.run(
        argv,
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    ), config


def _effective_in_process(
    tmp_path: Path, monkeypatch, llm_section: dict
) -> tuple[dict, dict]:
    """进程内直调真实配置校验入口与 main.py 生效值计算函数，并隔离 users.json。"""
    config_path, config = _write_config(tmp_path, llm_section)
    monkeypatch.setenv("VTAPI_USERS_JSON", str(tmp_path / "isolated_users.json"))
    validated = load_and_validate_config(config_path)
    return _MAIN_MODULE._llm_effective_values(validated), config


def _effective(result) -> dict:
    """从真实 stdout 解析末行 JSON，返回 llm_effective 段。

    stdout 上还有 loguru 的 INFO 行（setup_logger 把日志接到 stdout），
    所以只要求 ``Configuration OK`` 那一行原样存在、且 JSON 是最后一行。
    """
    assert result.returncode == 0, result.stderr
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert "Configuration OK" in lines, result.stdout
    payload = json.loads(lines[-1])
    return payload["llm_effective"]


def _assert_matches_real_parser(effective: dict, config: dict) -> None:
    """与真实解析器逐字段相等——value 不是另一套手算默认值。"""
    real = LLMConfig.from_dict(config)
    for field in WHITELIST_FIELDS:
        assert effective[field]["value"] == getattr(real, field), field


def _run_missing_llm_check_config(tmp_path: Path):
    """Run main.py --check-config with required llm section removed."""
    config = _base_config(tmp_path)
    config.pop("llm")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(MAIN_PY), "--check-config", "--config", str(config_path)],
        cwd=str(PROJECT_ROOT),
        env=_clean_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    return result, config


_CLI_SMOKE_LLM_SECTIONS = {
    "test_check_config_prints_exactly_nine_whitelisted_fields": {},
    "test_output_never_leaks_credentials": {
        "segmentation": {"enable_threshold": 3000},
        "structured_calibration": {"min_chunk_length": 111},
    },
    "test_disabled_backends_and_omitted_sections_still_report": {},
    "test_missing_llm_section_still_fails_through_original_error_path": None,
}


def _module_runs_on_single_worker(config: pytest.Config) -> bool:
    """Return True only when all items in this module stay on one worker.

    Inside pytest-xdist workers `config.option.dist` is always `'no'`, so
    worker-level distribution must be read from `config.workerinput["workercount"]`
    and `mainargv`. Unknown or missing metadata fails safe to `False` so
    per-item xdist never duplicates subprocess smokes across workers.
    """
    workerinput = getattr(config, "workerinput", None)
    if workerinput is None:
        return True
    if not isinstance(workerinput, dict):
        return False
    try:
        workercount = int(workerinput["workercount"])
    except (KeyError, TypeError, ValueError):
        return False
    if workercount <= 1:
        return True

    mainargv = tuple(workerinput.get("mainargv", ()))
    dist_mode = None
    idx = 0
    while idx < len(mainargv):
        arg = mainargv[idx]
        if arg == "--":
            break
        if arg == "--dist":
            if idx + 1 >= len(mainargv):
                return False
            dist_mode = mainargv[idx + 1]
            idx += 2
            continue
        if arg.startswith("--dist="):
            dist_mode = arg.split("=", 1)[1]
        idx += 1
    return dist_mode in {"loadfile", "loadscope"}


def _execute_cli_smoke(root_dir: Path, name: str):
    probe_dir = root_dir / name
    probe_dir.mkdir()
    llm_section = _CLI_SMOKE_LLM_SECTIONS[name]
    if llm_section is None:
        result, config = _run_missing_llm_check_config(probe_dir)
    else:
        result, config = _run_check_config(probe_dir, llm_section)
    return result, config, probe_dir


class _OnDemandCliSmokes:
    """Lazy per-worker runner used when xdist splits module tests across workers."""

    def __init__(self, tmp_path_factory):
        self._tmp_path_factory = tmp_path_factory
        self._root_dir = None
        self._results = {}

    def __getitem__(self, name: str):
        if name not in self._results:
            if self._root_dir is None:
                self._root_dir = self._tmp_path_factory.mktemp("check_config_cli_smoke")
            self._results[name] = _execute_cli_smoke(self._root_dir, name)
        return self._results[name]


@pytest.fixture(scope="module")
def _cli_smoke_results(request, tmp_path_factory):
    """Run selected CLI smoke probes eagerly on one worker, or lazily under xdist."""
    if not _module_runs_on_single_worker(request.config):
        return _OnDemandCliSmokes(tmp_path_factory)

    this_file = Path(__file__).resolve()
    selected = [
        name
        for name in _CLI_SMOKE_LLM_SECTIONS
        if any(
            Path(item.path).resolve() == this_file and item.originalname == name
            for item in request.session.items
        )
    ]
    if not selected:
        return {}

    root_dir = tmp_path_factory.mktemp("check_config_cli_smoke")
    with ThreadPoolExecutor(max_workers=min(4, len(selected))) as pool:
        return dict(
            zip(
                selected,
                pool.map(lambda name: _execute_cli_smoke(root_dir, name), selected),
            )
        )


def test_check_config_prints_exactly_nine_whitelisted_fields(_cli_smoke_results):
    result, config, _probe_dir = _cli_smoke_results[
        "test_check_config_prints_exactly_nine_whitelisted_fields"
    ]
    effective = _effective(result)

    assert tuple(sorted(effective)) == tuple(sorted(WHITELIST_FIELDS))
    for field in WHITELIST_FIELDS:
        assert set(effective[field]) == {"value", "source"}, field
    for field in PLAIN_GET_FIELDS:
        assert effective[field]["source"] == "default", field
    assert effective["structured_fallback_strategy"] == {
        "value": "formatted_original",
        "source": "derived",
    }
    _assert_matches_real_parser(effective, config)


def test_missing_optional_sections_report_defaults_and_derived(tmp_path, monkeypatch):
    """省略 segmentation / structured_calibration 段：8 项 default，
    structured_fallback_strategy 走真值派生 -> derived。"""
    effective, config = _effective_in_process(tmp_path, monkeypatch, {})

    for field in PLAIN_GET_FIELDS:
        assert effective[field]["source"] == "default", field
    assert effective["structured_fallback_strategy"] == {
        "value": "formatted_original",
        "source": "derived",
    }
    _assert_matches_real_parser(effective, config)


def test_explicit_values_report_config_source(tmp_path, monkeypatch):
    effective, config = _effective_in_process(
        tmp_path,
        monkeypatch,
        {
            "segmentation": {
                "enable_threshold": 3000,
                "segment_size": 1500,
                "max_segment_size": 3000,
            },
            "structured_calibration": {
                "min_chunk_length": 111,
                "max_chunk_length": 2222,
                "preferred_chunk_length": 333,
                "calibration_concurrent_limit": 9,
            },
            "structured_calibration_for_plain": True,
        },
    )

    for field in PLAIN_GET_FIELDS:
        assert effective[field]["source"] == "config", field
    # structured_calibration 段没写 quality_validation.fallback_strategy，
    # 仍走真值派生分支——不能因为「本段其他键都是显式值」就连它一起标 config。
    assert effective["structured_fallback_strategy"]["source"] == "derived"
    assert effective["enable_threshold"]["value"] == 3000
    assert effective["preferred_chunk_length"]["value"] == 333
    assert effective["calibration_concurrent_limit"]["value"] == 9
    _assert_matches_real_parser(effective, config)


def test_explicit_null_scalar_stays_config_source(tmp_path, monkeypatch):
    """裸 .get(key, default) 会保留显式 None，不回退 default——来源必须是
    config 而不是 default，value 原样为 null。"""
    effective, config = _effective_in_process(
        tmp_path,
        monkeypatch,
        {"segmentation": {"segment_size": None}, "structured_calibration": {"max_chunk_length": None}},
    )

    assert effective["segment_size"] == {"value": None, "source": "config"}
    assert effective["max_chunk_length"] == {"value": None, "source": "config"}
    # 同段其余缺省键仍走 default，证明判定看的是键在不在，不是该段整体。
    assert effective["enable_threshold"]["source"] == "default"
    _assert_matches_real_parser(effective, config)


def test_explicit_false_scalar_stays_config_source(tmp_path, monkeypatch):
    effective, config = _effective_in_process(
        tmp_path, monkeypatch, {"structured_calibration_for_plain": False}
    )

    assert effective["structured_calibration_for_plain"] == {
        "value": False,
        "source": "config",
    }
    _assert_matches_real_parser(effective, config)


@pytest.mark.parametrize(
    "calibration_section, expected",
    [
        ({"fallback_to_original": False}, "best_quality"),
        ({"fallback_to_original": None}, "best_quality"),
        ({"fallback_to_original": ""}, "best_quality"),
        ({"fallback_to_original": 0}, "best_quality"),
        ({"fallback_to_original": True}, "formatted_original"),
        ({}, "formatted_original"),
        ({"quality_validation": {"fallback_strategy": ""}}, "formatted_original"),
        ({"quality_validation": {"fallback_strategy": None}}, "formatted_original"),
        (
            {"fallback_to_original": False, "quality_validation": {"fallback_strategy": "keep"}},
            "keep",
        ),
    ],
)
def test_structured_fallback_strategy_follows_truthiness_branch(
    tmp_path, monkeypatch, calibration_section, expected
):
    effective, config = _effective_in_process(
        tmp_path, monkeypatch, {"structured_calibration": calibration_section}
    )

    entry = effective["structured_fallback_strategy"]
    assert entry["value"] == expected
    configured = calibration_section.get("quality_validation", {}).get("fallback_strategy")
    assert entry["source"] == ("config" if configured else "derived")
    _assert_matches_real_parser(effective, config)


def test_output_never_leaks_credentials(_cli_smoke_results):
    result, config, _probe_dir = _cli_smoke_results[
        "test_output_never_leaks_credentials"
    ]
    assert result.returncode == 0, result.stderr
    effective = _effective(result)
    assert effective["enable_threshold"] == {"value": 3000, "source": "config"}
    assert effective["min_chunk_length"] == {"value": 111, "source": "config"}
    assert effective["segment_size"]["source"] == "default"
    assert effective["structured_fallback_strategy"]["source"] == "derived"
    _assert_matches_real_parser(effective, config)

    for secret in (
        SENTINEL_API_KEY,
        SENTINEL_BASE_URL,
        SENTINEL_WEBHOOK,
        SENTINEL_TIKHUB_KEY,
        SENTINEL_AUTH_TOKEN,
    ):
        assert secret not in result.stdout, secret
        assert secret not in result.stderr, secret
    # 连字段名也不该顺手带出凭据通道。
    for leaked_key in ("api_key", "base_url", "webhook", "auth_token"):
        assert leaked_key not in result.stdout, leaked_key
        assert leaked_key not in result.stderr, leaked_key


def test_disabled_backends_and_omitted_sections_still_report(_cli_smoke_results):
    """llm 只填 4 个硬键、下游后端显式关闭：--check-config 仍成功，仍给出
    9 项生效值，且不创建任何运行期目录/文件。"""
    result, config, probe_dir = _cli_smoke_results[
        "test_disabled_backends_and_omitted_sections_still_report"
    ]
    assert result.returncode == 0, result.stderr
    effective = _effective(result)
    assert set(effective) == set(WHITELIST_FIELDS)

    for created in ("cache", "workspace", "temp", "audit.db", "app.log"):
        assert not (probe_dir / created).exists(), created
    _assert_matches_real_parser(effective, config)


def test_missing_llm_section_still_fails_through_original_error_path(_cli_smoke_results):
    """诊断只在成功路径追加输出；缺必填 llm 段继续沿原错误路径，不新增
    catch/fallback。"""
    result, _config, _probe_dir = _cli_smoke_results[
        "test_missing_llm_section_still_fails_through_original_error_path"
    ]
    assert result.returncode != 0
    assert "Configuration OK" not in result.stdout
    assert "llm" in result.stderr