"""FastAPI REST and WebSocket endpoints for POLARIS."""

from __future__ import annotations

import asyncio
import html
import json as _json
import re
import secrets
import string
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect, status
from fastapi.responses import HTMLResponse, PlainTextResponse

from app.agents.llm_client import llm_client
from app.agents.orchestrator import broadcaster, orchestrator
from app.api.schemas import (
    ApprovalDecisionRequest,
    CreateUserRequest,
    FleetStatusRequest,
    GenerateUserRequest,
    IncidentCreateRequest,
    IncidentStatusRequest,
    LoginRequest,
    LoginResponse,
    MissionRequest,
    PersonnelAssignRequest,
    SimulateTransferRequest,
    TransferRequest,
)
from app.config import settings
from app.core.security import (
    ROLE_PERMISSIONS,
    AuthenticatedUser,
    Permission,
    Role,
    authenticate_user,
    create_access_token,
    get_current_user,
    hash_password,
    require_permissions,
    verify_access_token,
)
from app.core.telemetry import telemetry
from app.db.state_store import state_store
from app.rag.retriever import rag_retriever
from app.tools.emergency_tools import triage_and_log_emergency
from app.tools.inventory_tools import execute_stock_transfer, forecast_inventory_shortages
from app.tools.mapping_api import POLAR_CORRIDORS, VEHICLE_PROFILES, fetch_polar_weather, fetch_space_weather, get_forecast

router = APIRouter()


def _has_broad_mission_access(user: AuthenticatedUser) -> bool:
    return user.role in (Role.ADMIN, Role.COMMANDER, Role.AUDITOR) or user.has_permission(Permission.AUDIT_READ)


def _can_access_mission(user: AuthenticatedUser, mission: dict[str, Any]) -> bool:
    return _has_broad_mission_access(user) or mission.get("created_by") == user.username


@router.get("/api/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "POLARIS",
        "demo_mode": bool(settings.demo_mode and settings.polaris_env != "production"),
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


@router.get("/api/weather/all")
async def get_all_station_weather() -> dict[str, Any]:
    """Fetch current polar weather concurrently for all stations (live or fallback)."""
    stations = state_store.get_stations()
    results = await asyncio.gather(
        *(fetch_polar_weather(s["id"]) for s in stations),
        return_exceptions=True,
    )
    weather_map: dict[str, Any] = {}
    for stn, res in zip(stations, results):
        if isinstance(res, dict):
            weather_map[stn["id"]] = res
    return {"weather": weather_map}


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


@router.post("/api/auth/demo-login", response_model=LoginResponse)
async def demo_login(payload: dict[str, Any] | None = None) -> LoginResponse:
    if not settings.demo_mode or settings.polaris_env == "production":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Demo login is disabled when DEMO_MODE is off or in production.",
        )
    from app.core.security import DEMO_USERS
    uname = str((payload or {}).get("username") or "commander").strip().lower()
    record = DEMO_USERS.get(uname)
    if not record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown demo role.")
    role = Role(record["role"])
    token = create_access_token(uname, record["name"], role)
    state_store.append_audit(uname, role.value, "DEMO_LOGIN_SUCCESS", "auth", "SUCCESS", "Demo token issued")
    perms = sorted(p.value for p in ROLE_PERMISSIONS.get(role, set()))
    return LoginResponse(
        access_token=token,
        username=uname,
        full_name=record["name"],
        role=role.value,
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
        "fleet": state_store.get_fleet(),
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
            vehicle_mode=payload.vehicle_mode,
            dry_run=payload.dry_run,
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
    if not payload.mission_id or not payload.approval_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Direct inventory transfer is disabled; route transfers through a mission approval record (mission_id + approval_id).",
        )
    try:
        return await orchestrator.approve_mission_action(payload.mission_id, payload.approval_id, user)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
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
    snap = telemetry.snapshot()
    verdicts = {"PASS": 0, "NEEDS_REVISION": 0, "BLOCKED": 0}
    for m in state_store.list_missions(limit=100):
        rep = m.get("report") or {}
        v = rep.get("safety_verdict")
        if v in verdicts:
            verdicts[v] += 1
        elif m.get("status") == "BLOCKED":
            verdicts["BLOCKED"] += 1
    snap["safety_verdicts"] = verdicts
    return snap


