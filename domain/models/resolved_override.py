# domain/models/resolved_override.py
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from domain.models.convenio_override import ConvenioOverride


@dataclass(frozen=True)
class ResolvedOverride:
    """
    Un ConvenioOverride YA vinculado a un emp_ide concreto de Sigrid.
    Lleva ademas el rationale para auditar como se resolvio.
    """
    override: ConvenioOverride
    emp_ide: int
    match_type: str  # "dni" | "nombre"
    rationale: str


@dataclass(frozen=True)
class OverrideResolution:
    """
    Resultado de resolver el batch de overrides.
    """
    resolved: List[ResolvedOverride]
    # overrides que NO se han podido vincular a ningun emp_ide
    unresolved: List[ConvenioOverride]
    # overrides cuyo convenio NO existe en el YAML
    invalid_convenio: List[ConvenioOverride]
