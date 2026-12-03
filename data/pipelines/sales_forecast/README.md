# Pipeline `sales_forecast` — Pronóstico de ingresos mensuales de HealthCore

Responde al ticket de Finanzas: **¿podemos predecir los ingresos de los próximos meses con un error aceptable, antes de invertir en un dashboard ejecutivo?**

**Respuesta corta:** sí. Pronosticando con 12 meses de anticipación, el modelo se equivoca **en promedio un 2,9 %** (≈ 96 mil USD sobre un mes típico de 3,4 M USD) en los dos años que nunca vio (2024–2025). Pero hay que decirlo con honestidad: una regla simple ("mismo mes del año pasado × crecimiento promedio") se equivoca casi lo mismo (2,9 %). El modelo no gana por precisión: lo que aporta es una banda de variabilidad cuantificada y una base para sumar más señales.

---

## Cómo correrlo

Desde la raíz del monorepo:

```bash
uv sync                                       # instala dependencias (pyproject.toml + uv.lock)
uv run python scripts/train_sales_model.py   # entrena, evalúa y genera gráficos
uv run python scripts/evaluate_sales_model.py # validación cruzada temporal y curva de aprendizaje
uv run pytest                                 # tests de split, causalidad de features y CV temporal
```

| Archivo | Qué es |
|---|---|
| `data/raw/healthcore_sales.csv` | Dataset provisto (120 meses, 2016-01 a 2025-12, fila `consolidated`) |
| `data/pipelines/sales_forecast/dataset.py` | Carga, validación de columnas del BRIEFING, nulos y split 8/2 años |
| `data/pipelines/sales_forecast/features.py` | Features causales (lag 12, rolling, calendario) |
| `data/pipelines/sales_forecast/model.py` | Random Forest + banda de variabilidad + justificación del algoritmo |
| `data/pipelines/sales_forecast/metrics.py` | MSE, PSI, Gini normalizado, K2 Score |
| `scripts/train_sales_model.py` | Script de entrenamiento y evaluación |
| `data/eval/sales_forecast/` | `forecast_vs_actual.png`, `decomposition.png`, `metrics.json` |
| `tests/pipelines/` | `test_sales_split.py`, `test_sales_features.py`, `test_time_series_cv.py` |
| `data/pipelines/sales_forecast/evaluation.py` | Validación cruzada temporal, curva de aprendizaje y curva de complejidad |
| `scripts/evaluate_sales_model.py` | Evaluación técnica (solo con los años de entrenamiento) |
| `data/eval/evaluation_report.md` | **Reporte de evaluación: diagnóstico de ajuste y acción correctiva** |

---

## Decisiones de diseño

**1. Split por tiempo, no aleatorio.** Entrenamiento: 2016–2023 (8 años). Prueba: 2024–2025 (2 años). Un `train_test_split` aleatorio metería meses de 2025 en el entrenamiento y el error saldría artificialmente bajo.

**2. El modelo predice el crecimiento interanual, no los dólares.** Random Forest y XGBoost **no pueden predecir valores fuera del rango que vieron**. Los ingresos crecen cada año, así que 2024–2025 están por encima de todo lo visto en entrenamiento (máximo 3,73 M en train frente a 4,04 M en test). Un Random Forest entrenado sobre los dólares directos se equivoca un **4,9 %**, porque se queda "pegado" al techo histórico. Por eso el target es `ingresos(t) / ingresos(t-12)`, que siempre se mueve entre ~1,01 y ~1,07. Después se convierte a USD multiplicando por el mismo mes del año anterior, que ya trae la estacionalidad (picos de oct–dic, caídas de jul–ago).

**3. Horizonte de 12 meses, sin fuga de datos.** Todas las features usan datos de **12 o más meses atrás**: el crecimiento interanual de hace un año, su media y desviación en ventanas de 6 meses, el crecimiento de visitas y el del ingreso por visita, más el mes codificado como seno y coseno. Así, el pronóstico de 2024 completo se hace solo con datos hasta diciembre de 2023. En la práctica: cada diciembre se corre el modelo y se obtiene el pronóstico del año siguiente. Los primeros 29 meses se pierden como *warm-up* (no tienen historia suficiente), así que el modelo entrena con 67 meses.

**4. Random Forest en lugar de XGBoost** (ver docstring en `model.py`):
- **Pocos datos:** 67 filas de entrenamiento. XGBoost tiende a sobreajustar y su ventaja aparece con más datos y más tuning.
- **Explicabilidad:** Finanzas pidió algo que no fuera caja negra. Se explica en una frase: *"promediamos 500 árboles de decisión, cada uno entrenado con una muestra distinta del histórico"*.
- **Banda de variabilidad:** los errores *out-of-bag* de cada árbol (en los meses que no vio) dan el rango sin supuestos extra.
- **Tiempo de ajuste:** funciona bien con parámetros razonables. Con 67 filas no hay datos suficientes para validar un tuning fino.

