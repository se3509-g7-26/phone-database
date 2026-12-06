"""Exercise the serving rebuild and its failure drills through the runner."""
from contextlib import closing
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from build_serving import rebuild
from checks import STAMP, fixture, write_landed
from db import connect
from measure import COVERAGE
from test_sql_parameters import SAMSUNG


class ServingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.raw = self.root / 'raw'
        self.db = self.root / 'phones.db'
        self.log = self.root / 'pipeline_log.db'
        fixture(self.raw, phone_id='123')
        for index in range(21):
            body = SAMSUNG.replace(' Bound', f' Test {index}')
            # The 2020 group meets all three thresholds exactly. The sole 2021
            # model has a usable price but insufficient annual coverage.
            if 10 <= index < 20:
                body = body.replace('About 300 EUR', 'About 300 USD')
            if index == 20:
                body = body.replace('2020, March 15', '2021, March 15')
            write_landed(self.raw, 'gsmarena', f'cohort-{index}.html', body,
                         f'https://m.gsmarena.com/samsung_test-{124 + index}.php',
                         '2026-10-19T12:00:00Z')

    def pipeline(self, *flags):
        return subprocess.run(
            [sys.executable, 'src/run_pipeline.py', '--skip-ingest', '--run-time', STAMP,
             '--raw', str(self.raw), '--db', str(self.db), '--log', str(self.log), *flags],
            cwd=ROOT, capture_output=True, text=True, encoding='utf-8', timeout=120)

    def rows(self):
        with closing(connect(self.db, read_only=True)) as con:
            return [tuple(row) for row in con.execute('SELECT * FROM serving_phone ORDER BY phone_key')]

    def test_repeat_and_roll_back(self):
        first = self.pipeline()
        self.assertEqual(0, first.returncode, first.stdout)
        before = self.rows()
        with closing(connect(self.db, read_only=True)) as con:
            observed = [tuple(row) for row in con.execute(COVERAGE)]
        self.assertEqual([('Samsung', 2020, 20, 10, 10, 0.5, 1),
                          ('Samsung', 2021, 1, 1, 1, 1.0, 0)], observed)

        second = self.pipeline()
        self.assertEqual(0, second.returncode, second.stdout)
        self.assertEqual(before, self.rows())

        with patch('build_serving.read_cohort', side_effect=ValueError('fault after table replacement')):
            with self.assertRaisesRegex(ValueError, 'fault after table replacement'):
                rebuild(self.db)
        self.assertEqual(before, self.rows())

    def test_drills_stop_runner(self):
        for drill, expected in {
            'drop': 'STOP  serving row reconciliation',
            'swap': 'STOP  serving keys exactly once',
            'snapshot': 'STOP  serving snapshot references',
            'amount': 'STOP  serving values and additive parts',
            'coverage': 'STOP  serving coverage flags',
        }.items():
            with self.subTest(drill=drill):
                result = self.pipeline('--serving-drill', drill)
                self.assertEqual(1, result.returncode, result.stdout)
                self.assertIn(expected, result.stdout)
                if drill == 'swap':
                    self.assertIn('PASS  serving row reconciliation', result.stdout)
                with closing(connect(self.log, read_only=True)) as con:
                    last = con.execute('SELECT step, exit_code, detail FROM pipeline_run '
                                       'ORDER BY rowid DESC LIMIT 1').fetchone()
                self.assertEqual(('src/validate.py', 1), tuple(last)[:2])
                self.assertIn(expected, last['detail'])
