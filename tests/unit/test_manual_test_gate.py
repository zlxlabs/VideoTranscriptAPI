"""Regression tests for the tests/manual collection gate and the
VTAPI_TESTS_MANUAL switch behind it.

The switch must do exactly one thing: decide whether tests/manual items run.
It must not influence the placeholder-config seeding in tests/conftest.py, and
its truth test must be defined in exactly one place. The behaviour tests below
assert real subprocess exit codes and real collection results.
"""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[2]
UNIT_TEST_NODE = (
    "tests/unit/test_errors.py::TestTranscriptAPIError::test_default_message"
)
SAFE_MANUAL_TEST_NODE = "tests/manual/test_loguru_migration.py::test_logger"
HIGH_RISK_MANUAL_TEST_FILE = "tests/manual/test_wechat_real.py"


def _collected_count(stdout: str, target: str) -> int:
    """Number of items pytest reports for `target` (quiet collect prints "file: N")."""
    for line in stdout.splitlines():
        if line.startswith(f"{target}:"):
            return int(line.split(":", 1)[1].strip())
    return 0


def _run_mixed_pytest(
    manual_target: str, *args: str
) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    environment.pop("VTAPI_TESTS_MANUAL", None)
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", UNIT_TEST_NODE, manual_target, *args],
        cwd=PROJECT_ROOT,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
    )


def test_manual_gate_skips_only_manual_items_in_mixed_session(_manual_gate_probes):
    """A sibling unit test runs while a safe manual test is skipped."""
    result = _manual_gate_probes[("mixed_skip",)]

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout
    assert "1 skipped" in result.stdout


def test_manual_network_marker_does_not_deselect_sibling_unit_items(_manual_gate_probes):
    """A high-risk manual test is only collected when checking marker scope."""
    result = _manual_gate_probes[("mixed_marker",)]

    assert result.returncode == 0, result.stdout + result.stderr
    assert "test_default_message" in result.stdout
    assert HIGH_RISK_MANUAL_TEST_FILE not in result.stdout


# ---------------------------------------------------------------------------
# Behaviour of the VTAPI_TESTS_MANUAL switch (issue #116)
# ---------------------------------------------------------------------------
MANUAL_FILE = "tests/manual/test_wechat_real.py"
# This node fails outright when the placeholder config was not seeded.
CONFIG_SENSITIVE_NODE = (
    "tests/unit/web/test_transcript_summary_share.py"
    "::TestSummaryShareButton::test_share_text_format_documents_optional_original_url_line"
)

# Representative subprocess boundary values (unset, #116 regression "true", "1").
# The full 8-spelling matrix is pinned in-process by SWITCH_MATRIX below.
REPRESENTATIVE_NON_TRUTHY_VALUES = [None, "true"]
REPRESENTATIVE_SWITCH_VALUES = [None, "true", "1"]


def _run_pytest(value, *args):
    """Run pytest in a subprocess with VTAPI_TESTS_MANUAL set to `value`."""
    environment = os.environ.copy()
    if value is None:
        environment.pop("VTAPI_TESTS_MANUAL", None)
    else:
        environment["VTAPI_TESTS_MANUAL"] = value
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *args],
        cwd=PROJECT_ROOT,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
    )


@pytest.mark.parametrize(
    "value", REPRESENTATIVE_SWITCH_VALUES, ids=lambda v: "unset" if v is None else v
)
def test_default_suite_passes_regardless_of_switch_value(_manual_gate_probes, value):
    """`make test` semantics match across representative switch states.

    Subprocess coverage checks unset, historical regression spelling "true", and
    "1"; the full 8-spelling matrix is pinned in-process by SWITCH_MATRIX.

    Regression: VTAPI_TESTS_MANUAL=true used to disable the placeholder-config
    seeding and turn the main gate red while running zero manual tests.
    """
    result = _manual_gate_probes[("default_suite", value)]

    assert result.returncode == 0, result.stdout + result.stderr
    assert "failed" not in result.stdout


