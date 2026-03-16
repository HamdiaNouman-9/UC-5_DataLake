"""
test_tavily.py  — Quick Tavily API diagnostic
Run this to check if your Tavily key works and what it returns.
"""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config
from langchain_tavily import TavilySearch

print(f"TAVILY_API_KEY loaded: {'YES ✓' if config.TAVILY_API_KEY else 'NO ✗ — key is empty!'}")
print(f"Key starts with: {config.TAVILY_API_KEY[:8]}..." if config.TAVILY_API_KEY else "")
print()

if not config.TAVILY_API_KEY:
    print("❌ TAVILY_API_KEY is missing from your .env file.")
    print("   Get a free key at https://app.tavily.com")
    sys.exit(1)

# Test with a single simple query
test_query = "Lucky Cement Pakistan annual report 2023"
print(f"Testing query: '{test_query}'")
print("-" * 60)

try:
    tavily = TavilySearch(
        api_key=config.TAVILY_API_KEY,
        max_results=3,
        search_depth="basic",
    )
    raw = tavily.invoke(test_query)
    results = raw if isinstance(raw, list) else raw.get("results", [])

    if results:
        print(f"✅ Tavily returned {len(results)} results:")
        for r in results:
            print(f"  • {r.get('title', 'no title')[:60]}")
            print(f"    {r.get('url', '')[:80]}")
    else:
        print("⚠️  Tavily returned 0 results for this query.")
        print(f"   Raw response: {raw}")

except Exception as e:
    print(f"❌ Tavily call failed: {e}")
    print()
    print("Common causes:")
    print("  1. Invalid API key — check https://app.tavily.com")
    print("  2. Free plan exhausted (1000 searches/month)")
    print("  3. Network/firewall blocking outbound requests")