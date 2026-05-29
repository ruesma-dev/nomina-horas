# application/use_cases/fill_templates_batch_use_case.py
from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Tuple

import pandas as pd

from application.use_cases.fill_template_excel_use_case import (
    FillTemplateExcelUseCase,
    TemplateFillResult,
)
from config.settings import Settings
from domain.models.reconciliation_result import ReconciliationResult

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class BatchFillResult:
    outputs: List[TemplateFillResult]
    skipped_templates: List[Path]


class FillTemplatesBatchUseCase:
    """
    Recorre las plantillas Cegid del input_dir y rellena las filas que
    tienen match en la reconciliacion.

    A diferencia de la version anterior (que matcheaba por DNI dentro del
    fill), aqui el match YA esta resuelto: solo escribimos lo que el
    reconciliador decidio.

    Una plantilla se OMITE (no se escribe a output/) si ninguna de sus
    filas reconciliadas tiene horas > 0. Esto preserva la regla original.
    """

    def __init__(self, *, settings: Settings, fill_uc: FillTemplateExcelUseCase) -> None:
        self._settings = settings
        self._fill_uc = fill_uc

    def __call__(
        self,
        *,
        grouped_df: pd.DataFrame,
        reconciliation: ReconciliationResult,
    ) -> BatchFillResult:
        tpl_cfg = self._settings.nominas_config.templates or {}
        input_dir = Path(str(tpl_cfg.get("input_dir", "input")))
        pattern = str(tpl_cfg.get("pattern", "*.xlsx"))
        sheet_name = str(tpl_cfg.get("sheet", "") or "")

        if not input_dir.exists():
            raise FileNotFoundError(f"No existe input_dir de plantillas: {input_dir}")

        templates = sorted(input_dir.glob(pattern))
        # Excluir el fichero de overrides si esta en el mismo dir
        try:
            overrides_resolved = Path(self._settings.overrides_path).resolve()
        except Exception:  # noqa: BLE001
            overrides_resolved = None
        if overrides_resolved is not None:
            templates = [t for t in templates if t.resolve() != overrides_resolved]

        if not templates:
            raise FileNotFoundError(
                f"No se encontraron plantillas en {input_dir} con patron '{pattern}'"
            )

        out_dir = self._settings.output_templates_dir()

        # reside_key -> (laborable_total, festivo_total) sobre todos los cod.
        # grouped_df.emp_ide contiene el emp_ref (emp.ide o reside), que es
        # justamente el reside_key del SigridWorkerHE. Asi enlazan los que
        # tienen ficha y los que no.
        hours_by_key = self._emp_to_hours(grouped_df)

        # template_path -> {row_index: (laborable, festivo)}
        rows_by_template: Dict[Path, Dict[int, Tuple[float, float]]] = defaultdict(dict)
        for m in reconciliation.matches:
            key = m.sigrid_worker.reside_key
            hours = hours_by_key.get(key, (0.0, 0.0)) if key is not None else (0.0, 0.0)
            tpl = m.template_row
            rows_by_template[tpl.template_path][tpl.row_index] = hours

        outputs: List[TemplateFillResult] = []
        skipped: List[Path] = []

        for tpl in templates:
            row_map = rows_by_template.get(tpl, {})

            if not row_map:
                skipped.append(tpl)
                log.info("Plantilla omitida (sin filas matcheadas): %s", tpl.name)
                continue

            # Comprobamos si hay alguna fila con horas > 0 (regla original)
            any_positive = any(
                (l or 0) > 0 or (f or 0) > 0 for l, f in row_map.values()
            )
            if not any_positive:
                skipped.append(tpl)
                log.info(
                    "Plantilla omitida (matches existentes pero todas con horas <= 0): %s",
                    tpl.name,
                )
                continue

            output_path = out_dir / tpl.name
            res = self._fill_uc(
                template_path=tpl,
                output_path=output_path,
                hours_by_row=row_map,
                sheet_name=sheet_name,
                save=True,
            )
            outputs.append(res)
            log.info(
                "Plantilla generada: %s -> %s | escritas=%s | "
                "skip_cero=%s | skip_sin_match=%s",
                tpl.name, output_path.name,
                res.matched_rows, res.skipped_zero, res.skipped_no_match,
            )

        return BatchFillResult(outputs=outputs, skipped_templates=skipped)

    # ------------------------------------------------------------------
    @staticmethod
    def _emp_to_hours(grouped_df: pd.DataFrame) -> Dict[int, Tuple[float, float]]:
        """
        Suma laborable/festivo por emp_ide a traves de todos los cod_tipo_hora.
        """
        if grouped_df.empty:
            return {}
        required = {"emp_ide", "laborable", "festivo"}
        missing = required - set(grouped_df.columns)
        if missing:
            raise KeyError(
                f"grouped_df necesita columnas {sorted(required)}; faltan {sorted(missing)}"
            )
        df = grouped_df.copy()
        df = df.dropna(subset=["emp_ide"])
        df["emp_ide"] = df["emp_ide"].astype("Int64")
        agg = (
            df.groupby("emp_ide", as_index=False)[["laborable", "festivo"]]
              .sum()
        )
        out: Dict[int, Tuple[float, float]] = {}
        for _, row in agg.iterrows():
            out[int(row["emp_ide"])] = (
                float(row["laborable"]),
                float(row["festivo"]),
            )
        return out
