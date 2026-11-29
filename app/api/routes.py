"""FastAPI REST and WebSocket endpoints for POLARIS."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect, status

from app.agents.orchestrator import broadcaster, orchestrator
from app.api.schemas import LoginRequest, LoginResponse, MissionRequest, TransferRequest
from app.config import settings
from app.core.security import (
    ROLE_PERMISSIONS,
    AuthenticatedUser,
    Permission,
    authenticate_user,
    create_access_token,
    get_current_user,
    require_permissions,
)
from app.core.telemetry import telemetry
from app.db.state_store import state_store
from app.rag.retriever import rag_retriever
from app.tools.inventory_tools import execute_stock_transfer
from app.tools.mapping_api import POLAR_CORRIDORS

router = APIRouter()


@router.get("/api/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "POLARIS",
        "tools_registered": len(orchestrator.kernel.list_tools()),
        "llm_provider": settings.llm_provider if settings.is_live_llm_enabled else "offline",
        "llm_model": settings.llm_model if settings.is_live_llm_enabled else "polaris-rule-synth-v1",
        "live_llm_enabled": settings.is_live_llm_enabled,
    }


@router.get("/api/network")
async def get_network_topology() -> dict[str, Any]:
    """Public polar station coordinates and corridor topology for map visualization."""
    corridors = [
        {"from": a, "to": b, "mode": mode, "risk": risk} for a, b, mode, risk in POLAR_CORRIDORS
    ]
    stations = [
        {
            "id": s["id"],
            "name": s["name"],
            "region": s["region"],
            "lat": s["lat"],
            "lon": s["lon"],
            "status": s["status"],
            "helipad": s["helipad"],
        }
        for s in state_store.get_stations()
    ]
    return {"stations": stations, "corridors": corridors}


@router.post("/api/auth/login", response_model=LoginResponse)
async def login(payload: LoginRequest) -> LoginResponse:
    user = authenticate_user(payload.username, payload.password)
    if not user:
        state_store.append_audit(
            payload.username, "unknown", "LOGIN_FAILED", "auth", "DENIED", "Invalid credentials"
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid username or password")

    token = create_access_token(user.username, user.full_name, user.role)
    state_store.append_audit(user.username, user.role.value, "LOGIN_SUCCESS", "auth", "SUCCESS", "Token issued")
    perms = sorted(p.value for p in ROLE_PERMISSIONS.get(user.role, set()))
    return LoginResponse(
        access_token=token,
        username=user.username,
        full_name=user.full_name,
        role=user.role.value,
        permissions=perms,
    )


@router.get("/api/auth/me")
async def me(user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, Any]:
    perms = sorted(p.value for p in ROLE_PERMISSIONS.get(user.role, set()))
    return {"username": user.username, "full_name": user.full_name, "role": user.role.value, "permissions": perms}


@router.get("/api/state")
async def get_shared_state(
    user: AuthenticatedUser = Depends(require_permissions(Permission.INVENTORY_READ)),
) -> dict[str, Any]:
    corridors = [
        {"from": a, "to": b, "mode": mode, "risk": risk} for a, b, mode, risk in POLAR_CORRIDORS
    ]
    return {
        "stations": state_store.get_stations(),
        "corridors": corridors,
        "inventory": state_store.get_inventory(),
        "low_stock": state_store.get_inventory(low_stock_only=True),
        "personnel": state_store.get_personnel(),
        "expeditions": state_store.get_expeditions(),
        "incidents": state_store.get_incidents(),
        "registered_tools": orchestrator.kernel.list_tools(),
    }


@router.post("/api/mission")
async def run_mission(
    payload: MissionRequest,
    user: AuthenticatedUser = Depends(require_permissions(Permission.MISSION_PLAN)),
) -> dict[str, Any]:
    try:
        return await orchestrator.run_mission(
            user=user,
            objective=payload.objective,
            origin_station=payload.origin_station,
            destination_station=payload.destination_station,
            required_sku=payload.required_sku,
            required_qty=payload.required_qty,
            execute_transfer=payload.execute_transfer,
            is_emergency=payload.is_emergency,
            incident_type=payload.incident_type,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/api/inventory/transfer")
async def transfer_inventory(
    payload: TransferRequest,
    user: AuthenticatedUser = Depends(require_permissions(Permission.INVENTORY_WRITE)),
) -> dict[str, Any]:
    try:
        result = execute_stock_transfer(payload.from_station, payload.to_station, payload.sku, payload.quantity)
        state_store.append_audit(
            user.username,
            user.role.value,
            "INVENTORY_TRANSFER",
            f"{payload.from_station}->{payload.to_station}",
            "SUCCESS",
            f"{payload.quantity}x {payload.sku}",
        )
        return result
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/api/rag/search")
async def search_rag(
    q: str,
    user: AuthenticatedUser = Depends(require_permissions(Permission.INVENTORY_READ)),
) -> dict[str, Any]:
    hits = rag_retriever.retrieve(q, top_k=3)
    return {"query": q, "results": [h.__dict__ for h in hits]}


@router.get("/api/telemetry")
async def get_telemetry(
    user: AuthenticatedUser = Depends(require_permissions(Permission.TELEMETRY_READ)),
) -> dict[str, Any]:
    return telemetry.snapshot()


@router.get("/api/audit")
async def get_audit(
    limit: int = 50,
    user: AuthenticatedUser = Depends(require_permissions(Permission.AUDIT_READ)),
) -> dict[str, Any]:
    return {"logs": state_store.get_audit_logs(limit=limit)}


@router.websocket("/ws/events")
async def websocket_events(websocket: WebSocket) -> None:
    await websocket.accept()
    queue = broadcaster.subscribe()
    try:
        await websocket.send_json({"event": "connected", "payload": {"message": "POLARIS live telemetry stream active"}})
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=25.0)
                await websocket.send_json(event)
            except asyncio.TimeoutError:
                await websocket.send_json({"event": "heartbeat", "payload": {}})
    except WebSocketDisconnect:
        pass
    finally:
        broadcaster.unsubscribe(queue)
