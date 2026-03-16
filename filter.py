"""
filter.py  — Node 2
─────────────────────────────────────────────────────────────────────────────
Two-pass LLM processing:

  Pass 1 — Classification
    For each search result decide:
      • Is this an actual financial statement document?
      • Extract raw company name, year, doc_type

  Pass 2 — LLM dedup
    Asks DeepSeek which extracted names refer to the same real Pakistani
    company and merges them to a single canonical PSX/SECP registered name.
    Uses actual LLM knowledge — handles tickers, abbreviations, and aliases.
"""

import re
import json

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

BATCH_SIZE = 20

# ── Pass 1: Classification prompt ─────────────────────────────────────────────
_CLASSIFY_SYSTEM = """You are a document classifier for Pakistani company financial statements.

For each numbered search result decide:
1. Is it an ACTUAL financial statement document?
   ACCEPT: annual report, audited financials, half-yearly report, quarterly
   report/accounts, balance sheet, income statement, cash flow — in ANY
   format (PDF, Excel, Word, HTML viewer page).

2. Extract the raw COMPANY NAME (the actual Pakistani company — NOT the portal,
   exchange, or government body name).
   For PSX portal URLs (dps.psx.com.pk, financials.psx.com.pk) extract the
   company name from the document title, not the domain.

3. Best-guess the FINANCIAL YEAR (e.g. "2023", "2024").
   Use title, snippet, or URL clues. Use "unknown" only if truly impossible.

4. Classify DOCUMENT TYPE (pick one):
   annual_report | audited_accounts | half_yearly | quarterly |
   financial_statements | unknown

SPECIAL ACCEPTANCE RULES — these override the general rules above:

  PSX PORTAL URLS (financials.psx.com.pk, dps.psx.com.pk):
    ALWAYS accept — these are official Pakistani company filings by definition.
    Extract company from title/snippet. If still unknown set company="Unknown"
    and accept anyway — do NOT reject just because company name is unclear.

  COMPANY NAME IN TITLE:
    If the title contains a proper registered company name ending with a legal
    suffix ("Limited", "Ltd", "Pvt Ltd", "Private Limited") → ALWAYS accept,
    regardless of source domain. This applies to all sectors.

  SECP URLS (secp.gov.pk):
    ACCEPT if the title contains a specific company name (e.g. "Hira Textile
    Mills Limited | SECP" or "Schon Textiles Limited").
    REJECT if it is SECP institutional content: press releases, circulars,
    SECP's own annual report, ESG guides, newsletters, policy documents.

Return ONLY a valid JSON array for RELEVANT documents — no preamble, no
markdown fences. Empty array [] if nothing qualifies. Example:
[
  {"index": 0, "company": "Lucky Cement Limited",   "year": "2023", "doc_type": "annual_report"},
  {"index": 3, "company": "DG Khan Cement Company", "year": "2022", "doc_type": "audited_accounts"}
]

EXCLUDE: news articles, general sector pages, broker research, rating agency
reports, press releases, sector study reports, government policy PDFs,
non-Pakistani companies, SECP institutional content (see above)."""




def _classify_batch(batch: list[dict], sector: str) -> tuple[list[dict], list[dict]]:
    """Pass 1: classify a batch and return (accepted, rejected) records."""
    results_text = "\n\n".join(
        f"[{i}] URL: {r.get('url', '')}\n"
        f"Title: {r.get('title', '')}\n"
        f"Snippet: {r.get('content', '')[:250]}"
        for i, r in enumerate(batch)
    )
    user_msg = f"Sector: {sector}\n\nSearch Results:\n{results_text}"

    response = _llm.invoke([
        SystemMessage(content=_CLASSIFY_SYSTEM),
        HumanMessage(content=user_msg),
    ])
    text  = response.content.strip()
    match = re.search(r'\[.*?\]', text, re.DOTALL)

    accepted_indices = set()
    accepted = []

    if match:
        parsed = json.loads(match.group())
        for item in parsed:
            idx = item.get("index")
            if idx is not None and idx < len(batch):
                enriched = dict(batch[idx])
                enriched["extracted_company"] = item.get("company",  "Unknown")
                enriched["extracted_year"]    = item.get("year",     "unknown")
                enriched["doc_type"]          = item.get("doc_type", "unknown")
                accepted_indices.add(idx)
                accepted.append(enriched)

    rejected = [batch[i] for i in range(len(batch)) if i not in accepted_indices]
    return accepted, rejected






# ── Pass 2: LLM dedup ───────────────────────────────────────────────────────────

