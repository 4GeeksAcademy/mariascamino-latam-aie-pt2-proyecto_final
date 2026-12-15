"""Agent tools: read-only access to HealthCore's live services.

- incident_lookup  (tools/incidents.py)  -> incident manager, GET /api/incidents[/{id}]
- inventory_lookup (tools/inventory.py)  -> inventory manager, GET /inventory/products

One tool per service. Live, changing data is read through these tools; it is
never indexed into the RAG knowledge base (that holds stable policies only).
"""
