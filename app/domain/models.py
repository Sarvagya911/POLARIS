"""Typed Pydantic domain contracts, enums, and state machine rules for POLARIS."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
import hashlib
import json
from typing import Any

from pydantic import BaseModel, Field


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


class MissionStatus(str, Enum):
    """Explicit lifecycle states for a POLARIS mission."""

    DRAFT = "DRAFT"
    VALIDATING = "VALIDATING"
    ASSESSING = "ASSESSING"
    SAFETY_REVIEW = "SAFETY_REVIEW"
    NEEDS_REVISION = "NEEDS_REVISION"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    EXECUTING = "EXECUTING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"
    CANCELLED = "CANCELLED"
    PARTIAL = "PARTIAL"


VALID_MISSION_TRANSITIONS: dict[MissionStatus, set[MissionStatus]] = {
    MissionStatus.DRAFT: {MissionStatus.VALIDATING, MissionStatus.CANCELLED},
    MissionStatus.VALIDATING: {MissionStatus.ASSESSING, MissionStatus.BLOCKED, MissionStatus.FAILED, MissionStatus.CANCELLED},
    MissionStatus.ASSESSING: {
        MissionStatus.SAFETY_REVIEW,
        MissionStatus.PARTIAL,
        MissionStatus.FAILED,
        MissionStatus.CANCELLED,
    },
    MissionStatus.SAFETY_REVIEW: {
        MissionStatus.NEEDS_REVISION,
        MissionStatus.AWAITING_APPROVAL,
        MissionStatus.COMPLETED,
        MissionStatus.BLOCKED,
        MissionStatus.FAILED,
        MissionStatus.CANCELLED,
    },
    MissionStatus.NEEDS_REVISION: {
        MissionStatus.ASSESSING,
        MissionStatus.SAFETY_REVIEW,
        MissionStatus.BLOCKED,
        MissionStatus.FAILED,
        MissionStatus.CANCELLED,
    },
    MissionStatus.AWAITING_APPROVAL: {
        MissionStatus.EXECUTING,
        MissionStatus.COMPLETED,
        MissionStatus.CANCELLED,
        MissionStatus.BLOCKED,
    },
    MissionStatus.EXECUTING: {
        MissionStatus.COMPLETED,
        MissionStatus.PARTIAL,
        MissionStatus.FAILED,
    },
    MissionStatus.COMPLETED: set(),
    MissionStatus.FAILED: set(),
    MissionStatus.BLOCKED: set(),
    MissionStatus.CANCELLED: set(),
    MissionStatus.PARTIAL: {MissionStatus.AWAITING_APPROVAL, MissionStatus.CANCELLED},
}


def can_transition(current: MissionStatus, target: MissionStatus) -> bool:
    """Return True if transitioning from current to target state is permitted."""
    return target in VALID_MISSION_TRANSITIONS.get(current, set())


class DataSourceType(str, Enum):
    """Distinguishes live observations from cached, simulated, or fallback values."""

    LIVE = "LIVE"
    CACHED = "CACHED"
    SIMULATED = "SIMULATED"
    FALLBACK = "FALLBACK"
    UNKNOWN = "UNKNOWN"


class SafetyVerdict(str, Enum):
    """Independent verdict returned by the Safety & Compliance agent."""

    PASS = "PASS"
    NEEDS_REVISION = "NEEDS_REVISION"
    BLOCKED = "BLOCKED"


class AgentStatus(str, Enum):
    """Internal agent execution states mapped to plain-language UI labels."""

    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    TOOL_RUNNING = "TOOL_RUNNING"
    WAITING_FOR_AGENT = "WAITING_FOR_AGENT"
    NEEDS_INPUT = "NEEDS_INPUT"
    DONE = "DONE"
    NEEDS_REVISION = "NEEDS_REVISION"
    BLOCKED = "BLOCKED"
    FAILED = "FAILED"


AGENT_STATUS_LABELS: dict[AgentStatus, str] = {
    AgentStatus.QUEUED: "Waiting to start",
    AgentStatus.RUNNING: "Working",
    AgentStatus.TOOL_RUNNING: "Checking data",
    AgentStatus.WAITING_FOR_AGENT: "Waiting for another specialist",
    AgentStatus.NEEDS_INPUT: "Needs your input",
    AgentStatus.DONE: "Assessment complete",
    AgentStatus.NEEDS_REVISION: "Revising recommendation",
    AgentStatus.BLOCKED: "Blocked for safety / permission",
    AgentStatus.FAILED: "Could not complete",
}


class ApprovalStatus(str, Enum):
    """Distinguishes proposed, approved, rejected, and executed write actions."""

    PROPOSED = "PROPOSED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXECUTED = "EXECUTED"
    FAILED = "FAILED"


class AgentTask(BaseModel):
    """Tracked execution unit for a single specialist agent within a mission."""

    task_id: str
    mission_id: str
    agent_name: str
    status: AgentStatus = AgentStatus.QUEUED
    input_ref: str = ""
    output_ref: str = ""
    started_at: str = Field(default_factory=utc_now_iso)
    completed_at: str | None = None
    error: str | None = None


class AgentFinding(BaseModel):
    """Structured output contract required from every specialist agent."""

    mission_id: str
    task_id: str
    agent_run_id: str
    agent_name: str
    role: str
    status: AgentStatus = AgentStatus.DONE
    summary: str
    structured_data: dict[str, Any] = Field(default_factory=dict)
    evidence_refs: list[str] = Field(default_factory=list)
    citations: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    tools_used: list[str] = Field(default_factory=list)
    recommended_next_action: str = ""
    source_type: DataSourceType = DataSourceType.LIVE
    llm_provider: str = "offline"
    llm_model: str = "polaris-rule-synth-v1"
    tokens: int = 0
    used_fallback: bool = False
    duration_ms: float = 0.0
    timestamp: str = Field(default_factory=utc_now_iso)


class AgentHandoff(BaseModel):
    """Typed cross-agent handoff or challenge message."""

    handoff_id: str
    mission_id: str
    task_id: str
    sender: str
    recipient: str
    message_type: str  # HANDOFF | CHALLENGE | REVISION_REQUEST | STATUS
    summary: str
    payload: dict[str, Any] = Field(default_factory=dict)
    timestamp: str = Field(default_factory=utc_now_iso)


class ToolExecution(BaseModel):
    """Recorded execution trace of a single tool invocation."""

    tool_call_id: str
    mission_id: str
    agent_name: str
    tool_name: str
    input_summary: str
    result_summary: str
    status: str = "ok"
    started_at: str = Field(default_factory=utc_now_iso)
    duration_ms: float = 0.0
    source: DataSourceType = DataSourceType.LIVE


def compute_payload_hash(payload: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 hash of an approval's action payload."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ApprovalRecord(BaseModel):
    """Human approval record tied to an exact immutable action payload."""

    approval_id: str
    mission_id: str
    action_type: str  # STOCK_TRANSFER | EMERGENCY_DISPATCH
    action_payload: dict[str, Any]
    payload_hash: str = ""
    impact_summary: str
    required_permission: str
    requested_by: str
    approved_by: str | None = None
    reason: str | None = None
    status: ApprovalStatus = ApprovalStatus.PROPOSED
    result: dict[str, Any] | None = None
    timestamp: str = Field(default_factory=utc_now_iso)


class MissionEvent(BaseModel):
    """Persisted mission timeline event for live streaming and reconnect replay."""

    event_id: str
    mission_id: str
    event_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    timestamp: str = Field(default_factory=utc_now_iso)


class AuditEvent(BaseModel):
    """Security and operational audit record."""

    event_id: str | int | None = None
    actor: str
    role: str
    action: str
    target: str
    outcome: str
    correlation_id: str | None = None
    details: str = ""
    timestamp: str = Field(default_factory=utc_now_iso)


class Mission(BaseModel):
    """Top-level persistent mission record."""

    mission_id: str
    objective: str
    origin_station: str
    destination_station: str
    status: MissionStatus = MissionStatus.DRAFT
    priority: str = "ROUTINE"  # ROUTINE | URGENT | EMERGENCY
    required_sku: str | None = None
    required_qty: int = 0
    execute_transfer: bool = False
    is_emergency: bool = False
    incident_type: str = "LOGISTICS_RESUPPLY"
    vehicle_mode: str | None = None
    dry_run: bool = False
    revision_count: int = 0
    created_by: str
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)


class MissionReport(BaseModel):
    """Human-readable and machine-readable final mission report."""

    mission_id: str
    status: MissionStatus
    objective: str
    origin_station: str
    destination_station: str
    executive_summary: str
    safety_verdict: SafetyVerdict
    safety_reasons: list[str] = Field(default_factory=list)
    route: dict[str, Any] = Field(default_factory=dict)
    weather: dict[str, Any] = Field(default_factory=dict)
    inventory: dict[str, Any] = Field(default_factory=dict)
    emergency: dict[str, Any] = Field(default_factory=dict)
    approvals: list[ApprovalRecord] = Field(default_factory=list)
    findings: list[AgentFinding] = Field(default_factory=list)
    tool_executions: list[ToolExecution] = Field(default_factory=list)
    citations: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    generated_at: str = Field(default_factory=utc_now_iso)
