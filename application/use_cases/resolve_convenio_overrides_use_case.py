# application/use_cases/resolve_convenio_overrides_use_case.py
from __future__ import annotations

import logging
from typing import List, Set

from domain.models.convenio_override import ConvenioOverride
from domain.models.resolved_override import (
    OverrideResolution,
    ResolvedOverride,
)
from domain.models.sigrid_worker_he import SigridWorkerHE
from utils.text_normalization import contains_all, normalize_for_match

log = logging.getLogger(__name__)


class ResolveConvenioOverridesUseCase:
    """
    Vincula cada `ConvenioOverride` con un `emp_ide` Sigrid.

    Mismo algoritmo que la reconciliacion plantilla<->Sigrid, simplificado:
      1) Si el override trae DNI y existe un trabajador Sigrid con ese DNI
         exacto -> match 'dni'.
      2) Si no, y el override trae nombre, se tokeniza el nombre por
         whitespace y se busca un Sigrid cuyo nombre_completo normalizado
         contenga TODOS los tokens. Si hay un unico candidato -> match.
         Si hay 0 -> sin resolver. Si hay >1 -> sin resolver (ambiguo),
         se loguea warning.

    Validacion adicional: si `override.convenio` no esta entre `valid_convenios`
    el override se descarta (lista `invalid_convenio`).

    NOTA: a diferencia de la reconciliacion principal, aqui NO marcamos
    trabajadores "ya tomados" entre overrides distintos. Un mismo emp_ide
    puede aparecer en varios overrides (por ejemplo, dos intervalos distintos
    con dos convenios distintos). La logica de quien aplica que dia esta
    en el clasificador, no aqui.
    """

    def __call__(
        self,
        *,
        overrides: List[ConvenioOverride],
        sigrid_workers: List[SigridWorkerHE],
        valid_convenios: Set[str],
    ) -> OverrideResolution:
        if not overrides:
            return OverrideResolution(resolved=[], unresolved=[], invalid_convenio=[])

        # Indices auxiliares
        by_dni = {}
        for w in sigrid_workers:
            if w.dni:
                by_dni.setdefault(w.dni, []).append(w)

        # Pre-calculamos haystacks normalizados (id(w) -> str)
        hays = {id(w): normalize_for_match(w.nombre_completo) for w in sigrid_workers}

        valid_upper = {c.upper() for c in valid_convenios}

        resolved: List[ResolvedOverride] = []
        unresolved: List[ConvenioOverride] = []
        invalid_convenio: List[ConvenioOverride] = []

        for ov in overrides:
            # Validacion de convenio
            if ov.convenio.upper() not in valid_upper:
                log.warning(
                    "Override fila %s: convenio '%s' no existe en calendario. "
                    "Convenios validos: %s. Ignorado.",
                    ov.source_row, ov.convenio, sorted(valid_convenios),
                )
                invalid_convenio.append(ov)
                continue

            # 1) Match por DNI
            if ov.dni:
                candidates = by_dni.get(ov.dni.upper(), [])
                if len(candidates) >= 1:
                    if len(candidates) > 1:
                        log.warning(
                            "Override fila %s: DNI %s coincide con %s trabajadores. "
                            "Se elige el de mas HE positivas.",
                            ov.source_row, ov.dni, len(candidates),
                        )
                    w = max(candidates, key=lambda x: x.total_positivas)
                    key = w.reside_key if w.reside_key is not None else w.emp_ide
                    if key is None:
                        log.warning(
                            "Override fila %s: candidato sin clave estable; ignorado.",
                            ov.source_row,
                        )
                        unresolved.append(ov)
                        continue
                    resolved.append(ResolvedOverride(
                        override=ov,
                        emp_ide=int(key),
                        match_type="dni",
                        rationale=f"DNI exacto {ov.dni} (clave={key})",
                    ))
                    continue

            # 2) Match por nombre (incluye trabajadores SIN ficha de empleado,
            #    que tienen reside_key aunque emp_ide sea None)
            if ov.nombre:
                needles = [
                    normalize_for_match(t) for t in ov.nombre.split()
                ]
                needles = [n for n in needles if n]
                if needles:
                    matches = [
                        w for w in sigrid_workers
                        if w.reside_key is not None and contains_all(hays[id(w)], needles)
                    ]
                    if len(matches) == 1:
                        w = matches[0]
                        resolved.append(ResolvedOverride(
                            override=ov,
                            emp_ide=int(w.reside_key),  # type: ignore[arg-type]
                            match_type="nombre",
                            rationale=(
                                f"Nombre Sigrid '{w.nombre_completo}' contiene "
                                f"{needles}"
                            ),
                        ))
                        continue
                    if len(matches) > 1:
                        log.warning(
                            "Override fila %s: '%s' hace match por nombre con %s "
                            "trabajadores Sigrid (ambiguo). Ignorado.",
                            ov.source_row, ov.nombre, len(matches),
                        )
                        unresolved.append(ov)
                        continue

            # No se ha podido resolver
            log.warning(
                "Override fila %s: no se ha podido vincular (dni=%s, nombre=%s).",
                ov.source_row, ov.dni or "(vacio)", ov.nombre or "(vacio)",
            )
            unresolved.append(ov)

        log.info(
            "Overrides resueltos: %s | sin resolver: %s | convenio invalido: %s",
            len(resolved), len(unresolved), len(invalid_convenio),
        )
        return OverrideResolution(
            resolved=resolved,
            unresolved=unresolved,
            invalid_convenio=invalid_convenio,
        )
