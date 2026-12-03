"""Entrena y evalúa el modelo de pronóstico de ingresos de HealthCore.

Uso (desde la raíz del monorepo):
    uv run python scripts/train_sales_model.py

Salidas en data/eval/sales_forecast/:
    forecast_vs_actual.png  predicción + banda P10–P90 vs real (2 años de test)
    decomposition.png       tendencia / estacionalidad / residuo (diagnóstico)
    metrics.json            todas las métricas sobre el conjunto de prueba
"""
import json
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import matplotlib.ticker as mtick  # noqa: E402
import numpy as np  # noqa: E402
from sklearn.ensemble import RandomForestRegressor  # noqa: E402
from statsmodels.tsa.seasonal import seasonal_decompose  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from data.pipelines.sales_forecast.dataset import load_sales, split_by_year  # noqa: E402
from data.pipelines.sales_forecast.features import (  # noqa: E402
    BASE,
    TARGET_RATIO,
    build_features,
    drop_warmup,
)
from data.pipelines.sales_forecast.metrics import (  # noqa: E402
    k2_score,
    mape,
    mse,
    normalized_gini,
    psi,
)
from data.pipelines.sales_forecast.model import (  # noqa: E402
    SEED,
    feature_importance,
    fit,
    predict_with_band,
)

OUT_DIR = REPO_ROOT / "data" / "eval" / "sales_forecast"


def regression_report(y_true, y_pred) -> dict:
    y_true, y_pred = np.asarray(y_true), np.asarray(y_pred)
    m = mse(y_true, y_pred)
    rmse = float(np.sqrt(m))
    return {
        "mse_usd2": m,
        "rmse_usd": rmse,
        "rmse_pct_of_mean_month": rmse / float(np.mean(y_true)) * 100,
        "mae_usd": float(np.mean(np.abs(y_true - y_pred))),
        "mape_pct": mape(y_true, y_pred),
        "gini_normalized": normalized_gini(y_true, y_pred),
    }


def plot_decomposition(df):
    result = seasonal_decompose(
        df.set_index("month")["revenue_usd"], model="multiplicative", period=12
    )
    fig = result.plot()
    fig.set_size_inches(10, 7)
    fig.suptitle("HealthCore · descomposición de ingresos mensuales", y=1.0)
    fig.tight_layout()
    fig.savefig(OUT_DIR / "decomposition.png", dpi=150, bbox_inches="tight")
    plt.close(fig)


def plot_forecast(train_raw, pred):
    fig, ax = plt.subplots(figsize=(11, 5))
    hist = train_raw[train_raw["month"] >= "2021-01-01"]
    ax.plot(hist["month"], hist["revenue_usd"], color="#9aa3ad", lw=1.5,
            label="Histórico (entrenamiento)")
    ax.fill_between(pred["month"], pred["band_low"], pred["band_high"],
                    color="#4a7fd4", alpha=0.20, label="Rango de variabilidad (P10–P90)")
    ax.plot(pred["month"], pred["pred"], color="#4a7fd4", lw=2, ls="--",
            marker="o", ms=3, label="Pronóstico (Random Forest)")
    ax.plot(pred["month"], pred["actual"], color="#1d2733", lw=2,
            marker="o", ms=3, label="Real (test 2024–2025)")
    ax.axvline(pred["month"].min(), color="#c0392b", lw=1, ls=":")
    ax.text(pred["month"].min(), ax.get_ylim()[1], "  inicio test",
            color="#c0392b", va="top", fontsize=9)
    ax.yaxis.set_major_formatter(mtick.FuncFormatter(lambda v, _: f"${v/1e6:.1f}M"))
    ax.set_title("HealthCore · Pronóstico de ingresos mensuales vs real (2 años de prueba)")
    ax.set_ylabel("Ingresos mensuales (USD)")
    ax.grid(alpha=0.3)
    ax.legend(loc="upper left", fontsize=9)
    fig.tight_layout()
    fig.savefig(OUT_DIR / "forecast_vs_actual.png", dpi=150)
    plt.close(fig)


