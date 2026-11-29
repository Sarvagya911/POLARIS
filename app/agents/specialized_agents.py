"""Five specialist POLARIS agents with tool allowlists and structured findings."""

from __future__ import annotations

from typing import Any

from app.agents.base import SpecialistAgent
from app.agents.kernel_adapter import kernel_function
from app.agents.llm_client import llm_client
from app.core.telemetry import Timer, telemetry
from app.domain.models import AgentFinding, AgentStatus, DataSourceType, SafetyVerdict, ToolExecution
from app.tools.emergency_tools import (
    check_response_resources,
    classify_incident,
    find_nearest_response_hub,
    triage_and_log_emergency,
)
from app.tools.inventory_tools import (
    calculate_resupply,
    execute_stock_transfer,
    find_surplus_source,
    inspect_station_inventory,
    list_low_stock,
    propose_transfer,
)
from app.tools.mapping_api import (
    compute_optimal_route,
    estimate_distance_and_fuel,
    fetch_polar_weather,
    find_alternative_routes,
    get_forecast,
    get_station_details,
    score_route_weather_risk,
    validate_route_connectivity,
)
from app.tools.safety_tools import (
    check_user_permission,
    search_sops,
    validate_fuel_margin,
    validate_plan,
    validate_resource_constraints,
    validate_route_risk,
)


class ExpeditionPlannerAgent(SpecialistAgent):
    """1. Expedition Planner: routes, alternative corridors, distances, and fuel estimates."""

    def __init__(self) -> None:
        super().__init__(
            name="ExpeditionPlanner",
            role="Route & Movement Planning",
            system_prompt=(
                "You are the POLARIS Expedition Planner Agent. Analyze the computed polar corridor route, "
                "alternative routes, distance, fuel reserve requirements (25% margin), and helipad readiness. "
                "Respond in 2-3 clear operational sentences using exact station IDs from tool outputs."
            ),
            allowed_tools={
                "get_station_details",
                "compute_optimal_route",
                "find_alternative_routes",
                "estimate_distance_and_fuel",
                "validate_route_connectivity",
                "search_sops",
            },
        )

    async def assess(
        self,
        mission_id: str,
        task_id: str,
        origin: str,
        destination: str,
        objective: str,
        avoid_edges: set[tuple[str, str]] | None = None,
        vehicle_mode: str | None = None,
        tool_traces: list[ToolExecution] | None = None,
    ) -> AgentFinding:
        with Timer() as timer:
            try:
                origin_info = await self.invoke_tool(
                    mission_id, "get_station_details", get_station_details, origin, tool_traces=tool_traces
                )
                dest_info = await self.invoke_tool(
                    mission_id, "get_station_details", get_station_details, destination, tool_traces=tool_traces
                )
                route = await self.invoke_tool(
                    mission_id,
                    "compute_optimal_route",
                    compute_optimal_route,
                    origin,
                    destination,
                    avoid_edges=avoid_edges,
                    vehicle_mode=vehicle_mode,
                    input_summary=f"{origin}->{destination}",
                    tool_traces=tool_traces,
                )
                alternatives = await self.invoke_tool(
                    mission_id,
                    "find_alternative_routes",
                    find_alternative_routes,
                    origin,
                    destination,
                    k=3,
                    avoid_edges=avoid_edges,
                    vehicle_mode=vehicle_mode,
                    tool_traces=tool_traces,
                )
                fuel_est = await self.invoke_tool(
                    mission_id,
                    "estimate_distance_and_fuel",
                    estimate_distance_and_fuel,
                    origin,
                    destination,
                    tool_traces=tool_traces,
                )
                sop_res = await self.invoke_tool(
                    mission_id,
                    "search_sops",
                    search_sops,
                    f"{objective} {origin} {destination} fuel reserve helipad",
                    top_k=2,
                    tool_traces=tool_traces,
                )
            except Exception as exc:
                return self.make_finding(
                    mission_id=mission_id,
                    task_id=task_id,
                    status=AgentStatus.FAILED,
                    summary=f"Route planning failed: {exc}",
                    warnings=[str(exc)],
                    tools_used=["compute_optimal_route"],
                    duration_ms=timer.elapsed_ms,
                )

            fallback = (
                f"Recommended path {' -> '.join(route['waypoints'])} covers {route['total_distance_km']} km "
                f"(base fuel {route['estimated_fuel_liters']} L, total with 25% reserve {fuel_est['total_required_fuel_liters']} L). "
                f"{len(alternatives)} route option(s) evaluated."
            )
            llm_res = await llm_client.complete(
                system_prompt=self.system_prompt,
                user_prompt=f"Objective: {objective}\nRoute: {route}\nFuel: {fuel_est}\nSOPs:\n{sop_res['context']}",
                fallback_summary=fallback,
                max_tokens=180,
            )
        telemetry.record_agent(self.name, timer.elapsed_ms)
        return self.make_finding(
            mission_id=mission_id,
            task_id=task_id,
            status=AgentStatus.DONE,
            summary=llm_res.content,
            structured_data={
                "route": route,
                "alternative_routes": alternatives,
                "fuel_estimate": fuel_est,
                "origin_details": origin_info,
                "destination_details": dest_info,
                "avoided_edges": [list(e) for e in (avoid_edges or set())],
            },
            evidence_refs=[f"route:{'->'.join(route['waypoints'])}"],
            citations=sop_res["citations"],
            assumptions=["25% polar fuel reserve margin applied", "Route weights penalize higher segment risk"],
            tools_used=[
                "get_station_details",
                "compute_optimal_route",
                "find_alternative_routes",
                "estimate_distance_and_fuel",
                "search_sops",
            ],
            recommended_next_action="Pass route legs to WeatherRiskAgent for hazard scoring.",
            source_type=DataSourceType.LIVE,
            llm_provider=llm_res.provider,
            llm_model=llm_res.model,
            tokens=llm_res.tokens_estimated,
            used_fallback=llm_res.used_fallback,
            duration_ms=timer.elapsed_ms,
        )

    @kernel_function(name="plan_route", description="Compatibility wrapper for single-route planning.")
    async def plan_route(self, origin: str, destination: str, objective: str) -> dict[str, Any]:
        finding = await self.assess("EXP-LEGACY", "TSK-1", origin, destination, objective)
        route = finding.structured_data.get("route", {})
        weather = await fetch_polar_weather(destination)
        return {
            "agent": self.name,
            "role": self.role,
            "route": route,
            "destination_weather": weather,
            "citations": finding.citations,
            "reasoning": finding.summary,
            "llm_provider": finding.llm_provider,
            "llm_model": finding.llm_model,
            "tokens": finding.tokens,
            "used_fallback": finding.used_fallback,
            "duration_ms": finding.duration_ms,
            "tools_used": finding.tools_used,
        }