@router.post("/api/demo/reset")
async def reset_demo_endpoint(
    user: AuthenticatedUser = Depends(require_permissions(Permission.INVENTORY_WRITE)),
) -> dict[str, Any]:
    state_store.reset_demo_state(actor=user.username)
    return {"status": "ok", "message": "Demo supplies and alerts reset to initial state."}


@router.get("/api/admin/users")
async def admin_list_users(
    user: AuthenticatedUser = Depends(require_permissions(Permission.USER_ADMIN)),
) -> dict[str, Any]:
    return {"users": state_store.list_users()}


@router.post("/api/admin/users")
async def admin_create_user(
    payload: CreateUserRequest,
    user: AuthenticatedUser = Depends(require_permissions(Permission.USER_ADMIN)),
) -> dict[str, Any]:
    try:
        target_role = Role(payload.role.strip().lower())
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid role '{payload.role}'. Choose from: {[r.value for r in Role]}",
        ) from exc

    full_name = (payload.full_name or f"Polar {target_role.value.replace('_', ' ').title()}").strip()
    try:
        created = state_store.create_user(
            username=payload.username,
            full_name=full_name,
            role=target_role.value,
            password_hash=hash_password(payload.password),
            created_by=user.username,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    state_store.append_audit(
        user.username,
        user.role.value,
        "USER_CREATED_MANUAL",
        created["username"],
        "SUCCESS",
        f"Created {target_role.value} account",
    )
    return {**created, "password": payload.password}


@router.post("/api/admin/users/generate")
async def admin_generate_user(
    payload: GenerateUserRequest,
    user: AuthenticatedUser = Depends(require_permissions(Permission.USER_ADMIN)),
) -> dict[str, Any]:
    try:
        target_role = Role(payload.role.strip().lower())
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid role '{payload.role}'. Choose from: {[r.value for r in Role]}",
        ) from exc

    role_prefix = target_role.value.split("_")[0][:4]
    fallback_slug = f"{role_prefix}-{secrets.token_hex(2)}"
    fallback_name = payload.full_name or f"Polar {target_role.value.replace('_', ' ').title()}"
    fallback_json = _json.dumps({"username": fallback_slug, "full_name": fallback_name})

    llm_res = await llm_client.complete(
        system_prompt=(
            "Generate a unique Antarctic operator callsign username (lowercase letters/digits/hyphens only, 5-14 chars) "
            "and a realistic operator name. Reply strictly as JSON: {\"username\": \"...\", \"full_name\": \"...\"}."
        ),
        user_prompt=f"Role: {target_role.value}. Seed: {secrets.token_hex(3)}.",
        fallback_summary=fallback_json,
        temperature=0.8,
        max_tokens=80,
    )

    parsed: dict[str, Any] = {}
    try:
        m = re.search(r"\{.*\}", llm_res.content, re.S)
        if m:
            parsed = _json.loads(m.group(0))
    except Exception:
        parsed = {}

    raw_uname = str(parsed.get("username") or fallback_slug).lower()
    clean_uname = re.sub(r"[^a-z0-9-]", "", raw_uname)[:14].strip("-") or fallback_slug
    username = f"{clean_uname}-{secrets.token_hex(2)}"
    full_name = (payload.full_name or str(parsed.get("full_name") or fallback_name)).strip()[:80]

    alphabet = string.ascii_letters + string.digits + "!@#$%"
    password = "".join(secrets.choice(alphabet) for _ in range(14))

    created = state_store.create_user(
        username=username,
        full_name=full_name,
        role=target_role.value,
        password_hash=hash_password(password),
        created_by=user.username,
    )
    state_store.append_audit(
        user.username,
        user.role.value,
        "USER_GENERATED_AI",
        username,
        "SUCCESS",
        f"Created {target_role.value} account via {llm_res.provider}",
    )
    return {
        **created,
        "password": password,
        "generated_by": llm_res.provider,
        "model": llm_res.model,
    }


