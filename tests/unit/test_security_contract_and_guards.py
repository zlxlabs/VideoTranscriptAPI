import base64
import fnmatch
from functools import lru_cache
import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ROOT_EXEMPT = {
    '.devcontainer', '.file-size-exceptions.json', '.gitattributes',
    '.python-version', 'AGENTS.md', 'BBDown', 'CHANGELOG.md', 'CLAUDE.md',
    'GOALS.md', 'LICENSE', 'README.en.md', 'README.md', 'REVIEW.md', 'TODOS.md', 'docs',
    'e2e', 'goals', 'test_cache_dir', 'tests',
}
ROOT_INPUTS = ('pyproject.toml', 'uv.lock', 'main.py')
# The single exception granted after a trailing exclusion.
PACKAGED_DATA = 'src/video_transcript_api/terminology/data/default_terms.json'
# Trailing exclusions: no ! line may follow any of them.
FINAL_EXCLUDED = (
    '.env*', '**/.env*', 'config/config.jsonc', 'config/users.json', '**/users.json',
    '**/config*.json*', '**/__pycache__', '**/*.pyc', '**/*.pyo', 'src/web/tests',
)


def tracked():
    return subprocess.check_output(['git', 'ls-files', '-z'], cwd=ROOT).decode().split('\0')[:-1]


def runtime_assets():
    """Tracked files the image must receive: src/ without the web test suite."""
    return [path for path in tracked() if path.startswith('src/') and not path.startswith('src/web/tests/')]


def test_contract_partition():
    data = (ROOT / 'THREAT-MODEL.md').read_bytes()
    assert 0 < len(data) <= 2048
    data.decode('utf-8')
    patterns = [line for line in (ROOT / '.gate/security-review-paths').read_text().splitlines() if line and not line.startswith('#')]
    files = tracked()
    assert all(any(fnmatch.fnmatchcase(path, pattern) for path in files) for pattern in patterns)
    assert all(path.split('/')[0] in ROOT_EXEMPT or any(fnmatch.fnmatchcase(path, p) for p in patterns) for path in files)


def context_copies_valid(text):
    copies = [line.split() for line in text.splitlines() if re.match(r'^\s*(COPY|ADD)\s', line, re.I) and '--from=' not in line]
    return copies == [['COPY', 'pyproject.toml', 'uv.lock', './'], ['COPY', 'src/', './src/'], ['COPY', 'main.py', './']]


def test_docker_copy_contract():
    text = (ROOT / 'docker/Dockerfile').read_text()
    assert context_copies_valid(text)
    for instruction in ('COPY . ./', 'ADD . ./', 'COPY main.py /wrong/'):
        assert not context_copies_valid(text + '\n' + instruction)
    assert not context_copies_valid(text.replace('COPY src/ ./src/', 'COPY src/ /wrong/'))


def ignore_lines():
    root = (ROOT / '.dockerignore').read_text().splitlines()
    assert root == (ROOT / 'docker/.dockerignore').read_text().splitlines()
    return root


def test_ignore_policy():
    root = ignore_lines()
    assert root[0] == '*'
    for pattern in FINAL_EXCLUDED:
        assert pattern in root
        assert not any(line.startswith('!') for line in root[root.index(pattern) + 1:])
    # Every re-inclusion is an exact path, so no local file can ride on a runtime suffix,
    # and the list is exactly the tracked runtime input: nothing missing, nothing stale.
    readded = [line[1:] for line in root if line.startswith('!')]
    assert all(not any(char in path for char in '*?[') for path in readded)
    assert sorted(readded) == sorted(ROOT_INPUTS + tuple(runtime_assets()))
    assert [line for line in root[root.index('**/data/**') + 1:] if line.startswith('!')] == ['!' + PACKAGED_DATA]


def test_baseline_format():
    baseline = json.loads((ROOT / '.secrets.baseline').read_text())
    assert baseline['results']
    assert all(item['hashed_secret'] for items in baseline['results'].values() for item in items)
    # Lock files stay out of the baseline: their integrity hashes are filtered, not reviewed.
    assert not any(Path(name).name in ('package-lock.json', 'npm-shrinkwrap.json') for name in baseline['results'])


@lru_cache(maxsize=None)
def _compile_docker_pattern(pattern):
    # Docker's ** spans directories; ordinary wildcards cannot cross '/'.
    out = ''
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if pattern[i:i + 3] == '**/':
            out += '(?:.*/)?'
            i += 3
        elif pattern[i:i + 2] == '**':
            out += '.*'
            i += 2
        elif char == '*':
            out += '[^/]*'
            i += 1
        elif char == '?':
            out += '[^/]'
            i += 1
        elif char == '[':
            end = pattern.index(']', i + 1)
            body = pattern[i + 1:end]
            if body.startswith('!'):
                body = r'\!' + body[1:]
            out += '[' + body + ']'
            i = end + 1
        else:
            out += re.escape(char)
            i += 1
    return re.compile(out)


