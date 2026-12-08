"""Measure the M6 design against a read-only project database."""
import argparse
from contextlib import closing
import json
from math import isclose
from pathlib import Path
import sqlite3
from statistics import mean, median
import tempfile
from time import perf_counter

from build_serving import COHORT, DDL, QUERIES
from db import DEFAULT_DB, connect
from explore import coverage, grouped, read_cohort

BRAND_PRICES = """
SELECT brand, COUNT(*) AS catalog_n, SUM(price_n) AS price_n,
       SUM(price_eur_sum) / NULLIF(SUM(price_n), 0) AS mean_eur
FROM serving_phone GROUP BY brand ORDER BY brand
"""
COVERAGE = """
SELECT brand, announcement_year, COUNT(*) AS catalog_n, SUM(price_n) AS price_n,
       SUM(ram_price_n) AS joint_n, 1.0 * SUM(price_n) / COUNT(*) AS price_coverage,
       MIN(valid_brand_year) AS eligible
FROM serving_phone GROUP BY brand, announcement_year ORDER BY brand, announcement_year
"""
RAM_PRICES = """
SELECT phone_key, brand, announcement_year, ram_gb, price_eur_sum, display_in
FROM serving_phone WHERE ram_price_n = 1 ORDER BY phone_key
"""
QUESTIONS = {
    'Q1 Brand mean EUR catalog price': BRAND_PRICES,
    'Q2 Annual price and RAM-price coverage': COVERAGE,
    'Q3 RAM and EUR catalog price pairs': RAM_PRICES,
}


def plan_and_time(con, sql):
    explain = 'EXPLAIN QUERY PLAN ' + sql
    plan = ' | '.join(row[3] for row in con.execute(explain))
    con.execute(sql).fetchall()
    samples = []
    for _ in range(5):
        start = perf_counter()
        con.execute(sql).fetchall()
        samples.append((perf_counter() - start) * 1000)
    print(f'  plan: {plan}\n  median: {median(samples):.3f} ms')


def compare_answers(con):
    core = read_cohort(con, COHORT)
    core_prices = []
    for (brand,), rows in sorted(grouped(core, ('brand',)).items()):
        prices = [r['price'] for r in rows if r['price'] is not None]
        core_prices.append((brand, len(rows), len(prices), mean(prices) if prices else None))
    serving_prices = [tuple(row) for row in con.execute(BRAND_PRICES)]
    core_coverage = [tuple(r[k] for k in ('brand', 'year', 'catalog_n', 'price_n', 'joint_n',
                                          'price_coverage', 'eligible')) for r in coverage(core, COHORT)]
    core_pairs = [tuple(r[k] for k in ('phone_key', 'brand', 'year', 'ram', 'price', 'display_in'))
                  for r in core if r['price'] is not None and r['ram'] is not None]
    matching_prices = len(core_prices) == len(serving_prices) and all(
        a[:3] == b[:3] and (a[3] == b[3] or (
            a[3] is not None and b[3] is not None and isclose(a[3], b[3], rel_tol=1e-12)))
        for a, b in zip(core_prices, serving_prices)
    )
    if (not matching_prices or core_coverage != [tuple(row) for row in con.execute(COVERAGE)]
            or core_pairs != [tuple(row) for row in con.execute(RAM_PRICES)]):
        raise ValueError('serving and cleaned-core query results differ')
    print('Q1 core = serving (brand, catalog n, price n, mean EUR)')
    for brand, catalog, priced, value in serving_prices:
        print(f'  {brand}: {catalog}, {priced}, {value:.3f}' if value is not None else
              f'  {brand}: {catalog}, {priced}, unavailable')
    print(f'Q2 core = serving: {len(core_coverage)} observed brand-years, '
          f'{sum(not row[-1] for row in core_coverage)} below coverage')
    print(f'Q3 core = serving: {len(core_pairs)} paired models')


# Growth is measured over the most recent week of landings, which the eight-hour
# schedule produced. The whole span since M1 would include the seven weeks before
# scheduling started, when nothing was landed, and understate the rate.
GROWTH_DAYS = 7


