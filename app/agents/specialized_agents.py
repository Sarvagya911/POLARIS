"""Specialized POLARIS agents: Expedition Planner, Inventory Agent, Emergency Coordinator."""

from __future__ import annotations

from typing import Any

from app.agents.kernel_adapter import ConversableAgent, kernel_function
from app.agents.llm_client import llm_client
from app.core.telemetry import Timer, telemetry
from app.rag.retriever import rag_retriever
from app.tools.emergency_tools import triage_and_log_emergency
from app.tools.inventory_tools import (
    execute_stock_transfer,
    find_surplus_source,
    inspect_station_inventory,
)
from app.tools.mapping_api import compute_optimal_route, fetch_polar_weather


class ExpeditionPlannerAgent(ConversableAgent):
    """Plans polar routes, weather windows, and personnel/cargo movement."""

    def __init__(self) -> None:
        super().__init__(
            name="ExpeditionPlanner",
            role="Route & Mission Planning",
            system_prompt=(
                "You are the POLARIS Expedition Planner Agent. Analyze the computed polar corridor route, "
                "destination weather/wind severity, fuel reserve requirements (25% margin), and helipad "
                "constraints. Respond in 2-3 crisp operational sentences citing exact station IDs and SOPs."
            ),
        )

    @kernel_function(name="plan_route", description="Compute optimal polar route, weather briefing, and LLM route analysis.")
    async def plan_route(self, origin: str, destination: str, objective: str) -> dict[str, Any]:
        with Timer() as timer:
            route = compute_optimal_route(origin, destination)
            weather = await fetch_polar_weather(destination)
            rag_context, citations = rag_retriever.retrieve_as_context(
                f"{objective} {origin} {destination} fuel reserve helipad", top_k=2
            )
            fallback = (
                f"Corridor {' -> '.join(route['waypoints'])} covers {route['total_distance_km']} km "
                f"(est. {route['estimated_fuel_liters']} L Jet-A1; max segment risk {route['max_segment_risk']}). "
                f"Destination {destination} reports {weather['flight_condition']} at {weather['temperature_c']}°C, "
                f"wind {weather['wind_kmh']} km/h. Apply {' '.join(citations)}."
            )
            llm_res = await llm_client.complete(
                system_prompt=self.system_prompt,
                user_prompt=(
                    f"Mission Objective: {objective}\n"
                    f"Route: {route}\n"
                    f"Destination Weather: {weather}\n"
                    f"SOP Context:\n{rag_context}"
                ),
                fallback_summary=fallback,
                max_tokens=200,
            )
        telemetry.record_agent(self.name, timer.elapsed_ms)
        return {
            "agent": self.name,
            "role": self.role,
            "route": route,
            "destination_weather": weather,
            "rag_context": rag_context,
            "citations": citations,
            "reasoning": llm_res.content,
            "llm_provider": llm_res.provider,
            "llm_model": llm_res.model,
            "tokens": llm_res.tokens_estimated,
            "used_fallback": llm_res.used_fallback,
            "duration_ms": round(timer.elapsed_ms, 2),
            "tools_used": ["compute_optimal_route", "fetch_polar_weather", "rag_retrieve"],
        }


