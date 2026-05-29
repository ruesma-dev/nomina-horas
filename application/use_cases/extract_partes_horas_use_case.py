# application/use_cases/extract_partes_horas_use_case.py
from __future__ import annotations

import logging

import pandas as pd

from domain.models.payroll_period import PayrollPeriod
from domain.ports.partes_horas_repository import PartesHorasRepository

log = logging.getLogger(__name__)


class ExtractPartesHorasUseCase:
    """
    Caso de uso: obtener los partes de trabajo (con tipo de hora, recurso y
    empleado) del periodo de nómina indicado.

    Toda la complejidad SQL/HTTP queda encapsulada en el adapter del puerto.
    """

    def __init__(self, *, repository: PartesHorasRepository) -> None:
        self._repository = repository

    def __call__(self, *, period: PayrollPeriod) -> pd.DataFrame:
        df = self._repository.fetch_partes_horas(period=period)
        log.info(
            "Partes obtenidos: %s filas para periodo %s -> %s",
            len(df),
            period.start_date.isoformat(),
            period.end_date_inclusive.isoformat(),
        )
        return df