def growth(con, count):
    last, added = con.execute("""
        SELECT MAX(retrieved_at),
               (SELECT COUNT(*) FROM specification
                WHERE retrieved_at > strftime('%Y-%m-%dT%H:%M:%fZ', (SELECT MAX(retrieved_at) FROM specification),
                                              '-' || :days || ' days'))
        FROM specification
    """, {'days': GROWTH_DAYS}).fetchone()
    if not last or not added:
        print(f'Growth: no specification rows landed in the last {GROWTH_DAYS} days')
        return
    rate = added / GROWTH_DAYS
    print(f'Growth: specification, {added:,} rows landed in the {GROWTH_DAYS} days before {last[:16]}Z, '
          f'{rate:,.2f} rows/day; {99 * count / rate:,.0f} more days to 100x at this rate')


def benchmark(con):
    source = con.execute("""
        SELECT retrieved_at, name, brand, announcement_year, price_eur_sum, price_n,
               ram_gb, storage_gb, display_in, valid_brand_year
        FROM serving_phone ORDER BY phone_key
    """).fetchall()
    copies = 100
    with tempfile.TemporaryDirectory() as directory:
        file = Path(directory) / 'serving.db'
        # Scratch-only connection. The benchmark copies one table, so its core
        # parent is absent. Its primary key and stored columns still match M6.
        with closing(sqlite3.connect(file)) as scratch:
            scratch.execute(DDL.read_text(encoding='utf-8'))
            with scratch:
                scratch.executemany("""
                    INSERT INTO serving_phone (retrieved_at, name, brand, announcement_year, price_eur_sum,
                                               price_n, ram_gb, storage_gb, display_in, valid_brand_year)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (row for _ in range(copies) for row in source))
            count = scratch.execute('SELECT COUNT(*) FROM serving_phone').fetchone()[0]
            print(f'Synthetic Q2 at {copies}x: {count:,} rows, {file.stat().st_size:,} bytes')
            plan_and_time(scratch, COVERAGE)


def measure(database):
    with closing(connect(database, read_only=True)) as con:
        print(f'SQLite {sqlite3.sqlite_version} | {database.name}: {database.stat().st_size:,} bytes')
        counts = {}
        for name, in con.execute("""
            SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT GLOB 'sqlite_*' ORDER BY name
        """):
            # Identifier from SQLite metadata, with embedded quotes escaped.
            identifier = '"' + name.replace('"', '""') + '"'
            count_table = 'SELECT COUNT(*) FROM ' + identifier
            counts[name] = con.execute(count_table).fetchone()[0]
            print(f'  {name:24} {counts[name]:>10,} rows')
        indexes = [row[0] for row in con.execute("""
            SELECT name FROM sqlite_schema WHERE type = 'index' AND tbl_name = 'serving_phone' ORDER BY name
        """)]
        print('  Serving secondary indexes:', ', '.join(indexes) or 'none')
        growth(con, counts['specification'])
        print('Snapshot changes (raw field, successive pairs, changed pairs, GSMArena IDs):')
        for row in con.execute((QUERIES / 'm6_history.sql').read_text(encoding='utf-8')):
            print(' ', *row)
        print('Cleaned value changes (value, successive pairs, changed pairs, changed in serving_phone):')
        for row in con.execute((QUERIES / 'm6_cleaned_changes.sql').read_text(encoding='utf-8'),
                               {'currency': COHORT['currency'], 'flags': json.dumps(COHORT['flags'])}):
            print(' ', *row)
        print('Reviewed identity aliases:', counts['phone_identity_map'])
        print('Cohort policy:', json.dumps(COHORT, sort_keys=True))
        compare_answers(con)
        for question, sql in QUESTIONS.items():
            print(question)
            plan_and_time(con, sql)
        benchmark(con)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=DEFAULT_DB)
    args = parser.parse_args()
    try:
        measure(args.db)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f'measure: {exc}\n')


if __name__ == '__main__':
    main()
