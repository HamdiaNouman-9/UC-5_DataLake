"""
graph.py
─────────────────────────────────────────────────────────────────────────────
Assembles the LangGraph pipeline.

Pipeline:
  search → filter → download → reextract → metadata → storage → END

  reextract: reads actual file content for records where company/year
             could not be identified from URL/snippet alone. Discards
             records that are still unidentifiable after reading the file.
"""

from langgraph.graph import StateGraph, END

from state     import AgentState
from search    import search_node
from filter    import filter_node
from download  import download_node
from reextract import reextract_node
from metadata  import metadata_node
from storage   import storage_node


def build_graph():
    g = StateGraph(AgentState)

    g.add_node("search",    search_node)
    g.add_node("filter",    filter_node)
    g.add_node("download",  download_node)
    g.add_node("reextract", reextract_node)
    g.add_node("metadata",  metadata_node)
    g.add_node("storage",   storage_node)

    g.set_entry_point("search")
    g.add_edge("search",    "filter")
    g.add_edge("filter",    "download")
    g.add_edge("download",  "reextract")
    g.add_edge("reextract", "metadata")
    g.add_edge("metadata",  "storage")
    g.add_edge("storage",   END)

    return g.compile()