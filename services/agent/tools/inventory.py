"""Tool: inventory_lookup — read medical-supply stock from the inventory manager.

Single responsibility: read stock. It calls the real service built in the
inventory project, ``GET /inventory/products`` (computed ``current_stock`` and
``stock_by_clinic``), and keeps the products whose name, SKU or category match
the query. That endpoint requires a logged-in user, so the coordinator's JWT is
forwarded; without one the tool reports an error instead of guessing.
Read-only: only GET requests.
"""
from __future__ import annotations

import re

from pydantic import ValidationError

from . import http
from .contracts import InventoryItem, InventoryLookupInput, InventoryLookupOutput

_STOPWORDS = {"do", "we", "have", "any", "of", "the", "a", "an", "in", "stock", "how", "many",
              "much", "is", "are", "there", "left", "units", "at", "for", "our", "clinic"}


def _terms(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9%.\-]+", text.lower())
    return [w.rstrip("s") if len(w) > 3 else w for w in words if w not in _STOPWORDS]


def _score(item: dict, terms: list[str]) -> int:
    haystack = " ".join(str(item.get(k, "")) for k in ("name", "sku", "category")).lower()
    return sum(term in haystack for term in terms)


def lookup_inventory(query: InventoryLookupInput, *, auth_token: str | None = None) -> InventoryLookupOutput:
    request = "GET /inventory/products"
    if not auth_token:
        return InventoryLookupOutput(status="error", request=request,
                                     message="No user credentials to call the inventory service")

    result = http.get_json("/inventory/products", auth_token=auth_token)

    def fail(status: str, message: str) -> InventoryLookupOutput:
        return InventoryLookupOutput(status=status, request=request, message=message,
                                     latency_ms=result.latency_ms)

    if result.error == "timeout":
        return fail("timeout", f"No response within {http.TOOL_TIMEOUT_SECONDS:g} s")
    if result.error:
        return fail("error", result.error)
    if result.status_code != 200 or not isinstance(result.json, list):
        return fail("error", f"HTTP {result.status_code}")

    terms = _terms(query.product_query)
    ranked = sorted(((s, row) for row in result.json if (s := _score(row, terms)) > 0),
                    key=lambda pair: pair[0], reverse=True)
    if not ranked:
        return fail("not_found", f"No product matches {query.product_query!r}")
    best = ranked[0][0]
    try:
        items = [InventoryItem.model_validate(row) for s, row in ranked if s == best][: query.limit]
    except ValidationError as exc:
        return fail("error", f"Unexpected response shape: {exc.error_count()} field errors")
    return InventoryLookupOutput(status="ok", request=request, items=items, latency_ms=result.latency_ms)
