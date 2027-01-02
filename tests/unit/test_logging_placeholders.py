"""Printf 占位符门禁。

``git ls-files -z -- *.py`` 列出的每个已跟踪 Python 文件里，同时满足四条的调用算候选：方法名是日志
方法（trace/debug/info/success/warning/warn/error/exception/critical/fatal/log）；消息槽（普通
方法第 1 个、``log`` 第 2 个位置参数）是字符串常量；常量含 printf 转换符（``%`` 紧跟转换字母，
``%%`` 对先剔除、是字面百分号）；消息槽后还有至少一个位置参数。查到就报，不问接收者是不是 loguru。
strftime、``%`` 运算符不是日志方法，不进候选。

唯一放行入口是 3 项 ``ALLOW``：按 ``(path, method, sha256(方法名+换行+消息))`` 精确匹配，多一条、
少一条、改消息字面量、重复条目都红。3 项只依赖两处 stdlib ``logging`` 绑定；绑定契约用 AST 核对
``import logging [as alias]`` + ``别名.getLogger(...)``，两个名字全文件各只绑定一次且调用在绑定
之后；``from loguru import logger as _log``、同文件任意二次绑定（含 ``global``/``nonlocal`` 下的
赋值、match/case 捕获、``del``）都红。宽度/映射键、f-string、方法别名是已知边界。``git ls-files`` 失败或
空列表时 fail-loud，不退回小目录。
"""
import ast, hashlib, os, re, subprocess
from pathlib import Path
from typing import NamedTuple

import pytest

_LOG_METHODS = frozenset("trace debug info success warning warn error exception critical fatal log".split())
# printf conversion letters; 'a' is a CPython printf type, A/C are not but still printf-style.
_PRINTF_TYPES = "diouxXeEfFgGcrsaAC"
_PRINTF_RE = re.compile(r"%[" + _PRINTF_TYPES + "]")
_REPO = Path(__file__).resolve().parents[2]

class Allow(NamedTuple):
    # One exact call that may keep a printf message: repo-relative path, method, message.
    path: str
    method: str
    message: str

# Exact calls, not names; all three are stdlib logging.Logger (its own formatter understands printf).
ALLOW = (
    Allow("src/video_transcript_api/llm/core/config.py", "warning", "Unknown reasoning_effort %r, treating as None (provider default). Valid values: %s"),
    Allow("src/video_transcript_api/llm/llm.py", "info", "[LLM] %s: %s (%s) | thinking=%s(%s)"),
    Allow("src/video_transcript_api/llm/llm.py", "warning", "[LLM] Failed to describe task %r: %s"),
)

class ScanResult(NamedTuple):
    # violations are unlisted candidates; missing/duplicated are allow-list drift.
    violations: tuple[str, ...]
    matched: tuple[str, ...]
    missing: tuple[str, ...]
    duplicated: tuple[str, ...]

class BindingContract(NamedTuple):
    # One stdlib logging assignment and the allow-list calls that must use it.
    path: str
    binding_name: str
    logging_alias: str
    allows: tuple[Allow, ...]

BINDING_CONTRACTS = tuple(
    BindingContract(path, name, alias, tuple(a for a in ALLOW if a.path == path))
    for path, name, alias in (
        ("src/video_transcript_api/llm/core/config.py", "_logger", "logging"), ("src/video_transcript_api/llm/llm.py", "_log", "_logging"),
    )
)

def call_fingerprint(method: str, message: str) -> str:
    """Stable id of one log call. Changing the message changes the digest."""
    return hashlib.sha256(f"{method}\n{message}".encode("utf-8")).hexdigest()

