# application/use_cases/filter_and_aggregate_horas_extra_use_case.py
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from typing import Dict

import pandas as pd

from application.services.convenio_calendar import ConvenioCalendar
from utils.columns import resolve_column

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class FilterAggregateResult:
    detail_df: pd.DataFrame
    grouped_df: pd.DataFrame


class FilterAndAggregateHorasExtraUseCase:
    """
    Filtra las filas cuyo tipo de hora contiene 'HORA EXTRA' (case-insensitive),
    clasifica cada fila como festiva o laborable según el convenio del DNI
    y agrega por (DNI, código tipo hora).

    Mantiene la lógica original: el bucket 'laborable' / 'festivo' es la
    suma de la columna `can` (horas) según corresponda.
    """

    HORA_EXTRA_KEYWORD = "HORA EXTRA"

    def __init__(self, *, calendar: ConvenioCalendar) -> None:
        self._calendar = calendar

    def __call__(
        self,
        df: pd.DataFrame,
        *,
        dni_to_convenio: Dict[str, str],
    ) -> FilterAggregateResult:
        if df.empty:
            log.info("DataFrame de partes vacío; nada que filtrar/agregar.")
            return FilterAggregateResult(detail_df=df, grouped_df=df)

        res_tipo_hora_col = resolve_column(df, "res_tipo_hora")
        mask = (
            df[res_tipo_hora_col]
            .astype(str)
            .str.contains(self.HORA_EXTRA_KEYWORD, case=False, na=False)
        )
        detail = df.loc[mask].copy()
        log.info(
            "Filas tras filtrar '%s': %s (de %s totales)",
            self.HORA_EXTRA_KEYWORD,
            len(detail),
            len(df),
        )

        if detail.empty:
            return FilterAggregateResult(detail_df=detail, grouped_df=detail.copy())

        fec_col = resolve_column(detail, "fec")
        can_col = resolve_column(detail, "can")
        dni_col = resolve_column(detail, "dni")
        cod_col = resolve_column(detail, "cod_tipo_hora", alternatives=["cod"])

        # normalización DNI
        detail[dni_col] = detail[dni_col].astype(str).str.strip().str.upper()

        # fec puede llegar como datetime, datetime.date o pd.NA
        # lo normalizamos a python date para la decisión festivo/laborable
        def _to_date(value: object) -> date | None:
            if value is None or (isinstance(value, float) and pd.isna(value)):
                return None
            if isinstance(value, date) and not isinstance(value, pd.Timestamp):
                return value
            ts = pd.to_datetime(value, errors="coerce")
            if pd.isna(ts):
                return None
            return ts.date()

        dates = [_to_date(v) for v in detail[fec_col].tolist()]
        dnis = detail[dni_col].tolist()

        def is_festivo_row(d: date | None, dni: str) -> bool:
            if d is None:
                return False
            convenio = dni_to_convenio.get(dni, self._calendar.default_convenio)
            return self._calendar.is_festivo_o_fin_semana(convenio, d)

        is_festivo_list = [is_festivo_row(d, dni) for d, dni in zip(dates, dnis)]
        is_festivo_series = pd.Series(is_festivo_list, index=detail.index)

        detail["festivo"] = detail[can_col].where(is_festivo_series, 0)
        detail["laborable"] = detail[can_col].where(~is_festivo_series, 0)

        grouped = (
            detail.groupby([dni_col, cod_col], dropna=False, as_index=False)
            .agg(
                res_empleado=("res_empleado", "first"),
                can=(can_col, "sum"),
                festivo=("festivo", "sum"),
                laborable=("laborable", "sum"),
            )
            .rename(columns={dni_col: "dni", cod_col: "cod"})
        )
        log.info(
            "Agrupado por DNI+cod_tipo_hora: %s filas resumen.",
            len(grouped),
        )

        return FilterAggregateResult(detail_df=detail, grouped_df=grouped)
