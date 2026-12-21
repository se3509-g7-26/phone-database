"""The M7 estimator, in its own module so models/phone_price.joblib can be loaded anywhere.

A class defined in a script that runs as __main__ is pickled as
__main__.BrandAnomaly and cannot be loaded by another program. To load the
model, put src/ on the import path and call joblib.load.
"""
import numpy as np
from sklearn.base import BaseEstimator, RegressorMixin, clone

FEATURES = ('display_in', 'ram_gb', 'storage_gb', 'brand_prev_log_price')
GUARDED = ('display_in', 'ram_gb', 'storage_gb')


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