@router.delete("/api/admin/users/{username}")
async def admin_delete_user(
    username: str,
    user: AuthenticatedUser = Depends(require_permissions(Permission.USER_ADMIN)),
) -> dict[str, Any]:
    if username.strip().lower() == user.username:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot delete your own active session.")
    try:
        deleted = state_store.delete_user(username)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"User '{username}' not found.")
    state_store.append_audit(user.username, user.role.value, "USER_DELETED", username, "SUCCESS", "Deleted by admin")
    return {"status": "deleted", "username": username}


@router.get("/api/audit")
async def get_audit(
    limit: int = 50,
    user: AuthenticatedUser = Depends(require_permissions(Permission.AUDIT_READ)),
) -> dict[str, Any]:
    return {"logs": state_store.get_audit_logs(limit=limit)}


# ── Phase 5: Mission Lifecycle, Approvals, Resources & Replay ─────────────────


@router.post("/api/missions")
async def create_mission_endpoint(
    payload: MissionRequest,
    user: AuthenticatedUser = Depends(require_permissions(Permission.MISSION_PLAN)),
) -> dict[str, Any]:
    try:
        mission = await orchestrator.create_mission(
            user=user,
            objective=payload.objective,
            origin_station=payload.origin_station,
            destination_station=payload.destination_station,
            required_sku=payload.required_sku,
            required_qty=payload.required_qty,
            execute_transfer=payload.execute_transfer,
            is_emergency=payload.is_emergency,
            incident_type=payload.incident_type,
            vehicle_mode=payload.vehicle_mode,
            dry_run=payload.dry_run,
        )
        return mission.model_dump()
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/api/missions/{mission_id}/run")
async def run_mission_endpoint(
    mission_id: str,
    user: AuthenticatedUser = Depends(require_permissions(Permission.MISSION_PLAN)),
) -> dict[str, Any]:
    try:
        return await orchestrator.run_mission_workflow(mission_id=mission_id, user=user)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/api/missions")
async def list_missions_endpoint(
    limit: int = 30,
    status_filter: str | None = None,
    station: str | None = None,
    safety_verdict: str | None = None,
    q: str | None = None,
    user: AuthenticatedUser = Depends(require_permissions(Permission.INVENTORY_READ)),
) -> dict[str, Any]:
    missions = state_store.list_missions(
        limit=min(100, limit),
        status_filter=status_filter,
        station=station,
        safety_verdict=safety_verdict,
        q=q,
    )
    if not _has_broad_mission_access(user):
        missions = [m for m in missions if _can_access_mission(user, m)]
    return {"missions": missions}


