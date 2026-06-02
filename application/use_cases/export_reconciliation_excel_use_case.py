# application/use_cases/export_reconciliation_excel_use_case.py
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import pandas as pd

from config.settings import Settings
from domain.models.reconciliation_result import ReconciliationResult
from domain.models.resolved_override import OverrideResolution

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReconciliationExcelResult:
    output_path: Path


class ExportReconciliationExcelUseCase:
    """
    Genera el Excel de reconciliacion en `output/`. Hojas:

      1) matches_dni            - filas Cegid resueltas por DNI exacto
      2) matches_nombre         - filas Cegid resueltas por match de nombre
      3) sin_match_sigrid       - trabajadores Sigrid con HE no asignados a
                                  ninguna fila Cegid (HE sin destino)
      4) sin_match_template     - filas Cegid que no encontraron Sigrid
      5) ambiguos               - filas Cegid con 2+ candidatos por nombre
      6) overrides_resueltos    - overrides de convenio vinculados a un emp_ide
      7) overrides_anomalias    - overrides sin vincular o con convenio invalido
    """

    def __init__(self, *, settings: Settings) -> None:
        self._settings = settings

    def __call__(
        self,
        result: ReconciliationResult,
        override_resolution: Optional[OverrideResolution] = None,
    ) -> ReconciliationExcelResult:
        path = self._settings.output_path_reconciliacion()

        df_dni = self._matches_df(result, only_type="dni")
        df_nombre = self._matches_df(result, only_type="nombre")
        df_sin_sigrid = self._sin_match_sigrid_df(result)
        df_sin_tpl = self._sin_match_tpl_df(result.unmatched_template_rows)
        df_ambig = self._sin_match_tpl_df(result.ambiguous_template_rows)
        df_ov_ok = self._overrides_ok_df(override_resolution)
        df_ov_anom = self._overrides_anomalias_df(override_resolution)

        log.info(
            "Escribiendo Excel de reconciliacion: %s  (dni=%s, nombre=%s, "
            "sin_match_sigrid=%s, sin_match_tpl=%s, ambiguos=%s, "
            "overrides_ok=%s, overrides_anom=%s)",
            path,
            len(df_dni), len(df_nombre),
            len(df_sin_sigrid), len(df_sin_tpl), len(df_ambig),
            len(df_ov_ok), len(df_ov_anom),
        )

        with pd.ExcelWriter(path, engine="openpyxl") as w:
            df_dni.to_excel(w, sheet_name="matches_dni", index=False)
            df_nombre.to_excel(w, sheet_name="matches_nombre", index=False)
            df_sin_sigrid.to_excel(w, sheet_name="sin_match_sigrid", index=False)
            df_sin_tpl.to_excel(w, sheet_name="sin_match_template", index=False)
            df_ambig.to_excel(w, sheet_name="ambiguos", index=False)
            df_ov_ok.to_excel(w, sheet_name="overrides_resueltos", index=False)
            df_ov_anom.to_excel(w, sheet_name="overrides_anomalias", index=False)

        return ReconciliationExcelResult(output_path=path)

    # ------------------------------------------------------------------
    @staticmethod
    def _matches_df(result: ReconciliationResult, *, only_type: str) -> pd.DataFrame:
        rows = []
        for m in result.matches:
            if m.match_type != only_type:
                continue
            tpl = m.template_row
            sig = m.sigrid_worker
            # Clave estable: emp.ide si tiene ficha; reside_key si no.
            # Asi el enrichment downstream (que cruza por sigrid_emp_ide con
            # grouped_df.emp_ide=emp_ref=reside_key) siempre encuentra al
            # trabajador, tenga o no ficha de empleado.
            sigrid_key = sig.emp_ide if sig.emp_ide is not None else sig.reside_key
            rows.append({
                "template_path": str(tpl.template_path),
                "template_sheet": tpl.sheet_name,
                "template_row": tpl.row_index,
                "template_nif": tpl.nif,
                "template_apellido1": tpl.apellido1,
                "template_apellido2": tpl.apellido2,
                "template_nombre": tpl.nombre,
                "template_ccc": tpl.ccc,
                "sigrid_emp_ide": sigrid_key,
                "sigrid_dni": sig.dni,
                "sigrid_nombre_completo": sig.nombre_completo,
                "sigrid_total_positivas": sig.total_positivas,
                "sigrid_total_negativas": sig.total_negativas,
                "sigrid_num_partes": sig.num_partes,
                "rationale": m.rationale,
            })
        return pd.DataFrame(rows)

    @staticmethod
    def _sin_match_sigrid_df(result: ReconciliationResult) -> pd.DataFrame:
        rows = []
        for w in result.unmatched_sigrid_workers:
            rows.append({
                "emp_ide": w.emp_ide,
                "dni": w.dni,
                "nombre_completo": w.nombre_completo,
                "tarseg": w.tarseg,
                "total_can": w.total_can,
                "total_positivas": w.total_positivas,
                "total_negativas": w.total_negativas,
                "num_partes": w.num_partes,
                "by_cod": ", ".join(f"{k}:{v:g}" for k, v in sorted(w.by_cod.items())),
            })
        df = pd.DataFrame(rows)
        if not df.empty:
            df = df.sort_values("total_positivas", ascending=False, ignore_index=True)
        return df

    @staticmethod
    def _sin_match_tpl_df(rows_list) -> pd.DataFrame:
        rows = []
        for r in rows_list:
            rows.append({
                "template_path": str(r.template_path),
                "template_sheet": r.sheet_name,
                "template_row": r.row_index,
                "nif": r.nif,
                "apellido1": r.apellido1,
                "apellido2": r.apellido2,
                "nombre": r.nombre,
                "ccc": r.ccc,
            })
        return pd.DataFrame(rows)

    @staticmethod
    def _overrides_ok_df(res: Optional[OverrideResolution]) -> pd.DataFrame:
        if res is None:
            return pd.DataFrame()
        rows = []
        for ro in res.resolved:
            ov = ro.override
            rows.append({
                "source_row": ov.source_row,
                "match_type": ro.match_type,
                "override_dni": ov.dni,
                "override_nombre": ov.nombre,
                "fecha_inicio": ov.fecha_inicio.isoformat(),
                "fecha_fin": ov.fecha_fin.isoformat() if ov.fecha_fin else "(sin fin)",
                "convenio": ov.convenio,
                "emp_ide": ro.emp_ide,
                "rationale": ro.rationale,
            })
        return pd.DataFrame(rows)

    @staticmethod
    def _overrides_anomalias_df(res: Optional[OverrideResolution]) -> pd.DataFrame:
        if res is None:
            return pd.DataFrame()
        rows = []
        for ov in res.unresolved:
            rows.append({
                "tipo_anomalia": "sin_resolver",
                "source_row": ov.source_row,
                "dni": ov.dni,
                "nombre": ov.nombre,
                "fecha_inicio": ov.fecha_inicio.isoformat(),
                "fecha_fin": ov.fecha_fin.isoformat() if ov.fecha_fin else "(sin fin)",
                "convenio": ov.convenio,
                "motivo": "No se ha podido vincular a ningun emp_ide Sigrid",
            })
        for ov in res.invalid_convenio:
            rows.append({
                "tipo_anomalia": "convenio_invalido",
                "source_row": ov.source_row,
                "dni": ov.dni,
                "nombre": ov.nombre,
                "fecha_inicio": ov.fecha_inicio.isoformat(),
                "fecha_fin": ov.fecha_fin.isoformat() if ov.fecha_fin else "(sin fin)",
                "convenio": ov.convenio,
                "motivo": f"Convenio '{ov.convenio}' no existe en el calendario YAML",
            })
        return pd.DataFrame(rows)
