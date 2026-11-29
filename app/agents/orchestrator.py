"""Async multi-agent orchestrator with state machine, parallel execution, revision loop, and approval gating."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from typing import Any

from app.agents.kernel_adapter import GroupChatLog, SemanticKernelRegistry
from app.agents.llm_client import llm_client
from app.agents.specialized_agents import (
    EmergencyCoordinatorAgent,
    ExpeditionPlannerAgent,
    InventoryAgent,
    SafetyComplianceAgent,
    WeatherRiskAgent,
)
from app.core.security import AuthenticatedUser, Permission, check_role_action_allowed, inspect_prompt_safety
from app.core.telemetry import Timer, get_logger, telemetry
from app.core.validation import validate_agent_output, validate_structured_findings
from app.db.state_store import state_store
from app.domain.models import (
    AgentFinding,
    AgentStatus,
    ApprovalRecord,
    ApprovalStatus,
    Mission,
    MissionReport,
    MissionStatus,
    SafetyVerdict,
    ToolExecution,
    can_transition,
    compute_payload_hash,
)
from app.tools.emergency_tools import triage_and_log_emergency
from app.tools.inventory_tools import execute_stock_transfer

logger = get_logger("polaris.orchestrator")

MAX_REVISION_ROUNDS = 2
AGENT_TIMEOUT_SECONDS = 25.0


class EventBroadcaster:
    """Async pub/sub broadcaster that persists mission events before streaming."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    async def publish(
        self,
        event_type: str,
        payload: dict[str, Any],
        mission_id: str | None = None,
        persist: bool = False,
    ) -> dict[str, Any]:
        event_id = f"EVT-{uuid.uuid4().hex[:8].upper()}"
        ts = datetime.now(timezone.utc).isoformat()
        event = {
            "event_id": event_id,
            "mission_id": mission_id or payload.get("mission_id"),
            "timestamp": ts,
            "event": event_type,
            "event_type": event_type,
            "payload": payload,
        }
        if persist and event["mission_id"]:
            state_store.append_mission_event(
                event_id=event_id,
                mission_id=str(event["mission_id"]),
                event_type=event_type,
                payload=payload,
                timestamp=ts,
            )
        for q in list(self._subscribers):
            await q.put(event)
        return event


broadcaster = EventBroadcaster()


