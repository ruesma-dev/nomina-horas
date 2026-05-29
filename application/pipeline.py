# application/pipeline.py
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Dict

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Step:
    fn: Callable[[Dict[str, Any]], Dict[str, Any]]
    name: str


class Pipeline:
    """
    Pipeline lineal de pasos. Cada paso recibe el contexto, lo enriquece
    y lo devuelve.

    Si un paso falla, la excepción se propaga inmediatamente al caller
    (con el nombre del paso en el log para facilitar el debug).
    """

    def __init__(self, *steps: Step) -> None:
        self._steps = list(steps)

    def __call__(self, ctx: Dict[str, Any]) -> Dict[str, Any]:
        for step in self._steps:
            log.info(">>> Pipeline step: %s", step.name)
            try:
                ctx = step.fn(ctx)
            except Exception:
                log.error("Falló el paso de pipeline '%s'", step.name)
                raise
            log.info("<<< Pipeline step OK: %s", step.name)
        return ctx
