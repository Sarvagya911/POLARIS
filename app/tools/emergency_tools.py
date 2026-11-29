"""Emergency coordination & distress response tools."""

from __future__ import annotations

import uuid
from typing import Any

from app.core.telemetry import Timer, telemetry
from app.db.state_store import state_store
from app.tools.mapping_api import compute_optimal_route


def triage_and_log_emergency(
    station_id: str,
    incident_type: str,
    severity: str,
    description: str,
) -> dict[str, Any]:
    """Create an incident record and compute nearest medevac/resupply route."""
    with Timer() as timer:
        incident_id = f"INC-{uuid.uuid4().hex[:6].upper()}"
        hub = "STN-BHARATI" if station_id != "STN-BHARATI" else "VSL-POLARSTAR"
        route = compute_optimal_route(hub, station_id)
        plan = (
            f"Dispatch {incident_type} response from {hub} to {station_id} via "
            f"{' -> '.join(route['waypoints'])} ({route['total_distance_km']} km)."
        )
        record = state_store.record_incident(
            incident_id=incident_id,
            station_id=station_id,
            severity=severity.upper(),
            incident_type=incident_type,
            description=description,
            response_plan=plan,
        )
    telemetry.record_tool("triage_and_log_emergency", timer.elapsed_ms)
    return {"incident": record, "medevac_route": route}