def _git_env() -> dict[str, str]:
    # env without GIT_DIR/GIT_WORK_TREE, so the cwd argument decides the tree
    return {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE")}

def tracked_python_files(repo: Path) -> tuple[str, ...]:
    """Tracked *.py paths from git ls-files. Failure and empty output both raise."""
    try:
        completed = subprocess.run(["git", "ls-files", "-z", "--", "*.py"], cwd=repo, env=_git_env(), capture_output=True, check=False)
    except OSError as exc:
        raise AssertionError(f"git ls-files could not be started: {exc}") from exc
    if completed.returncode != 0:
        raise AssertionError(f"git ls-files failed with exit {completed.returncode}: {completed.stderr.decode('utf-8', 'replace').strip()[:200]}")
    rels = tuple(part.decode("utf-8") for part in completed.stdout.split(b"\0") if part)
    if not rels:
        raise AssertionError("git ls-files returned no tracked Python files")
    return rels

def _candidate(node: ast.AST) -> tuple[str, str] | None:
    """(method, message) when node is a log call with a constant printf message and a format arg."""
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) or node.func.attr not in _LOG_METHODS:
        return None
    slot = 1 if node.func.attr == "log" else 0
    if len(node.args) < slot + 2 or not isinstance(node.args[slot], ast.Constant) or not isinstance(node.args[slot].value, str):
        return None
    message = node.args[slot].value
    return (node.func.attr, message) if _PRINTF_RE.search(message.replace("%%", "")) else None

def scan_texts(files: dict[str, str], allows: tuple[Allow, ...]) -> ScanResult:
    """Scan source text. Each allow entry must match exactly one candidate."""
    allowed = {f"{a.path} {a.method} {call_fingerprint(a.method, a.message)}" for a in allows}
    if len(allowed) != len(allows):
        raise AssertionError("duplicate allow entry")
    seen = dict.fromkeys(allowed, 0)
    violations: list[str] = []
    for path in sorted(files):
        for node in ast.walk(ast.parse(files[path])):
            hit = _candidate(node)
            if hit is None: continue
            label = f"{path} {hit[0]} {call_fingerprint(*hit)}"
            if label in allowed:
                seen[label] += 1
            else:
                violations.append(f"{path}:{node.lineno}")
    return ScanResult(tuple(violations), tuple(k for k, n in seen.items() if n == 1),
                      tuple(k for k, n in seen.items() if n == 0), tuple(k for k, n in seen.items() if n > 1))

def scan_paths(repo: Path, rels: tuple[str, ...], allows: tuple[Allow, ...]) -> ScanResult:
    return scan_texts({rel: (repo / rel).read_text(encoding="utf-8") for rel in rels}, allows)

