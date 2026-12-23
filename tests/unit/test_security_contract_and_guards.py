import base64
import fnmatch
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
    'GOALS.md', 'LICENSE', 'README.en.md', 'README.md', 'TODOS.md', 'docs',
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


def docker_match(pattern, path):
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
    return re.fullmatch(out, path) is not None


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


def test_secret_scan_real_git(tmp_path):
    def git(*args):
        return subprocess.run(['git', *args], cwd=tmp_path, check=True, capture_output=True)

    def scan(*args):
        return subprocess.run([str(tmp_path / 'scan.sh'), *args], cwd=tmp_path, check=False, capture_output=True, text=True)

    def write(name, *secrets):
        (tmp_path / name).write_text(''.join('password = "' + secret + '"\n' for secret in secrets))

    git('init', '-q')
    shutil.copy2(ROOT / 'scripts/secret_scan.sh', tmp_path / 'scan.sh')
    # Synthetic high-entropy values are derived at runtime; no credential fixture is stored.
    first = hashlib.sha256(b'fixture-one').hexdigest()
    second = hashlib.sha256(b'fixture-two').hexdigest()
    digest = base64.b64encode(hashlib.sha512(b'fixture-package').digest()).decode()
    (tmp_path / '.gitignore').write_text('ignored.txt\n')
    write('tracked.txt', first)
    write('ignored.txt', second)
    git('add', 'tracked.txt', '.gitignore')

    # A tracked secret is baselined; the ignored file is never scanned.
    created = scan('--create-baseline')
    assert created.returncode == 0, created.stderr
    baseline = json.loads((tmp_path / '.secrets.baseline').read_text())
    assert baseline['results'].get('tracked.txt')
    assert 'ignored.txt' not in baseline['results']
    assert first not in created.stderr and second not in created.stderr
    # Without a staged baseline the index is compared with an empty set.
    result = scan()
    assert result.returncode != 0 and 'in index: tracked.txt' in result.stderr
    assert first not in result.stderr
    git('add', '.secrets.baseline')
    assert scan().returncode == 0

    # Lock files: a strictly shaped integrity hash is not a finding ...
    (tmp_path / 'package-lock.json').write_text(json.dumps({'packages': {'node_modules/x': {
        'integrity': 'sha512-' + digest,
        'resolved': 'https://registry.npmjs.org/x/-/x-1.0.0.tgz',
    }}}, indent=2) + '\n')
    assert scan().returncode == 0
    # ... but a credential anywhere else in the lock file is, and so is a malformed hash.
    (tmp_path / 'package-lock.json').write_text(json.dumps({'packages': {'node_modules/x': {
        'integrity': 'sha512-' + digest,
        'resolved': 'https://user:' + second + '@registry.example/x.tgz',
    }}}, indent=2) + '\n')
    result = scan()
    assert result.returncode != 0 and 'package-lock.json' in result.stderr
    (tmp_path / 'package-lock.json').write_text(json.dumps({'integrity': 'sha512-' + digest.rstrip('=')}, indent=2) + '\n')
    result = scan()
    assert result.returncode != 0 and 'package-lock.json' in result.stderr
    assert second not in result.stderr and digest not in result.stderr
    (tmp_path / 'package-lock.json').unlink()

    write('untracked.txt', second)
    result = scan()
    assert result.returncode != 0 and 'in working tree: untracked.txt' in result.stderr
    # A staged secret hidden by a cleaned working tree is still read from the index snapshot.
    git('add', 'untracked.txt')
    (tmp_path / 'untracked.txt').write_text('clean\n')
    result = scan()
    assert result.returncode != 0 and 'in index: untracked.txt' in result.stderr
    assert 'in working tree: untracked.txt' not in result.stderr
    assert second not in result.stderr
    # A baseline refreshed only in the working tree does not clear the staged secret.
    write('untracked.txt', second)
    assert scan('--create-baseline').returncode == 0
    result = scan()
    assert result.returncode != 0 and 'in index: untracked.txt' in result.stderr
    assert 'in working tree: untracked.txt' not in result.stderr
    # Only the staged baseline, the copy that would be committed, clears it.
    git('add', '.secrets.baseline')
    assert scan().returncode == 0

    # A second secret in an already baselined file is new.
    write('tracked.txt', first, second)
    result = scan()
    assert result.returncode != 0 and 'tracked.txt' in result.stderr
    assert first not in result.stderr and second not in result.stderr
    write('tracked.txt', first)
    assert scan().returncode == 0

    # Tracked files are scanned wherever they live; cache directories only excuse untracked files.
    (tmp_path / 'node_modules').mkdir()
    write('node_modules/dep.js', second)
    assert scan().returncode == 0
    git('add', 'node_modules/dep.js')
    result = scan()
    assert result.returncode != 0
    assert 'in working tree: node_modules/dep.js' in result.stderr
    assert 'in index: node_modules/dep.js' in result.stderr
    assert second not in result.stderr
