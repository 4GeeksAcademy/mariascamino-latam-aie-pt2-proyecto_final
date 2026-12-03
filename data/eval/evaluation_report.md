# Evaluación técnica — Modelo de pronóstico de ingresos de HealthCore

**Ticket:** evaluación formal antes de promover a staging el modelo de `feature/sales-forecast-model` (Random Forest que pronostica `revenue_usd` de la fila `consolidated` con 12 meses de anticipación).

**Reproducir:** `uv run python scripts/evaluate_sales_model.py` · **Tests:** `uv run pytest`

_Las cifras de este reporte corresponden a `data/eval/sales_forecast/evaluation_metrics.json`. Al reejecutar en otro equipo pueden variar en el último dígito (diferencias de versión de NumPy/scikit-learn según la plataforma; con `random_state=42` fijo, en una misma máquina el resultado es idéntico). El diagnóstico no cambia._

> **Diagnóstico: el modelo está RAZONABLEMENTE BIEN AJUSTADO.** No tiene underfitting y no tiene un overfitting que haya que corregir. Su error en validación (2,7 % del mes) está cerca del ruido mensual irreducible de la serie (2,0 %). Probé más regularización, menos regularización y dos variantes de features, y nada mejora fuera de la variación normal entre folds. La acción correctiva no es tocar el modelo: es **promoverlo con la referencia ingenua como control** y, si se quiere bajar el error, **sumar un dato externo que anticipe el volumen de consultas** (la agenda de citas). Ver §6.

---

## 1. Qué se evaluó y cómo

- **Datos:** solo los 8 años de entrenamiento (2016–2023). Los años de prueba (2024–2025) quedan reservados y no se usan aquí. Tras el *warm-up* de features hay 67 meses utilizables (2018-06 a 2023-12).
- **Validación cruzada temporal:** `TimeSeriesSplit` con **5 folds** de ventana expansiva. Cada fold entrena con todos los meses anteriores y valida con los **11 meses siguientes**. Nunca se mezcla ni se baraja el orden.
- **Sin fuga a través del borde del fold:** todas las features usan datos de **t-12 o antes**, y cada fold de validación dura ≤ 12 meses. Así, las features de cualquier mes de validación se calculan solo con datos que ya existían al cerrar el fold de entrenamiento. `tests/pipelines/test_time_series_cv.py` lo verifica recalculando las features con los meses de validación reemplazados por valores absurdos (no cambian). También verifiqué que el test **falla** si se introduce a propósito un lag de 1 mes.
- **Errores en USD:** el modelo predice el crecimiento interanual y se convierte a USD (`ratio × ingresos del mismo mes del año anterior`). Todas las métricas están en USD y en % del ingreso mensual.

| Fold | Entrena | Valida | Meses train | MAE train | MAE validación | RMSE validación | Sesgo validación* | MAE ref. ingenua |
|---|---|---|---|---|---|---|---|---|
| 1 | 2018-06 → 2019-05 | 2019-06 → 2020-04 | 12 | 51.857 | 97.275 (3,5 %) | 134.040 | −18.149 | 92.962 |
| 2 | 2018-06 → 2020-04 | 2020-05 → 2021-03 | 23 | 55.540 | 58.645 (2,1 %) | 68.694 | −23.226 | 70.194 |
| 3 | 2018-06 → 2021-03 | 2021-04 → 2022-02 | 34 | 47.906 | 84.916 (2,9 %) | 107.642 | −27.237 | 108.161 |
| 4 | 2018-06 → 2022-02 | 2022-03 → 2023-01 | 45 | 47.658 | 68.476 (2,3 %) | 77.097 | −10.629 | 90.079 |
| 5 | 2018-06 → 2023-01 | 2023-02 → 2023-12 | 56 | 46.204 | 84.847 (2,7 %) | 100.433 | +28.559 | 100.368 |

\*Sesgo = real − pronóstico. Negativo: el modelo **sobreestimó**. Positivo: **subestimó**. Valores en USD.

## 2. Métricas: media ± desviación estándar entre folds

