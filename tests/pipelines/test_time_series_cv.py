"""La validación cruzada temporal preserva el orden cronológico y no filtra información."""
import numpy as np
import pandas as pd

from data.pipelines.sales_forecast.dataset import load_sales
from data.pipelines.sales_forecast.evaluation import N_SPLITS, make_cv, training_rows
from data.pipelines.sales_forecast.features import FEATURES, HORIZON, build_features


def _folds():
    df = training_rows()
    return df, list(make_cv(len(df)).split(df))


def test_at_least_five_folds_only_on_training_years():
    df, folds = _folds()
    assert len(folds) >= 5 == N_SPLITS
    assert df["month"].dt.year.max() <= 2023  # los años de test 2024–2025 no entran


def test_each_fold_is_chronological_and_not_shuffled():
    df, folds = _folds()
    assert df["month"].is_monotonic_increasing
    for tr, va in folds:
        # Índices consecutivos y crecientes (sin shuffle) dentro de cada bloque.
        assert np.array_equal(tr, np.arange(tr[0], tr[-1] + 1))
        assert np.array_equal(va, np.arange(va[0], va[-1] + 1))
        # Todo el entrenamiento ocurre antes de toda la validación.
        assert tr.max() < va.min()
        assert df.loc[tr, "month"].max() < df.loc[va, "month"].min()
        assert df.loc[va, "month"].is_monotonic_increasing


def test_later_folds_never_come_before_earlier_folds():
    _, folds = _folds()
    val_blocks = [va for _, va in folds]
    for earlier, later in zip(val_blocks, val_blocks[1:]):
        assert earlier.max() < later.min()  # ningún índice posterior aparece antes
    train_sizes = [len(tr) for tr, _ in folds]
    assert train_sizes == sorted(train_sizes)  # ventana expansiva


def test_validation_features_do_not_peek_across_fold_boundary():
    """Las features de cada mes de validación se pueden calcular solo con datos
    hasta el último mes de entrenamiento del fold: no usan meses de validación."""
    df, folds = _folds()
    raw = load_sales()
    for tr, va in folds:
        assert len(va) <= HORIZON
        cutoff = df.loc[tr, "month"].max()
        known = raw[raw["month"] <= cutoff]
        # Se agregan los meses de validación con valores absurdos: si alguna
        # feature los usara, cambiaría.
        future = raw[raw["month"].isin(df.loc[va, "month"])].copy()
        future[["revenue_usd", "visits_count", "avg_revenue_per_visit_usd"]] = 1.0
        rebuilt = build_features(pd.concat([known, future], ignore_index=True))
        rebuilt = rebuilt.set_index("month").loc[df.loc[va, "month"], FEATURES]
        original = df.loc[va].set_index("month")[FEATURES]
        pd.testing.assert_frame_equal(rebuilt, original, check_freq=False)
