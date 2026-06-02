# application/pipeline_runner.py
"""
Adaptador del pipeline para invocacion HTTP (Azure Function).

A diferencia de `main.py` (CLI), este runner:
  - Acepta los Excels de plantillas Cegid y de overrides como BYTES,
    no como ficheros en disco fijos.
  - Usa un directorio temporal por invocacion (aislamiento entre llamadas).
  - Devuelve los DataFrames de resumen / detalle / reconciliacion EN MEMORIA,
    y los Excels finales como bytes listos para servir HTTP.
  - NO escribe nada persistente fuera del tempdir; al salir del context manager
    el tempdir se limpia automaticamente.

Esto permite que la Azure Function devuelva todo en una sola respuesta JSON
(con los xlsx en base64) sin tocar storage persistente.

El nucleo (los use cases del pipeline) NO se duplica: este modulo lo orquesta
igual que main.py, pero con I/O dirigido a tempdir.
"""
from __future__ import annotations

import logging
import shutil
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

import pandas as pd

from application.pipeline import Pipeline, Step
from application.services.convenio_calendar import ConvenioCalendar
from application.services.csv_dumper import CsvDumper
from application.use_cases.aggregate_he_by_emp_use_case import (
    AggregateHeByEmpUseCase,
)
from application.use_cases.classify_and_aggregate_partes_use_case import (
    ClassifyAndAggregatePartesUseCase,
)
from application.use_cases.export_excel_use_case import ExportExcelUseCase
from application.use_cases.export_reconciliation_excel_use_case import (
    ExportReconciliationExcelUseCase,
)
from application.use_cases.extract_partes_horas_use_case import (
    ExtractPartesHorasUseCase,
)
from application.use_cases.fill_template_excel_use_case import (
    FillTemplateExcelUseCase,
)
from application.use_cases.fill_templates_batch_use_case import (
    FillTemplatesBatchUseCase,
)
from application.use_cases.read_template_rows_use_case import (
    ReadTemplateRowsUseCase,
)
from application.use_cases.read_convenio_overrides_use_case import (
    ReadConvenioOverridesUseCase,
)
from application.use_cases.reconcile_workers_use_case import (
    ReconcileWorkersUseCase,
)
from application.use_cases.resolve_convenio_overrides_use_case import (
    ResolveConvenioOverridesUseCase,
)
from config.settings import Settings
from domain.models.payroll_period import PayrollPeriod
from infrastructure.sigrid.sigrid_api_client import SigridApiClient
from infrastructure.sigrid.sigrid_partes_horas_repository import (
    SigridApiPartesHorasRepository,
)

log = logging.getLogger(__name__)


# ----------------------------------------------------------------------
# Data containers
# ----------------------------------------------------------------------

@dataclass(frozen=True)
class UploadedFile:
    """Fichero subido por el usuario (multipart)."""
    filename: str
    content: bytes


@dataclass
class RunResult:
    """
    Resultado de una ejecucion del pipeline.

    - period_*: periodo procesado (para mostrar en la UI).
    - summary_df / detail_df / matches_df / etc.: DataFrames con TODO el
      contenido para renderizar en el visor web (se serializan a JSON desde
      la Function como list-of-dicts).
    - generated_files: nombre -> bytes del xlsx, listos para servir como
      descarga base64.
    - log_lines: lineas de log INFO/WARNING capturadas durante el run, para
      mostrarlas como "consola" en el front.
    - stats: contadores agregados (utiles para la cabecera del visor).
    """
    period_year: int
    period_month: int
    period_start: str
    period_end: str

    summary_df: pd.DataFrame = field(default_factory=pd.DataFrame)
    detail_df: pd.DataFrame = field(default_factory=pd.DataFrame)
    matches_dni_df: pd.DataFrame = field(default_factory=pd.DataFrame)
    matches_nombre_df: pd.DataFrame = field(default_factory=pd.DataFrame)
    unmatched_sigrid_df: pd.DataFrame = field(default_factory=pd.DataFrame)
    unmatched_template_df: pd.DataFrame = field(default_factory=pd.DataFrame)
    ambiguous_df: pd.DataFrame = field(default_factory=pd.DataFrame)
    overrides_resolved_df: pd.DataFrame = field(default_factory=pd.DataFrame)
    overrides_anomalies_df: pd.DataFrame = field(default_factory=pd.DataFrame)

    generated_files: Dict[str, bytes] = field(default_factory=dict)
    log_lines: List[str] = field(default_factory=list)
    stats: Dict[str, Any] = field(default_factory=dict)


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------

