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
        self._seed_default_users()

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

                CREATE TABLE IF NOT EXISTS idempotency_keys (
                    action_id TEXT PRIMARY KEY,
                    result_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS missions (
                    mission_id TEXT PRIMARY KEY,
                    objective TEXT NOT NULL,
                    origin_station TEXT NOT NULL,
                    destination_station TEXT NOT NULL,
                    status TEXT NOT NULL,
                    priority TEXT NOT NULL,
                    required_sku TEXT,
                    required_qty INTEGER NOT NULL DEFAULT 0,
                    execute_transfer INTEGER NOT NULL DEFAULT 0,
                    is_emergency INTEGER NOT NULL DEFAULT 0,
                    incident_type TEXT NOT NULL DEFAULT 'LOGISTICS_RESUPPLY',
                    revision_count INTEGER NOT NULL DEFAULT 0,
                    created_by TEXT NOT NULL,
                    report_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS mission_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL,
                    mission_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    timestamp TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS agent_findings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mission_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    agent_run_id TEXT NOT NULL,
                    agent_name TEXT NOT NULL,
                    finding_json TEXT NOT NULL,
                    timestamp TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tool_executions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tool_call_id TEXT NOT NULL,
                    mission_id TEXT NOT NULL,
                    agent_name TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    execution_json TEXT NOT NULL,
                    timestamp TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS approvals (
                    approval_id TEXT PRIMARY KEY,
                    mission_id TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    approval_json TEXT NOT NULL,
                    timestamp TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS users (
                    username TEXT PRIMARY KEY,
                    full_name TEXT NOT NULL,
                    role TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS fleet (
                    unit_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    vehicle_mode TEXT NOT NULL,
                    station_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    fuel_pct INTEGER NOT NULL DEFAULT 100,
                    payload_kg INTEGER NOT NULL DEFAULT 1000,
                    updated_at TEXT NOT NULL
                );
                """
            )
            if conn.execute("SELECT COUNT(*) FROM fleet").fetchone()[0] == 0:
                now_f = datetime.now(timezone.utc).isoformat()
                conn.executemany(
                    "INSERT INTO fleet (unit_id, name, vehicle_mode, station_id, status, fuel_pct, payload_kg, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        ("FLT-SNOWCAT-01", "Hagglunds Snowcat Alpha", "overland_tracked", "STN-BHARATI", "OPERATIONAL", 92, 1800, now_f),
                        ("FLT-HELO-SKUA", "Bell-412 Polar Helicopter", "air_helicopter", "VSL-POLARSTAR", "OPERATIONAL", 88, 1200, now_f),
                        ("FLT-OTTER-02", "DHC-6 Twin Otter Ski-Plane", "fixed_wing", "STN-MAITRI", "OPERATIONAL", 85, 1900, now_f),
                        ("FLT-C130-HEAVY", "LC-130H Hercules Skibird", "heavy_airlift", "STN-MCMURDO", "OPERATIONAL", 95, 18000, now_f),
                        ("FLT-POLARSTAR", "R/V Polar Star Icebreaker", "icebreaker_sea", "VSL-POLARSTAR", "OPERATIONAL", 90, 450000, now_f),
                    ],
                )
            cols = {r[1] for r in conn.execute("PRAGMA table_info(inventory)").fetchall()}
            if "expiry_date" not in cols:
                conn.execute("ALTER TABLE inventory ADD COLUMN expiry_date TEXT DEFAULT ''")
            if "daily_consumption" not in cols:
                conn.execute("ALTER TABLE inventory ADD COLUMN daily_consumption REAL DEFAULT 0.0")
            mcols = {r[1] for r in conn.execute("PRAGMA table_info(missions)").fetchall()}
            if "vehicle_mode" not in mcols:
                conn.execute("ALTER TABLE missions ADD COLUMN vehicle_mode TEXT DEFAULT ''")
            if "dry_run" not in mcols:
                conn.execute("ALTER TABLE missions ADD COLUMN dry_run INTEGER DEFAULT 0")
            # Backfill realistic burn rates for existing seeded items if unset
            burn_defaults = {
                "FUEL-JET-A1": (450.0, "2027-06-30"),
                "MED-TRAUMA-KIT": (0.5, "2027-03-15"),
                "RAT-HIGHCAL": (12.0, "2027-09-01"),
                "SAT-COMMS-RIG": (0.0, ""),
            }
            for sku, (burn, exp) in burn_defaults.items():
                conn.execute(
                    "UPDATE inventory SET daily_consumption = ?, expiry_date = CASE WHEN expiry_date = '' OR expiry_date IS NULL THEN ? ELSE expiry_date END WHERE sku = ? AND (daily_consumption IS NULL OR daily_consumption = 0)",
                    (burn, exp, sku),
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
            out = []
            for r in rows:
                d = dict(r)
                burn = float(d.get("daily_consumption") or 0.0)
                qty = float(d.get("quantity") or 0.0)
                if burn > 0:
                    days_rem = round(qty / burn, 1)
                    d["days_remaining"] = days_rem
                    d["projected_stockout"] = days_rem <= 14.0
                else:
                    d["days_remaining"] = None
                    d["projected_stockout"] = False
                out.append(d)
            return out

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

    def transfer_inventory(
        self,
        from_station: str,
        to_station: str,
        sku: str,
        quantity: int,
        action_id: str | None = None,
    ) -> dict[str, Any]:
        if quantity <= 0:
            raise ValueError("Transfer quantity must be positive.")
        if from_station == to_station:
            raise ValueError("Origin and destination stations must differ for transfer.")
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            if action_id:
                existing = conn.execute(
                    "SELECT result_json FROM idempotency_keys WHERE action_id = ?",
                    (action_id,),
                ).fetchone()
                if existing:
                    cached = json.loads(existing["result_json"])
                    cached["idempotent_replay"] = True
                    return cached

            src = conn.execute(
                "SELECT * FROM inventory WHERE station_id = ? AND sku = ?",
                (from_station, sku),
            ).fetchone()
            if not src or int(src["quantity"]) < quantity:
                avail = int(src["quantity"]) if src else 0
                raise ValueError(f"Insufficient {sku} at {from_station}: available={avail}, requested={quantity}")

            src_before = int(src["quantity"])
            conn.execute(
                "UPDATE inventory SET quantity = quantity - ?, updated_at = ? WHERE id = ?",
                (quantity, now, src["id"]),
            )
            dst = conn.execute(
                "SELECT * FROM inventory WHERE station_id = ? AND sku = ?",
                (to_station, sku),
            ).fetchone()
            dst_before = int(dst["quantity"]) if dst else 0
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
            result = {
                "sku": sku,
                "quantity": quantity,
                "from_station": from_station,
                "to_station": to_station,
                "from_before": src_before,
                "from_after": src_before - quantity,
                "to_before": dst_before,
                "to_after": dst_before + quantity,
                "timestamp": now,
                "idempotent_replay": False,
            }
            if action_id:
                conn.execute(
                    "INSERT INTO idempotency_keys (action_id, result_json, created_at) VALUES (?, ?, ?)",
                    (action_id, json.dumps(result), now),
                )
            return result

    def get_personnel(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM personnel ORDER BY id").fetchall()
            return [dict(r) for r in rows]

    def assign_personnel(self, person_id: str, station_id: str, status: str | None = None) -> dict[str, Any]:
        with self._connect() as conn:
            stn = conn.execute("SELECT id FROM stations WHERE id = ?", (station_id,)).fetchone()
            if not stn:
                raise ValueError(f"Unknown station: {station_id}")
            row = conn.execute("SELECT * FROM personnel WHERE id = ?", (person_id,)).fetchone()
            if not row:
                raise ValueError(f"Personnel {person_id} not found")
            new_status = (status or row["status"]).upper()
            conn.execute(
                "UPDATE personnel SET station_id = ?, status = ? WHERE id = ?",
                (station_id, new_status, person_id),
            )
            return dict(conn.execute("SELECT * FROM personnel WHERE id = ?", (person_id,)).fetchone())

    def get_fleet(self, station_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if station_id:
                rows = conn.execute("SELECT * FROM fleet WHERE station_id = ? ORDER BY unit_id", (station_id,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM fleet ORDER BY unit_id").fetchall()
            return [dict(r) for r in rows]

    def update_fleet_status(
        self,
        unit_id: str,
        status: str,
        station_id: str | None = None,
        fuel_pct: int | None = None,
    ) -> dict[str, Any]:
        valid = {"OPERATIONAL", "EN_ROUTE", "MAINTENANCE", "GROUNDED"}
        clean_status = status.strip().upper()
        if clean_status not in valid:
            raise ValueError(f"Invalid fleet status '{status}'. Must be one of {sorted(valid)}.")
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM fleet WHERE unit_id = ?", (unit_id,)).fetchone()
            if not row:
                raise ValueError(f"Fleet unit {unit_id} not found")
            new_stn = station_id or row["station_id"]
            if station_id:
                if not conn.execute("SELECT id FROM stations WHERE id = ?", (station_id,)).fetchone():
                    raise ValueError(f"Unknown station: {station_id}")
            new_fuel = max(0, min(100, int(fuel_pct if fuel_pct is not None else row["fuel_pct"])))
            conn.execute(
                "UPDATE fleet SET status = ?, station_id = ?, fuel_pct = ?, updated_at = ? WHERE unit_id = ?",
                (clean_status, new_stn, new_fuel, now, unit_id),
            )
            return dict(conn.execute("SELECT * FROM fleet WHERE unit_id = ?", (unit_id,)).fetchone())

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

    def update_expedition_status(self, expedition_id: str, status: str) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE expeditions SET status = ? WHERE id = ?", (status, expedition_id))

    def record_incident(
        self,
        incident_id: str,
        station_id: str,
        severity: str,
        incident_type: str,
        description: str,
        response_plan: str,
        status: str = "ACTIVE",
        action_id: str | None = None,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            if action_id:
                existing = conn.execute(
                    "SELECT result_json FROM idempotency_keys WHERE action_id = ?",
                    (f"INC:{action_id}",),
                ).fetchone()
                if existing:
                    cached = json.loads(existing["result_json"])
                    cached["idempotent_replay"] = True
                    return cached

            conn.execute(
                "INSERT INTO incidents (id, station_id, severity, incident_type, description, status, response_plan, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (incident_id, station_id, severity, incident_type, description, status, response_plan, now),
            )
            row = conn.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone()
            record = dict(row)
            if action_id:
                conn.execute(
                    "INSERT INTO idempotency_keys (action_id, result_json, created_at) VALUES (?, ?, ?)",
                    (f"INC:{action_id}", json.dumps(record), now),
                )
            return record

    def get_incidents(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM incidents ORDER BY created_at DESC LIMIT 25").fetchall()
            return [dict(r) for r in rows]

    def update_incident_status(self, incident_id: str, new_status: str, notes: str = "") -> dict[str, Any]:
        allowed = {"OPEN", "ACTIVE", "ACKNOWLEDGED", "RESPONDING", "RESOLVED"}
        st = new_status.strip().upper()
        if st not in allowed:
            raise ValueError(f"Invalid incident status '{new_status}'. Allowed: {sorted(allowed)}")
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone()
            if not row:
                raise ValueError(f"Incident {incident_id} not found")
            plan = row["response_plan"]
            if notes.strip():
                plan = f"{plan} | [{st}] {notes.strip()}"
            conn.execute("UPDATE incidents SET status = ?, response_plan = ? WHERE id = ?", (st, plan, incident_id))
            updated = conn.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone()
            return dict(updated)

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

    def reset_demo_state(self, actor: str = "commander") -> None:
        """Reset operational tables back to seeded demo data with low-stock alerts."""
        with self._connect() as conn:
            conn.executescript(
                """
                DELETE FROM inventory;
                DELETE FROM personnel;
                DELETE FROM expeditions;
                DELETE FROM incidents;
                DELETE FROM missions;
                DELETE FROM mission_events;
                DELETE FROM agent_findings;
                DELETE FROM tool_executions;
                DELETE FROM approvals;
                DELETE FROM idempotency_keys;
                DELETE FROM stations;
                """
            )
        self._seed_initial_data()
        self.append_audit(actor, "commander", "DEMO_RESET", "polaris_state.db", "SUCCESS", "Reset demo stations and low-stock items.")

    # ── Mission lifecycle persistence ─────────────────────────────

    def save_mission(self, mission_data: dict[str, Any], report_data: dict[str, Any] | None = None) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT mission_id FROM missions WHERE mission_id = ?",
                (mission_data["mission_id"],),
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE missions
                    SET status = ?, revision_count = ?, report_json = COALESCE(?, report_json), updated_at = ?
                    WHERE mission_id = ?
                    """,
                    (
                        mission_data["status"],
                        int(mission_data.get("revision_count", 0)),
                        json.dumps(report_data) if report_data is not None else None,
                        now,
                        mission_data["mission_id"],
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO missions (
                        mission_id, objective, origin_station, destination_station,
                        status, priority, required_sku, required_qty,
                        execute_transfer, is_emergency, incident_type, vehicle_mode, dry_run,
                        revision_count, created_by, report_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        mission_data["mission_id"],
                        mission_data["objective"],
                        mission_data["origin_station"],
                        mission_data["destination_station"],
                        mission_data["status"],
                        mission_data.get("priority", "ROUTINE"),
                        mission_data.get("required_sku"),
                        int(mission_data.get("required_qty", 0)),
                        1 if mission_data.get("execute_transfer") else 0,
                        1 if mission_data.get("is_emergency") else 0,
                        mission_data.get("incident_type", "LOGISTICS_RESUPPLY"),
                        mission_data.get("vehicle_mode") or "",
                        1 if mission_data.get("dry_run") else 0,
                        int(mission_data.get("revision_count", 0)),
                        mission_data["created_by"],
                        json.dumps(report_data) if report_data is not None else None,
                        mission_data.get("created_at", now),
                        now,
                    ),
                )

    def get_mission(self, mission_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM missions WHERE mission_id = ?", (mission_id,)).fetchone()
            if not row:
                return None
            item = dict(row)
            item["execute_transfer"] = bool(item["execute_transfer"])
            item["is_emergency"] = bool(item["is_emergency"])
            item["dry_run"] = bool(item.get("dry_run"))
            item["vehicle_mode"] = item.get("vehicle_mode") or None
            item["report"] = json.loads(item["report_json"]) if item.get("report_json") else None
            item.pop("report_json", None)
            return item

    def list_missions(
        self,
        limit: int = 50,
        status_filter: str | None = None,
        station: str | None = None,
        safety_verdict: str | None = None,
        q: str | None = None,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM missions WHERE 1=1"
        params: list[Any] = []
        if status_filter:
            query += " AND status = ?"
            params.append(status_filter.upper())
        if station:
            query += " AND (origin_station = ? OR destination_station = ?)"
            params.extend([station, station])
        if q:
            query += " AND (LOWER(mission_id) LIKE ? OR LOWER(objective) LIKE ?)"
            like = f"%{q.lower()}%"
            params.extend([like, like])
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                item = dict(r)
                item["execute_transfer"] = bool(item["execute_transfer"])
                item["is_emergency"] = bool(item["is_emergency"])
                item["report"] = json.loads(item["report_json"]) if item.get("report_json") else None
                item.pop("report_json", None)
                if safety_verdict:
                    rep_v = (item.get("report") or {}).get("safety_verdict", "")
                    if rep_v != safety_verdict.upper():
                        continue
                out.append(item)
            return out

    def append_mission_event(self, event_id: str, mission_id: str, event_type: str, payload: dict[str, Any], timestamp: str) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO mission_events (event_id, mission_id, event_type, payload_json, timestamp) VALUES (?, ?, ?, ?, ?)",
                (event_id, mission_id, event_type, json.dumps(payload), timestamp),
            )
            return int(cur.lastrowid or 0)

    def get_mission_events(self, mission_id: str, since_event_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            min_seq = 0
            if since_event_id:
                row = conn.execute(
                    "SELECT seq FROM mission_events WHERE mission_id = ? AND event_id = ?",
                    (mission_id, since_event_id),
                ).fetchone()
                if row:
                    min_seq = int(row["seq"])
            rows = conn.execute(
                "SELECT seq, event_id, mission_id, event_type, payload_json, timestamp FROM mission_events WHERE mission_id = ? AND seq > ? ORDER BY seq ASC",
                (mission_id, min_seq),
            ).fetchall()
            return [
                {
                    "seq": r["seq"],
                    "event_id": r["event_id"],
                    "mission_id": r["mission_id"],
                    "event_type": r["event_type"],
                    "payload": json.loads(r["payload_json"]),
                    "timestamp": r["timestamp"],
                }
                for r in rows
            ]

    def save_agent_finding(self, finding: dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO agent_findings (mission_id, task_id, agent_run_id, agent_name, finding_json, timestamp) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    finding["mission_id"],
                    finding["task_id"],
                    finding["agent_run_id"],
                    finding["agent_name"],
                    json.dumps(finding),
                    finding["timestamp"],
                ),
            )

    def get_mission_findings(self, mission_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT finding_json FROM agent_findings WHERE mission_id = ? ORDER BY id ASC",
                (mission_id,),
            ).fetchall()
            return [json.loads(r["finding_json"]) for r in rows]

    def save_tool_execution(self, execution: dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO tool_executions (tool_call_id, mission_id, agent_name, tool_name, execution_json, timestamp) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    execution["tool_call_id"],
                    execution["mission_id"],
                    execution["agent_name"],
                    execution["tool_name"],
                    json.dumps(execution),
                    execution["started_at"],
                ),
            )

    def get_mission_tool_executions(self, mission_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT execution_json FROM tool_executions WHERE mission_id = ? ORDER BY id ASC",
                (mission_id,),
            ).fetchall()
            return [json.loads(r["execution_json"]) for r in rows]

    def save_approval(self, approval: dict[str, Any]) -> None:
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT approval_id FROM approvals WHERE approval_id = ?",
                (approval["approval_id"],),
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE approvals SET status = ?, approval_json = ?, timestamp = ? WHERE approval_id = ?",
                    (approval["status"], json.dumps(approval), approval["timestamp"], approval["approval_id"]),
                )
            else:
                conn.execute(
                    "INSERT INTO approvals (approval_id, mission_id, action_type, status, approval_json, timestamp) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        approval["approval_id"],
                        approval["mission_id"],
                        approval["action_type"],
                        approval["status"],
                        json.dumps(approval),
                        approval["timestamp"],
                    ),
                )

    def get_mission_approvals(self, mission_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT approval_json FROM approvals WHERE mission_id = ? ORDER BY timestamp ASC",
                (mission_id,),
            ).fetchall()
            return [json.loads(r["approval_json"]) for r in rows]

    def claim_approval(self, approval_id: str, new_status: str = "EXECUTING") -> bool:
        """Atomically transition a PROPOSED approval to `new_status` to prevent concurrent double-execution."""
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE approvals SET status = ? WHERE approval_id = ? AND status = 'PROPOSED'",
                (new_status, approval_id),
            )
            return cur.rowcount == 1

    # ── User Management ───────────────────────────────────────────

    def _seed_default_users(self) -> None:
        from app.config import settings
        if not settings.demo_mode or settings.polaris_env == "production":
            return
        from app.core.security import hash_password

        defaults = [
            ("admin", "System Administrator", "admin", "polaris-adm-2026"),
            ("commander", "Sarvagya Singh (Expedition Commander)", "commander", "polaris-cmd-2026"),
            ("logistics", "A. Nair (Logistics Officer)", "logistics_officer", "polaris-log-2026"),
            ("researcher", "Dr. K. Verma (Field Researcher)", "field_researcher", "polaris-res-2026"),
            ("auditor", "M. Rao (Compliance Auditor)", "auditor", "polaris-aud-2026"),
        ]
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            for uname, full_name, role, raw_pw in defaults:
                exists = conn.execute("SELECT username FROM users WHERE username = ?", (uname,)).fetchone()
                if not exists:
                    conn.execute(
                        "INSERT INTO users (username, full_name, role, password_hash, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (uname, full_name, role, hash_password(raw_pw), "system", now),
                    )

    def get_user(self, username: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE username = ?", (username.strip().lower(),)).fetchone()
            return dict(row) if row else None

    def list_users(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT username, full_name, role, created_by, created_at FROM users ORDER BY created_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def create_user(
        self,
        username: str,
        full_name: str,
        role: str,
        password_hash: str,
        created_by: str,
    ) -> dict[str, Any]:
        uname = username.strip().lower()
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            exists = conn.execute("SELECT username FROM users WHERE username = ?", (uname,)).fetchone()
            if exists:
                raise ValueError(f"User '{uname}' already exists.")
            conn.execute(
                "INSERT INTO users (username, full_name, role, password_hash, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (uname, full_name, role, password_hash, created_by, now),
            )
            return {
                "username": uname,
                "full_name": full_name,
                "role": role,
                "created_by": created_by,
                "created_at": now,
            }

    def delete_user(self, username: str) -> bool:
        uname = username.strip().lower()
        if uname == "admin":
            raise ValueError("Cannot delete the primary admin account.")
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM users WHERE username = ?", (uname,))
            return cur.rowcount > 0


state_store = ExpeditionStateStore()
