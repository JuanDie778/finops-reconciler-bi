# Registro de Decisiones Arquitectónicas (`DECISIONS.md`)

Cada decisión sigue el formato **Problema -> Evidencia -> Decisión -> Resultado** y está respaldada por pruebas ejecutables en este repositorio.

---

## D1 — Aritmética `Decimal` estricta y céntimos enteros en el Star Schema (cero `float`)
- **Problema:** Usar `float` IEEE-754 en conciliación bancaria, tolerancias de pedidos (`PO`) o agregaciones SQL/Pandas introduce descuadres de céntimos y falsos rechazos en fronteras exactas.
- **Evidencia:** En Python `1000.0 * 1.001 == 1000.9999999999999 < 1001.0`. En el escenario `S11` (pedido `1.000,00 EUR`, tolerancia `0,1%`, factura `1.001,00 EUR`), `naive_baseline.py` rechazó indebidamente una factura válida.
- **Decisión:** `domain/money.py` rechaza `float` y `bool` con `TypeError`, los modelos Pydantic validan cada importe mediante `StrictMoney`, y SQLite/Parquet almacenan todos los montos en céntimos enteros (`*_cents INTEGER`).
- **Resultado:** `S11` aprueba exactamente en `Decimal` (`1001.00 <= 1001.000`), el puente bancario cuadra a `0.00 EUR` y la paridad SQLite vs DuckDB/Parquet es exacta al céntimo.

## D2 — Parsers determinísticos de estándares bancarios reales (Norma 43 AEB + SEPA `CAMT.053`)
- **Problema:** Depender de regex sobre PDFs bancarios o CSVs sin verificación de saldo hace que un fichero truncado o corrupto contamine silenciosamente la tesorería y el BI.
- **Evidencia:** En `S01`, un extracto Norma 43 con el saldo de cierre del registro `33` alterado en `+100,00 EUR` fue ingerido sin alertas por el script ingenuo. En XML bancarios externos, un `<!DOCTYPE`/`<!ENTITY` abre vectores XXE.
- **Decisión:** Implementar `ingest/norma43.py` (80 columnas: registros `11`, `22`, `23`, verificación de conteos, sumas y `apertura + haber - debe == cierre` en registro `33`, y conteo total en `88`) e `ingest/camt053.py` (bloqueo anti-XXE `FOP-BANK-002` + verificación `OPBD/CLBD` `FOP-BANK-001`).
- **Resultado:** Cualquier truncamiento o alteración bancaria se rechaza antes de escribir en el warehouse (`mutants_killed` verificado en `norma43_camt_checksum`).

## D3 — Contratos estrictos de columnas y tabla `quarantine_records` (cero descartes silenciosos)
- **Problema:** `pd.to_numeric(..., errors='coerce').fillna(0)` y `TRY_CAST` convierten errores de datos reales en ceros o filas perdidas que nadie investiga.
- **Evidencia:**
  1. En los 50 registros reales descargados en vivo de la API Socrata de Chicago (`s4vu-giwb`), **10 filas** trajeron fechas truncadas de 4 dígitos (`"2009"`, `"2018"`, `"2002"`, `"2010"`, `"2023"`, `"2017"`).
  2. En `S02` y `S03`, renombrar `booking_timestamp -> Value_Date` generó `NaT` silenciosos y una nota `"1.250,00 (pte)"` se convirtió en `0.00 EUR`.
- **Decisión:** `ingest/tabular_contract.py` valida cabeceras contra contratos explícitos (`FOP-SCHEMA-001` ante deriva) y desvía toda fila mal formada a `quarantine_records` conservando el `raw_payload_json` intacto y el `reason_code`.
- **Resultado:** Las `10` fechas truncadas reales de Chicago y la nota corrupta de BBVA aparecen íntegras en `Cuarentena_Datos` sin alterar totales ni perder evidencia.

