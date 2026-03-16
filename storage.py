"""
storage.py  — Node 5  (final)
─────────────────────────────────────────────────────────────────────────────
Dual storage backend:

  ┌─────────────────────────────────────────────────────────────────────┐
  │  1. Google Drive (OAuth2)                                           │
  │     • First run: browser-based OAuth2 consent → token cached       │
  │     • Subsequent runs: silent token refresh                         │
  │     • Folder structure: Sector / Company / Year  (configurable)     │
  │     • Idempotent: updates file if it already exists in Drive        │
  ├─────────────────────────────────────────────────────────────────────┤
  │  2. Microsoft SQL Server                                            │
  │     • Auto-creates table if it doesn't exist                        │
  │     • Upsert on (sector, company, year, doc_type, source_url)       │
  │     • Stores metadata only — no binary blobs                        │
  │     • GDrive links written in same upsert after Drive upload        │
  └─────────────────────────────────────────────────────────────────────┘

Dependencies:
  pip install google-api-python-client google-auth google-auth-oauthlib pyodbc

Google Drive setup  (OAuth2 — personal / Workspace account):
  1. GCP Console → APIs & Services → Enable "Google Drive API"
  2. OAuth consent screen → External → add yourself as test user
  3. Credentials → Create → OAuth client ID → Desktop App
  4. Download JSON → save as  gdrive_credentials.json  (or set env var)
  5. First run: browser tab opens for consent → token saved automatically
  Subsequent runs use the cached token; re-consent only when revoked.

MSSQL setup:
  • Windows: install ODBC Driver 17 for SQL Server
  • Linux:   sudo apt-get install -y msodbcsql17 unixodbc-dev
"""

import os
from datetime import datetime
from pathlib import Path

# ── Google Drive ──────────────────────────────────────────────────────────────
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

# ── MSSQL ─────────────────────────────────────────────────────────────────────
import pyodbc

import config
from state import AgentState

# ─────────────────────────────────────────────────────────────────────────────
#  GOOGLE DRIVE — OAuth2
# ─────────────────────────────────────────────────────────────────────────────

_GDRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]

# In-process folder ID cache — avoids redundant Drive API calls per run
_folder_cache: dict[str, str] = {}


def _get_gdrive_service():
    """
    Return an authorised Google Drive service client.

    Token flow:
      • If gdrive_token.json exists and is valid → use it (silent)
      • If token is expired but has a refresh token → refresh silently
      • If no token or refresh fails → open browser for OAuth2 consent,
        then cache the token to gdrive_token.json for next time
    """
    creds: Credentials | None = None

    # ── Load cached token ─────────────────────────────────────────────────
    if os.path.exists(config.GDRIVE_TOKEN_PATH):
        creds = Credentials.from_authorized_user_file(
            config.GDRIVE_TOKEN_PATH, _GDRIVE_SCOPES
        )

    # ── Refresh or re-authorise ───────────────────────────────────────────
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
            print("  [gdrive] token refreshed silently")
        else:
            if not os.path.exists(config.GDRIVE_CREDENTIALS_PATH):
                raise FileNotFoundError(
                    f"\n[gdrive] OAuth2 credentials file not found: "
                    f"'{config.GDRIVE_CREDENTIALS_PATH}'\n"
                    "Download it from GCP Console → APIs & Services → Credentials\n"
                    "(Create OAuth 2.0 Client ID → Desktop App → Download JSON)\n"
                    f"Then save it as '{config.GDRIVE_CREDENTIALS_PATH}' "
                    "or set GDRIVE_CREDENTIALS_PATH in your .env\n"
                )
            flow = InstalledAppFlow.from_client_secrets_file(
                config.GDRIVE_CREDENTIALS_PATH, _GDRIVE_SCOPES
            )
            # Opens browser tab; user grants consent; token returned
            creds = flow.run_local_server(
                port=0,
                prompt="consent",
                access_type="offline",
            )
            print("  [gdrive] OAuth2 consent completed")

        # ── Cache token for subsequent runs ──────────────────────────────
        with open(config.GDRIVE_TOKEN_PATH, "w") as fh:
            fh.write(creds.to_json())
        print(f"  [gdrive] token cached → {config.GDRIVE_TOKEN_PATH}")

    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _get_or_create_folder(service, name: str, parent_id: str) -> str:
    """Return the Drive folder ID for `name` under `parent_id`, creating if needed."""
    cache_key = f"{parent_id}/{name}"
    if cache_key in _folder_cache:
        return _folder_cache[cache_key]

    q = (
        f"name='{name}' and "
        f"'{parent_id}' in parents and "
        "mimeType='application/vnd.google-apps.folder' and "
        "trashed=false"
    )
    res   = service.files().list(q=q, fields="files(id)").execute()
    files = res.get("files", [])

    if files:
        folder_id = files[0]["id"]
    else:
        meta = {
            "name":     name,
            "mimeType": "application/vnd.google-apps.folder",
            "parents":  [parent_id],
        }
        folder_id = service.files().create(body=meta, fields="id").execute()["id"]
        print(f"    [gdrive] created folder '{name}'")

    _folder_cache[cache_key] = folder_id
    return folder_id