class InventoryAgent(ConversableAgent):
    """Manages polar station cargo, fuel, medical kits, and automated resupply."""

    def __init__(self) -> None:
        super().__init__(
            name="InventoryAgent",
            role="Cargo & Asset Logistics",
            system_prompt=(
                "You are the POLARIS Inventory Agent. Audit destination stock levels, highlight low-stock "
                "vulnerabilities against thresholds, verify surplus hub availability, and assess cold-chain "
                "handling. Respond in 2-3 crisp operational sentences citing exact SKUs and station IDs."
            ),
        )

    @kernel_function(name="audit_and_resupply", description="Inspect destination stock, source surplus, and synthesize logistics plan.")
    async def audit_and_resupply(
        self,
        destination: str,
        required_sku: str | None = None,
        required_qty: int = 0,
        execute_transfer: bool = False,
    ) -> dict[str, Any]:
        with Timer() as timer:
            dest_stock = inspect_station_inventory(station_id=destination)
            low_stock_network = inspect_station_inventory(low_stock_only=True)
            transfer_plan: dict[str, Any] | None = None

            if required_sku and required_qty > 0:
                surplus = find_surplus_source(required_sku, required_qty)
                if surplus and surplus["station_id"] != destination:
                    if execute_transfer:
                        transfer_result = execute_stock_transfer(
                            from_station=surplus["station_id"],
                            to_station=destination,
                            sku=required_sku,
                            quantity=required_qty,
                        )
                        transfer_plan = {"status": "EXECUTED", **transfer_result}
                    else:
                        transfer_plan = {
                            "status": "PROPOSED",
                            "from_station": surplus["station_id"],
                            "to_station": destination,
                            "sku": required_sku,
                            "quantity": required_qty,
                        }
                else:
                    transfer_plan = {
                        "status": "NO_SURPLUS_AVAILABLE",
                        "sku": required_sku,
                        "requested": required_qty,
                    }

            rag_context, citations = rag_retriever.retrieve_as_context(
                f"cold chain medical kit fuel threshold {required_sku or 'inventory'}", top_k=2
            )
            fallback = (
                f"Audited {len(dest_stock)} SKU(s) at {destination}; network has {len(low_stock_network)} "
                f"low-stock alert(s). Transfer status: {transfer_plan or 'No transfer requested'}."
            )
            llm_res = await llm_client.complete(
                system_prompt=self.system_prompt,
                user_prompt=(
                    f"Destination: {destination}\n"
                    f"Destination Stock: {dest_stock}\n"
                    f"Network Low-Stock Alerts: {low_stock_network}\n"
                    f"Transfer Plan: {transfer_plan}\n"
                    f"SOP Context:\n{rag_context}"
                ),
                fallback_summary=fallback,
                max_tokens=200,
            )
        telemetry.record_agent(self.name, timer.elapsed_ms)
        return {
            "agent": self.name,
            "role": self.role,
            "destination_inventory": dest_stock,
            "network_low_stock_alerts": low_stock_network,
            "transfer_plan": transfer_plan,
            "citations": citations,
            "reasoning": llm_res.content,
            "llm_provider": llm_res.provider,
            "llm_model": llm_res.model,
            "tokens": llm_res.tokens_estimated,
            "used_fallback": llm_res.used_fallback,
            "duration_ms": round(timer.elapsed_ms, 2),
            "tools_used": ["inspect_station_inventory", "find_surplus_source", "rag_retrieve"],
        }


class EmergencyCoordinatorAgent(ConversableAgent):
    """Handles distress triage, whiteout protocols, and medevac dispatch."""

    def __init__(self) -> None:
        super().__init__(
            name="EmergencyCoordinator",
            role="Emergency & SAR Dispatch",
            system_prompt=(
                "You are the POLARIS Emergency Coordinator Agent. Evaluate weather hazards, route risk, "
                "inventory deficits from peer agents, and SAR readiness. Give 2-3 crisp operational sentences "
                "covering contingency actions, comms relays, and SOP citations."
            ),
        )

    @kernel_function(name="assess_emergency", description="Evaluate emergency posture with peer agent inputs or log active incident.")
    async def assess_emergency(
        self,
        station_id: str,
        weather: dict[str, Any],
        is_emergency: bool = False,
        incident_type: str = "LOGISTICS_STANDBY",
        description: str = "",
        peer_context: str = "",
    ) -> dict[str, Any]:
        with Timer() as timer:
            rag_context, citations = rag_retriever.retrieve_as_context(
                f"emergency whiteout blizzard trauma kit {station_id}", top_k=2
            )
            if is_emergency:
                dispatch = triage_and_log_emergency(
                    station_id=station_id,
                    incident_type=incident_type,
                    severity="CRITICAL" if weather.get("flight_condition") == "SEVERE_WHITEOUT" else "HIGH",
                    description=description or f"Emergency dispatch requested for {station_id}",
                )
                mode = "ACTIVE_DISPATCH"
                advisory = dispatch["incident"]["response_plan"]
            else:
                dispatch = None
                mode = "STANDBY_MONITORING"
                advisory = (
                    "Hold overland sortie if wind >= 45 km/h; stage 72h reserves and Iridium backup."
                    if weather.get("flight_condition") == "SEVERE_WHITEOUT"
                    else "Nominal polar SAR readiness."
                )

            llm_res = await llm_client.complete(
                system_prompt=self.system_prompt,
                user_prompt=(
                    f"Station: {station_id} | Mode: {mode}\n"
                    f"Weather: {weather}\n"
                    f"Dispatch Record: {dispatch}\n"
                    f"Peer Agent Findings:\n{peer_context}\n"
                    f"SOP Context:\n{rag_context}"
                ),
                fallback_summary=f"[{mode}] {advisory} ({' '.join(citations)})",
                max_tokens=200,
            )
        telemetry.record_agent(self.name, timer.elapsed_ms)
        return {
            "agent": self.name,
            "role": self.role,
            "mode": mode,
            "dispatch": dispatch,
            "flight_condition": weather.get("flight_condition", "CLEAR"),
            "advisory": advisory,
            "rag_context": rag_context,
            "citations": citations,
            "reasoning": llm_res.content,
            "llm_provider": llm_res.provider,
            "llm_model": llm_res.model,
            "tokens": llm_res.tokens_estimated,
            "used_fallback": llm_res.used_fallback,
            "duration_ms": round(timer.elapsed_ms, 2),
            "tools_used": ["triage_and_log_emergency", "rag_retrieve"] if is_emergency else ["rag_retrieve"],
        }