@pytest.mark.parametrize(
    "value",
    REPRESENTATIVE_NON_TRUTHY_VALUES,
    ids=lambda v: "unset" if v is None else repr(v),
)
def test_manual_file_is_skipped_without_truthy_value(_manual_gate_probes, value):
    """Skip manual tests in a subprocess for unset and regression spelling "true".

    The full 8-spelling non-truthy matrix is pinned in-process by SWITCH_MATRIX.
    """
    result = _manual_gate_probes[("manual_skipped", value)]

    assert result.returncode == 0, result.stdout + result.stderr
    assert "no tests ran" not in result.stdout.lower()
    assert "SKIPPED" in result.stdout
    assert "manual tests require VTAPI_TESTS_MANUAL=1" in result.stdout


def test_manual_file_is_collected_when_switch_is_one(_manual_gate_probes):
    result = _manual_gate_probes[("manual_collected",)]

    assert result.returncode == 0, result.stdout + result.stderr
    collected = _collected_count(result.stdout, MANUAL_FILE)
    assert collected >= 1, result.stdout
    assert "skipped" not in result.stdout


SENTINEL_API_KEY = "sentinel-on-disk-config-must-not-win"
PROBE_BODY = (
    "from video_transcript_api.utils.logging.logger import load_config\n"
    "\n"
    "def test_placeholder_config_was_injected():\n"
    "    api_key = load_config()['tikhub']['api_key']\n"
    "    assert api_key == 'your-tikhub-api-key-here', \\\n"
    "        'on-disk config.jsonc won over the injected placeholder: ' + str(api_key)\n"
)


def _build_sandbox(root: Path, config_present: bool) -> Path:
    """Build a throw-away project root that exercises the real tests/conftest.py.

    Nothing in the real worktree is written: tests/conftest.py is *copied* (read
    only) and src/ is *symlinked*, so the seeding logic under test is the shipped
    one while config/ lives entirely under tmp. An earlier version of this test
    created and deleted PROJECT_ROOT/config/config.jsonc, which destroyed the
    developer's real config on the no-config branch -- the one thing a test must
    never do.
    """
    (root / "tests").mkdir(parents=True)
    (root / "config").mkdir()
    shutil.copyfile(PROJECT_ROOT / "tests" / "conftest.py", root / "tests" / "conftest.py")
    shutil.copyfile(PROJECT_ROOT / "tests" / "__init__.py", root / "tests" / "__init__.py")
    (root / "src").symlink_to(PROJECT_ROOT / "src", target_is_directory=True)

    example_text = (PROJECT_ROOT / "config" / "config.example.jsonc").read_text(
        encoding="utf-8"
    )
    (root / "config" / "config.example.jsonc").write_text(example_text, encoding="utf-8")
    if config_present:
        # Sentinel, not the example verbatim: a byte-identical copy of the example
        # cannot distinguish "placeholder injected" from "file read", so an
        # implementation that lets the file win would still pass.
        (root / "config" / "config.jsonc").write_text(
            example_text.replace("your-tikhub-api-key-here", SENTINEL_API_KEY),
            encoding="utf-8",
        )
    return root


def _run_sandbox_pytest(root: Path, value, *args) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    if value is None:
        environment.pop("VTAPI_TESTS_MANUAL", None)
    else:
        environment["VTAPI_TESTS_MANUAL"] = value
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *args],
        cwd=root,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
    )


@pytest.mark.parametrize(
    "value", REPRESENTATIVE_SWITCH_VALUES, ids=lambda v: "unset" if v is None else v
)
@pytest.mark.parametrize("config_present", [False, True], ids=["no-config", "config-present"])
def test_placeholder_config_is_injected_in_both_disk_states(
    _manual_gate_probes, value, config_present
):
    """The injected placeholder wins over disk for representative switch values and both disk states.

    Subprocess coverage checks unset, historical regression spelling "true", and
    "1" across both disk states; the full 8-spelling matrix is pinned in-process
    by SWITCH_MATRIX.

    Both halves of the promise are parameterised on purpose. An earlier version
    only ran the "config.jsonc missing" state while its docstring claimed both,
    so the regression it was meant to lock stayed green -- a promise wider than
    the coverage, the very defect this card exists to remove.

    The run happens in a tmp sandbox holding a copy of tests/conftest.py, so the
    real worktree is never written to; see _build_sandbox.
    """
    result = _manual_gate_probes[("sandbox_config", value, config_present)]

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout


