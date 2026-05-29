# scripts/inspeccionar_recurso.py
"""
Inspecciona a fondo UN recurso de mano de obra a partir de su codigo
(p.ej. MO/0032), volcando TODAS las columnas no vacias de su fila en
`res` y en su `con` asociado, mas sus partes de HE del periodo.

Objetivo: localizar exactamente en que columnas vive el nombre
("GAVIÑO RUIZ JUAN") y el DNI del recurso cuando NO tiene ficha de
empleado (emp). Asi sabremos que COALESCE meter en el adapter.

Como el codigo MO/0032 se ve en la UI de Sigrid pero no sabemos en que
columna se guarda, el script lo busca en varias columnas candidatas de
`con` (cod, res, tex) y de `res` (cif).

Uso:
    python -m scripts.inspeccionar_recurso --cod "MO/0032"
    python -m scripts.inspeccionar_recurso --cod "MO/0032" --year 2026 --month 5
    python -m scripts.inspeccionar_recurso --name-like "GAVIÑO RUIZ"

Salida: consola + CSVs en output/diagnostico/recurso/.
"""
from __future__ import annotations

import argparse
import logging
import sys
import unicodedata
from pathlib import Path
from typing import List, Optional

import pandas as pd

from config.settings import Settings
from domain.models.payroll_period import PayrollPeriod
from infrastructure.sigrid.sigrid_api_client import SigridApiClient, SigridApiError
from utils.sigrid_dates import sigrid_int_to_date

log = logging.getLogger("inspec")


def _strip_accents(s: str) -> str:
    s = unicodedata.normalize("NFD", s)
    return "".join(c for c in s if not unicodedata.combining(c))


def _variants(fragment: str) -> List[str]:
    base = fragment.strip().upper()
    no = _strip_accents(base)
    return [base] if no == base else [base, no]


def _columns_of(client, schema, table) -> List[str]:
    df = client.read_sql(
        "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ? ORDER BY ORDINAL_POSITION",
        parameters=[schema, table],
    )
    return [] if df.empty else [str(c) for c in df[df.columns[0]].tolist()]


def _section(t: str) -> None:
    print(f"\n{'=' * 78}\n{t}\n{'=' * 78}")


def _dump_nonempty_row(df: pd.DataFrame, label: str) -> None:
    """Imprime una fila como pares columna=valor, omitiendo vacios/NULL."""
    if df.empty:
        print(f"  ({label}: sin filas)")
        return
    for idx in range(len(df)):
        print(f"\n  --- {label} (fila {idx + 1}) ---")
        row = df.iloc[idx]
        for col in df.columns:
            v = row[col]
            if v is None:
                continue
            if isinstance(v, float) and pd.isna(v):
                continue
            s = str(v).strip()
            if s == "" or s.lower() == "nan":
                continue
            print(f"    {col:18} = {s}")


