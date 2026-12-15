"""Tool: incident_lookup — read support tickets from the incident manager.

Single responsibility: read incidents. It calls the real service built in the
incidents project:

- one ticket:  GET /api/incidents/{ticket_id}
- filtered:    GET /api/incidents?status=&category=&branch=&origin=

The incident endpoints have no authentication today (see routes/incidents.py);
the coordinator's token is forwarded anyway, so nothing changes if auth is
added later. Read-only: only GET requests (tools/http.py has no other verb).
"""
from __future__ import annotations

from pydantic import ValidationError

from . import http
from .contracts import TicketLookupInput, TicketLookupOutput, TicketRecord


def lookup_tickets(query: TicketLookupInput, *, auth_token: str | None = None) -> TicketLookupOutput:
    if query.ticket_id is not None:
        path, params = f"/api/incidents/{query.ticket_id}", None
    else:
        path, params = "/api/incidents", query.filters()
    request = f"GET {path}" + (f"?{'&'.join(f'{k}={v}' for k, v in params.items())}" if params else "")

    result = http.get_json(path, params=params, auth_token=auth_token)

    def fail(status: str, message: str) -> TicketLookupOutput:
        return TicketLookupOutput(status=status, request=request, message=message,
                                  latency_ms=result.latency_ms)

    if result.error == "timeout":
        return fail("timeout", f"No response within {http.TOOL_TIMEOUT_SECONDS:g} s")
    if result.error:
        return fail("error", result.error)
    if result.status_code == 404 and query.ticket_id is not None:
        return fail("not_found", f"Ticket {query.ticket_id} does not exist")
    if result.status_code != 200:
        return fail("error", f"HTTP {result.status_code}")

    try:
        if query.ticket_id is not None:
            tickets = [TicketRecord.model_validate(result.json)]
            total = 1
        else:
            rows = result.json if isinstance(result.json, list) else []
            total = len(rows)
            tickets = [TicketRecord.model_validate(r) for r in rows[: query.limit]]
    except ValidationError as exc:
        return fail("error", f"Unexpected response shape: {exc.error_count()} field errors")

    return TicketLookupOutput(status="ok", request=request, tickets=tickets,
                              total_matches=total, latency_ms=result.latency_ms)
