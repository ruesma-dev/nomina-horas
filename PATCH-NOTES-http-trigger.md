# PATCH - HTTP trigger para front (Azure Function App)

## Que hace este patch

Convierte el proyecto `nominas-extras` en una Azure Function App con un
endpoint HTTP que ejecuta el pipeline existente sin tocar disco persistente.
Se mantiene la CLI (`main.py`) intacta: ambos modos conviven.

## Ficheros nuevos

- `function_app.py`               : HTTP triggers POST /api/run y GET /api/health.
- `application/pipeline_runner.py`: orquesta el pipeline en tempdir, memoria.
- `host.json`                     : configuracion Azure Functions (timeout 5 min).
- `local.settings.json.example`   : plantilla para `func start` en local.
- `.funcignore`                   : ficheros excluidos del deploy.

## Ficheros modificados

- `requirements.txt`: añadido `azure-functions>=1.18,<2.0`.

## Setup local (Windows)

Una sola vez:

1. Instalar Azure Functions Core Tools v4:
   ```
   npm i -g azure-functions-core-tools@4
   ```

2. **Importante**: Azure Functions Core Tools v4 requiere Python 3.11. Si tu
   .venv esta en 3.12, crea un .venv-funcs paralelo con 3.11 SOLO para `func start`:
   ```powershell
   py -3.11 -m venv .venv-funcs
   .venv-funcs\Scripts\activate
   pip install -r requirements.txt
   ```
   (PyCharm puede seguir con 3.12 para edicion; el venv 3.11 solo es para `func start`.)

3. Copiar `local.settings.json.example` -> `local.settings.json` y poner
   `SIGRID_API_FUNCTION_KEY` real. Dejar `AUTH_DISABLED=true` para local.

Para arrancar cada dia:
```powershell
cd nominas-extras
.venv-funcs\Scripts\activate
func start --port 7072
```

Salida esperada:
```
Functions:
    health: [GET]  http://localhost:7072/api/health
    run:    [POST] http://localhost:7072/api/run
```

## Endpoint contract

```
POST /api/run                                   (proxy SWA -> Function)
Headers (en prod): X-MS-CLIENT-PRINCIPAL (base64)  injectado por SWA
Body multipart/form-data:
  - year:       "2026"
  - month:      "5"
  - templates:  <file>  (multi, .xlsx)
  - overrides:  <file>  (opcional, .xlsx)

Response 200 JSON:
  {
    "period": { year, month, start, end },
    "stats":  { partes_he_total, trabajadores_sigrid, matches_*, ... },
    "elapsed_s": 12.3,
    "tables": {
      "summary", "detail",
      "matches_dni", "matches_nombre",
      "unmatched_sigrid", "unmatched_template", "ambiguous",
      "overrides_resolved", "overrides_anomalies"
    },
    "files_b64": {
      "resumen.xlsx", "detalle.xlsx", "reconciliacion.xlsx",
      "plantillas/<nombre>.xlsx", ...
    },
    "log_lines": [ "HH:MM:SS [INFO] ...", ... ]
  }
```

## Aislamiento por invocacion

Cada llamada usa un tempdir (`tempfile.mkdtemp`) por invocacion: vuelca alli
los xlsx subidos, ejecuta el pipeline contra el, recoge los xlsx generados,
y borra todo al terminar. NO se escribe nada persistente.

## Variables de entorno

Las mismas del .env actual (SIGRID_API_*, OUTPUT_*, OVERRIDES_PATH,
CLIP_NEGATIVES_AT_ZERO, ...) MAS:

- `AUTH_DISABLED=true` en local; `false` en prod.

## Verificacion local

```powershell
curl http://localhost:7072/api/health
# -> {"status":"ok","service":"nominas-extras"}
```