## D4 — Conversión explícita `UTC -> Europe/Madrid` antes del corte mensual y deduplicación por solape
- **Problema:** Los bancos exportan timestamps en `UTC` y los equipos financieros descargan extractos semanales con días solapados. Cortar el mes en `UTC` desplaza movimientos nocturnos de fin de mes y concatenar extractos duplica movimientos.
- **Evidencia:** En `S05`, `2026-03-31T22:30:00Z` corresponde a `2026-04-01 00:30 CEST` en Madrid, pero el script ingenuo lo imputó a marzo (`2026-03`). En `S10`, un solape de 6 días duplicó `2` cargos (`+830,00 EUR`).
- **Decisión:** Convertir con `ZoneInfo("Europe/Madrid")` (vía `tzdata` en Windows) antes de derivar `booking_date`/`period_ym`, y calcular `dedup_key` con secuencia intra-extracto `(account_id, booking_date, amount_cents, ref, occurrence_seq)`.
- **Resultado:** Dos pagos legítimos del mismo importe en el mismo día dentro de un extracto se preservan ambos, mientras una re-subida solapada omite exactamente los duplicados (`overlap_duplicates_skipped = 2`).

## D5 — Pre-clasificación de efectivo (`D3`) y traspasos entre cuentas propias (`D23/D39`)
- **Problema:** Tratar gastos en caja chica como pagos bancarios genera decenas de falsas roturas, mientras contar traspasos entre cuentas propias (ej. Santander -> CaixaBank) duplica falsamente ingresos y gastos operativos.
- **Evidencia:** En `S06`, un traspaso propio de `10.000,00 EUR` infló en `20.000,00 EUR` el volumen operativo del script ingenuo; en `S07`, un ticket en efectivo de `85,50 EUR` disparó una falsa rotura bancaria.
- **Decisión:** `reconcile/classifications.py` clasifica efectivo como `RECON_OPT_OUT_CASH` (suma a gasto operativo sin exigir apunte bancario) y empareja cargos/abonos de igual magnitud entre cuentas propias distintas en `+-2` días como `INTERNAL_TRANSFER` (excluidos de ingresos y gastos en `v_executive_kpis`).
- **Resultado:** `Operating Outflows` y `Operating Inflows` reflejan únicamente actividad económica real, preservando el puente de saldos bancarios a `0.00 EUR`.

## D6 — Conciliación 3 vías en cascada: `sign-aware`, alias matriz-filial, remesas `1-a-N` y plazos `N-a-1`
- **Problema:** Cruzar por `abs(amount)` e igualdad literal de proveedor empareja abonos con cargos, falla en descriptores de tarjeta (`AMZN MKTP ES*`) y rompe en remesas SEPA agrupadas o pagos fraccionados.
- **Evidencia:** En `S04`, `S08` y `S09`, el script ingenuo falló los tres escenarios (`+500 vs -500`, remesa de `3` facturas por `3.630,00 EUR` y `AMZN MKTP ES*84K92L`).
- **Decisión:** `reconcile/matcher.py` ejecuta cascada determinística estricta: referencia exacta `sign-aware` -> proveedor/alias con `vendor_norm.py` en ventana `+-5` días -> búsqueda acotada de subconjuntos `1-a-N` (`2..8`) y `N-a-1` (`2..4`) -> diagnóstico de excepciones con prioridad excluyente (`DUPLICATE -> CURRENCY_MISMATCH -> AMOUNT_MISMATCH -> PARTIAL_PAYMENT -> WRONG_PAYEE -> LATE_PAYMENT -> MISSING/UNMATCHED`).
- **Resultado:** `14/19` puentes limpios automáticos en la suite multi-banco y `5` excepciones reales clasificadas con causa exacta.

## D7 — Controles vectorizados (`C1–C8` y `SA1–SA6`), exclusión estatutaria y filtro centinela `SA6`
- **Problema:** Los bucles `.iterrows()` degradan el rendimiento en miles de filas, mientras mezclar fondos de pensiones/tesorerías públicas e importes centinela (`99.999.999 USD`) destruye la señal de una auditoría de gasto.
- **Evidencia real en los `7.876` pagos de Chicago:** Detectamos **`1` fila centinela real** de `99.999.999,00 USD` (`COOK COUNTY TREASURER`, voucher `PV27252704013`) y **`567` filas reales de entidades estatutarias** (`COOK COUNTY TREASURER`, `SECRETARY OF STATE`, `NATIONWIDE RETIREMENT SOLUTION`, `PLUMBERS WELFARE FUND`, `ELECTION ADMINISTRATION FUND`).
- **Decisión:** Vectorizar `controls/ledger_controls.py` y `controls/spend_audit.py` con Pandas/NumPy + céntimos enteros, excluir entidades estatutarias en `SA1–SA4` manteniéndolas en `SA5–SA6`, excluir `SA6` del gasto válido, separar `Potential Duplicate Recovery` (`SA1+SA2`) de `Total Value Under Review` (`SA1–SA5`) y verificar con AST `0` llamadas a `.iterrows()`.
- **Resultado:** `7.916` pagos reales auditados en **`~225 ms`** con separación auditable deduplicada por `payment_id` (`13,50M USD` recuperación potencial con paridad exacta Python == SQL == DAX vs `46,47M USD` bajo revisión) y `0` violaciones AST.

