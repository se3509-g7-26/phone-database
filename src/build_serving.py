"""Atomically rebuild the M6 serving table from the cleaned database."""
import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

from db import DEFAULT_DB, ROOT, connect
from explore import ANALYTICAL_FIELDS, read_cohort

COHORT = {
    'brands': ('Samsung', 'Xiaomi', 'Huawei', 'Sony'),
    'os': 'Android', 'currency': 'EUR', 'start_year': 2010, 'end_year': 2025,
    'flags': ('ok', 'unit_converted', 'unusual_low', 'unusual_high'),
    'min_models': 20, 'min_prices': 10, 'min_coverage': 0.5,
}
QUERIES = ROOT / 'sql' / 'queries'
DDL = ROOT / 'sql' / 'serving_schema.sql'

DRILLS = {
    'drop': 'DELETE FROM serving_phone WHERE phone_key = :target',
    'swap': """
        UPDATE serving_phone SET (phone_key, retrieved_at) = (
            SELECT phone_key, retrieved_at FROM phone_resolved p
            WHERE NOT EXISTS (SELECT 1 FROM serving_phone s WHERE s.phone_key = p.phone_key)
            ORDER BY phone_key LIMIT 1
        ) WHERE phone_key = :target
    """,
    'snapshot': 'UPDATE serving_phone SET retrieved_at = :wrong_time WHERE phone_key = :target',
    'amount': 'UPDATE serving_phone SET price_eur_sum = price_eur_sum + 1 WHERE phone_key = :target',
    'coverage': 'UPDATE serving_phone SET valid_brand_year = 1 - valid_brand_year WHERE phone_key = :target',
}


def rebuild(database=DEFAULT_DB, *, drill=None):
    with closing(connect(database)) as con, con:
        con.execute('BEGIN IMMEDIATE')
        con.execute('DROP TABLE IF EXISTS serving_phone')
        con.execute(DDL.read_text(encoding='utf-8'))
        duplicate = con.execute((QUERIES / 'm4_audit_duplicates.sql').read_text(encoding='utf-8'),
                                {'fields': json.dumps(ANALYTICAL_FIELDS)}).fetchone()
        if duplicate:
            raise ValueError('repeated analytical field in current cleaned cells: ' + str(tuple(duplicate)))
        models = read_cohort(con, COHORT)
        totals = Counter((model['brand'], model['year']) for model in models)
        priced = Counter((model['brand'], model['year']) for model in models if model['price'] is not None)
        valid = {key: n >= COHORT['min_models'] and priced[key] >= COHORT['min_prices']
                 and priced[key] / n >= COHORT['min_coverage'] for key, n in totals.items()}
        con.executemany("""
            INSERT INTO serving_phone (phone_key, retrieved_at, name, brand, announcement_year,
                                       price_eur_sum, price_n, ram_gb, storage_gb, display_in, valid_brand_year)
            VALUES (:phone_key, :retrieved_at, :name, :brand, :year,
                    :price_sum, :price_n, :ram, :storage, :display_in, :valid)
        """, (dict(model, price_sum=model['price'] or 0, price_n=int(model['price'] is not None),
                   valid=valid[model['brand'], model['year']]) for model in models))
        if drill:
            target = con.execute('SELECT MIN(phone_key) FROM serving_phone WHERE price_n = 1').fetchone()[0]
            if target is None:
                raise ValueError('drill requires a priced row in the M4 cohort')
            con.execute(DRILLS[drill], {'target': target, 'wrong_time': '2000-01-01T00:00:00.000000Z'})
        return con.execute('SELECT COUNT(*) FROM serving_phone').fetchone()[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=DEFAULT_DB)
    parser.add_argument('--drill', choices=DRILLS, help='Inject a fault in a disposable database')
    args = parser.parse_args()
    if args.drill and args.db.resolve() == DEFAULT_DB.resolve():
        parser.error('--drill requires a scratch database')
    try:
        count = rebuild(args.db, drill=args.drill)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f'FAILED: serving build: {exc}', file=sys.stderr)
        return 1
    print(f'serving_phone rows={count}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
