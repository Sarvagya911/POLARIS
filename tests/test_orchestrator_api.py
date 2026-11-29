"""Integration tests for FastAPI endpoints, RBAC enforcement, and multi-agent orchestration."""

import os
import unittest

os.environ.setdefault("POLARIS_OFFLINE_WEATHER", "1")

from fastapi.testclient import TestClient

from app.main import app


class TestOrchestratorAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(app)

    def _login(self, username: str, password: str) -> str:
        resp = self.client.post("/api/auth/login", json={"username": username, "password": password})
        self.assertEqual(resp.status_code, 200)
        return resp.json()["access_token"]

    def test_health_and_unauthenticated_blocked(self) -> None:
        health = self.client.get("/api/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json()["service"], "POLARIS")

        unauth = self.client.get("/api/state")
        self.assertEqual(unauth.status_code, 401)

    def test_commander_mission_end_to_end(self) -> None:
        token = self._login("commander", "polaris-cmd-2026")
        headers = {"Authorization": f"Bearer {token}"}

        resp = self.client.post(
            "/api/mission",
            headers=headers,
            json={
                "objective": "Plan resupply of 2 MED-TRAUMA-KIT units to STN-DEPOT7.",
                "origin_station": "STN-BHARATI",
                "destination_station": "STN-DEPOT7",
                "required_sku": "MED-TRAUMA-KIT",
                "required_qty": 2,
                "execute_transfer": False,
                "is_emergency": False,
            },
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["validation"]["is_grounded"])
        self.assertEqual(data["llm_calls_count"], 6)
        self.assertEqual(len(data["agents_breakdown"]), 5)
        self.assertGreaterEqual(len(data["agent_transcript"]), 1)
        self.assertGreater(len(data["citations"]), 0)

        tel = self.client.get("/api/telemetry", headers=headers)
        self.assertEqual(tel.status_code, 200)
        self.assertGreaterEqual(tel.json()["total_missions"], 1)

        audit = self.client.get("/api/audit", headers=headers)
        self.assertEqual(audit.status_code, 200)
        self.assertGreater(len(audit.json()["logs"]), 0)

    def test_researcher_cannot_write_inventory(self) -> None:
        token = self._login("researcher", "polaris-res-2026")
        headers = {"Authorization": f"Bearer {token}"}
        resp = self.client.post(
            "/api/mission",
            headers=headers,
            json={
                "objective": "Attempt unauthorized transfer",
                "origin_station": "STN-BHARATI",
                "destination_station": "STN-DEPOT7",
                "required_sku": "FUEL-JET-A1",
                "required_qty": 1000,
                "execute_transfer": True,
            },
        )
        self.assertEqual(resp.status_code, 403)


if __name__ == "__main__":
    unittest.main()
