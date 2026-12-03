"""Modelo de pronóstico de ingresos mensuales de HealthCore.

ELECCIÓN DEL ALGORITMO: Random Forest (no XGBoost).
- Tamaño de datos: ~67 meses de entrenamiento tras el warm-up de features.
  Con tan pocas filas XGBoost tiende a sobreajustar y su ventaja típica
  (exprimir patrones finos con mucho tuning) no aparece.
- Explicabilidad: Finanzas pidió algo que no parezca caja negra. Random Forest
  se explica en una frase: "promediamos 500 árboles de decisión, cada uno
  entrenado con una muestra distinta del histórico".
- Rango de variabilidad sin supuestos extra: los errores out-of-bag (cada
  árbol evaluado en los meses que no vio) dan una banda de incertidumbre
  calibrada con el error real del modelo, que es lo que pide el ticket.
- Tiempo de ajuste: funciona bien con hiperparámetros razonables por defecto;
  XGBoost requeriría tuning (learning rate, profundidad, n_estimators) que con
  67 filas no se puede validar con confianza.
"""
import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestRegressor
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from .features import BASE, FEATURES, TARGET_RATIO

SEED = 42
BAND_QUANTILES = (0.10, 0.90)


def make_model(seed: int = SEED) -> Pipeline:
    # El escalado no cambia el resultado de un modelo de árboles (son
    # invariantes a la escala), pero lo dejamos en el pipeline para que el
    # scaler se ajuste SOLO con train y se pueda cambiar el estimador por uno
    # sensible a la escala sin introducir fuga de datos.
    return Pipeline(
        [
            ("scaler", StandardScaler()),
            (
                "rf",
                RandomForestRegressor(
                    n_estimators=500,
                    min_samples_leaf=3,
                    max_features=0.6,
                    random_state=seed,
                    oob_score=True,
                    n_jobs=-1,
                ),
            ),
        ]
    )


def fit(train: pd.DataFrame, seed: int = SEED) -> Pipeline:
    model = make_model(seed)
    model.fit(train[FEATURES], train[TARGET_RATIO])
    # Errores out-of-bag en unidades de ratio: para cada mes de train, el
    # error de los árboles que NO lo usaron. Sus cuantiles definen la banda.
    oob_resid = train[TARGET_RATIO].to_numpy() - model.named_steps["rf"].oob_prediction_
    model.band_offsets_ = np.quantile(oob_resid, BAND_QUANTILES)
    return model


def predict_with_band(model: Pipeline, df: pd.DataFrame) -> pd.DataFrame:
    """Predicción en USD + banda P10–P90 basada en los errores out-of-bag.

    La dispersión entre árboles subestimaba la incertidumbre (cubría solo
    ~54 % de los meses reales); los errores OOB reflejan el error real.
    """
    ratio = model.predict(df[FEATURES])
    base = df[BASE].to_numpy()
    lo, hi = model.band_offsets_
    return pd.DataFrame(
        {
            "month": df["month"].to_numpy(),
            "actual": df["revenue_usd"].to_numpy(),
            "pred": ratio * base,
            "band_low": (ratio + lo) * base,
            "band_high": (ratio + hi) * base,
        }
    )


def feature_importance(model: Pipeline) -> pd.Series:
    rf = model.named_steps["rf"]
    return pd.Series(rf.feature_importances_, index=FEATURES).sort_values(
        ascending=False
    )
