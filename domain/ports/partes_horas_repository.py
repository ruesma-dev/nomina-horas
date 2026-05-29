# domain/ports/partes_horas_repository.py
from __future__ import annotations

from abc import ABC, abstractmethod

import pandas as pd

from domain.models.payroll_period import PayrollPeriod


class PartesHorasRepository(ABC):
    """
    Puerto (hexagonal) para leer los partes de trabajo y los datos
    relacionados (recurso, tipo de hora, empleado) ya ensamblados.

    El adapter es responsable de:
      - resolver el JOIN de las 4 tablas Sigrid (hmores, res, auxhor, emp)
      - aplicar el filtro por periodo
      - normalizar tipos básicos (fec -> date, dni -> str trim/upper)
      - devolver un DataFrame con las columnas canónicas documentadas abajo.

    Columnas garantizadas en el DataFrame de salida:

      Origen hmores:
        hmores_ide          int
        fec                 datetime.date  (convertido desde int YYYYMMDD)
        can                 float          (cantidad de horas)
        tex                 str  (puede ser None)
        horide              int
        reside              int
        obride              int (puede ser None)

      Origen auxhor:
        cod_tipo_hora       str
        res_tipo_hora       str
        ext_tipo_hora       int (1 si es tipo "Extra", 0 si no; null tolerado)

      Origen res:
        conide              int (FK -> emp.ide)

      Origen emp:
        res_empleado        str (nombre completo)
        tarseg              str
        dni                 str (normalizado UPPER + strip)
    """

    @abstractmethod
    def fetch_partes_horas(self, *, period: PayrollPeriod) -> pd.DataFrame:
        ...
