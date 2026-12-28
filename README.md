# `finops-reconciler-bi`

**Concilia extractos bancarios reales (Norma 43 AEB, SEPA `CAMT.053` y CSV/Excel) contra tu libro ERP, audita fugas de gasto en menos de 1 segundo y entrega un esquema en estrella listo para Power BI — con aritmética `Decimal` pura, cero API keys y sin errores silenciosos.**

## En Lenguaje de Negocio: Qué Resuelve y Qué Papel Cumplen los Dos Corpus de Datos

En tesorería, controlling y BI de una PYME o empresa mediana, los descuadres mensuales rara vez vienen de una fórmula "difícil": vienen de **fricciones reales que los scripts rápidos y los paneles improvisados tragan en silencio**:
- Extractos bancarios con fechas en `UTC` que caen en el mes equivocado al convertir a `Europe/Madrid`, signos invertidos o re-subidas con días solapados que duplican el saldo.
- Traspasos internos entre cuentas propias (ej. Santander a CaixaBank) contabilizados por error como gasto e ingreso, inflando el flujo operativo.
- Remesas SEPA (`1` cargo bancario liquidando `3` facturas), pagos fraccionados y descriptores bancarios de tarjeta (`AMZN MKTP ES*`) que no coinciden literalmente con la razón social del ERP (`Amazon EU S.à r.l.`).
- **Trampa SQL de *fan-out* en BI:** cruzar presupuesto mensual directamente contra transacciones diarias en SQL o Power Query multiplica el presupuesto por el número de facturas del mes (`12x`), generando informes directivos falsos.
- Pagos duplicados, fraccionamiento sin contrato e importes centinela (`99.999.999,00 USD`) ocultos entre miles de filas con departamentos vacíos.

`finops-reconciler-bi` resuelve ambos frentes (`B1` Analítica/BI gobernada + `B2` Limpieza financiera y conciliación 3 vías) en un solo motor determinístico ejecutable en local en Windows/Linux/macOS (`0 EUR`, sin API keys):
- **Rechaza extractos rotos antes de contaminar el BI** (checksum de registro `33` en Cuaderno 43 AEB, cuadre `OPBD/CLBD` y protección anti-XXE en `CAMT.053`, deriva de cabeceras CSV).
- **Nunca descarta filas corruptas en silencio:** cualquier nota de texto dentro de un importe o fecha truncada entra íntegra en `quarantine_records` (`Cuarentena_Datos`).
- **Separa el cálculo del visual:** construye un **Esquema en Estrella en SQLite + Parquet verificado con DuckDB**, publica vistas SQL gobernadas y entrega el paquete listo para conectar a **Power BI Desktop** en 2 minutos (`powerbi/connect_star_schema.pq`, `powerbi/semantic_measures.dax` y `powerbi/SEMANTIC_DICTIONARY.md`), junto con un **Excel ejecutivo de 7 hojas** y un **memo diagnóstico Markdown**.

### Separación Transparente de los Dos Corpus Incluidos
Para que las métricas sean auditables sin mezclar datos reales con pruebas sintéticas:
1. **Corpus Público Real (`SA1–SA6` Spend Audit):** **`7.876` pagos reales** de 120 proveedores municipales de la Ciudad de Chicago (`chicago_payments_sample.csv`, dominio público / MIT) **+** **`50` filas crudas en vivo** del portal oficial Socrata `s4vu-giwb` (donde aparecen **10 fechas truncadas reales** como `"2009"`, `"2018"` o `"2023"` que activan la cuarentena, **`52,06%`** de departamentos vacíos, **`567`** pagos a entidades estatutarias y **`1` importe centinela real** de `99.999.999,00 USD` en `COOK COUNTY TREASURER`). Incluye *fixtures* offline reales en `tests/fixtures/` para correr `pytest` sin red.
2. **Suite Controlada de Estándares Bancarios España + ERP (`C1–C8` + Modelo Estrella):** extractos determinísticos en **Cuaderno 43 AEB (`.n43`)**, **SEPA `CAMT.053` (`.xml`)** y **CSV/Excel bancarios, ERP y presupuesto** diseñados específicamente para ejercitar 15 trampas contables y de BI que los datasets municipales estadounidenses no contienen (remesas SEPA `1-a-N`, `UTC -> Europe/Madrid`, traspasos propios, caja chica, *fan-out* de presupuesto y cierre mensual inmutable).