MANUAL_ENTRYPOINTS = {
    "relative-path-from-root": (PROJECT_ROOT, ["tests/manual/test_wechat_real.py"]),
    "cwd-inside-manual-dir": (
        PROJECT_ROOT / "tests" / "manual",
        ["test_wechat_real.py"],
    ),
    "pyargs-dotted-path": (PROJECT_ROOT, ["--pyargs", "tests.manual.test_wechat_real"]),
    "absolute-path": (
        PROJECT_ROOT,
        [str(PROJECT_ROOT / "tests" / "manual" / "test_wechat_real.py")],
    ),
}


def _run_sandbox_probe(
    sandbox_base: Path, value: str | None, config_present: bool
) -> subprocess.CompletedProcess[str]:
    label = "unset" if value is None else value
    state = "config-present" if config_present else "no-config"
    root = _build_sandbox(sandbox_base / f"{state}-{label}", config_present)
    (root / "tests" / "test_placeholder_seed_probe.py").write_text(
        PROBE_BODY, encoding="utf-8"
    )
    return _run_sandbox_pytest(
        root, value, "-q", "tests/test_placeholder_seed_probe.py"
    )


def _run_entrypoint_probe(name: str) -> subprocess.CompletedProcess[str]:
    cwd, argv = MANUAL_ENTRYPOINTS[name]
    if cwd == PROJECT_ROOT:
        return _run_pytest("1", "--collect-only", "-q", *argv)
    environment = os.environ.copy()
    environment["VTAPI_TESTS_MANUAL"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "--collect-only", "-q", *argv],
        cwd=cwd,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
    )


def _probe_key_for_item(item: pytest.Item) -> tuple | None:
    name = item.originalname
    if name == "test_manual_gate_skips_only_manual_items_in_mixed_session":
        return ("mixed_skip",)
    if name == "test_manual_network_marker_does_not_deselect_sibling_unit_items":
        return ("mixed_marker",)
    if name == "test_default_suite_passes_regardless_of_switch_value":
        return ("default_suite", item.callspec.params["value"])
    if name == "test_manual_file_is_skipped_without_truthy_value":
        return ("manual_skipped", item.callspec.params["value"])
    if name == "test_manual_file_is_collected_when_switch_is_one":
        return ("manual_collected",)
    if name == "test_placeholder_config_is_injected_in_both_disk_states":
        return (
            "sandbox_config",
            item.callspec.params["value"],
            item.callspec.params["config_present"],
        )
    if name == "test_manual_gate_resolves_from_every_common_entrypoint":
        return ("entrypoint", item.callspec.params["name"])
    return None


def _module_runs_on_single_worker(config: pytest.Config) -> bool:
    """Return True only when this module's items are guaranteed on one worker.

    Inside pytest-xdist workers ``config.option.dist`` is always ``"no"``, so
    inspect ``config.workerinput`` (``workercount`` and ``mainargv``) instead.
    Fail safe to False when uncertain so per-item distribution never duplicates
    the full probe set on every worker.
    """
    workerinput = getattr(config, "workerinput", None)
    if workerinput is None:
        return True
    try:
        workercount = int(workerinput["workercount"])
    except (KeyError, TypeError, ValueError):
        return False
    if workercount <= 1:
        return True

    mainargv = tuple(workerinput.get("mainargv", ()))
    dist_mode: str | None = None
    index = 0
    while index < len(mainargv):
        arg = mainargv[index]
        if arg == "--":
            break
        if arg == "--dist":
            if index + 1 < len(mainargv):
                dist_mode = mainargv[index + 1]
                index += 2
                continue
            return False
        if arg.startswith("--dist="):
            dist_mode = arg.split("=", 1)[1]
        index += 1
    return dist_mode in ("loadfile", "loadscope")


class _OnDemandProbes:
    """Lazy probe mapping for multi-worker per-item xdist distribution."""

    def __init__(self, runner):
        self._runner = runner
        self._cache: dict[tuple, subprocess.CompletedProcess[str]] = {}

    def __getitem__(self, key: tuple) -> subprocess.CompletedProcess[str]:
        if key not in self._cache:
            self._cache[key] = self._runner(key)
        return self._cache[key]