def _target_names(target: ast.expr) -> list[str]:
    """Names bound by one assignment target (tuple unpacking and starred included)."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        return [name for elt in target.elts for name in _target_names(elt)]
    return _target_names(target.value) if isinstance(target, ast.Starred) else []

def _bound_names(node: ast.AST) -> list[tuple[str, ast.AST]]:
    """(name, node) pairs one AST node binds. Shapes not listed here go unseen.
    ``global``/``nonlocal`` need no special case: any nested assignment still leaves a binding
    node, and the check below demands a single binding per name for the whole file.
    """
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return [((a.asname or a.name.split(".", 1)[0]), node) for a in node.names]
    if isinstance(node, (ast.MatchAs, ast.MatchStar, ast.MatchMapping)):
        captured = node.rest if isinstance(node, ast.MatchMapping) else node.name
        return [(captured, node)] if captured else []
    if isinstance(node, ast.ExceptHandler):
        return [(node.name, node)] if node.name else []
    if isinstance(node, ast.arg):
        return [(node.arg, node)]
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [(node.name, node)]
    targets: list[ast.expr] = []
    if isinstance(node, (ast.Assign, ast.Delete)):  # del name rebinds; targets are the deleted names
        targets = list(node.targets)
    elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr, ast.For, ast.AsyncFor)):
        targets = [node.target]
    elif isinstance(node, (ast.With, ast.AsyncWith)):
        targets = [i.optional_vars for i in node.items if i.optional_vars is not None]
    elif isinstance(node, ast.comprehension):
        targets = [node.target]
    return [(name, node) for target in targets for name in _target_names(target)]

def _is_getlogger(node: ast.AST, binding_name: str, logging_alias: str) -> bool:
    """True when ``node`` is ``binding_name = logging_alias.getLogger(...)``."""
    if not isinstance(node, ast.Assign) or len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name) or node.targets[0].id != binding_name:
        return False
    func = node.value.func if isinstance(node.value, ast.Call) else None
    return (isinstance(func, ast.Attribute) and func.attr == "getLogger"
            and isinstance(func.value, ast.Name) and func.value.id == logging_alias)

def _is_logging_import(node: ast.AST, alias: str) -> bool:
    """True for ``import logging`` or ``import logging as alias``; from-imports do not count."""
    return isinstance(node, ast.Import) and any(a.name == "logging" and (a.asname or "logging") == alias for a in node.names)

def _allow_matches_call(node: ast.Call, allow: Allow) -> bool:
    if not isinstance(node.func, ast.Attribute) or node.func.attr != allow.method:  # method + exact message
        return False
    slot = 1 if allow.method == "log" else 0
    message = node.args[slot] if len(node.args) > slot else None
    return isinstance(message, ast.Constant) and message.value == allow.message

def assert_stdlib_binding(source: str, contract: BindingContract) -> None:
    """Require each contract call to use one unrebound ``alias.getLogger`` assignment.
    A second binding of either contract name anywhere in the file is a rebinding, so
    ``from loguru import logger as _log`` or ``_log = setup_logger(...)`` both fail here.
    """
    binds: list[tuple[str, ast.AST]] = []
    calls: list[tuple[int, ast.Call]] = []
    names = (contract.binding_name, contract.logging_alias)

    def visit(node: ast.AST) -> None:
        binds.extend(item for item in _bound_names(node) if item[0] in names)
        if isinstance(node, ast.Call):
            calls.extend((i, node) for i, a in enumerate(contract.allows) if _allow_matches_call(node, a))
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(ast.parse(source))
    log_binds = [n for name, n in binds if name == contract.binding_name]
    getters = [n for n in log_binds if _is_getlogger(n, contract.binding_name, contract.logging_alias)]
    if not getters:
        raise AssertionError(f"stdlib logging binding missing: no {contract.binding_name} = {contract.logging_alias}.getLogger(...) in {contract.path}")
    if len(log_binds) != 1 or len(getters) != 1:
        raise AssertionError(f"stdlib logging binding rebound: {contract.path} binds {contract.binding_name} {len(log_binds)} times")
    assign = getters[0]
    alias_binds = [n for name, n in binds if name == contract.logging_alias]
    if len(alias_binds) != 1 or not _is_logging_import(alias_binds[0], contract.logging_alias):
        raise AssertionError(f"stdlib logging import missing: {contract.path} must bind {contract.logging_alias} exactly once with 'import logging'")
    if alias_binds[0].lineno >= assign.lineno:
        raise AssertionError(f"stdlib logging import does not precede the getLogger assignment in {contract.path}")
    for index, allow in enumerate(contract.allows):
        hits = [call for call_index, call in calls if call_index == index]
        if len(hits) != 1:
            raise AssertionError(f"allow-listed {allow.method} call with the exact message appears {len(hits)} times in {contract.path}")
        call = hits[0]
        receiver = call.func.value if isinstance(call.func, ast.Attribute) else None
        if not isinstance(receiver, ast.Name) or receiver.id != contract.binding_name or call.lineno <= assign.lineno:
            raise AssertionError(f"allow-listed call must be '{contract.binding_name}.{allow.method}(...)' after the binding: {contract.path}:{call.lineno}")

def _init_tracked(repo: Path, rel: str, source: str) -> None:
    # A tiny git repo with one tracked file. Does not touch the parent repo.
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")
    for args in (["git", "init"], ["git", "add", "-A"]):
        completed = subprocess.run(args, cwd=repo, env=_git_env(), capture_output=True, check=False)
        assert completed.returncode == 0, completed.stderr.decode("utf-8", "replace")

def test_tracked_files_match_allow_list_exactly():
    """Unlisted printf calls fail; stale, missing, or duplicated allow entries fail too."""
    rels = tracked_python_files(_REPO)
    assert "main.py" in rels and "skill/scripts/videotranscript.py" in rels
    assert any(rel.startswith(("tests/", "scripts/")) for rel in rels)
    assert tuple(a for contract in BINDING_CONTRACTS for a in contract.allows) == ALLOW
    result = scan_paths(_REPO, rels, ALLOW)
    assert not result.violations and not result.missing and not result.duplicated and len(result.matched) == 3, result
    for contract in BINDING_CONTRACTS:
        assert contract.path in rels
        assert_stdlib_binding((_REPO / contract.path).read_text(encoding="utf-8"), contract)

def test_loguru_alias_does_not_satisfy_the_stdlib_binding_contract():
    """A whitelisted message on ``from loguru import logger as _log`` fails the binding contract."""
    info, warning = ALLOW[1], ALLOW[2]
    source = (
        "from loguru import logger as _log\ndef summarize(task, exc):\n"
        f"    _log.info({info.message!r}, task, exc)\n    _log.warning({warning.message!r}, task, exc)\n"
    )
    # The fingerprint allow list stays green: same path, method, and message bytes.
    scanned = scan_texts({info.path: source}, (info, warning))
    assert scanned.violations == () and not scanned.missing and not scanned.duplicated
    with pytest.raises(AssertionError, match="stdlib logging binding missing"):
        assert_stdlib_binding(source, BINDING_CONTRACTS[1])

def test_rebound_whitelist_variable_fails_the_binding_contract():
    """Assignment, match capture, and ``del`` of the whitelisted name are rebindings."""
    item = ALLOW[1]
    base = "import logging as _logging\ndef summarize(task, exc):\n    _log = _logging.getLogger(__name__)\n"
    rebound = f"{base}    _log.info({item.message!r}, task, exc)\n    _log = setup_logger('rebound')\n"
    # Only the binding layer can catch this: the fingerprint list still matches.
    scanned = scan_texts({item.path: rebound}, (item,))
    assert scanned.violations == () and not scanned.missing and not scanned.duplicated
    for source in (
        rebound,
        base + "    match task:\n        case _log:\n            pass\n",
        base + "    del _log\n",
    ):
        with pytest.raises(AssertionError, match="binding rebound"):
            assert_stdlib_binding(source, BINDING_CONTRACTS[1])

def test_edited_allow_message_is_a_violation():
    """Editing a whitelisted message in place drops the fingerprint: violation plus stale entry."""
    item = ALLOW[0]
    source = f"def f(value, labels):\n    _logger.warning({item.message!r}, value, labels)\n"
    intact = scan_texts({item.path: source}, (item,))
    assert intact.violations == () and not intact.missing and len(intact.matched) == 1
    edited = source.replace(item.message, item.message.replace("%s", "%d"))
    broken = scan_texts({item.path: edited}, (item,))
    assert broken.violations == (f"{item.path}:2",) and broken.missing and not broken.matched

def test_extra_call_and_stale_allow_entry_are_drift():
    """An unlisted call and an allow entry with no live call are separate failures."""
    item = ALLOW[1]
    extra = (f"def f(task):\n    _log.info({item.message!r}, task, 'm', 'p', 'mode', 'src')\n"
             "    _log.info('unlisted %s', task)\n")
    extra_result = scan_texts({item.path: extra}, (item,))
    assert extra_result.violations == (f"{item.path}:3",) and not extra_result.missing
    stale = "def f(task):\n    _log.warning('different %s', task)\n"
    stale_result = scan_texts({ALLOW[2].path: stale}, (ALLOW[2],))
    assert stale_result.violations == (f"{ALLOW[2].path}:2",) and not stale_result.matched and stale_result.missing

def test_recognizer_fixtures():
    """Core positive/negative shapes; known gaps (width, mapping, f-string, alias) stay out of scope."""
    hits = [
        "self.logger.error('x %s', y)",          # receiver name is irrelevant
        "logger.log(logging.INFO, 'x %s', y)",   # log() reads the message from arg 2
        "get_logger().error('x %s', y)",         # receiver may be a call
        "logger.opt(depth=1).error('x %s', y)",  # opt() does not hide the method
        "logger.info('100%% %s', y)",            # %% does not hide a later conversion
        "request.app.state.runtime.logger.error('x %s', y)",  # chained attribute receiver
        "logger = setup_logger('n'); logger.info('x %s', y)",  # factory binding then call
    ]
    misses = [
        "logger.info('progress 100%%s done', y)",  # escaped %% hides the following letter
        "time.strftime('%Y-%m-%dT%H:%M:%S')",     # strftime is date formatting
        "y.strftime('%y%m%d-%H%M%S')",            # instance strftime is not a log call
        "datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')",  # chained strftime
        "text = 'x %s' % y",                      # percent operator is not a log call
        "logger.error('literal %s')",             # printf text without format args
        "logger.log('x %s', y)",                  # printf text in the level slot
    ]
    for snippet, expected in [(s, ("mod.py:2",)) for s in hits] + [(s, ()) for s in misses]:
        got = scan_texts({"mod.py": f"def f(y):\n    {snippet}\n"}, ()).violations
        assert got == expected, snippet
    assert _PRINTF_TYPES == "diouxXeEfFgGcrsaAC"
    for letter in _PRINTF_TYPES:
        source = f"def f(y):\n    logger.error('v %{letter}', y)\n"
        assert scan_texts({"mod.py": source}, ()).violations == ("mod.py:2",), letter
    rebound = (
        "import logging\nlogger = logging.getLogger('a')\nlogger.info('early %s', y)\n"
        "logger = setup_logger('b')\nlogger.info('late %s', y)\n"
    )
    assert scan_texts({"mod.py": rebound}, ()).violations == ("mod.py:3", "mod.py:5")

@pytest.mark.parametrize("rel", ["brand_new_pkg/probe.py", "tests/manual/probe.py"])
def test_tracked_file_under_any_directory_is_scanned(tmp_path, rel):
    """A tracked printf call under any directory is scanned. No directory list is consulted."""
    _init_tracked(tmp_path, rel, "def f(v):\n    logger.warning('probe %s', v)\n")
    assert tracked_python_files(tmp_path) == (rel,)
    assert scan_paths(tmp_path, (rel,), ()).violations == (f"{rel}:2",)

def test_git_ls_files_failure_is_loud(tmp_path):
    """A directory that is not a git repo fails the scan. No narrower fallback."""
    with pytest.raises(AssertionError, match="git ls-files failed with exit"):
        tracked_python_files(tmp_path)

def test_git_missing_binary_and_empty_listing_are_loud(tmp_path, monkeypatch):
    """An empty listing and a missing git binary both fail instead of scanning less."""
    assert subprocess.run(["git", "init"], cwd=tmp_path, env=_git_env(), capture_output=True).returncode == 0
    with pytest.raises(AssertionError, match="no tracked Python files"):
        tracked_python_files(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(AssertionError, match="could not be started"):
        tracked_python_files(_REPO)

def test_shutdown_unsafe_count_is_rendered_by_loguru():
    """The unsafe-shutdown template renders its count. The aclose path is covered in test_runtime_lifecycle."""
    source = (_REPO / "src/video_transcript_api/api/runtime_shutdown.py").read_text(encoding="utf-8")
    template = next(
        node.args[0].value for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str) and "未能在关闭预算内响应取消" in node.args[0].value
    )
    from loguru._logger import Core, Logger

    # Isolated Logger: the process-wide logger also writes stderr, and this template is not ASCII.
    probe = Logger(core=Core(), exception=None, depth=0, record=False, lazy=False, colors=False,
                   raw=False, capture=True, patchers=[], extra={})
    captured: list[str] = []
    sink_id = probe.add(lambda message: captured.append(message), format="{message}")
    probe.error(template, 4)
    probe.remove(sink_id)
    assert captured and "4" in captured[0] and "%d" not in captured[0]
