"""Inventory & asset management tools for the Logistics & Inventory Agent."""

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


def list_low_stock(station_id: str | None = None) -> list[dict[str, Any]]:
    """List all inventory items currently below their minimum reserve threshold."""
    with Timer() as timer:
        items = state_store.get_inventory(station_id=station_id, low_stock_only=True)
    telemetry.record_tool("list_low_stock", timer.elapsed_ms)
    return items


def forecast_inventory_shortages(
    station_id: str | None = None,
    horizon_days: int = 14,
) -> list[dict[str, Any]]:
    """Predict items projected to reach zero stock within `horizon_days` based on daily burn rate."""
    with Timer() as timer:
        items = state_store.get_inventory(station_id=station_id)
        at_risk: list[dict[str, Any]] = []
        for item in items:
            days_rem = item.get("days_remaining")
            if days_rem is not None and float(days_rem) <= float(horizon_days):
                at_risk.append(
                    {
                        "station_id": item["station_id"],
                        "sku": item["sku"],
                        "item_name": item["item_name"],
                        "quantity": item["quantity"],
                        "daily_consumption": item.get("daily_consumption", 0.0),
                        "days_remaining": days_rem,
                        "expiry_date": item.get("expiry_date", ""),
                    }
                )
        at_risk.sort(key=lambda x: float(x["days_remaining"]))
    telemetry.record_tool("forecast_inventory_shortages", timer.elapsed_ms)
    return at_risk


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


def calculate_resupply(destination: str, sku: str, required_qty: int) -> dict[str, Any]:
    """Calculate destination deficit, surplus availability, and feasibility for an SKU."""
    with Timer() as timer:
        dest_items = state_store.get_inventory(station_id=destination)
        dest_item = next((i for i in dest_items if i["sku"] == sku), None)
        current_qty = int(dest_item["quantity"]) if dest_item else 0
        min_thresh = int(dest_item["min_threshold"]) if dest_item else 0
        deficit = max(0, min_thresh - current_qty)
        surplus = find_surplus_source(sku, required_qty) if required_qty > 0 else None
    telemetry.record_tool("calculate_resupply", timer.elapsed_ms)
    return {
        "destination": destination,
        "sku": sku,
        "current_qty": current_qty,
        "min_threshold": min_thresh,
        "deficit": deficit,
        "requested_qty": required_qty,
        "surplus_station": surplus["station_id"] if surplus else None,
        "surplus_available": int(surplus["quantity"]) - int(surplus["min_threshold"]) if surplus else 0,
        "feasible": bool(surplus and surplus["station_id"] != destination),
    }


def propose_transfer(from_station: str, to_station: str, sku: str, quantity: int) -> dict[str, Any]:
    """Build a read-only stock transfer proposal without mutating database state."""
    with Timer() as timer:
        if quantity <= 0:
            telemetry.record_tool("propose_transfer", timer.elapsed_ms, status="error")
            raise ValueError("Proposed transfer quantity must be positive.")
        src_items = state_store.get_inventory(station_id=from_station)
        dst_items = state_store.get_inventory(station_id=to_station)
        src = next((i for i in src_items if i["sku"] == sku), None)
        dst = next((i for i in dst_items if i["sku"] == sku), None)
        if not src or int(src["quantity"]) < quantity:
            telemetry.record_tool("propose_transfer", timer.elapsed_ms, status="error")
            avail = int(src["quantity"]) if src else 0
            raise ValueError(f"Insufficient {sku} at {from_station}: available={avail}, requested={quantity}")
        src_before = int(src["quantity"])
        dst_before = int(dst["quantity"]) if dst else 0
    telemetry.record_tool("propose_transfer", timer.elapsed_ms)
    return {
        "status": "PROPOSED",
        "from_station": from_station,
        "to_station": to_station,
        "sku": sku,
        "quantity": quantity,
        "from_before": src_before,
        "from_after": src_before - quantity,
        "to_before": dst_before,
        "to_after": dst_before + quantity,
    }


def execute_stock_transfer(
    from_station: str,
    to_station: str,
    sku: str,
    quantity: int,
    action_id: str | None = None,
) -> dict[str, Any]:
    """Transfer critical supplies transactionally from a hub station to a target station."""
    with Timer() as timer:
        try:
            result = state_store.transfer_inventory(from_station, to_station, sku, quantity, action_id=action_id)
            telemetry.record_tool("execute_stock_transfer", timer.elapsed_ms)
            return result
        except Exception:
            telemetry.record_tool("execute_stock_transfer", timer.elapsed_ms, status="error")
            raise
