"""Inventory & asset management tools for the Inventory Agent."""

from __future__ import annotations

from typing import Any

from app.core.telemetry import Timer, telemetry
from app.db.state_store import state_store


def inspect_station_inventory(station_id: str | None = None, low_stock_only: bool = False) -> list[dict[str, Any]]:
    """Query current inventory levels across polar stations."""
    with Timer() as timer:
        items = state_store.get_inventory(station_id=station_id, low_stock_only=low_stock_only)
    telemetry.record_tool("inspect_station_inventory", timer.elapsed_ms)
    return items


def execute_stock_transfer(from_station: str, to_station: str, sku: str, quantity: int) -> dict[str, Any]:
    """Transfer critical supplies from a hub station to a target station."""
    with Timer() as timer:
        try:
            result = state_store.transfer_inventory(from_station, to_station, sku, quantity)
            telemetry.record_tool("execute_stock_transfer", timer.elapsed_ms)
            return result
        except Exception:
            telemetry.record_tool("execute_stock_transfer", timer.elapsed_ms, status="error")
            raise


def find_surplus_source(sku: str, min_required: int) -> dict[str, Any] | None:
    """Locate the station with the highest surplus above min_threshold for a given SKU."""
    with Timer() as timer:
        items = [i for i in state_store.get_inventory() if i["sku"] == sku]
        candidates = [
            i for i in items if (int(i["quantity"]) - int(i["min_threshold"])) >= min_required
        ]
        best = max(candidates, key=lambda x: int(x["quantity"]) - int(x["min_threshold"]), default=None)
    telemetry.record_tool("find_surplus_source", timer.elapsed_ms)
    return best
