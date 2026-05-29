# infrastructure/sigrid/sigrid_partes_horas_repository.py
from __future__ import annotations

import logging

import pandas as pd

from domain.models.payroll_period import PayrollPeriod
from domain.ports.partes_horas_repository import PartesHorasRepository
from infrastructure.sigrid.sigrid_api_client import SigridApiClient
from utils.sigrid_dates import sigrid_int_to_date

log = logging.getLogger(__name__)


class SigridApiPartesHorasRepository(PartesHorasRepository):
    """
    Adapter del puerto `PartesHorasRepository` contra sigrid-api.

    Resuelve, en una única consulta SQL Server, el join 4-tabla:
        hmores  (detalles de partes de trabajo)
          LEFT JOIN auxhor (tipos de horas)
          LEFT JOIN res    (recurso)
          LEFT JOIN emp    (empleado asociado al recurso)

    y devuelve un DataFrame con el contrato documentado en el puerto.

    Notas:
      - `hmores.fec` es Entero tipo fecha (YYYYMMDD), por eso el WHERE filtra
        con enteros: fec >= start_int AND fec < end_int_exclusive.
      - El servidor aplica una lista blanca de prefijos
        (`SELECT`, `WITH`) y bloquea cualquier otra sentencia: la query es
        un SELECT simple sin DDL/DML.
      - La clasificación final festivo/laborable se hace en Python, NO aquí,
        porque depende del calendario por convenio derivado del CCC del DNI
        (info que vive en los Excel de input).
    """

    def __init__(self, *, client: SigridApiClient, schema: str = "dbo") -> None:
        self._client = client
        # `schema` configurable por si en algún despliegue Sigrid no usa dbo.
        # En prod actual es dbo.
        self._schema = (schema or "dbo").strip()

    # ------------------------------------------------------------------
    # Puerto
    # ------------------------------------------------------------------
    def fetch_partes_horas(self, *, period: PayrollPeriod) -> pd.DataFrame:
        base_sql = self._build_sql()
        # Parámetros (en orden):
        #   1. fec_inicio (int YYYYMMDD)
        #   2. fec_exclusivo (int YYYYMMDD)
        #   3. patrón LIKE para auxhor.res (mayúsculas, UPPER en SQL)
        params = [period.start_int, period.end_int_exclusive, "%HORA EXTRA%"]
        log.info(
            "Consultando hmores+auxhor+res+emp (schema=%s) para fec in [%s, %s) "
            "con filtro UPPER(ah.res) LIKE '%%HORA EXTRA%%'",
            self._schema,
            period.start_int,
            period.end_int_exclusive,
        )
        df = self._client.read_sql_paginated(
            base_sql,
            parameters=params,
            order_by="h.ide",  # PK estable y única
            # page_size omitido a propósito: usa el default_max_rows del cliente
            # (configurable vía SIGRID_API_DEFAULT_MAX_ROWS en .env)
        )

        if df.empty:
            log.warning(
                "La query de partes devolvió 0 filas para el periodo solicitado."
            )
            return self._empty_canonical_df()

        df = self._normalize(df)
        return df

    # ------------------------------------------------------------------
    # SQL builder
    # ------------------------------------------------------------------
    def _build_sql(self) -> str:
        s = self._schema
        # Notas:
        #  - El JOIN se hace en SQL Server, no en pandas.
        #  - El filtro de HORA EXTRA va aquí para reducir el volumen de
        #    transferencia HTTP (de "todo hmores del periodo" a "solo HE").
        #    Se usa UPPER en la columna para inmunidad frente a collation
        #    case-sensitive, y se compara con un patrón que ya viene en
        #    mayúsculas como parámetro.
        #  - NO se incluye ORDER BY aquí: lo añade `read_sql_paginated`.
        #
        # Modelo de datos (verificado contra Sigrid Ruesma):
        #   hmores.reside -> res.ide                 (recurso)
        #   res.conide    -> emp.ide                 (ficha de empleado, si existe)
        #   res.ide       == con.ide                 (el recurso hereda del concepto;
        #                                             comparten ide)
        #
        # Hay recursos de mano de obra SIN ficha de empleado (res.conide = 0).
        # Para esos, emp.* sale NULL y su nombre legible vive en con.res
        # (el concepto cuyo ide coincide con el propio reside). Por eso:
        #   - LEFT JOIN con AS c ON h.reside = c.ide  recupera el concepto.
        #   - res_empleado = COALESCE(e.res, c.res)   usa empleado o, si no hay,
        #                                             el nombre del concepto.
        #   - emp_ref = COALESCE(NULLIF(r.conide,0), h.reside)
        #                                             clave de agrupacion estable:
        #                                             el emp.ide si tiene ficha, o
        #                                             el reside (unico por recurso)
        #                                             si no la tiene.
        # Los 76+ empleados con ficha NO cambian: e.res tiene valor y conide<>0,
        # asi que COALESCE/NULLIF devuelven exactamente lo de antes.
        return (
            f"SELECT "
            f"  h.ide      AS hmores_ide, "
            f"  h.fec      AS fec_int, "
            f"  h.can      AS can, "
            f"  h.tex      AS tex, "
            f"  h.horide   AS horide, "
            f"  h.reside   AS reside, "
            f"  h.obride   AS obride, "
            f"  ah.cod     AS cod_tipo_hora, "
            f"  ah.res     AS res_tipo_hora, "
            f"  ah.ext     AS ext_tipo_hora, "
            f"  r.conide   AS conide, "
            f"  COALESCE(NULLIF(r.conide, 0), h.reside) AS emp_ref, "
            f"  COALESCE(e.res, c.res) AS res_empleado, "
            f"  CASE WHEN e.ide IS NOT NULL THEN 1 ELSE 0 END AS tiene_ficha_emp, "
            f"  e.tarseg   AS tarseg, "
            f"  e.dni      AS dni "
            f"FROM {s}.hmores AS h "
            f"  LEFT JOIN {s}.auxhor AS ah ON h.horide = ah.ide "
            f"  LEFT JOIN {s}.res    AS r  ON h.reside = r.ide "
            f"  LEFT JOIN {s}.emp    AS e  ON r.conide = e.ide "
            f"  LEFT JOIN {s}.con    AS c  ON h.reside = c.ide "
            f"WHERE h.fec >= ? AND h.fec < ? "
            f"  AND UPPER(ah.res) LIKE ?"
        )

    # ------------------------------------------------------------------
    # Normalización a contrato del puerto
    # ------------------------------------------------------------------
    @staticmethod
    def _normalize(df: pd.DataFrame) -> pd.DataFrame:
        out = df.copy()

        # fec_int -> fec (datetime.date)
        if "fec_int" in out.columns:
            out["fec"] = out["fec_int"].apply(sigrid_int_to_date)
        else:
            out["fec"] = None

        # can -> float
        if "can" in out.columns:
            out["can"] = pd.to_numeric(out["can"], errors="coerce").fillna(0.0)

        # dni -> str trim upper
        if "dni" in out.columns:
            out["dni"] = (
                out["dni"]
                .astype("string")
                .fillna("")
                .str.strip()
                .str.upper()
            )

        # cadenas que pueden venir como None: garantizar str-friendly
        for col in ("cod_tipo_hora", "res_tipo_hora", "res_empleado", "tarseg", "tex"):
            if col in out.columns:
                out[col] = out[col].astype("string")

        # enteros nullable
        for col in ("hmores_ide", "horide", "reside", "obride", "conide",
                    "emp_ref", "ext_tipo_hora", "tiene_ficha_emp"):
            if col in out.columns:
                out[col] = pd.to_numeric(out[col], errors="coerce").astype("Int64")

        return out

    @staticmethod
    def _empty_canonical_df() -> pd.DataFrame:
        cols = [
            "hmores_ide", "fec_int", "fec", "can", "tex",
            "horide", "reside", "obride",
            "cod_tipo_hora", "res_tipo_hora", "ext_tipo_hora",
            "conide", "emp_ref", "res_empleado", "tiene_ficha_emp", "tarseg", "dni",
        ]
        return pd.DataFrame({c: pd.Series(dtype="object") for c in cols})
