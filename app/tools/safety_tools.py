"""Deterministic Safety & Compliance validation tools and SOP retrieval."""

from __future__ import annotations

from typing import Any

from app.core.security import inspect_prompt_safety
from app.core.telemetry import Timer, telemetry
from app.db.state_store import state_store
from app.domain.models import SafetyVerdict
from app.rag.retriever import rag_retriever


def search_sops(query: str, top_k: int = 3) -> dict[str, Any]:
    """Search Polar Standard Operating Procedures with citation metadata."""
    with Timer() as timer:
        context, citations = rag_retriever.retrieve_as_context(query, top_k=top_k)
        hits = [h.__dict__ for h in rag_retriever.retrieve(query, top_k=top_k)]
    telemetry.record_tool("search_sops", timer.elapsed_ms)
    return {"context": context, "citations": citations, "hits": hits}


def validate_route_risk(route: dict[str, Any], weather_risk: dict[str, Any]) -> dict[str, Any]:
    """Check whether route legs exceed safe wind/whiteout or segment risk limits."""
    with Timer() as timer:
        issues: list[str] = []
        severity = weather_risk.get("overall_condition", "CLEAR")
        affected = weather_risk.get("affected_legs", [])
        if severity == "SEVERE_WHITEOUT":
            issues.append(
                f"Severe whiteout on {len(affected)} route leg(s) (max wind {weather_risk.get('max_wind_kmh', 0)} km/h >= 45 km/h threshold)."
            )
        if float(route.get("max_segment_risk", 0.0)) > 0.65:
            issues.append(f"Route segment risk {route.get('max_segment_risk')} exceeds 0.65 limit.")
    telemetry.record_tool("validate_route_risk", timer.elapsed_ms)
    return {"passed": len(issues) == 0, "issues": issues}


def validate_fuel_margin(route: dict[str, Any], origin_station: str) -> dict[str, Any]:
    """Verify origin station holds enough Jet-A1 fuel for the route plus 25% polar reserve."""
    with Timer() as timer:
        inv = {i["sku"]: int(i["quantity"]) for i in state_store.get_inventory(station_id=origin_station)}
        available = inv.get("FUEL-JET-A1", 0)
        required_with_reserve = round(float(route.get("estimated_fuel_liters", 0.0)) * 1.25, 1)
        passed = available >= required_with_reserve
        issues = [] if passed else [
            f"Origin {origin_station} has {available} L Jet-A1, below {required_with_reserve} L required (incl. 25% reserve)."
        ]
    telemetry.record_tool("validate_fuel_margin", timer.elapsed_ms)
    return {"passed": passed, "available_liters": available, "required_liters": required_with_reserve, "issues": issues}


def validate_resource_constraints(inventory_data: dict[str, Any]) -> dict[str, Any]:
    """Verify requested cargo resupply does not violate source minimum thresholds."""
    with Timer() as timer:
        resupply = inventory_data.get("resupply") or {}
        req_qty = int(resupply.get("requested_qty", 0))
        issues: list[str] = []
        if req_qty > 0 and not resupply.get("feasible", False):
            issues.append(
                f"No surplus hub can supply {req_qty} {resupply.get('sku')} without breaching minimum reserve."
            )
    telemetry.record_tool("validate_resource_constraints", timer.elapsed_ms)
    return {"passed": len(issues) == 0, "issues": issues}


def check_user_permission(user_permissions: list[str], required_permission: str) -> dict[str, Any]:
    """Verify whether the operator holds the required RBAC permission."""
    with Timer() as timer:
        allowed = required_permission in user_permissions
    telemetry.record_tool("check_user_permission", timer.elapsed_ms)
    return {"required_permission": required_permission, "allowed": allowed}


def validate_plan(
    objective: str,
    route: dict[str, Any],
    weather_risk: dict[str, Any],
    inventory_data: dict[str, Any],
    origin_station: str,
    alternative_routes: list[dict[str, Any]] | None = None,
    has_revised: bool = False,
) -> dict[str, Any]:
    """Run deterministic policy checks and return PASS, NEEDS_REVISION, or BLOCKED."""
    with Timer() as timer:
        guard = inspect_prompt_safety(objective)
        if not guard.safe:
            telemetry.record_tool("validate_plan", timer.elapsed_ms)
            return {
                "verdict": SafetyVerdict.BLOCKED.value,
                "reasons": [f"Security guardrail triggered: {', '.join(guard.triggered_rules)}"],
                "citations": ["[SOP-001: Polar Security & Operations]"],
            }

        route_check = validate_route_risk(route, weather_risk)
        fuel_check = validate_fuel_margin(route, origin_station)
        resource_check = validate_resource_constraints(inventory_data)

        reasons: list[str] = []
        reasons.extend(route_check["issues"])
        reasons.extend(fuel_check["issues"])
        reasons.extend(resource_check["issues"])

        sop_hits = search_sops(f"{objective} whiteout fuel reserve", top_k=2)

        if not route_check["passed"]:
            # If an alternative route exists and we haven't revised yet, request revision!
            if not has_revised and alternative_routes and len(alternative_routes) > 1:
                verdict = SafetyVerdict.NEEDS_REVISION.value
                reasons.append("Requesting ExpeditionPlanner to evaluate an alternative corridor avoiding severe weather.")
            else:
                verdict = SafetyVerdict.BLOCKED.value
        elif not fuel_check["passed"] or not resource_check["passed"]:
            verdict = SafetyVerdict.BLOCKED.value
        else:
            verdict = SafetyVerdict.PASS.value

    telemetry.record_tool("validate_plan", timer.elapsed_ms)
    return {
        "verdict": verdict,
        "reasons": reasons,
        "citations": sop_hits["citations"],
        "checks": {
            "route_risk": route_check,
            "fuel_margin": fuel_check,
            "resource_constraints": resource_check,
        },
    }
