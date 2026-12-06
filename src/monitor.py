"""Check scheduled runs and catalog acquisition independently, read-only."""
import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3

from db import DEFAULT_DB, ROOT, connect, parse_clock, utc_text, utf8_output
from pipeline_policy import INTERVAL, MODEL_WINDOW, SOURCES, SOURCE_WINDOW, source_freshness
from run_pipeline import DEFAULT_LOG, STEPS

# Two intervals: one failed or missed run is tolerated here, two are not.
SUCCESS_AGE = 2 * INTERVAL
# One 8h interval plus 2h for a late start; more means that a slot was missed.
MAX_GAP_HOURS = 10
# Keep the previous two weeks visible, including a planned recovery exercise.
GAP_LOOKBACK = timedelta(days=14)
# Inspect one week of expected acquisitions (three a day), starting at schedule adoption.
PERIODS = 7 * 3
# Runs start at 06:10, 14:10 and 22:10 Europe/Istanbul (UTC+3), so 03:10 UTC is a slot.
SLOT_ZERO = datetime(1970, 1, 1, 3, 10, tzinfo=timezone.utc)
# The independent monitor starts four hours after the pipeline; a run takes about 2h20.
SLOT_GRACE = timedelta(hours=4)


def scheduled_checks(log, now):
    stamp = utc_text(now)
    with closing(connect(log, read_only=True)) as con:
        first, last_attempt = con.execute("""
            SELECT MIN(run_time), MAX(run_time) FROM pipeline_run
            WHERE trigger = 'scheduled' AND run_time <= ?
        """, (stamp,)).fetchone()
        latest = con.execute("""
            SELECT MAX(run_time) FROM (
                SELECT MIN(run_time) AS run_time
                FROM pipeline_run
                WHERE trigger = 'scheduled' AND run_time <= ? AND finished_at <= ?
                  AND step IN (SELECT value FROM json_each(?))
                GROUP BY run_id HAVING COUNT(*) = ? AND SUM(exit_code <> 0) = 0
            )
        """, (stamp, stamp, json.dumps(STEPS), len(STEPS))).fetchone()[0]
        gap = con.execute("""
            WITH runs AS (
                SELECT DISTINCT run_time FROM pipeline_run
                WHERE trigger = 'scheduled' AND run_time <= ?
            ), edges AS (
                SELECT run_time, LAG(run_time) OVER (ORDER BY run_time) AS prior FROM runs
            )
            SELECT prior, run_time FROM edges
            WHERE run_time >= ? AND (julianday(run_time)-julianday(prior))*24 > ?
            ORDER BY run_time DESC LIMIT 1
        """, (stamp, utc_text(now - GAP_LOOKBACK), MAX_GAP_HOURS)).fetchone()
    recent = bool(latest and parse_clock(latest) >= now - SUCCESS_AGE)
    trailing = not last_attempt or now - parse_clock(last_attempt) > timedelta(hours=MAX_GAP_HOURS)
    gap_detail = f'{gap[0]} → {gap[1]}' if gap else f'last attempt={last_attempt or "none"}'
    return first, (
        ('last success', recent, f'last complete scheduled success={latest or "none"}'),
        ('gaps', not gap and not trailing, gap_detail),
    )


def slot_for(stamp):
    return SLOT_ZERO + (stamp - SLOT_ZERO) // INTERVAL * INTERVAL


ENTITY_COVERAGE_SQL = """
    WITH expected(source, source_id) AS (
        SELECT 'gsmarena', value FROM json_each(?)
        UNION ALL SELECT 'wikidata', value FROM json_each(?)
        UNION ALL SELECT 'wikipedia', value FROM json_each(?)
    )
    SELECT source, COUNT(*) FROM expected
    WHERE CASE source
        WHEN 'gsmarena' THEN NOT EXISTS (
            SELECT 1 FROM phone p JOIN phone_snapshot s USING(phone_key)
            WHERE p.source_id = expected.source_id AND s.retrieved_at BETWEEN ? AND ?
        )
        WHEN 'wikidata' THEN NOT EXISTS (
            SELECT 1 FROM wikidata_item WHERE source_id = expected.source_id
              AND retrieved_at BETWEEN ? AND ?
        )
        WHEN 'wikipedia' THEN NOT EXISTS (
            SELECT 1 FROM wikipedia_article WHERE source_id = expected.source_id
              AND retrieved_at BETWEEN ? AND ?
        )
    END
    GROUP BY source
"""


def missing_entities(con, inventory, lower_model, lower_wikimedia, upper):
    params = (*(json.dumps(inventory[source]) for source in SOURCES),
              lower_model, upper, lower_wikimedia, upper, lower_wikimedia, upper)
    return dict(con.execute(ENTITY_COVERAGE_SQL, params))


