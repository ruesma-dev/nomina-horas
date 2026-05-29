# application/use_cases/read_template_rows_use_case.py
from __future__ import annotations

import logging
from pathlib import Path
from typing import List, Optional

from openpyxl import load_workbook
from openpyxl.worksheet.worksheet import Worksheet

from config.settings import Settings
from domain.models.template_row import TemplateRow

log = logging.getLogger(__name__)


# Posibles cabeceras para cada campo, en orden de preferencia.
# Se hace match case-insensitive y tolerando espacios.
_HEADER_VARIANTS = {
    "nif": ("NIF", "DNI", "N.I.F.", "NIF/CIF"),
    "apellido1": (
        "Apellido 1", "APELLIDO 1", "Primer Apellido", "1er Apellido",
        "Apellido1", "1. Apellido",
    ),
    "apellido2": (
        "Apellido 2", "APELLIDO 2", "Segundo Apellido", "2º Apellido",
        "2o Apellido", "Apellido2", "2. Apellido",
    ),
    # Si solo hay UNA columna "Apellidos" (compuesta), la detectamos aparte
    "apellidos_combined": ("Apellidos", "APELLIDOS"),
    "nombre": ("Nombre", "NOMBRE", "Nombre de pila"),
}


class ReadTemplateRowsUseCase:
    """
    Recorre todas las plantillas Cegid del input_dir y devuelve una lista
    plana de TemplateRow (una entrada por cada fila de cada plantilla).

    Tolera:
      - Cabeceras con caja distinta y/o espacios extra
      - Plantillas con columnas separadas Apellido 1 / Apellido 2 / Nombre
      - Plantillas con columna combinada "Apellidos" (se hace split por
        el primer espacio: primera palabra -> apellido1, resto -> apellido2)
      - Plantillas SIN columnas de nombre (match por nombre desactivado
        para esas filas; solo DNI)

    Si en una plantilla no se encuentra ni la cabecera ni la columna NIF,
    la plantilla se ignora (con warning).
    """

    def __init__(self, *, settings: Settings) -> None:
        self._settings = settings

    def __call__(self) -> List[TemplateRow]:
        tpl_cfg = self._settings.nominas_config.templates or {}
        input_dir = Path(str(tpl_cfg.get("input_dir", "input")))
        pattern = str(tpl_cfg.get("pattern", "*.xlsx"))
        sheet_name = str(tpl_cfg.get("sheet", "") or "")

        templates = sorted(input_dir.glob(pattern))
        # Excluir el fichero de overrides si esta dentro del mismo dir.
        # Comparamos por resolved() para evitar discrepancias.
        try:
            overrides_resolved = Path(self._settings.overrides_path).resolve()
        except Exception:  # noqa: BLE001
            overrides_resolved = None
        if overrides_resolved is not None:
            templates = [
                p for p in templates
                if p.resolve() != overrides_resolved
            ]

        if not templates:
            raise FileNotFoundError(
                f"No se encontraron excels en {input_dir} con patron '{pattern}' "
                f"(excluyendo {self._settings.overrides_path})"
            )

        out: List[TemplateRow] = []
        for path in templates:
            rows = self._read_one_template(path, sheet_name)
            out.extend(rows)
        log.info("Filas de plantilla leidas: %s (sobre %s plantillas)", len(out), len(templates))
        return out

    # ------------------------------------------------------------------
    def _read_one_template(self, path: Path, sheet_name: str) -> List[TemplateRow]:
        wb = load_workbook(path, data_only=True)
        ws = (
            wb[sheet_name]
            if sheet_name and sheet_name in wb.sheetnames
            else wb.active
        )
        actual_sheet = ws.title

        header_row, header_idx_by_field = self._find_headers(ws)
        if header_row is None or "nif" not in header_idx_by_field:
            log.warning(
                "No se encontro cabecera NIF en %s; plantilla ignorada para reconciliacion.",
                path.name,
            )
            return []

        # Cabeceras encontradas
        log.info(
            "Plantilla %s: cabecera fila %s, columnas: %s",
            path.name, header_row,
            {k: v for k, v in header_idx_by_field.items()},
        )

        # Calcular si la plantilla aporta nombres para el match
        has_separate = "apellido1" in header_idx_by_field
        has_combined = "apellidos_combined" in header_idx_by_field
        if not has_separate and not has_combined:
            log.warning(
                "Plantilla %s: SIN columnas de apellidos. El match por nombre "
                "no se podra usar para sus filas; solo DNI.",
                path.name,
            )

        rows: List[TemplateRow] = []
        for r in range(header_row + 1, ws.max_row + 1):
            nif_raw = ws.cell(row=r, column=header_idx_by_field["nif"]).value
            nif = self._norm_simple(nif_raw)

            # CCC desde columna B (segundo segmento entre '#')
            code_b = ws.cell(row=r, column=2).value
            ccc = self._extract_ccc(code_b)

            apellido1, apellido2 = self._extract_apellidos(
                ws, r, header_idx_by_field,
                has_separate=has_separate,
                has_combined=has_combined,
            )

            nombre_idx = header_idx_by_field.get("nombre")
            nombre = self._norm_simple(ws.cell(row=r, column=nombre_idx).value) if nombre_idx else ""

            # Solo nos interesan filas con AL MENOS algo identificable
            if not nif and not apellido1 and not apellido2 and not nombre:
                continue

            rows.append(TemplateRow(
                template_path=path,
                sheet_name=actual_sheet,
                row_index=r,
                nif=nif,
                apellido1=apellido1,
                apellido2=apellido2,
                nombre=nombre,
                ccc=ccc,
            ))

        log.info("  -> filas utiles: %s", len(rows))
        return rows

    # ------------------------------------------------------------------
    def _find_headers(self, ws: Worksheet):
        """
        Busca la fila cabecera (la que contiene NIF). Devuelve (row_idx, mapping).
        `mapping` es {campo: col_idx} con los campos encontrados.

        El campo "apellidos_combined" se mapea solo si NO se encuentra
        "apellido1" como columna separada.
        """
        max_scan = min(ws.max_row, 200)
        for r in range(1, max_scan + 1):
            cells_in_row = {}
            for c in range(1, ws.max_column + 1):
                v = ws.cell(row=r, column=c).value
                if v is None:
                    continue
                key = str(v).strip()
                if key:
                    cells_in_row[key.casefold()] = c

            if not cells_in_row:
                continue

            mapping: dict = {}
            for field, variants in _HEADER_VARIANTS.items():
                for variant in variants:
                    if variant.casefold() in cells_in_row:
                        mapping[field] = cells_in_row[variant.casefold()]
                        break

            if "nif" in mapping:
                # Si tenemos apellido1, omitimos apellidos_combined
                if "apellido1" in mapping and "apellidos_combined" in mapping:
                    mapping.pop("apellidos_combined")
                return r, mapping

        return None, {}

    @staticmethod
    def _extract_apellidos(
        ws: Worksheet,
        r: int,
        headers: dict,
        *,
        has_separate: bool,
        has_combined: bool,
    ):
        if has_separate:
            a1 = ReadTemplateRowsUseCase._norm_simple(
                ws.cell(row=r, column=headers["apellido1"]).value
            )
            a2 = ""
            if "apellido2" in headers:
                a2 = ReadTemplateRowsUseCase._norm_simple(
                    ws.cell(row=r, column=headers["apellido2"]).value
                )
            return a1, a2
        if has_combined:
            combined = ReadTemplateRowsUseCase._norm_simple(
                ws.cell(row=r, column=headers["apellidos_combined"]).value
            )
            if not combined:
                return "", ""
            # split por el primer whitespace: 1ra palabra -> a1, resto -> a2
            parts = combined.split(maxsplit=1)
            if len(parts) == 1:
                return parts[0], ""
            return parts[0], parts[1]
        return "", ""

    @staticmethod
    def _extract_ccc(value: object) -> str:
        if value is None:
            return ""
        s = str(value).strip()
        if "#" not in s:
            return ""
        parts = s.split("#")
        if len(parts) < 2:
            return ""
        return parts[1].strip()

    @staticmethod
    def _norm_simple(value: object) -> str:
        if value is None:
            return ""
        s = str(value).strip().upper()
        return s