class WeatherRiskAgent(SpecialistAgent):
    """2. Weather & Environmental Risk: live/fallback weather, windows, and route exposure."""

    def __init__(self) -> None:
        super().__init__(
            name="WeatherRiskAgent",
            role="Weather & Environmental Risk",
            system_prompt=(
                "You are the POLARIS Weather & Environmental Risk Agent. Summarize current conditions, "
                "flight severity, forecast windows, and whether any route leg is exposed to whiteout or high winds. "
                "Always state whether data is live or simulated/fallback."
            ),
            allowed_tools={"fetch_polar_weather", "get_forecast", "score_route_weather_risk"},
        )

    async def assess(
        self,
        mission_id: str,
        task_id: str,
        route: dict[str, Any],
        destination: str,
        tool_traces: list[ToolExecution] | None = None,
    ) -> AgentFinding:
        with Timer() as timer:
            try:
                waypoints = route.get("waypoints") or [destination]
                weather_by_station: dict[str, dict[str, Any]] = {}
                for stn in dict.fromkeys(waypoints):
                    weather_by_station[stn] = await self.invoke_tool(
                        mission_id,
                        "fetch_polar_weather",
                        fetch_polar_weather,
                        stn,
                        input_summary=stn,
                        tool_traces=tool_traces,
                    )
                dest_weather = weather_by_station.get(destination) or await self.invoke_tool(
                    mission_id, "fetch_polar_weather", fetch_polar_weather, destination, tool_traces=tool_traces
                )
                forecast = await self.invoke_tool(
                    mission_id, "get_forecast", get_forecast, destination, 24, tool_traces=tool_traces
                )
                route_risk = await self.invoke_tool(
                    mission_id,
                    "score_route_weather_risk",
                    score_route_weather_risk,
                    route,
                    weather_by_station,
                    tool_traces=tool_traces,
                )
            except Exception as exc:
                return self.make_finding(
                    mission_id=mission_id,
                    task_id=task_id,
                    status=AgentStatus.FAILED,
                    summary=f"Weather assessment failed: {exc}",
                    warnings=[str(exc)],
                    source_type=DataSourceType.UNKNOWN,
                    tools_used=["fetch_polar_weather"],
                    duration_ms=timer.elapsed_ms,
                )

            src_type = DataSourceType(dest_weather.get("source_type", DataSourceType.FALLBACK.value))
            fallback = (
                f"Destination {destination} reports {dest_weather['flight_condition']} at {dest_weather['temperature_c']}°C "
                f"and {dest_weather['wind_kmh']} km/h wind ({dest_weather['source']}). "
                f"Route exposure is {route_risk['overall_condition']} (risk score {route_risk['weather_risk_score']})."
            )
            llm_res = await llm_client.complete(
                system_prompt=self.system_prompt,
                user_prompt=f"Destination weather: {dest_weather}\nForecast: {forecast}\nRoute risk: {route_risk}",
                fallback_summary=fallback,
                max_tokens=160,
            )
        telemetry.record_agent(self.name, timer.elapsed_ms)
        risks = [f"{leg['from']}->{leg['to']}: {leg['condition']} ({leg['wind_kmh']} km/h)" for leg in route_risk["affected_legs"]]
        return self.make_finding(
            mission_id=mission_id,
            task_id=task_id,
            status=AgentStatus.DONE,
            summary=llm_res.content,
            structured_data={
                "destination_weather": dest_weather,
                "weather_by_station": weather_by_station,
                "forecast": forecast,
                "route_risk": route_risk,
            },
            evidence_refs=[f"weather:{destination}:{dest_weather['source']}:{dest_weather['observed_at']}"],
            risks=risks,
            warnings=["Using simulated/fallback weather telemetry" if src_type != DataSourceType.LIVE else ""],
            tools_used=["fetch_polar_weather", "get_forecast", "score_route_weather_risk"],
            recommended_next_action="Share affected legs with SafetyComplianceAgent.",
            source_type=src_type,
            llm_provider=llm_res.provider,
            llm_model=llm_res.model,
            tokens=llm_res.tokens_estimated,
            used_fallback=llm_res.used_fallback,
            duration_ms=timer.elapsed_ms,
        )


