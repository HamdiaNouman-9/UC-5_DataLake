"""
reupload_to_drive.py
────────────────────
Re-uploads files to Google Drive for any DB rows that are missing
gdrive_file_id (i.e. where OAuth failed during the main pipeline run).

Usage:
    python reupload_to_drive.py

Tips to avoid the CSRF/state-mismatch error this time:
  1. Close ALL browser tabs before running
  2. Run this in a fresh terminal (not the one that had the failed run)
  3. When the browser opens, complete the consent immediately — don't switch tabs
"""

import sys
from pathlib import Path
from datetime import datetime

import pyodbc

import config
from storage import _get_gdrive_service, _upload_to_drive, _get_db_connection


def fetch_unuploaded_records(conn: pyodbc.Connection) -> list[dict]:
    """Fetch rows that made it to DB but never got a Drive link."""
    cursor = conn.cursor()
    cursor.execute("""
        SELECT
            id, sector, company, year, doc_type,
            source_url, filename, file_ext, local_path,
            content_hash, status
        FROM financial_statements
        WHERE (gdrive_file_id IS NULL OR gdrive_file_id = '')
          AND download_ok = 1
          AND local_path IS NOT NULL
          AND local_path != ''
          AND status != 'duplicate'
    """)
    cols = [col[0] for col in cursor.description]
    rows = []
    for row in cursor.fetchall():
        rows.append(dict(zip(cols, row)))
    return rows


def update_drive_fields(conn: pyodbc.Connection, rec: dict) -> None:
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE financial_statements
        SET gdrive_file_id   = ?,
            gdrive_folder_id = ?,
            gdrive_web_url   = ?,
            status           = 'stored',
            stored_at        = ?
        WHERE id = ?
    """, (
        rec["gdrive_file_id"],
        rec["gdrive_folder_id"],
        rec["gdrive_web_url"],
        datetime.utcnow().isoformat(),
        rec["id"],
    ))
    conn.commit()


def main():
    print("\n=== Drive Re-upload ===\n")

    conn = _get_db_connection()
    records = fetch_unuploaded_records(conn)
    print(f"Found {len(records)} records missing Drive links\n")

    if not records:
        print("Nothing to do — all records already have Drive links.")
        conn.close()
        return

    # Filter to records where local file still exists
    uploadable = [r for r in records if r.get("local_path") and Path(r["local_path"]).exists()]
    missing    = [r for r in records if r not in uploadable]

    print(f"  Local file exists : {len(uploadable)}")
    print(f"  Local file missing: {len(missing)}  (these will be skipped)\n")

    if not uploadable:
        print("No local files found. Were they deleted after the pipeline run?")
        conn.close()
        return

    print("Authenticating with Google Drive...")
    print("  → A browser tab will open. Complete the consent immediately.\n")

    try:
        service = _get_gdrive_service()
    except Exception as exc:
        print(f"\n[FAIL] Drive auth failed: {exc}")
        print("\nTips:")
        print("  1. Delete gdrive_token.json if it exists and retry")
        print("  2. Make sure no old browser tab has a stale OAuth URL open")
        conn.close()
        sys.exit(1)

    print("\nUploading...\n")
    success = 0
    failed  = 0

    for rec in uploadable:
        try:
            rec = _upload_to_drive(service, rec)
            update_drive_fields(conn, rec)
            success += 1
        except Exception as exc:
            print(f"  [FAIL] {rec.get('filename')}: {exc}")
            failed += 1

    conn.close()

    print(f"\n{'='*50}")
    print(f"  Uploaded : {success}")
    print(f"  Failed   : {failed}")
    print(f"  Skipped  : {len(missing)} (no local file)")
    print(f"{'='*50}\n")


if __name__ == "__main__":
    main()