@pytest.fixture(scope="module")
def _manual_gate_probes(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
):
    """Run selected independent read-only subprocess probes once per session.

    When all items of this module stay on one worker (non-xdist, ``-n 1``, or
    ``--dist loadfile``/``loadscope``), pre-run only the selected probes in
    parallel with up to 4 workers. Under per-item xdist distribution (such as
    default ``pytest -n N``), run each probe lazily on demand so workers never
    duplicate probes assigned to sibling workers.

    Each sandbox config-injection probe gets its own isolated subdirectory under
    tmp_path_factory so no probe shares state or writes to the real worktree.
    """
    sandbox_base: Path | None = None

    def _get_sandbox_base() -> Path:
        nonlocal sandbox_base
        if sandbox_base is None:
            sandbox_base = tmp_path_factory.mktemp("manual-gate-sandboxes")
        return sandbox_base

    def _run_probe(key: tuple) -> subprocess.CompletedProcess[str]:
        kind = key[0]
        if kind == "mixed_skip":
            return _run_mixed_pytest(SAFE_MANUAL_TEST_NODE, "-rs")
        if kind == "mixed_marker":
            return _run_mixed_pytest(
                HIGH_RISK_MANUAL_TEST_FILE, "-m", "not network", "--collect-only"
            )
        if kind == "default_suite":
            return _run_pytest(key[1], "-q", CONFIG_SENSITIVE_NODE)
        if kind == "manual_skipped":
            return _run_pytest(key[1], MANUAL_FILE, "-rs")
        if kind == "manual_collected":
            return _run_pytest("1", MANUAL_FILE, "--collect-only", "-q")
        if kind == "sandbox_config":
            return _run_sandbox_probe(_get_sandbox_base(), key[1], key[2])
        if kind == "entrypoint":
            return _run_entrypoint_probe(key[1])
        raise KeyError(f"Unknown probe key: {key!r}")

    if not _module_runs_on_single_worker(request.config):
        return _OnDemandProbes(_run_probe)

    selected_keys = list(
        dict.fromkeys(
            key
            for item in request.session.items
            if getattr(item, "module", None) is request.module
            and (key := _probe_key_for_item(item)) is not None
        )
    )
    if not selected_keys:
        return {}

    if any(key[0] == "sandbox_config" for key in selected_keys):
        _get_sandbox_base()

    with ThreadPoolExecutor(max_workers=min(4, len(selected_keys))) as executor:
        futures = {key: executor.submit(_run_probe, key) for key in selected_keys}
        return {key: future.result() for key, future in futures.items()}


@pytest.mark.parametrize("name", sorted(MANUAL_ENTRYPOINTS))
def test_manual_gate_resolves_from_every_common_entrypoint(_manual_gate_probes, name):
    """The gate must find the single truth definition from any entrypoint.

    tests/manual/conftest.py looks the definition up in sys.modules["tests.conftest"]
    and raises when it is missing. That lookup is a contract, not an accident:
    it only works while tests/ and tests/manual/ are packages, so an entrypoint
    that imports them differently could crash during collection instead of
    skipping. Four entrypoints cannot prove "every entrypoint", so this locks the
    ones people actually use, and the error message names them.
    """
    result = _manual_gate_probes[("entrypoint", name)]

    assert result.returncode == 0, result.stdout + result.stderr
    assert "RuntimeError" not in result.stdout + result.stderr
    assert "does not have a single source of truth" not in result.stdout + result.stderr
    assert "tests.manual.test_wechat_real" in result.stdout.replace("\n", " ").replace(
        "::", "."
    ) or "test_wechat_real.py" in result.stdout


SWITCH_MATRIX = ["1", "true", "yes", "TRUE", "0", "", " 1 ", None]


@pytest.mark.parametrize("value", SWITCH_MATRIX, ids=lambda v: "unset" if v is None else repr(v))
def test_switch_truth_test_is_defined_once_and_only_accepts_one(monkeypatch, value):
    """tests/conftest.py and tests/manual/conftest.py must not drift apart.

    Two divergent copies were the second half of issue #116: the root conftest
    accepted four spellings while the manual gate accepted only "1". Asserting
    the two agree over the whole matrix catches any re-split; a value matrix
    where every entry is "1"-only pins the conservative semantics.
    """
    import tests.conftest as root_conftest
    import tests.manual.conftest as manual_conftest

    if value is None:
        monkeypatch.delenv("VTAPI_TESTS_MANUAL", raising=False)
    else:
        monkeypatch.setenv("VTAPI_TESTS_MANUAL", value)

    expected = value.strip() == "1" if value is not None else False

    assert root_conftest._tests_manual_env_enabled() is expected
    assert manual_conftest._tests_manual_env_enabled() is expected