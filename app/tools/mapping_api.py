"""Polar mapping, geospatial routing (NetworkX), and weather/ice-risk API integration."""

from __future__ import annotations

import asyncio
import math
import os
from datetime import datetime, timezone
from typing import Any

import httpx
import networkx as nx

from app.core.telemetry import Timer, telemetry
from app.db.state_store import state_store
from app.domain.models import DataSourceType


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute great-circle distance in kilometers between two coordinates."""
    r = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return round(2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a)), 1)


# Approved polar corridor edges (station_a, station_b, mode, base_risk)
POLAR_CORRIDORS: list[tuple[str, str, str, float]] = [
    ("STN-BHARATI", "STN-DEPOT7", "overland_tracked", 0.35),
    ("STN-BHARATI", "VSL-POLARSTAR", "air_helicopter", 0.20),
    ("VSL-POLARSTAR", "STN-MAITRI", "air_helicopter", 0.25),
    ("VSL-POLARSTAR", "STN-DEPOT7", "air_helicopter", 0.28),
    ("STN-BHARATI", "STN-MAITRI", "fixed_wing", 0.30),
    ("STN-BHARATI", "STN-MCMURDO", "heavy_airlift", 0.25),
    ("STN-MCMURDO", "STN-ROTHERA", "heavy_airlift", 0.30),
    ("STN-MAITRI", "STN-ROTHERA", "fixed_wing", 0.35),
    ("VSL-POLARSTAR", "STN-MCMURDO", "icebreaker_sea", 0.22),
]


def _build_constrained_graph(
    avoid_edges: set[tuple[str, str]] | None = None,
    vehicle_mode: str | None = None,
) -> tuple[nx.Graph, list[str]]:
    stations = {s["id"]: s for s in state_store.get_stations()}
    graph = nx.Graph()
    for sid, s in stations.items():
        graph.add_node(sid, **s)
    avoid = avoid_edges or set()
    profile = VEHICLE_PROFILES.get(vehicle_mode or "", None)
    allowed_modes: set[str] | None = set(profile["allowed_corridor_modes"]) if profile else None
    excluded_reasons: list[str] = []

    for a, b, mode, risk in POLAR_CORRIDORS:
        if (a, b) in avoid or (b, a) in avoid:
            excluded_reasons.append(f"Corridor {a}<->{b} ({mode}) closed due to weather/safety avoidances.")
            continue
        if a not in stations or b not in stations:
            continue
        if allowed_modes is not None and mode not in allowed_modes:
            excluded_reasons.append(
                f"Corridor {a}<->{b} ({mode}) incompatible with {profile['label']}."
            )
            continue
        if profile and profile.get("requires_helipad"):
            missing_hp = [sid for sid in (a, b) if not stations[sid].get("helipad")]
            if missing_hp:
                excluded_reasons.append(
                    f"Corridor {a}<->{b} excluded for {profile['label']}: {', '.join(missing_hp)} lacks certified helipad."
                )
                continue
        dist = haversine_km(stations[a]["lat"], stations[a]["lon"], stations[b]["lat"], stations[b]["lon"])
        weight = round(dist * (1.0 + risk), 1)
        graph.add_edge(a, b, distance_km=dist, mode=mode, risk=risk, weight=weight)
    return graph, excluded_reasons


def _build_polar_graph(
    avoid_edges: set[tuple[str, str]] | None = None,
    vehicle_mode: str | None = None,
) -> nx.Graph:
    graph, _ = _build_constrained_graph(avoid_edges=avoid_edges, vehicle_mode=vehicle_mode)
    return graph


def get_station_details(station_id: str) -> dict[str, Any]:
    """Retrieve station metadata, coordinates, helipad readiness, and fuel capacity."""
    with Timer() as timer:
        stations = {s["id"]: s for s in state_store.get_stations()}
        if station_id not in stations:
            telemetry.record_tool("get_station_details", timer.elapsed_ms, status="error")
            raise ValueError(f"Unknown station: {station_id}")
        stn = dict(stations[station_id])
        stn["helipad_ready"] = bool(stn.get("helipad", 0))
    telemetry.record_tool("get_station_details", timer.elapsed_ms)
    return stn


def validate_route_connectivity(origin: str, destination: str, avoid_edges: set[tuple[str, str]] | None = None) -> dict[str, Any]:
    """Verify whether a valid corridor path exists between origin and destination."""
    with Timer() as timer:
        graph = _build_polar_graph(avoid_edges=avoid_edges)
        connected = origin in graph and destination in graph and nx.has_path(graph, origin, destination)
    telemetry.record_tool("validate_route_connectivity", timer.elapsed_ms)
    return {"origin": origin, "destination": destination, "connected": connected}


VEHICLE_PROFILES: dict[str, dict[str, Any]] = {
    "overland_tracked": {
        "label": "Tracked Snowcat / Overland",
        "speed_kmh": 38.0,
        "fuel_per_km": 4.2,
        "requires_helipad": False,
        "max_wind_kmh": 75.0,
        "allowed_corridor_modes": ["overland_tracked"],
    },
    "air_helicopter": {
        "label": "Light Polar Helicopter",
        "speed_kmh": 210.0,
        "fuel_per_km": 2.9,
        "requires_helipad": True,
        "max_wind_kmh": 45.0,
        "allowed_corridor_modes": ["air_helicopter", "overland_tracked"],
    },
    "fixed_wing": {
        "label": "Twin Otter Ski-Plane",
        "speed_kmh": 280.0,
        "fuel_per_km": 3.4,
        "requires_helipad": False,
        "max_wind_kmh": 55.0,
        "allowed_corridor_modes": ["fixed_wing", "overland_tracked", "air_helicopter"],
    },
    "heavy_airlift": {
        "label": "Heavy Polar Airlift (C-130)",
        "speed_kmh": 480.0,
        "fuel_per_km": 9.5,
        "requires_helipad": False,
        "max_wind_kmh": 65.0,
        "allowed_corridor_modes": ["heavy_airlift", "fixed_wing"],
    },
    "icebreaker_sea": {
        "label": "Icebreaker Vessel",
        "speed_kmh": 26.0,
        "fuel_per_km": 14.0,
        "requires_helipad": False,
        "max_wind_kmh": 95.0,
        "allowed_corridor_modes": ["icebreaker_sea"],
    },
}


def _summarize_path(
    graph: nx.Graph,
    path: list[str],
    origin: str,
    destination: str,
    vehicle_mode: str | None = None,
) -> dict[str, Any]:
    legs: list[dict[str, Any]] = []
    total_km = 0.0
    max_risk = 0.0
    for u, v in zip(path[:-1], path[1:]):
        edge = graph[u][v]
        total_km += edge["distance_km"]
        max_risk = max(max_risk, edge["risk"])
        legs.append(
            {
                "from": u,
                "to": v,
                "mode": edge["mode"],
                "distance_km": edge["distance_km"],
                "ice_weather_risk": edge["risk"],
            }
        )
    profile = VEHICLE_PROFILES.get(vehicle_mode or "", None)
    fuel_rate = float(profile["fuel_per_km"]) if profile else 3.8
    speed_kmh = float(profile["speed_kmh"]) if profile else 180.0
    est_hours = round(total_km / max(1.0, speed_kmh), 1)
    restrictions: list[str] = []
    if profile and profile["requires_helipad"]:
        stations = {s["id"]: s for s in state_store.get_stations()}
        for sid in (origin, destination):
            st = stations.get(sid, {})
            if not st.get("helipad"):
                restrictions.append(f"{sid} lacks a certified helipad for {profile['label']}.")
    return {
        "origin": origin,
        "destination": destination,
        "waypoints": path,
        "legs": legs,
        "total_distance_km": round(total_km, 1),
        "max_segment_risk": max_risk,
        "estimated_fuel_liters": round(total_km * fuel_rate, 0),
        "estimated_hours": est_hours,
        "vehicle_mode": vehicle_mode or "standard_corridor",
        "vehicle_label": profile["label"] if profile else "Standard Corridor Mix",
        "mode_restrictions": restrictions,
    }


def compute_optimal_route(
    origin: str,
    destination: str,
    avoid_edges: set[tuple[str, str]] | None = None,
    vehicle_mode: str | None = None,
) -> dict[str, Any]:
    """Find the safest/shortest vehicle-feasible polar logistics route between two stations."""
    with Timer() as timer:
        graph, excluded_reasons = _build_constrained_graph(avoid_edges=avoid_edges, vehicle_mode=vehicle_mode)
        if origin not in graph or destination not in graph:
            telemetry.record_tool("compute_optimal_route", timer.elapsed_ms, status="error")
            raise ValueError(f"Unknown station in route request: {origin} -> {destination}")
        if not nx.has_path(graph, origin, destination):
            telemetry.record_tool("compute_optimal_route", timer.elapsed_ms, status="error")
            detail = "; ".join(excluded_reasons[:3]) if excluded_reasons else "no connecting corridors"
            raise ValueError(
                f"No feasible corridor between {origin} and {destination} for {vehicle_mode or 'standard'}: {detail}"
            )

        path = nx.shortest_path(graph, source=origin, target=destination, weight="weight")
        result = _summarize_path(graph, path, origin, destination, vehicle_mode=vehicle_mode)
        result["excluded_corridors"] = excluded_reasons
        result["selection_reason"] = (
            f"Selected lowest-risk feasible corridor for {result['vehicle_label']} "
            f"({len(excluded_reasons)} incompatible/closed corridor(s) excluded)."
        )
    telemetry.record_tool("compute_optimal_route", timer.elapsed_ms)
    return result


def find_alternative_routes(
    origin: str,
    destination: str,
    k: int = 3,
    avoid_edges: set[tuple[str, str]] | None = None,
    vehicle_mode: str | None = None,
) -> list[dict[str, Any]]:
    """Return up to k ranked vehicle-feasible alternative corridor routes between origin and destination."""
    with Timer() as timer:
        graph, _ = _build_constrained_graph(avoid_edges=avoid_edges, vehicle_mode=vehicle_mode)
        if origin not in graph or destination not in graph or not nx.has_path(graph, origin, destination):
            telemetry.record_tool("find_alternative_routes", timer.elapsed_ms, status="error")
            return []
        routes: list[dict[str, Any]] = []
        for idx, path in enumerate(nx.shortest_simple_paths(graph, origin, destination, weight="weight")):
            if idx >= k:
                break
            routes.append(_summarize_path(graph, path, origin, destination, vehicle_mode=vehicle_mode))
    telemetry.record_tool("find_alternative_routes", timer.elapsed_ms)
    return routes


def estimate_distance_and_fuel(origin: str, destination: str, reserve_pct: float = 0.25) -> dict[str, Any]:
    """Estimate corridor distance, base fuel burn, and required reserve fuel."""
    with Timer() as timer:
        route = compute_optimal_route(origin, destination)
        base_fuel = float(route["estimated_fuel_liters"])
        reserve_liters = round(base_fuel * reserve_pct, 1)
    telemetry.record_tool("estimate_distance_and_fuel", timer.elapsed_ms)
    return {
        "origin": origin,
        "destination": destination,
        "total_distance_km": route["total_distance_km"],
        "base_fuel_liters": base_fuel,
        "reserve_liters": reserve_liters,
        "total_required_fuel_liters": round(base_fuel + reserve_liters, 1),
    }


async def fetch_polar_weather(station_id: str) -> dict[str, Any]:
    """Query Open-Meteo for live polar weather at station coordinates, with deterministic fallback."""
    with Timer() as timer:
        stations = {s["id"]: s for s in state_store.get_stations()}
        if station_id not in stations:
            telemetry.record_tool("fetch_polar_weather", timer.elapsed_ms, status="error")
            raise ValueError(f"Unknown station: {station_id}")
        stn = stations[station_id]
        observed_at = datetime.now(timezone.utc).isoformat()
        url = (
            f"https://api.open-meteo.com/v1/forecast?"
            f"latitude={stn['lat']}&longitude={stn['lon']}&current=temperature_2m,wind_speed_10m,cloud_cover"
        )
        try:
            if os.getenv("POLARIS_OFFLINE_WEATHER", "0") == "1":
                raise RuntimeError("Offline weather mode enabled")
            async with httpx.AsyncClient(timeout=httpx.Timeout(1.5, connect=1.0)) as client:
                resp = await asyncio.wait_for(client.get(url), timeout=1.5)
                resp.raise_for_status()
                cur = resp.json().get("current", {})
                temp = float(cur.get("temperature_2m", -18.5))
                wind = float(cur.get("wind_speed_10m", 24.0))
                cloud_cover = int(float(cur.get("cloud_cover", 40)))
                source = "open-meteo-live"
                source_type = DataSourceType.LIVE.value
        except Exception:
            temp = -26.4 if "DEPOT" in station_id else -14.8
            wind = 48.0 if "DEPOT" in station_id else 22.5
            cloud_cover = 95 if "DEPOT" in station_id else 35
            source = "simulated-polar-telemetry"
            source_type = DataSourceType.FALLBACK.value

        severity = "SEVERE_WHITEOUT" if wind >= 45 else ("CAUTION" if wind >= 30 else "CLEAR")
    telemetry.record_tool("fetch_polar_weather", timer.elapsed_ms)
    return {
        "station_id": station_id,
        "temperature_c": temp,
        "wind_kmh": wind,
        "cloud_cover_pct": cloud_cover,
        "flight_condition": severity,
        "source": source,
        "source_type": source_type,
        "observed_at": observed_at,
        "units": {"temperature": "°C", "wind": "km/h"},
    }


async def fetch_space_weather() -> dict[str, Any]:
    """Fetch live geomagnetic Kp-index from NOAA SWPC for polar HF/satellite comms & aurora status."""
    with Timer() as timer:
        observed_at = datetime.now(timezone.utc).isoformat()
        url = "https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json"
        try:
            if os.getenv("POLARIS_OFFLINE_WEATHER", "0") == "1":
                raise RuntimeError("Offline weather mode enabled")
            async with httpx.AsyncClient(timeout=httpx.Timeout(2.0, connect=1.2)) as client:
                resp = await asyncio.wait_for(client.get(url), timeout=2.0)
                resp.raise_for_status()
                rows = resp.json()
                if not isinstance(rows, list) or len(rows) < 2:
                    raise ValueError("Incomplete NOAA SWPC Kp response")
                latest = rows[-1]
                kp = float(latest[1])
                source = "noaa-swpc-live"
                source_type = DataSourceType.LIVE.value
        except Exception:
            kp = 3.3
            source = "simulated-space-weather-fallback"
            source_type = DataSourceType.FALLBACK.value

        g_scale = "G0 (Quiet)"
        comms_risk = "LOW"
        if kp >= 7.0:
            g_scale = "G3+ (Strong Storm)"
            comms_risk = "HIGH"
        elif kp >= 5.0:
            g_scale = "G1-G2 (Minor/Moderate Storm)"
            comms_risk = "MODERATE"
    telemetry.record_tool("fetch_space_weather", timer.elapsed_ms)
    return {
        "kp_index": round(kp, 2),
        "geomagnetic_scale": g_scale,
        "hf_comms_risk": comms_risk,
        "aurora_activity": "HIGH" if kp >= 5.0 else ("MODERATE" if kp >= 3.0 else "LOW"),
        "source": source,
        "source_type": source_type,
        "observed_at": observed_at,
    }


def _summarize_hourly_window(label: str, winds: list[float], temps: list[float]) -> dict[str, Any]:
    max_wind = round(max(winds), 1)
    avg_temp = round(sum(temps) / max(1, len(temps)), 1)
    cond = "SEVERE_WHITEOUT" if max_wind >= 45 else ("CAUTION" if max_wind >= 30 else "CLEAR")
    return {
        "window": label,
        "wind_kmh": max_wind,
        "temperature_c": avg_temp,
        "condition": cond,
        "flyable": cond != "SEVERE_WHITEOUT",
    }


async def get_forecast(station_id: str, hours: int = 24) -> dict[str, Any]:
    """Fetch real Open-Meteo hourly forecast (up to 72h) with explicitly labeled deterministic fallback."""
    with Timer() as timer:
        stations = {s["id"]: s for s in state_store.get_stations()}
        if station_id not in stations:
            telemetry.record_tool("get_forecast", timer.elapsed_ms, status="error")
            raise ValueError(f"Unknown station: {station_id}")
        stn = stations[station_id]
        observed_at = datetime.now(timezone.utc).isoformat()
        windows: list[dict[str, Any]] = []
        source = ""
        source_type = DataSourceType.LIVE.value
        is_stale = False
        freshness_warning = ""

        url = (
            f"https://api.open-meteo.com/v1/forecast?"
            f"latitude={stn['lat']}&longitude={stn['lon']}"
            f"&hourly=temperature_2m,wind_speed_10m&forecast_days=3&timezone=UTC"
        )
        try:
            if os.getenv("POLARIS_OFFLINE_WEATHER", "0") == "1":
                raise RuntimeError("Offline weather mode enabled")
            async with httpx.AsyncClient(timeout=httpx.Timeout(2.0, connect=1.2)) as client:
                resp = await asyncio.wait_for(client.get(url), timeout=2.0)
                resp.raise_for_status()
                hourly = resp.json().get("hourly", {})
                winds = [float(x) for x in (hourly.get("wind_speed_10m") or [])]
                temps = [float(x) for x in (hourly.get("temperature_2m") or [])]
                if len(winds) < 24 or len(temps) < 24 or (hours >= 72 and len(winds) < 72):
                    raise ValueError("Incomplete hourly forecast response from Open-Meteo")
                windows = [
                    _summarize_hourly_window("0-6h", winds[0:6], temps[0:6]),
                    _summarize_hourly_window("6-12h", winds[6:12], temps[6:12]),
                    _summarize_hourly_window(f"12-{min(hours, 24)}h", winds[12:min(hours, 24)], temps[12:min(hours, 24)]),
                ]
                if hours >= 72:
                    windows.extend(
                        [
                            _summarize_hourly_window("24-48h", winds[24:48], temps[24:48]),
                            _summarize_hourly_window("48-72h", winds[48:72], temps[48:72]),
                        ]
                    )
                source = "open-meteo-hourly-live"
                source_type = DataSourceType.LIVE.value
        except Exception as exc:
            current = await fetch_polar_weather(station_id)
            base_wind = float(current["wind_kmh"])
            base_temp = float(current["temperature_c"])
            source = "simulated-polar-fallback"
            source_type = DataSourceType.FALLBACK.value
            is_stale = True
            freshness_warning = (
                f"FALLBACK forecast active ({exc}); using deterministic station baseline, not live meteorological data."
            )
            windows = [
                _summarize_hourly_window("0-6h", [base_wind], [base_temp]),
                _summarize_hourly_window("6-12h", [max(10.0, base_wind * 0.85)], [base_temp]),
                _summarize_hourly_window(f"12-{min(hours, 24)}h", [max(10.0, base_wind * 0.72)], [base_temp]),
            ]
            if hours >= 72:
                windows.extend(
                    [
                        _summarize_hourly_window("24-48h", [max(12.0, base_wind * 0.80)], [base_temp]),
                        _summarize_hourly_window("48-72h", [max(10.0, base_wind * 0.68)], [base_temp]),
                    ]
                )
    telemetry.record_tool("get_forecast", timer.elapsed_ms)
    return {
        "station_id": station_id,
        "forecast_window_hours": hours,
        "source": source,
        "source_type": source_type,
        "observed_at": observed_at,
        "is_stale": is_stale,
        "freshness_warning": freshness_warning,
        "windows": windows,
    }


def score_route_weather_risk(route: dict[str, Any], weather_by_station: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Score overall route weather exposure and identify any hazardous legs."""
    with Timer() as timer:
        affected_legs: list[dict[str, Any]] = []
        max_wind = 0.0
        worst_condition = "CLEAR"
        for leg in route.get("legs", []):
            w_from = weather_by_station.get(leg["from"], {})
            w_to = weather_by_station.get(leg["to"], {})
            leg_wind = max(float(w_from.get("wind_kmh", 0.0)), float(w_to.get("wind_kmh", 0.0)))
            max_wind = max(max_wind, leg_wind)
            cond = (
                "SEVERE_WHITEOUT"
                if "SEVERE_WHITEOUT" in (w_from.get("flight_condition"), w_to.get("flight_condition")) or leg_wind >= 45
                else "CAUTION"
                if "CAUTION" in (w_from.get("flight_condition"), w_to.get("flight_condition")) or leg_wind >= 30
                else "CLEAR"
            )
            if cond == "SEVERE_WHITEOUT":
                worst_condition = "SEVERE_WHITEOUT"
            elif cond == "CAUTION" and worst_condition == "CLEAR":
                worst_condition = "CAUTION"
            if cond != "CLEAR":
                affected_legs.append(
                    {
                        "from": leg["from"],
                        "to": leg["to"],
                        "mode": leg["mode"],
                        "wind_kmh": leg_wind,
                        "condition": cond,
                    }
                )
        risk_score = min(1.0, round((max_wind / 60.0) * 0.6 + float(route.get("max_segment_risk", 0.2)) * 0.4, 2))
    telemetry.record_tool("score_route_weather_risk", timer.elapsed_ms)
    return {
        "overall_condition": worst_condition,
        "max_wind_kmh": max_wind,
        "weather_risk_score": risk_score,
        "affected_legs": affected_legs,
    }