class PolarisOrchestrator:
    """Coordinates 5 specialist agents through an explicit, persistent mission state machine."""

    def __init__(self) -> None:
        self.planner = ExpeditionPlannerAgent()
        self.weather = WeatherRiskAgent()
        self.inventory = InventoryAgent()
        self.emergency = EmergencyCoordinatorAgent()
        self.safety = SafetyComplianceAgent()
        self.kernel = SemanticKernelRegistry()
        self.kernel.add_plugin(self.planner, "planner")
        self.kernel.add_plugin(self.weather, "weather")
        self.kernel.add_plugin(self.inventory, "inventory")
        self.kernel.add_plugin(self.emergency, "emergency")
        self.kernel.add_plugin(self.safety, "safety")

    def _transition(self, mission: Mission, target: MissionStatus) -> None:
        if not can_transition(mission.status, target):
            raise ValueError(f"Invalid mission transition: {mission.status.value} -> {target.value}")
        mission.status = target
        mission.updated_at = datetime.now(timezone.utc).isoformat()
        state_store.save_mission(mission.model_dump())

    async def create_mission(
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
        vehicle_mode: str | None = None,
        dry_run: bool = False,
    ) -> Mission:
        """Validate input, enforce RBAC, and persist a new DRAFT mission."""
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

        known_ids = {s["id"] for s in state_store.get_stations()}
        if origin_station not in known_ids or destination_station not in known_ids:
            raise ValueError(f"Unknown station in mission request: {origin_station} -> {destination_station}")

        mission_id = f"EXP-{uuid.uuid4().hex[:6].upper()}"
        priority = "EMERGENCY" if is_emergency else ("URGENT" if execute_transfer else "ROUTINE")
        mission = Mission(
            mission_id=mission_id,
            objective=guard.sanitized_text,
            origin_station=origin_station,
            destination_station=destination_station,
            status=MissionStatus.DRAFT,
            priority=priority,
            required_sku=required_sku or None,
            required_qty=max(0, int(required_qty)),
            execute_transfer=execute_transfer,
            is_emergency=is_emergency,
            incident_type=incident_type,
            vehicle_mode=vehicle_mode,
            dry_run=dry_run,
            created_by=user.username,
        )
        state_store.save_mission(mission.model_dump())
        await broadcaster.publish(
            "mission_created",
            {"mission_id": mission_id, "status": mission.status.value, "origin": origin_station, "destination": destination_station},
            mission_id=mission_id,
            persist=True,
        )
        return mission

    async def run_mission_workflow(
        self,
        mission_id: str,
        user: AuthenticatedUser,
    ) -> dict[str, Any]:
        """Run the 5-agent collaborative workflow with bounded safety revision & approval gating."""
        raw = state_store.get_mission(mission_id)
        if not raw:
            raise ValueError(f"Mission {mission_id} not found")
        mission = Mission(**{k: v for k, v in raw.items() if k != "report"})
        if mission.status == MissionStatus.CANCELLED:
            raise ValueError(f"Mission {mission_id} was cancelled")

        chat = GroupChatLog()
        tool_traces: list[ToolExecution] = []
        findings: list[AgentFinding] = []
        avoid_edges: set[tuple[str, str]] = set()

        with Timer() as mission_timer:
            self._transition(mission, MissionStatus.VALIDATING)
            await broadcaster.publish(
                "mission_started",
                {
                    "mission_id": mission_id,
                    "actor": user.username,
                    "role": user.role.value,
                    "origin": mission.origin_station,
                    "destination": mission.destination_station,
                },
                mission_id=mission_id,
                persist=True,
            )

            self._transition(mission, MissionStatus.ASSESSING)
            chat.post(
                "MissionControl",
                "ExpeditionPlanner, InventoryAgent",
                f"[{mission_id}] Starting parallel route and inventory checks ({mission.origin_station} -> {mission.destination_station}).",
            )
            await broadcaster.publish("agent_message", chat.messages[-1].__dict__, mission_id=mission_id, persist=True)
            await broadcaster.publish("agent_status", {"agent": "ExpeditionPlanner", "status": "REASONING"}, mission_id=mission_id, persist=True)
            await broadcaster.publish("agent_status", {"agent": "InventoryAgent", "status": "REASONING"}, mission_id=mission_id, persist=True)

            # Stage 1: Parallel Expedition + Inventory
            planner_f, inventory_f = await asyncio.wait_for(
                asyncio.gather(
                    self.planner.assess(
                        mission_id, "TSK-PLAN", mission.origin_station, mission.destination_station, mission.objective, vehicle_mode=mission.vehicle_mode, tool_traces=tool_traces
                    ),
                    self.inventory.assess(
                        mission_id, "TSK-INV", mission.destination_station, mission.required_sku, mission.required_qty, tool_traces=tool_traces
                    ),
                ),
                timeout=AGENT_TIMEOUT_SECONDS,
            )
            findings.extend([planner_f, inventory_f])

            await broadcaster.publish("agent_status", {"agent": "ExpeditionPlanner", "status": planner_f.status.value}, mission_id=mission_id, persist=True)
            await broadcaster.publish("agent_status", {"agent": "InventoryAgent", "status": inventory_f.status.value}, mission_id=mission_id, persist=True)

            # Stage 2: Weather Risk (depends on planner route)
            route = planner_f.structured_data.get("route", {})
            await broadcaster.publish("agent_status", {"agent": "WeatherRiskAgent", "status": "REASONING"}, mission_id=mission_id, persist=True)
            weather_f = await asyncio.wait_for(
                self.weather.assess(mission_id, "TSK-WX", route, mission.destination_station, tool_traces=tool_traces),
                timeout=AGENT_TIMEOUT_SECONDS,
            )
            findings.append(weather_f)
            await broadcaster.publish("agent_status", {"agent": "WeatherRiskAgent", "status": weather_f.status.value}, mission_id=mission_id, persist=True)

            # Stage 3: Emergency Coordinator (depends on weather + objective)
            dest_weather = weather_f.structured_data.get("destination_weather", {})
            await broadcaster.publish("agent_status", {"agent": "EmergencyCoordinator", "status": "REASONING"}, mission_id=mission_id, persist=True)
            emergency_f = await asyncio.wait_for(
                self.emergency.assess(
                    mission_id,
                    "TSK-EMG",
                    mission.destination_station,
                    mission.objective,
                    dest_weather,
                    is_emergency=mission.is_emergency,
                    incident_type=mission.incident_type,
                    tool_traces=tool_traces,
                ),
                timeout=AGENT_TIMEOUT_SECONDS,
            )
            findings.append(emergency_f)
            await broadcaster.publish("agent_status", {"agent": "EmergencyCoordinator", "status": emergency_f.status.value}, mission_id=mission_id, persist=True)

            # Stage 4: Safety & Compliance Review + Bounded Revision Loop
            self._transition(mission, MissionStatus.SAFETY_REVIEW)
            has_revised = False
            safety_f = await self.safety.review(
                mission_id, "TSK-SAF", mission.objective, mission.origin_station, planner_f, weather_f, inventory_f, has_revised=False, tool_traces=tool_traces
            )
            findings.append(safety_f)

            while (
                safety_f.structured_data.get("verdict") == SafetyVerdict.NEEDS_REVISION.value
                and mission.revision_count < MAX_REVISION_ROUNDS
            ):
                mission.revision_count += 1
                self._transition(mission, MissionStatus.NEEDS_REVISION)
                affected = weather_f.structured_data.get("route_risk", {}).get("affected_legs", [])
                for leg in affected:
                    avoid_edges.add((leg["from"], leg["to"]))
                chat.post(
                    "SafetyComplianceAgent",
                    "ExpeditionPlanner",
                    f"[{mission_id}] Revision #{mission.revision_count}: {safety_f.summary}",
                )
                await broadcaster.publish("agent_message", chat.messages[-1].__dict__, mission_id=mission_id, persist=True)
                await broadcaster.publish("agent_status", {"agent": "SafetyComplianceAgent", "status": "NEEDS_REVISION"}, mission_id=mission_id, persist=True)

                self._transition(mission, MissionStatus.ASSESSING)
                revised_planner = await self.planner.assess(
                    mission_id,
                    f"TSK-PLAN-R{mission.revision_count}",
                    mission.origin_station,
                    mission.destination_station,
                    mission.objective,
                    avoid_edges=avoid_edges,
                    tool_traces=tool_traces,
                )
                if revised_planner.status == AgentStatus.DONE:
                    planner_f = revised_planner
                    route = planner_f.structured_data.get("route", {})
                    weather_f = await self.weather.assess(
                        mission_id, f"TSK-WX-R{mission.revision_count}", route, mission.destination_station, tool_traces=tool_traces
                    )
                    findings.extend([planner_f, weather_f])
                has_revised = True
                self._transition(mission, MissionStatus.SAFETY_REVIEW)
                safety_f = await self.safety.review(
                    mission_id,
                    f"TSK-SAF-R{mission.revision_count}",
                    mission.objective,
                    mission.origin_station,
                    planner_f,
                    weather_f,
                    inventory_f,
                    has_revised=True,
                    tool_traces=tool_traces,
                )
                findings.append(safety_f)

            await broadcaster.publish("agent_status", {"agent": "SafetyComplianceAgent", "status": safety_f.status.value}, mission_id=mission_id, persist=True)

            verdict_str = safety_f.structured_data.get("verdict", SafetyVerdict.PASS.value)
            verdict = SafetyVerdict(verdict_str)

            # Determine proposed consequential write actions (skipped in dry-run simulation mode)
            approvals: list[ApprovalRecord] = []
            transfer_prop = inventory_f.structured_data.get("transfer_proposal")
            if not mission.dry_run and verdict != SafetyVerdict.BLOCKED and transfer_prop:
                apr = ApprovalRecord(
                    approval_id=f"APR-{uuid.uuid4().hex[:6].upper()}",
                    mission_id=mission_id,
                    action_type="STOCK_TRANSFER",
                    action_payload=transfer_prop,
                    payload_hash=compute_payload_hash(transfer_prop),
                    impact_summary=f"Move {transfer_prop['quantity']} {transfer_prop['sku']} from {transfer_prop['from_station']} to {transfer_prop['to_station']}.",
                    required_permission=Permission.INVENTORY_WRITE.value,
                    requested_by=user.username,
                )
                approvals.append(apr)
                state_store.save_approval(apr.model_dump())

            if not mission.dry_run and verdict != SafetyVerdict.BLOCKED and mission.is_emergency:
                emg_payload = {
                    "station_id": mission.destination_station,
                    "incident_type": mission.incident_type,
                    "severity": emergency_f.structured_data.get("classification", {}).get("severity", "HIGH"),
                    "description": mission.objective,
                }
                apr_emg = ApprovalRecord(
                    approval_id=f"APR-{uuid.uuid4().hex[:6].upper()}",
                    mission_id=mission_id,
                    action_type="EMERGENCY_DISPATCH",
                    action_payload=emg_payload,
                    payload_hash=compute_payload_hash(emg_payload),
                    impact_summary=f"Log simulated {mission.incident_type} emergency dispatch for {mission.destination_station}.",
                    required_permission=Permission.EMERGENCY_DISPATCH.value,
                    requested_by=user.username,
                )
                approvals.append(apr_emg)
                state_store.save_approval(apr_emg.model_dump())

            # Synthesis (Commander)
            all_citations = sorted(set(planner_f.citations + emergency_f.citations + safety_f.citations))
            latest_by_agent = {f.agent_name: f for f in findings}
            ordered_agents = [
                latest_by_agent[n]
                for n in ("ExpeditionPlanner", "WeatherRiskAgent", "InventoryAgent", "EmergencyCoordinator", "SafetyComplianceAgent")
                if n in latest_by_agent
            ]
            fallback_summary = (
                f"Mission {mission_id} ({mission.origin_station} -> {mission.destination_station}): "
                f"{planner_f.summary} {weather_f.summary} {inventory_f.summary} {safety_f.summary}"
            )
            commander_res = await llm_client.complete(
                system_prompt="You are the POLARIS Commander. Summarize the 5 specialist findings into 3 clear sentences citing exact stations and SOPs.",
                user_prompt="\n".join(f"[{f.agent_name}] {f.summary}" for f in ordered_agents),
                fallback_summary=fallback_summary,
                max_tokens=220,
            )

            # Grounding & structured validation
            known_ids = {s["id"] for s in state_store.get_stations()}
            inv_snapshot = state_store.get_inventory()
            prose_val = validate_agent_output(commander_res.content, known_ids, inv_snapshot, all_citations)
            struct_warnings = validate_structured_findings([f.model_dump() for f in ordered_agents], known_ids)
            all_warnings = prose_val.warnings + struct_warnings

            # Determine final mission status
            any_failed = any(f.status == AgentStatus.FAILED for f in ordered_agents)
            pending_approvals = [a for a in approvals if a.status == ApprovalStatus.PROPOSED]
            if verdict == SafetyVerdict.BLOCKED:
                self._transition(mission, MissionStatus.BLOCKED)
            elif any_failed:
                self._transition(mission, MissionStatus.PARTIAL)
            elif pending_approvals:
                self._transition(mission, MissionStatus.AWAITING_APPROVAL)
            else:
                self._transition(mission, MissionStatus.COMPLETED)

            for f in findings:
                state_store.save_agent_finding(f.model_dump())
            for t in tool_traces:
                state_store.save_tool_execution(t.model_dump())

            report = MissionReport(
                mission_id=mission_id,
                status=mission.status,
                objective=mission.objective,
                origin_station=mission.origin_station,
                destination_station=mission.destination_station,
                executive_summary=commander_res.content,
                safety_verdict=verdict,
                safety_reasons=safety_f.structured_data.get("reasons", []),
                route=route,
                weather=dest_weather,
                inventory=inventory_f.structured_data,
                emergency=emergency_f.structured_data,
                approvals=approvals,
                findings=ordered_agents,
                tool_executions=tool_traces,
                citations=all_citations,
                assumptions=planner_f.assumptions,
                warnings=all_warnings,
            )
            state_store.save_mission(mission.model_dump(), report_data=report.model_dump())
            if not mission.dry_run:
                state_store.record_expedition(
                    expedition_id=mission_id,
                    title=mission.objective[:90],
                    origin_station=mission.origin_station,
                    destination_station=mission.destination_station,
                    assigned_agents=[f.agent_name for f in ordered_agents],
                    summary=commander_res.content,
                    created_by=user.username,
                    status=mission.status.value,
                )
            state_store.append_audit(
                user.username,
                user.role.value,
                "MISSION_RUN",
                mission.destination_station,
                mission.status.value,
                f"Mission {mission_id} -> {mission.status.value} (safety={verdict.value})",
            )

        total_tokens = sum(f.tokens for f in ordered_agents) + commander_res.tokens_estimated
        telemetry.record_mission(mission_timer.elapsed_ms, total_tokens)
        await broadcaster.publish(
            "mission_completed",
            {
                "mission_id": mission_id,
                "status": mission.status.value,
                "safety_verdict": verdict.value,
                "duration_ms": round(mission_timer.elapsed_ms, 2),
                "total_tokens": total_tokens,
            },
            mission_id=mission_id,
            persist=True,
        )
        logger.info(
            "Mission completed",
            extra={"data": {"mission_id": mission_id, "status": mission.status.value, "duration_ms": round(mission_timer.elapsed_ms, 2)}},
        )

        return {
            "mission_id": mission_id,
            "dry_run": mission.dry_run,
            "vehicle_mode": mission.vehicle_mode,
            "status": mission.status.value,
            "safety_verdict": verdict.value,
            "safety_reasons": safety_f.structured_data.get("reasons", []),
            "revision_count": mission.revision_count,
            "origin": mission.origin_station,
            "destination": mission.destination_station,
            "route": route,
            "alternative_routes": planner_f.structured_data.get("alternative_routes", []),
            "weather": dest_weather,
            "weather_risk": weather_f.structured_data.get("route_risk", {}),
            "inventory": inventory_f.structured_data,
            "emergency": emergency_f.structured_data,
            "approvals": [a.model_dump() for a in approvals],
            "citations": all_citations,
            "summary": commander_res.content,
            "validation": {
                "is_grounded": len(all_warnings) == 0,
                "warnings": all_warnings,
                "verified_stations": prose_val.verified_stations,
            },
            "agents_breakdown": [
                {
                    "name": f.agent_name,
                    "role": f.role,
                    "status": f.status.value,
                    "provider": f.llm_provider,
                    "model": f.llm_model,
                    "tokens": f.tokens,
                    "used_fallback": f.used_fallback,
                    "duration_ms": f.duration_ms,
                    "tools_used": f.tools_used,
                    "reasoning": f.summary,
                    "source_type": f.source_type.value,
                }
                for f in ordered_agents
            ],
            "tool_executions": [t.model_dump() for t in tool_traces],
            "agent_transcript": [m.__dict__ for m in chat.messages],
            "llm_calls_count": len(ordered_agents) + 1,
            "total_tokens": total_tokens,
            "duration_ms": round(mission_timer.elapsed_ms, 2),
        }

    async def _execute_approval_internal(self, apr: ApprovalRecord, user: AuthenticatedUser) -> ApprovalRecord:
        """Execute an approved write action idempotently and record audit trail."""
        check_role_action_allowed(user, [Permission(apr.required_permission)])
        if apr.action_type == "STOCK_TRANSFER":
            p = apr.action_payload
            res = execute_stock_transfer(
                from_station=p["from_station"],
                to_station=p["to_station"],
                sku=p["sku"],
                quantity=int(p["quantity"]),
                action_id=apr.approval_id,
            )
            apr.result = res
        elif apr.action_type == "EMERGENCY_DISPATCH":
            p = apr.action_payload
            res = triage_and_log_emergency(
                station_id=p["station_id"],
                incident_type=p["incident_type"],
                severity=p["severity"],
                description=p["description"],
                simulated=True,
                action_id=apr.approval_id,
            )
            apr.result = res
        apr.status = ApprovalStatus.EXECUTED
        apr.approved_by = user.username
        apr.timestamp = datetime.now(timezone.utc).isoformat()
        state_store.save_approval(apr.model_dump())
        state_store.append_audit(
            user.username,
            user.role.value,
            f"APPROVAL_EXECUTED:{apr.action_type}",
            apr.mission_id,
            "SUCCESS",
            apr.impact_summary,
        )
        return apr

    async def approve_mission_action(self, mission_id: str, approval_id: str | None, user: AuthenticatedUser) -> dict[str, Any]:
        """Approve and execute a PROPOSED action for a mission in AWAITING_APPROVAL or EXECUTING."""
        raw = state_store.get_mission(mission_id)
        if not raw:
            raise ValueError(f"Mission {mission_id} not found")
        mission = Mission(**{k: v for k, v in raw.items() if k != "report"})
        if mission.status == MissionStatus.BLOCKED:
            raise PermissionError("Cannot approve actions on a BLOCKED mission.")
        if mission.status not in (MissionStatus.AWAITING_APPROVAL, MissionStatus.EXECUTING):
            raise ValueError(
                f"Mission {mission_id} is in {mission.status.value} state, not AWAITING_APPROVAL or EXECUTING."
            )

        approvals = [ApprovalRecord(**a) for a in state_store.get_mission_approvals(mission_id)]
        if approval_id is None:
            target = next((a for a in approvals if a.status == ApprovalStatus.PROPOSED), None) or (
                approvals[0] if approvals else None
            )
        else:
            target = next((a for a in approvals if a.approval_id == approval_id), None)
        if not target:
            raise ValueError("Approval record not found.")
        if target.status != ApprovalStatus.PROPOSED:
            raise ValueError(f"Approval {target.approval_id} is {target.status.value}; only PROPOSED approvals can be executed.")
        if not target.payload_hash or target.payload_hash != compute_payload_hash(target.action_payload):
            raise PermissionError(f"Approval {target.approval_id} payload integrity check failed or missing hash; new approval required.")

        # Atomically claim the approval so concurrent requests cannot double-execute it
        if not state_store.claim_approval(target.approval_id, new_status="EXECUTING"):
            raise ValueError(f"Approval {target.approval_id} was already claimed or executed.")

        if mission.status == MissionStatus.AWAITING_APPROVAL:
            self._transition(mission, MissionStatus.EXECUTING)
        try:
            await self._execute_approval_internal(target, user)
        except Exception:
            target.status = ApprovalStatus.PROPOSED
            state_store.save_approval(target.model_dump())
            raise

        # Refresh approvals & mark completed only when all approvals are terminal (none PROPOSED or EXECUTING)
        refreshed = [ApprovalRecord(**a) for a in state_store.get_mission_approvals(mission_id)]
        if not any(a.status in (ApprovalStatus.PROPOSED,) for a in refreshed):
            self._transition(mission, MissionStatus.COMPLETED)
            state_store.update_expedition_status(mission_id, MissionStatus.COMPLETED.value)
        await broadcaster.publish(
            "approval_executed",
            {"mission_id": mission_id, "approval_id": target.approval_id, "status": mission.status.value},
            mission_id=mission_id,
            persist=True,
        )
        return {"mission_id": mission_id, "status": mission.status.value, "approval": target.model_dump()}

    async def reject_mission_action(self, mission_id: str, approval_id: str | None, user: AuthenticatedUser, reason: str = "") -> dict[str, Any]:
        """Reject a proposed action without mutating inventory/incidents; complete mission only when all actions are terminal."""
        raw = state_store.get_mission(mission_id)
        if not raw:
            raise ValueError(f"Mission {mission_id} not found")
        mission = Mission(**{k: v for k, v in raw.items() if k != "report"})
        if mission.status not in (MissionStatus.AWAITING_APPROVAL, MissionStatus.EXECUTING):
            raise ValueError(f"Mission {mission_id} is in {mission.status.value} state; cannot reject actions.")
        approvals = [ApprovalRecord(**a) for a in state_store.get_mission_approvals(mission_id)]
        if approval_id is None:
            target = next((a for a in approvals if a.status == ApprovalStatus.PROPOSED), None) or (
                approvals[0] if approvals else None
            )
        else:
            target = next((a for a in approvals if a.approval_id == approval_id), None)
        if not target:
            raise ValueError("Approval record not found.")
        if target.status != ApprovalStatus.PROPOSED:
            raise ValueError(f"Approval {target.approval_id} is already {target.status.value}.")
        if not state_store.claim_approval(target.approval_id, new_status=ApprovalStatus.REJECTED.value):
            raise ValueError(f"Approval {target.approval_id} was already claimed or decided.")
        target.status = ApprovalStatus.REJECTED
        target.approved_by = user.username
        target.reason = reason or "Rejected by operator"
        target.timestamp = datetime.now(timezone.utc).isoformat()
        state_store.save_approval(target.model_dump())
        state_store.append_audit(user.username, user.role.value, "APPROVAL_REJECTED", mission_id, "DENIED", target.reason)

        refreshed = [ApprovalRecord(**a) for a in state_store.get_mission_approvals(mission_id)]
        if not any(a.status == ApprovalStatus.PROPOSED for a in refreshed):
            self._transition(mission, MissionStatus.COMPLETED)
            state_store.update_expedition_status(mission_id, MissionStatus.COMPLETED.value)
        return {"mission_id": mission_id, "status": mission.status.value, "approval": target.model_dump()}

    async def cancel_mission(self, mission_id: str, user: AuthenticatedUser, reason: str = "") -> dict[str, Any]:
        """Cancel a mission safely."""
        raw = state_store.get_mission(mission_id)
        if not raw:
            raise ValueError(f"Mission {mission_id} not found")
        mission = Mission(**{k: v for k, v in raw.items() if k != "report"})
        self._transition(mission, MissionStatus.CANCELLED)
        state_store.update_expedition_status(mission_id, MissionStatus.CANCELLED.value)
        state_store.append_audit(user.username, user.role.value, "MISSION_CANCELLED", mission_id, "CANCELLED", reason or "Cancelled by operator")
        return {"mission_id": mission_id, "status": mission.status.value}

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
        vehicle_mode: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Backwards-compatible single-call mission runner."""
        mission = await self.create_mission(
            user=user,
            objective=objective,
            origin_station=origin_station,
            destination_station=destination_station,
            required_sku=required_sku,
            required_qty=required_qty,
            execute_transfer=execute_transfer,
            is_emergency=is_emergency,
            incident_type=incident_type,
            vehicle_mode=vehicle_mode,
            dry_run=dry_run,
        )
        return await self.run_mission_workflow(mission.mission_id, user=user)


orchestrator = PolarisOrchestrator()
