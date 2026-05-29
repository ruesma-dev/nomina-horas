# main.py
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Any, Dict, Optional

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


def _build_period(settings: Settings, cli_year, cli_month) -> PayrollPeriod:
    extract_cfg = settings.nominas_config.extract or {}
    pf = extract_cfg.get("partes_filter", {}) or {}
    year = cli_year if cli_year is not None else int(pf["year"])
    month = cli_month if cli_month is not None else int(pf["month"])
    return PayrollPeriod.from_year_month(year=year, month=month)


def step_init(ctx: Dict[str, Any]) -> Dict[str, Any]:
    settings: Settings = ctx["settings"]
    settings.configure_logging()

    log = logging.getLogger("nominas")
    log.info("Inicializando cliente sigrid-api...")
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

    ctx["sigrid_client"] = sigrid_client
    ctx["calendar"] = convenio_calendar
    ctx["dumper"] = dumper
    ctx["extract_uc"] = ExtractPartesHorasUseCase(repository=partes_repo)
    ctx["aggregate_he_by_emp_uc"] = AggregateHeByEmpUseCase()
    ctx["read_template_rows_uc"] = ReadTemplateRowsUseCase(settings=settings)
    ctx["read_overrides_uc"] = ReadConvenioOverridesUseCase(
        overrides_path=Path(settings.overrides_path),
    )
    ctx["resolve_overrides_uc"] = ResolveConvenioOverridesUseCase()
    ctx["reconcile_uc"] = ReconcileWorkersUseCase()
    ctx["classify_uc"] = ClassifyAndAggregatePartesUseCase(calendar=convenio_calendar)
    ctx["export_excel_uc"] = ExportExcelUseCase(settings=settings)
    ctx["export_reconc_uc"] = ExportReconciliationExcelUseCase(settings=settings)
    ctx["fill_uc"] = FillTemplatesBatchUseCase(
        settings=settings,
        fill_uc=FillTemplateExcelUseCase(clip_negatives=settings.clip_negatives_at_zero),
    )

    log.info(
        "Periodo de nomina: %s -> %s  (mes pago=%s/%s)",
        ctx["period"].start_date.isoformat(),
        ctx["period"].end_date_inclusive.isoformat(),
        ctx["period"].pay_month, ctx["period"].pay_year,
    )
    return ctx


def step_extract(ctx: Dict[str, Any]) -> Dict[str, Any]:
    df = ctx["extract_uc"](period=ctx["period"])
    ctx["partes_df"] = df
    ctx["dumper"].dump("partes_raw_sigrid", df)
    return ctx


def step_aggregate_he_by_emp(ctx: Dict[str, Any]) -> Dict[str, Any]:
    workers = ctx["aggregate_he_by_emp_uc"](ctx["partes_df"])
    ctx["sigrid_workers_he"] = workers

    # CSV
    records = []
    for w in workers:
        records.append({
            "emp_ide": w.emp_ide,
            "dni": w.dni,
            "nombre_completo": w.nombre_completo,
            "tarseg": w.tarseg,
            "total_can": w.total_can,
            "total_positivas": w.total_positivas,
            "total_negativas": w.total_negativas,
            "num_partes": w.num_partes,
            "by_cod": ", ".join(f"{k}:{v:g}" for k, v in sorted(w.by_cod.items())),
        })
    ctx["dumper"].dump_records("sigrid_workers_he", records)
    return ctx


def step_read_template_rows(ctx: Dict[str, Any]) -> Dict[str, Any]:
    rows = ctx["read_template_rows_uc"]()
    ctx["template_rows"] = rows

    records = []
    for r in rows:
        records.append({
            "template_path": str(r.template_path),
            "sheet_name": r.sheet_name,
            "row_index": r.row_index,
            "nif": r.nif,
            "apellido1": r.apellido1,
            "apellido2": r.apellido2,
            "nombre": r.nombre,
            "ccc": r.ccc,
        })
    ctx["dumper"].dump_records("template_rows", records)
    return ctx


