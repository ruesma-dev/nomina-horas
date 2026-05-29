# scripts/list_recursos_horas_extra.py
"""
Volcado completo: TODOS los recursos de Sigrid con su total de horas extra
en el periodo de nómina indicado. Los recursos sin horas extras aparecen
con 0 (a propósito; ése es el punto).

Para cada recurso devuelve:
  - res_ide:            PK del recurso (res.ide)
  - res_descripcion:    res.res (texto descriptivo del recurso)
  - conide:             FK a concepto (con.ide) -- también es emp.ide si es persona
  - emp_ide:            emp.ide si el recurso es una persona; NULL en otro caso
  - nombre_completo:    emp.res (en Sigrid el nombre va en un solo campo)
  - dni:                emp.dni si lo tiene informado; '' si no
  - tarseg:             nº de afiliación SS si está informado
  - is_persona:         1 si el recurso tiene `emp` asociado, 0 si no
  - has_dni:            1 si el DNI no está vacío, 0 si no
  - total_horas_extra:  SUM(can) sobre filas con `auxhor.res LIKE '%HORA EXTRA%'`
  - total_he_positivas: SUM(can WHERE can>0)
  - total_he_negativas: SUM(can WHERE can<0) (correcciones)
  - num_partes_extra:   COUNT(*) de filas HE del recurso

Casos típicos a detectar con este script:
  - Trabajador esperado que NO aparece en el resumen final
      → busca su DNI o nombre aquí. Si sale con total=0, no metió HE en
        este periodo (o sus partes están en hderes y no en hmores).
      → si no sale en absoluto, ese DNI no existe en Sigrid (revisa la
        forma exacta: mayúsculas, letra, espacios, X/Y/Z al inicio).
  - Recurso con HE > 0 pero sin DNI: bloquea la nómina, hay que avisar.
  - Recurso con HE pero sin emp asociado: error de datos en Sigrid.

Uso:
    python -m scripts.list_recursos_horas_extra --year 2026 --month 5
    python -m scripts.list_recursos_horas_extra --year 2026 --month 5 --only-personas
    python -m scripts.list_recursos_horas_extra --year 2026 --month 5 --with-extras-only
    python -m scripts.list_recursos_horas_extra --year 2026 --month 5 --dni 53351098E
    python -m scripts.list_recursos_horas_extra --year 2026 --month 5 --name-like "GAVIÑO"

Salida:
  - output/diagnostico/recursos_horas_extra.xlsx
  - output/diagnostico/recursos_horas_extra.csv
  - resumen + anomalías por consola
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Optional

import pandas as pd

from config.settings import Settings
from domain.models.payroll_period import PayrollPeriod
from infrastructure.sigrid.sigrid_api_client import SigridApiClient

log = logging.getLogger("list_recursos")


def _build_sql(schema: str) -> str:
    """
    Construye la query principal.

    Estructura:
      - FROM res r
      - LEFT JOIN emp e ON r.conide = e.ide      (resource → person, si lo es)
      - LEFT JOIN (subquery aggregada por reside) → totales de HE en periodo

    La subquery filtra hmores por:
      h.fec >= ? AND h.fec < ?  (periodo)
      UPPER(ah.res) LIKE ?      (patrón HORA EXTRA)
    """
    s = schema
    return (
        f"SELECT "
        f"  r.ide       AS res_ide, "
        f"  r.res       AS res_descripcion, "
        f"  r.conide    AS conide, "
        f"  e.ide       AS emp_ide, "
        f"  e.res       AS nombre_completo, "
        f"  e.dni       AS dni, "
        f"  e.tarseg    AS tarseg, "
        f"  COALESCE(he.total_horas_extra, 0)  AS total_horas_extra, "
        f"  COALESCE(he.total_he_positivas, 0) AS total_he_positivas, "
        f"  COALESCE(he.total_he_negativas, 0) AS total_he_negativas, "
        f"  COALESCE(he.num_partes, 0)         AS num_partes_extra, "
        f"  CASE WHEN e.ide IS NOT NULL THEN 1 ELSE 0 END AS is_persona, "
        f"  CASE WHEN e.dni IS NOT NULL AND LTRIM(RTRIM(e.dni)) <> '' "
        f"       THEN 1 ELSE 0 END AS has_dni "
        f"FROM {s}.res AS r "
        f"  LEFT JOIN {s}.emp AS e ON r.conide = e.ide "
        f"  LEFT JOIN ( "
        f"      SELECT "
        f"          h.reside, "
        f"          SUM(h.can) AS total_horas_extra, "
        f"          SUM(CASE WHEN h.can > 0 THEN h.can ELSE 0 END) AS total_he_positivas, "
        f"          SUM(CASE WHEN h.can < 0 THEN h.can ELSE 0 END) AS total_he_negativas, "
        f"          COUNT(*) AS num_partes "
        f"      FROM {s}.hmores AS h "
        f"          INNER JOIN {s}.auxhor AS ah ON h.horide = ah.ide "
        f"      WHERE h.fec >= ? AND h.fec < ? "
        f"          AND UPPER(ah.res) LIKE ? "
        f"      GROUP BY h.reside "
        f"  ) AS he ON r.ide = he.reside"
    )


def _parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Volcado de TODOS los recursos de Sigrid con sus horas extra del periodo.",
    )
    p.add_argument("--year", type=int, required=True, help="Año del mes de pago.")
    p.add_argument("--month", type=int, required=True, help="Mes de pago (1-12).")
    p.add_argument(
        "--only-personas",
        action="store_true",
        help="Filtrar solo recursos con `emp` asociado (es decir, personas).",
    )
    p.add_argument(
        "--with-extras-only",
        action="store_true",
        help="Filtrar solo recursos con HE != 0 en el periodo.",
    )
    p.add_argument(
        "--dni",
        type=str,
        default=None,
        help="Filtrar a un DNI concreto (match exacto en mayúsculas).",
    )
    p.add_argument(
        "--name-like",
        type=str,
        default=None,
        help="Filtrar por fragmento de nombre/descripción (case-insensitive).",
    )
    p.add_argument(
        "--out-dir",
        type=str,
        default="output/diagnostico",
        help="Carpeta donde se guardan el XLSX y CSV.",
    )
    return p.parse_args(argv)


def _print_section(title: str) -> None:
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


def main(argv: Optional[list[str]] = None) -> int:
    args = _parse_args(argv)
    settings = Settings.load()
    settings.configure_logging()

    period = PayrollPeriod.from_year_month(year=args.year, month=args.month)
    log.info(
        "Periodo: %s -> %s  (fec en [%s, %s))",
        period.start_date.isoformat(),
        period.end_date_inclusive.isoformat(),
        period.start_int,
        period.end_int_exclusive,
    )

    schema = settings.sigrid_api_schema or "dbo"
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    client = SigridApiClient(
        base_url=settings.sigrid_api_base_url,
        function_key=settings.sigrid_api_function_key,
        database=settings.sigrid_api_database,
        timeout_s=settings.sigrid_api_timeout_s,
        default_max_rows=settings.sigrid_api_default_max_rows,
    )

    try:
        client.health_check()

        base_sql = _build_sql(schema)
        params = [period.start_int, period.end_int_exclusive, "%HORA EXTRA%"]

        log.info("Lanzando query de recursos (paginada, ORDER BY r.ide)...")
        df = client.read_sql_paginated(
            base_sql,
            parameters=params,
            order_by="r.ide",
        )
    finally:
        client.close()

    if df.empty:
        print("La query no devolvió ningún recurso. Revisa BBDD, permisos y schema.")
        return 1

    n_total_raw = len(df)
    log.info("Recursos recibidos (sin filtro): %s", n_total_raw)

    # --- Normalizaciones de tipos para asegurar comparaciones limpias ---
    df["dni"] = df["dni"].astype("string").fillna("").str.strip().str.upper()
    df["nombre_completo"] = df["nombre_completo"].astype("string").fillna("").str.strip()
    df["res_descripcion"] = df["res_descripcion"].astype("string").fillna("").str.strip()
    df["tarseg"] = df["tarseg"].astype("string").fillna("").str.strip()
    for col in ("total_horas_extra", "total_he_positivas", "total_he_negativas"):
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)
    for col in ("num_partes_extra", "is_persona", "has_dni"):
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0).astype("Int64")

    # --- Filtros opcionales (post-fetch para no complicar el SQL) ---
    if args.only_personas:
        df = df[df["is_persona"] == 1].copy()
        log.info("Filtro only-personas aplicado: quedan %s filas.", len(df))
    if args.with_extras_only:
        df = df[df["total_horas_extra"] != 0].copy()
        log.info("Filtro with-extras-only aplicado: quedan %s filas.", len(df))
    if args.dni:
        target = args.dni.strip().upper()
        df = df[df["dni"] == target].copy()
        log.info("Filtro dni=%s aplicado: quedan %s filas.", target, len(df))
    if args.name_like:
        pat = args.name_like.strip().upper()
        mask_n = df["nombre_completo"].str.upper().str.contains(pat, na=False, regex=False)
        mask_r = df["res_descripcion"].str.upper().str.contains(pat, na=False, regex=False)
        df = df[mask_n | mask_r].copy()
        log.info("Filtro name-like='%s' aplicado: quedan %s filas.", pat, len(df))

    # --- Ordenar: primero los que más HE tienen, luego alfabético ---
    df = df.sort_values(
        ["total_horas_extra", "nombre_completo", "res_descripcion"],
        ascending=[False, True, True],
        ignore_index=True,
    )

    # --- Persistir ---
    csv_path = out_dir / "recursos_horas_extra.csv"
    xlsx_path = out_dir / "recursos_horas_extra.xlsx"

    df.to_csv(csv_path, index=False, encoding="utf-8-sig")
    with pd.ExcelWriter(xlsx_path, engine="openpyxl") as w:
        df.to_excel(w, sheet_name="recursos", index=False)
    log.info("Guardado XLSX: %s (%s filas)", xlsx_path, len(df))
    log.info("Guardado CSV:  %s (%s filas)", csv_path, len(df))

    # --- Resumen por consola ---
    n_recursos = len(df)
    n_personas = int((df["is_persona"] == 1).sum())
    n_con_dni = int((df["has_dni"] == 1).sum())
    n_con_he = int((df["total_horas_extra"] != 0).sum())
    n_con_he_pos = int((df["total_he_positivas"] > 0).sum())
    n_con_he_neg = int((df["total_he_negativas"] < 0).sum())

    _print_section("RESUMEN")
    print(f"Recursos en salida:              {n_recursos}   (sin filtros: {n_total_raw})")
    print(f"  - es persona (tiene emp):      {n_personas}")
    print(f"  - tiene DNI informado:         {n_con_dni}")
    print(f"  - tiene HE != 0 en el periodo: {n_con_he}")
    print(f"      ...con positivas (>0):     {n_con_he_pos}")
    print(f"      ...con negativas (<0):     {n_con_he_neg}")

    # --- Anomalías ---
    _print_section("ANOMALÍAS A REVISAR")

    # 1) HE != 0 pero sin DNI
    anom_no_dni = df[(df["total_horas_extra"] != 0) & (df["has_dni"] == 0)]
    print(f"\n1) Recursos con HE != 0 pero SIN DNI informado: {len(anom_no_dni)}")
    if not anom_no_dni.empty:
        print(
            anom_no_dni[
                ["res_ide", "res_descripcion", "nombre_completo",
                 "is_persona", "total_horas_extra"]
            ]
            .head(30)
            .to_string(index=False)
        )

    # 2) HE != 0 pero sin emp asociado
    anom_no_emp = df[(df["total_horas_extra"] != 0) & (df["is_persona"] == 0)]
    print(f"\n2) Recursos con HE != 0 pero SIN emp asociado: {len(anom_no_emp)}")
    if not anom_no_emp.empty:
        print(
            anom_no_emp[
                ["res_ide", "res_descripcion", "conide", "total_horas_extra"]
            ]
            .head(30)
            .to_string(index=False)
        )

    # 3) Top 30 con HE positivas
    _print_section("TOP 30 con más horas extra positivas")
    top = df[df["total_he_positivas"] > 0].head(30)
    if top.empty:
        print("(no hay recursos con HE > 0 en el filtro actual)")
    else:
        print(
            top[
                ["dni", "nombre_completo", "total_he_positivas",
                 "total_he_negativas", "total_horas_extra", "num_partes_extra"]
            ].to_string(index=False)
        )

    _print_section(f"Salida en: {out_dir}")
    print(f"  - {xlsx_path.name}")
    print(f"  - {csv_path.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