def completeness(con, now, first_attempt, inventory):
    if not first_attempt:
        return False, 'no scheduled acquisition baseline'
    end = slot_for(now - SLOT_GRACE)
    first = max(slot_for(parse_clock(first_attempt)), end - (PERIODS - 1) * INTERVAL)
    step = int(INTERVAL.total_seconds())
    missing_slots = []
    if end >= first:
        missing_slots = con.execute("""
            WITH RECURSIVE calendar(period) AS (
                VALUES (?)
                UNION ALL
                SELECT period + ? FROM calendar WHERE period < ?
            ), expected(source) AS (
                VALUES (?), (?), (?)
            )
            SELECT datetime(period, 'unixepoch'), expected.source
            FROM calendar CROSS JOIN expected
            WHERE NOT EXISTS (
                SELECT 1 FROM raw_file
                WHERE source = expected.source
                  AND retrieved_at >= strftime('%Y-%m-%dT%H:%M:%f000Z', period, 'unixepoch')
                  AND retrieved_at < strftime('%Y-%m-%dT%H:%M:%f000Z', period + ?, 'unixepoch')
                  AND retrieved_at <= ?
            )
            ORDER BY period, expected.source
        """, (int(first.timestamp()), step, int(end.timestamp()), *SOURCES, step, utc_text(now))).fetchall()
    if not inventory:
        return False, f'no current catalog inventory; missing source slots={len(missing_slots)}'
    missing = missing_entities(con, inventory, '', '', utc_text(now))
    missing_ids = missing.get('gsmarena', 0)
    wiki_detail = ', '.join(f'{source}={missing.get(source, 0)}/{len(inventory[source])}'
                            for source in SOURCES[1:])
    examples = ', '.join(f'{row[0]}Z/{row[1]}' for row in missing_slots[:3])
    return not (missing_slots or missing), (
        f'missing models={missing_ids}/{len(inventory["gsmarena"])}; '
        f'missing Wikimedia entities {wiki_detail}; missing 8-hour source slots={len(missing_slots)}'
        + (f' ({examples})' if examples else '')
    )


def freshness(con, now, inventory):
    latest = source_freshness(con, utc_text(now))
    stale_sources = [source for source in SOURCES
                     if latest.get(source, '') < utc_text(now - SOURCE_WINDOW)]
    stale = missing_entities(con, inventory, utc_text(now - MODEL_WINDOW),
                             utc_text(now - SOURCE_WINDOW), utc_text(now)) if inventory else {}
    stale_detail = ', '.join(f'{source}={stale.get(source, 0)}/{len(inventory[source])}'
                             for source in SOURCES) if inventory else 'no active inventory'
    return bool(inventory) and not (stale_sources or stale), (
        f'stale sources={",".join(stale_sources) or "none"}; '
        f'entities outside refresh windows: {stale_detail}'
    )


def monitor(database, log, inventory_path, now):
    errors = (OSError, sqlite3.Error, ValueError, KeyError, TypeError, RuntimeError)
    try:
        first, checks = scheduled_checks(log, now)
    except errors as exc:
        first = None
        checks = (('last success', False, str(exc)), ('gaps', False, str(exc)))
    checks = list(checks)
    inventory_error = ''
    try:
        record = json.loads(inventory_path.read_bytes())
        inventory = dict(zip(SOURCES, (record['ids'], record['wikidata_ids'],
                                       record['wikipedia_ids'])))
        if any(not isinstance(ids, list) or not ids or any(not isinstance(key, str) for key in ids)
               for ids in inventory.values()):
            raise ValueError('invalid active model inventory')
        if parse_clock(record['run_time']) > now:
            raise ValueError('active inventory is later than the monitor clock')
    except errors as exc:
        inventory = []
        inventory_error = f'; inventory: {exc}'
    try:
        with closing(connect(database, read_only=True)) as con:
            for name, check, args in (
                ('completeness', completeness, (now, first, inventory)),
                ('freshness', freshness, (now, inventory)),
            ):
                try:
                    ok, detail = check(con, *args)
                    checks.append((name, ok, detail + inventory_error))
                except errors as exc:
                    checks.append((name, False, str(exc)))
    except errors as exc:
        checks.extend((name, False, str(exc)) for name in ('completeness', 'freshness'))
    for name, ok, detail in checks:
        print(f'{"PASS" if ok else "ALARM"} {name}: {detail}')
    return int(any(not ok for _, ok, _ in checks))


def main():
    utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--now', type=parse_clock)
    parser.add_argument('--db', type=Path, default=DEFAULT_DB)
    parser.add_argument('--log', type=Path, default=DEFAULT_LOG)
    parser.add_argument('--inventory', type=Path,
                        default=ROOT / 'data' / 'discovery' / 'm5_active_models.json')
    args = parser.parse_args()
    return monitor(args.db, args.log, args.inventory, args.now or datetime.now(timezone.utc))


if __name__ == '__main__':
    raise SystemExit(main())