def _parse_args(argv: Optional[list] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Inspecciona un recurso de mano de obra.")
    p.add_argument("--cod", type=str, default=None,
                   help="Codigo del recurso, ej. 'MO/0032'.")
    p.add_argument("--name-like", type=str, default=None,
                   help="Fragmento de nombre, ej. 'GAVIÑO'.")
    p.add_argument("--year", type=int, default=None)
    p.add_argument("--month", type=int, default=None)
    p.add_argument("--out-dir", type=str, default="output/diagnostico/recurso")
    return p.parse_args(argv)


def main(argv: Optional[list] = None) -> int:
    args = _parse_args(argv)
    if not (args.cod or args.name_like):
        print("[ERROR] Indica --cod o --name-like.", file=sys.stderr)
        return 2

    settings = Settings.load()
    settings.configure_logging()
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

        con_cols = _columns_of(client, schema, "con")
        res_cols = _columns_of(client, schema, "res")
        con_l = {c.lower() for c in con_cols}

        # --- Paso 1: localizar el/los concepto(s) con ---
        _section("Paso 1) Buscar el concepto (con) del recurso")
        con_select = "SELECT " + ", ".join(f"c.{c} AS {c}" for c in con_cols) + \
                     f" FROM {schema}.con AS c WHERE "

        frames = []
        if args.cod:
            # Buscar el codigo en con.cod (y con.res por si acaso)
            terms = []
            params = []
            if "cod" in con_l:
                terms.append("UPPER(c.cod) = ?")
                params.append(args.cod.strip().upper())
                terms.append("UPPER(c.cod) LIKE ?")
                params.append(f"%{args.cod.strip().upper()}%")
            where = " OR ".join(terms) if terms else "1=0"
            try:
                df = client.read_sql(con_select + where, parameters=params)
                if not df.empty:
                    frames.append(df)
            except SigridApiError as exc:
                log.error("Busqueda por cod fallo: %s", exc)

        if args.name_like:
            name_cols = [c for c in ("res", "tex") if c in con_l]
            for variant in _variants(args.name_like):
                terms = [f"UPPER(c.{c}) LIKE ?" for c in name_cols]
                params = [f"%{variant}%"] * len(name_cols)
                where = " OR ".join(terms) if terms else "1=0"
                try:
                    df = client.read_sql(con_select + where, parameters=params)
                    if not df.empty:
                        frames.append(df)
                except SigridApiError as exc:
                    log.error("Busqueda por nombre fallo: %s", exc)

        df_con = (pd.concat(frames, ignore_index=True).drop_duplicates()
                  if frames else pd.DataFrame())

        if df_con.empty:
            print("  No se encontro ningun concepto. Prueba otro --cod o --name-like.")
            print("  Columnas de con disponibles:", con_cols)
            return 0

        _dump_nonempty_row(df_con, "con")
        df_con.to_csv(out_dir / "con.csv", index=False, encoding="utf-8-sig")

        con_ides = [int(x) for x in df_con["ide"].tolist()] if "ide" in df_con.columns else []

        # --- Paso 2: la fila de res que cuelga de ese con ---
        _section("Paso 2) Recurso(s) res asociado(s) a ese concepto")
        df_res_all = pd.DataFrame()
        if con_ides and "conide" in {c.lower() for c in res_cols}:
            placeholders = ", ".join(["?"] * len(con_ides))
            res_select = "SELECT " + ", ".join(f"r.{c} AS {c}" for c in res_cols) + \
                         f" FROM {schema}.res AS r WHERE r.conide IN ({placeholders})"
            df_res_all = client.read_sql(res_select, parameters=con_ides)
            _dump_nonempty_row(df_res_all, "res")
            df_res_all.to_csv(out_dir / "res.csv", index=False, encoding="utf-8-sig")
        else:
            print("  (no se pudo enlazar a res por conide)")

        # --- Paso 3: existe ficha emp para ese con? ---
        _section("Paso 3) Ficha de empleado (emp) para ese concepto")
        emp_cols = _columns_of(client, schema, "emp")
        if con_ides and "conide" in {c.lower() for c in emp_cols}:
            placeholders = ", ".join(["?"] * len(con_ides))
            emp_select = (
                "SELECT e.ide, e.res, e.dni, e.nomape1, e.nomape2, e.nomnom "
                f"FROM {schema}.emp AS e WHERE e.conide IN ({placeholders})"
            )
            df_emp = client.read_sql(emp_select, parameters=con_ides)
            if df_emp.empty:
                print("  [!] NO existe ficha de empleado (emp) para este concepto.")
                print("      -> CONFIRMADO: es un recurso SIN ficha de empleado.")
            else:
                _dump_nonempty_row(df_emp, "emp")
        else:
            # emp puede no tener conide; probamos por reside del res
            print("  (emp no tiene columna conide; comprobando por res.ide...)")
            if not df_res_all.empty and "ide" in df_res_all.columns:
                res_ides = [int(x) for x in df_res_all["ide"].tolist()]
                ph = ", ".join(["?"] * len(res_ides))
                # emp.reside apunta al recurso?
                if "reside" in {c.lower() for c in emp_cols}:
                    df_emp = client.read_sql(
                        f"SELECT e.ide, e.res, e.dni FROM {schema}.emp AS e "
                        f"WHERE e.reside IN ({ph})",
                        parameters=res_ides,
                    )
                    if df_emp.empty:
                        print("  [!] NO hay emp con reside de este recurso.")
                    else:
                        _dump_nonempty_row(df_emp, "emp (por reside)")

        # --- Paso 4: partes de HE de este recurso ---
        if args.year and args.month and not df_res_all.empty and "ide" in df_res_all.columns:
            period = PayrollPeriod.from_year_month(year=args.year, month=args.month)
            _section(f"Paso 4) Partes de este recurso en el periodo "
                     f"{period.start_date} -> {period.end_date_inclusive}")
            res_ides = [int(x) for x in df_res_all["ide"].tolist()]
            ph = ", ".join(["?"] * len(res_ides))
            sql = (
                f"SELECT h.ide AS hmores_ide, h.fec AS fec_int, h.can AS can, "
                f"ah.cod AS cod_tipo_hora, ah.res AS res_tipo_hora, h.reside AS reside "
                f"FROM {schema}.hmores AS h "
                f"LEFT JOIN {schema}.auxhor AS ah ON h.horide = ah.ide "
                f"WHERE h.reside IN ({ph}) AND h.fec >= ? AND h.fec < ? "
                f"ORDER BY h.fec"
            )
            df_p = client.read_sql(
                sql, parameters=res_ides + [period.start_int, period.end_int_exclusive])
            if df_p.empty:
                print("  (sin partes en el periodo para este recurso)")
            else:
                df_p["fec"] = df_p["fec_int"].apply(sigrid_int_to_date)
                print(df_p.to_string(index=False))
                he = df_p[df_p["res_tipo_hora"].astype(str).str.contains(
                    "HORA EXTRA", case=False, na=False)]
                print(f"\n  Partes con 'HORA EXTRA' en periodo: {len(he)} | "
                      f"suma can: {he['can'].sum() if not he.empty else 0}")
                print("  Tipos de hora distintos:",
                      sorted(df_p['res_tipo_hora'].dropna().astype(str).unique().tolist()))
                df_p.to_csv(out_dir / "partes_periodo.csv", index=False, encoding="utf-8-sig")

    finally:
        client.close()

    _section("Inspeccion terminada. CSVs en " + str(out_dir))
    print("Comparte la salida de Paso 1 (con) y Paso 2 (res): ahi se ve en que")
    print("columna esta el nombre y el DNI del recurso sin ficha de empleado.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
