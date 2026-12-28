# Manual de Operación, Cierre Mensual y Traspaso (`RUNBOOK.md`)

Guía operativa para desplegar, auditar, operar el cierre mensual, entregar el paquete Power BI y adaptar `finops-reconciler-bi` a los extractos bancarios y ERP de un cliente real en 48 horas.

---

## 1. Despliegue Seguro y Configuración Fail-Closed

Copie `.env.example` a `.env` antes de levantar la API en producción (`FOP_ENV=prod`):

| Variable | Obligatoria en `prod` | Valor por defecto | Descripción |
| :--- | :---: | :--- | :--- |
| `FOP_ENV` | Sí (`prod`) | `dev` | Activa modo **fail-closed** (`HTTP 503 FOP-CFG-503` si falta `FOP_API_KEY`). |
| `FOP_API_KEY` | Sí | *(vacío)* | Clave de autenticación en cabecera `X-API-Key` para todos los endpoints `/v1/*`. |
| `FOP_DB_PATH` | No | `outputs/finops_star.sqlite` | Ruta del almacén SQLite en modo WAL (usar volumen cifrado con backup diario). |
| `FOP_PARQUET_DIR` | No | `outputs/star_parquet` | Carpeta de tablas Parquet del Star Schema consumidas por DuckDB y Power BI Desktop. |
| `FOP_LOCAL_TIMEZONE` | No | `Europe/Madrid` | Zona horaria contable para corte mensual (requiere paquete `tzdata` en Windows). |
| `FOP_PO_TOLERANCE_PCT` | No | `0.001` | Tolerancia exacta `Decimal` de factura frente a pedido (`0.001` = `0,1%`). |
| `FOP_RECON_TOLERANCE_PCT` | No | `0.005` | Tolerancia porcentual exacta en conciliación bancaria (`0,5%`). |
| `FOP_RECON_TOLERANCE_MIN` | No | `0.01` | Tolerancia mínima en divisa (`0,01`). |
| `FOP_DOCS_BASE_URL` | No | `RUNBOOK.md` | Base usada en `docs_url` de los envelopes de error (`<base>#<ancla>`). |

### Generación rápida de clave API (PowerShell)
```powershell
python -c "import secrets; print('FOP_API_KEY=' + secrets.token_urlsafe(32))"
```

---

## 2. Procedimiento de Cierre Mensual y Protección `POST_CLOSE_MUTATION`

1. **Verificar puente de saldos y excepciones antes del cierre:**
   ```powershell
   $env:PYTHONPATH = "src"
   python -m finops_reconciler_bi.cli run --xlsx outputs/finops_reconciler_bi.xlsx --memo outputs/diagnostico_ejecutivo.md
   ```
   Confirmar en `Resumen_KPIs` que `balance_diff == 0.00` en todas las cuentas, que `Cuarentena_Datos` fue revisada y que las excepciones críticas (`WRONG_PAYEE`, `DUPLICATE`, `AMOUNT_MISMATCH`) están resueltas.
2. **Sellar el periodo con huella `SHA-256`:**
   ```powershell
   python -m finops_reconciler_bi.cli close-month --period 2026-03 --closed-by controller_nombre --xlsx outputs/finops_reconciler_bi.xlsx
   ```
   O vía API: `POST /v1/close` con `{"period_ym": "2026-03", "closed_by": "controller_nombre"}`.
3. **Qué hacer si salta `FOP-CLOSE-409` (`POST_CLOSE_MUTATION`):**
   - **Nunca** desactivar `enforce_close_lock` ni editar manualmente filas en SQLite de un mes cerrado (rompería la verificación `verify_period_close_integrity()`).
   - Registrar el ajuste contable como nuevo asiento fechado en el **periodo abierto actual** referenciando el asiento original en `invoice_ref`.

---

## 3. Operación del Workflow de Excepciones con Segregación de Funciones (`SoD`)

1. **Listar casos pendientes:** `GET /v1/cases?status=open` (o revisar pestaña `Casos_Excepcion_SoD` del Excel).
2. **Analista toma el caso y propone resolución (`version` 1 -> 2 -> 3):**
   ```powershell
   curl.exe -X POST http://127.0.0.1:8000/v1/cases/case-br-00007/transition `
     -H "Content-Type: application/json" -H "X-API-Key: $env:FOP_API_KEY" `
     -d '{"to_status":"pending_approval","actor":"analista_tesoreria","expected_version":1,"note":"Confirmado abono de devolucion con banco"}'
   ```
