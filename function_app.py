# function_app.py
"""
Azure Functions HTTP trigger para el pipeline de nominas-extras.

Endpoint:
    POST /api/run
        multipart/form-data con:
          - year   (str): año del periodo (form field)
          - month  (str): mes del periodo (form field, 1..12)
          - templates (file, multi): plantillas Cegid (.xlsx). Requerido.
          - overrides (file, opcional): excel de overrides de convenio.
        headers:
          - X-MS-CLIENT-PRINCIPAL (lo inyecta Azure Static Web Apps tras login
            con Azure AD). Si falta, se devuelve 401.

    GET /api/health
        Healthcheck simple (200 OK).

Diseño:
  - Validacion de auth: confiamos en SWA. Si la Function esta "linked" a la
    SWA (managed function), el unico camino de entrada al backend es a traves
    del proxy de SWA, que SIEMPRE inyecta X-MS-CLIENT-PRINCIPAL si hay login.
    Si la Function se expone directa (no linked), este header NO llega y el
    endpoint devolvera 401, lo que actua como segunda capa de defensa.
  - Respuesta: JSON con DataFrames como list-of-dicts + xlsx en base64.
  - No persistimos nada: el runner usa tempdir y lo limpia.

Modelo Azure Functions Python v2 (decorators).
"""
from __future__ import annotations

import base64
import json
import logging
import math
import os
import time
from typing import Any, Dict, List, Optional

import azure.functions as func
import pandas as pd

from application.pipeline_runner import PipelineRunner, UploadedFile

log = logging.getLogger("function_app")

app = func.FunctionApp()


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------

def _df_to_records(df: pd.DataFrame) -> List[Dict[str, Any]]:
    """
    Convierte un DataFrame a lista de dicts JSON-serializables.

    Trata NaN/NaT/Inf como None (JSON valido), y fechas como ISO string.
    """
    if df is None or df.empty:
        return []
    out: List[Dict[str, Any]] = []
    # to_dict(orient='records') no maneja NaN como None, asi que lo hacemos a mano.
    for _, row in df.iterrows():
        rec: Dict[str, Any] = {}
        for col, val in row.items():
            if val is None:
                rec[col] = None
                continue
            # pandas NaT / NaN
            try:
                if pd.isna(val):
                    rec[col] = None
                    continue
            except (TypeError, ValueError):
                pass
            # numeros: filtrar inf
            if isinstance(val, float):
                if math.isinf(val) or math.isnan(val):
                    rec[col] = None
                    continue
                rec[col] = val
                continue
            # fechas
            if isinstance(val, (pd.Timestamp,)):
                rec[col] = val.isoformat()
                continue
            # bytes
            if isinstance(val, bytes):
                rec[col] = val.decode("utf-8", errors="replace")
                continue
            rec[col] = val
        out.append(rec)
    return out


def _principal_from_header(req: func.HttpRequest) -> Optional[Dict[str, Any]]:
    """
    Decodifica X-MS-CLIENT-PRINCIPAL (base64 JSON) inyectado por SWA.
    Devuelve None si no hay header o si esta mal formado.
    """
    raw = req.headers.get("x-ms-client-principal")
    if not raw:
        return None
    try:
        decoded = base64.b64decode(raw).decode("utf-8")
        return json.loads(decoded)
    except Exception:  # noqa: BLE001
        return None


def _require_auth(req: func.HttpRequest) -> Optional[func.HttpResponse]:
    """
    Devuelve una HttpResponse 401 si NO hay principal valido.
    Para dev local podemos saltarnos esto con AUTH_DISABLED=true.
    """
    if os.getenv("AUTH_DISABLED", "false").strip().lower() in {"1", "true", "yes"}:
        return None
    principal = _principal_from_header(req)
    if principal is None or not principal.get("userId"):
        return func.HttpResponse(
            json.dumps({"error": "Unauthorized. Login required."}),
            status_code=401,
            mimetype="application/json",
        )
    return None


