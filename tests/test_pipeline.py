"""Offline M5 drills. All subprocesses and injections use disposable paths."""
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'scripts')]
from checks import STAMP, fixture, write_landed
from db import connect, parse_clock, utc_text
import ingest
from monitor import SLOT_GRACE, monitor, scheduled_checks, slot_for
from pipeline_policy import GONE_BUDGET, INTERVAL
from run_pipeline import SCHEMA, STEPS, pipeline_lock
from verify_m3 import digest


class PipelineDrills(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.raw = self.root / 'raw'
        self.db = self.root / 'phones.db'
        self.log = self.root / 'pipeline_log.db'
        self.inventory = self.root / 'models.json'
        fixture(self.raw, phone_id='123')

    def pipeline(self, *flags, ingest=False, env=None):
        command = [sys.executable, 'src/run_pipeline.py', '--db', str(self.db),
                   '--raw', str(self.raw), '--log', str(self.log), '--run-time', STAMP]
        if not ingest:
            command.append('--skip-ingest')
        return subprocess.run([*command, *flags], cwd=ROOT, env=env, timeout=60,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, encoding='utf-8', errors='replace')

    def assert_order(self, expected):
        with closing(connect(self.log, read_only=True)) as con:
            rows = con.execute('SELECT step, exit_code FROM pipeline_run ORDER BY rowid').fetchall()
        self.assertEqual(expected, [tuple(row) for row in rows])

    def test_missing_source_contact_stops_at_ingest(self):
        env = dict(os.environ, PHONE_DATA_USER_AGENT='')
        result = self.pipeline(ingest=True, env=env)
        self.assertEqual(2, result.returncode, result.stdout)
        self.assertIn('PHONE_DATA_USER_AGENT', result.stdout)
        self.assert_order([(STEPS[0], 2)])
        self.assertFalse(self.db.exists())

    def test_broken_landed_json_rolls_back_load_and_stops(self):
        self.assertEqual(0, self.pipeline().returncode)
        before = hashlib.sha256(self.db.read_bytes()).hexdigest()
        write_landed(self.raw, 'gsmarena', 'late.html', '<h1>Late model</h1>'
                     '<div id="specs-list"><table><td class="nfo">test</td></table></div>',
                     'https://m.gsmarena.com/late-456.php')
        write_landed(self.raw, 'wikidata', 'broken.json', '{broken',
                     'https://query.wikidata.org/sparql', '2026-10-19T12:00:00Z')
        result = self.pipeline()
        self.assertEqual(1, result.returncode, result.stdout)
        self.assert_order([*((step, 0) for step in STEPS[1:]), (STEPS[1], 1)])
        self.assertEqual(before, hashlib.sha256(self.db.read_bytes()).hexdigest())

    def test_hanging_step_timeout_is_logged(self):
        result = self.pipeline('--timeout', '0.001')
        self.assertEqual(124, result.returncode, result.stdout)
        self.assertIn('timed out', result.stdout)
        self.assert_order([(STEPS[1], 124)])

    def test_output_survives_a_legacy_console_code_page(self):
        # Task Scheduler redirects output to a file, which Windows encodes
        # with the ANSI code page. clean.py prints currency signs such as the
        # rupee, and the monitor prints an arrow in its gap detail.
        legacy = dict(os.environ, PYTHONIOENCODING='cp1252')
        result = self.pipeline(env=legacy)
        self.assertEqual(0, result.returncode, result.stdout)
        self.assert_order([(step, 0) for step in STEPS[1:]])
        now = parse_clock(STAMP)
        later = now + timedelta(days=3)
        with closing(connect(self.log)) as con, con:
            con.executemany('INSERT INTO pipeline_run VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                            [(run_id, utc_text(stamp), step, STAMP, STAMP, 0, 'scheduled', '')
                             for run_id, stamp in (('before', now), ('after', later))
                             for step in STEPS])
        self.inventory.write_text(json.dumps({
            'run_time': STAMP, 'ids': ['123'], 'wikidata_ids': ['Q1'], 'wikipedia_ids': ['1'],
        }), encoding='utf-8')
        checked = subprocess.run(
            [sys.executable, 'src/monitor.py', '--db', str(self.db), '--log', str(self.log),
             '--inventory', str(self.inventory), '--now', utc_text(later)],
            cwd=ROOT, env=legacy, timeout=60, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace')
        self.assertEqual(1, checked.returncode, checked.stdout)
        self.assertIn('ALARM gaps: ', checked.stdout)
        self.assertIn('→', checked.stdout)
        self.assertNotIn('Traceback', checked.stdout)

    def test_lock_refuses_a_second_runner_without_log_rows(self):
        with pipeline_lock(self.db.with_suffix('.lock')):
            result = self.pipeline()
        self.assertEqual(75, result.returncode, result.stdout)
        self.assertFalse(self.log.exists())

    def test_backfills_keep_newer_value_and_are_repeatable(self):
        newer = '<h1>New name</h1><div id="specs-list"><table><td class="nfo" data-spec="price">About 90 EUR</td></table></div>'
        url = 'https://m.gsmarena.com/check-123.php'
        write_landed(self.raw, 'gsmarena', 'new.html', newer, url, '2026-10-19T12:00:00Z')
        self.assertEqual(0, self.pipeline().returncode)
        write_landed(self.raw, 'gsmarena', 'backfill.html',
                     newer.replace('New name', 'Old name'), url, '2026-10-17T12:00:00Z')
        self.assertEqual(0, self.pipeline().returncode)
        with closing(connect(self.db, read_only=True)) as con:
            self.assertEqual('New name', con.execute('SELECT name FROM phone').fetchone()[0])
            self.assertEqual(3, con.execute('SELECT COUNT(*) FROM phone_snapshot').fetchone()[0])
        state = digest(self.db)
        self.assertEqual(0, self.pipeline().returncode)
        self.assertEqual(state, digest(self.db))
        self.assert_order([(step, 0) for _ in range(3) for step in STEPS[1:]])

    def test_monitor_alarms_and_recovery_using_synthetic_schedule(self):
        self.assertEqual(0, self.pipeline().returncode)
        now = parse_clock(STAMP)
        with closing(connect(self.log)) as con, con:
            con.execute(SCHEMA)
            con.executemany('INSERT INTO pipeline_run VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                            [('initial', STAMP, step, STAMP, STAMP, 0, 'scheduled', '')
                             for step in STEPS])
        self.inventory.write_text(json.dumps({
            'run_time': STAMP, 'ids': ['123', '456'],
            'wikidata_ids': ['Q999999999999', 'Q456'], 'wikipedia_ids': ['123', '456'],
        }),
                                  encoding='utf-8')
        result = io.StringIO()
        with redirect_stdout(result):
            self.assertEqual(1, monitor(self.db, self.log, self.inventory, now + timedelta(days=3)))
        for check in ('last success', 'gaps', 'completeness', 'freshness'):
            self.assertIn(f'ALARM {check}', result.getvalue())
        self.assertIn('missing models=1/2', result.getvalue())
        # Preserve the first fixture responses under their existing immutable paths.
        followup = self.root / 'recovery'
        fixture(followup, phone_id='456', item_id='Q456')
        stamp = utc_text(now + timedelta(days=3))
        for source, name in (('gsmarena', 'model.html'), ('wikidata', 'items.json'),
                             ('wikipedia', 'articles.json')):
            path = followup / source / name
            url = json.loads(path.with_suffix('.meta.json').read_bytes())['url']
            write_landed(self.raw, source, 'recovery-' + name, path.read_bytes(), url, stamp)
        self.assertEqual(0, self.pipeline().returncode)
        with closing(connect(self.log)) as con, con:
            con.executemany('INSERT INTO pipeline_run VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                            [('recovered', stamp, step, stamp, stamp, 0, 'scheduled', '')
                             for step in STEPS])
        result = io.StringIO()
        with redirect_stdout(result):
            self.assertEqual(1, monitor(self.db, self.log, self.inventory, parse_clock(stamp)))
        self.assertIn('PASS last success', result.getvalue())
        self.assertIn('ALARM gaps', result.getvalue())
        self.assertIn('missing models=0/2', result.getvalue())
        self.assertIn('ALARM freshness', result.getvalue())


