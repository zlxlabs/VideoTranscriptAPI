import fnmatch
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ROOT_EXEMPT = {
    '.devcontainer', '.file-size-exceptions.json', '.gitattributes', '.gitignore',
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


def test_docker_copy_contract():
    text = (ROOT / 'docker/Dockerfile').read_text()
    copies = [line.split() for line in text.splitlines() if re.match(r'^\s*(COPY|ADD)\s', line, re.I) and '--from=' not in line]
    assert all(parts[0].upper() == 'COPY' and parts[1] not in ('.', './') for parts in copies)
    assert copies == [['COPY', 'pyproject.toml', 'uv.lock', './'], ['COPY', 'src/', './src/'], ['COPY', 'main.py', './']]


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
