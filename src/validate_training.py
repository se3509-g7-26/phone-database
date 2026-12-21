"""M7 STOP checks on the training table: valid units, features from the claimed time, one row per unit."""
import argparse
from contextlib import closing
import math
import os
from pathlib import Path
import sys

from build_training import price_ln
from db import DEFAULT_DB, connect, utf8_output

# Every target row is a priced serving model with the same brand, year and price.
INVALID_TARGETS = """
    SELECT COUNT(*) FROM training_phone t
    LEFT JOIN serving_phone s ON s.phone_key = t.phone_key
    WHERE s.phone_key IS NULL OR s.price_n <> 1 OR s.brand IS NOT t.brand
       OR s.announcement_year IS NOT t.target_year OR s.price_eur_sum IS NOT t.price_eur
       OR s.display_in IS NOT t.display_in OR s.ram_gb IS NOT t.ram_gb
       OR s.storage_gb IS NOT t.storage_gb
"""
MISSING_TARGETS = """
    SELECT COUNT(*) FROM serving_phone s
    WHERE s.price_n = 1 AND NOT EXISTS (SELECT 1 FROM training_phone t WHERE t.phone_key = s.phone_key)
"""
# The week 10 check: the feature row claims the calendar year before the target.
WRONG_FEATURE_YEAR = """
    SELECT COUNT(*), MIN(target_year - feature_year), MAX(target_year - feature_year)
    FROM training_phone WHERE feature_year <> target_year - 1
"""
# Recompute the brand history from the serving rows of the claimed year.
FEATURE_ROWS = """
    SELECT t.phone_key, t.brand_prev_n, t.brand_prev_log_price,
           (SELECT COUNT(*) FROM serving_phone s
            WHERE s.price_n = 1 AND s.brand = t.brand AND s.announcement_year = t.feature_year) AS n,
           (SELECT AVG(price_ln(s.price_eur_sum)) FROM serving_phone s
            WHERE s.price_n = 1 AND s.brand = t.brand AND s.announcement_year = t.feature_year) AS mean_log
    FROM training_phone t
"""
FUTURE_FEATURES = 'SELECT COUNT(*) FROM training_phone WHERE feature_year >= target_year'
DUPLICATES = 'SELECT COUNT(*) - COUNT(DISTINCT phone_key) FROM training_phone'
BUILD = 'SELECT run_id, row_count, (SELECT COUNT(*) FROM training_phone) FROM training_build'


def validate_training(database=DEFAULT_DB, *, run_id=None, verbose=True):
    checks = []

    def result(name, passed, detail, severity='STOP'):
        checks.append(('PASS' if passed else severity, name, str(detail)))

    try:
        with closing(connect(database, read_only=True)) as con:
            con.create_function('price_ln', 1, price_ln, deterministic=True)
            invalid = con.execute(INVALID_TARGETS).fetchone()[0]
            missing = con.execute(MISSING_TARGETS).fetchone()[0]
            result('training targets are priced serving units', invalid == missing == 0,
                   f'invalid={invalid} priced_serving_rows_missing={missing}')
            wrong, low, high = con.execute(WRONG_FEATURE_YEAR).fetchone()
            future = con.execute(FUTURE_FEATURES).fetchone()[0]
            result('features from the claimed time (feature_year = target_year - 1)',
                   wrong == 0 and future == 0,
                   f'wrong_feature_year={wrong} gap_years={low}..{high} same_or_later_year={future}')
            mismatched = 0
            for row in con.execute(FEATURE_ROWS):
                expected_mean = row['mean_log']
                actual_mean = row['brand_prev_log_price']
                same_mean = (expected_mean is None and actual_mean is None) or (
                    expected_mean is not None and actual_mean is not None
                    and math.isclose(expected_mean, actual_mean, rel_tol=1e-12, abs_tol=1e-12))
                mismatched += row['brand_prev_n'] != row['n'] or not same_mean
            result('brand history equals the serving rows of the claimed year', mismatched == 0,
                   f'feature_mismatches={mismatched}')
            duplicates = con.execute(DUPLICATES).fetchone()[0]
            result('one row per unit', duplicates == 0, f'duplicate_rows={duplicates}')
            builds = con.execute(BUILD).fetchall()
            recorded = builds[0]['run_id'] if len(builds) == 1 else None
            result('training build recorded once with its run',
                   len(builds) == 1 and builds[0][1] == builds[0][2]
                   and (run_id is None or recorded == run_id),
                   f'builds={len(builds)} recorded_run={recorded} this_run={run_id}')
    except Exception as exc:
        result('training validation executable', False, str(exc))
    if verbose:
        for level, name, detail in checks:
            print(level + '  ' + name + '  ' + detail)
    return checks


def main():
    utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=DEFAULT_DB)
    parser.add_argument('--run-id', default=os.environ.get('PHONE_PIPELINE_RUN_ID'))
    args = parser.parse_args()
    checks = validate_training(args.db, run_id=args.run_id)
    return int(any(level == 'STOP' for level, _, _ in checks))


if __name__ == '__main__':
    raise SystemExit(main())
