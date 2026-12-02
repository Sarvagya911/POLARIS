"""Pydantic v2 API request and response schemas for POLARIS."""

from __future__ import annotations

from pydantic import BaseModel, Field


class LoginRequest(BaseModel):
    username: str = Field(..., examples=["commander"])
    password: str = Field(..., examples=["polaris-cmd-2026"])


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    username: str
    full_name: str
    role: str
    permissions: list[str] = Field(default_factory=list)


class MissionRequest(BaseModel):
    objective: str = Field(..., min_length=3, max_length=1000)
    origin_station: str = Field(default="STN-BHARATI")
    destination_station: str = Field(default="STN-DEPOT7")
    required_sku: str | None = Field(default=None)
    required_qty: int = Field(default=0, ge=0)
    execute_transfer: bool = Field(default=False)
    is_emergency: bool = Field(default=False)
    incident_type: str = Field(default="LOGISTICS_RESUPPLY")
    vehicle_mode: str | None = Field(default=None)
    dry_run: bool = Field(default=False)


class SimulateTransferRequest(BaseModel):
    from_station: str
    to_station: str
    sku: str
    quantity: int = Field(..., gt=0)


class TransferRequest(BaseModel):
    mission_id: str | None = Field(default=None)
    approval_id: str | None = Field(default=None)
    from_station: str
    to_station: str
    sku: str
    quantity: int = Field(..., gt=0)
    action_id: str | None = Field(default=None)


class ApprovalDecisionRequest(BaseModel):
    approval_id: str | None = Field(default=None)
    reason: str = Field(default="")


class IncidentCreateRequest(BaseModel):
    station_id: str
    incident_type: str = Field(default="EMERGENCY_RESCUE")
    severity: str = Field(default="HIGH")
    description: str = Field(..., min_length=3, max_length=500)


class IncidentStatusRequest(BaseModel):
    status: str
    notes: str = Field(default="", max_length=300)


class GenerateUserRequest(BaseModel):
    role: str = Field(default="logistics_officer")
    full_name: str | None = Field(default=None, max_length=80)


class CreateUserRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=32, pattern=r"^[a-zA-Z0-9_-]+$")
    password: str = Field(..., min_length=6, max_length=128)
    role: str = Field(default="logistics_officer")
    full_name: str | None = Field(default=None, max_length=80)


class FleetStatusRequest(BaseModel):
    status: str
    station_id: str | None = None
    fuel_pct: int | None = Field(default=None, ge=0, le=100)


class PersonnelAssignRequest(BaseModel):
    station_id: str
    status: str | None = None
