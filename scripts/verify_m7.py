"""Rebuild twice offline and compare the M7 model cards, excluding run metadata."""
import argparse
import hashlib
import json
from pathlib import Path
import tempfile

from verify_m5 import ROOT, build, shown, utf8_output

EVIDENCE = ROOT / 'docs' / 'm7' / 'fresh-build.json'


def read_card(folder):
    path = folder / 'models' / 'phone_price.json'
    if not path.is_file():
        # train_model can exit successfully when there are too few rows.
        raise SystemExit(f'Missing {path}; check {folder / "runner.txt"} for skipped training')
    card = json.loads(path.read_text(encoding='utf-8'))
    metadata = {
        'built_from_run_id': card.pop('built_from_run_id'),
        'trained_at': card.pop('trained_at'),
        'training_table.built_at': card['training_table'].pop('built_at'),
    }
    body = json.dumps(card, sort_keys=True, ensure_ascii=False).encode('utf-8')
    metadata['normalized_sha256'] = hashlib.sha256(body).hexdigest()
    return card, metadata


def main():
    utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--raw', type=Path, default=ROOT / 'data' / 'raw')
    parser.add_argument('--work', type=Path, default=ROOT / 'tmp' / 'm7-fresh')
    parser.add_argument('--run-time', default='2026-12-22T09:00Z')
    args = parser.parse_args()
    raw = args.raw.resolve()
    args.work.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(dir=args.work.resolve()))
    builds, cards = {}, {}
    for name in ('a', 'b'):
        folder = work / name
        print(f'Building {shown(folder)}', flush=True)
        _, builds[name] = build(raw, folder, args.run_time)
        cards[name], builds[name]['card'] = read_card(folder)
    a, b = cards['a'], cards['b']
    differing = sorted(a.keys() ^ b.keys() | {
        key for key in a.keys() & b.keys()
        if json.dumps(a[key], sort_keys=True) != json.dumps(b[key], sort_keys=True)
    })
    evidence = dict(raw=shown(raw), run_time=args.run_time, skip_ingest=True, builds=builds,
                    identical_cards=not differing, differing_fields=differing)
    EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE.write_text(json.dumps(evidence, indent=2, ensure_ascii=False) + '\n',
                        encoding='utf-8', newline='\n')
    print(f'FAIL: differing fields {differing}' if differing else 'PASS: identical model cards')
    return int(bool(differing))


if __name__ == '__main__':
    raise SystemExit(main())
