# domain/models/sigrid_worker_he.py
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Optional


@dataclass(frozen=True)
class SigridWorkerHE:
    """
    Agregado por empleado Sigrid de las horas extra del periodo.

    Las horas TODAVIA no estan clasificadas en festivo/laborable: eso
    depende del convenio, y el convenio se determina tras reconciliar.

    `total_can` = total_positivas + total_negativas (suma con signo).

    `emp_ide`:    emp.ide si el recurso tiene ficha de empleado; None si no.
    `reside_key`: clave estable de agrupacion = emp.ide (si tiene ficha) o
                  reside del recurso (si NO tiene ficha). SIEMPRE informado.
                  Sirve para volver a enlazar al trabajador con sus partes en
                  la clasificacion, incluso cuando no tiene emp_ide.
    """
    emp_ide: Optional[int]
    dni: str
    nombre_completo: str
    tarseg: str
    total_can: float
    total_positivas: float
    total_negativas: float
    num_partes: int
    reside_key: Optional[int] = None
    by_cod: Dict[str, float] = field(default_factory=dict)