def _resolve_dest_folder(service, sector: str, company: str, year: str) -> str:
    """Return leaf folder ID based on GDRIVE_FOLDER_STRUCTURE setting."""
    root = config.GDRIVE_ROOT_FOLDER_ID or "root"

    if config.GDRIVE_FOLDER_STRUCTURE == "sector_company_year":
        s = _get_or_create_folder(service, sector,  root)
        c = _get_or_create_folder(service, company, s)
        y = _get_or_create_folder(service, year,    c)
        return y

    if config.GDRIVE_FOLDER_STRUCTURE == "sector_year_company":
        s = _get_or_create_folder(service, sector,  root)
        y = _get_or_create_folder(service, year,    s)
        c = _get_or_create_folder(service, company, y)
        return c

    raise ValueError(
        f"Unknown GDRIVE_FOLDER_STRUCTURE='{config.GDRIVE_FOLDER_STRUCTURE}'. "
        "Use 'sector_company_year' or 'sector_year_company'."
    )


def _existing_file_id(service, filename: str, folder_id: str) -> str | None:
    """Return Drive file ID if a file with this name already exists."""
    q = f"name='{filename}' and '{folder_id}' in parents and trashed=false"
    res = service.files().list(q=q, fields="files(id)").execute()
    files = res.get("files", [])
    return files[0]["id"] if files else None


def _upload_to_drive(service, rec: dict) -> dict:
    """
    Upload a single file record to Google Drive.
    Returns the record enriched with gdrive_* fields.
    """
    local_path = Path(rec["local_path"])
    filename   = rec["filename"]
    ext        = rec.get("file_ext", local_path.suffix.lower())
    mime       = config.SUPPORTED_EXTENSIONS.get(ext, "application/octet-stream")
    sector     = rec["sector"]
    company    = rec["company"]
    year       = rec["year"]

    folder_id   = _resolve_dest_folder(service, sector, company, year)
    existing_id = _existing_file_id(service, filename, folder_id)
    media       = MediaFileUpload(str(local_path), mimetype=mime, resumable=True)

    if existing_id:
        result = service.files().update(
            fileId=existing_id,
            media_body=media,
            fields="id, webViewLink",
        ).execute()
        print(f"    [gdrive] updated  {filename}")
    else:
        result = service.files().create(
            body={"name": filename, "parents": [folder_id]},
            media_body=media,
            fields="id, webViewLink",
        ).execute()
        print(f"    [gdrive] uploaded {filename}")

    rec["gdrive_file_id"]   = result["id"]
    rec["gdrive_folder_id"] = folder_id
    rec["gdrive_web_url"]   = result.get("webViewLink", "")
    return rec


