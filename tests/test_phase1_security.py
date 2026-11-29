"""Phase 1 regression tests: approval bypasses, payload immutability, WS auth, and production secrets."""

from __future__ import annotations

import json
import os
import unittest

os.environ["POLARIS_OFFLINE_WEATHER"] = "1"

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.config import Settings
from app.db.state_store import state_store
from app.main import app


class TestPhase1Security(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app)
        login = self.client.post(
            "/api/auth/login",
            json={"username": "commander", "password": "polaris-cmd-2026"},
        )
        self.assertEqual(login.status_code, 200)
        self.token = login.json()["access_token"]
        self.headers = {"Authorization": f"Bearer {self.token}"}

    def test_legacy_mission_no_longer_auto_approves(self) -> None:
        resp = self.client.post(
            "/api/mission",
            headers=self.headers,
            json={
                "objective": "Send 1 trauma kit from Bharati to Maitri.",
                "origin_station": "STN-BHARATI",
                "destination_station": "STN-MAITRI",
                "required_sku": "MED-TRAUMA-KIT",
                "required_qty": 1,
                "execute_transfer": True,
                "is_emergency": False,
            },
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "AWAITING_APPROVAL")
        self.assertEqual(data["approvals"][0]["status"], "PROPOSED")

    def test_direct_inventory_transfer_without_approval_blocked(self) -> None:
        resp = self.client.post(
            "/api/inventory/transfer",
            headers=self.headers,
            json={
                "from_station": "STN-BHARATI",
                "to_station": "STN-MAITRI",
                "sku": "MED-TRAUMA-KIT",
                "quantity": 1,
            },
        )
        self.assertEqual(resp.status_code, 403)

    def test_rejected_and_executed_approvals_cannot_be_replayed(self) -> None:
        created = self.client.post(
            "/api/missions",
            headers=self.headers,
            json={
                "objective": "Send 1 trauma kit to Maitri.",
                "origin_station": "STN-BHARATI",
                "destination_station": "STN-MAITRI",
                "required_sku": "MED-TRAUMA-KIT",
                "required_qty": 1,
            },
        ).json()
        mid = created["mission_id"]
        run_res = self.client.post(f"/api/missions/{mid}/run", headers=self.headers).json()
        apr_id = run_res["approvals"][0]["approval_id"]

        # Reject once
        rej = self.client.post(
            f"/api/missions/{mid}/reject",
            headers=self.headers,
            json={"approval_id": apr_id, "reason": "Not needed"},
        )
        self.assertEqual(rej.status_code, 200)

        # Attempting to approve after rejection must fail
        reapprove = self.client.post(
            f"/api/missions/{mid}/approve",
            headers=self.headers,
            json={"approval_id": apr_id},
        )
        self.assertIn(reapprove.status_code, (400, 403))

    def test_tampered_approval_payload_rejected(self) -> None:
        created = self.client.post(
            "/api/missions",
            headers=self.headers,
            json={
                "objective": "Send 1 trauma kit to Maitri.",
                "origin_station": "STN-BHARATI",
                "destination_station": "STN-MAITRI",
                "required_sku": "MED-TRAUMA-KIT",
                "required_qty": 1,
            },
        ).json()
        mid = created["mission_id"]
        run_res = self.client.post(f"/api/missions/{mid}/run", headers=self.headers).json()
        apr = run_res["approvals"][0]
        # Tamper quantity in DB directly without updating payload_hash
        apr["action_payload"]["quantity"] = 99
        state_store.save_approval(apr)

        res = self.client.post(
            f"/api/missions/{mid}/approve",
            headers=self.headers,
            json={"approval_id": apr["approval_id"]},
        )
        self.assertEqual(res.status_code, 403)

    def test_websocket_requires_authentication(self) -> None:
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect("/ws/events") as ws:
                ws.receive_json()

        with self.client.websocket_connect(f"/ws/events?token={self.token}") as ws:
            msg = ws.receive_json()
            self.assertEqual(msg["event"], "connected")

    def test_production_secret_validation_fails_on_weak_default(self) -> None:
        cfg = Settings(polaris_env="production", secret_key="polaris-dev-secret-2026")
        with self.assertRaises(RuntimeError):
            cfg.validate_production_secrets()


if __name__ == "__main__":
    unittest.main()
