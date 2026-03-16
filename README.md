# UC-5 Financial Statement Acquisition Agent

Discovers, downloads, and stores Pakistani company financial statements
(PDF, Excel, Word) using **LangGraph + Tavily + DeepSeek**.

---

## File Structure

```
uc5_agent/
├── config.py       All settings, API keys, sector definitions
├── state.py        Shared AgentState schema (LangGraph TypedDict)
├── search.py       Node 1 — fires Tavily queries (PSX + SECP + broad web)
├── filter.py       Node 2 — DeepSeek classifies docs, extracts company/year
├── download.py     Node 3 — downloads PDF / XLSX / DOCX to local staging
├── metadata.py     Node 4 — normalises records for storage
├── storage.py      Node 5 — Google Drive OAuth2 upload + MSSQL upsert
├── graph.py        Wires the 5 nodes into a LangGraph pipeline
├── main.py         Entry point + summary printer
├── requirements.txt
└── .env.example
```

---

## Pipeline

```
search ──► filter ──► download ──► metadata ──► storage ──► END
```

| Node        | Responsibility |
|-------------|---------------|
| `search`    | 40–80 Tavily queries per sector (PSX, SECP, filetype hunts, IR pages) |
| `filter`    | DeepSeek batch-classifies; extracts company name, year, doc_type |
| `download`  | HEAD → type-check → stream-download to `./downloads/Sector/Company/Year/` |
| `metadata`  | Normalises every record into the shared storage schema |
| `storage`   | OAuth2 Drive upload → MSSQL upsert (GDrive links written in same upsert) |

---

## Google Drive Folder Structure

```
Root Folder
└── Cement
    └── Lucky Cement Limited
        └── 2023
            └── Lucky_Cement_Annual_Report_2023_a1b2c3d4.pdf
```

Set `GDRIVE_FOLDER_STRUCTURE=sector_year_company` in `.env` to flip
Company and Year levels. The default (`sector_company_year`) is recommended
for company-centric research.

---

## MSSQL Schema

```sql
financial_statements (
    id, sector, company, year, doc_type,
    source_url, title, search_query, discovered_at,
    file_ext, local_path, filename, download_ok,
    gdrive_file_id, gdrive_folder_id, gdrive_web_url,
    status, stored_at
)
-- Upsert key: (sector, company, year, doc_type, source_url)
-- Safe to re-run: updates existing rows, never duplicates
```

---

## Setup

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

### 2. Configure `.env`

```bash
cp .env.example .env
# Fill in OPENROUTER_API_KEY, TAVILY_API_KEY, MSSQL_* credentials
```

---

### 3. Google Drive — OAuth2 Setup (one-time)

> **You need a Google account (personal Gmail or Workspace).**

#### Step 1 — Enable the Drive API
1. Go to [GCP Console](https://console.cloud.google.com)
2. Create a new project (or use an existing one)
3. **APIs & Services → Library → search "Google Drive API" → Enable**

#### Step 2 — Configure OAuth consent screen
1. **APIs & Services → OAuth consent screen**
2. User Type: **External** → Create
3. Fill in App name (anything), support email
4. **Add yourself** under "Test users" (required while app is in testing)
5. Save and continue through all steps

#### Step 3 — Create OAuth2 credentials
1. **APIs & Services → Credentials → + Create Credentials → OAuth client ID**
2. Application type: **Desktop app**
3. Name it anything → Create
4. Click **Download JSON** on the confirmation screen
5. Save the file as `gdrive_credentials.json` in the project folder
   (or set `GDRIVE_CREDENTIALS_PATH` in `.env` to its path)

#### Step 4 — First run (browser consent)
```bash
python main.py
```
A browser tab will open asking you to sign in and grant Drive access.
After consent the token is cached to `gdrive_token.json` automatically.
**All subsequent runs are silent** (token refresh happens in the background).

> ⚠️ Never commit `gdrive_token.json` or `gdrive_credentials.json` to git.
> Add both to `.gitignore`.

#### Step 5 — (Optional) Set root folder
1. Create a folder in Google Drive called e.g. `FS Agent Output`
2. Open it → copy the folder ID from the URL
3. Set `GDRIVE_ROOT_FOLDER_ID=<that_id>` in `.env`

---

### 4. MSSQL ODBC Driver

**Windows:**  
[Download ODBC Driver 17 for SQL Server](https://learn.microsoft.com/en-us/sql/connect/odbc/download-odbc-driver-for-sql-server)

**Linux/Ubuntu:**
```bash
sudo apt-get install -y msodbcsql17 unixodbc-dev
```

---

### 5. Run

```bash
python main.py
```

---

## Search Sources

The agent is **not limited to PSX**. Sources targeted per sector + year:

| Source | Query type |
|--------|-----------|
| PSX exchange portal | `site:dps.psx.com.pk`, `site:financials.psx.com.pk` |
| SECP filings | `site:secp.gov.pk` |
| Company IR pages | `investor relations annual report {year}` |
| General web — PDF | `filetype:pdf audited financial statements` |
| General web — Excel | `filetype:xlsx financial statements` |
| General web — Word | `filetype:docx annual report` |

---

## Adding or Editing Sectors

Edit the `SECTORS` dict in `config.py`:

```python
SECTORS = {
    "Steel": [
        "Steel",
        "Manufacture of basic iron and steel",
        "Manufacture of tubes pipes hollow profiles",
    ],
    # ...
}
```

No other files need to change.

---

## .gitignore additions

```
.env
gdrive_credentials.json
gdrive_token.json
downloads/
*.json
```
