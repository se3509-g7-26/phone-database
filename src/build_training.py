"""Atomically rebuild the M7 training table from the M6 serving table.

One row per priced serving model (the unit of a prediction). Every feature is
taken as of the announcement: the model's own spec sheet and its brand's
prices from the previous calendar year. The run that built the table is kept
in training_build so the model card can name it.
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import math
import os
from pathlib import Path
import sqlite3
import sys

from db import DEFAULT_DB, ROOT, connect, utc_text, utf8_output

SQL = ROOT / 'sql'
QUERIES = SQL / 'queries'
DRILLS = {'lag': QUERIES / 'm7_training_lag_drill.sql'}
RECORD_BUILD = 'INSERT INTO training_build (run_id, built_at, row_count) VALUES (?, ?, ?)'
COUNT_ROWS = 'SELECT COUNT(*) FROM training_phone'


def price_ln(value):
    return math.log(value) if value is not None and value > 0 else None


def rebuild(database=DEFAULT_DB, *, run_id, drill=None):
    if not run_id:
        raise ValueError('a pipeline run id is required (run through run_pipeline.py or pass --run-id)')
    query = DRILLS[drill] if drill else QUERIES / 'm7_training.sql'
    with closing(connect(database)) as con, con:
        con.create_function('price_ln', 1, price_ln, deterministic=True)
        con.execute('BEGIN IMMEDIATE')
        con.execute('DROP TABLE IF EXISTS training_phone')
        con.execute('DROP TABLE IF EXISTS training_build')
        con.execute((SQL / 'training_schema.sql').read_text(encoding='utf-8'))
        con.execute((SQL / 'training_build_schema.sql').read_text(encoding='utf-8'))
        con.execute(query.read_text(encoding='utf-8'))
        count = con.execute(COUNT_ROWS).fetchone()[0]
        con.execute(RECORD_BUILD, (run_id, utc_text(datetime.now(timezone.utc)), count))
        return count


def main():
    utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=DEFAULT_DB)
    parser.add_argument('--run-id', default=os.environ.get('PHONE_PIPELINE_RUN_ID'))
    parser.add_argument('--drill', choices=DRILLS, help='Build the table wrongly in a scratch database')
    args = parser.parse_args()
    if args.drill and args.db.resolve() == DEFAULT_DB.resolve():
        parser.error('--drill requires a scratch database')
    try:
        count = rebuild(args.db, run_id=args.run_id, drill=args.drill)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f'FAILED: training build: {exc}', file=sys.stderr)
        return 1
    print(f'training_phone rows={count} run_id={args.run_id}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
