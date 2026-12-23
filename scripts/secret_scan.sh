#!/usr/bin/env bash
set -euo pipefail
python3 - "$@" <<'PY'
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

BASELINE = '.secrets.baseline'
# Untracked cache and tool directories are never commit candidates. A tracked file is
# always scanned, whatever directory it lives in; only the baseline itself is skipped.
excluded = re.compile(r'(^|/)(\.git|\.ruff_cache|\.pytest_cache|\.venv|__pycache__|node_modules|_gate-[a-z0-9.-]+-src)(/|$)')
# npm integrity hashes are not secrets. Dropping only strictly shaped integrity lines keeps lock
# files scanned for real credentials without churning the baseline on dependency updates.
LOCKFILES = ('package-lock.json', 'npm-shrinkwrap.json')
INTEGRITY = re.compile(r'^\s*"integrity":\s*"sha(?:256-[A-Za-z0-9+/]{43}=|384-[A-Za-z0-9+/]{64}|512-[A-Za-z0-9+/]{86}==)",?\s*$')


def ls_files(*args):
    output = subprocess.check_output(['git', 'ls-files', *args, '-z'])
    return {name.decode('utf-8', 'surrogateescape') for name in output.split(b'\0') if name}


def scan(root, files):
    output = subprocess.check_output([
        'uvx', '--python', '3.12', '--from', 'detect-secrets==1.5.0', 'detect-secrets', '-c', '1',
        'scan', '--no-verify', '--disable-filter', 'detect_secrets.filters.heuristic.is_lock_file', *files,
    ], cwd=root)
    data = json.loads(output)
    for filename, items in data['results'].items():
        if Path(filename).name in LOCKFILES:
            lines = (Path(root) / filename).read_text(encoding='utf-8').splitlines()
            data['results'][filename] = [item for item in items if not INTEGRITY.match(lines[item['line_number'] - 1])]
    return {**data, 'results': {filename: items for filename, items in data['results'].items() if items}}


def entries(data):
    return {(filename, item['type'], item['hashed_secret']) for filename, items in data['results'].items() for item in items}


def check(label, data, baseline):
    new = entries(data) - entries(baseline)
    for filename, kind, _ in sorted(new):
        print(f'New secret finding in {label}: {filename}: {kind}', file=sys.stderr)
    return bool(new)


tracked = ls_files('-c')
untracked = {name for name in ls_files('-o', '--exclude-standard') if not excluded.search(name)}
working = scan('.', sorted((tracked | untracked) - {BASELINE}))
if sys.argv[1:] == ['--create-baseline']:
    Path(BASELINE).write_text(json.dumps(working, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    print('Baseline created')
    sys.exit(0)
with open(BASELINE, encoding='utf-8') as f:
    working_baseline = json.load(f)
failed = check('working tree', working, working_baseline)

# The index is the snapshot of what would be committed. It is exported and scanned on its
# own and compared with its own baseline copy, so an unstaged baseline edit can never
# clear staged content.
index_baseline = {'results': {}}
if BASELINE in tracked:
    index_baseline = json.loads(subprocess.check_output(['git', 'show', ':' + BASELINE]))
with tempfile.TemporaryDirectory() as directory:
    subprocess.run(['git', 'checkout-index', '-a', '-f', '--ignore-skip-worktree-bits', f'--prefix={directory}/'], check=True)
    index = scan(directory, sorted(tracked - {BASELINE}))
failed = check('index', index, index_baseline) or failed
if failed:
    sys.exit(1)
print('Secret scan passed')
PY
