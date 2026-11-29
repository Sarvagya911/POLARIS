"""Async multi-agent orchestrator with parallel LLM reasoning, peer delegation, validation, and streaming."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from app.agents.kernel_adapter import GroupChatLog, SemanticKernelRegistry
from app.agents.llm_client import llm_client
from app.agents.specialized_agents import (
    EmergencyCoordinatorAgent,
    ExpeditionPlannerAgent,
    InventoryAgent,
)
from app.core.security import AuthenticatedUser, Permission, check_role_action_allowed, inspect_prompt_safety
from app.core.telemetry import Timer, get_logger, telemetry
from app.core.validation import validate_agent_output
from app.db.state_store import state_store

logger = get_logger("polaris.orchestrator")


class EventBroadcaster:
    """Async pub/sub broadcaster for streaming live multi-agent events to WebSocket clients."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    async def publish(self, event_type: str, payload: dict[str, Any]) -> None:
        event = {"event": event_type, "payload": payload}
        for q in list(self._subscribers):
            await q.put(event)


broadcaster = EventBroadcaster()


class PolarisOrchestrator:
    """Coordinates ExpeditionPlanner, InventoryAgent, and EmergencyCoordinator asynchronously."""

    def __init__(self) -> None:
        self.planner = ExpeditionPlannerAgent()
        self.inventory = InventoryAgent()
        self.emergency = EmergencyCoordinatorAgent()
        self.kernel = SemanticKernelRegistry()
        self.kernel.add_plugin(self.planner, "planner")
        self.kernel.add_plugin(self.inventory, "inventory")
        self.kernel.add_plugin(self.emergency, "emergency")

    async def run_mission(
        self,
        user: AuthenticatedUser,
        objective: str,
        origin_station: str,
        destination_station: str,
        required_sku: str | None = None,
        required_qty: int = 0,
        execute_transfer: bool = False,
        is_emergency: bool = False,
        incident_type: str = "LOGISTICS_RESUPPLY",
    ) -> dict[str, Any]:
        """Execute a distributed multi-agent mission workflow with independent agent LLM reasoning."""
        guard = inspect_prompt_safety(objective)
        if not guard.safe:
            state_store.append_audit(
                user.username,
                user.role.value,
                "MISSION_BLOCKED",
                destination_station,
                "BLOCKED",
                f"Guardrail triggered: {', '.join(guard.triggered_rules)}",
            )
            raise ValueError(f"Prompt blocked by security guardrail: {', '.join(guard.triggered_rules)}")

        check_role_action_allowed(user, [Permission.MISSION_PLAN])
        if execute_transfer:
            check_role_action_allowed(user, [Permission.INVENTORY_WRITE])
        if is_emergency:
            check_role_action_allowed(user, [Permission.EMERGENCY_DISPATCH])

        mission_id = f"EXP-{uuid.uuid4().hex[:6].upper()}"
        chat = GroupChatLog()

        with Timer() as mission_timer:
            await broadcaster.publish(
                "mission_started",
                {
                    "mission_id": mission_id,
                    "actor": user.username,
                    "role": user.role.value,
                    "origin": origin_station,
                    "destination": destination_station,
                },
            )

            chat.post(
                "MissionControl",
                "ExpeditionPlanner, InventoryAgent",
                f"[{mission_id}] Delegating parallel route & inventory audit for {origin_station} -> {destination_station}: {guard.sanitized_text}",
            )
            await broadcaster.publish("agent_message", chat.messages[-1].__dict__)

            # Stage 1: Parallel independent agent execution + LLM reasoning
            await broadcaster.publish("agent_status", {"agent": "ExpeditionPlanner", "status": "REASONING"})
            await broadcaster.publish("agent_status", {"agent": "InventoryAgent", "status": "REASONING"})

            planner_res, inventory_res = await asyncio.gather(
                self.kernel.invoke(
                    "planner",
                    "plan_route",
                    origin=origin_station,
                    destination=destination_station,
                    objective=guard.sanitized_text,
                ),
                self.kernel.invoke(
                    "inventory",
                    "audit_and_resupply",
                    destination=destination_station,
                    required_sku=required_sku,
                    required_qty=required_qty,
                    execute_transfer=execute_transfer,
                ),
            )
            weather_res = planner_res["destination_weather"]

            chat.post(
                "ExpeditionPlanner",
                "EmergencyCoordinator",
                planner_res["reasoning"],
                metadata={
                    "citations": planner_res["citations"],
                    "provider": planner_res["llm_provider"],
                    "duration_ms": planner_res["duration_ms"],
                },
            )
            await broadcaster.publish("agent_status", {"agent": "ExpeditionPlanner", "status": "DONE", "data": planner_res})
            await broadcaster.publish("agent_message", chat.messages[-1].__dict__)

            chat.post(
                "InventoryAgent",
                "EmergencyCoordinator",
                inventory_res["reasoning"],
                metadata={
                    "citations": inventory_res["citations"],
                    "provider": inventory_res["llm_provider"],
                    "duration_ms": inventory_res["duration_ms"],
                },
            )
            await broadcaster.publish("agent_status", {"agent": "InventoryAgent", "status": "DONE", "data": inventory_res})
            await broadcaster.publish("agent_message", chat.messages[-1].__dict__)

            # Stage 2: EmergencyCoordinator evaluates peer findings + hazard state
            await broadcaster.publish("agent_status", {"agent": "EmergencyCoordinator", "status": "REASONING"})
            peer_context = (
                f"ExpeditionPlanner: {planner_res['reasoning']}\n"
                f"InventoryAgent: {inventory_res['reasoning']}"
            )
            emergency_res = await self.kernel.invoke(
                "emergency",
                "assess_emergency",
                station_id=destination_station,
                weather=weather_res,
                is_emergency=is_emergency,
                incident_type=incident_type,
                description=guard.sanitized_text,
                peer_context=peer_context,
            )
            chat.post(
                "EmergencyCoordinator",
                "MissionControl",
                emergency_res["reasoning"],
                metadata={
                    "citations": emergency_res["citations"],
                    "provider": emergency_res["llm_provider"],
                    "duration_ms": emergency_res["duration_ms"],
                },
            )
            await broadcaster.publish("agent_status", {"agent": "EmergencyCoordinator", "status": "DONE", "data": emergency_res})
            await broadcaster.publish("agent_message", chat.messages[-1].__dict__)

            # Stage 3: Commander Synthesis across all 3 agent briefings
            await broadcaster.publish("agent_status", {"agent": "CommanderSynthesizer", "status": "REASONING"})
            all_citations = sorted(
                set(planner_res["citations"] + inventory_res["citations"] + emergency_res["citations"])
            )
            fallback_summary = (
                f"Mission {mission_id} ({origin_station} -> {destination_station}): "
                f"{planner_res['reasoning']} {inventory_res['reasoning']} {emergency_res['reasoning']}"
            )

            commander_res = await llm_client.complete(
                system_prompt=(
                    "You are POLARIS Commander Synthesizer. Combine the three specialist agent reports into one "
                    "executive operational order (3-4 sentences). Use ONLY verified station IDs, quantities, and SOP citations."
                ),
                user_prompt=(
                    f"Objective: {guard.sanitized_text}\n"
                    f"1) ExpeditionPlanner: {planner_res['reasoning']}\n"
                    f"2) InventoryAgent: {inventory_res['reasoning']}\n"
                    f"3) EmergencyCoordinator: {emergency_res['reasoning']}\n"
                    f"Verified Citations: {all_citations}"
                ),
                fallback_summary=fallback_summary,
                max_tokens=260,
            )

            # Stage 4: Grounding & hallucination validation
            known_stations = {s["id"] for s in state_store.get_stations()}
            full_inventory = state_store.get_inventory()
            validation = validate_agent_output(
                response_text=commander_res.content,
                known_station_ids=known_stations,
                inventory_snapshot=full_inventory,
                rag_citations=all_citations,
            )

            total_tokens = (
                planner_res["tokens"]
                + inventory_res["tokens"]
                + emergency_res["tokens"]
                + commander_res.tokens_estimated
            )

            state_store.record_expedition(
                expedition_id=mission_id,
                title=guard.sanitized_text[:80],
                origin_station=origin_station,
                destination_station=destination_station,
                assigned_agents=["ExpeditionPlanner", "InventoryAgent", "EmergencyCoordinator"],
                summary=commander_res.content,
                created_by=user.username,
                status="EMERGENCY_ACTIVE" if is_emergency else "PLANNED",
            )
            state_store.append_audit(
                user.username,
                user.role.value,
                "MISSION_EXECUTED",
                f"{origin_station}->{destination_station}",
                "GROUNDED" if validation.is_grounded else "FLAGGED",
                f"mission_id={mission_id}, llm_calls=4, provider={commander_res.provider}, transfer={execute_transfer}",
            )

        telemetry.record_mission(mission_timer.elapsed_ms, tokens=total_tokens)
        logger.info(
            "Mission completed",
            extra={"extra_data": {"mission_id": mission_id, "duration_ms": round(mission_timer.elapsed_ms, 2), "llm_calls": 4}},
        )

        agents_breakdown = [
            {
                "name": planner_res["agent"],
                "role": planner_res["role"],
                "provider": planner_res["llm_provider"],
                "model": planner_res["llm_model"],
                "tokens": planner_res["tokens"],
                "duration_ms": planner_res["duration_ms"],
                "tools_used": planner_res["tools_used"],
                "reasoning": planner_res["reasoning"],
            },
            {
                "name": inventory_res["agent"],
                "role": inventory_res["role"],
                "provider": inventory_res["llm_provider"],
                "model": inventory_res["llm_model"],
                "tokens": inventory_res["tokens"],
                "duration_ms": inventory_res["duration_ms"],
                "tools_used": inventory_res["tools_used"],
                "reasoning": inventory_res["reasoning"],
            },
            {
                "name": emergency_res["agent"],
                "role": emergency_res["role"],
                "provider": emergency_res["llm_provider"],
                "model": emergency_res["llm_model"],
                "tokens": emergency_res["tokens"],
                "duration_ms": emergency_res["duration_ms"],
                "tools_used": emergency_res["tools_used"],
                "reasoning": emergency_res["reasoning"],
            },
        ]

        await broadcaster.publish("mission_completed", {"mission_id": mission_id})

        return {
            "mission_id": mission_id,
            "objective": guard.sanitized_text,
            "llm_provider": commander_res.provider,
            "llm_model": commander_res.model,
            "llm_calls_count": 4,
            "total_tokens": total_tokens,
            "used_fallback": commander_res.used_fallback,
            "summary": commander_res.content,
            "agents_breakdown": agents_breakdown,
            "route": planner_res["route"],
            "weather": weather_res,
            "inventory": inventory_res,
            "emergency": emergency_res,
            "citations": all_citations,
            "validation": {
                "is_grounded": validation.is_grounded,
                "warnings": validation.warnings,
                "verified_stations": validation.verified_stations,
            },
            "agent_transcript": chat.to_dicts(),
            "duration_ms": round(mission_timer.elapsed_ms, 2),
        }


orchestrator = PolarisOrchestrator()