---

## Arquitectura

```mermaid
flowchart LR
    subgraph Ingesta["1. Ingesta con Contratos y Cuarentena (0 EUR local)"]
        N43["Cuaderno 43 AEB (.n43)\n(Registros 11/22/23/33/88)"]
        CAMT["SEPA CAMT.053 (.xml)\n(XML seguro anti-XXE + OPBD/CLBD)"]
        CSV["CSV / Excel Bancos y ERP\n(Contratos · Signo · UTC->Madrid)"]
        CHI["Pagos Publicos Reales Chicago\n(7.876 filas + Socrata s4vu-giwb)"]
    end

    subgraph Core["2. Motor FinOps Vectorizado (Decimal puro)"]
        QUAR["Validador de Esquema\n+ Tabla Quarantine (0 silent drops)"]
        REC["Conciliador 3 Vias\n(1:1 · Remesas 1:N · Plazos N:1 · Alias · Traspasos · Efectivo)"]
        AUD["Controles C1-C8 y Spend Audit SA1-SA6\n(0 iterrows · Cierre Mensual SHA-256)"]
    end

    subgraph BI["3. Star Schema + Capa Semantica + Salidas"]
        DW[("SQLite WAL + Parquet / DuckDB\n(4 Dims + 5 Facts + Workflow SoD)")]
        SEM["Capa Semantica SQL + Pack Power BI\n(semantic_views.sql · .dax · .pq)"]
        OUT["Salidas Limpias\n(Excel 7 hojas · Memo Diagnostico · API / MCP RO)"]
    end

    N43 --> QUAR
    CAMT --> QUAR
    CSV --> QUAR
    CHI --> QUAR
    QUAR --> REC --> AUD --> DW --> SEM --> OUT
```

---

## Prueba Empírica: Script Ingenuo vs Sistema Verificado

El script de referencia (`src/finops_reconciler_bi/bench/naive_baseline.py`, ~100 líneas típicas de analista junior o prompt básico con `float`, `pd.to_numeric(..., errors='coerce').fillna(0)`, `pd.to_datetime(utc).dt.date` y `LEFT JOIN` directo de presupuesto) **funciona al 100% en un CSV limpio sin fricciones** (`clean_sanity: naive_ok=True, verified_ok=True`).

Al ejecutar ambos sistemas frente a **15 escenarios reales de fallo bancario, contable y de BI** (`finops-bi compare-naive --out outputs/naive_vs_verified.json`), este es el resultado exacto medido:

