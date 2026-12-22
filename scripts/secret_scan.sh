#!/usr/bin/env bash
set -euo pipefail
python3 - "$@" <<'PY'
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

excluded = re.compile(r'(^|/)(\.git|\.ruff_cache|\.pytest_cache|\.venv|__pycache__|node_modules|_gate-[a-z0-9.-]+-src)(/|$)|^\.secrets\.baseline$')
files = set()
for args in (['-c'], ['-o', '--exclude-standard']):
    output = subprocess.check_output(['git', 'ls-files', *args, '-z'])
    files.update(name.decode('utf-8', 'surrogateescape') for name in output.split(b'\0') if name)
files = sorted(name for name in files if not excluded.search(name))
scan = subprocess.run(['uvx', '--python', '3.12', '--from', 'detect-secrets==1.5.0', 'detect-secrets', '-c', '1', 'scan', '--no-verify', '--disable-filter', 'detect_secrets.filters.heuristic.is_lock_file', *files], check=True, stdout=subprocess.PIPE)
current = json.loads(scan.stdout)
staged = subprocess.check_output(['git', 'diff', '--cached', '--name-only', '--diff-filter=ACMR', '-z'])
with tempfile.TemporaryDirectory() as directory:
    paths = {}
    for raw in staged.split(b'\0'):
        if not raw:
            continue
        name = raw.decode('utf-8', 'surrogateescape')
        if excluded.search(name):
            continue
        target = Path(directory) / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(subprocess.check_output(['git', 'show', ':' + name]))
        paths[name] = name
    if paths:
        index_scan = subprocess.run(['uvx', '--python', '3.12', '--from', 'detect-secrets==1.5.0', 'detect-secrets', '-c', '1', 'scan', '--no-verify', '--disable-filter', 'detect_secrets.filters.heuristic.is_lock_file', *paths], cwd=directory, check=True, stdout=subprocess.PIPE)
        for filename, items in json.loads(index_scan.stdout)['results'].items():
            current['results'].setdefault(paths[filename], []).extend(items)
if sys.argv[1:] == ['--create-baseline']:
    with open('.secrets.baseline', 'w', encoding='utf-8') as f:
        json.dump(current, f, indent=2, sort_keys=True)
        f.write('\n')
    print('Baseline created')
    sys.exit(0)
with open('.secrets.baseline', encoding='utf-8') as f:
    baseline = json.load(f)
def entries(data):
    return {(filename, item['type'], item['hashed_secret']) for filename, items in data['results'].items() for item in items}
new = entries(current) - entries(baseline)
for filename, kind, _ in sorted(new):
    print(f'New secret finding: {filename}: {kind}', file=sys.stderr)
if new:
    sys.exit(1)
print('Secret scan passed')
PY
