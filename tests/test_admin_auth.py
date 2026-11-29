"""Integration tests for real RBAC login across all classes and Admin AI user generation."""

from __future__ import annotations

import os
import unittest

os.environ["POLARIS_OFFLINE_WEATHER"] = "1"

from fastapi.testclient import TestClient

from app.main import app


class TestAdminAndAuth(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app)

    def test_all_five_classes_can_login(self) -> None:
        creds = [
            ("admin", "polaris-adm-2026", "admin"),
            ("commander", "polaris-cmd-2026", "commander"),
            ("logistics", "polaris-log-2026", "logistics_officer"),
            ("researcher", "polaris-res-2026", "field_researcher"),
            ("auditor", "polaris-aud-2026", "auditor"),
        ]
        for uname, pw, expected_role in creds:
            resp = self.client.post("/api/auth/login", json={"username": uname, "password": pw})
            self.assertEqual(resp.status_code, 200, f"Login failed for {uname}")
            self.assertEqual(resp.json()["role"], expected_role)

    def test_non_admin_blocked_from_user_management(self) -> None:
        cmd = self.client.post("/api/auth/login", json={"username": "commander", "password": "polaris-cmd-2026"}).json()
        headers = {"Authorization": f"Bearer {cmd['access_token']}"}
        resp = self.client.post("/api/admin/users/generate", headers=headers, json={"role": "auditor"})
        self.assertEqual(resp.status_code, 403)

    def test_admin_ai_generates_user_and_user_can_login(self) -> None:
        adm = self.client.post("/api/auth/login", json={"username": "admin", "password": "polaris-adm-2026"}).json()
        headers = {"Authorization": f"Bearer {adm['access_token']}"}

        gen = self.client.post(
            "/api/admin/users/generate",
            headers=headers,
            json={"role": "logistics_officer"},
        )
        self.assertEqual(gen.status_code, 200)
        created = gen.json()
        self.assertTrue(len(created["username"]) >= 5)
        self.assertEqual(len(created["password"]), 14)
        self.assertEqual(created["role"], "logistics_officer")

        # Newly generated user can immediately authenticate
        login_new = self.client.post(
            "/api/auth/login",
            json={"username": created["username"], "password": created["password"]},
        )
        self.assertEqual(login_new.status_code, 200)
        self.assertEqual(login_new.json()["role"], "logistics_officer")

        # Clean up generated user
        del_resp = self.client.delete(f"/api/admin/users/{created['username']}", headers=headers)
        self.assertEqual(del_resp.status_code, 200)

    def test_admin_manual_create_user_and_login(self) -> None:
        adm = self.client.post("/api/auth/login", json={"username": "admin", "password": "polaris-adm-2026"}).json()
        headers = {"Authorization": f"Bearer {adm['access_token']}"}
        resp = self.client.post(
            "/api/admin/users",
            headers=headers,
            json={"username": "custom-op1", "password": "SecretPass123", "role": "field_researcher", "full_name": "Custom Researcher"},
        )
        self.assertEqual(resp.status_code, 200)
        login_res = self.client.post("/api/auth/login", json={"username": "custom-op1", "password": "SecretPass123"})
        self.assertEqual(login_res.status_code, 200)
        self.assertEqual(login_res.json()["role"], "field_researcher")
        self.client.delete("/api/admin/users/custom-op1", headers=headers)


if __name__ == "__main__":
    unittest.main()
