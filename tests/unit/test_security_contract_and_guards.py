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


def tracked():
    return subprocess.check_output(['git', 'ls-files', '-z'], cwd=ROOT).decode().split('\0')[:-1]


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


def test_ignore_policy():
    root = (ROOT / '.dockerignore').read_text().splitlines()
    assert root == (ROOT / 'docker/.dockerignore').read_text().splitlines()
    assert root[0] == '*'
    for pattern in ('.env*', '**/.env*', 'config/config.jsonc', 'config/users.json', 'src/web/tests'):
        assert pattern in root
        assert not any(line.startswith('!') for line in root[root.index(pattern) + 1:])
    extensions = {p.suffix for p in (ROOT / 'src').rglob('*') if p.is_file() and 'tests' not in p.parts and '__pycache__' not in p.parts and not p.name.startswith('.env') and p.suffix not in ('.pyc', '.pyo')}
    assert all(f'!src/**/*{extension}' in root for extension in extensions)


def test_baseline_format():
    baseline = json.loads((ROOT / '.secrets.baseline').read_text())
    assert baseline['results']
    assert all(item['hashed_secret'] for items in baseline['results'].values() for item in items)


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
    for ignore_file in (ROOT / '.dockerignore', ROOT / 'docker/.dockerignore'):
        lines = ignore_file.read_text().splitlines()
        assert ignored(lines, 'src/foo/untracked_secret.bin')
        assert ignored(lines, 'src/api/.env.py')
        assert not ignored([line for line in lines if line not in ('.env*', '**/.env*')], 'src/api/.env.py')
        for name in ('.env', 'src/api/.env.py', 'config/config.jsonc', 'config/users.json', 'src/web/tests/example.js'):
            assert ignored(lines, name), name
        for path in (ROOT / 'src').rglob('*'):
            relative = path.relative_to(ROOT).as_posix()
            if not path.is_file() or any(part.startswith('.env') or part == '__pycache__' for part in path.parts) or path.suffix in ('.pyc', '.pyo') or relative.startswith('src/web/tests/'):
                continue
            assert not ignored(lines, relative), relative


def test_secret_scan_real_git(tmp_path):
    def git(*args):
        return subprocess.run(['git', *args], cwd=tmp_path, check=True, capture_output=True)

    def scan(*args):
        return subprocess.run([str(tmp_path / 'scan.sh'), *args], cwd=tmp_path, capture_output=True, text=True)

    git('init', '-q')
    shutil.copy2(ROOT / 'scripts/secret_scan.sh', tmp_path / 'scan.sh')
    # Construct synthetic high-entropy values at runtime, never store a credential fixture.
    first = hashlib.sha256(b'fixture-one').hexdigest()
    second = hashlib.sha256(b'fixture-two').hexdigest()
    (tmp_path / 'tracked.txt').write_text('password = "' + first + '"\n')
    (tmp_path / '.gitignore').write_text('ignored.txt\n')
    (tmp_path / 'ignored.txt').write_text('password = "' + second + '"\n')
    git('add', 'tracked.txt', '.gitignore')
    created = scan('--create-baseline')
    assert created.returncode == 0, created.stderr
    baseline = json.loads((tmp_path / '.secrets.baseline').read_text())
    assert baseline['results'].get('tracked.txt')
    assert 'ignored.txt' not in baseline['results']
    assert scan().returncode == 0
    (tmp_path / 'package-lock.json').write_text('password = "' + second + '"\n')
    result = scan()
    assert result.returncode != 0 and 'package-lock.json' in result.stderr
    (tmp_path / 'package-lock.json').unlink()
    (tmp_path / 'untracked.txt').write_text('password = "' + second + '"\n')
    result = scan()
    assert result.returncode != 0
    assert 'untracked.txt' in result.stderr
    assert first not in result.stderr and second not in result.stderr
    git('add', 'untracked.txt')
    assert scan().returncode != 0
    (tmp_path / 'untracked.txt').write_text('clean\n')
    result = scan()
    assert result.returncode != 0 and 'untracked.txt' in result.stderr
    assert second not in result.stderr
    (tmp_path / 'untracked.txt').unlink()
    (tmp_path / 'tracked.txt').write_text('password = "' + first + '"\npassword = "' + second + '"\n')
    result = scan()
    assert result.returncode != 0
    assert 'tracked.txt' in result.stderr
    assert first not in result.stderr and second not in result.stderr
