# utils/sigrid_dates.py
from __future__ import annotations

from datetime import date
from typing import Optional


def date_to_sigrid_int(d: date) -> int:
    """
    Convierte un `datetime.date` en el entero YYYYMMDD que usa Sigrid en los
    campos declarados como 'Entero tipo fecha' (p.ej. hmores.fec).
    """
    return d.year * 10_000 + d.month * 100 + d.day


def sigrid_int_to_date(value: object) -> Optional[date]:
    """
    Convierte un entero YYYYMMDD (típicamente 8 dígitos) a `datetime.date`.

    Reglas:
      - None / "" / 0 → None
      - valores no parseables o fuera de rango → None
      - tolera floats (las queries vía JSON pueden devolver 20260515.0)
      - tolera strings numéricos
      - tolera ya ser un `date` o `datetime` (pasa-through)
    """
    if value is None:
        return None

    # Si ya es un date (no datetime)
    if isinstance(value, date) and value.__class__.__name__ == "date":
        return value

    # Si es datetime, tomar la parte fecha
    if hasattr(value, "date") and callable(getattr(value, "date")):
        try:
            return value.date()  # type: ignore[no-any-return]
        except TypeError:
            pass

    # Strings -> intentar int
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            value = int(float(s))
        except (TypeError, ValueError):
            return None

    # Floats -> int
    if isinstance(value, float):
        try:
            value = int(value)
        except (TypeError, ValueError, OverflowError):
            return None

    if not isinstance(value, int):
        return None

    if value <= 0:
        return None

    # Parseo YYYYMMDD
    y = value // 10_000
    m = (value // 100) % 100
    d = value % 100

    if y < 1900 or y > 2999:
        return None
    if m < 1 or m > 12:
        return None
    if d < 1 or d > 31:
        return None

    try:
        return date(y, m, d)
    except ValueError:
        return None