3. **Segundo aprobador independiente (Controller/CFO) aprueba o descarta:**
   ```powershell
   curl.exe -X POST http://127.0.0.1:8000/v1/cases/case-br-00007/transition `
     -H "Content-Type: application/json" -H "X-API-Key: $env:FOP_API_KEY" `
     -d '{"to_status":"resolved","actor":"controller_cfo","expected_version":2,"note":"Evidencia bancaria verificada"}'
   ```
   - Si `analista_tesoreria` intenta aprobar su propia propuesta -> el sistema bloquea con `HTTP 403 FOP-SOD-403`.
   - Si otra pantalla envía una `expected_version` desactualizada -> el sistema bloquea con `HTTP 409 FOP-CASE-409`.

---

## 4. Checklist de Traspaso de Power BI Desktop / Service al Cliente

Antes de dar por entregado el entorno BI del cliente, verificar estos 6 puntos obligatorios:

1. **Propiedad del Workspace y licencias:** publicar el modelo en un Workspace propiedad de la empresa cliente (nunca en *Mi área de trabajo* del consultor) y asignar al menos 2 administradores internos.
2. **Cuenta de servicio para refresco programado:** configurar el *On-Premises Data Gateway* (o carpeta compartida/SharePoint/OneLake donde caen los `.parquet`) bajo una cuenta de servicio corporativa sin caducidad ligada a un empleado individual.
3. **Verificación de relaciones del Star Schema:** comprobar cardinalidad `1:N` dirección única desde `dim_date[date_key]` (hacia `fact_ledger_entries[booking_date]`, `fact_bank_movements[booking_date]` y `fact_budget_monthly[month_start_date]`), `dim_vendor`, `dim_account` y `dim_department` hacia las tablas de hechos (nunca relación directa `fact_budget_monthly <-> fact_ledger_entries`).
4. **Paridad numérica al céntimo:** validar que las tarjetas `[Monthly Budget EUR]`, `[Operating Ledger Spend EUR]` y `[Net Operating Cash EUR]` de Power BI coinciden al céntimo con `outputs/finops_reconciler_bi.xlsx` (`Resumen_KPIs` y `Presupuesto_vs_Real`).
5. **Privacidad y retención:** si los extractos bancarios incluyen nombres de autónomos o empleados (nóminas), almacenar SQLite y Parquet en disco cifrado y restringir acceso por roles RLS/Workspace según RGPD.
6. **Plan de continuidad:** documentar al cliente cómo ejecutar `finops-bi selftest` y `pytest` tras cualquier cambio de columnas de su banco o ERP.

---

<a id="codigos-de-error"></a>
## 5. Catálogo de Códigos de Error Estables

Todas las respuestas de error API y excepciones de dominio siguen el contrato estable (con base `FOP_DOCS_BASE_URL`, por defecto `RUNBOOK.md`):

```json
{
  "error": {
    "code": "FOP-BANK-001",
    "message": "Descripcion tecnica exacta del fallo.",
    "type": "bank_statement_integrity_error",
    "request_id": "req_a1b2c3d4e5f6",
    "hint": "Instruccion accionable de 1 linea para el operador.",
    "docs_url": "RUNBOOK.md#fop-bank-001"
  }
}
```

| Código | HTTP | Causa | Acción inmediata (`hint`) |
| :--- | :---: | :--- | :--- |
| <a id="fop-bank-001"></a>`FOP-BANK-001` | `422` | Descuadre de saldo, conteo o checksum en Norma 43 (registro `33`/`88`) o `CAMT.053` (`OPBD/CLBD`). | Solicitar re-descarga íntegra del extracto desde banca online y verificar el saldo de cierre. |
| <a id="fop-bank-002"></a>`FOP-BANK-002` | `422` | Fichero XML `CAMT.053` contiene declaración `<!DOCTYPE` o `<!ENTITY` bloqueada por política anti-XXE. | Rechazar el fichero y obtener el XML ISO 20022 original directamente del banco. |
| <a id="fop-schema-001"></a>`FOP-SCHEMA-001` | `422` | Deriva silenciosa de cabeceras en CSV/Excel bancario o ERP (faltan columnas del contrato). | Actualizar `column_overrides` explícitos del cliente o restaurar el formato de exportación. |
| <a id="fop-close-409"></a>`FOP-CLOSE-409` | `409` | Intento de insertar o modificar movimientos en un mes contable ya cerrado (`POST_CLOSE_MUTATION`). | Registrar asiento de ajuste en el periodo abierto actual en lugar de mutar el histórico sellado. |
| <a id="fop-sod-403"></a>`FOP-SOD-403` | `403` | Violación de Segregación de Funciones: el aprobador coincide con el proponente (`proposer == approver`). | Asignar un segundo aprobador independiente (controller/CFO). |
| <a id="fop-case-409"></a>`FOP-CASE-409` | `409` | Conflicto de bloqueo optimista (`expected_version` obsoleta) o transición de estado no permitida. | Recargar el caso con `GET /v1/cases` para obtener la versión y estado vigentes. |
| <a id="fop-auth-001"></a>`FOP-AUTH-001` | `401` | Cabecera `X-API-Key` ausente o inválida. | Comprobar la clave activa configurada en `FOP_API_KEY`. |
| <a id="fop-cfg-503"></a>`FOP-CFG-503` | `503` | Servicio arrancado con `FOP_ENV=prod` sin `FOP_API_KEY` configurada (fail-closed). | Definir `FOP_API_KEY` en el entorno de producción y reiniciar. |
| <a id="fop-payload-001"></a>`FOP-PAYLOAD-001` | `400`/`422` | Payload JSON mal formado, importe no numérico o campo fuera de contrato. | Corregir el esquema JSON enviando importes exactos como cadena de texto. |
| <a id="fop-notfound-404"></a>`FOP-NOTFOUND-404` | `404` | Caso de excepción o periodo contable inexistente. | Consultar identificadores válidos mediante `GET /v1/cases` o `GET /v1/kpis`. |

