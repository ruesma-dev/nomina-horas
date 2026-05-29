# application/use_cases/fill_template_excel_use_case.py
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Tuple

from openpyxl import load_workbook
from openpyxl.worksheet.worksheet import Worksheet

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TemplateFillResult:
    output_path: Path
    matched_rows: int      # filas plantilla con match (DNI o nombre) y horas > 0 -> escritas
    skipped_zero: int      # filas con match pero horas == 0 -> NO se escriben
    skipped_no_match: int  # filas SIN match (incluye DNI/nombre que no se asignaron)


class FillTemplateExcelUseCase:
    """
    Rellena UNA plantilla Excel preservando formato. Las horas a escribir
    se reciben en `hours_by_template_row`, indexadas por (template_path, row_index).

    Esto desacopla la conciliacion (que ya se hizo aguas arriba) del fill:
    aqui ya sabemos exactamente que fila se escribe y con que horas.

    `clip_negatives` (default True): si el total laborable o festivo es < 0,
    lo subimos a 0 antes de escribir. El crudo se preserva en los Excels
    de detalle / resumen / reconciliacion para auditoria.
    """

    def __init__(self, *, clip_negatives: bool = True) -> None:
        self._clip_negatives = clip_negatives

    def __call__(
        self,
        *,
        template_path: Path,
        output_path: Path,
        hours_by_row: Dict[int, Tuple[float, float]],
        sheet_name: str = "",
        save: bool = True,
    ) -> TemplateFillResult:
        if not template_path.exists():
            raise FileNotFoundError(f"No existe la plantilla: {template_path}")

        wb = load_workbook(template_path)
        ws = self._select_sheet(wb, sheet_name)

        header_row, _col_nif, col_normal, col_festiva = self._find_header(ws)

        matched = 0
        skipped_zero = 0
        skipped_no_match = 0

        for r in range(header_row + 1, ws.max_row + 1):
            if r not in hours_by_row:
                # Solo contamos como "no match" filas que tengan algo en NIF
                # (es decir, filas de trabajador). Filas vacias se ignoran.
                nif_cell = ws.cell(row=r, column=_col_nif).value
                if nif_cell is not None and str(nif_cell).strip():
                    skipped_no_match += 1
                continue

            laborable, festivo = hours_by_row[r]
            if self._clip_negatives:
                if laborable < 0:
                    laborable = 0.0
                if festivo < 0:
                    festivo = 0.0

            # Si tras clip queda todo a cero -> no escribimos
            if (laborable or 0) <= 0 and (festivo or 0) <= 0:
                skipped_zero += 1
                continue

            ws.cell(row=r, column=col_normal).value = float(laborable)
            ws.cell(row=r, column=col_festiva).value = float(festivo)
            matched += 1

        if save:
            wb.save(output_path)

        return TemplateFillResult(
            output_path=output_path,
            matched_rows=matched,
            skipped_zero=skipped_zero,
            skipped_no_match=skipped_no_match,
        )

    # ------------------------------------------------------------------
    @staticmethod
    def _select_sheet(wb, sheet_name: str):
        if sheet_name:
            if sheet_name not in wb.sheetnames:
                raise KeyError(
                    f"Hoja '{sheet_name}' no existe. Hojas disponibles: {wb.sheetnames}"
                )
            return wb[sheet_name]
        return wb.active

    @staticmethod
    def _find_header(ws: Worksheet):
        target = {"NIF", "Num Hora Extra Normal", "Num Hora Extra Festiva"}
        max_scan = min(ws.max_row, 200)
        for r in range(1, max_scan + 1):
            row_vals: Dict[str, int] = {}
            for c in range(1, ws.max_column + 1):
                v = ws.cell(row=r, column=c).value
                if v is None:
                    continue
                row_vals[str(v).strip()] = c

            if target.issubset(row_vals.keys()):
                return (
                    r,
                    row_vals["NIF"],
                    row_vals["Num Hora Extra Normal"],
                    row_vals["Num Hora Extra Festiva"],
                )

        raise RuntimeError(
            "No se encontro cabecera con 'NIF', 'Num Hora Extra Normal' y "
            "'Num Hora Extra Festiva'."
        )
