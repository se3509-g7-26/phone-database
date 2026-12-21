"""Run the pipeline stages as isolated processes with durable step results."""
import argparse
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
import os
import sqlite3
from statistics import median
from pathlib import Path
import subprocess
import sys
import tempfile
from uuid import uuid4

from db import DEFAULT_DB, ROOT, connect, parse_clock, utc_text, utf8_output

DATA = ROOT / 'data'
DEFAULT_LOG = DATA / 'pipeline_log.db'
INGEST, LOAD, CLEAN, BUILD, BUILD_TRAINING, VALIDATE, VALIDATE_TRAINING, TRAIN = STEPS = (
    'src/ingest.py', 'src/load.py', 'src/clean.py', 'src/build_serving.py', 'src/build_training.py',
    'src/validate.py', 'src/validate_training.py', 'src/train_model.py')
TIMEOUTS = (21600, 5400, 1800, 900, 900, 900, 900, 1800)
SCHEMA = """
CREATE TABLE IF NOT EXISTS pipeline_run (
    run_id TEXT NOT NULL,
    run_time TEXT NOT NULL,
    step TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    exit_code INTEGER NOT NULL,
    trigger TEXT NOT NULL,
    detail TEXT NOT NULL,
    PRIMARY KEY (run_id, step)
) STRICT
"""


class Busy(Exception):
    pass


@contextmanager
def pipeline_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    except FileExistsError as exc:
        raise Busy(path) from exc
    try:
        with os.fdopen(fd, 'w') as file:
            file.write(str(os.getpid()) + '\n')
        yield
    finally:
        path.unlink()


def run_step(command, timeout, env):
    with tempfile.TemporaryFile() as output:
        message = ''
        try:
            process = subprocess.run(command, cwd=ROOT, env=env, stdout=output,
                                     stderr=subprocess.STDOUT, timeout=timeout)
            code = process.returncode
            if code < 0:
                code = 128 - code
        except subprocess.TimeoutExpired:
            code, message = 124, f'timed out after {timeout:g}s'
        except OSError as exc:
            code, message = 1, str(exc)
        output.seek(0, os.SEEK_END)
        size = output.tell()
        output.seek(max(0, size - 8192))
        detail = output.read().decode('utf-8', errors='replace').strip()
        if size > 8192:
            output.seek(0)
            summaries = (line.decode('utf-8', errors='replace').strip() for line in output)
            important = [line for line in summaries if line.startswith(
                ('WARN ', 'GSMArena completeness ', 'Wikipedia completeness ', 'Discovered ', 'FAILED: '))]
            detail = '\n'.join([*dict.fromkeys(line for line in important if line not in detail), detail])
        if message:
            detail = f'{detail}\n{message}'.strip()
        return code, detail


