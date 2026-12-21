"""M7: baselines, honest tuning on the training years, one test, the model and its card.

Unit: one priced catalog model. Target: ln(listed EUR price). The prediction is
made when the model is announced, from its spec sheet and its brand's prices of
the previous calendar year (training_phone). The split is by announcement
year: every choice is made with rolling origins inside the training years, and
the test years are scored once, after everything is fixed.
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import sqlite3
import sys

import joblib
import numpy as np
from sklearn.base import BaseEstimator, RegressorMixin, clone
from sklearn.ensemble import RandomForestRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import Ridge
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import FunctionTransformer, StandardScaler

from db import DEFAULT_DB, ROOT, connect, utc_text, utf8_output

NAME = 'phone_price'
TEST_YEARS = (2023, 2025)            # fixed before any model was fitted
DEV_ORIGINS = 3                      # the last three training years, each fitted on the years before it
ALPHAS = (0.01, 0.1, 1.0, 3.0, 10.0, 30.0, 100.0, 300.0, 1000.0, 10000.0)
LEAVES = (1, 3, 10, 30, 100)
SEED = 10
FOREST_SEED = 7
RESAMPLES = 10_000
MIN_TRAIN_ROWS, MIN_TEST_ROWS = 50, 10
FEATURES = ('display_in', 'ram_gb', 'storage_gb', 'brand_prev_log_price')
GUARDED = ('display_in', 'ram_gb', 'storage_gb')
ROWS = """
    SELECT phone_key, brand, target_year, price_eur, log_price, display_in, ram_gb, storage_gb,
           feature_year, brand_prev_n, brand_prev_log_price
    FROM training_phone ORDER BY target_year, phone_key