| ID | Categoría | Escenario real | Script ingenuo | `finops-reconciler-bi` | Distorsión evitada |
| :--- | :--- | :--- | :--- | :--- | ---: |
| `S01` | `bank_ingest` | Descuadre en registro `33` de Cuaderno 43 AEB (`+100,00 EUR`) | **FALLA:** Ingirió movimiento ignorando saldo de cierre roto | **OK:** Rechazo explícito `FOP-BANK-001` antes del warehouse | `100.00 EUR` |
| `S02` | `schema_contract` | Deriva silenciosa de cabecera CSV (`booking_timestamp` -> `Value_Date`) | **FALLA:** Creó fechas nulas `NaT` en silencio y continuó | **OK:** Bloqueo inmediato `FOP-SCHEMA-001` detallando columna faltante | `750.00 EUR` |
| `S03` | `quarantine` | Nota de texto en columna importe (`1.250,00 (pte)`) | **FALLA:** Convirtió importe a `0.00` con `errors='coerce'` | **OK:** Preservada íntegra en `quarantine_records` (`INVALID_AMOUNT`) | `1250.00 EUR` |
| `S04` | `reconciliation` | Convención de signos invertida (`+500,00` abono vs `-500,00` cargo) | **FALLA:** Emparejó falsamente por `abs(amount)` | **OK:** Bloqueado por `sign_aware` como `AMOUNT_MISMATCH` | `1000.00 EUR` |
| `S05` | `timezone_cutoff` | Frontera fin de mes `UTC -> Europe/Madrid` (`31/03 22:30Z` = `01/04 CEST`) | **FALLA:** Asignó el gasto a `2026-03` (mes equivocado) | **OK:** Convertido a `Europe/Madrid` -> periodo correcto `2026-04` | `1200.00 EUR` |
| `S06` | `classifications` | Traspaso interno entre cuentas propias (`10.000,00 EUR` Santander -> CaixaBank) | **FALLA:** Infló ingresos en `10000.00` y gastos en `10000.00 EUR` | **OK:** Emparejado `INTERNAL_TRANSFER` (`D23`): `0.00 EUR` en operativo | `20000.00 EUR` |
| `S07` | `classifications` | Gasto en efectivo / caja chica (`85,50 EUR`, `D3`) | **FALLA:** Disparó falsa alerta de rotura bancaria | **OK:** Clasificado `RECON_OPT_OUT_CASH` sin falsa rotura | `85.50 EUR` |
| `S08` | `reconciliation` | Remesa SEPA `1-a-N` (`1` cargo de `3.630,00 EUR` liquida `3` facturas) | **FALLA:** Dejó las 3 facturas como roturas (`matched=0`) | **OK:** Conciliación `MATCHED_BATCH_1_TO_N` exacta (3 <-> 1) | `3630.00 EUR` |
| `S09` | `reconciliation` | Descriptor bancario vs razón social (`AMZN MKTP ES*` <-> `Amazon EU S.à r.l.`) | **FALLA:** Falló cruce por igualdad literal de texto | **OK:** Resuelto por tabla de alias (`MATCHED_ALIAS`, `AMAZON EU`) | `484.00 EUR` |
| `S10` | `idempotency` | Re-subida de extracto bancario con solape de 6 días (`+830,00 EUR`) | **FALLA:** Concatenó `5` movimientos duplicando `2` cargos | **OK:** Deduplicación determinística por `dedup_key` (`3` únicos, `2` omitidos) | `830.00 EUR` |
| `S11` | `decimal_precision` | Frontera exacta `0,1%` `Invoice vs PO` (`1.000,00` vs `1.001,00`; bug `float`) | **FALLA:** Falso rechazo por `float` (`1000.0*1.001 < 1001.0`) | **OK:** Aprobada exactamente en `Decimal` (`1001.00 <= 1001.000`) | `1001.00 EUR` |
| `S12` | `bi_semantic_layer` | **Trampa SQL Fan-Out** en `Presupuesto Mensual vs Gasto Diario` (`12` facturas) | **FALLA:** Multiplicó presupuesto `12x` (`144000.0` vs `12000.00 EUR`) | **OK:** Pre-agregación mensual en `v_budget_vs_actual_monthly`: `12000.00 EUR` | `132000.00 EUR` |
| `S13` | `public_spend_audit` | Importe centinela `SA6` (`99.999.999 USD`) + pagos estatutarios | **FALLA:** Contaminó gasto total y marcó estatutarios como duplicados | **OK:** Excluyó centinela (`SA6=1`) y excluyó fondo estatutario de `SA1` | `99999999.00 USD` |
| `S14` | `period_close` | Mutación retroactiva sobre mes contable ya cerrado (`2026-03`) | **FALLA:** Sobrescribió el periodo cerrado en silencio | **OK:** Bloqueado con `FOP-CLOSE-409` (`POST_CLOSE_MUTATION`) | `4500.00 EUR` |
| `S15` | `governance_sod` | Violación SoD (`analista == aprobador`) y escritura con versión obsoleta | **FALLA:** Permitió auto-aprobación y escritura concurrente obsoleta | **OK:** Auto-aprobación bloqueada (`FOP-SOD-403`) y versión (`FOP-CASE-409`) | `2500.00 EUR` |

- **Resultado medido:** Script ingenuo aprobó **`0/15`** · `finops-reconciler-bi` aprobó **`15/15`** · Distorsión financiera evitada: **`169.330,50 EUR`** + **`99.999.999,00 USD`**.

---

## Métricas Reales Medidas (`audit-public`, `run` + Paridad DuckDB y `--selftest`)