def _load_stored_hashes(conn: pyodbc.Connection) -> dict[str, dict]:
    """
    Load all content_hashes that are already stored in MSSQL (status='stored').
    Returns dict: content_hash -> {gdrive_file_id, gdrive_folder_id, gdrive_web_url}
    So if we encounter the same file content again we can reuse the Drive link
    without re-uploading anything.
    """
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT content_hash, gdrive_file_id, gdrive_folder_id, gdrive_web_url
            FROM financial_statements
            WHERE status = 'stored' AND content_hash IS NOT NULL
        """)
        result = {}
        for row in cursor.fetchall():
            result[row[0]] = {
                "gdrive_file_id":   row[1],
                "gdrive_folder_id": row[2],
                "gdrive_web_url":   row[3],
            }
        print(f"  [gdrive] pre-flight: {len(result)} hashes already stored in DB")
        return result
    except Exception as exc:
        print(f"  [gdrive] pre-flight hash load skipped ({exc})")
        return {}


def _upload_all_to_drive(records: list[dict], conn: pyodbc.Connection | None = None) -> tuple[list[dict], list[str]]:
    """
    Upload successfully downloaded records to Drive.

    Pre-flight check (DB-based, not Drive API):
      Before hitting the Drive API at all, check MSSQL for the file's
      content_hash. If a row already exists with that hash and status='stored',
      reuse its gdrive_web_url — no upload needed. This is faster and more
      reliable than querying Drive directly.
    """
    errors: list[str] = []

    uploadable = [r for r in records if r.get("download_ok") and r.get("local_path")
                  and not r.get("duplicate_of") and not r.get("skipped_db")]
    if not uploadable:
        print("  [gdrive] nothing to upload")
        return records, errors

    # Load already-stored hashes from DB for pre-flight check
    stored_hashes: dict[str, dict] = _load_stored_hashes(conn) if conn else {}

    try:
        service = _get_gdrive_service()
    except Exception as exc:
        err = f"gdrive auth failed: {exc}"
        errors.append(err)
        print(f"  [gdrive] {err}")
        return records, errors

    uploaded    = 0
    hash_reused = 0
    for rec in records:
        if not rec.get("download_ok") or not rec.get("local_path"):
            continue
        if rec.get("duplicate_of") or rec.get("skipped_db"):
            continue
        if not Path(rec["local_path"]).exists():
            rec["status"] = "local_file_missing"
            continue

        try:
            content_hash = rec.get("content_hash")

            # ── Pre-flight: check DB for this content hash ────────────────
            if content_hash and content_hash in stored_hashes:
                existing = stored_hashes[content_hash]
                rec["gdrive_file_id"]   = existing["gdrive_file_id"]
                rec["gdrive_folder_id"] = existing["gdrive_folder_id"]
                rec["gdrive_web_url"]   = existing["gdrive_web_url"]
                rec["status"]           = "stored"
                print(f"    [hash-skip] content already in Drive (DB match) — {rec.get('filename')}")
                hash_reused += 1
                continue

            # ── New content — upload to Drive ─────────────────────────────
            rec = _upload_to_drive(service, rec)
            rec["status"] = "stored"

            # Cache the hash so subsequent records in this same run also benefit
            if content_hash:
                stored_hashes[content_hash] = {
                    "gdrive_file_id":   rec["gdrive_file_id"],
                    "gdrive_folder_id": rec["gdrive_folder_id"],
                    "gdrive_web_url":   rec["gdrive_web_url"],
                }
            uploaded += 1

        except Exception as exc:
            rec["status"] = "gdrive_error"
            rec["error"]  = str(exc)
            errors.append(f"gdrive upload failed for '{rec.get('filename')}': {exc}")
            print(f"    [gdrive] FAIL {rec.get('filename')}: {exc}")

    print(f"  [gdrive] {uploaded} uploaded  |  {hash_reused} skipped (content already stored)")
    return records, errors


# ─────────────────────────────────────────────────────────────────────────────
#  MSSQL
# ─────────────────────────────────────────────────────────────────────────────

_CREATE_TABLE = """
IF NOT EXISTS (
    SELECT * FROM sysobjects
    WHERE name = 'financial_statements' AND xtype = 'U'
)
CREATE TABLE financial_statements (
    id               INT IDENTITY(1,1) PRIMARY KEY,

    -- Identity
    sector           NVARCHAR(100)  NOT NULL,
    company          NVARCHAR(255)  NOT NULL,
    year             NVARCHAR(10)   NOT NULL,
    doc_type         NVARCHAR(50),

    -- Source
    source_url       NVARCHAR(2048) NOT NULL,
    title            NVARCHAR(512),
    search_query     NVARCHAR(512),
    discovered_at    DATETIME2,

    -- File
    file_ext         NVARCHAR(10),
    local_path       NVARCHAR(1024),
    filename         NVARCHAR(255),
    download_ok      BIT DEFAULT 0,
    content_hash     NVARCHAR(32),          -- MD5 hex of file bytes (dedup key)
    duplicate_of     NVARCHAR(2048),        -- source_url of original if duplicate
    raw_company_name NVARCHAR(255),         -- pre-normalisation name (audit trail)

    -- Google Drive
    gdrive_file_id   NVARCHAR(255),
    gdrive_folder_id NVARCHAR(255),
    gdrive_web_url   NVARCHAR(2048),

    -- Lifecycle
    status           NVARCHAR(50),
    stored_at        DATETIME2,

    CONSTRAINT uq_financial_doc
        UNIQUE (sector, company, year, doc_type, source_url)
);
"""

_UPSERT = """
MERGE financial_statements AS tgt
USING (
    SELECT
        ? AS sector, ? AS company, ? AS year, ? AS doc_type,
        ? AS source_url, ? AS title, ? AS search_query, ? AS discovered_at,
        ? AS file_ext, ? AS local_path, ? AS filename, ? AS download_ok,
        ? AS content_hash, ? AS duplicate_of, ? AS raw_company_name,
        ? AS gdrive_file_id, ? AS gdrive_folder_id, ? AS gdrive_web_url,
        ? AS status, ? AS stored_at
) AS src
ON (
    tgt.sector     = src.sector AND
    tgt.company    = src.company AND
    tgt.year       = src.year AND
    tgt.doc_type   = src.doc_type AND
    tgt.source_url = src.source_url
)
WHEN MATCHED THEN UPDATE SET
    title            = src.title,
    file_ext         = src.file_ext,
    local_path       = src.local_path,
    filename         = src.filename,
    download_ok      = src.download_ok,
    content_hash     = src.content_hash,
    duplicate_of     = src.duplicate_of,
    raw_company_name = src.raw_company_name,
    gdrive_file_id   = src.gdrive_file_id,
    gdrive_folder_id = src.gdrive_folder_id,
    gdrive_web_url   = src.gdrive_web_url,
    status           = src.status,
    stored_at        = src.stored_at