def run(args):
    database, raw = args.db.resolve(), args.raw.resolve()
    log = args.log.resolve()
    if database == log:
        raise ValueError('the main database and the pipeline log must be separate')
    env = dict(os.environ, PHONE_PIPELINE_TIME=utc_text(args.run_time),
               PYTHONIOENCODING='utf-8', PYTHONUNBUFFERED='1')
    run_id = uuid4().hex
    # Every step can read the run id; build_training records it and train_model
    # writes it into the model card as built_from_run_id.
    env['PHONE_PIPELINE_RUN_ID'] = run_id
    build_options = ['--db', str(database)]
    if args.serving_drill:
        build_options.extend(['--drill', args.serving_drill])
    training_options = ['--db', str(database), '--run-id', run_id]
    if args.training_drill:
        training_options.extend(['--drill', args.training_drill])
    commands = [
        ['--scheduled-ingest', '--raw', str(raw)],
        ['--db', str(database), '--raw', str(raw)],
        ['--db', str(database)],
        build_options,
        training_options,
        ['--db', str(database), '--serving'],
        ['--db', str(database), '--run-id', run_id],
        ['--db', str(database), '--run-id', run_id],
    ]
    lock = database.with_name('pipeline.lock') if database == DEFAULT_DB else database.with_suffix('.lock')
    with ExitStack() as locks:
        for path in sorted({lock, raw.parent / 'pipeline.lock'}):
            locks.enter_context(pipeline_lock(path))
        with closing(connect(log, create=True)) as con:
            con.execute(SCHEMA)
            historical = con.execute("""
                SELECT l.detail FROM pipeline_run l JOIN pipeline_run v USING (run_id)
                WHERE l.step = ? AND v.step = ? AND l.exit_code = 0 AND v.exit_code = 0
                  AND l.trigger = 'scheduled' AND l.run_time < ?
                ORDER BY l.run_time DESC LIMIT 14
            """, (LOAD, VALIDATE, env['PHONE_PIPELINE_TIME']))
            additions = [volume(row['detail']) for row in historical]
            typical = [value for value in additions if value is not None and value > 0]
            env['PHONE_PIPELINE_TYPICAL'] = str(median(typical)) if typical else ''
            env['PHONE_PIPELINE_OFFLINE'] = str(int(args.skip_ingest))
            for step, options, default_timeout in zip(STEPS, commands, TIMEOUTS):
                if args.skip_ingest and step == INGEST:
                    continue
                print(f'RUN {run_id} {step}', flush=True)
                started = utc_text(datetime.now(timezone.utc))
                code, detail = run_step([sys.executable, step, *options],
                                        args.timeout or default_timeout, env)
                if step == LOAD and code == 0:
                    added = volume(detail)
                    if added is not None:
                        env['PHONE_PIPELINE_ROWS_ADDED'] = str(added)
                finished = utc_text(datetime.now(timezone.utc))
                with con:
                    con.execute('INSERT INTO pipeline_run VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                                (run_id, env['PHONE_PIPELINE_TIME'], step, started,
                                 finished, code, 'scheduled' if args.scheduled else 'manual', detail))
                # Echo only after the step is recorded, so console trouble cannot hide it.
                if detail:
                    print(detail, flush=True)
                if code:
                    print(f'FAILED {run_id} {step} (exit {code})')
                    return code
    print(f'SUCCESS {run_id}')
    return 0


def volume(detail):
    for line in detail.splitlines():
        if line.startswith('raw_files_added='):
            return int(line.removeprefix('raw_files_added='))
    return None


def main():
    utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-time', type=parse_clock, default=None)
    parser.add_argument('--skip-ingest', action='store_true')
    parser.add_argument('--scheduled', action='store_true')
    parser.add_argument('--db', type=Path, default=DEFAULT_DB)
    parser.add_argument('--raw', type=Path, default=DATA / 'raw')
    parser.add_argument('--log', type=Path, default=DEFAULT_LOG)
    parser.add_argument('--timeout', type=float, help='Override all step timeouts in seconds')
    parser.add_argument('--serving-drill', choices=('drop', 'swap', 'snapshot', 'amount', 'coverage'),
                        help='Inject a validation fault in a disposable offline database')
    parser.add_argument('--training-drill', choices=('lag',),
                        help='Build the training table wrongly in a disposable offline database')
    args = parser.parse_args()
    if args.timeout is not None:
        import math
        if args.timeout <= 0 or not math.isfinite(args.timeout):
            parser.error('--timeout must be positive and finite')
    if args.scheduled and (args.skip_ingest or args.run_time is not None):
        parser.error('scheduled runs must ingest and use the current time')
    if args.serving_drill and (not args.skip_ingest or args.db.resolve() == DEFAULT_DB.resolve()
                               or args.log.resolve() == DEFAULT_LOG.resolve()):
        parser.error('--serving-drill requires --skip-ingest and separate scratch --db and --log paths')
    if args.training_drill and (not args.skip_ingest or args.db.resolve() == DEFAULT_DB.resolve()
                                or args.log.resolve() == DEFAULT_LOG.resolve()):
        parser.error('--training-drill requires --skip-ingest and separate scratch --db and --log paths')
    args.run_time = args.run_time or datetime.now(timezone.utc)
    try:
        return run(args)
    except Busy as exc:
        print(f'FAILED: pipeline already running ({exc})', file=sys.stderr)
        return 75
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(f'FAILED: runner infrastructure: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