"""
BUILD = 'SELECT run_id, built_at, row_count FROM training_build'


class NotEnoughRows(Exception):
    pass


def log2_memory(X):
    """RAM and storage enter as doublings; display and the brand history stay linear."""
    X = np.array(X, dtype=float)
    X[:, 1:3] = np.log2(X[:, 1:3])
    return X


class BrandAnomaly(BaseEstimator, RegressorMixin):
    """The brand's training mean of ln(price), plus an adjustment from `inner`.

    Column 0 of X is the brand code; columns 1.. are FEATURES. The brand levels,
    the history offset, every imputation value and scaler, and the guard ranges
    are all fitted in fit(), on the rows it is given. With guard=True a row whose
    display, RAM or storage lies outside the fitted range gets the brand level.
    """

    def __init__(self, inner=None, guard=True):
        self.inner = inner
        self.guard = guard

    def _levels(self, codes):
        return np.array([self.levels_.get(int(code), self.overall_) for code in codes])

    def _features(self, X):
        X = np.array(X, dtype=float)
        features = X[:, 1:].copy()
        # Last year's brand mean, as a deviation from the brand's level.
        features[:, 3] = features[:, 3] - self._levels(X[:, 0])
        return features

    def fit(self, X, y):
        X, y = np.array(X, dtype=float), np.asarray(y, dtype=float)
        self.overall_ = float(y.mean())
        self.levels_ = {int(code): float(y[X[:, 0] == code].mean()) for code in np.unique(X[:, 0])}
        features = self._features(X)
        self.ranges_ = {name: (float(np.nanmin(features[:, FEATURES.index(name)])),
                               float(np.nanmax(features[:, FEATURES.index(name)])))
                        for name in GUARDED}
        self.inner_ = clone(self.inner).fit(features, y - self._levels(X[:, 0]))
        return self

    def outside(self, X):
        features = self._features(X)
        out = np.zeros(len(features), dtype=bool)
        for name, (low, high) in self.ranges_.items():
            column = features[:, FEATURES.index(name)]
            out |= ~np.isnan(column) & ((column < low) | (column > high))
        return out

    def predict(self, X):
        X = np.array(X, dtype=float)
        level = self._levels(X[:, 0])
        prediction = level + self.inner_.predict(self._features(X))
        if self.guard:
            prediction = np.where(self.outside(X), level, prediction)
        return prediction


def ridge(alpha):
    return BrandAnomaly(Pipeline([
        ('log2_memory', FunctionTransformer(log2_memory)),
        ('impute', SimpleImputer(strategy='median', add_indicator=True, keep_empty_features=True)),
        ('scale', StandardScaler()),
        ('ridge', Ridge(alpha=alpha)),
    ]))


def forest(leaf):
    return BrandAnomaly(Pipeline([
        ('log2_memory', FunctionTransformer(log2_memory)),
        ('impute', SimpleImputer(strategy='median', add_indicator=True, keep_empty_features=True)),
        ('forest', RandomForestRegressor(n_estimators=300, min_samples_leaf=leaf, max_features=1.0,
                                         random_state=FOREST_SEED, n_jobs=1)),
    ]))


MODELS = {
    'ridge': (ridge, ALPHAS, 'alpha'),
    'forest': (forest, LEAVES, 'min_samples_leaf'),
}


# Baselines: fitted on the rows they are given, predicting ln(price).
def brand_mean(fit, rows):
    levels = {}
    for brand in {row['brand'] for row in fit}:
        levels[brand] = float(np.mean([row['log_price'] for row in fit if row['brand'] == brand]))
    overall = float(np.mean([row['log_price'] for row in fit]))
    return np.array([levels.get(row['brand'], overall) for row in rows]), levels


def persistence(fit, rows):
    """Last calendar year's brand mean; the brand's training mean when that year had no priced model."""
    fallback, _ = brand_mean(fit, rows)
    previous = np.array([row['brand_prev_log_price'] if row['brand_prev_log_price'] is not None
                         else np.nan for row in rows])
    return np.where(np.isnan(previous), fallback, previous), int(np.isnan(previous).sum())


BASELINES = ('brand_training_mean', 'brand_previous_year_mean')


def baseline_predictions(fit, rows):
    level, _ = brand_mean(fit, rows)
    persist, _ = persistence(fit, rows)
    return {'brand_training_mean': level, 'brand_previous_year_mean': persist}


def matrix(rows, brands):
    return np.array([[brands[row['brand']], *(np.nan if row[name] is None else row[name] for name in FEATURES)]
                     for row in rows], dtype=float)


def target(rows):
    return np.array([row['log_price'] for row in rows])


def mae(prediction, rows):
    return float(np.mean(np.abs(prediction - target(rows))))


def development_folds(rows, origins=DEV_ORIGINS):
    """The last `origins` years of `rows`, each scored by a fit on the years before it."""
    years = sorted({row['target_year'] for row in rows})
    for year in years[-origins:]:
        fit = [row for row in rows if row['target_year'] < year]
        check = [row for row in rows if row['target_year'] == year]
        if fit and check:
            yield year, fit, check


def score(family, value, fit, check, brands):
    builder = MODELS[family][0]
    model = builder(value).fit(matrix(fit, brands), target(fit))
    return mae(model.predict(matrix(check, brands)), check)


def choose(family, rows, brands):
    """Mean development MAE for every setting; the lowest wins (ties go to the earlier, simpler value)."""
    folds = list(development_folds(rows))
    grid = MODELS[family][1]
    scores = {value: float(np.mean([score(family, value, fit, check, brands) for _, fit, check in folds]))
              for value in grid}
    best = min(grid, key=lambda value: (scores[value], grid.index(value)))
    return best, scores, [year for year, _, _ in folds]


def rolling_origins(rows, brands):
    """Nested: at each origin the setting is re-chosen on the years before it only."""
    results = []
    for year, fit, check in development_folds(rows):
        entry = {'origin': year, 'fit_years': [min(r['target_year'] for r in fit), year - 1],
                 'rows': len(check)}
        for name, prediction in baseline_predictions(fit, check).items():
            entry[name] = round(mae(prediction, check), 4)
        for family in MODELS:
            value, _, _ = choose(family, fit, brands)
            model = MODELS[family][0](value).fit(matrix(fit, brands), target(fit))
            entry[family] = round(mae(model.predict(matrix(check, brands)), check), 4)
            entry[family + '_' + MODELS[family][2]] = value
            if family == 'ridge':
                entry['ridge_coefficients'] = coefficients(model)
        results.append(entry)
    return results


def coefficient_names(model):
    names = ['display_in', 'log2_ram_gb', 'log2_storage_gb', 'brand_prev_deviation']
    imputer = model.inner_.named_steps['impute']
    names += ['missing_' + names[index] for index in imputer.indicator_.features_]
    return names


def coefficients(model):
    estimator = model.inner_.named_steps['ridge']
    return {name: round(float(value), 4)
            for name, value in zip(coefficient_names(model), estimator.coef_)}


def paired_bootstrap(rows, err_model, err_baseline, unit, n=RESAMPLES, seed=SEED):
    """MAE(model) - MAE(baseline), resampling whole units. Returns (difference, low, high, units)."""
    rng = np.random.default_rng(seed)
    keys = [unit(row) for row in rows]
    units = sorted(set(keys))
    index = {key: position for position, key in enumerate(units)}
    codes = np.array([index[key] for key in keys])
    a = np.bincount(codes, weights=err_model, minlength=len(units))
    b = np.bincount(codes, weights=err_baseline, minlength=len(units))
    counts = np.bincount(codes, minlength=len(units))
    draws = rng.integers(0, len(units), size=(n, len(units)))
    diffs = (a[draws].sum(axis=1) - b[draws].sum(axis=1)) / counts[draws].sum(axis=1)
    low, high = np.percentile(diffs, [2.5, 97.5])
    difference = float(np.mean(err_model) - np.mean(err_baseline))
    return round(difference, 4), round(float(low), 4), round(float(high), 4), len(units)


def correlation(x, y):
    keep = ~np.isnan(x)
    return float(np.corrcoef(x[keep], y[keep])[0, 1]), int(keep.sum())


def ceiling(train, brands):
    """Strongest single-feature correlation with the deviation from the brand level, on training rows."""
    level, _ = brand_mean(train, train)
    deviation = target(train) - level
    X = matrix(train, brands)
    features = np.column_stack([X[:, 1], np.log2(X[:, 2]), np.log2(X[:, 3]), X[:, 4] - level])
    names = ['display_in', 'log2_ram_gb', 'log2_storage_gb', 'brand_prev_deviation']
    table = {}
    for position, name in enumerate(names):
        r, n = correlation(features[:, position], deviation)
        table[name] = {'r': round(r, 4), 'rows': n, 'sqrt_1_minus_r2': round(math.sqrt(1 - r * r), 4)}
    strongest = max(table, key=lambda name: abs(table[name]['r']))
    # phi: how much of a brand-year's deviation from the brand level carries over to the next year.
    years = {}
    for row, d in zip(train, deviation):
        years.setdefault((row['brand'], row['target_year']), []).append(d)
    means = {key: float(np.mean(values)) for key, values in years.items()}
    pairs = [(means[(brand, year - 1)], value) for (brand, year), value in means.items()
             if (brand, year - 1) in means]
    phi = float(np.corrcoef(*zip(*pairs))[0, 1]) if len(pairs) > 2 else float('nan')
    return {
        'feature_correlations': table,
        'strongest_feature': strongest,
        'single_feature_floor': table[strongest]['sqrt_1_minus_r2'],
        'brand_year_phi': round(phi, 4),
        'brand_year_pairs': len(pairs),
        'brand_year_floor': round(math.sqrt(1 - phi * phi), 4) if not math.isnan(phi) else None,
        'deviation_sd': round(float(deviation.std()), 4),
    }


def read_rows(database):
    with closing(connect(database, read_only=True)) as con:
        rows = [dict(row) for row in con.execute(ROWS)]
        builds = con.execute(BUILD).fetchall()
    if len(builds) != 1:
        raise ValueError(f'training_build must hold exactly one run, found {len(builds)}')
    return rows, dict(builds[0])


def window(rows):
    years = [row['target_year'] for row in rows]
    return [min(years), max(years)] if years else []


def train(database=DEFAULT_DB, *, run_id, models_dir):
    rows, build = read_rows(database)
    if not run_id:
        raise ValueError('a pipeline run id is required (the runner passes it)')
    if build['run_id'] != run_id:
        raise ValueError(f'training table was built by run {build["run_id"]}, not this run {run_id}')
    training = [row for row in rows if row['target_year'] < TEST_YEARS[0]]
    test = [row for row in rows if TEST_YEARS[0] <= row['target_year'] <= TEST_YEARS[1]]
    if len(training) < MIN_TRAIN_ROWS or len(test) < MIN_TEST_ROWS:
        raise NotEnoughRows(f'training rows={len(training)} test rows={len(test)}; '
                            f'need {MIN_TRAIN_ROWS} and {MIN_TEST_ROWS}')
    brands = {brand: code for code, brand in enumerate(sorted({row['brand'] for row in rows}))}

    # 1. Every choice on the training years only.
    chosen, ladders = {}, {}
    for family in MODELS:
        value, scores, origins = choose(family, training, brands)
        chosen[family], ladders[family] = value, scores
    dev_baselines = {}
    for name in BASELINES:
        dev_baselines[name] = float(np.mean([mae(baseline_predictions(fit, check)[name], check)
                                             for _, fit, check in development_folds(training)]))
    dev = {**{name: round(value, 4) for name, value in dev_baselines.items()},
           **{family: round(ladders[family][chosen[family]], 4) for family in MODELS}}
    best_baseline = min(BASELINES, key=lambda name: (dev_baselines[name], BASELINES.index(name)))
    rolling = rolling_origins(training, brands)

    # 2. Fit everything on all training rows, then look at the test years once.
    X_train, y_train, X_test = matrix(training, brands), target(training), matrix(test, brands)
    fitted = {family: MODELS[family][0](chosen[family]).fit(X_train, y_train) for family in MODELS}
    train_pred = {**baseline_predictions(training, training),
                  **{family: model.predict(X_train) for family, model in fitted.items()}}
    test_pred = {**baseline_predictions(training, test),
                 **{family: model.predict(X_test) for family, model in fitted.items()}}
    unguarded = fitted['ridge'].inner_.predict(fitted['ridge']._features(X_test)) \
        + fitted['ridge']._levels(X_test[:, 0])
    fallbacks = int(fitted['ridge'].outside(X_test).sum())
    _, persistence_fallbacks = persistence(training, test)
    order = (*BASELINES, *MODELS)
    test_mae = {name: round(mae(test_pred[name], test), 4) for name in order}
    train_mae = {name: round(mae(train_pred[name], training), 4) for name in order}
    test_eur = {name: round(float(np.mean(np.abs(np.exp(test_pred[name]) - [r['price_eur'] for r in test]))), 1)
                for name in order}

    # 3. Paired comparisons with the baseline that won on the development years.
    errors = {name: np.abs(test_pred[name] - target(test)) for name in order}
    by_phone = paired_bootstrap(test, errors['ridge'], errors[best_baseline], lambda row: row['phone_key'])
    by_brand_year = paired_bootstrap(test, errors['ridge'], errors[best_baseline],
                                     lambda row: (row['brand'], row['target_year']))
    forest_by_phone = paired_bootstrap(test, errors['forest'], errors[best_baseline],
                                       lambda row: row['phone_key'])
    unguarded_by_phone = paired_bootstrap(test, np.abs(unguarded - target(test)), errors[best_baseline],
                                          lambda row: row['phone_key'])

    limits = ceiling(training, brands)
    model = fitted['ridge']
    card = {
        'name': NAME,
        'target': 'ln(listed price in EUR) of a GSMArena catalog model in the M6 serving cohort '
                  '(Samsung, Xiaomi, Huawei, Sony; Android; announced 2010-2025; price_n = 1, '
                  'i.e. a cleaned EUR price flagged ok, unit_converted, unusual_low or unusual_high)',
        'unit': 'one row = one priced catalog model (phone_key) of serving_phone',
        'prediction_time': 'when the model is announced: its spec sheet and the brand\'s prices of the '
                           'previous calendar year are known; its own price and same-year prices are not',
        'built_from_run_id': run_id,
        'training_table': {'table': 'training_phone', 'built_at': build['built_at'], 'rows': len(rows)},
        'trained_at': utc_text(datetime.now(timezone.utc)),
        'training_window': window(training),
        'training_rows': len(training),
        'test_window': window(test),
        'test_rows': len(test),
        'test_rows_by_brand': {brand: sum(row['brand'] == brand for row in test) for brand in sorted(brands)},
        'features': list(FEATURES) + ['brand (through the brand level only)'],
        'feature_coverage': {name: {'training_rows': sum(row[name] is not None for row in training),
                                    'test_rows': sum(row[name] is not None for row in test)}
                             for name in FEATURES},
        'brand_codes': brands,
        'model': 'BrandAnomaly(Pipeline(log2 RAM/storage, median imputation + missing indicators, '
                 'StandardScaler, Ridge)): target as the deviation of ln(price) from the brand\'s '
                 'training mean; guard falls back to that mean',
        'settings': {'alpha': chosen['ridge']},
        'settings_chosen_by': f'mean MAE of ln(price) over rolling origins {origins} (each the last '
                              f'training years, fitted on every earlier year); grid {list(ALPHAS)}',
        'development_ladder': {'ridge_alpha': {str(k): round(v, 4) for k, v in ladders['ridge'].items()},
                               'forest_min_samples_leaf': {str(k): round(v, 4)
                                                           for k, v in ladders['forest'].items()}},
        'development_mae': dev,
        'rolling_origins_nested': rolling,
        'second_model': {'model': 'same BrandAnomaly wrapper with RandomForestRegressor(n_estimators=300, '
                                  f'max_features=1.0, random_state={FOREST_SEED}, n_jobs=1)',
                         'settings': {'min_samples_leaf': chosen['forest']},
                         'settings_chosen_by': 'the same rolling origins; grid ' + str(list(LEAVES)),
                         'seed': FOREST_SEED},
        'baselines': {
            'brand_training_mean': {brand: round(value, 4)
                                    for brand, value in sorted(brand_mean(training, training)[1].items())},
            'brand_previous_year_mean': 'mean ln(price) of the brand\'s priced models announced in the '
                                        'previous calendar year (training_phone.brand_prev_log_price); '
                                        'the brand training mean when that year has none '
                                        f'({persistence_fallbacks} test rows)',
            'best_on_development': best_baseline,
        },
        'metrics': {'metric': 'MAE of ln(price) on the test years', **test_mae},
        'metrics_training': {'metric': 'MAE of ln(price) on the training rows (in-sample)', **train_mae},
        'metrics_eur': {'metric': 'MAE in EUR of exp(prediction), for reading only', **test_eur},
        'uncertainty': {
            'comparison': f'ridge - {best_baseline}, MAE of ln(price), paired bootstrap, '
                          f'{RESAMPLES} resamples, seed {SEED}',
            'by_phone': {'difference': by_phone[0], 'interval_95': [by_phone[1], by_phone[2]],
                         'units': by_phone[3], 'unit': 'catalog model (phone_key)'},
            'by_brand_year': {'difference': by_brand_year[0],
                              'interval_95': [by_brand_year[1], by_brand_year[2]],
                              'units': by_brand_year[3], 'unit': 'brand x announcement year'},
            'forest_by_phone': {'difference': forest_by_phone[0],
                                'interval_95': [forest_by_phone[1], forest_by_phone[2]]},
            'ridge_unguarded_by_phone': {'difference': unguarded_by_phone[0],
                                         'interval_95': [unguarded_by_phone[1], unguarded_by_phone[2]],
                                         'mae': round(float(np.mean(np.abs(unguarded - target(test)))), 4)},
        },
        'guard': {'rule': 'fall back to the brand training mean when display_in, ram_gb or storage_gb lies '
                          'outside its training range (missing values are imputed, not guarded)',
                  'ranges': {name: [round(low, 4), round(high, 4)] for name, (low, high) in model.ranges_.items()},
                  'test_rows_fell_back': fallbacks},
        'coefficients': {'intercept': round(float(model.inner_.named_steps['ridge'].intercept_), 4),
                         **coefficients(model)},
        'fitted_statistics': {
            'imputation_medians': dict(zip(['display_in', 'log2_ram_gb', 'log2_storage_gb',
                                            'brand_prev_deviation'],
                                           (round(float(v), 4) for v in
                                            model.inner_.named_steps['impute'].statistics_))),
            'fitted_on': 'training rows only',
        },
        'ceiling': limits,
        'known_limits': [
            'The price is the GSMArena listed price at retrieval time (often a current shop price), '
            'not a verified launch MSRP; validate.py reports launch MSRP evidence as unavailable.',
            'RAM and storage are missing for most priced models after 2017 '
            '(imputed with the training median plus a missing indicator).',
            'Huawei and Sony have very few priced models in the test years; their errors rest on a handful of rows.',
            'Only four brands, Android, EUR prices; do not use for other brands, iOS or other currencies.',
            'Specs outside the training range fall back to the brand mean.',
        ],
        'files': {'model': f'models/{NAME}.joblib', 'card': f'models/{NAME}.json'},
    }
    models_dir.mkdir(parents=True, exist_ok=True)
    joblib.dump(model, models_dir / f'{NAME}.joblib')
    text = json.dumps(card, indent=2, ensure_ascii=False) + '\n'
    with open(models_dir / f'{NAME}.json', 'w', encoding='utf-8', newline='\n') as file:
        file.write(text)
    return card


def main():
    utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=DEFAULT_DB)
    parser.add_argument('--run-id', default=os.environ.get('PHONE_PIPELINE_RUN_ID'))
    parser.add_argument('--models', type=Path, default=None,
                        help='Output folder (default: models/ for the main database, else next to --db)')
    args = parser.parse_args()
    models_dir = args.models or (ROOT / 'models' if args.db.resolve() == DEFAULT_DB.resolve()
                                 else args.db.resolve().parent / 'models')
    try:
        card = train(args.db, run_id=args.run_id, models_dir=models_dir)
    except NotEnoughRows as exc:
        print(f'SKIPPED: model not trained, card left as it was: {exc}')
        return 0
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f'FAILED: train model: {exc}', file=sys.stderr)
        return 1
    metrics = card['metrics']
    print(f'model card={models_dir / (NAME + ".json")} run_id={card["built_from_run_id"]}')
    print('test MAE ln(price): ' + ' '.join(f'{name}={metrics[name]}' for name in (*BASELINES, *MODELS)))
    u = card['uncertainty']['by_phone']
    print(f'ridge - {card["baselines"]["best_on_development"]}: {u["difference"]} {u["interval_95"]}'
          f' guard_fallbacks={card["guard"]["test_rows_fell_back"]}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
