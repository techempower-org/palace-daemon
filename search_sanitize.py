"""Sanitize a REST search query with mempalace's ``sanitize_query``, as its MCP search tool does.

A caller can paste a system prompt ahead of its question. Every route that searches must search the cleaned
query and say what changed (mempalace#783; Flow 6a099671). A sanitizer that cannot run refuses the search:
the raw query is never searched in its place.
"""
from __future__ import annotations

import asyncio
import concurrent.futures as _futures
import json

from fastapi import HTTPException

FLAG_HEADER = "X-Palace-Query-Sanitized"
COUNTS_HEADER = "X-Palace-Sanitizer"
MAX_COUNTS_CHARS = 900  # keeps both headers, names included, under 1 KB
# Sanitizing takes under 2 ms up to this length, so a query this short stays on the event loop.
INLINE_CHARS = 500
# Longer ones get their own two threads: the time grows with the square of the length for some texts, and they must
# not hold up the loop or a thread of another pool. A thread does not help while one regex runs: it holds the
# interpreter lock to its end, and that is mempalace's to bound.
_EXECUTOR = _futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="palace-sanitize")


def sanitize(query: str) -> tuple[str, dict | None]:
    """``(clean_query, report)``; ``report`` is None when the query was not changed.

    The report has the keys of ``tool_search``'s ``sanitizer`` block in the installed mempalace: everything
    ``sanitize_query`` returns but ``was_sanitized``. Whitespace trimmed at the ends is no change to report, by
    mempalace's own rule. Raises HTTPException 503 when the sanitizer is missing."""
    try:
        from mempalace.query_sanitizer import sanitize_query
    except ImportError as e:
        raise HTTPException(
            status_code=503,
            detail="search refused: mempalace's query sanitizer (mempalace.query_sanitizer) is not installed",
        ) from e
    result = sanitize_query(query)
    report = {k: v for k, v in result.items() if k != "was_sanitized"} if result["was_sanitized"] else None
    return result["clean_query"], report


async def sanitize_off_loop(query: str) -> tuple[str, dict | None]:
    """``sanitize``, with a long query on a thread of its own pool so the event loop goes on meanwhile."""
    if len(query) <= INLINE_CHARS:
        return sanitize(query)
    return await asyncio.get_running_loop().run_in_executor(_EXECUTOR, sanitize, query)


def searched_query(response, clean: str) -> str:
    """The query the MCP tool searched: it sanitizes the cleaned query again, and a second pass can change it."""
    second = response.get("sanitizer") if isinstance(response, dict) else None
    searched = second.get("clean_query") if isinstance(second, dict) else None
    return searched if isinstance(searched, str) and searched else clean


def report_headers(report: dict) -> dict[str, str]:
    """``report`` as response headers, for a route whose body has no place for it.

    Only the report's numbers and flags are sent: a text value can hold the query, and headers get logged.
    Counts too long for a header are left out; the flag header is always there."""
    counts = json.dumps({k: v for k, v in report.items() if isinstance(v, int)}, separators=(",", ":"))
    headers = {FLAG_HEADER: "1"}
    if len(counts) <= MAX_COUNTS_CHARS:
        headers[COUNTS_HEADER] = counts
    return headers


def attach_report(response, report: dict | None):
    """Put ``report`` on a search response (a dict; a JSON-RPC envelope is passed on as it is).

    When the tool's own second pass changed the query, the report names the one the tool searched."""
    if report is None or not isinstance(response, dict) or "jsonrpc" in response:
        return response
    searched = searched_query(response, report["clean_query"])
    if searched != report["clean_query"]:
        report = {**report, "clean_query": searched, "clean_length": len(searched)}
    response["query_sanitized"] = True
    response["sanitizer"] = report
    return response
