"""Regression tests for Phases 2 through 6 of the POLARIS upgrade roadmap."""

from __future__ import annotations

import os
import unittest

os.environ["POLARIS_OFFLINE_WEATHER"] = "1"

from fastapi.testclient import TestClient

from app.db.state_store import state_store
from app.main import app
from app.tools.inventory_tools import forecast_inventory_shortages
from app.tools.mapping_api import compute_optimal_route


class TestPhases2To6(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app)
        login = self.client.post(
            "/api/auth/login",
            json={"username": "commander", "password": "polaris-cmd-2026"},
        )
        self.assertEqual(login.status_code, 200)
        self.token = login.json()["access_token"]
        self.headers = {"Authorization": f"Bearer {self.token}"}

    def test_phase2_mission_filters_and_html_report(self) -> None:
        res = self.client.post(
            "/api/mission",
            headers=self.headers,
            json={
                "objective": "Verify route from Bharati to Maitri for phase2 report test.",
                "origin_station": "STN-BHARATI",
                "destination_station": "STN-MAITRI",
                "execute_transfer": False,
                "is_emergency": False,
            },
        )
        self.assertEqual(res.status_code, 200)
        mission_id = res.json()["mission_id"]

        filtered = self.client.get(
            "/api/missions",
            headers=self.headers,
            params={"q": "phase2 report test", "station": "STN-MAITRI"},
        )
        self.assertEqual(filtered.status_code, 200)
        ids = [m["mission_id"] for m in filtered.json()["missions"]]
        self.assertIn(mission_id, ids)

        html_res = self.client.get(f"/api/missions/{mission_id}/report.html", headers=self.headers)
        self.assertEqual(html_res.status_code, 200)
        self.assertIn("text/html", html_res.headers.get("content-type", ""))
        self.assertIn(mission_id, html_res.text)
        self.assertIn("Print / Save PDF", html_res.text)

    def test_phase2_incident_lifecycle_transitions(self) -> None:
        inc_res = self.client.post(
            "/api/incidents",
            headers=self.headers,
            json={
                "station_id": "STN-DEPOT7",
                "incident_type": "WHITEOUT_RESCUE",
                "severity": "HIGH",
                "description": "Phase 2 lifecycle test alert at Depot 7.",
            },
        )
        self.assertEqual(inc_res.status_code, 200)
        inc_body = inc_res.json()
        inc_id = inc_body["incident"]["id"]
        self.assertTrue(inc_id)

        for next_status in ("ACKNOWLEDGED", "RESPONDING", "RESOLVED"):
            patch_res = self.client.patch(
                f"/api/incidents/{inc_id}/status",
                headers=self.headers,
                json={"status": next_status, "notes": f"Transition to {next_status}"},
            )
            self.assertEqual(patch_res.status_code, 200)
            self.assertEqual(patch_res.json()["incident"]["status"], next_status)

    def test_phase5_vehicle_mode_and_72h_weather_and_stock_forecast(self) -> None:
        route = compute_optimal_route("STN-BHARATI", "STN-DEPOT7", vehicle_mode="air_helicopter")
        self.assertEqual(route["vehicle_mode"], "air_helicopter")
        self.assertGreater(route["estimated_hours"], 0)
        self.assertTrue(
            any("STN-DEPOT7" in r for r in route["mode_restrictions"]),
            f"Expected helipad restriction for STN-DEPOT7, got {route['mode_restrictions']}",
        )

        wx = self.client.get("/api/weather/STN-BHARATI?hours=72")
        self.assertEqual(wx.status_code, 200)
        wx_data = wx.json()
        self.assertEqual(wx_data["forecast_window_hours"], 72)
        self.assertGreaterEqual(len(wx_data["windows"]), 5)

        inv_res = self.client.get("/api/inventory", headers=self.headers)
        self.assertEqual(inv_res.status_code, 200)
        self.assertIn("shortage_forecast", inv_res.json())
        self.assertIsInstance(forecast_inventory_shortages(horizon_days=30), list)

    def test_phase6_digital_twin_and_transfer_simulation_and_dry_run(self) -> None:
        twin_res = self.client.get("/api/stations/STN-BHARATI/twin", headers=self.headers)
        self.assertEqual(twin_res.status_code, 200)
        twin = twin_res.json()
        self.assertEqual(twin["station"]["id"], "STN-BHARATI")
        self.assertIn("weather_forecast_72h", twin)
        self.assertIn("vehicle_profiles", twin)

        before_inv = state_store.get_inventory(station_id="STN-BHARATI")
        before_kit = next(i["quantity"] for i in before_inv if i["sku"] == "MED-TRAUMA-KIT")

        sim_res = self.client.post(
            "/api/simulate/transfer",
            headers=self.headers,
            json={
                "from_station": "STN-BHARATI",
                "to_station": "STN-DEPOT7",
                "sku": "MED-TRAUMA-KIT",
                "quantity": 2,
            },
        )
        self.assertEqual(sim_res.status_code, 200)
        sim = sim_res.json()
        self.assertTrue(sim["simulated"])
        self.assertEqual(sim["source_after"], before_kit - 2)

        after_inv = state_store.get_inventory(station_id="STN-BHARATI")
        after_kit = next(i["quantity"] for i in after_inv if i["sku"] == "MED-TRAUMA-KIT")
        self.assertEqual(after_kit, before_kit)

        dry_res = self.client.post(
            "/api/mission",
            headers=self.headers,
            json={
                "objective": "Dry-run simulation transfer from Bharati to Maitri.",
                "origin_station": "STN-BHARATI",
                "destination_station": "STN-MAITRI",
                "required_sku": "MED-TRAUMA-KIT",
                "required_qty": 1,
                "execute_transfer": True,
                "dry_run": True,
            },
        )
        self.assertEqual(dry_res.status_code, 200)
        dry_data = dry_res.json()
        self.assertTrue(dry_data["dry_run"])
        self.assertEqual(dry_data["approvals"], [])
        self.assertEqual(state_store.get_mission_approvals(dry_data["mission_id"]), [])
