"""
state.py
─────────────────────────────────────────────────────────────────────────────
LangGraph state definition shared by all nodes.
"""

from typing import Any, TypedDict


class AgentState(TypedDict, total=False):
    # ── Run identity ──────────────────────────────────────────────────────────
    run_id:  str            # UUID assigned once in main.py, passed to all nodes

    # ── Input ─────────────────────────────────────────────────────────────────
    sector:      str
    sub_sectors: list[str]

    # ── Pipeline data ─────────────────────────────────────────────────────────
    search_results:   list[dict]
    filtered_results: list[dict]
    downloaded:       list[dict]
    metadata_records: list[dict]

    # ── Errors / audit ────────────────────────────────────────────────────────
    errors: list[str]