### 1. Auditoría Vectorizada sobre Pagos Públicos Reales de Chicago (`outputs/chicago_spend_audit.json`)
Ejecutada con `python -m finops_reconciler_bi.cli audit-public --out outputs/chicago_spend_audit.json`:
- **Volumen real procesado:** **`7.916`** pagos válidos (`7.876` de `chicago_payments_sample.csv` + `40` válidos de Socrata en vivo) + **`10` filas reales en cuarentena** (fechas truncadas `"2009"`, `"2018"`, `"2002"`, `"2010"`, `"2023"`, `"2017"` del endpoint oficial `s4vu-giwb`).
- **Tiempo de ejecución vectorizada:** **`~215–240 ms`** (`0` llamadas a `.iterrows()` en todo `src/`).
- **Suciedad real medida:** **`4.121`** filas sin departamento (**`52,06%`**), **`59`** importes negativos, **`567`** pagos a entidades estatutarias excluidos de `SA1–SA4`, y **`1`** importe centinela `SA6` de **`99.999.999,00 USD`** (`COOK COUNTY TREASURER`, voucher `PV27252704013`) excluido del gasto válido.
- **Separación financiera estricta (deduplicada por `payment_id`, paridad exacta Python == SQL == DAX):**
  - **Gasto público válido (excl. `SA6`):** **`2.193.855.254,16 USD`**.
  - **Potential Duplicate Recovery (`SA1 + SA2`):** **`13.503.796,99 USD`** (`SA1=174`, `SA2=93`).
  - **Total Value Under Review (`SA1–SA5`):** **`46.470.335,25 USD`** (`SA3=32`, `SA4=35`, `SA5=59`, `SA6=1`; total **`394`** hallazgos).

### 2. Paridad SQLite vs Parquet/DuckDB + Puente de Saldos (`run` + `close-month`)
- **Puente de caja (`opening + inflows - outflows == closing`):** diferencia exacta **`0.00 EUR`** en todas las cuentas (`Santander Norma 43`, `CaixaBank CAMT.053`, `BBVA CSV`, `Caja Chica`).
- **Paridad SQLite vs DuckDB sobre Parquet exportado (`outputs/star_parquet/`):** **`parity_ok = True`** al céntimo (`Budget = 25.000,00 EUR`, `Actual = 16.108,50 EUR`, `Operating Inflows = 24.500,00 EUR`, `Operating Outflows = 14.588,00 EUR`).
- **Cierre mensual `2026-03`:** sellado con huella `SHA-256` verificada (`integrity_valid = True`, `net_cash = 11.112,00 EUR`).

### 3. Pruebas de Mutación + AST (`--selftest`, `outputs/selftest_report.json`)
- Con las **12 guardas activas:** **`0` fugas** (`baseline_leaks_total = 0`).
- Al apagar cada guarda una a una: **`12/12` mutantes eliminados** (`mutants_killed = 12/12`).
- **Verificación AST sobre todo `src/`:** **`0` llamadas a `.iterrows()`** en **`34`** archivos escaneados.

---

## Arranque en 1 Comando (Windows PowerShell, 0 API keys)

```powershell
# Desde demos_demanda/finops-reconciler-bi/
$env:PYTHONPATH = "src"

# 1. Descargar pagos reales de Chicago (7.876 + 50 en vivo Socrata) y generar suite bancaria Espana
python scripts/fetch_real_datasets.py
python scripts/build_spanish_bank_suite.py

# 2. Linter estricto, tests (100% offline con tests/fixtures/), mutacion y comparativa 15 escenarios
python -m ruff check src tests scripts
python -m pytest -q
python -m finops_reconciler_bi.cli selftest --out outputs/selftest_report.json
python -m finops_reconciler_bi.cli compare-naive --out outputs/naive_vs_verified.json

# 3. Auditoria publica Chicago (< 1 s), pipeline Star Schema + Parquet + Excel (7 hojas) + Memo + Cierre mensual
python -m finops_reconciler_bi.cli audit-public --out outputs/chicago_spend_audit.json
python -m finops_reconciler_bi.cli run --xlsx outputs/finops_reconciler_bi.xlsx --memo outputs/diagnostico_ejecutivo.md --reset-db
python -m finops_reconciler_bi.cli close-month --period 2026-03 --xlsx outputs/finops_reconciler_bi.xlsx

# 4. (Opcional) Levantar API FastAPI o servidor MCP estrictamente de solo lectura
python -m finops_reconciler_bi.cli serve --host 127.0.0.1 --port 8000
python -m finops_reconciler_bi.mcp_server
```

---

## Conexión a Power BI Desktop en 2 Minutos

