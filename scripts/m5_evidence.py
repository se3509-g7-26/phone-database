"""Print M5 run history and source delay measurements without writing data.

The delay section compares the time each record describes with the time of
the landed file it arrived in (raw_file.retrieved_at, carried into every M2
table). It prints Markdown so the table can go straight into docs/pipeline.md.
"""
import argparse
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
import re
from statistics import median, quantiles
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from db import DEFAULT_DB, connect, parse_clock, utf8_output
from pipeline_policy import SOURCE_WINDOW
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

# The current GSMArena cell for one field, with the time its page was landed.
FIELD_SQL = """
    SELECT CAST(p.source_id AS INTEGER) AS gsm_id, s.value_raw, s.retrieved_at
    FROM phone p JOIN specification_current s USING (phone_key)
    WHERE s.source_field = ?
"""
REVISION_SQL = """
    SELECT (julianday(retrieved_at) - julianday(revision_at)) * 24
    FROM article_revision WHERE revision_at <= retrieved_at
"""
# "2025, March 25", "2025, February. Released ...", "2025, Q3" and "2025".
ANNOUNCED = re.compile(r'(\d{4})(?:,\s*(?:Q([1-4])|([A-Z][a-z]+)(?:\s+(\d{1,2}))?))?')
MONTHS = {name: number for number, name in enumerate(
    ('January', 'February', 'March', 'April', 'May', 'June', 'July', 'August',
     'September', 'October', 'November', 'December'), 1)}
# The most recently added catalog IDs, used to look for late additions.
NEWEST_IDS = 500


def announced(text):
    """Return (first day of the announced period, precision), or None."""
    match = ANNOUNCED.match(text or '')
    if not match:
        return None
    year, quarter, month, day = match.groups()
    if month in MONTHS:
        try:
            return date(int(year), MONTHS[month], int(day or 1)), 'day' if day else 'month'
        except ValueError:
            return None
    if quarter:
        return date(int(year), 3 * int(quarter) - 2, 1), 'quarter'
    return (date(int(year), 1, 1), 'year') if not month else None


def describe(values, unit):
    values = sorted(values)
    p90 = quantiles(values, n=10)[-1] if len(values) > 1 else values[0]
    return (f'n={len(values):,}; min {values[0]:,.1f} {unit}; median {median(values):,.1f} {unit}; '
            f'p90 {p90:,.1f} {unit}; max {values[-1]:,.1f} {unit}')


def delays(con):
    print('| Source | What the record describes | Measure | Result |')
    print('| --- | --- | --- | --- |')
    rows = con.execute(FIELD_SQL, ('year',)).fetchall()
    ages, coarse, future, unparsed, by_id = [], 0, 0, 0, []
    for gsm_id, text, retrieved in rows:
        parsed = announced(text)
        if not parsed or 'Exp.' in text or 'Expected' in text:
            unparsed += 1
            continue
        start, precision = parsed
        landed = parse_clock(retrieved).date()
        days = (landed - start).days
        by_id.append((gsm_id, days))
        if days < 0:
            future += 1
        elif precision in ('day', 'month'):
            ages.append(days)
        else:
            coarse += 1
    print(f'| GSMArena | announcement date (day or month precision) | landed date minus announcement '
          f'| {describe(ages, "d")}; {coarse:,} with year or quarter only; '
          f'{unparsed:,} not announced or expected; {future} announced after landing |')
    by_id.sort()
    newest = by_id[-NEWEST_IDS:]
    old = sum(days > 365 for _, days in newest)
    recent = sum(0 <= days <= 90 for _, days in newest)
    print(f'| GSMArena | catalog additions: the {len(newest)} highest model IDs '
          f'(IDs {newest[0][0]}–{newest[-1][0]}) | announcement age at landing '
          f'| {recent} within 90 days; {old} more than a year old |')
    statuses = [text or '' for _, text, _ in con.execute(FIELD_SQL, ('status',))]
    pending = sum(text.startswith(('Coming soon', 'Rumored')) for text in statuses)
    expected = sum('Exp. release' in text for text in statuses)
    print(f'| GSMArena | release status | pages that describe a future event and will be revised '
          f'| {pending} "Coming soon" or "Rumored"; {expected} with an expected release date |')
    hours = [row[0] for row in con.execute(REVISION_SQL)]
    window = SOURCE_WINDOW.total_seconds() / 3600
    if hours:
        fresh = sum(value <= window for value in hours)
        print(f'| Wikipedia | current revision timestamp | landed time minus revision time '
              f'| {describe([value / 24 for value in hours], "d")}; '
              f'{fresh} of {len(hours)} revised within {window:g} h before landing |')
    else:
        print('| Wikipedia | current revision timestamp | landed time minus revision time | no rows |')
    items = con.execute('SELECT COUNT(*) FROM wikidata_item').fetchone()[0]
    print(f'| Wikidata | nothing: the SPARQL result has no record timestamp | — '
          f'| {items:,} items; delay cannot be measured |')


def show(log, database):
    if Path(log).exists():
        with closing(connect(log, read_only=True)) as con:
            print(dict(con.execute(SUMMARY).fetchone()))
            for row in con.execute("""
                SELECT run_time, step, exit_code,
                       ROUND((julianday(finished_at) - julianday(started_at)) * 86400, 2) AS seconds,
                       CASE WHEN exit_code <> 0 THEN detail END AS failure_detail
                FROM pipeline_run ORDER BY started_at
            """):
                print(dict(row))
    else:
        print(f'No run log at {log}')
    with closing(connect(database, read_only=True)) as con:
        delays(con)


if __name__ == '__main__':
    utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--log', type=Path, default=DEFAULT_LOG)
    parser.add_argument('--db', type=Path, default=DEFAULT_DB)
    args = parser.parse_args()
    show(args.log, args.db)
