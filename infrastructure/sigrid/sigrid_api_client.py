# infrastructure/sigrid/sigrid_api_client.py
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Sequence

import pandas as pd
import requests

log = logging.getLogger(__name__)


class SigridApiError(RuntimeError):
    """Error de comunicación o de aplicación con sigrid-api."""


class SigridApiClient:
    """
    Cliente HTTP de bajo nivel para la Function App `sigrid-api`.

    Endpoints utilizados:
      - POST /api/sql/read          (consulta SELECT/WITH parametrizada)
      - GET  /api/health (opcional) (health-check si está expuesto)

    Notas de contrato:
      - El backend es SQL Server: los parámetros se interpolan con '?'
        (estilo pyodbc), NO con ':name'. La lista `parameters` se pasa
        posicionalmente en el mismo orden de aparición.
      - La API impone una lista blanca de bases de datos
        (ver var `ALLOWED_DATABASES` en la Function App).
    """

    def __init__(
        self,
        *,
        base_url: str,
        function_key: str,
        database: str,
        timeout_s: float = 60.0,
        default_max_rows: int = 10000,
        session: Optional[requests.Session] = None,
    ) -> None:
        if not base_url:
            raise ValueError("base_url no puede estar vacío.")
        if not database:
            raise ValueError("database no puede estar vacío.")
        if default_max_rows <= 0:
            raise ValueError("default_max_rows debe ser > 0.")

        self._base_url = base_url.rstrip("/")
        self._function_key = function_key or ""
        self._database = database
        self._timeout_s = float(timeout_s)
        self._default_max_rows = int(default_max_rows)
        self._session = session or requests.Session()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def close(self) -> None:
        try:
            self._session.close()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------
    # Health check (best-effort)
    # ------------------------------------------------------------------
    def health_check(self) -> None:
        """
        Lanza una query trivial para validar la conectividad y la autenticación
        antes de empezar la batería real.

        No usamos un endpoint /health específico porque la Function App
        `sigrid-api` no lo expone como contrato público; en cambio, ejecutamos
        un SELECT 1 que ejerce exactamente el mismo camino que producción
        (Function key + lista blanca de BBDD + driver SQL Server).
        """
        try:
            df = self.read_sql("SELECT 1 AS ok", parameters=[])
        except Exception as exc:  # noqa: BLE001
            raise SigridApiError(
                f"sigrid-api no responde a SELECT 1 (base_url={self._base_url}, "
                f"database={self._database}): {exc}"
            ) from exc

        if df.empty or "ok" not in df.columns or int(df["ok"].iloc[0]) != 1:
            raise SigridApiError(
                f"sigrid-api devolvió un resultado inesperado en SELECT 1: {df!r}"
            )
        log.info(
            "sigrid-api OK (base_url=%s, database=%s).",
            self._base_url,
            self._database,
        )

    # ------------------------------------------------------------------
    # Core: SQL read
    # ------------------------------------------------------------------
    def read_sql(
        self,
        sql: str,
        *,
        parameters: Optional[Sequence[Any]] = None,
        max_rows: Optional[int] = None,
        timeout_seconds: Optional[int] = None,
    ) -> pd.DataFrame:
        """
        Ejecuta una consulta de solo lectura en sigrid-api y devuelve un
        DataFrame con las columnas en el mismo orden que la respuesta.

        Args:
          sql:               SELECT/WITH con placeholders '?'
          parameters:        valores posicionales para los placeholders
          max_rows:          tope explícito; si None, se usa `default_max_rows`
                             del constructor (el servidor puede recortar por
                             debajo si su `MAX_ALLOWED_ROWS` es inferior)
          timeout_seconds:   timeout SQL Server (no el HTTP); si None, server-default

        Returns:
          pd.DataFrame con `columns` y `rows` traducidos.
        """
        df, _ = self._read_sql_with_meta(
            sql,
            parameters=parameters,
            max_rows=max_rows,
            timeout_seconds=timeout_seconds,
        )
        return df

    # ------------------------------------------------------------------
    # Internal: read_sql que además devuelve el flag `truncated`
    # ------------------------------------------------------------------
    def _read_sql_with_meta(
        self,
        sql: str,
        *,
        parameters: Optional[Sequence[Any]] = None,
        max_rows: Optional[int] = None,
        timeout_seconds: Optional[int] = None,
    ) -> "tuple[pd.DataFrame, bool]":
        if not sql or not sql.strip():
            raise ValueError("sql vacío.")

        effective_max_rows = (
            int(max_rows) if max_rows is not None else self._default_max_rows
        )

        payload: Dict[str, Any] = {
            "database": self._database,
            "sql": sql,
            "parameters": list(parameters or []),
            "max_rows": effective_max_rows,
        }
        if timeout_seconds is not None:
            payload["timeout_seconds"] = int(timeout_seconds)

        url = f"{self._base_url}/api/sql/read"
        headers = {"Content-Type": "application/json"}
        if self._function_key:
            headers["x-functions-key"] = self._function_key

        log.debug(
            "POST %s | sql=%s... | params=%s | max_rows=%s",
            url,
            sql.strip().splitlines()[0][:120],
            payload["parameters"],
            payload["max_rows"],
        )

        try:
            resp = self._session.post(
                url,
                headers=headers,
                json=payload,
                timeout=self._timeout_s,
            )
        except requests.RequestException as exc:
            raise SigridApiError(f"Fallo de red llamando a {url}: {exc}") from exc

        if resp.status_code >= 400:
            body_preview = (resp.text or "")[:500]
            raise SigridApiError(
                f"sigrid-api devolvió {resp.status_code} en {url}. "
                f"Cuerpo (truncado): {body_preview}"
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise SigridApiError(
                f"sigrid-api devolvió un JSON inválido en {url}: {resp.text[:500]}"
            ) from exc

        if not isinstance(data, dict) or not data.get("ok", False):
            raise SigridApiError(
                f"sigrid-api respondió ok=False o payload inesperado: {data!r}"
            )

        columns: List[str] = list(data.get("columns", []) or [])
        rows: List[List[Any]] = list(data.get("rows", []) or [])
        truncated = bool(data.get("truncated", False))

        if truncated:
            log.warning(
                "sigrid-api truncó la respuesta a %s filas (servidor por debajo de max_rows=%s "
                "pedido). Si esta query no se pagina, los datos están INCOMPLETOS. "
                "Sube MAX_ALLOWED_ROWS en la Function App, o paginala. SQL: %s",
                len(rows),
                effective_max_rows,
                sql.strip().splitlines()[0][:160],
            )

        df = pd.DataFrame(rows, columns=columns)
        log.info(
            "Query OK: %s filas, %s columnas. truncated=%s",
            len(df),
            len(columns),
            truncated,
        )
        return df, truncated

    # ------------------------------------------------------------------
    # Paginación (SQL Server: OFFSET / FETCH NEXT)
    # ------------------------------------------------------------------
    def read_sql_paginated(
        self,
        base_sql: str,
        *,
        parameters: Optional[Sequence[Any]] = None,
        order_by: str,
        page_size: Optional[int] = None,
        max_pages: int = 200,
    ) -> pd.DataFrame:
        """
        Ejecuta `base_sql` paginando con OFFSET/FETCH NEXT y devuelve un DataFrame
        con todas las filas concatenadas.

        Importante:
          - `base_sql` debe ser un SELECT plano SIN cláusula ORDER BY ni paginación.
          - `order_by` es la columna (cualificada, ej. 'h.ide') con la que el
            servidor ordenará para que la paginación sea determinista. Debe ser
            única (o estable bajo desempate) para que no salgan duplicados o
            saltos entre páginas.
          - `page_size` (si None) usa el `default_max_rows` del cliente. El
            servidor puede recortar por debajo si su `MAX_ALLOWED_ROWS` es
            menor; el paginador lo detecta y sigue pidiendo más páginas
            (avanza con `OFFSET += len(chunk_recibido)`, NO con `+= page_size`).
          - Para por una de dos condiciones:
              (a) Una página devuelve 0 filas → fin natural del dataset.
              (b) `max_pages` alcanzado → se loguea warning (datos posiblemente
                  incompletos), pero no se lanza excepción.
        """
        if not base_sql or not base_sql.strip():
            raise ValueError("base_sql vacío.")
        if not order_by or not order_by.strip():
            raise ValueError("order_by es obligatorio para paginar (SQL Server).")

        if page_size is None:
            page_size = self._default_max_rows
        if page_size <= 0:
            raise ValueError("page_size debe ser > 0.")

        params = list(parameters or [])
        all_chunks: List[pd.DataFrame] = []
        offset = 0
        completed_naturally = False

        for page_idx in range(max_pages):
            paged_sql = (
                f"{base_sql.rstrip().rstrip(';')} "
                f"ORDER BY {order_by} "
                f"OFFSET {offset} ROWS FETCH NEXT {page_size} ROWS ONLY"
            )
            chunk, _truncated = self._read_sql_with_meta(
                paged_sql,
                parameters=params,
                max_rows=page_size,
            )
            n_rows = len(chunk)
            log.info(
                "Página %s: offset=%s, recibidas=%s filas",
                page_idx + 1,
                offset,
                n_rows,
            )

            if n_rows == 0:
                # Fin natural del dataset (incluso aunque el server recorte:
                # cuando ya no quedan filas reales, OFFSET cae fuera del dataset)
                completed_naturally = True
                break

            all_chunks.append(chunk)
            # CRÍTICO: avanzar por filas RECIBIDAS, no por page_size.
            # Si el servidor recorta por debajo (truncated=True), seguimos pidiendo.
            offset += n_rows

        if not completed_naturally:
            log.warning(
                "Paginación detenida en max_pages=%s (offset=%s). "
                "Los datos pueden estar incompletos.",
                max_pages,
                offset,
            )

        if not all_chunks:
            return pd.DataFrame()
        result = pd.concat(all_chunks, ignore_index=True)
        log.info(
            "Paginación completada: %s páginas, %s filas totales.",
            len(all_chunks),
            len(result),
        )
        return result
