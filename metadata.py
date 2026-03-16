"""
metadata.py  — Node 4
─────────────────────────────────────────────────────────────────────────────
Builds a normalised metadata record for every downloaded (or attempted) file.
Now also creates normalized folder paths using the official company names.
"""

from datetime import datetime
from pathlib import Path
import shutil

import config
from state import AgentState


def _safe_folder_name(text: str, max_len: int = 80) -> str:
    """Create safe folder name from company name."""
    import re
    text = re.sub(r'[\\/*?:"<>|]', "_", text)
    text = re.sub(r'\s+', " ", text.strip())  # Keep spaces for readability
    return text[:max_len]


def _organize_file_by_official_name(record: dict) -> dict:
    """
    Move file from temp location to organized folder structure
    using normalized company name.
    """
    if not record.get("download_ok") or not record.get("local_path"):
        return record

    old_path = Path(record["local_path"])
    if not old_path.exists():
        return record

    # Get normalized values
    sector = record["sector"]
    company = record.get("company", "Unknown")  # This is now normalized!
    year = record.get("year", "unknown")
    filename = old_path.name

    # Create new organized path
    new_folder = (
        Path(config.DOWNLOAD_DIR)
        / _safe_folder_name(sector)
        / _safe_folder_name(company)
        / _safe_folder_name(year)
    )
    new_folder.mkdir(parents=True, exist_ok=True)
    new_path = new_folder / filename

    # Move file if different location
    if old_path.parent != new_folder:
        try:
            # If file already exists at new location, remove old one
            if new_path.exists():
                old_path.unlink()
            else:
                shutil.move(str(old_path), str(new_path))

            record["local_path"] = str(new_path)
            record["organized"] = True
            print(f"    [organize] moved to {company}/{year}/{filename}")
        except Exception as e:
            print(f"    [organize] failed: {e}")
            record["organized"] = False
    else:
        record["organized"] = True

    return record


def metadata_node(state: AgentState) -> AgentState:
    sector = state["sector"]
    records: list[dict] = []

    for r in state.get("downloaded", []):
        local_path = r.get("local_path")
        download_ok = r.get("download_ok", False)
        duplicate_of = r.get("duplicate_of")

        # Duplicates are not uploaded to Drive but still recorded in DB
        if duplicate_of:
            status = "duplicate"
        elif download_ok:
            status = "downloaded"
        else:
            status = "failed"

        # Get normalized company name (already processed by filter node)
        company = r.get("extracted_company", "Unknown")

        record = {
            # ── Identity ──────────────────────────────────────────────────
            "sector": sector,
            "company": company,  # This is normalized!
            "year": r.get("extracted_year", "unknown"),
            "doc_type": r.get("doc_type", "unknown"),

            # ── Source ────────────────────────────────────────────────────
            "source_url": r.get("url", ""),
            "title": r.get("title", ""),
            "search_query": r.get("search_query", ""),
            "discovered_at": r.get("discovered_at", datetime.utcnow().isoformat()),

            # ── File ──────────────────────────────────────────────────────
            "file_ext": r.get("file_ext"),
            "local_path": local_path,
            "filename": Path(local_path).name if local_path else None,
            "download_ok": download_ok,
            "raw_company_name": r.get("raw_company_name"),  # pre-normalisation name for audit
            "content_hash": r.get("content_hash"),
            "duplicate_of": duplicate_of,

            # ── Storage placeholders ──────────────────────────────────────
            "gdrive_file_id": None,
            "gdrive_folder_id": None,
            "gdrive_web_url": None,
            "db_id": None,
            "stored_at": None,
            "status": status,
        }

        # Organize file using normalized company name if download succeeded
        if download_ok and not duplicate_of:
            record = _organize_file_by_official_name(record)

        records.append(record)

    print(f"  [metadata] {len(records)} records built")
    return {**state, "metadata_records": records}