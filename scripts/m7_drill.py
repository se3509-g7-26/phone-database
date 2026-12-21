"""M7 failure drill: build the training table with LAG over filtered rows and record the STOP.

Copies the database to a scratch folder, runs build_training.py --drill lag and
validate_training.py on the copy, then the correct build and validation, and
writes the commands, messages and exit codes to docs/m7/training-drill.json.
"""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / 'data' / 'phones.db'
OUT = ROOT / 'docs' / 'm7' / 'training-drill.json'


def step(command):
    result = subprocess.run([sys.executable, *command], cwd=ROOT, capture_output=True, text=True,
                            encoding='utf-8', errors='replace', timeout=900)
    return {'command': 'python ' + ' '.join(command[:1] + ['--db', '<scratch copy>'] + command[3:]),
            'exit_code': result.returncode,
            'output': (result.stdout + result.stderr).strip().splitlines()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=DEFAULT_DB)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        scratch = Path(folder) / 'phones.db'
        shutil.copyfile(args.db, scratch)
        runs = {
            'broken': [step(['src/build_training.py', '--db', str(scratch), '--run-id', 'drill-lag',
                             '--drill', 'lag']),
                       step(['src/validate_training.py', '--db', str(scratch), '--run-id', 'drill-lag'])],
            'repaired': [step(['src/build_training.py', '--db', str(scratch), '--run-id', 'drill-fixed']),
                         step(['src/validate_training.py', '--db', str(scratch), '--run-id', 'drill-fixed'])],
        }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT, 'w', encoding='utf-8', newline='\n') as file:
        file.write(json.dumps({
            'what_we_broke': 'brand history from LAG over the brand\'s priced years (the previous row), '
                             'not from the calendar year before the announcement',
            **runs}, indent=2, ensure_ascii=False) + '\n')
    for name, steps in runs.items():
        for entry in steps:
            print(f'{name}: exit {entry["exit_code"]}  {entry["command"]}')
            for line in entry['output']:
                print('    ' + line)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
