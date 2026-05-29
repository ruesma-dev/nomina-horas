# nominas

Servicio (local por ahora) que genera los Excels de Cegid con las horas extra
de un periodo de nómina, leyendo los partes de trabajo directamente desde
Sigrid a través de la Function App **`sigrid-api`**.

> Este proyecto sustituye al pipeline anterior que dependía de un backup
> PostgreSQL de Sigrid. Ahora se va **directo a Sigrid** vía HTTP.
> El siguiente paso (no incluido aquí) será envolver este código como una
> app en Azure a la que se le suben las plantillas y devuelve el ZIP de salida.

---

## 1. Arquitectura

Arquitectura hexagonal + pipeline lineal.

```
nominas/
├─ main.py                                     # entry point CLI
├─ config/
│  ├─ settings.py                              # Settings (.env + yaml)
│  └─ nominas_config.yaml                      # periodo, convenios, plantillas
├─ domain/
│  ├─ models/
│  │  └─ payroll_period.py                     # periodo 16->15
│  └─ ports/
│     └─ partes_horas_repository.py            # puerto: fetch_partes_horas()
├─ application/
│  ├─ pipeline.py                              # Pipeline / Step
│  ├─ services/
│  │  └─ convenio_calendar.py                  # festivos + ccc -> convenio
│  └─ use_cases/
│     ├─ extract_partes_horas_use_case.py
│     ├─ read_worker_convenio_from_templates_use_case.py
│     ├─ filter_and_aggregate_horas_extra_use_case.py
│     ├─ export_excel_use_case.py
│     ├─ fill_template_excel_use_case.py
│     └─ fill_templates_batch_use_case.py
├─ infrastructure/
│  └─ sigrid/
│     ├─ sigrid_api_client.py                  # HTTP client (POST /api/sql/read)
│     └─ sigrid_partes_horas_repository.py     # adapter del puerto (SQL JOIN)
└─ utils/
   ├─ sigrid_dates.py                          # YYYYMMDD <-> date
   └─ columns.py                               # resolución tolerante de cols
```

### Patrones

| Patrón                | Dónde                                                    |
|-----------------------|----------------------------------------------------------|
| **Pipeline**          | `application/pipeline.py` (ejecuta `Step` en orden)      |
| **Hexagonal / Ports** | `domain/ports/partes_horas_repository.py` + adapter      |
| **Repository**        | `SigridApiPartesHorasRepository` (1 SQL JOIN multitabla) |
| **Settings / .env**   | `config/settings.py` (factory `Settings.load()`)         |

---

## 2. Mapeo de tablas Sigrid

Antes (Postgres backup, ETL antiguo)  →  Ahora (Sigrid real vía API)

| Antes (`Dim*`)              | Ahora (Sigrid)  | Descripción                       |
|-----------------------------|-----------------|-----------------------------------|
| `DimPartesTrabajoDetalle`   | `hmores`        | Detalles de Partes de Trabajo     |
| `DimRecursos`               | `res`           | Recurso                           |
| `DimTipoHora`               | `auxhor`        | Recursos: Tipos de horas          |
| `DimEmpleados`              | `emp`           | Empleados                         |

El JOIN se hace **en SQL Server** (no en pandas):

```
hmores h
  LEFT JOIN auxhor ah ON h.horide = ah.ide
  LEFT JOIN res    r  ON h.reside = r.ide
  LEFT JOIN emp    e  ON r.conide = e.ide
WHERE h.fec >= ? AND h.fec < ?
```

`hmores.fec` es **Entero tipo fecha** (YYYYMMDD), por lo que el filtro
también va con enteros (se convierte el periodo en `utils/sigrid_dates.py`).

---

## 3. Lógica de nómina (sin cambios respecto al pipeline anterior)

- **Periodo nómina**: 16 del mes anterior → 15 del mes de pago.
  Para pago `(year=2026, month=5)` → `[2026-04-16, 2026-05-15]` (inclusive),
  que se traduce a SQL como `fec >= 20260416 AND fec < 20260516`.
