# domain/models/payroll_period.py
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from utils.sigrid_dates import date_to_sigrid_int


@dataclass(frozen=True)
class PayrollPeriod:
    """
    Periodo de nómina con criterio 16->15.

    Para una nómina pagada en el mes M del año Y, el periodo de partes de
    trabajo abarca:
        start_date           = día 16 del mes anterior (o 16 dic del año anterior si M=1)
        end_date_inclusive   = día 15 del mes M del año Y
        end_date_exclusive   = día 16 del mes M del año Y

    Las queries sobre Sigrid (donde `fec` es entero YYYYMMDD) deben usar:
        WHERE fec >= start_int AND fec < end_exclusive_int
    """

    pay_year: int
    pay_month: int
    start_date: date
    end_date_inclusive: date

    @classmethod
    def from_year_month(cls, *, year: int, month: int) -> "PayrollPeriod":
        if not 1 <= month <= 12:
            raise ValueError(f"month inválido: {month}. Debe estar entre 1 y 12.")
        if year < 1900 or year > 2999:
            raise ValueError(f"year inválido: {year}.")

        # inicio: 16 del mes anterior
        if month == 1:
            start = date(year - 1, 12, 16)
        else:
            start = date(year, month - 1, 16)

        # fin inclusivo: 15 del mes de pago
        end_inclusive = date(year, month, 15)

        return cls(
            pay_year=year,
            pay_month=month,
            start_date=start,
            end_date_inclusive=end_inclusive,
        )

    @property
    def end_date_exclusive(self) -> date:
        return self.end_date_inclusive + timedelta(days=1)

    @property
    def start_int(self) -> int:
        """YYYYMMDD del primer día del periodo (inclusive)."""
        return date_to_sigrid_int(self.start_date)

    @property
    def end_int_exclusive(self) -> int:
        """YYYYMMDD del día siguiente al último del periodo (exclusivo)."""
        return date_to_sigrid_int(self.end_date_exclusive)
