# config/settings.py
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict

import yaml
from dotenv import load_dotenv


@dataclass(frozen=True)
class NominasConfig:
    """Wrapper sobre el YAML de configuración funcional (no credenciales)."""

    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def extract(self) -> Dict[str, Any]:
        return self.raw.get("extract", {}) or {}

    @property
    def templates(self) -> Dict[str, Any]:
        return self.raw.get("templates", {}) or {}

    @property
    def convenios(self) -> Dict[str, Any]:
        return self.raw.get("convenios", {}) or {}


@dataclass(frozen=True)
class Settings:
    # --- sigrid-api (credenciales + endpoint, desde .env) ---
    sigrid_api_base_url: str
    sigrid_api_function_key: str
    sigrid_api_database: str
    sigrid_api_schema: str
    sigrid_api_timeout_s: float
    # Filas por petición (cuando el caller no especifica max_rows). El servidor
    # tiene su propio MAX_ALLOWED_ROWS y puede recortar por debajo de este
    # valor; en ese caso el paginador sigue funcionando correctamente.
    sigrid_api_default_max_rows: int

    # --- I/O ---
    output_dir: str
    output_detail_filename: str
    output_grouped_filename: str
    output_reconciliacion_filename: str

    # --- overrides puntuales de convenio (excel opcional) ---
    overrides_path: str

    # --- política negativos ---
    # Si True, los totales por DNI que entran en las plantillas Cegid se
    # clipan a 0. El detalle/resumen siguen mostrando los valores crudos
    # para auditoría.
    clip_negatives_at_zero: bool

    # --- debug ---
    debug_dump_csvs: bool
    debug_dir: str

    # --- logging ---
    log_level: str

    # --- config funcional (YAML) ---
    nominas_config: NominasConfig

    # ------------------------------------------------------------------
    # Factory
    # ------------------------------------------------------------------
    @classmethod
    def load(cls, *, yaml_path: Path | None = None, env_path: Path | None = None) -> "Settings":
        if env_path is not None:
            load_dotenv(env_path)
        else:
            load_dotenv()

        sigrid_api_base_url = os.getenv("SIGRID_API_BASE_URL", "").strip()
        if not sigrid_api_base_url:
            raise RuntimeError(
                "SIGRID_API_BASE_URL no está definido en .env. "
                "Ejemplo local: http://localhost:7071"
            )

        sigrid_api_function_key = os.getenv("SIGRID_API_FUNCTION_KEY", "").strip()
        sigrid_api_database = os.getenv("SIGRID_API_DATABASE", "ruesma").strip()
        sigrid_api_schema = os.getenv("SIGRID_API_SCHEMA", "dbo").strip()
        sigrid_api_timeout_s = float(os.getenv("SIGRID_API_TIMEOUT_S", "60").strip())
        sigrid_api_default_max_rows = int(
            os.getenv("SIGRID_API_DEFAULT_MAX_ROWS", "10000").strip()
        )
        if sigrid_api_default_max_rows <= 0:
            raise ValueError(
                "SIGRID_API_DEFAULT_MAX_ROWS debe ser > 0; "
                f"recibido: {sigrid_api_default_max_rows}"
            )

        output_dir = os.getenv("OUTPUT_DIR", "output").strip()
        output_detail_filename = os.getenv(
            "OUTPUT_DETAIL_FILENAME", "export_horas_extra_detalle.xlsx"
        ).strip()
        output_grouped_filename = os.getenv(
            "OUTPUT_GROUPED_FILENAME", "export_horas_extra_resumen.xlsx"
        ).strip()
        output_reconciliacion_filename = os.getenv(
            "OUTPUT_RECONCILIACION_FILENAME", "export_reconciliacion.xlsx"
        ).strip()

        overrides_path = os.getenv(
            "OVERRIDES_PATH", "input/convenio_overrides.xlsx"
        ).strip()

        clip_raw = os.getenv("CLIP_NEGATIVES_AT_ZERO", "true").strip().lower()
        clip_negatives_at_zero = clip_raw in {"1", "true", "yes", "y", "on"}

        debug_raw = os.getenv("DEBUG_DUMP_CSVS", "true").strip().lower()
        debug_dump_csvs = debug_raw in {"1", "true", "yes", "y", "on"}
        debug_dir = os.getenv("DEBUG_DIR", "output/debug").strip()

        log_level = os.getenv("LOG_LEVEL", "INFO").strip().upper()

        yaml_file = yaml_path or (Path("config") / "nominas_config.yaml")
        if not yaml_file.exists():
            raise FileNotFoundError(
                f"No existe el YAML de configuración funcional: {yaml_file}. "
                f"Crea config/nominas_config.yaml."
            )
        with yaml_file.open("r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}

        return cls(
            sigrid_api_base_url=sigrid_api_base_url,
            sigrid_api_function_key=sigrid_api_function_key,
            sigrid_api_database=sigrid_api_database,
            sigrid_api_schema=sigrid_api_schema,
            sigrid_api_timeout_s=sigrid_api_timeout_s,
            sigrid_api_default_max_rows=sigrid_api_default_max_rows,
            output_dir=output_dir,
            output_detail_filename=output_detail_filename,
            output_grouped_filename=output_grouped_filename,
            output_reconciliacion_filename=output_reconciliacion_filename,
            overrides_path=overrides_path,
            clip_negatives_at_zero=clip_negatives_at_zero,
            debug_dump_csvs=debug_dump_csvs,
            debug_dir=debug_dir,
            log_level=log_level,
            nominas_config=NominasConfig(raw=raw),
        )

    # ------------------------------------------------------------------
    # Logging / Paths
    # ------------------------------------------------------------------
    def configure_logging(self) -> None:
        logging.basicConfig(
            level=getattr(logging, self.log_level, logging.INFO),
            format="%(asctime)s  [%(levelname)s]  %(name)s: %(message)s",
            handlers=[logging.StreamHandler()],
        )

    def output_path_detail(self) -> Path:
        out_dir = Path(self.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        return out_dir / self.output_detail_filename

    def output_path_grouped(self) -> Path:
        out_dir = Path(self.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        return out_dir / self.output_grouped_filename

    def output_path_reconciliacion(self) -> Path:
        out_dir = Path(self.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        return out_dir / self.output_reconciliacion_filename

    def output_templates_dir(self) -> Path:
        subdir = (self.nominas_config.templates or {}).get("output_subdir", "plantillas")
        out_dir = Path(self.output_dir) / str(subdir)
        out_dir.mkdir(parents=True, exist_ok=True)
        return out_dir

    def debug_path(self) -> Path:
        p = Path(self.debug_dir)
        if self.debug_dump_csvs:
            p.mkdir(parents=True, exist_ok=True)
        return p