WHEN NOT MATCHED THEN INSERT (
    sector, company, year, doc_type, source_url, title, search_query,
    discovered_at, file_ext, local_path, filename, download_ok,
    content_hash, duplicate_of, raw_company_name,
    gdrive_file_id, gdrive_folder_id, gdrive_web_url, status, stored_at
) VALUES (
    src.sector, src.company, src.year, src.doc_type, src.source_url,
    src.title, src.search_query, src.discovered_at,
    src.file_ext, src.local_path, src.filename, src.download_ok,
    src.content_hash, src.duplicate_of, src.raw_company_name,
    src.gdrive_file_id, src.gdrive_folder_id, src.gdrive_web_url,
    src.status, src.stored_at
);
"""


def _get_db_connection() -> pyodbc.Connection:
    conn_str = (
        f"DRIVER={{{config.MSSQL_DRIVER}}};"
        f"SERVER={config.MSSQL_SERVER};"
        f"DATABASE={config.MSSQL_DATABASE};"
        f"UID={config.MSSQL_USERNAME};"
        f"PWD={config.MSSQL_PASSWORD};"
        "TrustServerCertificate=yes;"
    )
    return pyodbc.connect(conn_str)


def _ensure_table(conn: pyodbc.Connection) -> None:
    conn.execute(_CREATE_TABLE)
    conn.commit()


def _upsert_to_db(records: list[dict], conn: pyodbc.Connection | None = None) -> tuple[int, list[str]]:
    """
    Upsert all records into MSSQL.
    Accepts an optional existing connection — if not provided, opens its own.
    Does NOT close a passed-in connection (caller owns it).
    """
    errors: list[str] = []
    if not records:
        return 0, errors

    now          = datetime.utcnow().isoformat()
    owns_conn    = conn is None

    if owns_conn:
        try:
            conn = _get_db_connection()
        except Exception as exc:
            errors.append(f"mssql connect failed: {exc}")
            print(f"  [mssql] connection failed: {exc}")
            return 0, errors

    try:
        _ensure_table(conn)
        cursor = conn.cursor()

        # Load already-stored hashes to skip exact duplicates entirely
        try:
            cursor.execute("SELECT content_hash FROM financial_statements WHERE status = 'stored' AND content_hash IS NOT NULL")
            already_stored_hashes = {row[0] for row in cursor.fetchall()}
        except Exception:
            already_stored_hashes = set()

        upserted = 0
        skipped  = 0
        for rec in records:
            # Skip if this exact content is already stored — no need to write again
            content_hash = rec.get("content_hash")
            if content_hash and content_hash in already_stored_hashes and rec.get("status") == "stored":
                print(f"    [db-skip] already stored (hash match) — {rec.get('filename')}")
                skipped += 1
                continue

            params = (
                rec.get("sector",           "")[:100],
                rec.get("company",          "Unknown")[:255],
                rec.get("year",             "unknown")[:10],
                rec.get("doc_type",         "unknown")[:50],
                rec.get("source_url",       "")[:2048],
                rec.get("title",            "")[:512],
                rec.get("search_query",     "")[:512],
                rec.get("discovered_at"),
                rec.get("file_ext"),
                rec.get("local_path"),
                rec.get("filename"),
                1 if rec.get("download_ok") else 0,
                rec.get("content_hash"),
                rec.get("duplicate_of"),
                rec.get("raw_company_name"),
                rec.get("gdrive_file_id"),
                rec.get("gdrive_folder_id"),
                rec.get("gdrive_web_url"),
                rec.get("status",           "discovered")[:50],
                now,
            )
            cursor.execute(_UPSERT, params)

            upserted += 1

        conn.commit()
        print(f"  [mssql] {upserted} upserted  |  {skipped} skipped (already stored)")
        return upserted, errors

    except Exception as exc:
        errors.append(f"mssql upsert failed: {exc}")
        print(f"  [mssql] upsert error: {exc}")
        return 0, errors
    finally:
        if owns_conn and conn:
            conn.close()


# ─────────────────────────────────────────────────────────────────────────────
#  LangGraph Node
# ─────────────────────────────────────────────────────────────────────────────


def storage_node(state: AgentState) -> AgentState:
    records = list(state.get("metadata_records", []))
    errors  = list(state.get("errors", []))
    log     = state.get("log")

    if not records:
        print("  [storage] no records — nothing to store")
        return state

    try:
        conn = _get_db_connection()
    except Exception as exc:
        errors.append(f"mssql connect failed: {exc}")
        print(f"  [storage] DB connection failed")
        conn = None

    # ── Step 1: Google Drive ──────────────────────────────────────────────────
    print(f"  [storage] uploading to Google Drive…")
    records, gdrive_errors = _upload_all_to_drive(records, conn=conn)
    errors.extend(gdrive_errors)

    # Log Drive outcomes per document
    if log:
        for r in records:
            if not r.get("download_ok") or r.get("skipped_db") or r.get("duplicate_of"):
                continue
            rec_log = {
                "company":      r.get("company", ""),
                "year":         r.get("year", ""),
                "doc_type":     r.get("doc_type", ""),
                "source_url":   r.get("source_url", ""),
                "filename":     r.get("filename", ""),
                "content_hash": r.get("content_hash", ""),
            }
            status = r.get("status", "")
            if status == "stored" and r.get("gdrive_file_id"):
                log.info("storage", "drive_uploaded",
                         f"Drive upload OK — {r.get('filename', '')}",
                         rec=rec_log,
                         extra={"gdrive_file_id": r.get("gdrive_file_id"),
                                "gdrive_web_url": r.get("gdrive_web_url", "")})
            elif status == "stored":
                log.info("storage", "drive_hash_skip",
                         f"Drive skipped — content already stored",
                         rec=rec_log)
            elif status == "gdrive_error":
                log.error("storage", "drive_failed",
                          r.get("error", "unknown Drive error"),
                          rec=rec_log)
            elif status == "local_file_missing":
                log.error("storage", "drive_file_missing",
                          f"Local file not found — {r.get('filename', '')}",
                          rec=rec_log)
        log.flush()

    # ── Step 2: MSSQL upsert ──────────────────────────────────────────────────
    print(f"  [storage] upserting {len(records)} records to MSSQL…")
    _, db_errors = _upsert_to_db(records, conn=conn)
    errors.extend(db_errors)

    # Log DB outcomes per document
    if log:
        for r in records:
            rec_log = {
                "company":      r.get("company", ""),
                "year":         r.get("year", ""),
                "doc_type":     r.get("doc_type", ""),
                "source_url":   r.get("source_url", ""),
                "filename":     r.get("filename", ""),
                "content_hash": r.get("content_hash", ""),
            }
            status = r.get("status", "")
            if r.get("skipped_db"):
                log.info("storage", "db_skipped",
                         "Already stored — DB upsert skipped", rec=rec_log)
            elif r.get("duplicate_of"):
                log.info("storage", "db_duplicate",
                         f"Content duplicate of {r['duplicate_of'][:80]}", rec=rec_log)
            elif status == "stored":
                log.info("storage", "db_upserted",
                         f"DB upsert OK — {r.get('filename', '')}", rec=rec_log)
            elif status in ("failed", "gdrive_error"):
                log.error("storage", "db_not_stored",
                          f"Not stored — status={status} | {r.get('error', '')}",
                          rec=rec_log)
        for err in db_errors:
            log.error("storage", "db_error", err)
        log.flush()

    if conn:
        try:
            conn.close()
        except Exception:
            pass

    return {**state, "metadata_records": records, "errors": errors}