"""Polar mapping, geospatial routing (NetworkX), and weather/ice-risk API integration."""

from __future__ import annotations

import asyncio
import math
import os
from typing import Any

import httpx
import networkx as nx

from app.core.telemetry import Timer, telemetry
from app.db.state_store import state_store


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
    ("STN-BHARATI", "STN-MAITRI", "fixed_wing", 0.30),
    ("STN-BHARATI", "STN-MCMURDO", "heavy_airlift", 0.25),
    ("STN-MCMURDO", "STN-ROTHERA", "heavy_airlift", 0.30),
    ("STN-MAITRI", "STN-ROTHERA", "fixed_wing", 0.35),
    ("VSL-POLARSTAR", "STN-MCMURDO", "icebreaker_sea", 0.22),
]


def _build_polar_graph() -> nx.Graph:
    stations = {s["id"]: s for s in state_store.get_stations()}
    graph = nx.Graph()
    for sid, s in stations.items():
        graph.add_node(sid, **s)
    for a, b, mode, risk in POLAR_CORRIDORS:
        if a in stations and b in stations:
            dist = haversine_km(stations[a]["lat"], stations[a]["lon"], stations[b]["lat"], stations[b]["lon"])
            # Effective cost penalizes high weather/ice risk
            weight = round(dist * (1.0 + risk), 1)
            graph.add_edge(a, b, distance_km=dist, mode=mode, risk=risk, weight=weight)
    return graph


def compute_optimal_route(origin: str, destination: str) -> dict[str, Any]:
    """Find the safest/shortest polar logistics route between two stations."""
    with Timer() as timer:
        graph = _build_polar_graph()
        if origin not in graph or destination not in graph:
            telemetry.record_tool("compute_optimal_route", timer.elapsed_ms, status="error")
            raise ValueError(f"Unknown station in route request: {origin} -> {destination}")

        path = nx.shortest_path(graph, source=origin, target=destination, weight="weight")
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
    telemetry.record_tool("compute_optimal_route", timer.elapsed_ms)
    return {
        "origin": origin,
        "destination": destination,
        "waypoints": path,
        "legs": legs,
        "total_distance_km": round(total_km, 1),
        "max_segment_risk": max_risk,
        "estimated_fuel_liters": round(total_km * 3.8, 0),
    }


async def fetch_polar_weather(station_id: str) -> dict[str, Any]:
    """Query Open-Meteo for live polar weather at station coordinates, with deterministic fallback."""
    with Timer() as timer:
        stations = {s["id"]: s for s in state_store.get_stations()}
        if station_id not in stations:
            telemetry.record_tool("fetch_polar_weather", timer.elapsed_ms, status="error")
            raise ValueError(f"Unknown station: {station_id}")
        stn = stations[station_id]
        url = (
            f"https://api.open-meteo.com/v1/forecast?"
            f"latitude={stn['lat']}&longitude={stn['lon']}&current=temperature_2m,wind_speed_10m"
        )
        try:
            if os.getenv("POLARIS_OFFLINE_WEATHER", "0") == "1":
                raise RuntimeError("Offline weather mode enabled")
            async with httpx.AsyncClient(timeout=httpx.Timeout(1.5, connect=1.0)) as client:
                resp = await asyncio.wait_for(client.get(url), timeout=1.5)
                resp.raise_for_status()
                cur = resp.json().get("current", {})
                temp = cur.get("temperature_2m", -18.5)
                wind = cur.get("wind_speed_10m", 24.0)
                source = "open-meteo-live"
        except Exception:
            # Offline/sandbox deterministic polar telemetry fallback
            temp = -26.4 if "DEPOT" in station_id else -14.8
            wind = 48.0 if "DEPOT" in station_id else 22.5
            source = "simulated-polar-telemetry"

        severity = "SEVERE_WHITEOUT" if wind >= 45 else ("CAUTION" if wind >= 30 else "CLEAR")
    telemetry.record_tool("fetch_polar_weather", timer.elapsed_ms)
    return {
        "station_id": station_id,
        "station_name": stn["name"],
        "temperature_c": temp,
        "wind_knots": round(wind * 0.54, 1),
        "wind_kmh": wind,
        "flight_condition": severity,
        "source": source,
    }