def step_reconcile(ctx: Dict[str, Any]) -> Dict[str, Any]:
    result = ctx["reconcile_uc"](
        sigrid_workers=ctx["sigrid_workers_he"],
        template_rows=ctx["template_rows"],
    )
    ctx["reconciliation"] = result

    # Volcado de matches a CSV
    match_records = []
    for m in result.matches:
        match_records.append({
            "match_type": m.match_type,
            "template_path": str(m.template_row.template_path),
            "template_row": m.template_row.row_index,
            "template_nif": m.template_row.nif,
            "template_display_name": m.template_row.display_name,
            "template_ccc": m.template_row.ccc,
            "sigrid_emp_ide": m.sigrid_worker.emp_ide,
            "sigrid_dni": m.sigrid_worker.dni,
            "sigrid_nombre_completo": m.sigrid_worker.nombre_completo,
            "sigrid_total_positivas": m.sigrid_worker.total_positivas,
            "sigrid_total_negativas": m.sigrid_worker.total_negativas,
            "rationale": m.rationale,
        })
    ctx["dumper"].dump_records("reconciliation_matches", match_records)
    return ctx


def step_read_overrides(ctx: Dict[str, Any]) -> Dict[str, Any]:
    overrides = ctx["read_overrides_uc"]()
    ctx["overrides"] = overrides

    records = []
    for ov in overrides:
        records.append({
            "source_row": ov.source_row,
            "dni": ov.dni,
            "nombre": ov.nombre,
            "fecha_inicio": ov.fecha_inicio.isoformat() if ov.fecha_inicio else "",
            "fecha_fin": ov.fecha_fin.isoformat() if ov.fecha_fin else "",
            "convenio": ov.convenio,
        })
    ctx["dumper"].dump_records("convenio_overrides_raw", records)
    return ctx


def step_resolve_overrides(ctx: Dict[str, Any]) -> Dict[str, Any]:
    calendar: ConvenioCalendar = ctx["calendar"]
    res = ctx["resolve_overrides_uc"](
        overrides=ctx["overrides"],
        sigrid_workers=ctx["sigrid_workers_he"],
        valid_convenios=calendar.valid_convenios,
    )
    ctx["override_resolution"] = res

    records = []
    for ro in res.resolved:
        records.append({
            "source_row": ro.override.source_row,
            "match_type": ro.match_type,
            "override_dni": ro.override.dni,
            "override_nombre": ro.override.nombre,
            "fecha_inicio": ro.override.fecha_inicio.isoformat(),
            "fecha_fin": ro.override.fecha_fin.isoformat() if ro.override.fecha_fin else "",
            "convenio": ro.override.convenio,
            "emp_ide": ro.emp_ide,
            "rationale": ro.rationale,
        })
    ctx["dumper"].dump_records("convenio_overrides_resolved", records)
    return ctx


def step_classify(ctx: Dict[str, Any]) -> Dict[str, Any]:
    settings: Settings = ctx["settings"]
    calendar: ConvenioCalendar = ctx["calendar"]
    ccc_to_convenio = {
        str(k): str(v)
        for k, v in (settings.nominas_config.convenios.get("ccc_to_convenio", {}) or {}).items()
    }
    emp_to_convenio = ctx["reconciliation"].emp_to_convenio(
        ccc_to_convenio=ccc_to_convenio,
        default_convenio=calendar.default_convenio,
    )
    ctx["emp_to_convenio"] = emp_to_convenio

    override_resolution = ctx.get("override_resolution")
    resolved_overrides = override_resolution.resolved if override_resolution else []

    result = ctx["classify_uc"](
        ctx["partes_df"],
        emp_to_convenio=emp_to_convenio,
        overrides=resolved_overrides,
    )
    ctx["detail_df"] = result.detail_df
    ctx["grouped_df"] = result.grouped_df
    ctx["overridden_parts"] = result.overridden_parts
    ctx["dumper"].dump("partes_classified", result.detail_df)
    ctx["dumper"].dump("grouped_emp_cod", result.grouped_df)
    return ctx