@contextmanager
def _capture_logs(level: int = logging.INFO) -> Iterator[List[str]]:
    """
    Captura logs de TODOS los loggers de la app en memoria.
    Devuelve la lista de lineas formateadas (timestamp + nivel + mensaje).
    """
    lines: List[str] = []

    class _Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            try:
                lines.append(self.format(record))
            except Exception:  # noqa: BLE001
                pass

    handler = _Handler(level=level)
    handler.setFormatter(logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    ))
    root = logging.getLogger()
    root.addHandler(handler)
    prev_level = root.level
    if root.level > level:
        root.setLevel(level)
    try:
        yield lines
    finally:
        root.removeHandler(handler)
        root.setLevel(prev_level)


def _read_xlsx_bytes(path: Path) -> bytes:
    if not path.exists():
        return b""
    return path.read_bytes()


def _read_sheet_or_empty(path: Path, sheet: str) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame()
    try:
        return pd.read_excel(path, sheet_name=sheet)
    except (ValueError, KeyError):
        # Hoja no presente
        return pd.DataFrame()


def _aggregate_summary_by_emp(grouped_df: pd.DataFrame) -> pd.DataFrame:
    """
    Colapsa el resumen (que viene desglosado por (emp_ide, cod)) a una fila
    por trabajador, sumando horas y concatenando los codigos HE en una
    columna 'codigos' (estilo "HECAP:17, HEGR:6").

    Devuelve un DataFrame con columnas:
      emp_ide, dni, res_empleado, tarseg, can, festivo, laborable,
      num_partes, codigos.
    Si grouped_df esta vacio o le falta alguna columna, devuelve un DF vacio.
    """
    if grouped_df is None or grouped_df.empty:
        return pd.DataFrame()
    required = {"emp_ide", "cod", "can", "festivo", "laborable", "num_partes"}
    if not required.issubset(grouped_df.columns):
        return pd.DataFrame()

    df = grouped_df.copy()
    df["_cod_str"] = df.apply(
        lambda r: f"{r['cod']}:{r['can']:g}", axis=1,
    )

    agg = (
        df.groupby("emp_ide", dropna=False)
        .agg(
            dni=("dni", "first"),
            res_empleado=("res_empleado", "first"),
            tarseg=("tarseg", "first"),
            can=("can", "sum"),
            festivo=("festivo", "sum"),
            laborable=("laborable", "sum"),
            num_partes=("num_partes", "sum"),
            codigos=("_cod_str", lambda s: ", ".join(s.astype(str))),
        )
        .reset_index()
    )
    return agg


