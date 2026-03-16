"""
config.py
─────────────────────────────────────────────────────────────────────────────
Single source of truth for:
  - Environment variables (API keys, DB credentials, Drive config)
  - Sector / sub-sector definitions
  - Search year range
  - Supported file extensions + MIME types
  - Google Drive folder structure preference
  - Local download staging directory
"""

import os
from dotenv import load_dotenv

load_dotenv()

# ── API Keys ──────────────────────────────────────────────────────────────────
OPENROUTER_API_KEY: str = os.getenv("OPENROUTER_API_KEY", "")
TAVILY_API_KEY:     str = os.getenv("TAVILY_API_KEY", "")

# ── MSSQL ─────────────────────────────────────────────────────────────────────
MSSQL_SERVER:   str = os.getenv("MSSQL_SERVER",   "localhost")
MSSQL_DATABASE: str = os.getenv("MSSQL_DATABASE", "FinancialStatements")
MSSQL_USERNAME: str = os.getenv("MSSQL_USERNAME", "sa")
MSSQL_PASSWORD: str = os.getenv("MSSQL_PASSWORD", "")
MSSQL_DRIVER:   str = os.getenv("MSSQL_DRIVER",   "ODBC Driver 17 for SQL Server")

# ── Google Drive OAuth2 ───────────────────────────────────────────────────────
# Path where the OAuth2 token will be cached after first login
GDRIVE_TOKEN_PATH:        str = os.getenv("GDRIVE_TOKEN_PATH",        "gdrive_token.json")
# Path to the OAuth2 client credentials JSON downloaded from GCP Console
GDRIVE_CREDENTIALS_PATH:  str = os.getenv("GDRIVE_CREDENTIALS_PATH",  "gdrive_credentials.json")
# Root folder ID in Google Drive where sector folders will be created.
# Open the target folder in Drive; copy the ID from the URL:
#   https://drive.google.com/drive/folders/<FOLDER_ID>
# Leave blank to upload into the root of My Drive.
GDRIVE_ROOT_FOLDER_ID:    str = os.getenv("GDRIVE_ROOT_FOLDER_ID",    "")

# Folder structure inside Google Drive:
#   "sector_company_year"  →  Sector / Company / Year / file   ← default
#   "sector_year_company"  →  Sector / Year / Company / file
GDRIVE_FOLDER_STRUCTURE:  str = os.getenv("GDRIVE_FOLDER_STRUCTURE",  "sector_company_year")

# ── Local staging directory ───────────────────────────────────────────────────
# Downloaded files land here before being pushed to Drive
DOWNLOAD_DIR: str = os.getenv("DOWNLOAD_DIR", "./downloads")

# ── Search years ──────────────────────────────────────────────────────────────
YEARS: list[str] = ["2024", "2023", "2022"]

# ── Supported financial document formats ─────────────────────────────────────
SUPPORTED_EXTENSIONS: dict[str, str] = {
    ".pdf":  "application/pdf",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls":  "application/vnd.ms-excel",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc":  "application/msword",
}

# ── Sector → Sub-sector definitions ──────────────────────────────────────────
# Add / remove sectors here — the rest of the pipeline picks them up automatically.
SECTORS: dict[str, list[str]] = {
    # "Cement": [
    #     "Cement",
    #     "Manufacture of cement lime and plaster",
    #     "Manufacture of articles of concrete cement and plaster",
    # ],
    # ,
    "Textile": [
        "Textile",
        "Spinning of textile fibres",
        "Weaving of textiles",
        "Finishing of textiles",
        "Manufacture of wearing apparel",
        "Manufacture of ready made garments",
        "Manufacture of knitted and crocheted fabrics",
        "Manufacture of bed wear",
    ],
    # "Pharmaceutical & Chemicals": [
    #     "Pharmaceutical Chemicals",
    #     "Manufacture of basic chemicals",
    #     "Manufacture of basic pharmaceutical products",
    #     "Manufacture of pesticides and agrochemical products",
    #     "Manufacture of soap and detergents",
    # ],
}

# ── Startup validation ────────────────────────────────────────────────────────
def validate_env() -> None:
    """Raise early if critical API keys are missing."""
    missing = [
        k for k, v in {
            "OPENROUTER_API_KEY": OPENROUTER_API_KEY,
            "TAVILY_API_KEY":     TAVILY_API_KEY,
        }.items() if not v
    ]
    if missing:
        raise EnvironmentError(
            f"\n[config] Missing required env vars: {missing}\n"
            "Copy .env.example → .env and fill in your keys.\n"
        )

PROCESSING_LOGS_TABLE = "processing_logs"  # Table for audit logs
BATCH_ID = None  # Will be generated per run

# Drive Cleanup
DRIVE_CLEANUP_FOLDER_ID = None  # Set to a folder ID to move files instead of deleting
DRIVE_CLEANUP_MODE = "move"  # "delete" or "move" - "move" is safer

# Add to your existing config
import uuid
from datetime import datetime

def generate_batch_id():
    """Generate a unique batch ID for this run"""
    return f"BATCH_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
