"""Typed input/output contracts for the agent's tools.

The output fields mirror what the real services return:
- incidents: ``IncidentResponse`` / ``IncidentListItem`` (services/api/schemas.py)
- inventory: ``MedicalSupplyResponse`` (services/api/schemas.py)

Every output carries a ``status`` so the graph can route to the fallback path
without guessing: ``ok`` (data came back, possibly an empty list),
``not_found`` (the ticket/product doesn't exist), ``timeout`` or ``error``.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator

ToolStatus = Literal["ok", "not_found", "timeout", "error"]


# --------------------------------------------------------------------------- #
# Incident manager (support tickets)
# --------------------------------------------------------------------------- #
class TicketLookupInput(BaseModel):
    """Either one ticket by id, or a filtered list (same filters as GET /api/incidents)."""

    ticket_id: Optional[int] = Field(default=None, ge=1)
    status: Optional[str] = None
    category: Optional[str] = None
    branch: Optional[str] = None
    origin: Optional[str] = None
    limit: int = Field(default=5, ge=1, le=20)

    @model_validator(mode="after")
    def _needs_id_or_filter(self) -> "TicketLookupInput":
        if self.ticket_id is None and not any((self.status, self.category, self.branch, self.origin)):
            raise ValueError("Give a ticket_id or at least one filter.")
        return self

    def filters(self) -> dict[str, str]:
        return {k: v for k, v in {"status": self.status, "category": self.category,
                                  "branch": self.branch, "origin": self.origin}.items() if v}


class TicketRecord(BaseModel):
    id: int
    title: str
    category: str
    status: str
    origin: str
    branch: str
    created_at: datetime
    updated_at: Optional[datetime] = None  # only in the detail endpoint


class TicketLookupOutput(BaseModel):
    tool: Literal["incident_lookup"] = "incident_lookup"
    status: ToolStatus
    request: str                      # e.g. "GET /api/incidents/482"
    tickets: list[TicketRecord] = Field(default_factory=list)
    total_matches: int = 0            # list queries: matches before `limit`
    message: Optional[str] = None     # why it failed (for the trace, never for the user)
    latency_ms: float = 0.0


# --------------------------------------------------------------------------- #
# Inventory manager (medical supplies stock)
# --------------------------------------------------------------------------- #
class InventoryLookupInput(BaseModel):
    product_query: str = Field(min_length=2, max_length=100)  # name, SKU or category words
    limit: int = Field(default=5, ge=1, le=20)


class InventoryItem(BaseModel):
    id: int
    name: str
    sku: str
    category: str
    unit: str
    country: str
    current_stock: int
    min_stock: Optional[int] = None
    expiry_date: Optional[date] = None
    stock_by_clinic: dict[int, int] = Field(default_factory=dict)

    @property
    def below_minimum(self) -> bool:
        return self.min_stock is not None and self.current_stock < self.min_stock


class InventoryLookupOutput(BaseModel):
    tool: Literal["inventory_lookup"] = "inventory_lookup"
    status: ToolStatus
    request: str
    items: list[InventoryItem] = Field(default_factory=list)
    message: Optional[str] = None
    latency_ms: float = 0.0