| Métrica | Entrenamiento | Validación |
|---|---|---|
| **MAE** | 49.833 ± 3.817 USD (1,83 % ± 0,18 %) | **78.832 ± 15.232 USD (2,69 % ± 0,57 %)** |
| **RMSE** | 63.990 ± 7.197 USD (2,35 % ± 0,31 %) | **97.581 ± 25.945 USD (3,34 % ± 0,99 %)** |
| Sesgo | — | −10.136 ± 22.503 USD |
| Referencia ingenua (MAE)** | — | 92.353 ± 14.236 USD (3,14 %) |

\*\*Mismo mes del año anterior × crecimiento medio del fold de entrenamiento.

- El modelo **le gana a la referencia ingenua en 4 de 5 folds**, con un MAE 15 % menor en promedio.
- **Ruido mensual irreducible** ≈ **2,02 % del mes (≈ 59 mil USD)**. Lo estimé como el residuo de la descomposición tendencia × estacionalidad de 2016–2023: es la variación que ninguna regla basada solo en la serie puede anticipar.

## 3. Curva de aprendizaje

![Curva de aprendizaje](learning_curve.png)

Para cada tamaño *n*, se entrena con los *n* meses más recientes antes de cada fold y se valida en el fold.

| Meses de entrenamiento | 8 | 12 | 18 | 24 | 30 | 36 | 42 |
|---|---|---|---|---|---|---|---|
| MAE train (USD) | 69k | 56k | 53k | 50k | 50k | 51k | 48k |
| MAE validación (USD) | 94k | 89k | 84k | 81k | 79k | 77k | 80k |

**Interpretación:**
- **No hay underfitting.** Las curvas no convergen en un error alto. El error de validación (~79k) queda muy por debajo de la referencia ingenua al tener historia suficiente y cerca del ruido irreducible (59k). El de entrenamiento queda incluso por debajo de ese ruido.
- **La validación se aplana a partir de ~24–30 meses.** Más historia apenas mueve el error. Los puntos de 48 y 56 meses tienen un solo fold (el 5, el más difícil), así que su leve subida no es un efecto de "más datos empeora".
- **Brecha train–validación estable de ~30k USD.** No se cierra con más datos. Sobre si es un overfitting que haya que corregir, ver §4.

## 4. ¿Es overfitting? Prueba con la regularización

![Curva de complejidad](sales_forecast/complexity_curve.png)

| `min_samples_leaf` | 1 | 2 | **3 (actual)** | 5 | 8 | 12 | 16 |
|---|---|---|---|---|---|---|---|
| MAE train | 32k | 40k | **50k** | 66k | 74k | 80k | 84k |
| MAE validación | 80k | 79k | **79k** | 79k | 81k | 84k | 89k |

Si la brecha fuera un overfitting dañino, **regularizar** (hojas más grandes) cerraría la brecha y **bajaría** el error de validación. Cierra la brecha, pero la validación **sube** (de 79k a 89k). Y si se da **más complejidad** (hoja = 1), el modelo memoriza más (train 32k) sin ganar nada en validación (80k).

Por eso la brecha es el optimismo normal de un Random Forest sobre sus propios datos de entrenamiento, no un problema de generalización. El valor actual (`min_samples_leaf=3`) es el **mínimo de validación** de la curva.

## 5. MAE vs RMSE: cuál refleja mejor el costo para HealthCore

El BRIEFING no dice explícitamente qué cuesta más, si sobreestimar o subestimar. Pide reportar el MSE en USD² y como % del ingreso mensual, y que el modelo distinga un mes bajo normal (agosto) de una caída atípica. A partir de eso y del contexto de la empresa:

- **El costo está en los errores grandes, no en los pequeños.** El pronóstico va a alimentar decisiones de capacidad clínica. Un puesto clínico tarda en promedio **47 días** en cubrirse, así que un error grande en un mes de demanda alta (temporada de gripe, oct–dic) no se puede corregir dentro del mes. En cambio, varios errores de ±2 % se absorben con horarios.
- **Métrica principal: RMSE.** Al elevar al cuadrado, penaliza más los errores grandes, que son los caros. Además es la raíz del MSE que pide el BRIEFING, en USD (no USD²), así que Finanzas lo puede leer directo: **±98 mil USD (3,3 % del mes)** en validación.
- **MAE como métrica de comunicación:** "en un mes típico nos equivocamos 79 mil USD (2,7 %)".
- **Evidencia de que no hay meses desastrosos:** RMSE/MAE en validación = **1,24**, prácticamente el 1,25 de errores "normales", sin colas. Por mes calendario, el error es **menor en oct–dic (1,0–1,6 %)**, justo la temporada donde un fallo de capacidad sería más caro. Los errores mayores están en marzo–mayo (3,6–5,6 %), meses de fluctuación moderada.
- **Sobre la dirección del error:** el sesgo cambia de signo entre folds (4 sobreestiman, 1 subestima; media −10k ± 23k) y en los años de prueba subestimó (+36k). No hay un sesgo sistemático que justifique ajustar el pronóstico hacia arriba o hacia abajo.

