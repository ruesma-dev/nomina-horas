# scripts/verificar_modelo_join.py
"""
Verifica COMO enlaza hmores con el recurso/concepto/empleado, para decidir
el JOIN correcto del adapter.

Hipotesis a contrastar para un reside concreto (p.ej. 2757089 = GAVIÑO):
  H1) hmores.reside = res.ide      (modelo actual del adapter)
  H2) hmores.reside = con.ide      (el reside ES el concepto directamente)

Para un empleado que SI funciona (dame su reside con --reside-ok) y para
el que falla (--reside-ko), compara ambas hipotesis y muestra que devuelve
cada JOIN. Asi vemos si el modelo es uniforme o mixto.

Uso:
    python -m scripts.verificar_modelo_join --reside-ko 2757089
    python -m scripts.verificar_modelo_join --reside-ko 2757089 --reside-ok 12345

Salida: consola.
"""
from __future__ import annotations

import argparse
import logging
import sys
from typing import Optional

import pandas as pd

from config.settings import Settings
from infrastructure.sigrid.sigrid_api_client import SigridApiClient, SigridApiError

log = logging.getLogger("verif_join")


def _section(t: str) -> None:
    print(f"\n{'=' * 78}\n{t}\n{'=' * 78}")


def _probe(client: SigridApiClient, schema: str, reside: int, label: str) -> None:
    s = schema
    print(f"\n### reside = {reside}  ({label})")

    # ¿Existe fila en res con ide = reside?
    try:
        df_res = client.read_sql(
            f"SELECT ide, conide, cif FROM {s}.res WHERE ide = ?",
            parameters=[reside],
        )
        if df_res.empty:
            print(f"  res.ide = {reside}: NO existe fila en `res`.")
        else:
            print(f"  res.ide = {reside}: SI existe. "
                  f"conide={df_res.iloc[0].get('conide')}, "
                  f"cif={df_res.iloc[0].get('cif')!r}")
    except SigridApiError as exc:
        print(f"  [error consultando res]: {exc}")

    # ¿Existe fila en con con ide = reside?
    try:
        df_con = client.read_sql(
            f"SELECT ide, cod, res, emp, tip, fecbaj FROM {s}.con WHERE ide = ?",
            parameters=[reside],
        )
        if df_con.empty:
            print(f"  con.ide = {reside}: NO existe fila en `con`.")
        else:
            r = df_con.iloc[0]
            print(f"  con.ide = {reside}: SI existe. "
                  f"cod={r.get('cod')!r}, res={r.get('res')!r}, "
                  f"emp={r.get('emp')}, fecbaj={r.get('fecbaj')}")
    except SigridApiError as exc:
        print(f"  [error consultando con]: {exc}")

    # ¿Existe emp con conide = reside? (emp colgando del concepto)
    try:
        df_emp_con = client.read_sql(
            f"SELECT ide, res, dni FROM {s}.emp WHERE conide = ?",
            parameters=[reside],
        )
        if df_emp_con.empty:
            print(f"  emp.conide = {reside}: NO hay empleado colgando de ese concepto.")
        else:
            r = df_emp_con.iloc[0]
            print(f"  emp.conide = {reside}: SI. emp.ide={r.get('ide')}, "
                  f"res={r.get('res')!r}, dni={r.get('dni')!r}")
    except SigridApiError as exc:
        print(f"  [error consultando emp por conide]: {exc}")

    # Modelo actual del adapter: h.reside=res.ide, res.conide=emp.ide
    try:
        df_actual = client.read_sql(
            f"SELECT r.conide, e.res AS emp_res, e.dni "
            f"FROM {s}.res AS r LEFT JOIN {s}.emp AS e ON r.conide = e.ide "
            f"WHERE r.ide = ?",
            parameters=[reside],
        )
        if df_actual.empty:
            print(f"  [JOIN ACTUAL h.reside=res.ide -> NULL] (no hay res, "
                  f"por eso dni/nombre salen vacios)")
        else:
            r = df_actual.iloc[0]
            print(f"  [JOIN ACTUAL] emp_res={r.get('emp_res')!r}, dni={r.get('dni')!r}")
    except SigridApiError as exc:
        print(f"  [error JOIN actual]: {exc}")

    # Modelo alternativo: h.reside = con.ide, emp.conide = con.ide
    try:
        df_alt = client.read_sql(
            f"SELECT c.res AS con_res, e.res AS emp_res, e.dni "
            f"FROM {s}.con AS c LEFT JOIN {s}.emp AS e ON e.conide = c.ide "
            f"WHERE c.ide = ?",
            parameters=[reside],
        )
        if df_alt.empty:
            print(f"  [JOIN ALT h.reside=con.ide -> NULL]")
        else:
            r = df_alt.iloc[0]
            print(f"  [JOIN ALT] con_res={r.get('con_res')!r}, "
                  f"emp_res={r.get('emp_res')!r}, dni={r.get('dni')!r}")
    except SigridApiError as exc:
        print(f"  [error JOIN alt]: {exc}")


def _parse_args(argv: Optional[list] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Verifica el modelo de JOIN de hmores.")
    p.add_argument("--reside-ko", type=int, required=True,
                   help="reside del recurso que FALLA (ej. 2757089 = GAVIÑO).")
    p.add_argument("--reside-ok", type=int, default=None,
                   help="reside de un empleado que SI funciona (opcional, "
                        "para comparar). Si no lo sabes, omite.")
    return p.parse_args(argv)


def main(argv: Optional[list] = None) -> int:
    args = _parse_args(argv)
    settings = Settings.load()
    settings.configure_logging()
    schema = settings.sigrid_api_schema or "dbo"

    client = SigridApiClient(
        base_url=settings.sigrid_api_base_url,
        function_key=settings.sigrid_api_function_key,
        database=settings.sigrid_api_database,
        timeout_s=settings.sigrid_api_timeout_s,
        default_max_rows=settings.sigrid_api_default_max_rows,
    )

    try:
        client.health_check()

        _section("Caso KO (el que no aparece)")
        _probe(client, schema, args.reside_ko, "KO / falla")

        if args.reside_ok is not None:
            _section("Caso OK (empleado normal que SI funciona)")
            _probe(client, schema, args.reside_ok, "OK / funciona")

        _section("Como leer esto")
        print("Mira para el caso KO cual de los dos JOIN recupera el nombre:")
        print("  - Si [JOIN ALT] (h.reside=con.ide) trae con_res con el nombre,")
        print("    el modelo correcto es: hmores.reside enlaza con con.ide, y")
        print("    el empleado (si existe) cuelga con emp.conide = con.ide.")
        print("  - Compara con el caso OK: si AMBOS casos resuelven bien por el")
        print("    JOIN ALT, podemos unificar el adapter a ese modelo y se")
        print("    arregla GAVIÑO sin romper a los demas.")
    finally:
        client.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