@router.get("/api/missions/{mission_id}/report.html", response_class=HTMLResponse)
async def mission_report_html(
    mission_id: str,
    user: AuthenticatedUser = Depends(require_permissions(Permission.INVENTORY_READ)),
) -> HTMLResponse:
    mission = state_store.get_mission(mission_id)
    if not mission:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Mission {mission_id} not found")
    if not _can_access_mission(user, mission):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized to access this mission report.")
    rep = mission.get("report") or {}
    findings = state_store.get_mission_findings(mission_id)
    approvals = state_store.get_mission_approvals(mission_id)
    route = rep.get("route") or {}
    wx = rep.get("weather") or {}

    findings_rows = "".join(
        f"<tr><td><strong>{html.escape(f.get('agent_name',''))}</strong></td>"
        f"<td>{html.escape(f.get('status',''))}</td>"
        f"<td>{html.escape(f.get('source_type',''))}</td>"
        f"<td>{html.escape(f.get('summary',''))}</td></tr>"
        for f in findings
    )
    approval_rows = "".join(
        f"<tr><td>{html.escape(a.get('approval_id',''))}</td>"
        f"<td>{html.escape(a.get('action_type',''))}</td>"
        f"<td>{html.escape(a.get('status',''))}</td>"
        f"<td>{html.escape(a.get('impact_summary',''))}</td></tr>"
        for a in approvals
    ) or "<tr><td colspan='4'>No write actions proposed.</td></tr>"

    body = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>POLARIS Report — {html.escape(mission_id)}</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; color: #0e1c2f; max-width: 900px; margin: 32px auto; padding: 0 20px; line-height: 1.5; }}
  h1, h2 {{ margin-bottom: 6px; }} .meta {{ color: #475569; font-size: 13px; margin-bottom: 18px; }}
  .grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin: 16px 0; }}
  .card {{ background: #f1f5f9; padding: 10px 12px; border-radius: 8px; }}
  .lbl {{ font-size: 11px; text-transform: uppercase; color: #64748b; }}
  table {{ width: 100%; border-collapse: collapse; margin: 12px 0 22px; font-size: 13px; }}
  th, td {{ border: 1px solid #cbd5e1; padding: 8px; text-align: left; vertical-align: top; }}
  th {{ background: #e2e8f0; }}
  .badge {{ display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 700; background: #dcfce7; color: #166534; }}
  @media print {{ .no-print {{ display: none; }} }}
</style></head><body>
  <button class="no-print" onclick="window.print()" style="float:right;padding:8px 14px;cursor:pointer">Print / Save PDF</button>
  <h1>POLARIS Mission Report — {html.escape(mission_id)}</h1>
  <div class="meta">Status: <span class="badge">{html.escape(mission.get('status',''))}</span> · Created by {html.escape(mission.get('created_by',''))} · {html.escape(mission.get('created_at',''))}</div>
  <p><strong>Objective:</strong> {html.escape(mission.get('objective',''))}</p>
  <p><strong>Executive Summary:</strong> {html.escape(rep.get('executive_summary',''))}</p>
  <div class="grid">
    <div class="card"><div class="lbl">Route (Curated)</div><strong>{html.escape(' -> '.join(route.get('waypoints', [])))}</strong></div>
    <div class="card"><div class="lbl">Distance (Est.)</div><strong>{html.escape(str(route.get('total_distance_km','—')))} km</strong></div>
    <div class="card"><div class="lbl">Fuel (Est.)</div><strong>{html.escape(str(route.get('estimated_fuel_liters','—')))} L</strong></div>
    <div class="card"><div class="lbl">Weather ({html.escape(str(wx.get('source_type','UNKNOWN')))})</div><strong>{html.escape(str(wx.get('flight_condition','—')))} ({html.escape(str(wx.get('temperature_c','—')))}°C)</strong></div>
  </div>
  <h2>Specialist Findings &amp; Provenance</h2>
  <table><thead><tr><th>Specialist</th><th>Status</th><th>Data Source</th><th>Summary</th></tr></thead><tbody>{findings_rows}</tbody></table>
  <h2>Approvals &amp; Execution Trail</h2>
  <table><thead><tr><th>Approval ID</th><th>Action</th><th>Status</th><th>Impact</th></tr></thead><tbody>{approval_rows}</tbody></table>
  <p class="meta">Safety Verdict: <strong>{html.escape(str(rep.get('safety_verdict','—')))}</strong> · Citations: {html.escape(', '.join(rep.get('citations', [])))}</p>
</body></html>"""
    return HTMLResponse(content=body)


@router.get("/api/missions/{mission_id}")
async def get_mission_endpoint(
    mission_id: str,
    user: AuthenticatedUser = Depends(require_permissions(Permission.INVENTORY_READ)),
) -> dict[str, Any]:
    mission = state_store.get_mission(mission_id)
    if not mission:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Mission {mission_id} not found")
    if not _can_access_mission(user, mission):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized to access this mission.")
    return {
        "mission": mission,
        "findings": state_store.get_mission_findings(mission_id),
        "tool_executions": state_store.get_mission_tool_executions(mission_id),
        "approvals": state_store.get_mission_approvals(mission_id),
        "events": state_store.get_mission_events(mission_id),
    }


@router.get("/api/missions/{mission_id}/events")
async def get_mission_events_endpoint(
    mission_id: str,
    since_event_id: str | None = None,
    user: AuthenticatedUser = Depends(require_permissions(Permission.INVENTORY_READ)),
) -> dict[str, Any]:
    mission = state_store.get_mission(mission_id)
    if not mission:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Mission {mission_id} not found")
    if not _can_access_mission(user, mission):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized to access mission events.")
    return {"mission_id": mission_id, "events": state_store.get_mission_events(mission_id, since_event_id=since_event_id)}


@router.post("/api/missions/{mission_id}/approve")
async def approve_mission_endpoint(
    mission_id: str,
    payload: ApprovalDecisionRequest,
    user: AuthenticatedUser = Depends(require_permissions(Permission.MISSION_PLAN)),
) -> dict[str, Any]:
    try:
        return await orchestrator.approve_mission_action(mission_id, payload.approval_id, user)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/api/missions/{mission_id}/reject")
async def reject_mission_endpoint(
    mission_id: str,
    payload: ApprovalDecisionRequest,
    user: AuthenticatedUser = Depends(require_permissions(Permission.MISSION_PLAN)),
) -> dict[str, Any]:
    try:
        return await orchestrator.reject_mission_action(mission_id, payload.approval_id, user, payload.reason)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/api/missions/{mission_id}/cancel")
async def cancel_mission_endpoint(
    mission_id: str,
    payload: ApprovalDecisionRequest,
    user: AuthenticatedUser = Depends(require_permissions(Permission.MISSION_PLAN)),
) -> dict[str, Any]:
    try:
        return await orchestrator.cancel_mission(mission_id, user, payload.reason)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/api/stations")
async def list_stations_endpoint(q: str | None = None) -> dict[str, Any]:
    stations = state_store.get_stations()
    if q:
        ql = q.lower()
        stations = [s for s in stations if ql in s["id"].lower() or ql in s["name"].lower() or ql in s["region"].lower()]
    return {"stations": stations}


@router.get("/api/inventory")
async def list_inventory_endpoint(
    station_id: str | None = None,
    low_stock_only: bool = False,
    user: AuthenticatedUser = Depends(require_permissions(Permission.INVENTORY_READ)),
) -> dict[str, Any]:
    return {
        "inventory": state_store.get_inventory(station_id=station_id, low_stock_only=low_stock_only),
        "shortage_forecast": forecast_inventory_shortages(station_id=station_id, horizon_days=14),
    }


@router.get("/api/space-weather")
async def get_space_weather_endpoint() -> dict[str, Any]:
    """Fetch live NOAA SWPC Kp-index & HF/satellite communications advisory."""
    return await fetch_space_weather()


@router.get("/api/fleet")
async def list_fleet_endpoint(
    station_id: str | None = None,
    user: AuthenticatedUser = Depends(require_permissions(Permission.INVENTORY_READ)),
) -> dict[str, Any]:
    return {"fleet": state_store.get_fleet(station_id=station_id)}


@router.patch("/api/fleet/{unit_id}/status")
async def update_fleet_status_endpoint(
    unit_id: str,
    payload: FleetStatusRequest,
    user: AuthenticatedUser = Depends(require_permissions(Permission.INVENTORY_WRITE)),
) -> dict[str, Any]:
    try:
        updated = state_store.update_fleet_status(
            unit_id=unit_id,
            status=payload.status,
            station_id=payload.station_id,
            fuel_pct=payload.fuel_pct,
        )
        state_store.append_audit(
            user.username, user.role.value, "FLEET_UPDATED", unit_id, updated["status"], f"station={updated['station_id']}"
        )
        return {"unit": updated}
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/api/personnel")
async def list_personnel_endpoint(
    user: AuthenticatedUser = Depends(require_permissions(Permission.INVENTORY_READ)),
) -> dict[str, Any]:
    return {"personnel": state_store.get_personnel()}


@router.patch("/api/personnel/{person_id}/assign")
async def assign_personnel_endpoint(
    person_id: str,
    payload: PersonnelAssignRequest,
    user: AuthenticatedUser = Depends(require_permissions(Permission.MISSION_PLAN)),
) -> dict[str, Any]:
    try:
        updated = state_store.assign_personnel(person_id, payload.station_id, payload.status)
        state_store.append_audit(
            user.username, user.role.value, "CREW_ASSIGNED", person_id, updated["station_id"], updated["status"]
        )
        return {"person": updated}
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/api/audit/export.csv")
async def export_audit_csv(
    user: AuthenticatedUser = Depends(require_permissions(Permission.AUDIT_READ)),
) -> PlainTextResponse:
    import csv
    import io

    rows = state_store.get_audit_logs(limit=250)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["id", "timestamp", "actor", "role", "action", "target", "outcome", "details"])
    for r in rows:
        writer.writerow([r.get("id"), r.get("timestamp"), r.get("actor"), r.get("role"), r.get("action"), r.get("target"), r.get("outcome"), r.get("details")])
    return PlainTextResponse(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="polaris-audit-log.csv"'},
    )


@router.get("/api/weather/{station_id}")
async def get_station_weather_forecast(
    station_id: str,
    hours: int = 24,
) -> dict[str, Any]:
    try:
        return await get_forecast(station_id, hours=72 if hours >= 72 else 24)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/api/stations/{station_id}/twin")
async def get_station_digital_twin(
    station_id: str,
    user: AuthenticatedUser = Depends(require_permissions(Permission.INVENTORY_READ)),
) -> dict[str, Any]:
    stations = state_store.get_stations()
    station = next((s for s in stations if s["id"] == station_id), None)
    if not station:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Station {station_id} not found")
    inv = state_store.get_inventory(station_id=station_id)
    shortages = forecast_inventory_shortages(station_id=station_id, horizon_days=14)
    incidents = [i for i in state_store.get_incidents() if i["station_id"] == station_id and i["status"] != "RESOLVED"]
    corridors = [
        {"from": a, "to": b, "mode": mode, "risk": risk}
        for a, b, mode, risk in POLAR_CORRIDORS
        if a == station_id or b == station_id
    ]
    forecast = await get_forecast(station_id, hours=72)
    return {
        "station": station,
        "inventory": inv,
        "low_stock_count": sum(1 for i in inv if int(i["quantity"]) < int(i["min_threshold"])),
        "shortage_forecast": shortages,
        "active_incidents": incidents,
        "connected_corridors": corridors,
        "weather_forecast_72h": forecast,
        "vehicle_profiles": VEHICLE_PROFILES,
    }


@router.post("/api/simulate/transfer")
async def simulate_transfer_endpoint(
    payload: SimulateTransferRequest,
    user: AuthenticatedUser = Depends(require_permissions(Permission.INVENTORY_READ)),
) -> dict[str, Any]:
    """Non-persistent resource allocation simulator — previews stock & reserve impact without DB writes."""
    if payload.from_station == payload.to_station:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Origin and destination stations must differ.")
    inv = state_store.get_inventory()
    src = next((i for i in inv if i["station_id"] == payload.from_station and i["sku"] == payload.sku), None)
    dst = next((i for i in inv if i["station_id"] == payload.to_station and i["sku"] == payload.sku), None)
    src_qty = int(src["quantity"]) if src else 0
    src_min = int(src["min_threshold"]) if src else 0
    dst_qty = int(dst["quantity"]) if dst else 0
    dst_min = int(dst["min_threshold"]) if dst else 0
    feasible = src is not None and src_qty >= payload.quantity
    src_after = src_qty - payload.quantity
    dst_after = dst_qty + payload.quantity
    breaches_reserve = src_after < src_min
    return {
        "simulated": True,
        "feasible": feasible,
        "breaches_source_reserve": breaches_reserve,
        "from_station": payload.from_station,
        "to_station": payload.to_station,
        "sku": payload.sku,
        "quantity": payload.quantity,
        "source_before": src_qty,
        "source_after": src_after,
        "source_min_threshold": src_min,
        "dest_before": dst_qty,
        "dest_after": dst_after,
        "dest_min_threshold": dst_min,
        "warning": (
            "Insufficient source stock."
            if not feasible
            else (f"Warning: {payload.from_station} drops below reserve ({src_after} < {src_min})." if breaches_reserve else "")
        ),
    }


@router.get("/api/incidents")
async def list_incidents_endpoint(
    station_id: str | None = None,
    user: AuthenticatedUser = Depends(require_permissions(Permission.INVENTORY_READ)),
) -> dict[str, Any]:
    incidents = state_store.get_incidents()
    if station_id:
        incidents = [i for i in incidents if i["station_id"] == station_id]
    return {"incidents": incidents}


@router.post("/api/incidents")
async def create_incident_endpoint(
    payload: IncidentCreateRequest,
    user: AuthenticatedUser = Depends(require_permissions(Permission.EMERGENCY_DISPATCH)),
) -> dict[str, Any]:
    try:
        res = triage_and_log_emergency(
            station_id=payload.station_id,
            incident_type=payload.incident_type,
            severity=payload.severity,
            description=payload.description,
            simulated=True,
        )
        state_store.append_audit(
            user.username, user.role.value, "INCIDENT_CREATED", payload.station_id, "SUCCESS", payload.description[:120]
        )
        return res
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.websocket("/ws/missions/{mission_id}")
async def websocket_mission_events(websocket: WebSocket, mission_id: str, since_event_id: str | None = None) -> None:
    user = await _authenticate_websocket(websocket)
    if not user:
        await websocket.close(code=1008, reason="Authentication required")
        return
    mission = state_store.get_mission(mission_id)
    if not mission:
        await websocket.close(code=1008, reason="Mission not found")
        return
    if user.role not in (Role.ADMIN, Role.COMMANDER) and mission.get("created_by") != user.username and not user.has_permission(Permission.AUDIT_READ):
        await websocket.close(code=1008, reason="Forbidden")
        return
    await websocket.accept()
    queue = broadcaster.subscribe()
    try:
        for past in state_store.get_mission_events(mission_id, since_event_id=since_event_id):
            await websocket.send_json({"event": past["event_type"], **past})
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=25.0)
                if event.get("mission_id") == mission_id:
                    await websocket.send_json(event)
            except asyncio.TimeoutError:
                await websocket.send_json({"event": "heartbeat", "mission_id": mission_id, "payload": {}})
    except WebSocketDisconnect:
        pass
    finally:
        broadcaster.unsubscribe(queue)


@router.patch("/api/incidents/{incident_id}/status")
async def update_incident_status_endpoint(
    incident_id: str,
    payload: IncidentStatusRequest,
    user: AuthenticatedUser = Depends(require_permissions(Permission.EMERGENCY_DISPATCH)),
) -> dict[str, Any]:
    try:
        updated = state_store.update_incident_status(incident_id, payload.status, payload.notes)
        state_store.append_audit(
            user.username, user.role.value, "INCIDENT_STATUS", incident_id, updated["status"], payload.notes[:120]
        )
        return {"incident": updated}
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


async def _authenticate_websocket(websocket: WebSocket) -> AuthenticatedUser | None:
    """Validate bearer token from query param or Authorization header for WebSocket clients."""
    token = websocket.query_params.get("token")
    if not token:
        auth_hdr = websocket.headers.get("authorization", "")
        if auth_hdr.lower().startswith("bearer "):
            token = auth_hdr[7:].strip()
    if not token:
        return None
    try:
        user = verify_access_token(token)
        if not user.has_permission(Permission.INVENTORY_READ):
            return None
        return user
    except Exception:
        return None


@router.websocket("/ws/events")
async def websocket_events(websocket: WebSocket) -> None:
    user = await _authenticate_websocket(websocket)
    if not user:
        await websocket.close(code=1008, reason="Authentication required")
        return
    await websocket.accept()
    queue = broadcaster.subscribe()
    try:
        await websocket.send_json({"event": "connected", "payload": {"message": f"POLARIS live stream active ({user.username})"}})
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=25.0)
                mid = event.get("mission_id") or (event.get("payload") or {}).get("mission_id")
                if mid and not _has_broad_mission_access(user):
                    m = state_store.get_mission(str(mid))
                    if not m or not _can_access_mission(user, m):
                        continue
                await websocket.send_json(event)
            except asyncio.TimeoutError:
                await websocket.send_json({"event": "heartbeat", "payload": {}})
    except WebSocketDisconnect:
        pass
    finally:
        broadcaster.unsubscribe(queue)
