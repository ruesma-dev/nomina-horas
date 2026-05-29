# PATCH-NOTES - iteracion 4: overrides puntuales de convenio

## Resumen

Anade un proceso opcional para indicar que ciertos trabajadores, durante
ciertos dias, deben clasificarse con un calendario de convenio DISTINTO al
de su CCC habitual. Util para desplazamientos temporales (un trabajador
de Sevilla que pasa una semana en una obra de Madrid, por ejemplo).

## Como funciona

1. Se anade un Excel opcional (`input/convenio_overrides.xlsx` por
   defecto, configurable via `OVERRIDES_PATH` en `.env`) con columnas:
   - **dni**           - DNI del trabajador
   - **nombre**        - Nombre completo (al menos uno de dni/nombre)
   - **fecha_inicio**  - Inclusiva. OBLIGATORIA.
   - **fecha_fin**     - Inclusiva. VACIA = sin fecha prevista de fin.
   - **convenio**      - Nombre de convenio (debe existir en el YAML).

2. El pipeline vincula cada override a un `emp_ide` Sigrid con el mismo
   algoritmo de la reconciliacion principal:
   - 1a pasada: DNI exacto contra `emp.dni` de Sigrid.
   - 2a pasada (fallback): tokens del nombre (UPPER + normalizacion
     tildes/Ñ) contenidos en `emp.res`.

3. Al clasificar cada parte de HE como festivo/laborable, el pipeline
   consulta:
   - Si el `emp_ide` de la parte tiene algun ResolvedOverride que aplique
     a la fecha de la parte -> se usa el convenio del OVERRIDE.
   - Si no, se usa el convenio del CCC de su plantilla (logica original).
   - Si tampoco -> convenio default del calendario.

4. El `detail_df` (Excel detalle) gana dos columnas nuevas para auditar:
   - `convenio_aplicado`: nombre del convenio elegido
   - `convenio_source`: 'override' | 'plantilla' | 'default'

5. El Excel de reconciliacion gana 2 hojas nuevas:
   - `overrides_resueltos`  - overrides correctamente vinculados
   - `overrides_anomalias`  - overrides sin resolver o con convenio inexistente

## Archivos modificados / nuevos / borrados

Nuevos:
  domain/models/convenio_override.py
  domain/models/resolved_override.py
  application/use_cases/read_convenio_overrides_use_case.py
  application/use_cases/resolve_convenio_overrides_use_case.py
  examples/convenio_overrides_EJEMPLO.xlsx

Reescritos:
  application/use_cases/classify_and_aggregate_partes_use_case.py
  application/use_cases/export_reconciliation_excel_use_case.py
  application/use_cases/read_template_rows_use_case.py    (excluye overrides)
  application/use_cases/fill_templates_batch_use_case.py  (excluye overrides)
  application/services/convenio_calendar.py               (+valid_convenios)
  config/settings.py                                       (+overrides_path)
  main.py                                                  (+2 steps)
  .env.example                                             (+OVERRIDES_PATH)

## Nueva variable .env

```
OVERRIDES_PATH=input/convenio_overrides.xlsx
```

Si el fichero NO existe, el pipeline sigue funcionando sin overrides.

## Validaciones automaticas

  - Si una fila del Excel de overrides no tiene fecha_inicio o convenio:
    se ignora con warning.
  - Si el convenio indicado no existe en el calendario YAML: la fila
    pasa a `overrides_anomalias` con `tipo_anomalia=convenio_invalido`.
  - Si no se puede vincular a ningun emp_ide Sigrid: pasa a
    `overrides_anomalias` con `tipo_anomalia=sin_resolver`.
  - Si el override hace match por nombre con 2+ trabajadores distintos:
    se ignora con warning (ambiguedad).

## Reglas de aplicacion

  - Una hora trabajada en finde sigue siendo festiva SIEMPRE
    (los overrides no pueden cambiar esto).
  - Si un trabajador tiene varios overrides que solapan, gana el primero
    en orden de aparicion en el Excel.
  - Los overrides NO modifican las horas (`can`), solo su clasificacion.

## Pasos del pipeline (ahora 12)

```
 1. init
 2. extract                          CSV: 01_partes_raw_sigrid
 3. aggregate_he_by_emp               CSV: 02_sigrid_workers_he
 4. read_template_rows                CSV: 03_template_rows
 5. reconcile                         CSV: 04_reconciliation_matches
 6. read_overrides       (NUEVO)      CSV: 05_convenio_overrides_raw
 7. resolve_overrides    (NUEVO)      CSV: 06_convenio_overrides_resolved
 8. classify                          CSV: 07_partes_classified, 08_grouped_emp_cod
 9. export_detail_grouped
10. export_reconciliacion
11. fill_templates
12. close
```

## Excel ejemplo

Se incluye `examples/convenio_overrides_EJEMPLO.xlsx` con:
  - 3 filas de ejemplo (DNI con rango cerrado, nombre con rango abierto,
    DNI sin nombre con rango cerrado)
  - Una segunda hoja `INSTRUCCIONES` con la descripcion completa de
    columnas y reglas

Para usarlo, copialo a `input/convenio_overrides.xlsx` (o a la ruta que
hayas definido en `OVERRIDES_PATH`).
