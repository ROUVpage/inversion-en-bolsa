# Recolector automático de indicadores

El recolector no hace scraping arbitrario. Lee una fuente JSON creada por servicios autorizados y actualiza `auto_indicators.json` solo cuando todos los indicadores requeridos tienen valores válidos.

## 1. Crear la fuente autorizada

Copia la plantilla:

```powershell
Copy-Item authorized_indicators.example.json authorized_indicators.json
```

Edita `authorized_indicators.json` y rellena `indicators` con valores reales. Para cada dato, añade la fuente en `provenance`, por ejemplo:

```json
{
  "generated_at": "2026-12-23T14:30:00Z",
  "provenance": {
    "cpi_pce_actual_pp": "BLS release URL or provider timestamp",
    "wti_change_pct": "Alpaca/authorized market-data source",
    "qld_change_pct": "Authorized market-data source"
  },
  "indicators": {
    "cpi_pce_actual_pp": 0.1
  }
}
```

La fuente debe contener todas las claves de `auto_indicators.json`; no puede incluir `null`. Los números deben ser números JSON, no texto; los booleanos deben ser `true`/`false`.

## 2. Ejecutar una actualización

```powershell
python -u update_auto_indicators.py --source authorized_indicators.json --interval 0
```

Si falta una clave o hay `null`, no sobrescribe `auto_indicators.json` y muestra qué falta.

## 3. Ejecutar periódicamente

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\run_indicator_updater.ps1
```

El script intenta actualizar cada 30 segundos. Deja esta ventana abierta o ejecuta el recolector como tarea programada/servicio.

## 4. Iniciar/recargar la web

Si FastAPI lee `auto_indicators.json` directamente, reinicia Uvicorn después de la primera actualización o usa `--reload`. Comprueba:

- `/api/live-analysis` debe devolver `ok=true`.
- `/api/automatic/run-now` solo inicia Paper si Alpaca está autenticado y la fuente es válida.
- Live permanece bloqueado.

## Qué debe entregar tu conector

Cada clave debe tener: valor, unidad y provenance. Para datos macro oficiales conviene usar APIs oficiales/licencias o proveedores autorizados. Para cotizaciones usa Alpaca u otro proveedor con licencia, no scraping de HTML arbitrario ni páginas protegidas.

El archivo `authorized_indicators.json` está ignorado por Git. `auto_indicators.json` y `automatic_state.json` también están ignorados.
