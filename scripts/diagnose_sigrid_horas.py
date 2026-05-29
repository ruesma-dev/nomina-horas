# scripts/diagnose_sigrid_horas.py
"""
Diagnóstico contra sigrid-api para entender qué tipos de hora hay en Sigrid,
cuáles se usan en el periodo, y por qué un DNI esperado no aparece en el
resumen final.

Uso:
    python -m scripts.diagnose_sigrid_horas --year 2026 --month 5
    python -m scripts.diagnose_sigrid_horas --year 2026 --month 5 --dni 12345678A

Salida:
  - logs por consola (con números clave)
  - 4 CSVs en `output/diagnostico/` para inspeccionar a mano

Queries que ejecuta:
  Q1) auxhor completo  (catálogo de tipos de hora: cod, res, ext, fecbaj)
  Q2) tipos de hora con uso en el periodo (groupby con totales y negativos)
  Q3) hmores del periodo SIN ningún filtro de tipo de hora (todo en bruto)
  Q4) (opcional, si --dni) todos los partes de ese DNI en el periodo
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
from utils.sigrid_dates import sigrid_int_to_date

log = logging.getLogger("diagnose")


# ----------------------------------------------------------------------
# SQL queries (parametrizadas con '?' al estilo pyodbc/SQL Server)
# ----------------------------------------------------------------------

SQL_Q1_AUXHOR_ALL = (
    "SELECT ide, cod, res, ext, fecbaj, numemp "
    "FROM {schema}.auxhor "
    "ORDER BY cod"
)

SQL_Q2_TIPOS_HORA_EN_PERIODO = (
    "SELECT "
    "  ah.ide AS horide, "
    "  ah.cod AS cod, "
    "  ah.res AS res, "
    "  ah.ext AS ext, "
    "  COUNT(*) AS num_partes, "
    "  SUM(h.can) AS total_can, "
    "  SUM(CASE WHEN h.can < 0 THEN h.can ELSE 0 END) AS total_negativos, "
    "  SUM(CASE WHEN h.can > 0 THEN h.can ELSE 0 END) AS total_positivos "
    "FROM {schema}.hmores AS h "
    "  LEFT JOIN {schema}.auxhor AS ah ON h.horide = ah.ide "
    "WHERE h.fec >= ? AND h.fec < ? "
    "GROUP BY ah.ide, ah.cod, ah.res, ah.ext "
    "ORDER BY total_can DESC"
)

SQL_Q3_HMORES_RAW_PERIODO_HEADER = (
    "SELECT "
    "  h.ide AS hmores_ide, "
    "  h.fec AS fec_int, "
    "  h.can AS can, "
    "  h.horide AS horide, "
    "  ah.cod AS cod_tipo_hora, "
    "  ah.res AS res_tipo_hora, "
    "  ah.ext AS ext_tipo_hora, "
    "  h.reside AS reside, "
    "  r.conide AS conide, "
    "  e.res AS res_empleado, "
    "  e.dni AS dni "
    "FROM {schema}.hmores AS h "
    "  LEFT JOIN {schema}.auxhor AS ah ON h.horide = ah.ide "
    "  LEFT JOIN {schema}.res    AS r  ON h.reside = r.ide "
    "  LEFT JOIN {schema}.emp    AS e  ON r.conide = e.ide "
    "WHERE h.fec >= ? AND h.fec < ?"
)

SQL_Q4_DNI = SQL_Q3_HMORES_RAW_PERIODO_HEADER + " AND e.dni = ? ORDER BY h.fec"


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------

def _save_csv(df: pd.DataFrame, name: str, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{name}.csv"
    df.to_csv(path, index=False, encoding="utf-8-sig")
    log.info("Guardado: %s (%s filas)", path, len(df))
    return path


def _print_section(title: str) -> None:
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


def _parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Diagnóstico de horas extra en Sigrid.")
    p.add_argument("--year", type=int, required=True, help="Año del mes de pago.")
    p.add_argument("--month", type=int, required=True, help="Mes de pago (1-12).")
    p.add_argument(
        "--dni",
        type=str,
        default=None,
        help="(opcional) DNI a inspeccionar fila a fila. UPPER.",
    )
    p.add_argument(
        "--out-dir",
        type=str,
        default="output/diagnostico",
        help="Carpeta donde se guardan los CSVs.",
    )
    return p.parse_args(argv)


# ----------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------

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

    client = SigridApiClient(
        base_url=settings.sigrid_api_base_url,
        function_key=settings.sigrid_api_function_key,
        database=settings.sigrid_api_database,
        timeout_s=settings.sigrid_api_timeout_s,
        default_max_rows=settings.sigrid_api_default_max_rows,
    )

    try:
        client.health_check()

        # --- Q1: catálogo de tipos de hora ---
        _print_section("Q1) Catálogo completo de auxhor (tipos de hora)")
        df_q1 = client.read_sql(SQL_Q1_AUXHOR_ALL.format(schema=schema), parameters=[])
        # detectar candidatos "hora extra" por contains y por ext=1, y mostrarlo
        if not df_q1.empty:
            df_q1_show = df_q1.copy()
            df_q1_show["res_upper"] = df_q1_show["res"].astype("string").str.upper().fillna("")
            df_q1_show["match_like_HORA_EXTRA"] = df_q1_show["res_upper"].str.contains(
                "HORA EXTRA", na=False
            )
            df_q1_show["match_like_EXTRA"] = df_q1_show["res_upper"].str.contains(
                "EXTRA", na=False
            )
            df_q1_show["ext_is_1"] = (
                pd.to_numeric(df_q1_show["ext"], errors="coerce") == 1
            )
            print(df_q1_show[
                ["cod", "res", "ext", "fecbaj",
                 "match_like_HORA_EXTRA", "match_like_EXTRA", "ext_is_1"]
            ].to_string(index=False))
            _save_csv(df_q1_show, "q1_auxhor_catalog", out_dir)

            n_like_strict = int(df_q1_show["match_like_HORA_EXTRA"].sum())
            n_like_loose = int(df_q1_show["match_like_EXTRA"].sum())
            n_ext = int(df_q1_show["ext_is_1"].sum())
            print(f"\nMatches por filtro:")
            print(f"  - res LIKE '%HORA EXTRA%' (filtro ACTUAL): {n_like_strict}")
            print(f"  - res LIKE '%EXTRA%'      (más laxo):       {n_like_loose}")
            print(f"  - ext = 1                 (flag canónico):  {n_ext}")
        else:
            print("(auxhor vacío -- improbable; revisa permisos/BBDD)")

        # --- Q2: tipos de hora con uso en periodo ---
        _print_section("Q2) Tipos de hora con uso real en el periodo (top por can)")
        df_q2 = client.read_sql(
            SQL_Q2_TIPOS_HORA_EN_PERIODO.format(schema=schema),
            parameters=[period.start_int, period.end_int_exclusive],
        )
        if not df_q2.empty:
            print(df_q2.to_string(index=False))
        _save_csv(df_q2, "q2_tipos_hora_en_periodo", out_dir)

        # --- Q3: todo hmores del periodo (sin filtro tipo hora) ---
        _print_section("Q3) Todas las filas hmores del periodo (raw, sin filtro)")
        df_q3 = client.read_sql(
            SQL_Q3_HMORES_RAW_PERIODO_HEADER.format(schema=schema),
            parameters=[period.start_int, period.end_int_exclusive],
        )
        if not df_q3.empty:
            df_q3 = df_q3.copy()
            df_q3["fec"] = df_q3["fec_int"].apply(sigrid_int_to_date)
        print(f"Total filas hmores en periodo: {len(df_q3)}")
        _save_csv(df_q3, "q3_hmores_raw_periodo", out_dir)

        # Resumen de cuántos DNIs distintos hay en el periodo
        if not df_q3.empty and "dni" in df_q3.columns:
            unique_dnis = (
                df_q3["dni"].dropna().astype(str).str.strip().str.upper().nunique()
            )
            print(f"DNIs distintos con partes en el periodo: {unique_dnis}")

        # --- Q4: DNI concreto (opcional) ---
        if args.dni:
            dni = args.dni.strip().upper()
            _print_section(f"Q4) Partes del DNI {dni} en el periodo")
            df_q4 = client.read_sql(
                SQL_Q4_DNI.format(schema=schema),
                parameters=[period.start_int, period.end_int_exclusive, dni],
            )
            if df_q4.empty:
                print(f"NO hay partes en hmores para DNI={dni} en el periodo.")
                print("Hipótesis a explorar:")
                print("  - el DNI puede estar registrado de otra forma (mayúsculas, "
                      "guion, sin letra final, etc.)")
                print("  - el operario puede meter horas en hderes (dedicación) en lugar de hmores")
                print("  - puede haber otro `emp` con el mismo nombre pero distinto DNI")
            else:
                df_q4 = df_q4.copy()
                df_q4["fec"] = df_q4["fec_int"].apply(sigrid_int_to_date)
                print(df_q4.to_string(index=False))
            _save_csv(df_q4, f"q4_dni_{dni}", out_dir)

    finally:
        client.close()

    _print_section("Diagnóstico terminado. CSVs en " + str(out_dir))
    print("Comparte los 4 CSVs (o sus líneas clave) para decidir el ajuste del filtro.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
