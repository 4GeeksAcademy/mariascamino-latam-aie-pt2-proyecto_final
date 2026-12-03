"""Evaluación técnica del modelo de pronóstico de ingresos de HealthCore.

Uso (desde la raíz del monorepo):
    uv run python scripts/evaluate_sales_model.py

Solo usa los 8 años de entrenamiento (2016–2023). Salidas:
    data/eval/learning_curve.png                  curva de aprendizaje (train vs validación)
    data/eval/sales_forecast/complexity_curve.png error vs regularización (min_samples_leaf)
    data/eval/sales_forecast/cv_results.csv       métricas por fold
    data/eval/sales_forecast/evaluation_metrics.json
El análisis escrito está en data/eval/evaluation_report.md.
"""
import json
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import matplotlib.ticker as mtick  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from sklearn.base import clone  # noqa: E402
from statsmodels.tsa.seasonal import seasonal_decompose  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from data.pipelines.sales_forecast.dataset import load_sales, split_by_year  # noqa: E402
from data.pipelines.sales_forecast.evaluation import (  # noqa: E402
    complexity_curve,
    cross_validate,
    learning_curve,
    make_cv,
    training_rows,
)
from data.pipelines.sales_forecast.features import (  # noqa: E402
    BASE,
    FEATURES,
    TARGET_RATIO,
    build_features,
)
from data.pipelines.sales_forecast.model import make_model  # noqa: E402

EVAL_DIR = REPO_ROOT / "data" / "eval"
OUT_DIR = EVAL_DIR / "sales_forecast"
usd_k = mtick.FuncFormatter(lambda v, _: f"${v/1e3:.0f}k")


def noise_floor_pct(train_raw: pd.DataFrame) -> float:
    """Ruido mensual irreducible: residuo de la descomposición tendencia × estacionalidad."""
    resid = seasonal_decompose(
        train_raw.set_index("month")["revenue_usd"], model="multiplicative", period=12
    ).resid.dropna()
    return float((resid - 1).abs().mean() * 100)


def noise_breakdown(train_raw: pd.DataFrame) -> dict:
    """Desviación del residuo mensual (log, en %) de ingresos, consultas e ingreso por consulta."""
    out = {}
    logs = {}
    for col in ["revenue_usd", "visits_count", "avg_revenue_per_visit_usd"]:
        r = np.log(seasonal_decompose(train_raw.set_index("month")[col],
                                      model="multiplicative", period=12).resid.dropna())
        logs[col] = r
        out[f"{col}_resid_std_pct"] = float(r.std() * 100)
    out["corr_visits_vs_revenue_per_visit"] = float(
        np.corrcoef(logs["visits_count"], logs["avg_revenue_per_visit_usd"])[0, 1])
    return out


def feature_experiments() -> dict:
    """Hipótesis de mejora probadas con la misma CV (MAE de validación en % del mes)."""
    raw = load_sales()
    f = build_features(raw)
    y = f["revenue_usd"]
    level = y.rolling(12).mean()
    season = y / level
    f["anchor_smooth"] = level.shift(12) * (season.shift(12) + season.shift(24)) / 2
    f["ratio_smooth"] = y / f["anchor_smooth"]
    f["r_lag12"] = f["ratio_smooth"].shift(12)
    f["r_roll6_lag12"] = f["ratio_smooth"].shift(12).rolling(6).mean()
    annual = y.rolling(12).sum()
    growth = annual / annual.shift(12)
    f["annual_growth_lag12"] = growth.shift(12)
    f["annual_growth_lag24"] = growth.shift(24)

    smooth_feats = ["month_sin", "month_cos", "r_lag12", "r_roll6_lag12"] + FEATURES[2:]
    annual_feats = FEATURES + ["annual_growth_lag12", "annual_growth_lag24"]
    needed = sorted(set(FEATURES + smooth_feats + annual_feats + [TARGET_RATIO, "ratio_smooth"]))
    rows = f.dropna(subset=needed)
    rows = rows[rows["month"].dt.year < 2024].reset_index(drop=True)

    def cv_mae_pct(feats, target, anchor):
        out = []
        for tr, va in make_cv(len(rows)).split(rows):
            m = clone(make_model()).fit(rows.iloc[tr][feats], rows.iloc[tr][target])
            v = rows.iloc[va]
            err = v["revenue_usd"] - m.predict(v[feats]) * v[anchor]
            out.append(float(err.abs().mean() / v["revenue_usd"].mean() * 100))
        return {"mean": float(np.mean(out)), "std": float(np.std(out, ddof=1))}

    return {
        "rows_compared": int(len(rows)),
        "current_model": cv_mae_pct(FEATURES, TARGET_RATIO, BASE),
        "smoothed_anchor": cv_mae_pct(smooth_feats, "ratio_smooth", "anchor_smooth"),
        "annual_growth_features": cv_mae_pct(annual_feats, TARGET_RATIO, BASE),
    }