**5. Escalado.** `StandardScaler` dentro del `Pipeline`, ajustado **solo con train**. A los árboles no les afecta la escala, pero así el pipeline queda seguro si se cambia el estimador.

**6. Nulos.** El dataset no tiene nulos ni meses faltantes. `load_sales()` igual reindexa el rango mensual completo e interpola huecos internos, para proteger contra exports incompletos futuros. Además valida que `revenue_usd` sea siempre positivo.

**7. Semilla fija.** `random_state=42` en el modelo, así el experimento es reproducible.

---

## Resultados sobre el conjunto de prueba (2024–2025, 24 meses)

| Métrica | Valor | Lectura para Finanzas |
|---|---|---|
| **MSE** | ≈ 1,41 × 10¹⁰ USD² | Difícil de leer directo (USD al cuadrado). Su raíz, el **RMSE**, es **≈ 119 mil USD = 3,5 % del ingreso mensual promedio** |
| **MAPE** | **2,88 %** | "En promedio, el pronóstico de un mes se aleja 2,9 % del real" |
| MAE | ≈ 96 mil USD | Error típico de un mes en dólares |
| **Gini normalizado** | **0,91** | El modelo ordena muy bien los meses de alto y bajo ingreso: distingue un agosto normal de un octubre de gripe |
| **K2 Score** (D'Agostino) | K² ≈ 2,0, **p ≈ 0,37** | No hay evidencia de que los errores estén sesgados o tengan colas raras (p > 0,05): el modelo no se equivoca sistemáticamente hacia un lado |
| **PSI** ingresos train→test | 4,07 (cambio fuerte) | Esperado: los ingresos crecen cada año. Es la razón para modelar el crecimiento y no los dólares |
| **PSI** target (crecimiento) train→test | **0,08 (estable)** | La variable que el modelo aprende no cambió de distribución entre train y test |
| **PSI** ingreso por visita train→test | 0,48 (cambio fuerte) | El ingreso promedio por consulta en 2024–2025 se movió respecto al histórico. Hay que vigilarlo: puede reflejar cambios de tarifas o de mezcla de servicios |
| PSI predicción vs real (test) | 0,32 | Con solo 24 meses es un número ruidoso. Se reporta por transparencia |
| Cobertura banda P10–P90 | 67 % (esperado ~80 %) | La banda es algo optimista. Para decisiones de presupuesto conviene leerla como "rango probable", no como garantía |

**Comparación honesta con referencias:**

| Modelo | MAPE test | Gini |
|---|---|---|
| **Random Forest sobre crecimiento (este)** | **2,88 %** | 0,91 |
| Referencia ingenua: mismo mes año anterior × crecimiento medio | 2,93 % | 0,91 |
| Random Forest sobre ingresos en USD | 4,87 % | 0,88 |

Variables más importantes: crecimiento interanual de hace 12 meses (38 %) y su media móvil (30 %). El modelo aprende que los años de crecimiento alto y bajo se alternan (patrón 2 %/6 % del BRIEFING).

---

## Por qué un MSE bajo no es suficiente por sí solo

- **Puede ser un MSE de entrenamiento.** Un modelo que memoriza el pasado tiene error casi cero en train y falla en años nuevos. Por eso todas las métricas de arriba son **solo sobre 2024–2025**, que el modelo nunca vio.
- **No dice si el modelo es mejor que una regla simple.** Aquí el MSE se ve bien, pero la referencia ingenua obtiene casi el mismo. Sin esa comparación, se sobrevendería el modelo.
- **No dice si el error es sistemático.** Un MSE razonable puede esconder que el modelo siempre subestima (por ejemplo, los árboles que no extrapolan). El **K2** sobre los residuos revisa eso.
- **No dice si distingue meses buenos de malos.** Para Sandra importa saber si una caída es la de agosto de siempre o una anomalía. Eso lo mide el **Gini**.
- **No dice si los datos cambiaron.** Si la mezcla de negocio cambia (por ejemplo, abre una clínica nueva), un MSE histórico deja de ser válido. El **PSI** es la alarma para eso.
- **Está en USD².** Nadie en Finanzas piensa en dólares al cuadrado. Por eso se reporta también el RMSE como % del mes promedio y el MAPE.

---

## Recomendación para el ticket

Es viable avanzar con el dashboard usando un pronóstico a 12 meses, con un error esperado de **±3 % mensual** y la banda P10–P90 como rango. Antes de presentarlo como "modelo de IA", conviene:
1. Mostrar siempre la referencia ingenua al lado, porque hoy rinde casi igual.
2. Monitorear el PSI del ingreso por visita, que ya muestra un cambio.
3. Sumar señales que la serie sola no tiene (agenda de citas, tasa de no-show, aperturas de clínicas) para que el modelo pueda superar de verdad a la regla simple.

> Nota regulatoria: el dataset solo contiene ingresos agregados mensuales, sin datos de pacientes. Queda fuera del alcance de HIPAA / UK GDPR para este ejercicio.
