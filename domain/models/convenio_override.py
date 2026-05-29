# domain/models/convenio_override.py
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Optional


@dataclass(frozen=True)
class ConvenioOverride:
    """
    Override puntual de convenio para un trabajador durante un intervalo.

    - dni:           DNI del trabajador (UPPER+strip). Puede estar vacio.
    - nombre:        Nombre completo tal como se ha leido del excel.
    - fecha_inicio:  inicio inclusivo del intervalo
    - fecha_fin:     fin inclusivo. None = sin fecha prevista de fin
                     (override aplica indefinidamente desde fecha_inicio).
    - convenio:      nombre del convenio a usar; debe existir en el YAML.
    - source_row:    fila origen del excel (1-indexed) para logs y trazabilidad.
    """
    dni: str
    nombre: str
    fecha_inicio: date
    fecha_fin: Optional[date]
    convenio: str
    source_row: int

    def applies_to_date(self, d: date) -> bool:
        if d < self.fecha_inicio:
            return False
        if self.fecha_fin is not None and d > self.fecha_fin:
            return False
        return True
