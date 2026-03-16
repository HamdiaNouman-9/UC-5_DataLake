"""
reextract.py  — Node 3.5  (between download and metadata)
─────────────────────────────────────────────────────────────────────────────
For records where the filter could not identify the company or year from the
URL/snippet alone (extracted_company="Unknown" or extracted_year="unknown"),
this node reads the actual downloaded file content and asks DeepSeek to
extract the metadata properly.

Approach per file:
  PDF  — extract first 3 pages of text via pdfplumber
  XLSX/XLS — read first sheet, first 20 rows via openpyxl/xlrd
  DOCX — read first 500 words via python-docx

If extraction succeeds and company is identified → update the record.
If still unidentifiable after reading the file → discard the record entirely
(no point storing a file we can't attribute to any company).

Only processes files where download_ok=True and
(extracted_company is unknown OR extracted_year is unknown).
All other records pass through unchanged.
"""

import json
import re
from pathlib import Path

from langchain_openai import ChatOpenAI
from langchain_core.messages import HumanMessage, SystemMessage

import config
from state import AgentState

# ── LLM ───────────────────────────────────────────────────────────────────────
_llm = ChatOpenAI(
    model="deepseek/deepseek-chat",
    api_key=config.OPENROUTER_API_KEY,
    base_url="https://openrouter.ai/api/v1",
    default_headers={
        "HTTP-Referer": "https://github.com/uc5-fs-agent",
        "X-Title":      "UC5-FS-Agent",
    },
)

_EXTRACT_SYSTEM = """You are an expert at reading Pakistani company financial documents.

Given an extract from a financial document, identify:
1. COMPANY NAME — the Pakistani company that published this document
   (not the auditor, not the exchange, not a government body)
2. FINANCIAL YEAR — the year this document covers (e.g. "2023", "2024")
3. DOCUMENT TYPE — one of:
   annual_report | audited_accounts | half_yearly | quarterly |
   financial_statements | unknown

Rules:
- If this is clearly NOT a Pakistani company financial statement
  (e.g. it's a UN report, Indian company, US govt data, broker research),
  return null for company.
- Extract year from headings like "Year ended June 30, 2023" or
  "Quarter ended September 30, 2024" → year = "2023" or "2024"
- Return ONLY valid JSON, no preamble:
  {"company": "Lucky Cement Limited", "year": "2023", "doc_type": "annual_report"}
  or if unidentifiable:
  {"company": null, "year": "unknown", "doc_type": "unknown"}"""


# ── Content extractors ────────────────────────────────────────────────────────
def _extract_pdf_text(path: Path, max_pages: int = 3) -> str:
    try:
        import pdfplumber
        text_parts = []
        with pdfplumber.open(str(path)) as pdf:
            for page in pdf.pages[:max_pages]:
                t = page.extract_text()
                if t:
                    text_parts.append(t)
        return "\n".join(text_parts)[:3000]
    except Exception as exc:
        return f"[PDF extraction failed: {exc}]"


def _extract_xlsx_text(path: Path) -> str:
    try:
        import openpyxl
        wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
        ws = wb.active
        rows = []
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i >= 20:
                break
            row_text = "  |  ".join(str(c) for c in row if c is not None)
            if row_text.strip():
                rows.append(row_text)
        wb.close()
        return "\n".join(rows)[:3000]
    except Exception:
        # fallback for .xls
        try:
            import xlrd
            wb = xlrd.open_workbook(str(path))
            ws = wb.sheet_by_index(0)
            rows = []
            for i in range(min(20, ws.nrows)):
                row_text = "  |  ".join(str(ws.cell_value(i, j))
                                        for j in range(ws.ncols)
                                        if ws.cell_value(i, j))
                if row_text.strip():
                    rows.append(row_text)
            return "\n".join(rows)[:3000]
        except Exception as exc:
            return f"[Excel extraction failed: {exc}]"


def _extract_docx_text(path: Path) -> str:
    try:
        from docx import Document
        doc = Document(str(path))
        text = "\n".join(p.text for p in doc.paragraphs[:40] if p.text.strip())
        return text[:3000]
    except Exception as exc:
        return f"[DOCX extraction failed: {exc}]"


def _extract_text(path: Path, ext: str) -> str:
    if ext == ".pdf":
        return _extract_pdf_text(path)
    elif ext in (".xlsx", ".xls"):
        return _extract_xlsx_text(path)
    elif ext in (".docx", ".doc"):
        return _extract_docx_text(path)
    return ""