def oof_error_by_month(df: pd.DataFrame) -> dict:
    """Error absoluto medio (% del mes) por mes calendario, con predicciones fuera de fold."""
    parts = []
    for tr, va in make_cv(len(df)).split(df):
        m = clone(make_model()).fit(df.iloc[tr][FEATURES], df.iloc[tr][TARGET_RATIO])
        v = df.iloc[va]
        pred = m.predict(v[FEATURES]) * v[BASE]
        parts.append(pd.DataFrame({"m": v["month"].dt.month,
                                   "ape": (v["revenue_usd"] - pred).abs() / v["revenue_usd"] * 100}))
    oof = pd.concat(parts)
    return {int(k): round(float(v), 2) for k, v in oof.groupby("m")["ape"].mean().items()}


def plot_learning_curve(lc, floor_usd, naive_usd):
    fig, ax = plt.subplots(figsize=(10, 5.5))
    x = lc["n_train"]
    for col, label, color in [("train", "Error de entrenamiento", "#4a7fd4"),
                              ("val", "Error de validación (CV temporal)", "#d4664a")]:
        mean, std = lc[f"{col}_mae_mean"], lc[f"{col}_mae_std"].fillna(0)
        ax.plot(x, mean, marker="o", color=color, lw=2, label=label)
        ax.fill_between(x, mean - std, mean + std, color=color, alpha=0.15)
    ax.axhline(floor_usd, color="#555", ls=":", lw=1.5,
               label=f"Ruido mensual irreducible (≈ {floor_usd/1e3:.0f}k USD)")
    ax.axhline(naive_usd, color="#999", ls="--", lw=1.2,
               label=f"Referencia ingenua en validación (≈ {naive_usd/1e3:.0f}k USD)")
    for _, r in lc.iterrows():
        ax.annotate(f"{int(r['folds'])} fold{'s' if r['folds'] > 1 else ''}",
                    (r["n_train"], r["val_mae_mean"]), textcoords="offset points",
                    xytext=(0, 8), ha="center", fontsize=7, color="#d4664a")
    ax.yaxis.set_major_formatter(usd_k)
    ax.set_xlabel("Meses usados para entrenar (los más recientes antes de cada fold)")
    ax.set_ylabel("MAE mensual (USD)")
    ax.set_title("HealthCore · Curva de aprendizaje del pronóstico de ingresos (Random Forest)")
    ax.set_ylim(0, None)
    ax.grid(alpha=0.3)
    ax.legend(fontsize=9, loc="lower left")
    fig.tight_layout()
    fig.savefig(EVAL_DIR / "learning_curve.png", dpi=150)
    plt.close(fig)


def plot_complexity(cc, current_leaf=3):
    fig, ax = plt.subplots(figsize=(9, 4.5))
    ax.plot(cc["min_samples_leaf"], cc["train_mae_mean"], marker="o", color="#4a7fd4",
            lw=2, label="Entrenamiento")
    ax.plot(cc["min_samples_leaf"], cc["val_mae_mean"], marker="o", color="#d4664a",
            lw=2, label="Validación (media 5 folds)")
    ax.axvline(current_leaf, color="#555", ls=":", label="Modelo actual (min_samples_leaf=3)")
    ax.yaxis.set_major_formatter(usd_k)
    ax.set_xlabel("min_samples_leaf  ←  más complejo  ·  más regularizado  →")
    ax.set_ylabel("MAE mensual (USD)")
    ax.set_title("Error vs regularización del Random Forest")
    ax.grid(alpha=0.3)
    ax.legend(fontsize=9)
    fig.tight_layout()
    fig.savefig(OUT_DIR / "complexity_curve.png", dpi=150)
    plt.close(fig)


def mean_std(s: pd.Series) -> dict:
    return {"mean": float(s.mean()), "std": float(s.std(ddof=1))}


