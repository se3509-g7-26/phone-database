"""M7: the training table, its STOP checks, the LAG drill and a reproducible card."""
from contextlib import closing
import json
from pathlib import Path
import random
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from build_training import rebuild
from checks import STAMP, fixture, write_landed
from db import connect
from run_pipeline import STEPS, VALIDATE_TRAINING
from test_sql_parameters import SAMSUNG
from train_model import NotEnoughRows, train
from validate_training import validate_training

# The serving columns build_training reads, without the M6 foreign key to phone_clean.
SERVING = """
CREATE TABLE serving_phone (
    phone_key INTEGER PRIMARY KEY, retrieved_at TEXT, name TEXT, brand TEXT, announcement_year INTEGER,
    price_eur_sum REAL, price_n INTEGER, ram_gb REAL, storage_gb REAL, display_in REAL,
    valid_brand_year INTEGER
)
"""
INSERT = """
INSERT INTO serving_phone VALUES (:key, '2026-12-01T00:00:00Z', :name, :brand, :year,
                                  :price, :priced, :ram, :storage, :display, 1)
"""


def serving_rows(seed=3):
    """Four brands over 2010-2025; Huawei has no priced model in 2023, so LAG skips a year."""
    rng = random.Random(seed)
    rows, key = [], 1
    for brand, level in (('Huawei', 5.2), ('Samsung', 5.4), ('Sony', 5.5), ('Xiaomi', 5.0)):
        for year in range(2010, 2026):
            if brand == 'Huawei' and year == 2023:
                continue
            for _ in range(8):
                display = round(rng.uniform(4.0, 7.0), 1)
                ram = rng.choice([None, 1.0, 2.0, 4.0, 8.0])
                price = round(2.718281828 ** (level + 0.3 * (display - 5.5) + rng.gauss(0, 0.3)), 0)
                rows.append(dict(key=key, name=f'{brand} {key}', brand=brand, year=year,
                                 price=price, priced=1, ram=ram,
                                 storage=None if ram is None else ram * 16, display=display))
                key += 1
    rows.append(dict(key=key, name='Unpriced', brand='Samsung', year=2020, price=0.0, priced=0,
                     ram=None, storage=None, display=6.0))
    return rows


class TrainingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = self.root / 'phones.db'
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute(SERVING)
            con.executemany(INSERT, serving_rows())

    def stops(self, run_id='run-1'):
        return [name for level, name, _ in validate_training(self.db, run_id=run_id, verbose=False)
                if level == 'STOP']

    def test_build_is_one_row_per_priced_unit_and_passes(self):
        self.assertEqual(4 * 16 * 8 - 8, rebuild(self.db, run_id='run-1'))
        self.assertEqual([], self.stops())
        with closing(sqlite3.connect(self.db)) as con:
            gap = con.execute("SELECT DISTINCT brand_prev_n FROM training_phone "
                              "WHERE brand = 'Huawei' AND target_year = 2024").fetchall()
        self.assertEqual([(0,)], gap)  # the calendar year before had no priced Huawei model

    def test_lag_drill_stops_on_the_claimed_time(self):
        rebuild(self.db, run_id='run-1', drill='lag')
        self.assertEqual(['features from the claimed time (feature_year = target_year - 1)'], self.stops())

    def test_wrong_run_id_stops(self):
        rebuild(self.db, run_id='run-1')
        self.assertEqual(['training build recorded once with its run'], self.stops('run-2'))

    def test_tampered_rows_stop(self):
        targets = 'training targets are priced serving units'
        for case, statement, expected in (
            ('changed price', 'UPDATE training_phone SET price_eur = price_eur + 1 WHERE phone_key = 1',
             [targets]),
            # The recorded row count no longer matches the table either.
            ('missing row', 'DELETE FROM training_phone WHERE phone_key = 1',
             [targets, 'training build recorded once with its run']),
            ('wrong brand mean', 'UPDATE training_phone SET brand_prev_log_price = brand_prev_log_price + 0.01 '
             'WHERE phone_key = (SELECT MIN(phone_key) FROM training_phone WHERE brand_prev_n > 0)',
             ['brand history equals the serving rows of the claimed year']),
        ):
            with self.subTest(case):
                rebuild(self.db, run_id='run-1')
                self.assertEqual([], self.stops())
                with closing(sqlite3.connect(self.db)) as con, con:
                    self.assertEqual(1, con.execute(statement).rowcount)
                self.assertEqual(expected, self.stops())

    def test_failed_build_keeps_previous_table(self):
        rebuild(self.db, run_id='run-1')
        with self.assertRaises(ValueError):
            rebuild(self.db, run_id='')
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(('run-1',), con.execute('SELECT run_id FROM training_build').fetchone())

    def test_card_is_reproducible_and_names_the_run(self):
        rebuild(self.db, run_id='run-1')
        first = train(self.db, run_id='run-1', models_dir=self.root / 'a')
        second = train(self.db, run_id='run-1', models_dir=self.root / 'b')
        for card in (first, second):
            card.pop('trained_at')
        self.assertEqual(first, second)
        self.assertEqual('run-1', first['built_from_run_id'])
        self.assertEqual([2023, 2025], first['test_window'])
        self.assertEqual([2010, 2022], first['training_window'])
        for name in ('brand_training_mean', 'brand_previous_year_mean', 'ridge', 'forest'):
            self.assertIn(name, first['metrics'])
        saved = json.loads((self.root / 'a' / 'phone_price.json').read_text(encoding='utf-8'))
        self.assertEqual(first['metrics'], saved['metrics'])
        self.assertTrue((self.root / 'a' / 'phone_price.joblib').exists())

    def test_settings_never_see_the_test_years(self):
        rebuild(self.db, run_id='run-1')
        card = train(self.db, run_id='run-1', models_dir=self.root / 'a')
        with closing(sqlite3.connect(self.db)) as con, con:
            # Wreck every test-year price: nothing chosen or fitted may move.
            con.execute('UPDATE training_phone SET log_price = log_price + 5, price_eur = price_eur * 100 '
                        'WHERE target_year >= 2023')
        wrecked = train(self.db, run_id='run-1', models_dir=self.root / 'b')
        for key in ('settings', 'development_mae', 'development_ladder', 'coefficients',
                    'fitted_statistics', 'rolling_origins_nested', 'ceiling', 'guard', 'influence'):
            self.assertEqual(card[key], wrecked[key], key)
        self.assertNotEqual(card['metrics'], wrecked['metrics'])

    def test_card_refuses_a_table_from_another_run(self):
        rebuild(self.db, run_id='run-1')
        with self.assertRaises(ValueError):
            train(self.db, run_id='run-2', models_dir=self.root / 'a')

    def test_tiny_table_is_skipped(self):
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute('DELETE FROM serving_phone WHERE announcement_year >= 2023')
        rebuild(self.db, run_id='run-1')
        with self.assertRaises(NotEnoughRows):
            train(self.db, run_id='run-1', models_dir=self.root / 'a')

    def test_model_written_by_the_step_loads_in_another_program(self):
        rebuild(self.db, run_id='run-1')
        step = subprocess.run([sys.executable, 'src/train_model.py', '--db', str(self.db), '--run-id', 'run-1'],
                              cwd=ROOT, capture_output=True, text=True, timeout=300)
        self.assertEqual(0, step.returncode, step.stderr)
        code = ('import sys, joblib; sys.path.insert(0, "src"); model = joblib.load(sys.argv[1]); '
                'print(float(model.predict([[0, 6.0, float("nan"), float("nan"), 5.0]])[0]))')
        loaded = subprocess.run([sys.executable, '-c', code, str(self.root / 'models' / 'phone_price.joblib')],
                                cwd=ROOT, capture_output=True, text=True, timeout=120)
        self.assertEqual(0, loaded.returncode, loaded.stderr)
        self.assertGreater(float(loaded.stdout), 0)

    def test_drill_refuses_the_main_database(self):
        result = subprocess.run([sys.executable, 'src/build_training.py', '--drill', 'lag'], cwd=ROOT,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(2, result.returncode)
        self.assertIn('--drill requires a scratch database', result.stderr)


class RunnerDrillTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        fixture(self.root / 'raw', phone_id='123')
        # Enough priced models to train; none in 2023, so LAG reaches back two years for 2024.
        years = [year for year in (*range(2015, 2023), 2024, 2025) for _ in range(7)]
        for index, year in enumerate(years):
            body = (SAMSUNG.replace(' Bound', f' Test {index}').replace('2020, March 15', f'{year}, March 15')
                    .replace('About 300 EUR', f'About {200 + 10 * (index % 7)} EUR'))
            write_landed(self.root / 'raw', 'gsmarena', f'cohort-{index}.html', body,
                         f'https://m.gsmarena.com/samsung_test-{124 + index}.php', '2026-10-19T12:00:00Z')

    def pipeline(self, *flags):
        return subprocess.run(
            [sys.executable, 'src/run_pipeline.py', '--skip-ingest', '--run-time', STAMP,
             '--raw', str(self.root / 'raw'), '--db', str(self.root / 'phones.db'),
             '--log', str(self.root / 'pipeline_log.db'), *flags],
            cwd=ROOT, capture_output=True, text=True, encoding='utf-8', timeout=300)

    def test_lag_drill_stops_the_run_and_keeps_the_previous_card(self):
        good = self.pipeline()
        self.assertEqual(0, good.returncode, good.stdout)
        files = [self.root / 'models' / name for name in ('phone_price.json', 'phone_price.joblib')]
        before = [path.read_bytes() for path in files]

        drill = self.pipeline('--training-drill', 'lag')
        self.assertEqual(1, drill.returncode, drill.stdout)
        self.assertIn('STOP  features from the claimed time', drill.stdout)
        with closing(connect(self.root / 'pipeline_log.db', read_only=True)) as con:
            logged = [tuple(row) for row in con.execute('SELECT step, exit_code FROM pipeline_run ORDER BY rowid')]
        steps = STEPS[1:]  # --skip-ingest
        stopped = steps[:steps.index(VALIDATE_TRAINING)]
        self.assertEqual([*((step, 0) for step in (*steps, *stopped)), (VALIDATE_TRAINING, 1)], logged)
        self.assertEqual(before, [path.read_bytes() for path in files])


if __name__ == '__main__':
    unittest.main()