# ── LLM call ──────────────────────────────────────────────────────────────────
def _llm_extract(text: str, url: str) -> dict | None:
    """Ask DeepSeek to extract company/year/doc_type from file content."""
    try:
        user_msg = f"Source URL: {url}\n\nDocument extract:\n{text}"
        response = _llm.invoke([
            SystemMessage(content=_EXTRACT_SYSTEM),
            HumanMessage(content=user_msg),
        ])
        raw   = response.content.strip()
        match = re.search(r'\{.*?\}', raw, re.DOTALL)
        if not match:
            return None
        return json.loads(match.group())
    except Exception:
        return None


# ── Node ──────────────────────────────────────────────────────────────────────
def reextract_node(state: AgentState) -> AgentState:
    """
    Re-extract metadata from file content for Unknown records.
    Discards records that are still unidentifiable after reading the file.
    """
    downloaded = state["downloaded"]
    errors     = list(state.get("errors", []))
    updated    = []

    needs_reextract = [
        r for r in downloaded
        if r.get("download_ok")
        and r.get("local_path")
        and not r.get("duplicate_of")
        and not r.get("skipped_db")
        and (
            (r.get("extracted_company") or "").lower() in ("unknown", "")
            or (r.get("extracted_year") or "").lower() in ("unknown", "")
        )
    ]

    passthrough = [r for r in downloaded if r not in needs_reextract]

    print(f"  [reextract] {len(needs_reextract)} unknown records to re-examine "
          f"| {len(passthrough)} pass through unchanged")

    recovered = 0
    discarded = 0

    for r in needs_reextract:
        path = Path(r["local_path"])
        ext  = r.get("file_ext", path.suffix.lower())
        url  = r.get("url", "")

        # Extract text from the actual file
        text = _extract_text(path, ext)

        if not text or text.startswith("["):
            # Extraction failed — discard
            print(f"    [discard] extraction failed — {path.name}")
            discarded += 1
            continue

        # Ask LLM to identify the document
        result = _llm_extract(text, url)

        if not result or not result.get("company"):
            # Still unidentifiable — discard
            print(f"    [discard] still unidentifiable — {path.name}")
            # Clean up the file since we can't attribute it
            try:
                path.unlink()
            except Exception:
                pass
            discarded += 1
            continue

        # Update the record with extracted metadata
        company  = result["company"].strip()
        year     = result.get("year", "unknown").strip()
        doc_type = result.get("doc_type", "unknown").strip()

        r["extracted_company"] = company
        r["extracted_year"]    = year if year != "unknown" else r.get("extracted_year", "unknown")
        r["doc_type"]          = doc_type if doc_type != "unknown" else r.get("doc_type", "unknown")

        print(f"    [recovered] {company} | {year} | {doc_type} — {path.name}")
        recovered += 1
        updated.append(r)

    print(f"  [reextract] {recovered} recovered  |  {discarded} discarded")

    # Combine: passthrough records + successfully recovered records
    final = passthrough + updated
    return {**state, "downloaded": final, "errors": errors}


# ── NOTE: reextract_node already logs inline via print ───────────────────────
# Patch the node to also write to pipeline_logs
_original_reextract_node = reextract_node

def reextract_node(state: AgentState) -> AgentState:
    result = _original_reextract_node(state)
    log    = state.get("log")
    if not log:
        return result

    downloaded_before = {r.get("url"): r for r in state.get("downloaded", [])}
    downloaded_after  = {r.get("url"): r for r in result.get("downloaded", [])}

    # Recovered records — in after but not before, or company changed
    for url, r in downloaded_after.items():
        prev = downloaded_before.get(url, {})
        was_unknown = (prev.get("extracted_company") or "").lower() in ("unknown", "")
        now_known   = (r.get("extracted_company") or "").lower() not in ("unknown", "")
        if was_unknown and now_known:
            log.info("reextract", "reextract_recovered",
                     f"Recovered: {r.get('extracted_company')} | {r.get('extracted_year')}",
                     rec={
                         "company":  r.get("extracted_company"),
                         "year":     r.get("extracted_year"),
                         "doc_type": r.get("doc_type"),
                         "source_url": url,
                         "filename": r.get("filename", ""),
                         "content_hash": r.get("content_hash", ""),
                     })

    # Discarded records — in before but not after
    for url, r in downloaded_before.items():
        if url not in downloaded_after and r.get("download_ok"):
            log.warn("reextract", "reextract_discarded",
                     f"Discarded — could not identify company from file content",
                     rec={"source_url": url, "filename": r.get("filename", "")})

    log.flush()
    return result