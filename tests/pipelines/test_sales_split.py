"""El split respeta la regla 8 años train / 2 años test, sin fuga de datos."""
from data.pipelines.sales_forecast.dataset import (
    EXPECTED_COLUMNS,
    load_sales,
    split_by_year,
)
from data.pipelines.sales_forecast.features import build_features, drop_warmup


def test_dataset_matches_briefing():
    df = load_sales()
    assert set(EXPECTED_COLUMNS) <= set(df.columns)
    assert len(df) == 120  # 2016-01 a 2025-12, sin meses faltantes
    assert df["month"].min().strftime("%Y-%m") == "2016-01"
    assert df["month"].max().strftime("%Y-%m") == "2025-12"
    assert (df["revenue_usd"] > 0).all()
    assert df["revenue_usd"].notna().all()


def test_split_respects_8_2_rule_and_no_leakage():
    train, test = split_by_year(load_sales())
    train_years = set(train["month"].dt.year)
    test_years = set(test["month"].dt.year)

    assert len(train_years) == 8
    assert len(test_years) == 2
    assert train_years == set(range(2016, 2024))
    assert test_years == {2024, 2025}
    assert train_years.isdisjoint(test_years)
    assert train["month"].max() < test["month"].min()  # cronológico
    assert set(train["month"]).isdisjoint(set(test["month"]))
    assert len(train) + len(test) == 120


def test_model_rows_keep_the_split():
    """Tras construir features, ninguna fila de entrenamiento cae en 2024–2025."""
    raw = load_sales()
    train_raw, test_raw = split_by_year(raw)
    feats = drop_warmup(build_features(raw))
    train = feats[feats["month"].dt.year.isin(set(train_raw["month"].dt.year))]
    test = feats[feats["month"].dt.year.isin(set(test_raw["month"].dt.year))]
    assert train["month"].max() < test["month"].min()
    assert len(test) == 24  # el test no pierde meses por el warm-up