def docker_match(pattern, path):
    return _compile_docker_pattern(pattern).fullmatch(path) is not None


def ignored(lines, path):
    parts = path.split('/')
    candidates = ['/'.join(parts[:i]) for i in range(1, len(parts) + 1)]
    result = False
    for line in lines:
        if not line or line.startswith('#'):
            continue
        negate = line.startswith('!')
        pattern = line[1:] if negate else line
        pattern = pattern.strip('/')
        if any(docker_match(pattern, candidate) for candidate in candidates):
            result = not negate
    return result


def test_docker_matching_and_runtime_assets():
    assert docker_match('[^a]', 'b') and not docker_match('[^a]', 'a')
    assert docker_match('[!a]', '!') and docker_match('[!a]', 'a')
    assert not docker_match('[!a]', 'b')
    never_in_context = (
        '.env', 'src/api/.env.py', 'config/config.jsonc', 'config/users.json',
        'src/web/tests/example.js', 'src/web/tests/nested/example.js',
        # Local files are excluded even when they use a runtime suffix: only exact paths return.
        'src/local.py', 'src/video_transcript_api/settings_local.py', 'src/web/static/local.js',
        'src/web/templates/local.html', 'src/web/static/local.css', 'src/web/static/local.png',
        'src/local_data.json', 'src/video_transcript_api/local.json',
        'src/video_transcript_api/data/cache.json',
        'src/video_transcript_api/terminology/data/local.json',
        'src/video_transcript_api/users.json', 'src/video_transcript_api/config.json',
        'src/video_transcript_api/config.prod.jsonc', 'src/video_transcript_api/config.json.bak',
        'src/video_transcript_api/__pycache__/app.cpython-311.pyc', 'src/video_transcript_api/app.pyc',
        'src/foo/untracked_secret.bin',
    )
    # Both ignore files are read through one loader that asserts they are identical.
    lines = ignore_lines()
    for name in never_in_context:
        assert ignored(lines, name), name
    # Even a .env file wrongly listed among the exact re-adds stays out, and only because
    # the trailing .env* exclusions come after the list.
    tail = lines.index('.env*')
    listed = lines[:tail] + ['!src/api/.env.py'] + lines[tail:]
    assert ignored(listed, 'src/api/.env.py')
    assert not ignored([line for line in listed if line not in ('.env*', '**/.env*')], 'src/api/.env.py')
    # The packaged data file is carried by its exact exception alone.
    assert not ignored(lines, PACKAGED_DATA)
    assert ignored([line for line in lines if line != '!' + PACKAGED_DATA], PACKAGED_DATA)
    # The real tree is walked, but only tracked files are runtime assets: local untracked
    # files (data dumps, caches) must not fail this check.
    assets = set(runtime_assets())
    for path in (ROOT / 'src').rglob('*'):
        relative = path.relative_to(ROOT).as_posix()
        if path.is_file() and relative in assets:
            assert not ignored(lines, relative), relative


def test_centralized_gate_v2_secret_scan_contract():
    """Secret scanning is enforced centrally by zlxlabs/gate@v2 preflight on PRs."""
    import json as _json
    import yaml as _yaml

    gate_doc = _yaml.safe_load((ROOT / ".github" / "workflows" / "gate.yml").read_text(encoding="utf-8"))
    on_block = gate_doc.get("on") or gate_doc.get(True) or {}
    assert "pull_request" in on_block
    jobs = gate_doc.get("jobs") or {}
    assert any(
        isinstance(job, dict) and job.get("uses") == "zlxlabs/gate/.github/workflows/gate-v2.yml@v2"
        for job in jobs.values()
    )
    baseline_raw = (ROOT / ".secrets.baseline").read_bytes()
    assert 0 < len(baseline_raw) < 1024 * 1024
    assert baseline_raw.endswith(b"\n")
    baseline = _json.loads(baseline_raw.decode("utf-8"))
    assert isinstance(baseline.get("results"), dict)
    assert isinstance(baseline.get("plugins_used"), list) and len(baseline["plugins_used"]) > 0
    assert isinstance(baseline.get("filters_used"), list) and len(baseline["filters_used"]) > 0
    filter_paths = {f.get("path") for f in baseline["filters_used"] if isinstance(f, dict)}
    assert "detect_secrets.filters.heuristic.is_lock_file" not in filter_paths
