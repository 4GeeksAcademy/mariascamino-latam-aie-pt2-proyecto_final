"""Carga, validación y split temporal del dataset de ventas de HealthCore.

Columnas según healthcore-BRIEFING: month, revenue_usd, visits_count,
avg_revenue_per_visit_usd, region. El target es revenue_usd de la fila
"consolidated".
"""
from pathlib import Path

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[3]
DATA_PATH = REPO_ROOT / "data" / "raw" / "healthcore_sales.csv"

EXPECTED_COLUMNS = [
    "month",
    "revenue_usd",
    "visits_count",
    "avg_revenue_per_visit_usd",
    "region",
]
TARGET = "revenue_usd"
TRAIN_YEARS = 8
TEST_YEARS = 2


def load_sales(path: Path | str = DATA_PATH) -> pd.DataFrame:
    """Carga el CSV, valida columnas y reglas de negocio, y trata nulos."""
    df = pd.read_csv(path, parse_dates=["month"])

    missing = set(EXPECTED_COLUMNS) - set(df.columns)
    if missing:
        raise ValueError(f"Faltan columnas del BRIEFING: {sorted(missing)}")

    df = (
        df[df["region"] == "consolidated"]
        .sort_values("month")
        .drop_duplicates("month")
        .set_index("month")
    )

    # Regla de negocio: no debe haber meses faltantes en el rango.
    full_range = pd.date_range(df.index.min(), df.index.max(), freq="MS")
    df = df.reindex(full_range)
    df.index.name = "month"
    df["region"] = "consolidated"

    # Tratamiento de nulos: interpolación temporal (lineal entre meses vecinos).
    # Con el dataset provisto no hay nulos; esto protege contra exports futuros
    # incompletos sin introducir información de meses posteriores al
    # entrenamiento (solo se rellenan huecos internos, no extremos).
    numeric = ["revenue_usd", "visits_count", "avg_revenue_per_visit_usd"]
    df[numeric] = df[numeric].interpolate(method="time", limit_area="inside")
    df = df.dropna(subset=[TARGET])

    if (df[TARGET] <= 0).any():
        raise ValueError("revenue_usd debe ser siempre positivo (BRIEFING §5)")

    return df.reset_index()


def split_by_year(
    df: pd.DataFrame, train_years: int = TRAIN_YEARS, test_years: int = TEST_YEARS
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Split cronológico: primeros `train_years` años → train, últimos `test_years` → test.

    Nunca se usa un split aleatorio: mezclaría meses futuros en el
    entrenamiento (data leakage).
    """
    years = sorted(df["month"].dt.year.unique())
    if len(years) < train_years + test_years:
        raise ValueError(
            f"Se necesitan {train_years + test_years} años, hay {len(years)}"
        )
    train_set = set(years[:train_years])
    test_set = set(years[-test_years:])
    year = df["month"].dt.year
    train = df[year.isin(train_set)].copy()
    test = df[year.isin(test_set)].copy()
    return train, test