_DEDUP_SYSTEM = """You are an expert on Pakistani listed companies registered with PSX (Pakistan Stock Exchange) and SECP.

You will be given a list of company names extracted from financial documents.
Your job is to identify which names refer to the SAME real-world company and group them together.

Rules:
- Base your decision on ACTUAL knowledge of Pakistani companies — not just string similarity.
  For example: "Pak Cement" and "Pakistan Cement" might sound similar but could be different companies.
  "DGKC" and "D.G. Khan Cement Company Limited" ARE the same company.
- Only merge names you are CONFIDENT refer to the same registered entity.
- If you are not sure, keep them separate — do NOT guess.
- For each group, pick the most official PSX/SECP registered name as the canonical name.
- Names that are clearly unique companies should appear as single-item groups.

Return ONLY a valid JSON array of groups. Each group is an object with:
  - "canonical": the official registered name to use
  - "aliases": list of all input names that map to this canonical (including the canonical itself)

Example input:  ["Lucky Cement Limited", "Lucky Cement", "DGKC", "D.G. Khan Cement Company Limited", "Kohat Cement Company Limited"]
Example output:
[
  {"canonical": "Lucky Cement Limited",             "aliases": ["Lucky Cement Limited", "Lucky Cement"]},
  {"canonical": "D.G. Khan Cement Company Limited", "aliases": ["DGKC", "D.G. Khan Cement Company Limited"]},
  {"canonical": "Kohat Cement Company Limited",     "aliases": ["Kohat Cement Company Limited"]}
]

No preamble, no markdown fences. Return only the JSON array."""


def _llm_dedup_names(records: list[dict]) -> list[dict]:
    """
    Pass 3: ask DeepSeek to identify which extracted company names refer to
    the same real Pakistani company, and merge them to a single canonical name.
    Uses actual LLM knowledge of PSX/SECP companies — not string similarity.
    """
    unique_names = list({
        r["extracted_company"]
        for r in records
        if r.get("extracted_company") and r["extracted_company"] not in ("Unknown", "")
    })

    if len(unique_names) < 2:
        return records

    print(f"  [filter] LLM dedup — checking {len(unique_names)} unique company names for duplicates…")

    try:
        response = _llm.invoke([
            SystemMessage(content=_DEDUP_SYSTEM),
            HumanMessage(content=f"Company names to deduplicate:\n{json.dumps(unique_names, ensure_ascii=False)}"),
        ])
        text  = response.content.strip()
        match = re.search(r'\[.*\]', text, re.DOTALL)
        if not match:
            print("  [filter] LLM dedup returned no valid JSON — skipping")
            return records

        groups: list[dict] = json.loads(match.group())

        # Build alias → canonical map
        merge_map: dict[str, str] = {}
        for group in groups:
            canonical = group.get("canonical", "").strip()
            aliases   = group.get("aliases", [])
            if not canonical:
                continue
            for alias in aliases:
                alias = alias.strip()
                if alias and alias != canonical:
                    merge_map[alias] = canonical
                    print(f"  [filter] dedup-merge: {alias!r} → {canonical!r}")

        if not merge_map:
            print("  [filter] LLM dedup — no duplicates found, all names are distinct")
            return records

        # Apply merge map to records
        merged_count = 0
        for r in records:
            current   = r.get("extracted_company", "Unknown")
            canonical = merge_map.get(current)
            if canonical:
                r["raw_company_name"]  = r.get("raw_company_name") or current
                r["extracted_company"] = canonical
                merged_count += 1

        print(f"  [filter] LLM dedup merged {merged_count} records to canonical names")

    except Exception as exc:
        print(f"  [filter] LLM dedup failed (keeping names as-is): {exc}")

    return records


def filter_node(state: AgentState) -> AgentState:
    """
    Pass 1: classify and extract company/year/doc_type per result.
    Pass 2: LLM dedup — merge aliases of the same company to one canonical name.
    """
    results = state["search_results"]
    errors  = list(state.get("errors", []))
    log     = state.get("log")

    if not results:
        print("  [filter] no results to classify")
        return {**state, "filtered_results": []}

    accepted_all: list[dict] = []
    rejected_all: list[dict] = []

    # ── Pass 1: Classification ─────────────────────────────────────────────
    for batch_start in range(0, len(results), BATCH_SIZE):
        batch = results[batch_start : batch_start + BATCH_SIZE]
        try:
            accepted, rejected = _classify_batch(batch, state["sector"])
            accepted_all.extend(accepted)
            rejected_all.extend(rejected)
        except Exception as exc:
            errors.append(f"filter classify error at offset {batch_start}: {exc}")
            # Keep batch unclassified rather than losing results
            for r in batch:
                r.setdefault("extracted_company", "Unknown")
                r.setdefault("extracted_year",    "unknown")
                r.setdefault("doc_type",          "unknown")
                r.setdefault("raw_company_name",  "Unknown")
                accepted_all.append(r)

    print(f"  [filter] {len(results)} raw → {len(accepted_all)} accepted  "
          f"| {len(rejected_all)} rejected")

    # ── Pass 2: LLM dedup ────────────────────────────────────────────────
    accepted_all = _llm_dedup_names(accepted_all)

    # ── Log per-document outcomes ─────────────────────────────────────────
    if log:
        for r in accepted_all:
            log.info("filter", "filter_accepted",
                     f"{r.get('extracted_company')} | {r.get('extracted_year')} | {r.get('doc_type')}",
                     rec={
                         "company":    r.get("extracted_company"),
                         "year":       r.get("extracted_year"),
                         "doc_type":   r.get("doc_type"),
                         "source_url": r.get("url"),
                         "filename":   r.get("title", "")[:80],
                     })
        for r in rejected_all:
            log.warn("filter", "filter_rejected",
                     f"Rejected: {r.get('title', r.get('url', ''))[:80]}",
                     rec={"source_url": r.get("url"), "filename": r.get("title", "")[:80]})
        log.flush()

    return {**state, "filtered_results": accepted_all, "errors": errors}