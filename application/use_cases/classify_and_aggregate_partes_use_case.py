# application/use_cases/classify_and_aggregate_partes_use_case.py
from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Dict, List, Optional, Tuple

import pandas as pd

from application.services.convenio_calendar import ConvenioCalendar
from domain.models.resolved_override import ResolvedOverride
from utils.columns import resolve_column

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ClassifyAggregateResult:
    detail_df: pd.DataFrame
    grouped_df: pd.DataFrame
    # numero de partes a las que se les aplico un override de convenio
    overridden_parts: int


class ClassifyAndAggregatePartesUseCase:
    """
    Para cada parte de HE, decide si la hora cuenta como FESTIVO o LABORABLE.

    Orden de prioridad para elegir convenio:
      1) Si el `emp_ide` de la parte tiene algun ResolvedOverride que
         aplique a la `fec` de la parte -> se usa el convenio del override.
      2) Si no, se usa `emp_to_convenio[emp_ide]` (derivado del CCC de
         su plantilla Cegid via reconciliacion).
      3) Si no esta en el mapa -> convenio default del calendario.

    El `detail_df` resultante incluye dos columnas extra para auditar:
      - `convenio_aplicado`: nombre del convenio elegido para esa fila
      - `convenio_source`:   'override' | 'plantilla' | 'default'

    Agrupa por (emp_ide, cod_tipo_hora).
    """

    HORA_EXTRA_KEYWORD = "HORA EXTRA"

    def __init__(self, *, calendar: ConvenioCalendar) -> None:
        self._calendar = calendar

    def __call__(
        self,
        df_partes: pd.DataFrame,
        *,
        emp_to_convenio: Dict[int, str],
        overrides: Optional[List[ResolvedOverride]] = None,
    ) -> ClassifyAggregateResult:
        if df_partes.empty:
            return ClassifyAggregateResult(
                detail_df=df_partes, grouped_df=df_partes, overridden_parts=0,
            )

        res_tipo_hora_col = resolve_column(df_partes, "res_tipo_hora")
        mask = (
            df_partes[res_tipo_hora_col]
            .astype(str)
            .str.contains(self.HORA_EXTRA_KEYWORD, case=False, na=False)
        )
        df = df_partes.loc[mask].copy()
        if df.empty:
            return ClassifyAggregateResult(
                detail_df=df, grouped_df=df.copy(), overridden_parts=0,
            )

        fec_col = resolve_column(df, "fec")
        can_col = resolve_column(df, "can")
        dni_col = resolve_column(df, "dni")
        # emp_ref: clave estable (emp.ide o reside). Sustituye a conide para
        # agrupar y para buscar convenio/overrides, de modo que los recursos
        # sin ficha de empleado (conide=0) no colapsen todos juntos.
        emp_ref_col = resolve_column(df, "emp_ref")
        cod_col = resolve_column(df, "cod_tipo_hora", alternatives=["cod"])

        df[dni_col] = df[dni_col].astype("string").fillna("").str.strip().str.upper()
        df[can_col] = pd.to_numeric(df[can_col], errors="coerce").fillna(0.0)

        # Indexar overrides por emp_ide para acceso O(1) por parte.
        # Nota: para overrides, emp_ide proviene de ResolvedOverride, que se
        # resuelve contra SigridWorkerHE.emp_ide. Para trabajadores sin ficha
        # ese emp_ide es None y se usa reside_key; el resolver de overrides
        # debe haber guardado el reside_key como clave (ver resolve_*).
        overrides_by_emp: Dict[int, List[ResolvedOverride]] = defaultdict(list)
        for ro in overrides or []:
            overrides_by_emp[ro.emp_ide].append(ro)

        def _to_date(v) -> Optional[date]:
            if v is None or (isinstance(v, float) and pd.isna(v)):
                return None
            if isinstance(v, date) and not isinstance(v, pd.Timestamp):
                return v
            ts = pd.to_datetime(v, errors="coerce")
            if pd.isna(ts):
                return None
            return ts.date()

        dates = [_to_date(v) for v in df[fec_col].tolist()]
        emp_refs = df[emp_ref_col].tolist()

        default_conv = self._calendar.default_convenio
        is_festivo_flags: List[bool] = []
        convenio_applied: List[str] = []
        convenio_source: List[str] = []
        overridden_count = 0

        for d, ref in zip(dates, emp_refs):
            if d is None:
                is_festivo_flags.append(False)
                convenio_applied.append("")
                convenio_source.append("")
                continue

            try:
                emp_ide = int(ref) if ref is not None and not pd.isna(ref) else None
            except (TypeError, ValueError):
                emp_ide = None

            convenio, source = self._resolve_convenio(
                emp_ide=emp_ide,
                fecha=d,
                overrides_by_emp=overrides_by_emp,
                emp_to_convenio=emp_to_convenio,
                default_convenio=default_conv,
            )
            if source == "override":
                overridden_count += 1
            convenio_applied.append(convenio)
            convenio_source.append(source)
            is_festivo_flags.append(
                self._calendar.is_festivo_o_fin_semana(convenio, d)
            )

        is_fest = pd.Series(is_festivo_flags, index=df.index)
        df["festivo"] = df[can_col].where(is_fest, 0)
        df["laborable"] = df[can_col].where(~is_fest, 0)
        df["convenio_aplicado"] = convenio_applied
        df["convenio_source"] = convenio_source

        grouped = (
            df.groupby([emp_ref_col, cod_col], dropna=False, as_index=False)
            .agg(
                dni=(dni_col, "first"),
                res_empleado=("res_empleado", "first"),
                tarseg=("tarseg", "first"),
                can=(can_col, "sum"),
                festivo=("festivo", "sum"),
                laborable=("laborable", "sum"),
                num_partes=(can_col, "size"),
            )
            .rename(columns={emp_ref_col: "emp_ide", cod_col: "cod"})
        )

        log.info(
            "Clasificacion: %s filas detalle; %s lineas resumen (emp x cod); "
            "%s partes con convenio overrideado.",
            len(df), len(grouped), overridden_count,
        )
        return ClassifyAggregateResult(
            detail_df=df,
            grouped_df=grouped,
            overridden_parts=overridden_count,
        )

    # ------------------------------------------------------------------
    @staticmethod
    def _resolve_convenio(
        *,
        emp_ide: Optional[int],
        fecha: date,
        overrides_by_emp: Dict[int, List[ResolvedOverride]],
        emp_to_convenio: Dict[int, str],
        default_convenio: str,
    ) -> Tuple[str, str]:
        """
        Devuelve (convenio, source) donde source es uno de:
          - 'override'  : aplico un ResolvedOverride
          - 'plantilla' : aplico el mapa emp_to_convenio (CCC plantilla)
          - 'default'   : fallback al default del calendario
        """
        if emp_ide is None:
            return default_convenio, "default"

        ovs = overrides_by_emp.get(emp_ide, [])
        for ro in ovs:
            if ro.override.applies_to_date(fecha):
                return ro.override.convenio, "override"

        if emp_ide in emp_to_convenio:
            return emp_to_convenio[emp_ide], "plantilla"

        return default_convenio, "default"