def _json_response(payload: Dict[str, Any], status: int = 200) -> func.HttpResponse:
    return func.HttpResponse(
        json.dumps(payload, ensure_ascii=False, default=str),
        status_code=status,
        mimetype="application/json",
    )


# ----------------------------------------------------------------------
# Endpoints
# ----------------------------------------------------------------------

@app.route(route="health", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def health(req: func.HttpRequest) -> func.HttpResponse:
    return _json_response({"status": "ok", "service": "nominas-extras"})


@app.route(route="run", methods=["POST"], auth_level=func.AuthLevel.ANONYMOUS)
def run(req: func.HttpRequest) -> func.HttpResponse:
    """
    Ejecuta el pipeline para el periodo (year, month) con las plantillas y
    overrides subidos. Devuelve resultados + xlsx en base64.
    """
    # 1) Auth
    unauth = _require_auth(req)
    if unauth is not None:
        return unauth

    t0 = time.time()

    # 2) Parse multipart
    try:
        year = int(req.form.get("year") or 0)
        month = int(req.form.get("month") or 0)
    except (TypeError, ValueError):
        return _json_response(
            {"error": "Parametros 'year' y 'month' invalidos o ausentes."},
            status=400,
        )
    if year < 2000 or year > 2100 or month < 1 or month > 12:
        return _json_response(
            {"error": f"Periodo fuera de rango: year={year}, month={month}."},
            status=400,
        )

    # Plantillas Cegid: una o varias bajo el campo 'templates'
    template_files: List[UploadedFile] = []
    files_dict = getattr(req, "files", None)
    if files_dict is not None:
        # files es un MultiDict-like; getlist devuelve todas las del mismo nombre
        getlist = getattr(files_dict, "getlist", None)
        if callable(getlist):
            for f in getlist("templates"):
                template_files.append(UploadedFile(
                    filename=f.filename, content=f.stream.read(),
                ))
            ov = files_dict.get("overrides")
        else:
            # Fallback poco probable: dict simple
            t = files_dict.get("templates")
            if t is not None:
                template_files.append(UploadedFile(
                    filename=t.filename, content=t.stream.read(),
                ))
            ov = files_dict.get("overrides")
    else:
        ov = None

    if not template_files:
        return _json_response(
            {"error": "Debe subir al menos una plantilla Cegid en el campo 'templates'."},
            status=400,
        )

    overrides_file: Optional[UploadedFile] = None
    if ov is not None and getattr(ov, "filename", ""):
        overrides_file = UploadedFile(
            filename=ov.filename, content=ov.stream.read(),
        )

    # 3) Ejecutar el pipeline
    try:
        runner = PipelineRunner()
        result = runner.run(
            year=year,
            month=month,
            template_files=template_files,
            overrides_file=overrides_file,
        )
    except Exception as exc:  # noqa: BLE001
        log.exception("Pipeline fallo")
        return _json_response(
            {
                "error": "Error ejecutando el pipeline.",
                "detail": str(exc),
            },
            status=500,
        )

    elapsed = round(time.time() - t0, 2)

    # 4) Construir payload JSON
    files_b64 = {
        name: base64.b64encode(data).decode("ascii")
        for name, data in result.generated_files.items()
    }
    payload = {
        "period": {
            "year": result.period_year,
            "month": result.period_month,
            "start": result.period_start,
            "end": result.period_end,
        },
        "stats": result.stats,
        "elapsed_s": elapsed,
        "tables": {
            "summary": _df_to_records(result.summary_df),
            "detail": _df_to_records(result.detail_df),
            "matches_dni": _df_to_records(result.matches_dni_df),
            "matches_nombre": _df_to_records(result.matches_nombre_df),
            "unmatched_sigrid": _df_to_records(result.unmatched_sigrid_df),
            "unmatched_template": _df_to_records(result.unmatched_template_df),
            "ambiguous": _df_to_records(result.ambiguous_df),
            "overrides_resolved": _df_to_records(result.overrides_resolved_df),
            "overrides_anomalies": _df_to_records(result.overrides_anomalies_df),
        },
        "files_b64": files_b64,
        "log_lines": result.log_lines,
    }
    return _json_response(payload)
