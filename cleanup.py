"""
cleanup.py  — Standalone utility
─────────────────────────────────────────────────────────────────────────────
Deletes records where company or year could not be identified.

Targets rows where:
  company  IN ('Unknown', 'unknown', '')
  OR year  IN ('unknown', '')

For each matching row:
  1. Delete the file from Google Drive (if gdrive_file_id is set)
  2. Delete the local file from disk (if local_path is set)
  3. Delete the row from MSSQL

Usage:
  python cleanup.py           # dry run — shows what would be deleted
  python cleanup.py --execute # actually deletes everything
"""

import argparse
import os
import sys
from pathlib import Path

import pyodbc
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

import config

_GDRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]


# ── DB connection ─────────────────────────────────────────────────────────────
def _get_conn() -> pyodbc.Connection:
    return pyodbc.connect(
        f"DRIVER={{{config.MSSQL_DRIVER}}};"
        f"SERVER={config.MSSQL_SERVER};"
        f"DATABASE={config.MSSQL_DATABASE};"
        f"UID={config.MSSQL_USERNAME};"
        f"PWD={config.MSSQL_PASSWORD};"
        "TrustServerCertificate=yes;"
    )


# ── Drive service ─────────────────────────────────────────────────────────────
def _get_drive_service():
    creds = None
    if os.path.exists(config.GDRIVE_TOKEN_PATH):
        creds = Credentials.from_authorized_user_file(
            config.GDRIVE_TOKEN_PATH, _GDRIVE_SCOPES
        )
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(
                config.GDRIVE_CREDENTIALS_PATH, _GDRIVE_SCOPES
            )
            creds = flow.run_local_server(port=0, prompt="consent", access_type="offline")
        with open(config.GDRIVE_TOKEN_PATH, "w") as fh:
            fh.write(creds.to_json())
    return build("drive", "v3", credentials=creds, cache_discovery=False)


# ── Fetch unknown records ─────────────────────────────────────────────────────
def _fetch_unknown_records(conn: pyodbc.Connection) -> list[dict]:
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, sector, company, year, source_url,
               gdrive_file_id, local_path, filename, status
        FROM financial_statements
        WHERE LOWER(TRIM(company)) IN ('unknown', '')
           OR LOWER(TRIM(year))    IN ('unknown', '')
    """)
    cols = [d[0] for d in cursor.description]
    return [dict(zip(cols, row)) for row in cursor.fetchall()]


# ── Delete from Drive ─────────────────────────────────────────────────────────
def _delete_from_drive(service, file_id: str, dry_run: bool) -> bool:
    if not file_id:
        return True
    if dry_run:
        print(f"      [dry-run] would delete Drive file {file_id}")
        return True
    try:
        service.files().delete(fileId=file_id).execute()
        print(f"      [drive] deleted {file_id}")
        return True
    except HttpError as e:
        if e.resp.status == 404:
            print(f"      [drive] already gone {file_id}")
            return True
        print(f"      [drive] FAIL {file_id}: {e}")
        return False


# ── Delete local file ─────────────────────────────────────────────────────────
def _delete_local(local_path: str, dry_run: bool) -> None:
    if not local_path:
        return
    p = Path(local_path)
    if not p.exists():
        return
    if dry_run:
        print(f"      [dry-run] would delete local {p}")
        return
    try:
        p.unlink()
        # Remove empty parent folders up to DOWNLOAD_DIR
        for parent in p.parents:
            if str(parent) == str(Path(config.DOWNLOAD_DIR)):
                break
            try:
                parent.rmdir()   # only removes if empty
            except OSError:
                break
        print(f"      [local] deleted {p.name}")
    except Exception as exc:
        print(f"      [local] FAIL {p}: {exc}")


# ── Delete from MSSQL ─────────────────────────────────────────────────────────
def _delete_from_db(conn: pyodbc.Connection, record_id: int, dry_run: bool) -> None:
    if dry_run:
        print(f"      [dry-run] would delete DB row id={record_id}")
        return
    conn.execute("DELETE FROM financial_statements WHERE id = ?", record_id)


# ── Main ──────────────────────────────────────────────────────────────────────
def run(dry_run: bool = True) -> None:
    print("=" * 65)
    print(f"UC-5 Cleanup  —  {'DRY RUN (no changes)' if dry_run else '⚠  EXECUTE MODE'}")
    print("=" * 65)

    conn    = _get_conn()
    records = _fetch_unknown_records(conn)

    if not records:
        print("✓ No unknown records found — nothing to clean up.")
        conn.close()
        return

    print(f"\nFound {len(records)} unknown records:\n")

    # Group by company for readable output
    for r in records:
        print(f"  id={r['id']}  company='{r['company']}'  year='{r['year']}'")
        print(f"    url:    {r['source_url'][:90]}")
        print(f"    file:   {r['filename'] or '—'}")
        print(f"    status: {r['status']}")

    if dry_run:
        print(f"\n→ Run with --execute to delete these {len(records)} records.")
        conn.close()
        return

    # Execute mode
    print(f"\nDeleting {len(records)} records…\n")

    service = _get_drive_service()

    drive_deleted = 0
    local_deleted = 0
    db_deleted    = 0

    for r in records:
        print(f"  [{r['id']}] {r['filename'] or r['source_url'][:60]}")

        # 1. Google Drive
        if r["gdrive_file_id"]:
            ok = _delete_from_drive(service, r["gdrive_file_id"], dry_run=False)
            if ok:
                drive_deleted += 1
        else:
            print(f"      [drive] no file_id — skipping")

        # 2. Local disk
        if r["local_path"]:
            _delete_local(r["local_path"], dry_run=False)
            local_deleted += 1

        # 3. MSSQL
        _delete_from_db(conn, r["id"], dry_run=False)
        db_deleted += 1

    conn.commit()
    conn.close()

    print(f"\n{'=' * 65}")
    print(f"Done — {db_deleted} DB rows deleted  |  "
          f"{drive_deleted} Drive files deleted  |  "
          f"{local_deleted} local files deleted")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Clean up unknown records from DB and Drive")
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Actually delete records (default is dry run)"
    )
    args = parser.parse_args()
    run(dry_run=not args.execute)