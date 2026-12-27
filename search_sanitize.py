"""Sanitize a REST search query with mempalace's ``sanitize_query``, as its MCP search tool does.

A caller can paste a system prompt ahead of its question. Every route that searches must search the cleaned
query and say what changed (mempalace#783; Flow 6a099671). A sanitizer that cannot run refuses the search:
the raw query is never searched in its place.
"""
from __future__ import annotations

from fastapi import HTTPException


def sanitize(query: str) -> tuple[str, dict | None]:
    """``(clean_query, report)``; ``report`` is None when the query was not changed.

    The report has the keys of ``tool_search``'s ``sanitizer`` block in the installed mempalace: everything
    ``sanitize_query`` returns but ``was_sanitized``. Raises HTTPException 503 when the sanitizer is missing."""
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


def attach_report(response, report: dict | None):
    """Put ``report`` on a search response (a dict; a JSON-RPC envelope is passed on as it is).

    A response from the MCP tool can carry the tool's own report: it sanitized the cleaned query again, and a
    second pass can change it. Then the report names the query the tool searched."""
    if report is None or not isinstance(response, dict) or "jsonrpc" in response:
        return response
    second = response.get("sanitizer")
    searched = second.get("clean_query") if isinstance(second, dict) else None
    if isinstance(searched, str) and searched != report["clean_query"]:
        report = {**report, "clean_query": searched, "clean_length": len(searched)}
    response["query_sanitized"] = True
    response["sanitizer"] = report
    return response
