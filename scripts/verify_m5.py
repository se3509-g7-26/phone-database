"""Rebuild the database twice from the landed archive and check the M4 notebook.

M5 asks that `run_pipeline.py --skip-ingest` builds the whole database from
landed raw data, that two runs with the same --run-time give identical tables,
and that the M4 notebook still runs on a fresh build. This script does all
three in disposable folders and writes the result to docs/m5/fresh-build.json.
"""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import platform
import shutil
import sqlite3
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'scripts')]
from db import connect, utf8_output
from explore import database_hash
from pipeline_policy import SOURCES
from verify_m4 import NBCONVERT, generated_hashes, run_nbconvert

EVIDENCE = ROOT / 'docs' / 'm5' / 'fresh-build.json'
# nbconvert rewrites these in place. The notebook prints the database file's
# SHA-256 and execution times, which differ for any other database file even
# when every table is identical, so they are restored after the check.
RESTORED = (ROOT / 'notebooks' / 'm4_eda.ipynb', ROOT / 'docs' / 'm4' / 'notebook-verification.json')
STEP_SECONDS = """
    SELECT step, exit_code,
           ROUND((julianday(finished_at) - julianday(started_at)) * 86400, 1) AS seconds
    FROM pipeline_run ORDER BY started_at
"""
INSERT = 'INSERT INTO "'


def shown(path):
    path = Path(path).resolve()
    return path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else str(path)


def build(raw, folder, run_time):
    """Run the offline pipeline into an empty folder and return its step times."""
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)
    database, log = folder / 'phones.db', folder / 'pipeline_log.db'
    started = time.monotonic()
    result = subprocess.run(
        [sys.executable, 'src/run_pipeline.py', '--skip-ingest', '--raw', str(raw),
         '--db', str(database), '--log', str(log), '--run-time', run_time],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding='utf-8', errors='replace')
    seconds = round(time.monotonic() - started, 1)
    (folder / 'runner.txt').write_text(result.stdout, encoding='utf-8', newline='\n')
    if result.returncode:
        raise SystemExit(f'offline build in {folder} exited {result.returncode}; see runner.txt')
    with closing(connect(log, read_only=True)) as con:
        steps = [dict(row) for row in con.execute(STEP_SECONDS)]
    return database, dict(exit_code=result.returncode, wall_seconds=seconds, steps=steps,
                          closing_line=result.stdout.strip().splitlines()[-1])


def table_digests(database):
    """Hash every table from SQLite's own dump, so no SQL text is assembled here."""
    digests, rows = {}, {}
    with closing(connect(database, read_only=True)) as con:
        for line in con.iterdump():
            if line.startswith(INSERT):
                name = line[len(INSERT):line.index('"', len(INSERT))]
                rows[name] = rows.get(name, 0) + 1
            else:
                name = '(schema)'
            digests.setdefault(name, hashlib.sha256()).update(line.encode('utf-8') + b'\n')
    return {name: sha.hexdigest() for name, sha in sorted(digests.items())}, rows


def main():
    utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--raw', type=Path, default=ROOT / 'data' / 'raw')
    parser.add_argument('--work', type=Path, default=ROOT / 'tmp' / 'm5-fresh')
    parser.add_argument('--run-time', default='2026-11-30T09:00Z',
                        help='Pipeline clock for both builds (fixed, so the builds can be compared)')
    parser.add_argument('--skip-notebook', action='store_true')
    args = parser.parse_args()
    raw, work = args.raw.resolve(), args.work.resolve()
    landed = {source: sum(1 for _ in (raw / source).glob('*.meta.json')) for source in SOURCES}
    builds, digests, rows = {}, {}, {}
    for name in ('a', 'b'):
        database, builds[name] = build(raw, work / name, args.run_time)
        digests[name], rows[name] = table_digests(database)
        print(f'build {name}: {builds[name]["wall_seconds"]} s; '
              + ', '.join(f'{step["step"]}={step["seconds"]} s' for step in builds[name]['steps']))
    differing = sorted(name for name in digests['a'].keys() | digests['b'].keys()
                       if digests['a'].get(name) != digests['b'].get(name))
    evidence = dict(
        command='python src/run_pipeline.py --skip-ingest --run-time ' + args.run_time,
        raw=shown(raw), landed_responses=landed, python=platform.python_version(),
        sqlite=sqlite3.sqlite_version, builds=builds, tables=len(rows['a']),
        identical_tables=not differing, differing_tables=differing,
        table_rows=rows['a'], table_sha256=digests['a'])
    ok = not differing
    if not args.skip_notebook:
        fresh = work / 'a' / 'phones.db'
        saved = {path: path.read_bytes() for path in RESTORED}
        before = generated_hashes(), database_hash(fresh)
        started = time.monotonic()
        try:
            run_nbconvert(fresh)  # check=True: a failing cell raises here
            after = generated_hashes(), database_hash(fresh)
        finally:
            for path, body in saved.items():
                path.write_bytes(body)
        notebook = dict(command='python ' + ' '.join(NBCONVERT), database=shown(fresh),
                        executed_without_error=True,
                        seconds=round(time.monotonic() - started, 1),
                        figures_report_results_unchanged=before[0] == after[0],
                        database_unchanged=before[1] == after[1])
        evidence['m4_notebook'] = notebook
        ok = ok and all(value for key, value in notebook.items() if key.endswith('unchanged'))
    EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE.write_text(json.dumps(evidence, indent=2, ensure_ascii=False) + '\n',
                        encoding='utf-8', newline='\n')
    print(f'{"PASS" if ok else "FAIL"}: {len(rows["a"])} tables; identical={not differing}'
          + (f'; differing={differing}' if differing else '')
          + (f'; M4 notebook={evidence["m4_notebook"]}' if 'm4_notebook' in evidence else ''))
    return 0 if ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
