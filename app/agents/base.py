"""Base contract for POLARIS specialist agents with enforced tool allowlists."""

from __future__ import annotations

import inspect
import uuid
from typing import Any, Callable

from app.agents.kernel_adapter import ConversableAgent
from app.core.telemetry import Timer
from app.domain.models import AgentFinding, AgentStatus, DataSourceType, ToolExecution


class SpecialistAgent(ConversableAgent):
    """Base class enforcing tool allowlists, typed findings, and trace recording."""

    allowed_tools: set[str] = set()

    def __init__(self, name: str, role: str, system_prompt: str, allowed_tools: set[str]) -> None:
        super().__init__(name=name, role=role, system_prompt=system_prompt)
        self.allowed_tools = set(allowed_tools)

    async def invoke_tool(
        self,
        mission_id: str,
        tool_name: str,
        fn: Callable[..., Any],
        *args: Any,
        source_type: DataSourceType = DataSourceType.LIVE,
        input_summary: str = "",
        tool_traces: list[ToolExecution] | None = None,
        **kwargs: Any,
    ) -> Any:
        """Execute a tool only if it is in this agent's declared allowlist."""
        if tool_name not in self.allowed_tools:
            raise PermissionError(
                f"Agent '{self.name}' is not permitted to invoke tool '{tool_name}'. "
                f"Allowed: {sorted(self.allowed_tools)}"
            )
        call_id = f"TOOL-{uuid.uuid4().hex[:6].upper()}"
        with Timer() as timer:
            try:
                res = fn(*args, **kwargs)
                if inspect.isawaitable(res):
                    res = await res
                status = "ok"
                result_summary = str(type(res).__name__)
                if isinstance(res, dict):
                    result_summary = ", ".join(f"{k}={res[k]}" for k in list(res.keys())[:4])[:160]
                elif isinstance(res, list):
                    result_summary = f"{len(res)} item(s)"
            except Exception as exc:
                if tool_traces is not None:
                    tool_traces.append(
                        ToolExecution(
                            tool_call_id=call_id,
                            mission_id=mission_id,
                            agent_name=self.name,
                            tool_name=tool_name,
                            input_summary=input_summary or tool_name,
                            result_summary=str(exc)[:160],
                            status="error",
                            duration_ms=round(timer.elapsed_ms, 2),
                            source=source_type,
                        )
                    )
                raise

        if tool_traces is not None:
            actual_source = source_type
            if isinstance(res, dict) and res.get("source_type") in DataSourceType._value2member_map_:
                actual_source = DataSourceType(res["source_type"])
            tool_traces.append(
                ToolExecution(
                    tool_call_id=call_id,
                    mission_id=mission_id,
                    agent_name=self.name,
                    tool_name=tool_name,
                    input_summary=input_summary or tool_name,
                    result_summary=result_summary,
                    status=status,
                    duration_ms=round(timer.elapsed_ms, 2),
                    source=actual_source,
                )
            )
        return res

    def make_finding(
        self,
        mission_id: str,
        task_id: str,
        summary: str,
        status: AgentStatus = AgentStatus.DONE,
        structured_data: dict[str, Any] | None = None,
        evidence_refs: list[str] | None = None,
        citations: list[str] | None = None,
        risks: list[str] | None = None,
        assumptions: list[str] | None = None,
        warnings: list[str] | None = None,
        tools_used: list[str] | None = None,
        recommended_next_action: str = "",
        source_type: DataSourceType = DataSourceType.LIVE,
        llm_provider: str = "offline",
        llm_model: str = "polaris-rule-synth-v1",
        tokens: int = 0,
        used_fallback: bool = False,
        duration_ms: float = 0.0,
    ) -> AgentFinding:
        """Build a standardized AgentFinding contract."""
        return AgentFinding(
            mission_id=mission_id,
            task_id=task_id,
            agent_run_id=f"RUN-{uuid.uuid4().hex[:6].upper()}",
            agent_name=self.name,
            role=self.role,
            status=status,
            summary=summary,
            structured_data=structured_data or {},
            evidence_refs=evidence_refs or [],
            citations=citations or [],
            risks=risks or [],
            assumptions=assumptions or [],
            warnings=warnings or [],
            tools_used=tools_used or [],
            recommended_next_action=recommended_next_action,
            source_type=source_type,
            llm_provider=llm_provider,
            llm_model=llm_model,
            tokens=tokens,
            used_fallback=used_fallback,
            duration_ms=round(duration_ms, 2),
        )
