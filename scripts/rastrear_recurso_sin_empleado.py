# scripts/rastrear_recurso_sin_empleado.py
"""
Rastrea, partiendo de los PARTES de HE (hmores) del periodo, la cadena
   hmores -> res -> con -> emp
para detectar recursos que imputan horas extra pero NO tienen ficha de
empleado (emp) asociada. Esos recursos salen del pipeline con dni/nombre
vacios y por eso no aparecen en el resumen.

Estrategia (no asume columnas; descubre el esquema primero):
  Paso 0) Esquema de res / con / emp
  Paso 1) Trae TODAS las filas hmores de HE del periodo con su reside,
          uniendo a res, con y emp por LEFT JOIN. Marca:
            - tiene_res    : el reside existe en res
            - tiene_con    : res.conide existe en con
            - tiene_emp    : existe emp para ese concepto
            - dni / nombre : lo que se haya podido recuperar
  Paso 2) Agrupa por reside y reporta:
            - recursos CON emp (cadena completa)
            - recursos SIN emp (el problema): se listan con todo lo que
              se sepa de ellos (con.res, con.cod, res.cif, etc.)
  Paso 3) (opcional) filtra por --name-like sobre cualquier campo de texto
          recuperado, para localizar a una persona concreta.

Uso:
    python -m scripts.rastrear_recurso_sin_empleado --year 2026 --month 5
    python -m scripts.rastrear_recurso_sin_empleado --year 2026 --month 5 --name-like GAVI
    python -m scripts.rastrear_recurso_sin_empleado --year 2026 --month 5 --solo-sin-emp

Salida: consola + CSV en output/diagnostico/rastreo/.
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import List, Optional

import pandas as pd

from config.settings import Settings
from domain.models.payroll_period import PayrollPeriod
from infrastructure.sigrid.sigrid_api_client import SigridApiClient
from utils.sigrid_dates import sigrid_int_to_date

log = logging.getLogger("rastreo")


def _section(t: str) -> None:
    print(f"\n{'=' * 78}\n{t}\n{'=' * 78}")


def _columns_of(client: SigridApiClient, schema: str, table: str) -> List[str]:
    sql = (
        "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ? ORDER BY ORDINAL_POSITION"
    )
    df = client.read_sql(sql, parameters=[schema, table])
    if df.empty:
        return []
    return [str(c) for c in df[df.columns[0]].tolist()]


def _has(cols_lower, name) -> bool:
    return name.lower() in cols_lower


def _parse_args(argv: Optional[list] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Rastrea recursos de HE sin ficha de empleado.",
    )
    p.add_argument("--year", type=int, required=True)
    p.add_argument("--month", type=int, required=True)
    p.add_argument("--name-like", type=str, default=None,
                   help="Filtra el resultado por fragmento de texto (con/res/cod).")
    p.add_argument("--solo-sin-emp", action="store_true",
                   help="Mostrar solo recursos SIN emp asociado.")
    p.add_argument("--out-dir", type=str, default="output/diagnostico/rastreo")
    return p.parse_args(argv)


def main(argv: Optional[list] = None) -> int:
    args = _parse_args(argv)
    settings = Settings.load()
    settings.configure_logging()
    period = PayrollPeriod.from_year_month(year=args.year, month=args.month)
    log.info("Periodo: %s -> %s (fec en [%s, %s))",
             period.start_date.isoformat(), period.end_date_inclusive.isoformat(),
             period.start_int, period.end_int_exclusive)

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

        # --- Paso 0: esquema ---
        _section("Paso 0) Esquema de res / con / emp")
        res_cols = _columns_of(client, schema, "res")
        con_cols = _columns_of(client, schema, "con")
        emp_cols = _columns_of(client, schema, "emp")
        res_l = {c.lower() for c in res_cols}
        con_l = {c.lower() for c in con_cols}
        emp_l = {c.lower() for c in emp_cols}

        # Columnas que usaremos si existen
        res_cif = "cif" if _has(res_l, "cif") else None
        con_name = "res" if _has(con_l, "res") else None
        con_cod = "cod" if _has(con_l, "cod") else None
        con_tip = "tip" if _has(con_l, "tip") else None
        con_fecbaj = "fecbaj" if _has(con_l, "fecbaj") else None
        emp_name = "res" if _has(emp_l, "res") else None
        emp_dni = "dni" if _has(emp_l, "dni") else None
        emp_ape1 = "nomape1" if _has(emp_l, "nomape1") else None
        emp_ape2 = "nomape2" if _has(emp_l, "nomape2") else None
        emp_nom = "nomnom" if _has(emp_l, "nomnom") else None

        print(f"res.conide existe: {_has(res_l, 'conide')}")
        print(f"res.cif: {res_cif}  | con.res: {con_name}  con.cod: {con_cod}  "
              f"con.tip: {con_tip}  con.fecbaj: {con_fecbaj}")
        print(f"emp.res: {emp_name}  emp.dni: {emp_dni}  "
              f"emp.nomape1/2/nom: {emp_ape1}/{emp_ape2}/{emp_nom}")

        if not _has(res_l, "conide"):
            print("[!] res no tiene conide; no puedo continuar la cadena.")
            return 1

        # --- Paso 1: cadena completa desde hmores ---
        _section("Paso 1) Cadena hmores -> res -> con -> emp para HE del periodo")

        select_parts = [
            "h.reside AS reside",
            "h.ide AS hmores_ide",
            "h.fec AS fec_int",
            "h.can AS can",
            "ah.cod AS cod_tipo_hora",
            "ah.res AS res_tipo_hora",
            "r.ide AS res_ide",
            "r.conide AS res_conide",
        ]
        if res_cif:
            select_parts.append(f"r.{res_cif} AS res_cif")
        if con_name:
            select_parts.append(f"c.{con_name} AS con_nombre")
        if con_cod:
            select_parts.append(f"c.{con_cod} AS con_cod")
        if con_tip:
            select_parts.append(f"c.{con_tip} AS con_tip")
        if con_fecbaj:
            select_parts.append(f"c.{con_fecbaj} AS con_fecbaj")
        select_parts.append("e.ide AS emp_ide")
        if emp_name:
            select_parts.append(f"e.{emp_name} AS emp_nombre")
        if emp_dni:
            select_parts.append(f"e.{emp_dni} AS emp_dni")
        if emp_ape1:
            select_parts.append(f"e.{emp_ape1} AS emp_ape1")
        if emp_ape2:
            select_parts.append(f"e.{emp_ape2} AS emp_ape2")
        if emp_nom:
            select_parts.append(f"e.{emp_nom} AS emp_nom")

        base_sql = (
            f"SELECT {', '.join(select_parts)} "
            f"FROM {schema}.hmores AS h "
            f"INNER JOIN {schema}.auxhor AS ah ON h.horide = ah.ide "
            f"LEFT JOIN {schema}.res AS r ON h.reside = r.ide "
            f"LEFT JOIN {schema}.con AS c ON r.conide = c.ide "
            f"LEFT JOIN {schema}.emp AS e ON r.conide = e.ide "
            f"WHERE h.fec >= ? AND h.fec < ? AND UPPER(ah.res) LIKE ?"
        )
        df = client.read_sql_paginated(
            base_sql,
            parameters=[period.start_int, period.end_int_exclusive, "%HORA EXTRA%"],
            order_by="h.ide",
        )

        if df.empty:
            print("  (no hay partes de HE en el periodo)")
            return 0

        df["fec"] = df["fec_int"].apply(sigrid_int_to_date)
        df["tiene_emp"] = df["emp_ide"].notna()

        # --- Paso 2: agrupar por reside ---
        _section("Paso 2) Resumen por recurso (reside)")

        def _first_str(s):
            vals = [str(x) for x in s.tolist() if pd.notna(x) and str(x).strip()]
            return vals[0] if vals else ""

        agg_dict = {
            "can": ("can", "sum"),
            "num_partes": ("can", "size"),
            "tiene_emp": ("tiene_emp", "max"),
            "res_conide": ("res_conide", "first"),
            "emp_ide": ("emp_ide", "first"),
        }
        grp = df.groupby("reside", dropna=False).agg(**agg_dict).reset_index()

        # Añadir campos de texto recuperados (con/emp) por reside
        text_cols = [c for c in ("con_nombre", "con_cod", "res_cif",
                                 "emp_nombre", "emp_dni") if c in df.columns]
        if text_cols:
            txt = df.groupby("reside", dropna=False)[text_cols].agg(_first_str).reset_index()
            grp = grp.merge(txt, on="reside", how="left")

        con_emp = grp[grp["tiene_emp"] == True]   # noqa: E712
        sin_emp = grp[grp["tiene_emp"] != True]   # noqa: E712

        print(f"Recursos con HE en el periodo: {len(grp)}")
        print(f"  - CON ficha de empleado: {len(con_emp)}")
        print(f"  - SIN ficha de empleado: {len(sin_emp)}  <-- estos no salen en el resumen")

        out_dir.mkdir(parents=True, exist_ok=True)
        df.to_csv(out_dir / "cadena_completa.csv", index=False, encoding="utf-8-sig")
        grp.to_csv(out_dir / "resumen_por_reside.csv", index=False, encoding="utf-8-sig")

        _section("Paso 2b) Recursos SIN ficha de empleado (el problema)")
        if sin_emp.empty:
            print("  (ninguno; todos los recursos con HE tienen ficha de empleado)")
        else:
            show_cols = ["reside", "res_conide", "can", "num_partes"] + text_cols
            show_cols = [c for c in show_cols if c in sin_emp.columns]
            print(sin_emp[show_cols].to_string(index=False))
            sin_emp.to_csv(out_dir / "sin_empleado.csv", index=False, encoding="utf-8-sig")

        # --- Paso 3: filtro por nombre ---
        if args.name_like:
            _section(f"Paso 3) Filtro por '{args.name_like}'")
            frag = args.name_like.strip().upper()
            target = sin_emp if args.solo_sin_emp else grp
            mask = pd.Series(False, index=target.index)
            for c in text_cols:
                mask = mask | target[c].astype(str).str.upper().str.contains(
                    frag, na=False, regex=False)
            hit = target[mask]
            if hit.empty:
                print(f"  (sin coincidencias de '{frag}' en con/emp/cif)")
            else:
                show_cols = ["reside", "res_conide", "can", "num_partes",
                             "tiene_emp", "emp_ide"] + text_cols
                show_cols = [c for c in show_cols if c in hit.columns]
                print(hit[show_cols].to_string(index=False))

    finally:
        client.close()

    _section("Rastreo terminado. CSVs en " + str(out_dir))
    print("Mira 'sin_empleado.csv': si tu trabajador esta ahi, el problema es")
    print("que es un RECURSO sin ficha de EMPLEADO (emp). Comparte esas filas.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
