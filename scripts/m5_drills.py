"""Run two M5 failure drills on the real landed archive, in a disposable copy.

1. An old file re-loaded: a copy of a real GSMArena page, landed one day
   before the original with a different name, must not replace the newer name.
2. A step that fails: a broken Wikidata response makes load.py fail; the
   runner must stop there with load's exit code, and the database must be
   byte-for-byte unchanged.

The real data/raw is never written. Its files are hard-linked (or copied)
into tmp/m5-drills/raw, the drill responses are added there, and the drills
use their own database and run log. Evidence goes to docs/m5/drills.json.
"""
import argparse
from contextlib import closing
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from checks import write_landed
from db import connect, parse_clock, utc_text, utf8_output
from pipeline_policy import SOURCES

EVIDENCE = ROOT / 'docs' / 'm5' / 'drills.json'
RUN_ROWS = 'SELECT step, exit_code FROM pipeline_run WHERE run_id = ? ORDER BY started_at'
LAST_RUN = 'SELECT run_id FROM pipeline_run ORDER BY started_at DESC LIMIT 1'
# The phone with the lowest key that has a single snapshot, so the drill adds the second.
TARGET = """
    SELECT p.phone_key, p.source_id, p.name, p.retrieved_at, r.url
    FROM phone p JOIN raw_file r USING (file_key)
    WHERE (SELECT COUNT(*) FROM phone_snapshot s WHERE s.phone_key = p.phone_key) = 1
    ORDER BY p.phone_key LIMIT 1
"""
PHONE = 'SELECT name, retrieved_at FROM phone WHERE phone_key = ?'
SNAPSHOTS = 'SELECT COUNT(*) FROM phone_snapshot WHERE phone_key = ?'
H1 = re.compile(rb'(<h1[^>]*>)(.*?)(</h1>)', re.S)


def mirror(raw, target):
    """Hard-link every landed file into target; copy if linking is not possible."""
    if target.exists():
        shutil.rmtree(target)
    linked = copied = 0
    for source in SOURCES:
        (target / source).mkdir(parents=True)
        for path in (raw / source).iterdir():
            if path.is_file():
                try:
                    os.link(path, target / source / path.name)
                    linked += 1
                except OSError:
                    shutil.copy2(path, target / source / path.name)
                    copied += 1
    return dict(linked=linked, copied=copied)


def pipeline(work, run_time):
    result = subprocess.run(
        [sys.executable, 'src/run_pipeline.py', '--skip-ingest', '--raw', str(work / 'raw'),
         '--db', str(work / 'phones.db'), '--log', str(work / 'pipeline_log.db'),
         '--run-time', run_time],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding='utf-8', errors='replace')
    with closing(connect(work / 'pipeline_log.db', read_only=True)) as con:
        run_id = con.execute(LAST_RUN).fetchone()[0]
        rows = [list(row) for row in con.execute(RUN_ROWS, (run_id,))]
    lines = result.stdout.strip().splitlines()
    return dict(exit_code=result.returncode, run_id=run_id, log_rows=rows,
                closing_line=lines[-1] if lines else '')


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def landed_file(raw, url):
    for meta in (raw / 'gsmarena').glob('*.meta.json'):
        if json.loads(meta.read_bytes())['url'] == url:
            return meta.with_name(meta.name.replace('.meta.json', '.html'))
    raise SystemExit(f'no landed file for {url}')


def main():
    utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--raw', type=Path, default=ROOT / 'data' / 'raw')
    parser.add_argument('--work', type=Path, default=ROOT / 'tmp' / 'm5-drills')
    parser.add_argument('--run-time', default='2026-11-30T09:00Z')
    args = parser.parse_args()
    raw, work = args.raw.resolve(), args.work.resolve()
    if work == raw or raw in work.parents or work in raw.parents:
        raise SystemExit('the drill folder must be outside the real raw folder')
    work.mkdir(parents=True, exist_ok=True)
    for name in ('phones.db', 'pipeline_log.db'):
        (work / name).unlink(missing_ok=True)
    evidence = dict(raw_mirror=mirror(raw, work / 'raw'), run_time=args.run_time)
    baseline = pipeline(work, args.run_time)
    evidence['baseline'] = baseline
    if baseline['exit_code']:
        raise SystemExit(f'baseline build failed: {baseline}')

    # Drill 1: an older copy of a real page arrives after the newer one is loaded.
    with closing(connect(work / 'phones.db', read_only=True)) as con:
        phone_key, source_id, name, retrieved, url = con.execute(TARGET).fetchone()
        snapshots = con.execute(SNAPSHOTS, (phone_key,)).fetchone()[0]
    body = landed_file(work / 'raw', url).read_bytes()
    old_body, replaced = H1.subn(lambda m: m[1] + b'DRILL older copy' + m[3], body, count=1)
    if not replaced:
        raise SystemExit(f'no <h1> in the landed page for {url}')
    older = utc_text(parse_clock(retrieved) - timedelta(days=1))
    write_landed(work / 'raw', 'gsmarena', 'drill_older_copy.html', old_body, url, older)
    run = pipeline(work, args.run_time)
    with closing(connect(work / 'phones.db', read_only=True)) as con:
        after_name, after_retrieved = con.execute(PHONE, (phone_key,)).fetchone()
        after_snapshots = con.execute(SNAPSHOTS, (phone_key,)).fetchone()[0]
    evidence['old_file_reloaded'] = dict(
        gsmarena_id=source_id, url=url, newer_retrieved_at=retrieved, older_copy_retrieved_at=older,
        name_before=name, name_after=after_name, current_retrieved_at_after=after_retrieved,
        snapshots_before=snapshots, snapshots_after=after_snapshots, run=run,
        passed=run['exit_code'] == 0 and after_name == name and after_retrieved == retrieved
        and after_snapshots == snapshots + 1)

    # Drill 2: load.py fails on a broken landed response; nothing after it runs.
    before = sha256(work / 'phones.db')
    broken = write_landed(work / 'raw', 'wikidata', 'drill_broken.json', '{broken',
                          'https://query.wikidata.org/sparql', utc_text(parse_clock(args.run_time)))
    run = pipeline(work, args.run_time)
    after = sha256(work / 'phones.db')
    broken.unlink()
    broken.with_suffix('.meta.json').unlink()
    evidence['step_fails'] = dict(
        injected='tmp/m5-drills/raw/wikidata/drill_broken.json containing "{broken"', run=run,
        database_sha256_before=before, database_sha256_after=after,
        passed=run['exit_code'] == 1 and run['log_rows'] == [['src/load.py', 1]] and before == after)

    EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE.write_text(json.dumps(evidence, indent=2, ensure_ascii=False) + '\n',
                        encoding='utf-8', newline='\n')
    for drill in ('old_file_reloaded', 'step_fails'):
        print(f'{"PASS" if evidence[drill]["passed"] else "FAIL"} {drill}: {evidence[drill]["run"]}')
    return 0 if all(evidence[d]['passed'] for d in ('old_file_reloaded', 'step_fails')) else 1


if __name__ == '__main__':
    raise SystemExit(main())
