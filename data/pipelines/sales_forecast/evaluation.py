"""Evaluación técnica del modelo de pronóstico de ingresos de HealthCore.

Todo se calcula SOLO sobre el conjunto de entrenamiento (2016–2023). Los años
de prueba (2024–2025) quedan reservados y no se tocan aquí.

Validación cruzada temporal: TimeSeriesSplit con 5 folds de ventana
expansiva. Cada fold entrena con meses anteriores y valida con los meses
siguientes, nunca al revés, y sin mezclar el orden.

Fuga a través del borde del fold: todas las features usan datos de t-12 o
antes (ver features.py). Cada fold de validación tiene como máximo
HORIZON (12) meses, así que las features de cualquier mes de validación se
pueden calcular solo con datos hasta el último mes del fold de
entrenamiento. Ningún mes de validación "mira" a otro mes de validación ni
al futuro. tests/pipelines/test_time_series_cv.py lo comprueba
recalculando las features con la serie cortada en el borde del fold.
"""
import numpy as np
import pandas as pd
from sklearn.base import clone
from sklearn.model_selection import TimeSeriesSplit

from .dataset import load_sales, split_by_year
from .features import BASE, FEATURES, HORIZON, TARGET_RATIO, build_features, drop_warmup
from .model import make_model

N_SPLITS = 5


def training_rows() -> pd.DataFrame:
    """Filas con features completas que pertenecen a los 8 años de entrenamiento."""
    raw = load_sales()
    train_raw, _ = split_by_year(raw)
    feats = drop_warmup(build_features(raw))
    years = set(train_raw["month"].dt.year)
    return feats[feats["month"].dt.year.isin(years)].reset_index(drop=True)


def make_cv(n_rows: int, n_splits: int = N_SPLITS) -> TimeSeriesSplit:
    cv = TimeSeriesSplit(n_splits=n_splits)
    fold_size = n_rows // (n_splits + 1)
    if fold_size > HORIZON:
        # Con folds de validación más largos que el horizonte, los últimos
        # meses del fold usarían features calculadas con meses del propio fold.
        cv = TimeSeriesSplit(n_splits=n_splits, test_size=HORIZON)
    return cv


def usd_errors(model, df: pd.DataFrame) -> dict:
    """MAE, RMSE y sesgo en USD (el modelo predice ratio; se convierte a USD)."""
    pred = model.predict(df[FEATURES]) * df[BASE].to_numpy()
    err = df["revenue_usd"].to_numpy() - pred
    mean_rev = float(df["revenue_usd"].mean())
    mae = float(np.mean(np.abs(err)))
    rmse = float(np.sqrt(np.mean(err**2)))
    return {
        "mae_usd": mae,
        "rmse_usd": rmse,
        "mae_pct": mae / mean_rev * 100,
        "rmse_pct": rmse / mean_rev * 100,
        # Sesgo > 0: el modelo SUBESTIMA (real > pronóstico).
        "bias_usd": float(err.mean()),
    }


def naive_usd_errors(train: pd.DataFrame, val: pd.DataFrame) -> dict:
    """Referencia: mismo mes del año anterior × crecimiento medio del fold de train."""
    pred = val[BASE].to_numpy() * train[TARGET_RATIO].mean()
    err = val["revenue_usd"].to_numpy() - pred
    mean_rev = float(val["revenue_usd"].mean())
    mae = float(np.mean(np.abs(err)))
    return {"mae_usd": mae, "mae_pct": mae / mean_rev * 100}


def cross_validate(df: pd.DataFrame | None = None, model=None) -> pd.DataFrame:
    """Una fila por fold con errores de train y validación en USD."""
    df = training_rows() if df is None else df
    model = make_model() if model is None else model
    rows = []
    for k, (tr, va) in enumerate(make_cv(len(df)).split(df), start=1):
        train, val = df.iloc[tr], df.iloc[va]
        m = clone(model).fit(train[FEATURES], train[TARGET_RATIO])
        t, v = usd_errors(m, train), usd_errors(m, val)
        n = naive_usd_errors(train, val)
        rows.append(
            {
                "fold": k,
                "train_from": train["month"].min().strftime("%Y-%m"),
                "train_to": train["month"].max().strftime("%Y-%m"),
                "val_from": val["month"].min().strftime("%Y-%m"),
                "val_to": val["month"].max().strftime("%Y-%m"),
                "n_train": len(train),
                "n_val": len(val),
                **{f"train_{key}": val_ for key, val_ in t.items()},
                **{f"val_{key}": val_ for key, val_ in v.items()},
                "naive_val_mae_usd": n["mae_usd"],
                "naive_val_mae_pct": n["mae_pct"],
            }
        )
    return pd.DataFrame(rows)


def learning_curve(df: pd.DataFrame | None = None, sizes=None, model=None) -> pd.DataFrame:
    """Error de train y validación (MAE en USD) según cuántos meses se usan para entrenar.

    Para cada fold y cada tamaño n se entrena con los n meses MÁS RECIENTES
    anteriores al fold de validación (respeta el orden temporal) y se valida
    en el fold. Se promedian los folds que tienen al menos n meses de train.
    """
    df = training_rows() if df is None else df
    model = make_model() if model is None else model
    folds = list(make_cv(len(df)).split(df))
    max_n = max(len(tr) for tr, _ in folds)
    sizes = sizes if sizes is not None else [8, 12, 18, 24, 30, 36, 42, 48, max_n]
    rows = []
    for n in sizes:
        for k, (tr, va) in enumerate(folds, start=1):
            if len(tr) < n:
                continue
            train, val = df.iloc[tr[-n:]], df.iloc[va]
            m = clone(model).fit(train[FEATURES], train[TARGET_RATIO])
            t, v = usd_errors(m, train), usd_errors(m, val)
            rows.append({"n_train": n, "fold": k, "train_mae_usd": t["mae_usd"],
                         "val_mae_usd": v["mae_usd"], "train_rmse_usd": t["rmse_usd"],
                         "val_rmse_usd": v["rmse_usd"]})
    per_fold = pd.DataFrame(rows)
    summary = per_fold.groupby("n_train").agg(
        folds=("fold", "count"),
        train_mae_mean=("train_mae_usd", "mean"),
        train_mae_std=("train_mae_usd", "std"),
        val_mae_mean=("val_mae_usd", "mean"),
        val_mae_std=("val_mae_usd", "std"),
    )
    return summary.reset_index()


def complexity_curve(df: pd.DataFrame | None = None, leaf_sizes=(1, 2, 3, 5, 8, 12, 16)) -> pd.DataFrame:
    """CV con distintos min_samples_leaf: más hoja = árbol más simple (más regularizado)."""
    df = training_rows() if df is None else df
    rows = []
    for leaf in leaf_sizes:
        model = make_model()
        model.set_params(rf__min_samples_leaf=leaf)
        cv = cross_validate(df, model)
        rows.append({
            "min_samples_leaf": leaf,
            "train_mae_mean": cv["train_mae_usd"].mean(),
            "val_mae_mean": cv["val_mae_usd"].mean(),
            "val_mae_std": cv["val_mae_usd"].std(),
            "val_rmse_mean": cv["val_rmse_usd"].mean(),
        })
    return pd.DataFrame(rows)