## D8 — Capa semántica gobernada anti-fan-out y regla `NO_DATA != 0.00 EUR` (`D47/D48`)
- **Problema:** Unir una tabla de presupuesto de grano mensual contra asientos diarios multiplica el presupuesto por el número de facturas del mes (*fan-out*), y devolver `0,00 EUR` para un mes sin datos hace creer a dirección que no hubo gasto.
- **Evidencia:** En `S12` (`12` facturas diarias en `OPS` con presupuesto mensual de `12.000,00 EUR`), el `LEFT JOIN` ingenuo reportó **`144.000,00 EUR`** de presupuesto (`+132.000,00 EUR` de distorsión).
- **Decisión:** `sql/semantic_views.sql` pre-agrega los asientos diarios por `(year_month, department_id, currency)` en un CTE antes del cruce `FULL OUTER` emulado con `fact_budget_monthly` (que además expone `month_start_date` para relación `1:N` limpia con `dim_date` en Power BI Desktop); `semantic_layer.py` devuelve `status="NO_DATA", value=None` ante periodos vacíos; y `verify_duckdb_parquet_parity()` valida paridad exacta entre SQLite y los ficheros Parquet que consume Power BI.
- **Resultado:** Presupuesto exacto (`25.000,00 EUR`), departamentos sin gasto (`MKT`) visibles sin perder filas, `NO_DATA` explícito y paridad SQLite == DuckDB/Parquet al céntimo.

## D9 — Cierre mensual con huella `SHA-256` (`D56`) y Segregación de Funciones (`SoD`) con bloqueo optimista
- **Problema:** Sin bloqueo de periodos cerrados ni Segregación de Funciones, un archivo re-procesado altera cifras ya presentadas a comité y un mismo usuario puede proponer y auto-aprobar la eliminación de una excepción de pago.
- **Evidencia:** En `S14` y `S15`, el flujo ingenuo permitió sobrescribir un mes cerrado (`-4.500,00 EUR`) y auto-aprobar un caso `WRONG_PAYEE` (`2.500,00 EUR`) sin control de versión.
- **Decisión:** `period_close.py` sella cada mes con huella `SHA-256` inmutable (`FOP-CLOSE-409` ante cualquier escritura retroactiva); `case_workflow.py` impone `proposer != approver` (`FOP-SOD-403`), `expected_version` (`FOP-CASE-409`) y log `case_events` append-only.
- **Resultado:** Trazabilidad de auditoría completa verificada tanto en pruebas unitarias/API como en `--selftest`.

## D10 — Pruebas de mutación (`12/12` guardas) y servidor MCP estrictamente de solo lectura
- **Problema:** Los tests felices pueden pasar aun cuando una guarda crítica quedó desactivada por regresión; y exponer herramientas MCP de escritura sobre el almacén financiero permitiría que un agente modifique cierres o apruebe casos SoD.
- **Evidencia:** Cada una de las 12 guardas de `bench/selftest.py` demuestra `0` fugas activa y `>= 1` fuga real al apagarse; `tests/test_selftest_mcp_and_gfm.py` verifica que el servidor MCP abre SQLite en modo estrictamente `mode=ro` + `PRAGMA query_only=ON`, funciona incluso contra un fichero SQLite con permisos del sistema operativo de solo lectura y no altera un solo byte.
- **Resultado:** `12/12` mutantes eliminados, `0` `.iterrows()` por AST, y asistencia conversacional sobre la capa semántica gobernada con superficie de escritura cero.