def _enrich_matches_with_hours(
    matches_df: pd.DataFrame, summary_agg: pd.DataFrame,
) -> pd.DataFrame:
    """
    Toma una hoja matches_* (matches_dni o matches_nombre) y la cruza con el
    resumen agregado por trabajador para devolver una vista tipo Resumen:

      dni | res_empleado | tarseg | can | festivo | laborable | num_partes
        | codigos | plantilla (basename de template_path) | fila_plantilla

    Esto sustituye la vista de auditoria (template_path, sheet, row, ...) por
    una vista de horas - mas util para consulta diaria. La info de auditoria
    se condensa en 'plantilla' (solo el nombre del fichero, no la ruta
    temporal) y 'fila_plantilla'.
    """
    if matches_df is None or matches_df.empty:
        return pd.DataFrame()
    if summary_agg is None or summary_agg.empty:
        # Sin horas para cruzar; devolver matches "pelado"
        out = matches_df.copy()
        return out

    # Las hojas matches_* tienen sigrid_emp_ide; el resumen tiene emp_ide.
    if "sigrid_emp_ide" not in matches_df.columns:
        return matches_df.copy()

    m = matches_df.copy()
    m["_key"] = pd.to_numeric(m["sigrid_emp_ide"], errors="coerce").astype("Int64")
    s = summary_agg.copy()
    s["_key"] = pd.to_numeric(s["emp_ide"], errors="coerce").astype("Int64")

    merged = m.merge(s, on="_key", how="left", suffixes=("_m", ""))

    # Construir 'plantilla' = solo el basename del template_path para no
    # exponer la ruta temporal del tempdir. Usamos un basename "cross-platform"
    # (Path solo no basta: Path('C:\\...').name en Linux no separa por '\').
    def _basename(p):
        if p is None:
            return ""
        try:
            if pd.isna(p):
                return ""
        except (TypeError, ValueError):
            pass
        s = str(p)
        # Buscar el ultimo separador, sea '/' o '\'
        for sep in ("\\", "/"):
            idx = s.rfind(sep)
            if idx >= 0:
                s = s[idx + 1:]
        return s

    tpl_col = "template_path" if "template_path" in merged.columns else None
    row_col = "template_row" if "template_row" in merged.columns else None
    out_cols = ["dni", "res_empleado", "tarseg",
                "can", "festivo", "laborable", "num_partes", "codigos"]
    final = pd.DataFrame()
    for c in out_cols:
        if c in merged.columns:
            final[c] = merged[c]
        else:
            final[c] = None
    if tpl_col is not None:
        final["plantilla"] = merged[tpl_col].apply(_basename)
    if row_col is not None:
        final["fila_plantilla"] = pd.to_numeric(
            merged[row_col], errors="coerce"
        ).astype("Int64")

    # Ordenar por nombre para que sea predecible
    if "res_empleado" in final.columns:
        final = final.sort_values("res_empleado", na_position="last").reset_index(drop=True)
    return final


# ----------------------------------------------------------------------
# Runner
# ----------------------------------------------------------------------

