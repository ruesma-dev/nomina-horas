# domain/models/reconciliation_result.py
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Literal, Optional

from domain.models.sigrid_worker_he import SigridWorkerHE
from domain.models.template_row import TemplateRow


MatchType = Literal["dni", "nombre"]


@dataclass(frozen=True)
class RowMatch:
    """
    Resolucion para UNA fila Cegid: que trabajador Sigrid le corresponde,
    como se ha decidido y por que.
    """
    template_row: TemplateRow
    sigrid_worker: SigridWorkerHE
    match_type: MatchType
    # Razon textual util para debug / logs / Excel reconciliacion
    rationale: str


@dataclass(frozen=True)
class ReconciliationResult:
    matches: List[RowMatch] = field(default_factory=list)
    unmatched_template_rows: List[TemplateRow] = field(default_factory=list)
    unmatched_sigrid_workers: List[SigridWorkerHE] = field(default_factory=list)
    # Filas Cegid donde el match por nombre era ambiguo (2+ Sigrid hacen match).
    # No se asignan; se reportan para que las revise una persona.
    ambiguous_template_rows: List[TemplateRow] = field(default_factory=list)

    @property
    def matched_emp_ides(self) -> set:
        out = set()
        for m in self.matches:
            if m.sigrid_worker.emp_ide is not None:
                out.add(m.sigrid_worker.emp_ide)
        return out

    def emp_to_convenio(
        self,
        ccc_to_convenio: Dict[str, str],
        default_convenio: str,
    ) -> Dict[int, str]:
        """
        Construye el mapa emp_ide -> convenio a partir del CCC de su fila
        plantilla matcheada. Sirve para la clasificacion festivo/laborable.
        """
        out: Dict[int, str] = {}
        for m in self.matches:
            emp_ide = m.sigrid_worker.emp_ide
            if emp_ide is None:
                continue
            ccc = (m.template_row.ccc or "").strip()
            convenio = ccc_to_convenio.get(ccc, default_convenio)
            # Si ya estaba (mismo emp en varias plantillas), nos quedamos con
            # el primero; en construccion son del mismo CCC normalmente.
            out.setdefault(emp_ide, convenio)
        return out
