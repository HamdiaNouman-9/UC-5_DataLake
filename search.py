"""
search.py  — Node 1
─────────────────────────────────────────────────────────────────────────────
Fires broad + targeted Tavily search queries to discover financial documents.

Parallelised with ThreadPoolExecutor — SEARCH_WORKERS queries run concurrently.
Results are URL-deduplicated using a thread-safe lock before being returned.

Sources targeted:
  • PSX exchange portal      dps.psx.com.pk / financials.psx.com.pk
  • SECP filings             secp.gov.pk
  • Company IR / websites    general web queries
  • Direct filetype hunts    filetype:pdf / xlsx / xls / docx
"""

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from langchain_tavily import TavilySearch

import config
from state import AgentState

# ── Concurrency ───────────────────────────────────────────────────────────────
SEARCH_WORKERS = 3
_RATE_DELAY = 1.1
_rate_limiter = threading.Semaphore(1)

os.environ["OPENAI_API_KEY"] = config.OPENROUTER_API_KEY

def _make_tavily():
    return TavilySearch(
        api_key=config.TAVILY_API_KEY,
        max_results=8,
        search_depth="advanced",
        include_raw_content=False,
    )

def _build_queries(sector: str, sub_sectors: list[str]) -> list[str]:
    queries = []

    for year in config.YEARS:
        queries += [
            f"Pakistan {sector} company annual report {year} filetype:pdf",
            f"Pakistan {sector} limited annual report {year}",
            f'"{sector}" Pakistan "annual report" {year}',
            f"Pakistan {sector} audited financial statements {year} filetype:pdf",
            f"Pakistan {sector} audited accounts {year}",
            f"Pakistan {sector} financial statements {year} filetype:xlsx",
            f"Pakistan {sector} quarterly accounts {year} filetype:xlsx",
            f"Pakistan {sector} financial statements {year} filetype:xls",
            f"Pakistan {sector} annual report {year} filetype:docx",
            f"Pakistan {sector} half yearly report {year} filetype:pdf",
            f"Pakistan {sector} quarterly report {year} filetype:pdf",
            f"site:dps.psx.com.pk {sector} annual report {year}",
            f"site:financials.psx.com.pk {sector} {year}",
            f"site:secp.gov.pk {sector} annual report {year}",
            f"{sector} Pakistan investor relations annual report {year}",
            f"{sector} Pakistan IR financial results {year}",
        ]

    for sub in sub_sectors:
        for year in config.YEARS:
            queries += [
                f"Pakistan {sub} company annual report {year} filetype:pdf",
                f"Pakistan {sub} audited financial statements {year}",
                f"Pakistan {sub} financial statements {year} filetype:xlsx",
                f"site:dps.psx.com.pk {sub} {year}",
            ]

    return queries

def _run_query(query: str) -> tuple[str, list[dict], str | None]:
    """Execute a single Tavily query in its own thread."""
    with _rate_limiter:
        try:
            tavily = _make_tavily()
            raw = tavily.invoke(query)
            results = raw if isinstance(raw, list) else raw.get("results", [])
            time.sleep(_RATE_DELAY)
            return query, results, None
        except Exception as exc:
            time.sleep(_RATE_DELAY)
            return query, [], str(exc)

def search_node(state: AgentState) -> AgentState:
    """
    Fire all queries concurrently with audit logging.
    """
    logger = state.get("logger")
    if logger:
        logger.start_step("search", {"sector": state["sector"], "sub_sectors": state["sub_sectors"]})

    sector = state["sector"]
    sub_sectors = state["sub_sectors"]
    errors = list(state.get("errors", []))
    all_results = []
    seen_urls = set()
    lock = threading.Lock()

    queries = _build_queries(sector, sub_sectors)
    print(f"  [search] {len(queries)} queries — {SEARCH_WORKERS} concurrent workers")

    if logger:
        logger.log("search", "INFO", f"Generated {len(queries)} search queries")

    with ThreadPoolExecutor(max_workers=SEARCH_WORKERS) as executor:
        futures = {executor.submit(_run_query, q): q for q in queries}

        for future in as_completed(futures):
            query, results, error = future.result()

            if error:
                errors.append(f"search error | query='{query}' | {error}")
                if logger:
                    logger.log("search", "ERROR", f"Query failed: {query[:100]}",
                              {"error": error})
                continue

            new = 0
            with lock:
                for r in results:
                    url = r.get("url", "")
                    if not url or url in seen_urls:
                        continue
                    seen_urls.add(url)
                    r["search_query"] = query
                    r["discovered_at"] = datetime.utcnow().isoformat()
                    all_results.append(r)
                    new += 1

                    if logger:
                        logger.log_url_result("search", url, "discovered",
                                            details={"title": r.get("title", "")[:100]})

            if new:
                print(f"    +{new:>2}  '{query[:72]}'")

    print(f"  [search] done — {len(all_results)} unique raw results")

    if logger:
        logger.end_step("search", records_in=len(queries), records_out=len(all_results),
                       details={"unique_urls": len(all_results), "errors": len(errors)})

    return {**state, "search_results": all_results, "errors": errors}