def step_export_detail_and_grouped(ctx: Dict[str, Any]) -> Dict[str, Any]:
    res = ctx["export_excel_uc"](ctx["detail_df"], ctx["grouped_df"])
    ctx["detail_path"] = res.detail_path
    ctx["grouped_path"] = res.grouped_path
    return ctx


def step_export_reconciliation(ctx: Dict[str, Any]) -> Dict[str, Any]:
    res = ctx["export_reconc_uc"](
        ctx["reconciliation"],
        override_resolution=ctx.get("override_resolution"),
    )
    ctx["reconciliacion_path"] = res.output_path
    return ctx


def step_fill_templates(ctx: Dict[str, Any]) -> Dict[str, Any]:
    res = ctx["fill_uc"](
        grouped_df=ctx["grouped_df"],
        reconciliation=ctx["reconciliation"],
    )
    ctx["template_outputs"] = res.outputs
    ctx["template_skipped"] = res.skipped_templates
    return ctx


def step_close(ctx: Dict[str, Any]) -> Dict[str, Any]:
    client: Optional[SigridApiClient] = ctx.get("sigrid_client")
    if client is not None:
        client.close()
    logging.getLogger("nominas").info("Pipeline finalizado.")
    return ctx


def _parse_args(argv: Optional[list] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="nominas",
        description=(
            "Reconcilia trabajadores Sigrid (HE) con plantillas Cegid y genera "
            "los Excels rellenados + resumen + reconciliacion."
        ),
    )
    p.add_argument("--year", type=int, default=None)
    p.add_argument("--month", type=int, default=None)
    return p.parse_args(argv)


def main(argv: Optional[list] = None) -> int:
    args = _parse_args(argv)
    settings = Settings.load()

    try:
        period = _build_period(settings, args.year, args.month)
    except (KeyError, ValueError) as exc:
        print(f"[ERROR] Configuracion de periodo invalida: {exc}", file=sys.stderr)
        return 2

    pipeline = Pipeline(
        Step(step_init, "init"),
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
        Step(step_close, "close"),
    )

    ctx: Dict[str, Any] = {"settings": settings, "period": period}

    try:
        ctx = pipeline(ctx)
    except Exception as exc:  # pylint: disable=broad-except
        logging.getLogger("nominas").error(
            "Error en pipeline: %s", exc, exc_info=True
        )
        client = ctx.get("sigrid_client")
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
        return 1

    log = logging.getLogger("nominas")
    rec = ctx["reconciliation"]
    log.info("=" * 70)
    log.info("RESUMEN FINAL")
    log.info("=" * 70)
    log.info(
        "Sigrid workers con HE: %s",
        len(ctx["sigrid_workers_he"]),
    )
    log.info(
        "Reconciliacion: matches=%s (dni=%s, nombre=%s), sin_match_sigrid=%s, "
        "sin_match_template=%s, ambiguos=%s",
        len(rec.matches),
        sum(1 for m in rec.matches if m.match_type == "dni"),
        sum(1 for m in rec.matches if m.match_type == "nombre"),
        len(rec.unmatched_sigrid_workers),
        len(rec.unmatched_template_rows),
        len(rec.ambiguous_template_rows),
    )
    ov_res = ctx.get("override_resolution")
    if ov_res is not None:
        log.info(
            "Overrides convenio: resueltos=%s | sin_resolver=%s | "
            "convenio_invalido=%s | partes afectadas=%s",
            len(ov_res.resolved),
            len(ov_res.unresolved),
            len(ov_res.invalid_convenio),
            ctx.get("overridden_parts", 0),
        )
    log.info("Excels generados:")
    log.info("  detalle:       %s", ctx["detail_path"])
    log.info("  resumen:       %s", ctx["grouped_path"])
    log.info("  reconciliacion: %s", ctx["reconciliacion_path"])
    log.info(
        "Plantillas generadas: %s | omitidas: %s",
        len(ctx.get("template_outputs", [])),
        len(ctx.get("template_skipped", [])),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
