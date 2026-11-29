"""Tests for hallucination detection and grounding validation."""

import unittest

from app.core.validation import validate_agent_output
from app.db.state_store import state_store


class TestValidation(unittest.TestCase):
    def test_valid_grounded_output(self) -> None:
        known = {s["id"] for s in state_store.get_stations()}
        inv = state_store.get_inventory()
        report = validate_agent_output(
            "Dispatch from STN-BHARATI to STN-DEPOT7 with 2000 liters FUEL-JET-A1.",
            known_station_ids=known,
            inventory_snapshot=inv,
            rag_citations=["[SOP-001]"],
        )
        self.assertTrue(report.is_grounded)
        self.assertEqual(report.warnings, [])
        self.assertEqual(report.verified_stations, ["STN-BHARATI", "STN-DEPOT7"])

    def test_hallucinated_station_flagged(self) -> None:
        known = {s["id"] for s in state_store.get_stations()}
        inv = state_store.get_inventory()
        report = validate_agent_output(
            "Deliver cargo to STN-FAKE99 immediately.",
            known_station_ids=known,
            inventory_snapshot=inv,
            rag_citations=[],
        )
        self.assertFalse(report.is_grounded)
        self.assertTrue(any("STN-FAKE99" in w for w in report.warnings))


if __name__ == "__main__":
    unittest.main()
