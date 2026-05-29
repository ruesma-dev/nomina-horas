# domain/models/template_row.py
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class TemplateRow:
    """
    Una fila de una plantilla Cegid, ya parseada.

    Campos con caja/espacios normalizados:
      - nif:        normalizado strip+upper; "" si no hay
      - apellido1:  strip+upper (sin normalizar tildes); "" si no hay
      - apellido2:  idem; "" si no hay
      - nombre:     idem; "" si no hay
      - ccc:        extraido de la columna B (segundo segmento entre '#')

    Para el match por nombre se aplica adicionalmente normalize_for_match()
    en el reconciliador (no en este modelo); aqui guardamos los strings
    originales para poder mostrarlos en logs y Excels.
    """
    template_path: Path
    sheet_name: str
    row_index: int
    nif: str
    apellido1: str
    apellido2: str
    nombre: str
    ccc: str

    @property
    def has_name_parts(self) -> bool:
        """True si tenemos al menos UN token de nombre para intentar match."""
        return bool(self.apellido1 or self.apellido2 or self.nombre)

    @property
    def display_name(self) -> str:
        """Nombre legible para logs y Excels."""
        parts = [self.apellido1, self.apellido2, self.nombre]
        return " ".join(p for p in parts if p) or "(sin nombre)"
