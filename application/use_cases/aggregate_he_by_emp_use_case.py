# application/use_cases/aggregate_he_by_emp_use_case.py
from __future__ import annotations

import logging
from typing import List

import pandas as pd

from domain.models.sigrid_worker_he import SigridWorkerHE
from utils.columns import resolve_column

log = logging.getLogger(__name__)


class AggregateHeByEmpUseCase:
    """
    Filtra `HORA EXTRA` (defensa en profundidad: ya viene filtrado por SQL)
    y agrupa por `conide` (= emp.ide) para producir una lista de
    SigridWorkerHE: TODOS los trabajadores Sigrid con horas extra en el
    periodo, independientemente de si tienen DNI o no.

    Esto es el "punto de partida robusto" pedido: la lista canonica de
    quien hizo HE. La conciliacion con plantillas Cegid vendra despues.
    """

    HORA_EXTRA_KEYWORD = "HORA EXTRA"

    def __call__(self, df_partes: pd.DataFrame) -> List[SigridWorkerHE]:
        if df_partes.empty:
            log.info("DataFrame de partes vacio; lista de trabajadores HE = [].")
            return []

        res_tipo_hora_col = resolve_column(df_partes, "res_tipo_hora")
        mask = (
            df_partes[res_tipo_hora_col]
            .astype(str)
            .str.contains(self.HORA_EXTRA_KEYWORD, case=False, na=False)
        )
        df = df_partes.loc[mask].copy()
        log.info(
            "Partes HE tras filtro defensivo: %s (de %s totales)",
            len(df), len(df_partes),
        )
        if df.empty:
            return []

        # Normalizar campos clave
        dni_col = resolve_column(df, "dni")
        can_col = resolve_column(df, "can")
        cod_col = resolve_column(df, "cod_tipo_hora", alternatives=["cod"])
        # emp_ref es la clave de agrupacion estable que calcula el adapter:
        #   - emp.ide   si el recurso tiene ficha de empleado
        #   - reside    si NO la tiene (recurso de mano de obra sin ficha;
        #               su nombre viene de con.res via COALESCE en el adapter)
        # Siempre esta informada y es unica por trabajador, asi que no hay
        # que tratar huerfanos por separado.
        emp_ref_col = resolve_column(df, "emp_ref")
        # tiene_ficha_emp distingue si el emp_ref es un emp.ide real o un reside
        ficha_col = resolve_column(df, "tiene_ficha_emp")

        df[dni_col] = df[dni_col].astype("string").fillna("").str.strip().str.upper()
        df[can_col] = pd.to_numeric(df[can_col], errors="coerce").fillna(0.0)
        df["_emp_key"] = pd.to_numeric(df[emp_ref_col], errors="coerce").astype("Int64")
        df["_tiene_ficha"] = pd.to_numeric(df[ficha_col], errors="coerce").fillna(0).astype(int)

        n_sin_ficha = int((df["_tiene_ficha"] == 0).drop_duplicates().sum()) if not df.empty else 0
        sin_ficha_keys = df.loc[df["_tiene_ficha"] == 0, "_emp_key"].nunique()
        if sin_ficha_keys:
            log.info(
                "%s trabajador(es) con HE SIN ficha de empleado (se identifican "
                "por su recurso/concepto y casaran por nombre).",
                sin_ficha_keys,
            )

        out: List[SigridWorkerHE] = []
        # Agrupar por la clave estable. dropna=False por defensa, aunque
        # emp_ref nunca deberia ser NaN.
        for emp_key, grp in df.groupby("_emp_key", dropna=False):
            if pd.isna(emp_key):
                # Defensa extrema: sin clave -> agrupar todo junto pero avisar
                log.warning("Partes HE sin emp_ref; agrupados como emp_ide=None.")
                out.append(self._to_worker(None, grp, dni_col, can_col, cod_col))
                continue
            tiene_ficha = int(grp["_tiene_ficha"].max()) == 1
            # emp_ide solo es "real" si tiene ficha; si no, lo dejamos None
            # (la reconciliacion casara por nombre) pero conservamos la clave
            # para no colapsar distintos recursos sin ficha entre si.
            emp_ide_val = int(emp_key) if tiene_ficha else None
            out.append(self._to_worker(
                emp_ide_val, grp, dni_col, can_col, cod_col,
                fallback_key=int(emp_key) if not tiene_ficha else None,
            ))

        log.info("Trabajadores Sigrid con HE: %s", len(out))
        return out

    # ------------------------------------------------------------------
    @staticmethod
    def _to_worker(
        emp_ide,
        grp: pd.DataFrame,
        dni_col: str,
        can_col: str,
        cod_col: str,
        fallback_key=None,
    ) -> SigridWorkerHE:
        # DNI / nombre: tomamos el primero no vacio dentro del grupo
        dni_series = grp[dni_col].astype(str)
        dni_vals = [d for d in dni_series.tolist() if d]
        dni = dni_vals[0] if dni_vals else ""

        nombre_series = grp["res_empleado"].astype(str)
        nombre_vals = [n for n in nombre_series.tolist() if n and n.lower() != "nan"]
        nombre = nombre_vals[0] if nombre_vals else ""

        tarseg_series = grp["tarseg"].astype(str)
        tarseg_vals = [t for t in tarseg_series.tolist() if t and t.lower() != "nan"]
        tarseg = tarseg_vals[0] if tarseg_vals else ""

        cans = grp[can_col].astype(float)
        total_can = float(cans.sum())
        total_pos = float(cans[cans > 0].sum())
        total_neg = float(cans[cans < 0].sum())
        num_partes = int(len(grp))

        by_cod: dict = {}
        for cod, sub in grp.groupby(cod_col, dropna=False):
            key = str(cod) if pd.notna(cod) else ""
            by_cod[key] = float(sub[can_col].sum())

        # reside_key: emp.ide si tiene ficha; si no, el fallback_key (reside).
        if emp_ide is not None:
            reside_key = int(emp_ide)
        elif fallback_key is not None:
            reside_key = int(fallback_key)
        else:
            reside_key = None

        return SigridWorkerHE(
            emp_ide=emp_ide,
            dni=dni,
            nombre_completo=nombre,
            tarseg=tarseg,
            total_can=total_can,
            total_positivas=total_pos,
            total_negativas=total_neg,
            num_partes=num_partes,
            reside_key=reside_key,
            by_cod=by_cod,
        )
