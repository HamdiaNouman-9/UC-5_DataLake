"""
logger.py
─────────────────────────────────────────────────────────────────────────────
Structured per-document logging to the pipeline_logs MSSQL table.

Table schema (create once in SSMS):
─────────────────────────────────────────────────────────────────────────────
CREATE TABLE pipeline_logs (
    id           INT IDENTITY(1,1) PRIMARY KEY,
    run_id       NVARCHAR(36)   NOT NULL,        -- UUID for the pipeline run
    step         NVARCHAR(50)   NOT NULL,        -- search|filter|download|reextract|storage
    level        NVARCHAR(10)   NOT NULL,        -- INFO|WARN|ERROR
    event        NVARCHAR(100)  NOT NULL,        -- e.g. download_ok, drive_uploaded
    message      NVARCHAR(2048),                 -- human-readable detail
    sector       NVARCHAR(100),
    company      NVARCHAR(255),
    year         NVARCHAR(10),
    doc_type     NVARCHAR(50),
    source_url   NVARCHAR(2048),
    filename     NVARCHAR(255),
    content_hash NVARCHAR(32),
    extra_json   NVARCHAR(MAX),                  -- any extra structured data
    logged_at    DATETIME2 DEFAULT GETUTCDATE()
);
CREATE INDEX ix_pipeline_logs_run_id  ON pipeline_logs (run_id);
CREATE INDEX ix_pipeline_logs_level   ON pipeline_logs (level);
CREATE INDEX ix_pipeline_logs_event   ON pipeline_logs (event);
─────────────────────────────────────────────────────────────────────────────

Usage:
    log = ProcessingLogger(run_id="abc-123", sector="Cement")
    log.info("download", "download_ok",   "Downloaded successfully", rec=record)
    log.error("storage", "drive_failed",  "Upload error: timeout",   rec=record)
    log.close()   # flushes any remaining buffered rows

Buffering: rows are flushed in batches of FLUSH_EVERY (default 20) to avoid
one DB roundtrip per document. close() always flushes the remainder.
"""

import json
from datetime import datetime
from typing import Literal

import pyodbc
import config

Level = Literal["INFO", "WARN", "ERROR"]

FLUSH_EVERY = 20   # flush to DB every N rows

_CREATE_TABLE = """
IF NOT EXISTS (
    SELECT * FROM sysobjects
    WHERE name = 'pipeline_logs' AND xtype = 'U'
)
BEGIN
    CREATE TABLE pipeline_logs (
        id           INT IDENTITY(1,1) PRIMARY KEY,
        run_id       NVARCHAR(36)   NOT NULL,
        step         NVARCHAR(50)   NOT NULL,
        level        NVARCHAR(10)   NOT NULL,
        event        NVARCHAR(100)  NOT NULL,
        message      NVARCHAR(2048),
        sector       NVARCHAR(100),
        company      NVARCHAR(255),
        year         NVARCHAR(10),
        doc_type     NVARCHAR(50),
        source_url   NVARCHAR(2048),
        filename     NVARCHAR(255),
        content_hash NVARCHAR(32),
        extra_json   NVARCHAR(MAX),
        logged_at    DATETIME2 DEFAULT GETUTCDATE()
    );
    CREATE INDEX ix_pipeline_logs_run_id ON pipeline_logs (run_id);
    CREATE INDEX ix_pipeline_logs_level  ON pipeline_logs (level);
    CREATE INDEX ix_pipeline_logs_event  ON pipeline_logs (event);
END
"""

_INSERT = """
INSERT INTO pipeline_logs
    (run_id, step, level, event, message,
     sector, company, year, doc_type, source_url,
     filename, content_hash, extra_json, logged_at)
VALUES (?,?,?,?,?, ?,?,?,?,?, ?,?,?,?)
"""


class ProcessingLogger:
    """
    Thread-safe buffered logger. One instance per pipeline run.
    Pass the same instance (or run_id) to every node so all logs share run_id.
    """

    def __init__(self, run_id: str, sector: str = ""):
        self.run_id  = run_id
        self.sector  = sector
        self._buffer: list[tuple] = []
        self._conn   = self._connect()

    # ── Connection ────────────────────────────────────────────────────────────
    def _connect(self) -> pyodbc.Connection | None:
        try:
            conn = pyodbc.connect(
                f"DRIVER={{{config.MSSQL_DRIVER}}};"
                f"SERVER={config.MSSQL_SERVER};"
                f"DATABASE={config.MSSQL_DATABASE};"
                f"UID={config.MSSQL_USERNAME};"
                f"PWD={config.MSSQL_PASSWORD};"
                "TrustServerCertificate=yes;",
                timeout=5,
            )
            conn.execute(_CREATE_TABLE)
            conn.commit()
            return conn
        except Exception as exc:
            print(f"  [logger] DB connect failed — logging to stdout only ({exc})")
            return None

    # ── Core log method ───────────────────────────────────────────────────────
    def _log(
        self,
        level:   Level,
        step:    str,
        event:   str,
        message: str,
        rec:     dict | None = None,
        extra:   dict | None = None,
    ) -> None:
        rec      = rec or {}
        now      = datetime.utcnow().isoformat()
        company  = rec.get("company") or rec.get("extracted_company", "")
        year     = rec.get("year")    or rec.get("extracted_year", "")
        doc_type = rec.get("doc_type", "")
        url      = rec.get("source_url") or rec.get("url", "")
        filename = rec.get("filename", "")
        chash    = rec.get("content_hash", "")
        sector   = rec.get("sector") or self.sector

        extra_json = json.dumps(extra, default=str) if extra else None

        # Always print to stdout
        doc_label = filename or url[:60] if (filename or url) else ""
        print(f"  [{level:<5}] [{step}] {event} — {message[:80]}"
              + (f" | {doc_label}" if doc_label else ""))

        row = (
            self.run_id,
            step[:50],
            level,
            event[:100],
            message[:2048],
            (sector   or "")[:100],
            (company  or "")[:255],
            (str(year)or "")[:10],
            (doc_type or "")[:50],
            (url      or "")[:2048],
            (filename or "")[:255],
            (chash    or "")[:32],
            extra_json,
            now,
        )
        self._buffer.append(row)

        if len(self._buffer) >= FLUSH_EVERY:
            self.flush()

    # ── Public helpers ────────────────────────────────────────────────────────
    def info(self, step: str, event: str, message: str,
             rec: dict | None = None, extra: dict | None = None) -> None:
        self._log("INFO", step, event, message, rec=rec, extra=extra)

    def warn(self, step: str, event: str, message: str,
             rec: dict | None = None, extra: dict | None = None) -> None:
        self._log("WARN", step, event, message, rec=rec, extra=extra)

    def error(self, step: str, event: str, message: str,
              rec: dict | None = None, extra: dict | None = None) -> None:
        self._log("ERROR", step, event, message, rec=rec, extra=extra)

    # ── Flush / close ─────────────────────────────────────────────────────────
    def flush(self) -> None:
        if not self._buffer or not self._conn:
            self._buffer.clear()
            return
        try:
            cursor = self._conn.cursor()
            cursor.executemany(_INSERT, self._buffer)
            self._conn.commit()
            self._buffer.clear()
        except Exception as exc:
            print(f"  [logger] flush failed: {exc}")
            self._buffer.clear()

    def close(self) -> None:
        self.flush()
        if self._conn:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None