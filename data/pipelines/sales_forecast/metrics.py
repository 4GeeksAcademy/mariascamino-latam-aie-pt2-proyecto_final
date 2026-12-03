"""Métricas de evaluación pedidas por el ticket: MSE, PSI, Gini y K2 Score."""
import numpy as np
from scipy import stats


def mse(y_true, y_pred) -> float:
    y_true, y_pred = np.asarray(y_true, float), np.asarray(y_pred, float)
    return float(np.mean((y_true - y_pred) ** 2))


def mape(y_true, y_pred) -> float:
    y_true, y_pred = np.asarray(y_true, float), np.asarray(y_pred, float)
    return float(np.mean(np.abs((y_true - y_pred) / y_true)) * 100)


def psi(expected, actual, bins: int = 5) -> float:
    """Population Stability Index entre una distribución de referencia y otra.

    Bins por cuantiles de `expected`; los extremos se abren a ±inf para que
    valores fuera del rango de referencia caigan en el primer/último bin.
    Lectura habitual: < 0.10 estable, 0.10–0.25 cambio moderado, > 0.25 cambio fuerte.
    Con pocas observaciones (24 meses de test) se usan 5 bins para no
    tener bins casi vacíos.
    """
    expected, actual = np.asarray(expected, float), np.asarray(actual, float)
    edges = np.quantile(expected, np.linspace(0, 1, bins + 1))
    edges[0], edges[-1] = -np.inf, np.inf
    edges = np.unique(edges)
    e = np.histogram(expected, edges)[0] / len(expected)
    a = np.histogram(actual, edges)[0] / len(actual)
    eps = 1e-4
    e, a = np.clip(e, eps, None), np.clip(a, eps, None)
    return float(np.sum((a - e) * np.log(a / e)))


def _gini(y_true, y_score) -> float:
    order = np.argsort(-np.asarray(y_score, float), kind="mergesort")
    y = np.asarray(y_true, float)[order]
    cum_share = np.cumsum(y) / y.sum()
    random_share = np.arange(1, len(y) + 1) / len(y)
    return float(np.sum(cum_share - random_share) / len(y))


def normalized_gini(y_true, y_pred) -> float:
    """Gini normalizado (1 = el modelo ordena los meses igual que la realidad).

    Mide si el modelo distingue bien los meses altos de los bajos, aunque no
    acierte el valor exacto.
    """
    return _gini(y_true, y_pred) / _gini(y_true, y_true)


def k2_score(residuals) -> dict:
    """Test K² de D'Agostino–Pearson sobre los residuos.

    H0: los residuos son normales. p-valor > 0.05 → no hay evidencia de
    sesgo/asimetría sistemática en los errores.
    """
    k2, p = stats.normaltest(np.asarray(residuals, float))
    return {"k2": float(k2), "p_value": float(p)}
