"""Las features son causales: cambiar el futuro no cambia las features del pasado."""
import pandas as pd

from data.pipelines.sales_forecast.dataset import load_sales
from data.pipelines.sales_forecast.features import FEATURES, HORIZON, build_features


def test_features_only_use_values_at_least_12_months_old():
    df = load_sales()
    base = build_features(df)

    # Alteramos los últimos 12 meses (2025) de forma absurda.
    tampered = df.copy()
    last_year = tampered["month"] >= tampered["month"].max() - pd.DateOffset(months=HORIZON - 1)
    tampered.loc[last_year, ["revenue_usd", "visits_count", "avg_revenue_per_visit_usd"]] *= 10
    changed = build_features(tampered)

    # Las features de 2025 se calculan con datos de 2024 o antes → no deben cambiar.
    pd.testing.assert_frame_equal(
        base.loc[last_year, FEATURES].reset_index(drop=True),
        changed.loc[last_year, FEATURES].reset_index(drop=True),
    )


def test_lag12_matches_value_twelve_months_before():
    feats = build_features(load_sales())
    i = 40
    expected = feats.loc[i - 12, "revenue_usd"]
    assert feats.loc[i, "revenue_lag12"] == expected
