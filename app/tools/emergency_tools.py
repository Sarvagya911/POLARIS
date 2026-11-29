"""Emergency coordination & distress response tools (simulated dispatch only)."""

from __future__ import annotations

import uuid
from typing import Any

from app.core.telemetry import Timer, telemetry
from app.db.state_store import state_store
from app.tools.mapping_api import compute_optimal_route


def classify_incident(incident_type: str, description: str, weather_severity: str = "CLEAR") -> dict[str, Any]:
    """Classify emergency severity and priority deterministically."""
    with Timer() as timer:
        text = f"{incident_type} {description}".lower()
        if any(k in text for k in ("medevac", "trauma", "hypothermia", "sos", "mayday", "whiteout")) or weather_severity == "SEVERE_WHITEOUT":
            severity = "CRITICAL"
            urgency = "IMMEDIATE"
        elif any(k in text for k in ("fuel", "shortage", "resupply", "storm", "caution")) or weather_severity == "CAUTION":
            severity = "HIGH"
            urgency = "PRIORITY"
        else:
            severity = "MODERATE"
            urgency = "ROUTINE"
    telemetry.record_tool("classify_incident", timer.elapsed_ms)
    return {"incident_type": incident_type, "severity": severity, "urgency": urgency}


def find_nearest_response_hub(station_id: str) -> dict[str, Any]:
    """Find the closest operational support hub with a valid route to the target station."""
    with Timer() as timer:
        candidates = ["STN-BHARATI", "VSL-POLARSTAR", "STN-MAITRI", "STN-MCMURDO", "STN-ROTHERA"]
        best_route: dict[str, Any] | None = None
        for hub in candidates:
            if hub == station_id:
                continue
            try:
                r = compute_optimal_route(hub, station_id)
                if best_route is None or r["total_distance_km"] < best_route["total_distance_km"]:
                    best_route = r
            except Exception:
                continue
        if not best_route:
            telemetry.record_tool("find_nearest_response_hub", timer.elapsed_ms, status="error")
            raise ValueError(f"No reachable response hub for {station_id}")
    telemetry.record_tool("find_nearest_response_hub", timer.elapsed_ms)
    return {"hub_id": best_route["origin"], "route": best_route}


def check_response_resources(hub_id: str, is_emergency: bool = True) -> dict[str, Any]:
    """Check medical kit, fuel, and helipad readiness at the response hub."""
    with Timer() as timer:
        inv = {i["sku"]: int(i["quantity"]) for i in state_store.get_inventory(station_id=hub_id)}
        stations = {s["id"]: s for s in state_store.get_stations()}
        stn = stations.get(hub_id, {})
        ready = bool(stn.get("helipad", 0)) and inv.get("FUEL-JET-A1", 0) >= 10000
    telemetry.record_tool("check_response_resources", timer.elapsed_ms)
    return {
        "hub_id": hub_id,
        "helipad_ready": bool(stn.get("helipad", 0)),
        "jet_a1_liters": inv.get("FUEL-JET-A1", 0),
        "trauma_kits": inv.get("MED-TRAUMA-KIT", 0),
        "ready_for_dispatch": ready if is_emergency else True,
    }


def triage_and_log_emergency(
    station_id: str,
    incident_type: str,
    severity: str,
    description: str,
    simulated: bool = True,
    action_id: str | None = None,
) -> dict[str, Any]:
    """Create a simulated incident record and compute nearest medevac/resupply route."""
    with Timer() as timer:
        incident_id = f"INC-{uuid.uuid4().hex[:6].upper()}"
        nearest = find_nearest_response_hub(station_id)
        hub = nearest["hub_id"]
        route = nearest["route"]
        plan = (
            f"[SIMULATED] Dispatch {incident_type} response from {hub} to {station_id} via "
            f"{' -> '.join(route['waypoints'])} ({route['total_distance_km']} km)."
        )
        record = state_store.record_incident(
            incident_id=incident_id,
            station_id=station_id,
            severity=severity.upper(),
            incident_type=incident_type,
            description=description,
            response_plan=plan,
            action_id=action_id,
        )
    telemetry.record_tool("triage_and_log_emergency", timer.elapsed_ms)
    return {"incident": record, "medevac_route": route, "simulated": simulated}