class PipelineRunner:
    """
    Orquesta una ejecucion del pipeline en un tempdir por invocacion.

    Uso tipico (desde la Azure Function):

        runner = PipelineRunner()
        result = runner.run(
            year=2026, month=5,
            template_files=[UploadedFile("plantilla.xlsx", b"...")],
            overrides_file=UploadedFile("ov.xlsx", b"..."),  # o None
        )
        # result.summary_df, result.generated_files["resumen.xlsx"], ...
    """

    # Periodo de nomina: 16 del mes anterior -> 15 del mes actual.
    # Los meses validos son 1..12.

    def run(
        self,
        *,
        year: int,
        month: int,
        template_files: Iterable[UploadedFile],
        overrides_file: Optional[UploadedFile] = None,
    ) -> RunResult:
        if month < 1 or month > 12:
            raise ValueError(f"month fuera de rango: {month}")
        templates_list = list(template_files)
        if not templates_list:
            raise ValueError("Debe subir al menos una plantilla Cegid.")

        with self._workspace(templates_list, overrides_file) as ws:
            with _capture_logs() as captured:
                ctx = self._run_pipeline(year=year, month=month, workspace=ws)
            result = self._build_result(
                year=year, month=month,
                ctx=ctx, workspace=ws, log_lines=captured,
            )
        return result

    # ------------------------------------------------------------------
    @contextmanager
    def _workspace(
        self,
        templates: List[UploadedFile],
        overrides_file: Optional[UploadedFile],
    ) -> Iterator["_Workspace"]:
        """
        Crea un tempdir con subcarpetas input/ y output/, vuelca alli los
        ficheros recibidos, y lo borra al salir.
        """
        tmp_root = Path(tempfile.mkdtemp(prefix="nominas_run_"))
        try:
            input_dir = tmp_root / "input"
            output_dir = tmp_root / "output"
            input_dir.mkdir(parents=True, exist_ok=True)
            output_dir.mkdir(parents=True, exist_ok=True)

            # Volcar plantillas Cegid
            template_paths: List[Path] = []
            for up in templates:
                safe = self._safe_filename(up.filename)
                dst = input_dir / safe
                dst.write_bytes(up.content)
                template_paths.append(dst)

            # Volcar overrides (opcional)
            overrides_path: Optional[Path] = None
            if overrides_file is not None and overrides_file.content:
                safe = self._safe_filename(overrides_file.filename)
                overrides_path = input_dir / safe
                overrides_path.write_bytes(overrides_file.content)

            yield _Workspace(
                root=tmp_root,
                input_dir=input_dir,
                output_dir=output_dir,
                template_paths=template_paths,
                overrides_path=overrides_path,
            )
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)

    @staticmethod
    def _safe_filename(name: str) -> str:
        # Evita rutas relativas/absolutas embebidas en filename
        return Path(name).name or "fichero.xlsx"

    # ------------------------------------------------------------------
    def _run_pipeline(
        self,
        *,
        year: int,
        month: int,
        workspace: "_Workspace",
    ) -> Dict[str, Any]:
        """
        Ejecuta el pipeline igual que main.py pero apuntando el I/O al
        workspace (tempdir). Devuelve el ctx final con DataFrames y refs.
        """
        # Override de Settings: redirigir input_dir, output_dir y overrides_path
        # al workspace. Settings es @dataclass(frozen=True), asi que usamos
        # dataclasses.replace para construir uno nuevo con los campos cambiados.
        # NominasConfig.raw es un dict (mutable), pero el campo raw esta dentro
        # de un NominasConfig frozen; clonamos el raw y construimos uno nuevo.
        from dataclasses import replace
        from config.settings import NominasConfig
        import copy

        base = Settings.load()
        base.configure_logging()

        # Clonar la config funcional con templates.input_dir apuntando al tempdir
        new_raw = copy.deepcopy(base.nominas_config.raw)
        new_raw.setdefault("templates", {})["input_dir"] = str(workspace.input_dir)
        new_nominas_config = NominasConfig(raw=new_raw)

        # Path de overrides: el del workspace (o uno inexistente si no se subio)
        if workspace.overrides_path is not None:
            overrides_path = str(workspace.overrides_path)
        else:
            overrides_path = str(workspace.input_dir / "__no_overrides__.xlsx")

        settings = replace(
            base,
            output_dir=str(workspace.output_dir),
            overrides_path=overrides_path,
            debug_dump_csvs=False,  # en HTTP no queremos CSVs
            debug_dir=str(workspace.output_dir / "debug"),
            nominas_config=new_nominas_config,
        )

        period = PayrollPeriod.from_year_month(year=year, month=month)

        # Construir dependencias (mismas llamadas que main.step_init)
        sigrid_client = SigridApiClient(
            base_url=settings.sigrid_api_base_url,
            function_key=settings.sigrid_api_function_key,
            database=settings.sigrid_api_database,
            timeout_s=settings.sigrid_api_timeout_s,
            default_max_rows=settings.sigrid_api_default_max_rows,
        )
        sigrid_client.health_check()
        partes_repo = SigridApiPartesHorasRepository(
            client=sigrid_client,
            schema=settings.sigrid_api_schema,
        )
        convenio_calendar = ConvenioCalendar.from_settings(settings)
        dumper = CsvDumper(
            dump_dir=settings.debug_path(),
            enabled=settings.debug_dump_csvs,
        )

        ctx: Dict[str, Any] = {
            "settings": settings,
            "period": period,
            "sigrid_client": sigrid_client,
            "calendar": convenio_calendar,
            "dumper": dumper,
            "extract_uc": ExtractPartesHorasUseCase(repository=partes_repo),
            "aggregate_he_by_emp_uc": AggregateHeByEmpUseCase(),
            "read_template_rows_uc": ReadTemplateRowsUseCase(settings=settings),
            "read_overrides_uc": ReadConvenioOverridesUseCase(
                overrides_path=Path(settings.overrides_path),
            ),
            "resolve_overrides_uc": ResolveConvenioOverridesUseCase(),
            "reconcile_uc": ReconcileWorkersUseCase(),
            "classify_uc": ClassifyAndAggregatePartesUseCase(calendar=convenio_calendar),
            "export_excel_uc": ExportExcelUseCase(settings=settings),
            "export_reconc_uc": ExportReconciliationExcelUseCase(settings=settings),
            "fill_uc": FillTemplatesBatchUseCase(
                settings=settings,
                fill_uc=FillTemplateExcelUseCase(
                    clip_negatives=settings.clip_negatives_at_zero,
                ),
            ),
        }

        # Importar las funciones step del main para reutilizar (no duplicar).
        # Es un import local para evitar coste si solo se usa la version CLI.
        from main import (
            step_extract, step_aggregate_he_by_emp, step_read_template_rows,
            step_reconcile, step_read_overrides, step_resolve_overrides,
            step_classify, step_export_detail_and_grouped,
            step_export_reconciliation, step_fill_templates,
        )

        pipeline = Pipeline(
            Step(step_extract, "extract"),
            Step(step_aggregate_he_by_emp, "aggregate_he_by_emp"),
            Step(step_read_template_rows, "read_template_rows"),
            Step(step_reconcile, "reconcile"),
            Step(step_read_overrides, "read_overrides"),
            Step(step_resolve_overrides, "resolve_overrides"),
            Step(step_classify, "classify"),
            Step(step_export_detail_and_grouped, "export_detail_grouped"),
            Step(step_export_reconciliation, "export_reconciliacion"),
            Step(step_fill_templates, "fill_templates"),
        )
        try:
            ctx = pipeline(ctx)
        finally:
            sigrid_client.close()
        return ctx

    # ------------------------------------------------------------------
    def _build_result(
        self,
        *,
        year: int, month: int,
        ctx: Dict[str, Any],
        workspace: "_Workspace",
        log_lines: List[str],
    ) -> RunResult:
        period: PayrollPeriod = ctx["period"]
        out_dir = workspace.output_dir
        settings = ctx["settings"]

        # DataFrames del propio ctx (no hay que releer xlsx para esto)
        detail_df = ctx.get("detail_df", pd.DataFrame())
        grouped_df = ctx.get("grouped_df", pd.DataFrame())

        # Reconciliacion: leemos del xlsx generado (ya tiene las 7 hojas formateadas)
        reconc_path = Path(settings.output_path_reconciliacion())
        matches_dni_raw = _read_sheet_or_empty(reconc_path, "matches_dni")
        matches_nombre_raw = _read_sheet_or_empty(reconc_path, "matches_nombre")
        unmatched_sigrid = _read_sheet_or_empty(reconc_path, "sin_match_sigrid")
        unmatched_tpl = _read_sheet_or_empty(reconc_path, "sin_match_template")
        ambig = _read_sheet_or_empty(reconc_path, "ambiguos")
        ov_ok = _read_sheet_or_empty(reconc_path, "overrides_resueltos")
        ov_anom = _read_sheet_or_empty(reconc_path, "overrides_anomalias")

        # Enriquecer matches_dni / matches_nombre con horas del resumen (vista
        # tipo Resumen, mas util que la de auditoria pura).
        summary_agg = _aggregate_summary_by_emp(grouped_df)
        matches_dni = _enrich_matches_with_hours(matches_dni_raw, summary_agg)
        matches_nombre = _enrich_matches_with_hours(matches_nombre_raw, summary_agg)

        # Tambien limpiar 'sin_match_template' para que muestre solo el nombre
        # del fichero, no la ruta del tempdir.
        if not unmatched_tpl.empty and "template_path" in unmatched_tpl.columns:
            unmatched_tpl = unmatched_tpl.copy()
            unmatched_tpl["plantilla"] = unmatched_tpl["template_path"].apply(
                lambda p: Path(str(p)).name if p is not None and str(p) else ""
            )
            # Reordenar: poner 'plantilla' delante y quitar 'template_path'
            cols = [c for c in unmatched_tpl.columns if c != "template_path"]
            cols = ["plantilla"] + [c for c in cols if c != "plantilla"]
            unmatched_tpl = unmatched_tpl[cols]

        # Excels descargables: detalle, resumen, reconciliacion, y plantillas
        generated: Dict[str, bytes] = {}
        for label, p in (
            ("detalle.xlsx", Path(settings.output_path_detail())),
            ("resumen.xlsx", Path(settings.output_path_grouped())),
            ("reconciliacion.xlsx", reconc_path),
        ):
            data = _read_xlsx_bytes(p)
            if data:
                generated[label] = data

        # Plantillas rellenadas
        tpl_out_dir = settings.output_templates_dir()
        if Path(tpl_out_dir).exists():
            for f in sorted(Path(tpl_out_dir).iterdir()):
                if f.is_file() and f.suffix.lower() == ".xlsx":
                    generated[f"plantillas/{f.name}"] = f.read_bytes()

        # Stats agregadas (cuidado: partes_df es DataFrame; el resto son listas)
        def _safe_len(v) -> int:
            if v is None:
                return 0
            try:
                return int(len(v))
            except TypeError:
                return 0

        rec = ctx.get("reconciliation")
        ov_res = ctx.get("override_resolution")
        stats: Dict[str, Any] = {
            "partes_he_total": _safe_len(ctx.get("partes_df")),
            "trabajadores_sigrid": _safe_len(ctx.get("sigrid_workers_he")),
            "filas_plantilla_total": _safe_len(ctx.get("template_rows")),
            "matches_dni": int(sum(1 for m in (rec.matches if rec else []) if m.match_type == "dni")),
            "matches_nombre": int(sum(1 for m in (rec.matches if rec else []) if m.match_type == "nombre")),
            "sin_match_sigrid": int(len(rec.unmatched_sigrid_workers) if rec else 0),
            "sin_match_template": int(len(rec.unmatched_template_rows) if rec else 0),
            "ambiguos": int(len(rec.ambiguous_template_rows) if rec else 0),
            "overrides_resueltos": int(len(ov_res.resolved) if ov_res else 0),
            "overrides_anomalias": int(
                (len(ov_res.unresolved) + len(ov_res.invalid_convenio)) if ov_res else 0
            ),
            "overridden_parts": int(ctx.get("overridden_parts", 0)),
            "plantillas_generadas": sum(1 for k in generated if k.startswith("plantillas/")),
        }

        return RunResult(
            period_year=year,
            period_month=month,
            period_start=period.start_date.isoformat(),
            period_end=period.end_date_inclusive.isoformat(),
            summary_df=grouped_df,
            detail_df=detail_df,
            matches_dni_df=matches_dni,
            matches_nombre_df=matches_nombre,
            unmatched_sigrid_df=unmatched_sigrid,
            unmatched_template_df=unmatched_tpl,
            ambiguous_df=ambig,
            overrides_resolved_df=ov_ok,
            overrides_anomalies_df=ov_anom,
            generated_files=generated,
            log_lines=log_lines,
            stats=stats,
        )


@dataclass(frozen=True)
class _Workspace:
    root: Path
    input_dir: Path
    output_dir: Path
    template_paths: List[Path]
    overrides_path: Optional[Path]