- **Filtro horas extra**: filas con `res_tipo_hora LIKE '%HORA EXTRA%'`
  (case-insensitive). El adapter también devuelve `ext_tipo_hora` (`auxhor.ext`)
  por si en el futuro quieres endurecer el filtro a `ext = 1`.
- **DNI → CCC**: se lee de la columna B de cada plantilla Cegid
  (formato `CIF#CCC#CEGID#...`).
- **CCC → convenio**: tabla de mapeo en YAML.
- **Festivo vs Laborable**: fin de semana o festivo del convenio.
- **Sólo se generan** las plantillas en las que al menos 1 DNI tiene horas > 0.

---

## 4. Setup local

### Requisitos
- Python 3.12
- `sigrid-api` corriendo (en local: `func start` en su carpeta → `http://localhost:7071`)
- Carpeta `input/` con las plantillas Cegid del mes

### Pasos

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
# editar .env con la URL de sigrid-api, function key y BBDD
```

Crea la carpeta `input/` y mete dentro las plantillas Cegid `.xlsx` del mes.

### Lanzar

```powershell
# Usa el periodo definido en nominas_config.yaml
python main.py

# O override desde CLI
python main.py --year 2026 --month 5
```

Resultados en `output/`:
- `export_horas_extra_detalle.xlsx`  → detalle (auditoría)
- `export_horas_extra_resumen.xlsx`  → resumen agrupado por DNI + tipo hora
- `output/plantillas/*.xlsx`         → plantillas Cegid rellenadas

---

## 5. Pipeline (pasos)

`main.py` orquesta estos pasos:

1. `init` — construye `Settings`, `SigridApiClient` (con `SELECT 1` de
   verificación), `ConvenioCalendar` y casos de uso.
2. `extract` — query única a `sigrid-api` → DataFrame de partes con tipo
   de hora + recurso + empleado.
3. `read_convenios` — escanea los Excels de input para construir
   `DNI -> CCC -> convenio`.
4. `filter_aggregate` — filtra `HORA EXTRA`, clasifica festivo/laborable
   y agrega por DNI + cod_tipo_hora.
5. `export_detail_grouped` — vuelca dos Excels (detalle + resumen).
6. `fill_templates_batch` — rellena las plantillas Cegid (dry-run + save).
7. `close` — cierra la session HTTP.

Si un paso falla, el error se loguea con el nombre del paso y el pipeline aborta.

---

## 6. Variables de entorno

Ver `.env.example`. Las críticas:

| Variable                  | Ejemplo                                          |
|---------------------------|--------------------------------------------------|
| `SIGRID_API_BASE_URL`     | `http://localhost:7071`                          |
| `SIGRID_API_FUNCTION_KEY` | (function key de Azure; vacío si anonymous local)|
| `SIGRID_API_DATABASE`     | `ruesma` (prod) o `ruesma_rep` (replica)         |
| `SIGRID_API_SCHEMA`       | `dbo`                                            |
| `SIGRID_API_TIMEOUT_S`    | `60`                                             |

---

## 7. Despliegue futuro a Azure (no incluido aquí)

Cuando pasemos esto a una app en Azure que reciba los Excels y devuelva
el ZIP de salida:

- La capa de **dominio** + **aplicación** + **infraestructura/sigrid** se
  reutiliza tal cual (no tienen estado, no tocan disco salvo en `Settings`).
- Se añadirá una capa HTTP (FastAPI o Azure Function) que reemplazará
  `main.py` y los pasos que leen/escriben en disco por una API:
  - `POST /v1/nominas/process` con multipart de las plantillas y `year/month`
  - Devuelve un ZIP con las plantillas rellenadas (y opcionalmente los
    Excels de detalle/resumen).
- La carpeta `input/` desaparece (los Excels llegan en el request).
- La carpeta `output/` se sustituye por un buffer en memoria o blob storage.

Esto será un **microservicio aparte** (proyecto PyCharm distinto) que importa
este código como dependencia (o lo copia, según convenga al pipeline de despliegue).
