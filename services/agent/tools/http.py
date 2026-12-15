"""Read-only HTTP access to HealthCore's own API for the agent's tools.

This module only knows how to send GET requests: there is no POST/PUT/PATCH/
DELETE helper, so a tool built on it can't change tickets or stock.

- Base URL: ``AGENT_INTERNAL_API_URL`` (default http://127.0.0.1:8000, the API
  calling itself inside the same container/process).
- Timeout: ``TOOL_TIMEOUT_SECONDS = 4.0`` for connect + read (override with
  the env var of the same name). A slow service fails fast instead of hanging
  the graph.
- Auth: the caller's bearer token, passed per call (never stored, never
  hardcoded). The agent forwards the coordinator's own JWT, so a tool can only
  read what that user could read in the backoffice.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass

import httpx

TOOL_TIMEOUT_SECONDS = float(os.getenv("TOOL_TIMEOUT_SECONDS", "4.0"))
INTERNAL_API_URL = os.getenv("AGENT_INTERNAL_API_URL", "http://127.0.0.1:8000").rstrip("/")

# Tests swap this for an httpx.MockTransport; production uses the real network.
_transport: httpx.BaseTransport | None = None


@dataclass
class GetResult:
    status_code: int | None   # None = no HTTP response (timeout / connection error)
    json: object | None
    error: str | None         # "timeout" | "unreachable" | "invalid_json" | None
    latency_ms: float


def get_json(path: str, *, params: dict | None = None, auth_token: str | None = None) -> GetResult:
    """GET {INTERNAL_API_URL}{path}. Never raises: failures come back in GetResult."""
    headers = {"Accept": "application/json", "X-Requested-By": "healthcore-agent"}
    if auth_token:
        headers["Authorization"] = f"Bearer {auth_token}"
    started = time.perf_counter()
    try:
        with httpx.Client(base_url=INTERNAL_API_URL, timeout=httpx.Timeout(TOOL_TIMEOUT_SECONDS),
                          transport=_transport, follow_redirects=False) as client:
            response = client.get(path, params=params, headers=headers)
    except httpx.TimeoutException:
        return GetResult(None, None, "timeout", _ms(started))
    except httpx.HTTPError as exc:
        return GetResult(None, None, f"unreachable: {type(exc).__name__}", _ms(started))
    try:
        body = response.json()
    except ValueError:
        return GetResult(response.status_code, None, "invalid_json", _ms(started))
    return GetResult(response.status_code, body, None, _ms(started))


def _ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 1)