class ScheduleAndCatalog(unittest.TestCase):
    """The committed schedule, the monitor's slots and pages that disappear."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.log = self.root / 'pipeline_log.db'

    def record(self, *stamps):
        with closing(connect(self.log, create=True)) as con, con:
            con.execute(SCHEMA)
            con.executemany('INSERT INTO pipeline_run VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                            [(utc_text(stamp), utc_text(stamp), step, utc_text(stamp),
                              utc_text(stamp), 0, 'scheduled', '')
                             for stamp in stamps for step in STEPS])

    def results(self, now):
        _, checks = scheduled_checks(self.log, now)
        return {name: ok for name, ok, _ in checks}

    def test_crontab_hours_match_the_monitor_slots(self):
        lines = (ROOT / 'ops' / 'crontab.txt').read_text(encoding='utf-8').splitlines()
        istanbul = timezone(timedelta(hours=3))

        def starts(script):
            line, = (line for line in lines if script in line and not line.startswith('#'))
            minute, hours = line.split()[:2]
            return [datetime(2026, 12, 2, int(hour), int(minute), tzinfo=istanbul)
                    for hour in hours.split(',')]

        runs, checks = starts('src/run_pipeline.py --scheduled'), starts('src/monitor.py')
        self.assertEqual(timedelta(days=1) / INTERVAL, len(runs))
        for run in runs:
            self.assertEqual(run, slot_for(run))
            self.assertEqual(run, slot_for(run + INTERVAL - timedelta(seconds=1)))
        for check in checks:
            self.assertEqual(check - SLOT_GRACE, slot_for(check))
        self.assertEqual(len(runs), len(checks))

    def test_one_missed_slot_is_a_gap_and_two_lose_the_last_success(self):
        start = datetime(2026, 12, 1, 19, 10, 1, tzinfo=timezone.utc)
        self.record(start)
        self.assertEqual({'last success': True, 'gaps': True}, self.results(start + SLOT_GRACE))
        self.assertEqual({'last success': True, 'gaps': False},
                         self.results(start + INTERVAL + SLOT_GRACE))
        self.assertEqual({'last success': False, 'gaps': False},
                         self.results(start + 2 * INTERVAL + SLOT_GRACE))
        # The next run recovers, and the gap stays visible.
        self.record(start + 3 * INTERVAL)
        self.assertEqual({'last success': True, 'gaps': False},
                         self.results(start + 3 * INTERVAL + SLOT_GRACE))

    def test_runs_on_time_raise_no_gap(self):
        start = datetime(2026, 12, 1, 19, 10, 1, tzinfo=timezone.utc)
        self.record(*(start + n * INTERVAL for n in range(6)))
        self.assertEqual({'last success': True, 'gaps': True},
                         self.results(start + 5 * INTERVAL + SLOT_GRACE))

    def catalog(self, models, gone):
        """Run one bounded GSMArena ingestion against a catalog held in memory."""
        links = ''.join(f'<a href="phone-{n}.php">x</a>' for n in models)
        pages = {'makers.php3': '<a href="brand-phones-1.php">Brand</a>',
                 'brand-phones-1.php': links}
        missing = {f'phone-{n}.php' for n in gone}

        def get(url, **options):
            name = url.rsplit('/', 1)[-1]
            status = 404 if name in missing else 200
            body = pages.get(name, '<h1>Phone</h1><td data-spec="price">1 EUR</td>')
            return Mock(status_code=status, ok=status < 400, url=url, content=body.encode(),
                        headers={'Content-Type': 'text/html'})

        collector = ingest.Collector('tests', 0, 1, 0)
        self.addCleanup(collector.session.close)
        collector.session.get = get
        output = io.StringIO()
        with patch.object(ingest, 'RAW', self.root / 'raw'), redirect_stdout(output):
            count = ingest.ingest_gsm(collector, 420, None, run_time=parse_clock(STAMP),
                                      coverage={})
        inventory = json.loads((self.root / 'discovery' / 'm5_active_models.json').read_bytes())
        return count, inventory, output.getvalue()

    def test_a_listed_page_that_is_gone_does_not_stop_the_run(self):
        count, inventory, output = self.catalog((1, 2, 3), gone={2})
        self.assertEqual(2, count)
        self.assertEqual(['1', '3'], inventory['ids'])
        self.assertEqual(['2'], inventory['unavailable_ids'])
        self.assertIn('WARN GSMArena listed model unavailable', output)
        self.assertIn('0 missing / 2 discoverable; 1 listed but unavailable', output)
        landed = {json.loads(path.read_bytes())['url'].rsplit('/', 1)[-1]
                  for path in (self.root / 'raw' / 'gsmarena').glob('*.meta.json')}
        self.assertIn('phone-3.php', landed)
        self.assertNotIn('phone-2.php', landed)

    def test_many_gone_pages_still_fail(self):
        models = range(1, GONE_BUDGET + 3)
        with self.assertRaisesRegex(ingest.IngestError, 'check the catalog'):
            self.catalog(models, gone=set(models))
        self.assertFalse((self.root / 'discovery' / 'm5_active_models.json').exists())


if __name__ == '__main__':
    unittest.main()