class InventoryAgent(SpecialistAgent):
    """3. Logistics & Inventory: stock audits, surplus lookup, and read-only transfer proposals."""

    def __init__(self) -> None:
        super().__init__(
            name="InventoryAgent",
            role="Logistics & Inventory",
            system_prompt=(
                "You are the POLARIS Logistics & Inventory Agent. Report destination stock levels, "
                "network low-stock items, surplus sources, and whether a stock transfer is proposed. "
                "Cite exact SKUs and station IDs."
            ),
            allowed_tools={
                "inspect_station_inventory",
                "list_low_stock",
                "find_surplus_source",
                "calculate_resupply",
                "propose_transfer",
                "execute_stock_transfer",
            },
        )

    async def assess(
        self,
        mission_id: str,
        task_id: str,
        destination: str,
        required_sku: str | None = None,
        required_qty: int = 0,
        propose_only: bool = True,
        tool_traces: list[ToolExecution] | None = None,
    ) -> AgentFinding:
        with Timer() as timer:
            try:
                dest_stock = await self.invoke_tool(
                    mission_id, "inspect_station_inventory", inspect_station_inventory, destination, False, tool_traces=tool_traces
                )
                low_stock = await self.invoke_tool(
                    mission_id, "list_low_stock", list_low_stock, None, tool_traces=tool_traces
                )
                resupply: dict[str, Any] | None = None
                transfer_proposal: dict[str, Any] | None = None
                if required_sku and required_qty > 0:
                    resupply = await self.invoke_tool(
                        mission_id,
                        "calculate_resupply",
                        calculate_resupply,
                        destination,
                        required_sku,
                        required_qty,
                        tool_traces=tool_traces,
                    )
                    if resupply["feasible"] and resupply["surplus_station"]:
                        transfer_proposal = await self.invoke_tool(
                            mission_id,
                            "propose_transfer",
                            propose_transfer,
                            resupply["surplus_station"],
                            destination,
                            required_sku,
                            required_qty,
                            tool_traces=tool_traces,
                        )
            except Exception as exc:
                return self.make_finding(
                    mission_id=mission_id,
                    task_id=task_id,
                    status=AgentStatus.FAILED,
                    summary=f"Inventory check failed: {exc}",
                    warnings=[str(exc)],
                    tools_used=["inspect_station_inventory"],
                    duration_ms=timer.elapsed_ms,
                )

            fallback = (
                f"Checked {len(dest_stock)} item(s) at {destination}; {len(low_stock)} item(s) across the network are below reserve. "
                + (
                    f"Proposed moving {required_qty} {required_sku} from {transfer_proposal['from_station']} to {destination}."
                    if transfer_proposal
                    else "No stock transfer proposed."
                )
            )
            llm_res = await llm_client.complete(
                system_prompt=self.system_prompt,
                user_prompt=f"Dest stock: {dest_stock}\nResupply: {resupply}\nProposal: {transfer_proposal}",
                fallback_summary=fallback,
                max_tokens=160,
            )
        telemetry.record_agent(self.name, timer.elapsed_ms)
        risks = [f"Low stock at {i['station_id']}: {i['sku']} ({i['quantity']}/{i['min_threshold']})" for i in low_stock[:3]]
        return self.make_finding(
            mission_id=mission_id,
            task_id=task_id,
            status=AgentStatus.DONE,
            summary=llm_res.content,
            structured_data={
                "destination_stock": dest_stock,
                "low_stock_count": len(low_stock),
                "low_stock_items": low_stock,
                "resupply": resupply,
                "transfer_proposal": transfer_proposal,
            },
            evidence_refs=[f"inventory:{destination}:{len(dest_stock)}_items"],
            risks=risks,
            tools_used=["inspect_station_inventory", "list_low_stock", "calculate_resupply", "propose_transfer"],
            recommended_next_action="Await human approval before executing proposed transfer." if transfer_proposal else "No write action needed.",
            source_type=DataSourceType.LIVE,
            llm_provider=llm_res.provider,
            llm_model=llm_res.model,
            tokens=llm_res.tokens_estimated,
            used_fallback=llm_res.used_fallback,
            duration_ms=timer.elapsed_ms,
        )

    @kernel_function(name="audit_and_resupply", description="Compatibility wrapper for inventory audit and transfer.")
    async def audit_and_resupply(
        self,
        destination: str,
        required_sku: str | None = None,
        required_qty: int = 0,
        execute_transfer: bool = False,
    ) -> dict[str, Any]:
        finding = await self.assess("EXP-LEGACY", "TSK-2", destination, required_sku, required_qty)
        proposal = finding.structured_data.get("transfer_proposal")
        if execute_transfer and proposal:
            res = execute_stock_transfer(
                proposal["from_station"], proposal["to_station"], proposal["sku"], proposal["quantity"]
            )
            proposal = {"status": "EXECUTED", **res}
        return {
            "agent": self.name,
            "role": self.role,
            "destination_stock": finding.structured_data.get("destination_stock", []),
            "low_stock_count": finding.structured_data.get("low_stock_count", 0),
            "transfer_plan": proposal,
            "reasoning": finding.summary,
            "llm_provider": finding.llm_provider,
            "llm_model": finding.llm_model,
            "tokens": finding.tokens,
            "used_fallback": finding.used_fallback,
            "duration_ms": finding.duration_ms,
            "tools_used": finding.tools_used,
        }


