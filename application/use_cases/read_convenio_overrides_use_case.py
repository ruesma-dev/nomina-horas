# application/use_cases/read_convenio_overrides_use_case.py
from __future__ import annotations

import logging
from datetime import date, datetime
from pathlib import Path
from typing import List, Optional

from openpyxl import load_workbook
from openpyxl.worksheet.worksheet import Worksheet

from domain.models.convenio_override import ConvenioOverride

log = logging.getLogger(__name__)


# Variantes de cabecera aceptadas (case-insensitive, espacios tolerados).
_HEADER_VARIANTS = {
    "dni": ("DNI", "NIF", "N.I.F."),
    "nombre": ("Nombre", "Nombre Completo", "Trabajador"),
    "fecha_inicio": (
        "Fecha Inicio", "Fecha de Inicio", "Inicio", "Desde",
        "Fecha_Inicio", "fecha inicio",
    ),
    "fecha_fin": (
        "Fecha Fin", "Fecha de Fin", "Fin", "Hasta",
        "Fecha_Fin", "fecha fin",
    ),
    "convenio": ("Convenio", "Convenio Aplicable"),
}


class ReadConvenioOverridesUseCase:
    """
    Lee el Excel de overrides puntuales de convenio.

    - Si el fichero no existe, devuelve [] (los overrides son opcionales).
    - Cabecera flexible: se busca la primera fila que contiene a la vez
      una celda con DNI/NIF, una con Fecha Inicio y una con Convenio.
    - `fecha_fin` vacia se interpreta como "sin fecha prevista de fin".
    - Filas totalmente vacias se ignoran sin error.
    - Filas con datos pero incompletas (falta fecha_inicio o convenio) se
      loguean como warning y se descartan; el pipeline sigue.

    NO valida aqui que el `convenio` exista en el YAML; eso lo hace el
    resolver para no acoplar la lectura a la configuracion del calendar.
    """

    def __init__(self, *, overrides_path: Path) -> None:
        self._path = overrides_path

    def __call__(self) -> List[ConvenioOverride]:
        if not self._path.exists():
            log.info(
                "No existe fichero de overrides en %s; se omiten overrides.",
                self._path,
            )
            return []

        try:
            wb = load_workbook(self._path, data_only=True)
        except Exception as exc:  # noqa: BLE001
            log.error("No se ha podido abrir overrides %s: %s", self._path, exc)
            return []

        ws = wb.active
        header_row, mapping = self._find_headers(ws)
        if header_row is None:
            log.warning(
                "No se encontro cabecera valida en %s; se omiten overrides.",
                self._path,
            )
            return []

        required = {"dni", "nombre", "fecha_inicio", "fecha_fin", "convenio"}
        missing_required = {"fecha_inicio", "convenio"} - set(mapping.keys())
        if missing_required:
            log.warning(
                "Cabecera de overrides %s sin columnas obligatorias: %s. "
                "Se omiten overrides.",
                self._path, sorted(missing_required),
            )
            return []

        log.info(
            "Cabecera de overrides en fila %s: columnas %s",
            header_row, mapping,
        )

        out: List[ConvenioOverride] = []
        max_r = ws.max_row or header_row
        for r in range(header_row + 1, max_r + 1):
            row_vals = {
                field: ws.cell(row=r, column=col).value
                for field, col in mapping.items()
            }
            # Saltar filas totalmente vacias
            if all(v is None or (isinstance(v, str) and not v.strip())
                   for v in row_vals.values()):
                continue

            dni = self._norm_str(row_vals.get("dni"))
            nombre = self._norm_str(row_vals.get("nombre"))
            fecha_inicio = self._to_date(row_vals.get("fecha_inicio"))
            fecha_fin = self._to_date(row_vals.get("fecha_fin"))
            convenio = self._norm_str(row_vals.get("convenio"))

            # Validacion minima: tiene que tener fecha_inicio + convenio +
            # algun identificador (dni o nombre)
            problems = []
            if not (dni or nombre):
                problems.append("falta dni y nombre")
            if fecha_inicio is None:
                problems.append("fecha_inicio invalida o vacia")
            if not convenio:
                problems.append("convenio vacio")
            if fecha_fin is not None and fecha_inicio is not None and fecha_fin < fecha_inicio:
                problems.append(
                    f"fecha_fin {fecha_fin.isoformat()} anterior a "
                    f"fecha_inicio {fecha_inicio.isoformat()}"
                )

            if problems:
                log.warning(
                    "Fila %s de overrides ignorada: %s (valores=%r)",
                    r, "; ".join(problems), row_vals,
                )
                continue

            out.append(ConvenioOverride(
                dni=dni,
                nombre=nombre,
                fecha_inicio=fecha_inicio,
                fecha_fin=fecha_fin,
                convenio=convenio,
                source_row=r,
            ))

        log.info("Overrides leidos: %s", len(out))
        return out

    # ------------------------------------------------------------------
    @staticmethod
    def _find_headers(ws: Worksheet):
        max_scan = min(ws.max_row or 1, 50)
        for r in range(1, max_scan + 1):
            in_row = {}
            for c in range(1, ws.max_column + 1):
                v = ws.cell(row=r, column=c).value
                if v is None:
                    continue
                key = str(v).strip()
                if key:
                    in_row[key.casefold()] = c

            if not in_row:
                continue

            mapping = {}
            for field, variants in _HEADER_VARIANTS.items():
                for variant in variants:
                    if variant.casefold() in in_row:
                        mapping[field] = in_row[variant.casefold()]
                        break

            # Cabecera valida si tiene a la vez DNI/NIF, Fecha Inicio y Convenio
            if {"dni", "fecha_inicio", "convenio"}.issubset(mapping.keys()):
                return r, mapping

        return None, {}

    @staticmethod
    def _norm_str(value: object) -> str:
        if value is None:
            return ""
        s = str(value).strip()
        return s

    @staticmethod
    def _to_date(value: object) -> Optional[date]:
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        s = str(value).strip()
        if not s:
            return None
        # Probar varios formatos
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
            try:
                return datetime.strptime(s, fmt).date()
            except ValueError:
                continue
        log.warning("Fecha no parseable en overrides: %r", value)
        return None
