"""Unit & integration tests for the expanded 18+ POLARIS tool layer."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest

os.environ["POLARIS_OFFLINE_WEATHER"] = "1"

from app.db.state_store import ExpeditionStateStore
from app.domain.models import DataSourceType, SafetyVerdict
from app.tools import mapping_api
from app.tools.emergency_tools import check_response_resources, classify_incident, find_nearest_response_hub
from app.tools.inventory_tools import calculate_resupply, list_low_stock, propose_transfer
from app.tools.safety_tools import validate_fuel_margin, validate_plan, validate_route_risk


class TestExpandedTools(unittest.TestCase):
    def test_geospatial_and_alternative_routes(self) -> None:
        details = mapping_api.get_station_details("STN-BHARATI")
        self.assertTrue(details["helipad_ready"])
        conn = mapping_api.validate_route_connectivity("STN-BHARATI", "STN-MAITRI")
        self.assertTrue(conn["connected"])
        alts = mapping_api.find_alternative_routes("STN-BHARATI", "STN-MAITRI", k=3)
        self.assertGreaterEqual(len(alts), 2)
        fuel = mapping_api.estimate_distance_and_fuel("STN-BHARATI", "STN-DEPOT7")
        self.assertGreater(fuel["total_required_fuel_liters"], fuel["base_fuel_liters"])

    def test_weather_fallback_and_route_risk_scoring(self) -> None:
        w = asyncio.run(mapping_api.fetch_polar_weather("STN-DEPOT7"))
        self.assertEqual(w["source_type"], DataSourceType.FALLBACK.value)
        self.assertIn("observed_at", w)
        fc = asyncio.run(mapping_api.get_forecast("STN-BHARATI"))
        self.assertEqual(len(fc["windows"]), 3)
        route = mapping_api.compute_optimal_route("STN-BHARATI", "STN-DEPOT7")
        risk = mapping_api.score_route_weather_risk(route, {"STN-DEPOT7": w})
        self.assertEqual(risk["overall_condition"], "SEVERE_WHITEOUT")
        self.assertGreaterEqual(len(risk["affected_legs"]), 1)

    def test_inventory_resupply_proposal_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = ExpeditionStateStore(db_path=f"{tmpdir}/idem.db")
            low = store.get_inventory(low_stock_only=True)
            self.assertGreaterEqual(len(low), 1)
            resupply = calculate_resupply("STN-DEPOT7", "RAT-HIGHCAL", 10)
            self.assertIn("feasible", resupply)
            proposal = propose_transfer("STN-BHARATI", "STN-DEPOT7", "RAT-HIGHCAL", 5)
            self.assertEqual(proposal["status"], "PROPOSED")
            self.assertEqual(proposal["from_after"], proposal["from_before"] - 5)

            first = store.transfer_inventory("STN-BHARATI", "STN-DEPOT7", "RAT-HIGHCAL", 5, action_id="ACT-001")
            second = store.transfer_inventory("STN-BHARATI", "STN-DEPOT7", "RAT-HIGHCAL", 5, action_id="ACT-001")
            self.assertFalse(first["idempotent_replay"])
            self.assertTrue(second["idempotent_replay"])
            self.assertEqual(first["from_after"], second["from_after"])

    def test_emergency_and_safety_verdicts(self) -> None:
        cls_res = classify_incident("MEDEVAC", "Severe hypothermia at Depot 7", "SEVERE_WHITEOUT")
        self.assertEqual(cls_res["severity"], "CRITICAL")
        hub = find_nearest_response_hub("STN-DEPOT7")
        self.assertIn("hub_id", hub)
        res = check_response_resources(hub["hub_id"], is_emergency=True)
        self.assertTrue(res["ready_for_dispatch"])

        route = mapping_api.compute_optimal_route("STN-BHARATI", "STN-DEPOT7")
        alts = mapping_api.find_alternative_routes("STN-BHARATI", "STN-DEPOT7", k=2)
        severe_risk = {"overall_condition": "SEVERE_WHITEOUT", "max_wind_kmh": 52.0, "affected_legs": [{"from": "STN-BHARATI", "to": "STN-DEPOT7"}]}
        r_check = validate_route_risk(route, severe_risk)
        self.assertFalse(r_check["passed"])
        f_check = validate_fuel_margin(route, "STN-BHARATI")
        self.assertTrue(f_check["passed"])

        # First pass with alternative available -> NEEDS_REVISION
        verdict_rev = validate_plan("Resupply Depot 7", route, severe_risk, {}, "STN-BHARATI", alternative_routes=alts, has_revised=False)
        self.assertEqual(verdict_rev["verdict"], SafetyVerdict.NEEDS_REVISION.value)

        # Already revised and still severe -> BLOCKED
        verdict_blk = validate_plan("Resupply Depot 7", route, severe_risk, {}, "STN-BHARATI", alternative_routes=alts, has_revised=True)
        self.assertEqual(verdict_blk["verdict"], SafetyVerdict.BLOCKED.value)


if __name__ == "__main__":
    unittest.main()