1. Ejecuta `python -m finops_reconciler_bi.cli run --reset-db` para generar las 11 tablas Parquet en `outputs/star_parquet/`.
2. Abre **Power BI Desktop** -> **Obtener datos -> Consulta en blanco -> Editor avanzado**.
3. Pega el contenido de [`powerbi/connect_star_schema.pq`](powerbi/connect_star_schema.pq), actualiza `ParquetFolderPath` apuntando a tu carpeta `outputs\star_parquet` y carga dimensiones (`dim_*`) y hechos (`fact_*`).
4. Crea una tabla vacía `_Measures` y pega las medidas gobernadas de [`powerbi/semantic_measures.dax`](powerbi/semantic_measures.dax), verificando las relaciones del modelo estrella según [`powerbi/SEMANTIC_DICTIONARY.md`](powerbi/SEMANTIC_DICTIONARY.md).

---

## Salidas y Artefactos Incluidos

- **Excel ejecutivo/contable de 7 hojas (`outputs/finops_reconciler_bi.xlsx`):** `Resumen_KPIs`, `Puente_Conciliacion`, `Casos_Excepcion_SoD`, `Presupuesto_vs_Real`, `Spend_Audit_Chicago_Real`, `Cuarentena_Datos`, `Cierre_Mensual`.
- **Memo diagnóstico ejecutivo (`outputs/diagnostico_ejecutivo.md`):** resumen de 1 página con trazabilidad directa a IDs de asientos, movimientos bancarios y hallazgos.
- **Esquema Estrella SQL + Parquet/DuckDB:** [`sql/star_schema.sql`](sql/star_schema.sql) y [`sql/semantic_views.sql`](sql/semantic_views.sql) (paridad verificada al céntimo con DuckDB).
- **Paquete Power BI:** [`powerbi/SEMANTIC_DICTIONARY.md`](powerbi/SEMANTIC_DICTIONARY.md), [`powerbi/semantic_measures.dax`](powerbi/semantic_measures.dax) y [`powerbi/connect_star_schema.pq`](powerbi/connect_star_schema.pq).
- **API FastAPI (`src/finops_reconciler_bi/api/app.py`):** `/health`, `/v1/kpis`, `/v1/budget-vs-actual`, `/v1/cases`, `/v1/cases/{id}/transition` (SoD + bloqueo optimista), `/v1/close` y `/v1/ledger/entries` (`FOP-CLOSE-409` en meses cerrados).
- **Servidor MCP opcional de solo lectura (`src/finops_reconciler_bi/mcp_server.py`):** 3 herramientas estrictamente de lectura (conexión SQLite `mode=ro` + `PRAGMA query_only=ON`: `query_governed_kpis`, `list_unreconciled_breaks`, `get_public_spend_findings`) compatibles con `mcp 1.x` y `mcp 2.x`.
- **Documentación profesional:** [DECISIONS.md](DECISIONS.md) (10 decisiones reales) y [RUNBOOK.md](RUNBOOK.md) (operación, cierre mensual, traspaso Power BI, catálogo de errores y protocolo de adaptación en 48 h a los extractos reales de un cliente).

---

## Limitaciones / Qué NO hace

1. **No incluye archivo binario `.pbix` pre-renderizado ni frontend web decorativo:** entrega el modelo estrella real en SQLite/Parquet, las vistas SQL verificadas con DuckDB, las medidas `.dax`, el script Power Query `.pq` y el Excel de 7 hojas para evitar artefactos binarios opacos y priorizar verificabilidad contable.
2. **No realiza pagos ni modificaciones directas en bancos ni en ERPs externos:** ingiere extractos de solo lectura (Norma 43, `CAMT.053`, CSV/Excel) y emite puentes de conciliación y casos de excepción auditados para aprobación humana con Segregación de Funciones (`proposer != approver`).
3. **No aplica conversión automática de tipos de cambio multidivisa (FX):** si un asiento ERP está en `EUR` y el apunte bancario en `USD` u otra divisa, lo detiene explícitamente como `CURRENCY_MISMATCH` para evitar ganancias/pérdidas cambiarias silenciosas sin tasa oficial BCE.
4. **La agrupación de remesas `1-a-N` y plazos `N-a-1` está acotada determinísticamente (`2..8` facturas / `2..4` plazos):** para remesas masivas de cientos de facturas sin `batch_ref` explícito, se requiere incluir la referencia de remesa SEPA en la exportación del ERP.
5. **Los pagos municipales de Chicago son un corpus real en `USD` para auditoría de gasto (`SA1–SA6`), no contabilidad fiscal española:** la adaptación a los bancos y plan contable reales de una PYME en España sigue el protocolo de 48 h documentado en [RUNBOOK.md](RUNBOOK.md).