class EmergencyCoordinatorAgent(SpecialistAgent):
    """4. Emergency & Search-and-Rescue: incident triage, nearest hub, and simulated response plan."""

    def __init__(self) -> None:
        super().__init__(
            name="EmergencyCoordinator",
            role="Emergency & Search-and-Rescue",
            system_prompt=(
                "You are the POLARIS Emergency & Search-and-Rescue Agent. If an emergency is active, classify severity, "
                "identify the nearest response hub, verify hub resources, and outline a simulated medevac/rescue plan. "
                "If this is a routine non-emergency mission, state clearly that emergency dispatch is not applicable."
            ),
            allowed_tools={
                "classify_incident",
                "find_nearest_response_hub",
                "check_response_resources",
                "triage_and_log_emergency",
                "search_sops",
            },
        )

    async def assess(
        self,
        mission_id: str,
        task_id: str,
        destination: str,
        objective: str,
        weather: dict[str, Any],
        is_emergency: bool = False,
        incident_type: str = "LOGISTICS_RESUPPLY",
        tool_traces: list[ToolExecution] | None = None,
    ) -> AgentFinding:
        with Timer() as timer:
            severity = weather.get("flight_condition", "CLEAR")
            if not is_emergency and severity != "SEVERE_WHITEOUT":
                return self.make_finding(
                    mission_id=mission_id,
                    task_id=task_id,
                    status=AgentStatus.DONE,
                    summary="Not applicable — routine mission with no active emergency or severe whiteout trigger.",
                    structured_data={"applicable": False, "simulated_dispatch": False},
                    tools_used=[],
                    recommended_next_action="Proceed to Safety & Compliance review.",
                    source_type=DataSourceType.LIVE,
                    duration_ms=timer.elapsed_ms,
                )

            try:
                cls_res = await self.invoke_tool(
                    mission_id,
                    "classify_incident",
                    classify_incident,
                    incident_type,
                    objective,
                    severity,
                    tool_traces=tool_traces,
                )
                hub_res = await self.invoke_tool(
                    mission_id, "find_nearest_response_hub", find_nearest_response_hub, destination, tool_traces=tool_traces
                )
                res_check = await self.invoke_tool(
                    mission_id,
                    "check_response_resources",
                    check_response_resources,
                    hub_res["hub_id"],
                    True,
                    tool_traces=tool_traces,
                )
                sop_res = await self.invoke_tool(
                    mission_id, "search_sops", search_sops, "whiteout medevac SAR emergency", top_k=2, tool_traces=tool_traces
                )
            except Exception as exc:
                return self.make_finding(
                    mission_id=mission_id,
                    task_id=task_id,
                    status=AgentStatus.FAILED,
                    summary=f"Emergency assessment failed: {exc}",
                    warnings=[str(exc)],
                    tools_used=["classify_incident"],
                    duration_ms=timer.elapsed_ms,
                )

            fallback = (
                f"[SIMULATED] Classified {cls_res['severity']} ({cls_res['urgency']}). Nearest hub {hub_res['hub_id']} "
                f"route covers {hub_res['route']['total_distance_km']} km; hub readiness: {res_check['ready_for_dispatch']}."
            )
            llm_res = await llm_client.complete(
                system_prompt=self.system_prompt,
                user_prompt=f"Classification: {cls_res}\nHub: {hub_res}\nResources: {res_check}\nSOPs:\n{sop_res['context']}",
                fallback_summary=fallback,
                max_tokens=170,
            )
        telemetry.record_agent(self.name, timer.elapsed_ms)
        return self.make_finding(
            mission_id=mission_id,
            task_id=task_id,
            status=AgentStatus.DONE,
            summary=llm_res.content,
            structured_data={
                "applicable": True,
                "classification": cls_res,
                "nearest_hub": hub_res,
                "hub_resources": res_check,
                "simulated_dispatch": True,
            },
            evidence_refs=[f"hub:{hub_res['hub_id']}"],
            citations=sop_res["citations"],
            tools_used=["classify_incident", "find_nearest_response_hub", "check_response_resources", "search_sops"],
            recommended_next_action="Require human approval before logging simulated emergency dispatch.",
            source_type=DataSourceType.SIMULATED,
            llm_provider=llm_res.provider,
            llm_model=llm_res.model,
            tokens=llm_res.tokens_estimated,
            used_fallback=llm_res.used_fallback,
            duration_ms=timer.elapsed_ms,
        )

    @kernel_function(name="coordinate_emergency", description="Compatibility wrapper for emergency triage.")
    async def coordinate_emergency(
        self,
        station_id: str,
        objective: str,
        route_summary: dict[str, Any],
        weather_summary: dict[str, Any],
        inventory_summary: dict[str, Any],
        is_emergency: bool = False,
        incident_type: str = "LOGISTICS_RESUPPLY",
    ) -> dict[str, Any]:
        finding = await self.assess(
            "EXP-LEGACY", "TSK-3", station_id, objective, weather_summary, is_emergency, incident_type
        )
        incident_record = None
        if is_emergency:
            incident_record = triage_and_log_emergency(
                station_id=station_id,
                incident_type=incident_type,
                severity=finding.structured_data.get("classification", {}).get("severity", "HIGH"),
                description=objective,
            )
        return {
            "agent": self.name,
            "role": self.role,
            "incident_record": incident_record,
            "citations": finding.citations,
            "reasoning": finding.summary,
            "llm_provider": finding.llm_provider,
            "llm_model": finding.llm_model,
            "tokens": finding.tokens,
            "used_fallback": finding.used_fallback,
            "duration_ms": finding.duration_ms,
            "tools_used": finding.tools_used,
        }


