"""SQL values are always bound, never written into the statement text.

Two parts. A static scan of every execute() call in src/ and scripts/ rejects
statements assembled from f-strings, % or + formatting, or str.format. Then the
reused queries in sql/queries/ run against a small built database: each named
placeholder must be bound by the code that runs it, and values written like SQL
must match nothing instead of changing the query.
"""
import ast
from contextlib import closing
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from checks import STAMP, fixture, write_landed
from db import connect
from explore import raw_summary, read_cohort

EXECUTE = {'execute', 'executemany', 'executescript'}
PLACEHOLDER = re.compile(r'(?<!:):([A-Za-z_]\w*)')
# One Android model with every field the M4 cohort query reads.
SAMSUNG = '''<h1>Samsung Galaxy Bound</h1><div id="specs-list"><table>
    <tr><td class="nfo" data-spec="year">2020, March 15</td></tr>
    <tr><td class="nfo" data-spec="os">Android 10</td></tr>
    <tr><td class="nfo" data-spec="price">About 300 EUR</td></tr>
    <tr><td class="nfo" data-spec="internalmemory">128GB 6GB RAM</td></tr>
    <tr><td class="nfo" data-spec="displaysize">6.5 inches</td></tr>
    </table></div>'''
PARAMS = dict(currency='EUR', os='Android', start_year=2010, end_year=2025,
              brands=['Samsung'], flags=['ok', 'unit_converted', 'unusual_low', 'unusual_high'])
HOSTILE = ["Samsung' OR '1'='1", "Samsung') OR 1=1 --", "x'; DROP TABLE phone; --"]


def sql_text(node):
    """The parts of an expression that build a string at run time, if any."""
    for child in ast.walk(node):
        if isinstance(child, ast.JoinedStr):
            return 'f-string'
        if isinstance(child, ast.BinOp) and isinstance(child.op, (ast.Mod, ast.Add)):
            return '% or + formatting'
        if (isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                and child.func.attr == 'format'):
            return 'str.format'
    return None


class Recorder:
    """Pass statements through to SQLite and keep the bindings each one used."""

    def __init__(self, con):
        self.con, self.calls = con, []

    def execute(self, sql, bindings=()):
        self.calls.append((sql, bindings))
        return self.con.execute(sql, bindings)


class StaticScan(unittest.TestCase):
    def test_no_statement_is_assembled_from_values(self):
        found = []
        for path in sorted([*(ROOT / 'src').glob('*.py'), *(ROOT / 'scripts').glob('*.py')]):
            tree = ast.parse(path.read_text(encoding='utf-8'), str(path))
            constants = {target.id: node.value for node in tree.body if isinstance(node, ast.Assign)
                         for target in node.targets if isinstance(target, ast.Name)}
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr in EXECUTE and node.args):
                    continue
                statement = node.args[0]
                if isinstance(statement, ast.Name) and statement.id in constants:
                    statement = constants[statement.id]
                elif isinstance(statement, ast.Subscript) and isinstance(statement.value, ast.Name):
                    statement = constants.get(statement.value.id, statement)
                problem = sql_text(statement)
                if problem:
                    found.append(f'{path.relative_to(ROOT)}:{node.lineno} {problem}')
        self.assertEqual([], found)

    def test_query_files_use_named_placeholders_only(self):
        for path in sorted((ROOT / 'sql' / 'queries').glob('*.sql')):
            sql = re.sub(r'--[^\n]*', '', path.read_text(encoding='utf-8'))
            with self.subTest(path.name):
                self.assertNotRegex(sql, r'\{|%s|\?\d*|\$\w|@\w')


class BoundQueries(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.db = root / 'phones.db'
        fixture(root / 'raw', phone_id='123')
        write_landed(root / 'raw', 'gsmarena', 'samsung.html', SAMSUNG,
                     'https://m.gsmarena.com/samsung_galaxy_bound-124.php')
        result = subprocess.run(
            [sys.executable, 'src/run_pipeline.py', '--skip-ingest', '--raw', str(root / 'raw'),
             '--db', str(cls.db), '--log', str(root / 'pipeline_log.db'), '--run-time', STAMP],
            cwd=ROOT, timeout=120, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding='utf-8', errors='replace')
        if result.returncode:
            cls.tmp.cleanup()
            raise RuntimeError(result.stdout)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_query(self, function, params):
        with closing(connect(self.db, read_only=True)) as con:
            recorder = Recorder(con)
            rows = function(recorder, params)
        (sql, bindings), = recorder.calls
        return rows, sql, bindings

    def test_every_placeholder_is_bound_and_every_binding_is_used(self):
        for function in (read_cohort, raw_summary):
            with self.subTest(function.__name__):
                _, sql, bindings = self.run_query(function, PARAMS)
                self.assertEqual(set(PLACEHOLDER.findall(sql)), set(bindings))

    def test_queries_find_the_model_with_ordinary_values(self):
        rows, _, _ = self.run_query(read_cohort, PARAMS)
        self.assertEqual([('Samsung', 2020, 300.0)], [(r['brand'], r['year'], r['price']) for r in rows])
        rows, _, _ = self.run_query(raw_summary, PARAMS)
        self.assertEqual([('Samsung', 1, 300.0)], [(r['brand'], r['n'], r['mean_price']) for r in rows])

    def test_values_written_like_sql_are_only_data(self):
        with closing(connect(self.db, read_only=True)) as con:
            phones = con.execute('SELECT COUNT(*) FROM phone').fetchone()[0]
        for value in HOSTILE:
            for function in (read_cohort, raw_summary):
                with self.subTest(function.__name__, brand=value):
                    rows, sql, bindings = self.run_query(function, dict(PARAMS, brands=[value]))
                    self.assertEqual([], rows)
                    self.assertNotIn(value, sql)
                    self.assertEqual([value], json.loads(bindings['brands']))
            with self.subTest('cohort currency', value=value):
                # Currency selects only the price; the model stays, without one.
                rows = self.run_query(read_cohort, dict(PARAMS, currency=value))[0]
                self.assertEqual([None], [r['price'] for r in rows])
        with closing(connect(self.db, read_only=True)) as con:
            self.assertEqual(phones, con.execute('SELECT COUNT(*) FROM phone').fetchone()[0])


if __name__ == '__main__':
    unittest.main()
