"""Phase 8 regression tests: security, DEMO_MODE, mission isolation, multi-approval concurrency, real forecast, and vehicle routing."""

from __future__ import annotations

import asyncio
import concurrent.futures
import os
import unittest
from unittest.mock import AsyncMock, patch

os.environ["POLARIS_OFFLINE_WEATHER"] = "1"

from fastapi.testclient import TestClient

from app.config import Settings, settings
from app.core.security import authenticate_user
from app.db.state_store import state_store
from app.domain.models import ApprovalRecord, ApprovalStatus
from app.main import app
from app.tools.mapping_api import compute_optimal_route, find_alternative_routes, get_forecast


class TestPhase8SecurityAndReliability(unittest.TestCase):
    def setUp(self) -> None:
        state_store.reset_demo_state(actor="test")
        self.client = TestClient(app)
        self.cmd_headers = self._login("commander", "polaris-cmd-2026")
        self.log_headers = self._login("logistics", "polaris-log-2026")
        self.aud_headers = self._login("auditor", "polaris-aud-2026")

    def tearDown(self) -> None:
        state_store.reset_demo_state(actor="test")

    def _login(self, username: str, password: str) -> dict[str, str]:
        res = self.client.post("/api/auth/login", json={"username": username, "password": password})
        self.assertEqual(res.status_code, 200)
        return {"Authorization": f"Bearer {res.json()['access_token']}"}

    def test_production_fails_closed_on_demo_mode_or_weak_secret(self) -> None:
        with self.assertRaises(RuntimeError):
            Settings(polaris_env="production", secret_key="polaris-dev-secret-2026", demo_mode=False).validate_production_secrets()
        with self.assertRaises(RuntimeError):
            Settings(polaris_env="production", secret_key="a-very-strong-production-secret-2026-key", demo_mode=True).validate_production_secrets()
        Settings(polaris_env="production", secret_key="a-very-strong-production-secret-2026-key", demo_mode=False).validate_production_secrets()

    def test_demo_login_disabled_when_demo_mode_false(self) -> None:
        orig_demo = settings.demo_mode
        try:
            settings.demo_mode = False
            health = self.client.get("/api/health").json()
            self.assertFalse(health["demo_mode"])
            resp = self.client.post("/api/auth/demo-login", json={"username": "commander"})
            self.assertEqual(resp.status_code, 403)
            # In-memory DEMO_USERS fallback must not authenticate when demo_mode is False
            self.assertIsNone(authenticate_user("nonexistent_demo", "wrong"))
        finally:
            settings.demo_mode = orig_demo

    def test_mission_isolation_by_ownership_and_role(self) -> None:
        res = self.client.post(
            "/api/mission",
            headers=self.cmd_headers,
            json={
                "objective": "Commander confidential supply run Bharati to Maitri.",
                "origin_station": "STN-BHARATI",
                "destination_station": "STN-MAITRI",
            },
        )
        self.assertEqual(res.status_code, 200)
        mid = res.json()["mission_id"]

        # Logistics officer cannot read commander's mission details, report, or events
        self.assertEqual(self.client.get(f"/api/missions/{mid}", headers=self.log_headers).status_code, 403)
        self.assertEqual(self.client.get(f"/api/missions/{mid}/report.html", headers=self.log_headers).status_code, 403)
        self.assertEqual(self.client.get(f"/api/missions/{mid}/events", headers=self.log_headers).status_code, 403)
        log_list = self.client.get("/api/missions", headers=self.log_headers).json()["missions"]
        self.assertNotIn(mid, [m["mission_id"] for m in log_list])

        # Auditor has explicit broad read access
        self.assertEqual(self.client.get(f"/api/missions/{mid}", headers=self.aud_headers).status_code, 200)
        self.assertEqual(self.client.get(f"/api/missions/{mid}/report.html", headers=self.aud_headers).status_code, 200)

    def test_missing_payload_hash_fails_closed(self) -> None:
        res = self.client.post(
            "/api/mission",
            headers=self.cmd_headers,
            json={
                "objective": "Send 1 trauma kit from Bharati to Maitri.",
                "origin_station": "STN-BHARATI",
                "destination_station": "STN-MAITRI",
                "required_sku": "MED-TRAUMA-KIT",
                "required_qty": 1,
                "execute_transfer": True,
            },
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        mid = data["mission_id"]
        apr_dict = data["approvals"][0]
        apr_dict["payload_hash"] = ""
        state_store.save_approval(apr_dict)

        apr_res = self.client.post(
            f"/api/missions/{mid}/approve",
            headers=self.cmd_headers,
            json={"approval_id": apr_dict["approval_id"]},
        )
        self.assertEqual(apr_res.status_code, 403)

    def test_multiple_approvals_and_mixed_decisions(self) -> None:
        # Both execute_transfer=True and is_emergency=True generate 2 independent approvals
        res = self.client.post(
            "/api/mission",
            headers=self.cmd_headers,
            json={
                "objective": "Emergency transfer of 1 trauma kit from Bharati to Maitri.",
                "origin_station": "STN-BHARATI",
                "destination_station": "STN-MAITRI",
                "required_sku": "MED-TRAUMA-KIT",
                "required_qty": 1,
                "execute_transfer": True,
                "is_emergency": True,
                "incident_type": "MEDICAL_EVACUATION",
            },
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        mid = data["mission_id"]
        approvals = data["approvals"]
        self.assertEqual(len(approvals), 2)

        # Approve first action -> mission must stay EXECUTING (not COMPLETED!)
        r1 = self.client.post(
            f"/api/missions/{mid}/approve",
            headers=self.cmd_headers,
            json={"approval_id": approvals[0]["approval_id"]},
        )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.json()["status"], "EXECUTING")

        # Reject second action -> mission now reaches COMPLETED
        r2 = self.client.post(
            f"/api/missions/{mid}/reject",
            headers=self.cmd_headers,
            json={"approval_id": approvals[1]["approval_id"], "reason": "Handled locally"},
        )
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["status"], "COMPLETED")

    def test_concurrent_approval_cannot_double_execute(self) -> None:
        res = self.client.post(
            "/api/mission",
            headers=self.cmd_headers,
            json={
                "objective": "Concurrency test transfer 1 trauma kit Bharati to Maitri.",
                "origin_station": "STN-BHARATI",
                "destination_station": "STN-MAITRI",
                "required_sku": "MED-TRAUMA-KIT",
                "required_qty": 1,
                "execute_transfer": True,
            },
        )
        self.assertEqual(res.status_code, 200)
        mid = res.json()["mission_id"]
        apr = res.json()["approvals"][0]
        aid = apr["approval_id"]
        from_stn = apr["action_payload"]["from_station"]
        before_inv = state_store.get_inventory(station_id=from_stn)
        before_qty = next(i["quantity"] for i in before_inv if i["sku"] == "MED-TRAUMA-KIT")

        def _do_approve() -> int:
            r = self.client.post(
                f"/api/missions/{mid}/approve",
                headers=self.cmd_headers,
                json={"approval_id": aid},
            )
            return r.status_code

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(lambda _: _do_approve(), range(2)))

        self.assertEqual(sorted(statuses), [200, 400])
        after_inv = state_store.get_inventory(station_id=from_stn)
        after_qty = next(i["quantity"] for i in after_inv if i["sku"] == "MED-TRAUMA-KIT")
        self.assertEqual(after_qty, before_qty - 1)

    def test_real_open_meteo_hourly_forecast_and_incomplete_fallback(self) -> None:
        class _FakeResp:
            def __init__(self, payload: dict) -> None:
                self._payload = payload

            def raise_for_status(self) -> None:
                return None

            def json(self) -> dict:
                return self._payload

        hourly_ok = {
            "hourly": {
                "wind_speed_10m": [20.0 + (i % 10) for i in range(72)],
                "temperature_2m": [-15.0 for _ in range(72)],
            }
        }
        prev = os.environ.get("POLARIS_OFFLINE_WEATHER")
        os.environ["POLARIS_OFFLINE_WEATHER"] = "0"
        try:
            with patch("app.tools.mapping_api.httpx.AsyncClient.get", new=AsyncMock(return_value=_FakeResp(hourly_ok))):
                live_fx = asyncio.run(get_forecast("STN-BHARATI", hours=72))
            self.assertEqual(live_fx["source"], "open-meteo-hourly-live")
            self.assertEqual(live_fx["source_type"], "LIVE")
            self.assertFalse(live_fx["is_stale"])
            self.assertEqual(len(live_fx["windows"]), 5)

            # Incomplete response must fall back explicitly and never claim LIVE
            with patch("app.tools.mapping_api.httpx.AsyncClient.get", new=AsyncMock(return_value=_FakeResp({"hourly": {"wind_speed_10m": [10.0]}}))):
                fb_fx = asyncio.run(get_forecast("STN-BHARATI", hours=72))
            self.assertEqual(fb_fx["source_type"], "FALLBACK")
            self.assertTrue(fb_fx["is_stale"])
            self.assertIn("FALLBACK", fb_fx["freshness_warning"])
        finally:
            if prev is not None:
                os.environ["POLARIS_OFFLINE_WEATHER"] = prev

    def test_vehicle_constraints_exclude_infeasible_corridors(self) -> None:
        with self.assertRaises(ValueError):
            compute_optimal_route("STN-BHARATI", "STN-DEPOT7", vehicle_mode="icebreaker_sea")
        alts = find_alternative_routes("STN-BHARATI", "STN-DEPOT7", vehicle_mode="air_helicopter")
        self.assertEqual(alts, [])
        sea_route = compute_optimal_route("VSL-POLARSTAR", "STN-MCMURDO", vehicle_mode="icebreaker_sea")
        self.assertEqual(sea_route["waypoints"], ["VSL-POLARSTAR", "STN-MCMURDO"])

    def test_space_weather_fleet_crew_and_audit_csv(self) -> None:
        swx = self.client.get("/api/space-weather")
        self.assertEqual(swx.status_code, 200)
        self.assertIn("kp_index", swx.json())
        self.assertIn("hf_comms_risk", swx.json())

        fleet = self.client.get("/api/fleet", headers=self.cmd_headers)
        self.assertEqual(fleet.status_code, 200)
        self.assertGreaterEqual(len(fleet.json()["fleet"]), 5)
        unit_id = fleet.json()["fleet"][0]["unit_id"]
        upd = self.client.patch(
            f"/api/fleet/{unit_id}/status",
            headers=self.cmd_headers,
            json={"status": "MAINTENANCE"},
        )
        self.assertEqual(upd.status_code, 200)
        self.assertEqual(upd.json()["unit"]["status"], "MAINTENANCE")
        self.client.patch(f"/api/fleet/{unit_id}/status", headers=self.cmd_headers, json={"status": "OPERATIONAL"})

        crew = self.client.get("/api/personnel", headers=self.cmd_headers)
        self.assertEqual(crew.status_code, 200)
        pid = crew.json()["personnel"][0]["id"]
        asn = self.client.patch(
            f"/api/personnel/{pid}/assign",
            headers=self.cmd_headers,
            json={"station_id": "STN-MAITRI"},
        )
        self.assertEqual(asn.status_code, 200)
        self.assertEqual(asn.json()["person"]["station_id"], "STN-MAITRI")

        # Audit CSV export allowed for auditor/commander, denied for logistics
        self.assertEqual(self.client.get("/api/audit/export.csv", headers=self.log_headers).status_code, 403)
        csv_res = self.client.get("/api/audit/export.csv", headers=self.aud_headers)
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn("text/csv", csv_res.headers.get("content-type", ""))
        self.assertIn("actor,role,action", csv_res.text)