def main() -> dict:
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    raw = load_sales()
    train_raw, test_raw = split_by_year(raw)

    # Features sobre la serie completa (todas causales: usan t-12 o antes),
    # después se asigna cada fila a train/test por su AÑO, igual que el split.
    feats = drop_warmup(build_features(raw))
    train_years = set(train_raw["month"].dt.year)
    test_years = set(test_raw["month"].dt.year)
    train = feats[feats["month"].dt.year.isin(train_years)]
    test = feats[feats["month"].dt.year.isin(test_years)]

    model = fit(train)
    pred = predict_with_band(model, test)
    residuals = pred["actual"] - pred["pred"]

    rf_report = regression_report(pred["actual"], pred["pred"])
    rf_report["k2"] = k2_score(residuals)
    rf_report["band_coverage_pct"] = float(
        ((pred["actual"] >= pred["band_low"]) & (pred["actual"] <= pred["band_high"])).mean() * 100
    )
    rf_report["bias_usd"] = float(residuals.mean())

    # Baseline 1: "mismo mes del año pasado × crecimiento medio del train".
    naive_pred = test[BASE] * train[TARGET_RATIO].mean()
    naive_report = regression_report(test["revenue_usd"], naive_pred)

    # Baseline 2: Random Forest sobre el nivel de ingresos (sin ratio), para
    # mostrar el problema de extrapolación de los árboles.
    level_cols = ["month_sin", "month_cos", BASE]
    rf_level = RandomForestRegressor(n_estimators=500, min_samples_leaf=3, random_state=SEED)
    rf_level.fit(train[level_cols], train["revenue_usd"])
    level_report = regression_report(test["revenue_usd"], rf_level.predict(test[level_cols]))

    # PSI entre train y test (estabilidad de las distribuciones).
    psi_report = {
        "revenue_usd": psi(train_raw["revenue_usd"], test_raw["revenue_usd"]),
        "yoy_ratio_target": psi(train[TARGET_RATIO], test[TARGET_RATIO]),
        "avg_revenue_per_visit_usd": psi(
            train_raw["avg_revenue_per_visit_usd"], test_raw["avg_revenue_per_visit_usd"]
        ),
        "predictions_vs_actual_test": psi(pred["actual"], pred["pred"]),
    }

    results = {
        "model": "RandomForestRegressor sobre crecimiento interanual (horizonte 12 meses)",
        "seed": SEED,
        "train_period": f"{train_raw['month'].min():%Y-%m} a {train_raw['month'].max():%Y-%m}",
        "train_rows_used": int(len(train)),
        "warmup_rows_dropped": int(len(train_raw) - len(train)),
        "test_period": f"{test_raw['month'].min():%Y-%m} a {test_raw['month'].max():%Y-%m}",
        "test_rows": int(len(test)),
        "mean_monthly_revenue_test_usd": float(test["revenue_usd"].mean()),
        "random_forest": rf_report,
        "psi": psi_report,
        "baseline_seasonal_naive": naive_report,
        "baseline_rf_on_revenue_level": level_report,
        "feature_importance": feature_importance(model).round(4).to_dict(),
        "test_predictions": [
            {k: (v.strftime("%Y-%m") if k == "month" else round(float(v), 2)) for k, v in row.items()}
            for row in pred.to_dict("records")
        ],
    }

    plot_decomposition(raw)
    plot_forecast(train_raw, pred)
    (OUT_DIR / "metrics.json").write_text(json.dumps(results, indent=2, ensure_ascii=False))

    r = rf_report
    print(f"Train: {results['train_period']} ({results['train_rows_used']} filas tras warm-up)")
    print(f"Test : {results['test_period']} ({results['test_rows']} filas)")
    print(f"MSE  : {r['mse_usd2']:,.0f} USD²  | RMSE {r['rmse_usd']:,.0f} USD "
          f"({r['rmse_pct_of_mean_month']:.2f}% del mes promedio)")
    print(f"MAPE : {r['mape_pct']:.2f}%  | MAE {r['mae_usd']:,.0f} USD")
    print(f"Gini : {r['gini_normalized']:.3f}")
    print(f"K2   : {r['k2']['k2']:.3f} (p={r['k2']['p_value']:.3f})")
    print(f"PSI  : {psi_report}")
    print(f"Cobertura banda P10–P90: {r['band_coverage_pct']:.0f}%")
    print(f"Baseline estacional ingenuo MAPE: {naive_report['mape_pct']:.2f}%")
    print(f"Baseline RF sobre nivel MAPE    : {level_report['mape_pct']:.2f}%")
    return results


if __name__ == "__main__":
    main()
