"""Reconcile the published cohort against the cleaned model observations."""
from collections import Counter
from math import isclose
from statistics import mean

from build_serving import COHORT
from explore import coverage, grouped, read_cohort


def check_serving(con, result):
    core = read_cohort(con, COHORT)
    rows = list(con.execute('SELECT * FROM serving_phone ORDER BY phone_key'))
    result('serving row reconciliation', len(rows) == len(core),
           f'serving={len(rows)} core={len(core)}')

    expected_keys = Counter(row['phone_key'] for row in core)
    actual_keys = Counter(row['phone_key'] for row in rows)
    missing = sum((expected_keys - actual_keys).values())
    extras = len(actual_keys.keys() - expected_keys.keys())
    duplicates = sum(count - 1 for count in actual_keys.values())
    result('serving keys exactly once', actual_keys == expected_keys,
           f'missing={missing} unexpected={extras} duplicate_rows={duplicates}')

    bad_snapshots = con.execute("""
        SELECT COUNT(*) FROM serving_phone s
        WHERE NOT EXISTS (
            SELECT 1 FROM phone_resolved p
            JOIN phone_snapshot o ON o.phone_key = p.phone_key AND o.retrieved_at = p.retrieved_at
            WHERE p.phone_key = s.phone_key AND o.retrieved_at = s.retrieved_at
        )
    """).fetchone()[0]
    result('serving snapshot references', bad_snapshots == 0, f'invalid_snapshots={bad_snapshots}')

    source = {row['phone_key']: row for row in core}
    mismatched = 0
    coverage_mismatched = 0
    periods = {(row['brand'], row['year']): row['eligible'] for row in coverage(core, COHORT)}
    for row in rows:
        original = source.get(row['phone_key'])
        if original is None:
            continue
        expected = [original[key] for key in ('name', 'brand', 'year', 'ram', 'storage', 'display_in')]
        actual = [row[key] for key in ('name', 'brand', 'announcement_year', 'ram_gb', 'storage_gb', 'display_in')]
        price = original['price']
        mismatched += (actual != expected or (row['price_eur_sum'], row['price_n'], row['ram_price_n'])
                       != (price or 0, int(price is not None),
                           int(price is not None and original['ram'] is not None)))
        coverage_mismatched += row['valid_brand_year'] != periods[(original['brand'], original['year'])]

    core_means = {}
    for period, group in grouped(core, ('brand', 'year')).items():
        priced = [row['price'] for row in group if row['price'] is not None]
        core_means[period] = mean(priced) if priced else None
    serving_means = {
        (brand, year): value for brand, year, value in con.execute("""
            SELECT brand, announcement_year, SUM(price_eur_sum) / NULLIF(SUM(price_n), 0)
            FROM serving_phone GROUP BY brand, announcement_year
        """)
    }
    different_means = len(core_means.keys() ^ serving_means.keys())
    for period in core_means.keys() & serving_means.keys():
        expected, actual = core_means[period], serving_means[period]
        different_means += (expected != actual if expected is None or actual is None
                            else not isclose(expected, actual, rel_tol=1e-12))
    result('serving values and additive parts', mismatched == different_means == 0,
           f'row_value_mismatches={mismatched} brand_year_mean_mismatches={different_means}')
    result('serving coverage flags', coverage_mismatched == 0, f'flag_mismatches={coverage_mismatched}')
    invalid = sum(not valid for valid in periods.values())
    result('serving annual coverage', invalid == 0,
           f'invalid_observed_brand_years={invalid}/{len(periods)}', 'WARN')