class SafetyComplianceAgent(SpecialistAgent):
    """5. Safety & Compliance: independently challenges route, fuel, resources, and policy."""

    def __init__(self) -> None:
        super().__init__(
            name="SafetyComplianceAgent",
            role="Safety & Compliance",
            system_prompt=(
                "You are the POLARIS Safety & Compliance Agent. Independently verify route weather risk, "
                "fuel margin, resource constraints, and SOP compliance. Return PASS, NEEDS_REVISION, or BLOCKED."
            ),
            allowed_tools={
                "search_sops",
                "validate_route_risk",
                "validate_fuel_margin",
                "validate_resource_constraints",
                "check_user_permission",
                "validate_plan",
            },
        )

    async def review(
        self,
        mission_id: str,
        task_id: str,
        objective: str,
        origin_station: str,
        planner_finding: AgentFinding,
        weather_finding: AgentFinding,
        inventory_finding: AgentFinding,
        has_revised: bool = False,
        tool_traces: list[ToolExecution] | None = None,
    ) -> AgentFinding:
        with Timer() as timer:
            route = planner_finding.structured_data.get("route", {})
            alts = planner_finding.structured_data.get("alternative_routes", [])
            weather_risk = weather_finding.structured_data.get("route_risk", {})
            inv_data = inventory_finding.structured_data

            try:
                plan_res = await self.invoke_tool(
                    mission_id,
                    "validate_plan",
                    validate_plan,
                    objective,
                    route,
                    weather_risk,
                    inv_data,
                    origin_station,
                    alternative_routes=alts,
                    has_revised=has_revised,
                    tool_traces=tool_traces,
                )
            except Exception as exc:
                return self.make_finding(
                    mission_id=mission_id,
                    task_id=task_id,
                    status=AgentStatus.FAILED,
                    summary=f"Safety validation failed: {exc}",
                    warnings=[str(exc)],
                    tools_used=["validate_plan"],
                    duration_ms=timer.elapsed_ms,
                )

            verdict = SafetyVerdict(plan_res["verdict"])
            status = (
                AgentStatus.DONE
                if verdict == SafetyVerdict.PASS
                else AgentStatus.NEEDS_REVISION
                if verdict == SafetyVerdict.NEEDS_REVISION
                else AgentStatus.BLOCKED
            )
            reasons = plan_res.get("reasons", [])
            summary = (
                f"Safety verdict: {verdict.value}. " + ("All route, fuel, and resource checks passed." if not reasons else " ".join(reasons))
            )
        telemetry.record_agent(self.name, timer.elapsed_ms)
        return self.make_finding(
            mission_id=mission_id,
            task_id=task_id,
            status=status,
            summary=summary,
            structured_data={"verdict": verdict.value, "reasons": reasons, "checks": plan_res.get("checks", {})},
            citations=plan_res.get("citations", []),
            risks=reasons,
            tools_used=["validate_plan", "validate_route_risk", "validate_fuel_margin", "validate_resource_constraints", "search_sops"],
            recommended_next_action=(
                "Revise route avoiding severe weather legs."
                if verdict == SafetyVerdict.NEEDS_REVISION
                else "Block execution — unsafe or unauthorized."
                if verdict == SafetyVerdict.BLOCKED
                else "Proceed to synthesis / human approval."
            ),
            source_type=DataSourceType.LIVE,
            duration_ms=timer.elapsed_ms,
        )
