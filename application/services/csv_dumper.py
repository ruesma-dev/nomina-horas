# application/services/csv_dumper.py
from __future__ import annotations

import logging
from pathlib import Path
from typing import Iterable, Optional

import pandas as pd

log = logging.getLogger(__name__)


class CsvDumper:
    """
    Servicio para volcar DataFrames a CSV con prefijo numerado, util para
    debug e inspeccion manual del pipeline.

    Se controla con `enabled`; si esta a False, las llamadas son no-op.
    """

    def __init__(self, *, dump_dir: Path, enabled: bool = True) -> None:
        self._dir = Path(dump_dir)
        self._enabled = bool(enabled)
        if self._enabled:
            self._dir.mkdir(parents=True, exist_ok=True)
        self._counter = 0

    def dump(self, name: str, df: pd.DataFrame) -> Optional[Path]:
        if not self._enabled:
            return None
        self._counter += 1
        prefix = f"{self._counter:02d}"
        path = self._dir / f"{prefix}_{name}.csv"
        df.to_csv(path, index=False, encoding="utf-8-sig")
        log.info("CSV debug: %s (%s filas, %s columnas)", path, len(df), len(df.columns))
        return path

    def dump_records(self, name: str, records: Iterable[dict]) -> Optional[Path]:
        """Conveniencia: para listas de dataclasses convertidas a dict."""
        records = list(records)
        df = pd.DataFrame(records)
        return self.dump(name, df)
