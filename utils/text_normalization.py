# utils/text_normalization.py
from __future__ import annotations

import re
import unicodedata
from typing import Sequence

_WS_RE = re.compile(r"\s+")


def normalize_for_match(value: object) -> str:
    """
    Normaliza una cadena para comparación de nombres / busquedas insensibles
    a tildes y a la caja.

    Reglas:
      - None / no-str  -> ""
      - Strip + UPPER
      - Quita combining marks (tildes, dieresis, virgulilla de la ñ).
        Notese que Ñ pasa a N. Es deliberado: en BBDD heterogeneas a veces
        un mismo apellido se guarda como "PEÑA" en un sitio y "PENA" en otro.
      - Colapsa whitespace multiple a un unico espacio.
    """
    if value is None:
        return ""
    s = str(value)
    if not s:
        return ""
    s = s.strip().upper()
    s = unicodedata.normalize("NFD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = _WS_RE.sub(" ", s)
    return s


def contains_all(haystack: str, needles: Sequence[str]) -> bool:
    """
    True sii TODOS los `needles` no vacios aparecen como substring en
    `haystack`. Asume que `haystack` y `needles` YA estan normalizados
    (caller responsibility).
    """
    if not haystack:
        return False
    real = [n for n in needles if n]
    if not real:
        return False
    return all(n in haystack for n in real)
