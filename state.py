"""
state.py — Shared LangGraph state schema.

Fields are populated progressively as data flows through the pipeline:
  search.py     → populates  search_results
  filter.py     → populates  filtered_results
  download.py   → populates  downloaded
  reextract.py  → updates    downloaded  (fills in Unknown records)
  metadata.py   → populates  metadata_records
  storage.py    → updates    metadata_records  (adds DB id, Drive links)
"""

from typing import TypedDict, List, Any


class AgentState(TypedDict):
    run_id:           str          # UUID for this pipeline run
    sector:           str          # e.g. "Cement"
    sub_sectors:      List[str]    # sub-sector labels for this sector run
    log:              Any          # ProcessingLogger instance

    search_results:   List[dict]
    filtered_results: List[dict]
    downloaded:       List[dict]
    metadata_records: List[dict]

    errors:           List[str]