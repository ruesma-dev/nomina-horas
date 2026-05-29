# application/use_cases/reconcile_workers_use_case.py
from __future__ import annotations

import logging
from collections import defaultdict
from typing import Dict, List, Set

from domain.models.reconciliation_result import (
    ReconciliationResult,
    RowMatch,
)
from domain.models.sigrid_worker_he import SigridWorkerHE
from domain.models.template_row import TemplateRow
from utils.text_normalization import contains_all, normalize_for_match

log = logging.getLogger(__name__)


class ReconcileWorkersUseCase:
    """
    Reconcilia filas de plantilla Cegid con trabajadores Sigrid que tienen HE.

    Algoritmo (per fila plantilla):
      1) Match por DNI:
         - Si template.nif != "" y existe UN trabajador Sigrid con
           sigrid.dni == template.nif (case-insensitive ya estan ambos
           normalizados a UPPER) -> MATCH 'dni'.

      2) Match por nombre (solo si no hubo DNI match):
         - needles = filtrar vacios de [apellido1, apellido2, nombre],
           todos pasados por normalize_for_match
         - haystack candidato = normalize_for_match(sigrid.nombre_completo)
         - Para cada trabajador Sigrid que aun no este "tomado" como match
           UNICO de otra fila, comprobar contains_all(haystack, needles).
         - Si len(candidatos) == 1 -> MATCH 'nombre'.
         - Si len > 1 -> AMBIGUO (no se asigna).
         - Si len == 0 -> sin match.

    Salidas:
      - matches: 1 entry por cada fila plantilla resuelta (DNI o nombre)
      - unmatched_template_rows: filas plantilla sin match (no aplica
        ambiguo; los ambiguos se devuelven en su propia lista)
      - unmatched_sigrid_workers: trabajadores Sigrid con HE que NO han
        sido asignados a ninguna fila plantilla. ¡Estas son las "horas
        que no han casado" del enunciado!
      - ambiguous_template_rows: filas Cegid donde el match por nombre
        cazo a 2+ trabajadores Sigrid distintos.

    Notas de diseño:
      - Una misma persona puede aparecer en multiples plantillas (mismo
        DNI en varias filas). Ese es el comportamiento ESPERADO; cada
        fila se matchea independientemente al mismo trabajador Sigrid.
      - Un mismo trabajador Sigrid puede acabar matcheado a varias filas
        (correcto si son del mismo CCC); para detectar duplicidades
        cross-CCC se podra revisar el Excel de reconciliacion.
    """

    def __call__(
        self,
        *,
        sigrid_workers: List[SigridWorkerHE],
        template_rows: List[TemplateRow],
    ) -> ReconciliationResult:
        # --- Indices auxiliares ---
        # Sigrid: dni -> lista de trabajadores con ese DNI (puede haber +1
        # si hay duplicidades en BBDD; no es comun pero defendemos)
        sigrid_by_dni: Dict[str, List[SigridWorkerHE]] = defaultdict(list)
        for w in sigrid_workers:
            if w.dni:
                sigrid_by_dni[w.dni].append(w)

        # Pre-normalizar haystacks para no repetir trabajo
        sigrid_haystacks: Dict[int, str] = {}  # id(worker) -> haystack normalizado
        for w in sigrid_workers:
            sigrid_haystacks[id(w)] = normalize_for_match(w.nombre_completo)

        matches: List[RowMatch] = []
        ambiguous_rows: List[TemplateRow] = []
        unmatched_rows: List[TemplateRow] = []

        matched_worker_ids: Set[int] = set()  # id(worker) ya asignados a alguna fila

        # --- 1ª pasada: DNI ---
        # Procesamos primero todas las filas con DNI: garantizamos que el DNI
        # gana antes de que el nombre pueda generar ambigueedades.
        rows_for_name_pass: List[TemplateRow] = []

        for row in template_rows:
            if row.nif and row.nif in sigrid_by_dni:
                candidates = sigrid_by_dni[row.nif]
                if len(candidates) == 1:
                    w = candidates[0]
                    matches.append(RowMatch(
                        template_row=row,
                        sigrid_worker=w,
                        match_type="dni",
                        rationale=f"DNI exacto: {row.nif}",
                    ))
                    matched_worker_ids.add(id(w))
                else:
                    # >1 Sigrid con el mismo DNI -- raro. Tomamos el que mas
                    # horas tiene (no introducimos azar) y logueamos.
                    w = max(candidates, key=lambda x: x.total_positivas)
                    matches.append(RowMatch(
                        template_row=row,
                        sigrid_worker=w,
                        match_type="dni",
                        rationale=(
                            f"DNI exacto {row.nif} con {len(candidates)} Sigrid"
                            " (se elige el de mas HE positivas)"
                        ),
                    ))
                    matched_worker_ids.add(id(w))
                    log.warning(
                        "DNI %s coincide con %s trabajadores Sigrid distintos. "
                        "Asignado al de mas HE positivas: emp_ide=%s.",
                        row.nif, len(candidates), w.emp_ide,
                    )
            else:
                rows_for_name_pass.append(row)

        # --- 2ª pasada: nombre ---
        for row in rows_for_name_pass:
            if not row.has_name_parts:
                unmatched_rows.append(row)
                continue

            needles = [
                normalize_for_match(row.apellido1),
                normalize_for_match(row.apellido2),
                normalize_for_match(row.nombre),
            ]
            needles = [n for n in needles if n]
            if not needles:
                unmatched_rows.append(row)
                continue

            candidates: List[SigridWorkerHE] = []
            for w in sigrid_workers:
                if id(w) in matched_worker_ids:
                    continue  # no canibalizar trabajadores ya asignados
                hay = sigrid_haystacks[id(w)]
                if contains_all(hay, needles):
                    candidates.append(w)

            if len(candidates) == 1:
                w = candidates[0]
                matches.append(RowMatch(
                    template_row=row,
                    sigrid_worker=w,
                    match_type="nombre",
                    rationale=(
                        f"Nombre Sigrid '{w.nombre_completo}' contiene "
                        f"{needles}"
                    ),
                ))
                matched_worker_ids.add(id(w))
            elif len(candidates) == 0:
                unmatched_rows.append(row)
            else:
                ambiguous_rows.append(row)
                log.warning(
                    "Fila Cegid %s::%s '%s' (DNI=%s) hace match por nombre con "
                    "%s trabajadores Sigrid distintos. NO se asigna.",
                    row.template_path.name,
                    row.row_index,
                    row.display_name,
                    row.nif or "(sin DNI)",
                    len(candidates),
                )

        # --- Unmatched Sigrid workers ---
        unmatched_workers = [
            w for w in sigrid_workers if id(w) not in matched_worker_ids
        ]

        # Filtrar los que no tienen HE positivas reales (negativos puros
        # son ajustes que no hay que enviar a nomina aunque si conviene
        # reportarlos). Mantenemos TODO el que tenga algun HE, sin filtros,
        # para que se vea en el resumen.

        log.info(
            "Reconciliacion: %s matches (DNI %s, nombre %s), "
            "%s filas sin match, %s filas ambiguas, %s trabajadores Sigrid sin match.",
            len(matches),
            sum(1 for m in matches if m.match_type == "dni"),
            sum(1 for m in matches if m.match_type == "nombre"),
            len(unmatched_rows),
            len(ambiguous_rows),
            len(unmatched_workers),
        )

        return ReconciliationResult(
            matches=matches,
            unmatched_template_rows=unmatched_rows,
            unmatched_sigrid_workers=unmatched_workers,
            ambiguous_template_rows=ambiguous_rows,
        )