---

## 6. Protocolo de Adaptación en 48 Horas a los Extractos y ERP de un Cliente Nuevo

Metodología operativa estándar para conectar una PYME o departamento financiero real sin romper regresiones ni prometer porcentajes sin evidencia:

### Fase 1 — Inventario de Fuentes y Contrato (Horas 0–6)
- Solicitar al cliente **1 mes completo cerrado (o 2 semanas representativas)** anonimizado o bajo NDA/DPA:
  - Extractos bancarios en **Norma 43 (`.n43`)** o **SEPA `CAMT.053` (`.xml`)** preferiblemente; si solo tiene CSV/Excel, pedir muestra exacta de cabeceras y saldo inicial/final.
  - Exportación del libro ERP (Holded, Odoo, A3, Sage, Business Central) con facturas, pagos y centros de coste.
  - Tabla de presupuesto mensual por departamento/centro de coste (si existe) y listado de cuentas propias (para detectar traspasos `D23`) y cajas chicas (`CASH`).

### Fase 2 — Validación de Integridad y Mapeo Explícito (Horas 6–14)
- Confirmar que los ficheros `.n43` / `.xml` pasan `parse_norma43_file` / `parse_camt053_file` con diferencia `0.00 EUR`.
- Si hay bancos en CSV/Excel, crear un diccionario `column_overrides` explícito por entidad (nunca modificar el contrato base con fallbacks silenciosos).
- Verificar la convención de signos y zona horaria de exportación del banco (`UTC` vs hora local).

### Fase 3 — Carga de Aliases Comerciales y Baseline Sin Maquillaje (Horas 14–26)
- Añadir los 10–20 descriptores bancarios recurrentes del cliente al mapa de alias (`vendor_norm.py` / JSON del cliente), p. ej. nombres comerciales de TPV, pasarelas Stripe/Redsys y proveedores cloud.
- Ejecutar `finops-bi run` sobre los datos reales y medir sin maquillaje:
  - Tasa inicial de conciliación limpia (`1:1`, `1:N`, `N:1`, alias, traspasos, efectivo).
  - Número de filas en `Cuarentena_Datos` y motivos exactos.
  - Listado real de roturas (`WRONG_PAYEE`, `PARTIAL_PAYMENT`, `MISSING_BANK_TXN`, `C3_INVOICE_EXCEEDS_PO`).

### Fase 4 — Ajuste Acotado y Congelación de Regresión (Horas 26–40)
- Ajustar tolerancias documentadas en `.env` (`FOP_PO_TOLERANCE_PCT`, `FOP_RECON_WINDOW_DAYS`) según política financiera del cliente.
- Ejecutar la batería completa de regresión: `ruff check`, `pytest`, `finops-bi selftest` (`12/12` mutantes) y verificación de paridad `SQLite == DuckDB/Parquet`.

### Fase 5 — Entrega Ejecutiva y Conexión Power BI (Horas 40–48)
- Entregar al cliente:
  1. `outputs/finops_reconciler_bi.xlsx` (7 hojas limpias con sus movimientos reales auditados).
  2. `outputs/diagnostico_ejecutivo.md` (memo de 1 página con dinero recuperable, roturas priorizadas y plan de corrección en origen).
  3. Carpeta `outputs/star_parquet/` + paquete `powerbi/` ya verificado en Power BI Desktop junto al equipo financiero.