def main() -> dict:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    raw = load_sales()
    train_raw, _ = split_by_year(raw)
    df = training_rows()

    cv = cross_validate(df)
    lc = learning_curve(df)
    cc = complexity_curve(df)
    exps = feature_experiments()
    by_month = oof_error_by_month(df)

    floor_pct = noise_floor_pct(train_raw)
    val_mean_rev = float(np.mean([df.iloc[va]["revenue_usd"].mean()
                                  for _, va in make_cv(len(df)).split(df)]))
    floor_usd = floor_pct / 100 * val_mean_rev

    plot_learning_curve(lc, floor_usd, cv["naive_val_mae_usd"].mean())
    plot_complexity(cc)
    cv.to_csv(OUT_DIR / "cv_results.csv", index=False)

    results = {
        "training_rows": int(len(df)),
        "training_period_with_features": f"{df['month'].min():%Y-%m} a {df['month'].max():%Y-%m}",
        "cv": {"strategy": "TimeSeriesSplit (ventana expansiva, sin shuffle)",
               "n_splits": int(len(cv)), "val_months_per_fold": int(cv["n_val"].iloc[0])},
        "metrics_usd": {
            "train_mae": mean_std(cv["train_mae_usd"]),
            "val_mae": mean_std(cv["val_mae_usd"]),
            "train_rmse": mean_std(cv["train_rmse_usd"]),
            "val_rmse": mean_std(cv["val_rmse_usd"]),
            "val_bias": mean_std(cv["val_bias_usd"]),
            "naive_val_mae": mean_std(cv["naive_val_mae_usd"]),
        },
        "metrics_pct_of_month": {
            "train_mae": mean_std(cv["train_mae_pct"]),
            "val_mae": mean_std(cv["val_mae_pct"]),
            "train_rmse": mean_std(cv["train_rmse_pct"]),
            "val_rmse": mean_std(cv["val_rmse_pct"]),
            "naive_val_mae": mean_std(cv["naive_val_mae_pct"]),
        },
        "val_rmse_over_mae": float(cv["val_rmse_usd"].mean() / cv["val_mae_usd"].mean()),
        "noise_floor_mae_pct": floor_pct,
        "noise_floor_mae_usd": floor_usd,
        "noise_breakdown": noise_breakdown(train_raw),
        "folds_beating_naive": int((cv["val_mae_usd"] < cv["naive_val_mae_usd"]).sum()),
        "val_abs_error_pct_by_calendar_month": by_month,
        "learning_curve": lc.round(1).to_dict("records"),
        "complexity_curve": cc.round(1).to_dict("records"),
        "feature_experiments_val_mae_pct": exps,
    }
    (OUT_DIR / "evaluation_metrics.json").write_text(
        json.dumps(results, indent=2, ensure_ascii=False))

    m, p = results["metrics_usd"], results["metrics_pct_of_month"]
    print(cv[["fold", "train_from", "train_to", "val_from", "val_to", "train_mae_usd",
              "val_mae_usd", "val_rmse_usd", "naive_val_mae_usd"]].round(0).to_string(index=False))
    print(f"\nMAE  train {m['train_mae']['mean']:,.0f} ± {m['train_mae']['std']:,.0f} | "
          f"val {m['val_mae']['mean']:,.0f} ± {m['val_mae']['std']:,.0f} USD "
          f"({p['val_mae']['mean']:.2f}% ± {p['val_mae']['std']:.2f}%)")
    print(f"RMSE train {m['train_rmse']['mean']:,.0f} ± {m['train_rmse']['std']:,.0f} | "
          f"val {m['val_rmse']['mean']:,.0f} ± {m['val_rmse']['std']:,.0f} USD")
    print(f"Ruido irreducible ≈ {floor_pct:.2f}% (≈ {floor_usd:,.0f} USD) | "
          f"naive val MAE {m['naive_val_mae']['mean']:,.0f} | folds que ganan a naive: "
          f"{results['folds_beating_naive']}/5")
    print("\nCurva de aprendizaje:\n", lc.round(0).to_string(index=False))
    print("\nCurva de complejidad:\n", cc.round(0).to_string(index=False))
    print("\nRuido por componente:", {k: round(v, 2) for k, v in results["noise_breakdown"].items()})
    print("\nError % por mes calendario (validación):", by_month)
    print("\nExperimentos:", json.dumps(exps, indent=1))
    return results


if __name__ == "__main__":
    main()
