"""Features causales para pronosticar revenue_usd con 12 meses de anticipación.

Por qué el target es el crecimiento interanual y no revenue_usd directo:
los modelos de árboles (Random Forest, XGBoost) no extrapolan. Los ingresos
de HealthCore crecen 2–6 % cada año, así que los años de prueba (2024–2025)
tienen valores por encima de cualquier valor visto en entrenamiento y un
árbol los subestimaría siempre. El ratio  y(t) / y(t-12)  en cambio se mueve
en un rango estable (~1.02–1.07) y elimina la estacionalidad, que ya viene
incluida en y(t-12). Predicción en USD = ratio_predicho * y(t-12).

Todas las features usan información de 12 o más meses atrás: el modelo puede
pronosticar un año completo sin conocer ningún mes de ese año.
"""
import numpy as np
import pandas as pd

HORIZON = 12  # meses de anticipación del pronóstico
ROLL_WINDOW = 6

FEATURES = [
    "month_sin",
    "month_cos",
    "yoy_lag12",
    "yoy_roll6_mean_lag12",
    "yoy_roll6_std_lag12",
    "visits_yoy_lag12",
    "arpv_yoy_lag12",
]
TARGET_RATIO = "yoy_ratio"
BASE = "revenue_lag12"


def build_features(df: pd.DataFrame) -> pd.DataFrame:
    """Construye features sobre la serie completa ANTES del split.

    Es seguro hacerlo antes del split porque cada feature de la fila t solo
    usa valores <= t-12 (shift primero, rolling después).
    """
    out = df.sort_values("month").reset_index(drop=True).copy()
    rev = out["revenue_usd"]

    out[BASE] = rev.shift(HORIZON)
    out[TARGET_RATIO] = rev / out[BASE]

    yoy = out[TARGET_RATIO]
    out["yoy_lag12"] = yoy.shift(HORIZON)
    # shift ANTES de rolling: la ventana termina en t-12, nunca incluye t.
    out["yoy_roll6_mean_lag12"] = yoy.shift(HORIZON).rolling(ROLL_WINDOW).mean()
    out["yoy_roll6_std_lag12"] = yoy.shift(HORIZON).rolling(ROLL_WINDOW).std()

    visits = out["visits_count"]
    out["visits_yoy_lag12"] = (visits / visits.shift(HORIZON)).shift(HORIZON)
    arpv = out["avg_revenue_per_visit_usd"]
    out["arpv_yoy_lag12"] = (arpv / arpv.shift(HORIZON)).shift(HORIZON)

    # Calendario: codificación cíclica (diciembre queda "cerca" de enero).
    m = out["month"].dt.month
    out["month_sin"] = np.sin(2 * np.pi * m / 12)
    out["month_cos"] = np.cos(2 * np.pi * m / 12)

    return out


def drop_warmup(df: pd.DataFrame) -> pd.DataFrame:
    """Elimina las filas iniciales sin historia suficiente para las features."""
    return df.dropna(subset=FEATURES + [TARGET_RATIO]).reset_index(drop=True)
