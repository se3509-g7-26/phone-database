"""Print M5 run history and source delay measurements without writing data."""
import argparse
from contextlib import closing
from pathlib import Path
from statistics import median
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from db import DEFAULT_DB, connect
from run_pipeline import DEFAULT_LOG

SUMMARY = """
    WITH runs AS (
        SELECT run_id, MIN(run_time) AS run_time, MAX(exit_code <> 0) AS failed
        FROM pipeline_run WHERE trigger = 'scheduled' GROUP BY run_id
    )
    SELECT MIN(run_time) AS first_run, MAX(run_time) AS last_run,
           COUNT(*) AS runs, COUNT(DISTINCT date(run_time, '+3 hours')) AS local_days,
           COALESCE(SUM(failed), 0) AS failed_runs,
           (SELECT GROUP_CONCAT(step || '=' || exit_code, ', ') FROM (
                SELECT DISTINCT step, exit_code FROM pipeline_run
                WHERE trigger = 'scheduled' AND exit_code <> 0
                ORDER BY step, exit_code
           )) AS failure_codes
    FROM runs
"""


def show(log, database):
    with closing(connect(log, read_only=True)) as con:
        print(dict(con.execute(SUMMARY).fetchone()))
        for row in con.execute("""
            SELECT run_time, step, exit_code,
                   ROUND((julianday(finished_at) - julianday(started_at)) * 86400, 2) AS seconds,
                   CASE WHEN exit_code <> 0 THEN detail END AS failure_detail
            FROM pipeline_run ORDER BY started_at
        """):
            print(dict(row))
    with closing(connect(database, read_only=True)) as con:
        delays = [row[0] for row in con.execute("""
            SELECT (julianday(retrieved_at) - julianday(revision_at)) * 24
            FROM article_revision WHERE revision_at <= retrieved_at
        """)]
        if delays:
            print(f'Wikipedia revision age at retrieval: n={len(delays)}, '
                  f'median={median(delays):.1f}h, max={max(delays):.1f}h')
        else:
            print('Wikipedia revision age: no measurable rows')
        models = con.execute("""
            SELECT COUNT(*),
                   MIN(CAST(substr(retrieved_at, 1, 4) AS INTEGER) - number),
                   MAX(CAST(substr(retrieved_at, 1, 4) AS INTEGER) - number)
            FROM specification_clean WHERE source_field = 'year' AND number_flag = 'ok'
        """).fetchone()
        print(f'GSMArena announcement year versus retrieval year: '
              f'n={models[0]}, min={models[1]}, max={models[2]} calendar years')
        print('Wikidata: M1 query does not return a record timestamp')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--log', type=Path, default=DEFAULT_LOG)
    parser.add_argument('--db', type=Path, default=DEFAULT_DB)
    args = parser.parse_args()
    show(args.log, args.db)