## 6. Respuestas al ticket

**1. ¿Underfitting, overfitting o bien ajustado?**
**Razonablemente bien ajustado.** La validación (2,7 %) está a 0,7 puntos del ruido irreducible (2,0 %), y la curva de complejidad descarta que regularizar o complejizar ayude (§3–4).

**2. ¿Qué tan estable es al cambiar los datos de entrenamiento?**
**Moderadamente estable:** MAE de validación de 2,69 % ± 0,57 % entre folds (rango 2,1 %–3,5 %). La mayor parte de la variación viene del **fold 1**, que entrena con solo 12 meses (3,5 %). Con ≥ 23 meses el rango se estrecha a 2,1 %–2,9 %. El modelo de producción entrena con 67 meses, bien dentro de la zona estable de la curva.

**3. Acción correctiva concreta**

Como el ajuste es bueno, **no** corresponde ninguna de las acciones genéricas. La evidencia descarta cada una:

| Acción genérica | Por qué no |
|---|---|
| Más datos históricos | La curva se aplana desde ~24–30 meses (§3) |
| Más complejidad | Hoja = 1 baja el error de train a 32k pero la validación no mejora (§4) |
| Más regularización | La validación empeora de 79k a 89k (§4) |
| Más features de la misma serie | Probé dos hipótesis con la misma CV (44 meses comparables), y ninguna supera la variación entre folds: ancla suavizada (nivel 12 meses × estacionalidad) 2,60 % ± 0,80 % y crecimiento anual de 12 meses 2,90 % ± 0,95 %, contra 2,75 % ± 1,02 % del modelo actual |

El error restante es la variación mes a mes del **volumen de consultas** (residuo ±3,7 %) y del **ingreso por consulta** (±3,0 %). Se compensan parcialmente entre sí (correlación −0,75) y dejan ±2,4 % en ingresos. Nada en la historia de la serie lo anticipa. Las acciones son:

1. **Promover a staging con `min_samples_leaf=3` sin cambios** y con la referencia ingenua corriendo en paralelo como control. Criterio de rollback: si el MAE del modelo supera al de la referencia durante **3 meses consecutivos**. Es necesario porque en los años de prueba la ventaja fue solo de 2,88 % contra 2,93 %, mucho menor que el 15 % de la validación cruzada.
2. **Para bajar el error por debajo del ruido de la serie, agregar un indicador adelantado del volumen de consultas:** las **citas agendadas por mes** de los sistemas de agenda (teléfono en EE. UU., agenda manual en Reino Unido) ajustadas por la **tasa de no-show (22 %)**. Ese dato solo existe con 1–3 meses de anticipación, así que no reemplaza el pronóstico anual: va en un modelo de corto plazo evaluado con esta misma CV. **Criterio de aceptación:** MAE de validación < 2,0 % (por debajo del ruido actual) y mejor que la referencia en 5 de 5 folds.
3. **Mantener la alarma de PSI** sobre `avg_revenue_per_visit_usd`, que ya mostró un cambio fuerte (0,48) entre train y test. Si el ingreso por consulta cambia de régimen (tarifas, mezcla de servicios), el error deja de estar cerca del ruido y hay que reentrenar.

---

### Archivos generados

| Archivo | Contenido |
|---|---|
| `data/eval/learning_curve.png` | Curva de aprendizaje |
| `data/eval/sales_forecast/complexity_curve.png` | Error vs regularización |
| `data/eval/sales_forecast/cv_results.csv` | Métricas por fold |
| `data/eval/sales_forecast/evaluation_metrics.json` | Todas las métricas, curvas y experimentos |
| `tests/pipelines/test_time_series_cv.py` | Orden cronológico de los folds y ausencia de fuga |
