"""End-to-end tests for Scenario A (resupply + approval), B (weather revision/block), and C (emergency rescue)."""

from __future__ import annotations

import os
import unittest

os.environ["POLARIS_OFFLINE_WEATHER"] = "1"

from fastapi.testclient import TestClient

from app.main import app


class TestScenariosE2E(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app)
        login = self.client.post(
            "/api/auth/login",
            json={"username": "commander", "password": "polaris-cmd-2026"},
        )
        self.assertEqual(login.status_code, 200)
        self.headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    def test_scenario_a_routine_medical_resupply_with_approval(self) -> None:
        # 1. Create mission (STN-BHARATI -> STN-MAITRI, 2 MED-TRAUMA-KIT)
        created = self.client.post(
            "/api/missions",
            headers=self.headers,
            json={
                "objective": "Resupply 2 medical trauma kits from Bharati to Maitri.",
                "origin_station": "STN-BHARATI",
                "destination_station": "STN-MAITRI",
                "required_sku": "MED-TRAUMA-KIT",
                "required_qty": 2,
            },
        )
        self.assertEqual(created.status_code, 200)
        mission_id = created.json()["mission_id"]

        # 2. Run 5-agent workflow (write is proposed, NOT executed yet)
        run_res = self.client.post(f"/api/missions/{mission_id}/run", headers=self.headers)
        self.assertEqual(run_res.status_code, 200)
        data = run_res.json()
        self.assertEqual(data["status"], "AWAITING_APPROVAL")
        self.assertEqual(data["safety_verdict"], "PASS")
        self.assertEqual(len(data["agents_breakdown"]), 5)
        self.assertFalse(data["emergency"]["applicable"])
        self.assertEqual(len(data["approvals"]), 1)
        apr_id = data["approvals"][0]["approval_id"]
        self.assertEqual(data["approvals"][0]["status"], "PROPOSED")

        # 3. Approve & execute transactionally
        apr_res = self.client.post(
            f"/api/missions/{mission_id}/approve",
            headers=self.headers,
            json={"approval_id": apr_id},
        )
        self.assertEqual(apr_res.status_code, 200)
        self.assertEqual(apr_res.json()["status"], "COMPLETED")
        self.assertEqual(apr_res.json()["approval"]["status"], "EXECUTED")

        # 4. Verify persistence across reload via GET /api/missions/{id}
        fetched = self.client.get(f"/api/missions/{mission_id}", headers=self.headers)
        self.assertEqual(fetched.status_code, 200)
        self.assertEqual(fetched.json()["mission"]["status"], "COMPLETED")
        self.assertGreaterEqual(len(fetched.json()["events"]), 1)

    def test_scenario_b_severe_weather_revision_and_safety_block(self) -> None:
        # Depot 7 offline weather returns SEVERE_WHITEOUT (48 km/h)
        created = self.client.post(
            "/api/missions",
            headers=self.headers,
            json={
                "objective": "Deliver rations to Depot 7 during severe weather.",
                "origin_station": "STN-BHARATI",
                "destination_station": "STN-DEPOT7",
                "required_sku": "RAT-HIGHCAL",
                "required_qty": 5,
            },
        )
        self.assertEqual(created.status_code, 200)
        mission_id = created.json()["mission_id"]

        run_res = self.client.post(f"/api/missions/{mission_id}/run", headers=self.headers)
        self.assertEqual(run_res.status_code, 200)
        data = run_res.json()
        self.assertGreaterEqual(data["revision_count"], 1)
        self.assertEqual(data["safety_verdict"], "BLOCKED")
        self.assertEqual(data["status"], "BLOCKED")
        self.assertEqual(len(data["approvals"]), 0)

        # Blocked mission cannot be approved
        blk_apr = self.client.post(
            f"/api/missions/{mission_id}/approve",
            headers=self.headers,
            json={},
        )
        self.assertEqual(blk_apr.status_code, 403)

    def test_scenario_c_emergency_rescue_simulated_and_approval_gated(self) -> None:
        inc = self.client.post(
            "/api/incidents",
            headers=self.headers,
            json={
                "station_id": "STN-MAITRI",
                "incident_type": "MEDEVAC",
                "severity": "HIGH",
                "description": "Field team member requires medical evacuation.",
            },
        )
        self.assertEqual(inc.status_code, 200)
        self.assertTrue(inc.json()["simulated"])

        created = self.client.post(
            "/api/missions",
            headers=self.headers,
            json={
                "objective": "Coordinate medevac support to Maitri.",
                "origin_station": "STN-BHARATI",
                "destination_station": "STN-MAITRI",
                "is_emergency": True,
                "incident_type": "MEDEVAC",
            },
        )
        self.assertEqual(created.status_code, 200)
        mission_id = created.json()["mission_id"]

        run_res = self.client.post(f"/api/missions/{mission_id}/run", headers=self.headers)
        self.assertEqual(run_res.status_code, 200)
        data = run_res.json()
        self.assertTrue(data["emergency"]["applicable"])
        self.assertTrue(data["emergency"]["simulated_dispatch"])
        self.assertEqual(data["status"], "AWAITING_APPROVAL")


if __name__ == "__main__":
    unittest.main()
