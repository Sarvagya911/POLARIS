"""SQLite-backed Shared Expedition State store for POLARIS."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any, Iterator

from app.config import settings


class ExpeditionStateStore:
    """Thread-safe SQLite store for stations, inventory, personnel, expeditions, incidents, and audit logs."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = db_path or settings.db_path
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = Lock()
        self._init_schema()
        self._seed_initial_data()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(self.db_path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            try:
                yield conn
                conn.commit()
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS stations (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    region TEXT NOT NULL,
                    lat REAL NOT NULL,
                    lon REAL NOT NULL,
                    status TEXT NOT NULL,
                    fuel_capacity_liters INTEGER NOT NULL,
                    helipad INTEGER NOT NULL DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS inventory (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    station_id TEXT NOT NULL,
                    sku TEXT NOT NULL,
                    item_name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    unit TEXT NOT NULL,
                    min_threshold INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(station_id, sku),
                    FOREIGN KEY(station_id) REFERENCES stations(id)
                );

                CREATE TABLE IF NOT EXISTS personnel (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    role TEXT NOT NULL,
                    station_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    FOREIGN KEY(station_id) REFERENCES stations(id)
                );

                CREATE TABLE IF NOT EXISTS expeditions (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    origin_station TEXT NOT NULL,
                    destination_station TEXT NOT NULL,
                    status TEXT NOT NULL,
                    assigned_agents TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS incidents (
                    id TEXT PRIMARY KEY,
                    station_id TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    incident_type TEXT NOT NULL,
                    description TEXT NOT NULL,
                    status TEXT NOT NULL,
                    response_plan TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    role TEXT NOT NULL,
                    action TEXT NOT NULL,
                    target TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    details TEXT NOT NULL
                );
                """
            )

    def _seed_initial_data(self) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            count = conn.execute("SELECT COUNT(*) FROM stations").fetchone()[0]
            if count > 0:
                return

            stations = [
                ("STN-BHARATI", "Bharati Research Station", "Larsemann Hills, East Antarctica", -69.407, 76.187, "OPERATIONAL", 120000, 1),
                ("STN-MAITRI", "Maitri Research Station", "Schirmacher Oasis, Queen Maud Land", -70.766, 11.733, "OPERATIONAL", 95000, 1),
                ("STN-MCMURDO", "McMurdo Logistics Hub", "Ross Island", -77.841, 166.686, "OPERATIONAL", 450000, 1),
                ("STN-ROTHERA", "Rothera Air-Sea Base", "Adelaide Island", -67.568, -68.125, "OPERATIONAL", 200000, 1),
                ("STN-DEPOT7", "Ice-Shelf Forward Depot 7", "Amery Ice Shelf", -71.200, 69.500, "CAUTION_WEATHER", 45000, 0),
                ("VSL-POLARSTAR", "R/V Polar Star (Icebreaker)", "Southern Ocean Sector 4", -66.900, 72.400, "EN_ROUTE", 320000, 1),
            ]
            conn.executemany(
                "INSERT INTO stations (id, name, region, lat, lon, status, fuel_capacity_liters, helipad) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                stations,
            )

            inventory = [
                ("STN-BHARATI", "FUEL-JET-A1", "Arctic Jet-A1 Aviation Fuel", "fuel", 42000, "liters", 15000, now),
                ("STN-BHARATI", "MED-TRAUMA-KIT", "Cold-Weather Trauma & Hypothermia Kit", "medical", 14, "kits", 8, now),
                ("STN-BHARATI", "RAT-HIGHCAL", "High-Calorie Polar Rations (30-day)", "rations", 180, "packs", 60, now),
                ("STN-MAITRI", "FUEL-JET-A1", "Arctic Jet-A1 Aviation Fuel", "fuel", 11500, "liters", 15000, now),
                ("STN-MAITRI", "MED-TRAUMA-KIT", "Cold-Weather Trauma & Hypothermia Kit", "medical", 5, "kits", 8, now),
                ("STN-MAITRI", "RAT-HIGHCAL", "High-Calorie Polar Rations (30-day)", "rations", 95, "packs", 60, now),
                ("STN-MCMURDO", "FUEL-JET-A1", "Arctic Jet-A1 Aviation Fuel", "fuel", 210000, "liters", 50000, now),
                ("STN-MCMURDO", "MED-TRAUMA-KIT", "Cold-Weather Trauma & Hypothermia Kit", "medical", 40, "kits", 12, now),
                ("STN-MCMURDO", "SAT-COMMS-RIG", "Iridium/Starlink Polar Comms Relay", "equipment", 9, "units", 3, now),
                ("STN-DEPOT7", "FUEL-JET-A1", "Arctic Jet-A1 Aviation Fuel", "fuel", 8200, "liters", 10000, now),
                ("STN-DEPOT7", "RAT-HIGHCAL", "High-Calorie Polar Rations (30-day)", "rations", 22, "packs", 30, now),
                ("VSL-POLARSTAR", "FUEL-JET-A1", "Arctic Jet-A1 Aviation Fuel", "fuel", 140000, "liters", 40000, now),
                ("VSL-POLARSTAR", "MED-TRAUMA-KIT", "Cold-Weather Trauma & Hypothermia Kit", "medical", 20, "kits", 6, now),
                ("VSL-POLARSTAR", "SAT-COMMS-RIG", "Iridium/Starlink Polar Comms Relay", "equipment", 6, "units", 2, now),
            ]
            conn.executemany(
                "INSERT INTO inventory (station_id, sku, item_name, category, quantity, unit, min_threshold, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                inventory,
            )

            personnel = [
                ("PER-01", "Cmdr. Sarvagya Singh", "Expedition Commander", "STN-BHARATI", "ACTIVE"),
                ("PER-02", "Dr. Ananya Rao", "Glaciologist Lead", "STN-DEPOT7", "FIELD_DEPLOYED"),
                ("PER-03", "Capt. Vikram Menon", "Icebreaker Master", "VSL-POLARSTAR", "ACTIVE"),
                ("PER-04", "Dr. Elena Rostova", "Polar Medical Officer", "STN-MAITRI", "ON_CALL"),
                ("PER-05", "Eng. Arjun Nair", "Aviation & Fuel Tech", "STN-BHARATI", "ACTIVE"),
            ]
            conn.executemany(
                "INSERT INTO personnel (id, name, role, station_id, status) VALUES (?, ?, ?, ?, ?)",
                personnel,
            )

            conn.execute(
                "INSERT INTO audit_log (timestamp, actor, role, action, target, outcome, details) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (now, "system", "system", "INIT_STATE", "polaris_state.db", "SUCCESS", "Seeded polar stations, inventory, and personnel."),
            )

    def get_stations(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM stations ORDER BY id").fetchall()
            return [dict(r) for r in rows]

    def get_inventory(self, station_id: str | None = None, low_stock_only: bool = False) -> list[dict[str, Any]]:
        query = "SELECT * FROM inventory WHERE 1=1"
        params: list[Any] = []
        if station_id:
            query += " AND station_id = ?"
            params.append(station_id)
        if low_stock_only:
            query += " AND quantity < min_threshold"
        query += " ORDER BY station_id, sku"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
            return [dict(r) for r in rows]

    def adjust_inventory(self, station_id: str, sku: str, delta: int) -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM inventory WHERE station_id = ? AND sku = ?",
                (station_id, sku),
            ).fetchone()
            if not row:
                raise ValueError(f"Inventory item {sku} not found at {station_id}")
            new_qty = int(row["quantity"]) + delta
            if new_qty < 0:
                raise ValueError(
                    f"Insufficient stock for {sku} at {station_id}: available={row['quantity']}, requested={abs(delta)}"
                )
            conn.execute(
                "UPDATE inventory SET quantity = ?, updated_at = ? WHERE id = ?",
                (new_qty, now, row["id"]),
            )
            updated = conn.execute("SELECT * FROM inventory WHERE id = ?", (row["id"],)).fetchone()
            return dict(updated)

    def transfer_inventory(self, from_station: str, to_station: str, sku: str, quantity: int) -> dict[str, Any]:
        if quantity <= 0:
            raise ValueError("Transfer quantity must be positive.")
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            src = conn.execute(
                "SELECT * FROM inventory WHERE station_id = ? AND sku = ?",
                (from_station, sku),
            ).fetchone()
            if not src or int(src["quantity"]) < quantity:
                avail = int(src["quantity"]) if src else 0
                raise ValueError(f"Insufficient {sku} at {from_station}: available={avail}, requested={quantity}")

            conn.execute(
                "UPDATE inventory SET quantity = quantity - ?, updated_at = ? WHERE id = ?",
                (quantity, now, src["id"]),
            )
            dst = conn.execute(
                "SELECT * FROM inventory WHERE station_id = ? AND sku = ?",
                (to_station, sku),
            ).fetchone()
            if dst:
                conn.execute(
                    "UPDATE inventory SET quantity = quantity + ?, updated_at = ? WHERE id = ?",
                    (quantity, now, dst["id"]),
                )
            else:
                conn.execute(
                    "INSERT INTO inventory (station_id, sku, item_name, category, quantity, unit, min_threshold, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (to_station, sku, src["item_name"], src["category"], quantity, src["unit"], src["min_threshold"], now),
                )
            return {
                "sku": sku,
                "quantity": quantity,
                "from_station": from_station,
                "to_station": to_station,
                "timestamp": now,
            }

    def get_personnel(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM personnel ORDER BY id").fetchall()
            return [dict(r) for r in rows]

    def record_expedition(
        self,
        expedition_id: str,
        title: str,
        origin_station: str,
        destination_station: str,
        assigned_agents: list[str],
        summary: str,
        created_by: str,
        status: str = "PLANNED",
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO expeditions (id, title, origin_station, destination_station, status, assigned_agents, summary, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    expedition_id,
                    title,
                    origin_station,
                    destination_station,
                    status,
                    json.dumps(assigned_agents),
                    summary,
                    created_by,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM expeditions WHERE id = ?", (expedition_id,)).fetchone()
            return dict(row)

    def get_expeditions(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM expeditions ORDER BY created_at DESC LIMIT 25").fetchall()
            return [dict(r) for r in rows]

    def record_incident(
        self,
        incident_id: str,
        station_id: str,
        severity: str,
        incident_type: str,
        description: str,
        response_plan: str,
        status: str = "ACTIVE",
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO incidents (id, station_id, severity, incident_type, description, status, response_plan, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (incident_id, station_id, severity, incident_type, description, status, response_plan, now),
            )
            row = conn.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone()
            return dict(row)

    def get_incidents(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM incidents ORDER BY created_at DESC LIMIT 25").fetchall()
            return [dict(r) for r in rows]

    def append_audit(self, actor: str, role: str, action: str, target: str, outcome: str, details: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO audit_log (timestamp, actor, role, action, target, outcome, details) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (now, actor, role, action, target, outcome, details),
            )

    def get_audit_logs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]


state_store = ExpeditionStateStore()
