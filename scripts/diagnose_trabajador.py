# scripts/diagnose_trabajador.py
"""
Diagnostico de UN trabajador concreto que no aparece en el resumen final.

IMPORTANTE: este script NO asume nombres de columnas. Primero descubre el
esquema real de las tablas (res, emp, con) via INFORMATION_SCHEMA y luego
construye las consultas con las columnas que de verdad existen. Esto evita
el error '42S22 nombre de columna no valido' cuando una tabla no tiene el
campo que esperabamos (p.ej. la tabla `res` NO tiene columna `res`; el
nombre del recurso vive en otra tabla/columna).

Consultas:
  Q0) Esquema de columnas de res / emp / con (INFORMATION_SCHEMA)
  Q1) Recurso por nombre  -> probando columnas de texto candidatas
  Q2) Empleado por nombre -> emp.res LIKE
  Q2b) Empleado por DNI exacto
  Q3) JOIN res->emp para un reside dado (replica del pipeline)
  Q4) Partes del recurso (por reside) en el periodo, sin pasar por emp
  Q5) Partes con el JOIN completo (replica EXACTA del pipeline)

Uso:
    python -m scripts.diagnose_trabajador --year 2026 --month 5 --reside 29
    python -m scripts.diagnose_trabajador --year 2026 --month 5 --name-like "GAVIÑO"
    python -m scripts.diagnose_trabajador --year 2026 --month 5 --reside 29 --dni 53351098E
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
from infrastructure.sigrid.sigrid_api_client import SigridApiClient
from utils.sigrid_dates import sigrid_int_to_date

log = logging.getLogger("diag_trab")


def _strip_accents(s: str) -> str:
    s = unicodedata.normalize("NFD", s)
    return "".join(c for c in s if not unicodedata.combining(c))


def _name_variants(fragment: str) -> List[str]:
    base = fragment.strip().upper()
    no_acc = _strip_accents(base)
    out = [base]
    if no_acc != base:
        out.append(no_acc)
    return out


# Columnas de texto candidatas donde podria estar el "nombre" del recurso.
# Se filtran contra las que existan de verdad (Q0).
_RES_NAME_CANDIDATES = ("res", "nom", "den", "descripcion", "desc", "tex", "nombre")
# Columnas candidatas para el codigo legible del recurso (MO/0032 etc.)
_RES_COD_CANDIDATES = ("cod", "codigo", "ref")


def _section(t: str) -> None:
    print(f"\n{'=' * 78}\n{t}\n{'=' * 78}")


def _save(df: pd.DataFrame, name: str, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{name}.csv"
    df.to_csv(path, index=False, encoding="utf-8-sig")
    log.info("Guardado: %s (%s filas)", path, len(df))


# ----------------------------------------------------------------------
# Esquema
# ----------------------------------------------------------------------

def _columns_of(client: SigridApiClient, schema: str, table: str) -> List[str]:
    sql = (
        "SELECT COLUMN_NAME "
        "FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ? "
        "ORDER BY ORDINAL_POSITION"
    )
    df = client.read_sql(sql, parameters=[schema, table])
    if df.empty:
        return []
    col = df.columns[0]
    return [str(c) for c in df[col].tolist()]


def _pick_existing(candidates, existing_lower):
    """Devuelve la primera columna candidata que existe (case-insensitive)."""
    for c in candidates:
        if c.lower() in existing_lower:
            return c
    return None


# ----------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------

def _parse_args(argv: Optional[list] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Diagnostico de un trabajador concreto.")
    p.add_argument("--year", type=int, required=True)
    p.add_argument("--month", type=int, required=True)
    p.add_argument("--name-like", type=str, default=None)
    p.add_argument("--dni", type=str, default=None)
    p.add_argument("--reside", type=int, default=None,
                   help="ide del recurso, si lo conoces (ej. 29).")
    p.add_argument("--out-dir", type=str, default="output/diagnostico/trabajador")
    return p.parse_args(argv)


def main(argv: Optional[list] = None) -> int:
    args = _parse_args(argv)
    if not any([args.name_like, args.dni, args.reside]):
        print("[ERROR] Indica al menos --name-like, --dni o --reside.", file=sys.stderr)
        return 2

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

    reside_to_use = args.reside

    try:
        client.health_check()

        # --- Q0: Esquemas ---
        _section("Q0) Esquema real de columnas (res / emp / con)")
        res_cols = _columns_of(client, schema, "res")
        emp_cols = _columns_of(client, schema, "con")  # placeholder, ver abajo
        emp_cols = _columns_of(client, schema, "emp")
        con_cols = _columns_of(client, schema, "con")

        print(f"res ({len(res_cols)} cols): {res_cols}")
        print(f"emp ({len(emp_cols)} cols): {emp_cols}")
        print(f"con ({len(con_cols)} cols): {con_cols}")

        res_lower = {c.lower() for c in res_cols}
        emp_lower = {c.lower() for c in emp_cols}
        con_lower = {c.lower() for c in con_cols}

        # Detectar columnas reales
        res_name_col = _pick_existing(_RES_NAME_CANDIDATES, res_lower)
        res_cod_col = _pick_existing(_RES_COD_CANDIDATES, res_lower)
        emp_name_col = _pick_existing(("res", "nom", "den", "nombre"), emp_lower)
        emp_dni_col = _pick_existing(("dni", "nif"), emp_lower)
        emp_tarseg_col = _pick_existing(("tarseg", "nss", "afiliacion"), emp_lower)
        con_name_col = _pick_existing(("res", "nom", "den", "nombre"), con_lower)
        res_has_conide = "conide" in res_lower

        print("\n--- Columnas detectadas ---")
        print(f"  res.nombre   -> {res_name_col or '(NINGUNA)'}")
        print(f"  res.codigo   -> {res_cod_col or '(NINGUNA)'}")
        print(f"  res.conide   -> {'conide' if res_has_conide else '(NO EXISTE)'}")
        print(f"  emp.nombre   -> {emp_name_col or '(NINGUNA)'}")
        print(f"  emp.dni      -> {emp_dni_col or '(NINGUNA)'}")
        print(f"  emp.tarseg   -> {emp_tarseg_col or '(NINGUNA)'}")
        print(f"  con.nombre   -> {con_name_col or '(NINGUNA)'}")

        # En Sigrid, res suele heredar de con (concepto). El nombre legible
        # del recurso vive en con.<nombre> via res.conide = con.ide,
        # o directamente en emp.<nombre> si el recurso es una persona.

        # --- Q1: recurso por nombre ---
        if args.name_like:
            _section("Q1) Recurso(s) por nombre")
            # Estrategia: buscamos el nombre en con (concepto) y en emp,
            # uniendo desde res por conide. Asi cubrimos ambos casos.
            if not res_has_conide:
                print("  [!] res no tiene columna conide; no puedo unir a con/emp.")
            else:
                select_cols = ["r.ide AS res_ide", "r.conide AS conide"]
                if res_cod_col:
                    select_cols.append(f"r.{res_cod_col} AS res_cod")
                if con_name_col:
                    select_cols.append(f"c.{con_name_col} AS con_nombre")
                if emp_name_col:
                    select_cols.append(f"e.{emp_name_col} AS emp_nombre")
                if emp_dni_col:
                    select_cols.append(f"e.{emp_dni_col} AS dni")

                # Condicion de busqueda: en con o en emp
                where_terms = []
                if con_name_col:
                    where_terms.append(f"UPPER(c.{con_name_col}) LIKE ?")
                if emp_name_col:
                    where_terms.append(f"UPPER(e.{emp_name_col}) LIKE ?")
                where_clause = " OR ".join(where_terms) if where_terms else "1=0"

                sql_q1 = (
                    f"SELECT {', '.join(select_cols)} "
                    f"FROM {schema}.res AS r "
                    + (f"LEFT JOIN {schema}.con AS c ON r.conide = c.ide " if con_name_col else "")
                    + (f"LEFT JOIN {schema}.emp AS e ON r.conide = e.ide " if (emp_name_col or emp_dni_col) else "")
                    + f"WHERE {where_clause}"
                )

                frames = []
                for variant in _name_variants(args.name_like):
                    n_terms = len(where_terms)
                    params = [f"%{variant}%"] * n_terms
                    try:
                        df = client.read_sql(sql_q1, parameters=params)
                        if not df.empty:
                            frames.append(df)
                    except Exception as exc:  # noqa: BLE001
                        log.error("Q1 fallo con variante %s: %s", variant, exc)

                df_q1 = (pd.concat(frames, ignore_index=True).drop_duplicates()
                         if frames else pd.DataFrame())
                if df_q1.empty:
                    print("  (ningun recurso/concepto/empleado coincide)")
                else:
                    print(df_q1.to_string(index=False))
                    _save(df_q1, "q1_recurso_by_name", out_dir)
                    if reside_to_use is None and "res_ide" in df_q1.columns:
                        reside_to_use = int(df_q1["res_ide"].iloc[0])
                        log.info("Usando res_ide=%s para las siguientes consultas.",
                                 reside_to_use)

        # --- Q2: empleado por nombre ---
        if args.name_like and emp_name_col:
            _section("Q2) Empleados (emp) por nombre")
            sql_q2 = (
                f"SELECT e.ide AS emp_ide, e.{emp_name_col} AS emp_nombre"
                + (f", e.{emp_dni_col} AS dni" if emp_dni_col else "")
                + (f", e.{emp_tarseg_col} AS tarseg" if emp_tarseg_col else "")
                + f" FROM {schema}.emp AS e WHERE UPPER(e.{emp_name_col}) LIKE ?"
            )
            frames = []
            for variant in _name_variants(args.name_like):
                df = client.read_sql(sql_q2, parameters=[f"%{variant}%"])
                if not df.empty:
                    frames.append(df)
            df_q2 = (pd.concat(frames, ignore_index=True).drop_duplicates()
                     if frames else pd.DataFrame())
            if df_q2.empty:
                print("  (ningun empleado coincide)")
            else:
                print(df_q2.to_string(index=False))
                _save(df_q2, "q2_empleado_by_name", out_dir)

        # --- Q2b: empleado por DNI ---
        if args.dni and emp_dni_col:
            _section("Q2b) Empleado por DNI exacto")
            sql_q2b = (
                f"SELECT e.ide AS emp_ide, e.{emp_name_col} AS emp_nombre, "
                f"e.{emp_dni_col} AS dni "
                f"FROM {schema}.emp AS e "
                f"WHERE UPPER(LTRIM(RTRIM(e.{emp_dni_col}))) = ?"
            )
            df_q2b = client.read_sql(sql_q2b, parameters=[args.dni.strip().upper()])
            if df_q2b.empty:
                print(f"  (ningun empleado con dni={args.dni})")
            else:
                print(df_q2b.to_string(index=False))
                _save(df_q2b, "q2b_empleado_by_dni", out_dir)

        # --- Q3: JOIN res->emp (+con) ---
        if reside_to_use is not None and res_has_conide:
            _section(f"Q3) JOIN res->(con,emp) para res_ide={reside_to_use}")
            select_cols = ["r.ide AS res_ide", "r.conide AS conide"]
            if con_name_col:
                select_cols.append(f"c.{con_name_col} AS con_nombre")
            if emp_name_col:
                select_cols.append(f"e.ide AS emp_ide")
                select_cols.append(f"e.{emp_name_col} AS emp_nombre")
            if emp_dni_col:
                select_cols.append(f"e.{emp_dni_col} AS dni")
            sql_q3 = (
                f"SELECT {', '.join(select_cols)} "
                f"FROM {schema}.res AS r "
                + (f"LEFT JOIN {schema}.con AS c ON r.conide = c.ide " if con_name_col else "")
                + (f"LEFT JOIN {schema}.emp AS e ON r.conide = e.ide " if (emp_name_col or emp_dni_col) else "")
                + f"WHERE r.ide = ?"
            )
            df_q3 = client.read_sql(sql_q3, parameters=[reside_to_use])
            if df_q3.empty:
                print(f"  (no existe recurso con ide={reside_to_use})")
            else:
                print(df_q3.to_string(index=False))
                _save(df_q3, "q3_join_recurso", out_dir)
                row = df_q3.iloc[0]
                conide = row.get("conide")
                emp_ide = row.get("emp_ide") if "emp_ide" in df_q3.columns else None
                dni = row.get("dni") if "dni" in df_q3.columns else None
                print("\n  --- DIAGNOSTICO DEL JOIN ---")
                if conide is None or (isinstance(conide, float) and pd.isna(conide)):
                    print("  [!] r.conide es NULL -> el recurso no apunta a concepto/empleado.")
                elif emp_ide is None or (isinstance(emp_ide, float) and pd.isna(emp_ide)):
                    print(f"  [!] conide={conide} pero NO hay emp con ese ide.")
                    print("      El recurso es un CONCEPTO no-persona, o el empleado")
                    print("      esta en otra empresa/tabla. Sus partes saldran sin dni.")
                elif dni is None or str(dni).strip() in ("", "None", "nan"):
                    print(f"  [!] emp encontrado (ide={emp_ide}) pero DNI VACIO.")
                    print("      -> Solo casara por NOMBRE. Compara emp_nombre con tu plantilla.")
                else:
                    print(f"  [OK] conide={conide}, emp_ide={emp_ide}, dni={dni}")
                    print("      -> deberia casar por DNI si tu plantilla trae ese NIF.")

        # --- Q4: partes por reside ---
        if reside_to_use is not None:
            _section(f"Q4) Partes del recurso reside={reside_to_use} en el periodo")
            sql_q4 = (
                f"SELECT h.ide AS hmores_ide, h.fec AS fec_int, h.can AS can, "
                f"ah.cod AS cod_tipo_hora, ah.res AS res_tipo_hora, "
                f"h.reside AS reside, h.obride AS obride "
                f"FROM {schema}.hmores AS h "
                f"LEFT JOIN {schema}.auxhor AS ah ON h.horide = ah.ide "
                f"WHERE h.reside = ? AND h.fec >= ? AND h.fec < ? "
                f"ORDER BY h.fec"
            )
            df_q4 = client.read_sql(
                sql_q4,
                parameters=[reside_to_use, period.start_int, period.end_int_exclusive],
            )
            if df_q4.empty:
                print("  (sin partes en hmores para ese reside en el periodo)")
            else:
                df_q4 = df_q4.copy()
                df_q4["fec"] = df_q4["fec_int"].apply(sigrid_int_to_date)
                print(df_q4.to_string(index=False))
                _save(df_q4, "q4_partes_by_reside", out_dir)
                he = df_q4[df_q4["res_tipo_hora"].astype(str).str.contains(
                    "HORA EXTRA", case=False, na=False)]
                print(f"\n  Partes HORA EXTRA en periodo: {len(he)} | "
                      f"suma can: {he['can'].sum() if not he.empty else 0}")

        # --- Q5: partes JOIN completo ---
        if reside_to_use is not None and res_has_conide:
            _section(f"Q5) Partes con JOIN completo (reside={reside_to_use})")
            emp_name_sel = f"e.{emp_name_col} AS emp_nombre" if emp_name_col else "NULL AS emp_nombre"
            emp_dni_sel = f"e.{emp_dni_col} AS dni" if emp_dni_col else "NULL AS dni"
            sql_q5 = (
                f"SELECT h.ide AS hmores_ide, h.fec AS fec_int, h.can AS can, "
                f"ah.cod AS cod_tipo_hora, ah.res AS res_tipo_hora, "
                f"r.conide AS conide, {emp_name_sel}, {emp_dni_sel} "
                f"FROM {schema}.hmores AS h "
                f"LEFT JOIN {schema}.auxhor AS ah ON h.horide = ah.ide "
                f"LEFT JOIN {schema}.res AS r ON h.reside = r.ide "
                + (f"LEFT JOIN {schema}.emp AS e ON r.conide = e.ide " if (emp_name_col or emp_dni_col) else "")
                + f"WHERE h.reside = ? AND h.fec >= ? AND h.fec < ? ORDER BY h.fec"
            )
            df_q5 = client.read_sql(
                sql_q5,
                parameters=[reside_to_use, period.start_int, period.end_int_exclusive],
            )
            if df_q5.empty:
                print("  (sin partes)")
            else:
                df_q5 = df_q5.copy()
                df_q5["fec"] = df_q5["fec_int"].apply(sigrid_int_to_date)
                print(df_q5.to_string(index=False))
                _save(df_q5, "q5_partes_join_full", out_dir)
                if "dni" in df_q5.columns:
                    dni_vals = [d for d in df_q5["dni"].dropna().astype(str).str.strip()
                                if d and d.lower() != "nan"]
                    if not dni_vals:
                        print("\n  [!] DNI sale VACIO en el JOIN completo -> aqui esta el problema.")
                    else:
                        print(f"\n  [OK] DNI en el join: {sorted(set(dni_vals))}")

    finally:
        client.close()

    _section("Diagnostico terminado. CSVs en " + str(out_dir))
    print("Comparte la salida de consola (sobre todo Q0 y Q3) para afinar el arreglo.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
