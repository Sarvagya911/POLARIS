"""Tests for polar mapping, SQLite shared state, and RAG retriever."""

import tempfile
import unittest
from pathlib import Path

from app.db.state_store import ExpeditionStateStore
from app.rag.retriever import rag_retriever
from app.tools.mapping_api import compute_optimal_route, haversine_km


class TestToolsAndRAG(unittest.TestCase):
    def test_haversine_and_route(self) -> None:
        dist = haversine_km(-69.407, 76.187, -71.200, 69.500)
        self.assertGreater(dist, 200.0)
        route = compute_optimal_route("STN-BHARATI", "STN-DEPOT7")
        self.assertEqual(route["waypoints"][0], "STN-BHARATI")
        self.assertEqual(route["waypoints"][-1], "STN-DEPOT7")
        self.assertGreater(route["estimated_fuel_liters"], 0)

    def test_rag_citations(self) -> None:
        hits = rag_retriever.retrieve("Jet-A1 fuel reserve sortie helipad", top_k=2)
        self.assertEqual(len(hits), 2)
        self.assertTrue(any(h.doc_id in {"SOP-001", "SOP-005"} for h in hits))

    def test_state_store_transfer_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ExpeditionStateStore(db_path=str(Path(tmp) / "test.db"))
            before_src = store.get_inventory("STN-BHARATI")[0]["quantity"]
            res = store.transfer_inventory("STN-BHARATI", "STN-DEPOT7", "FUEL-JET-A1", 2000)
            self.assertEqual(res["quantity"], 2000)
            after_src = store.get_inventory("STN-BHARATI")[0]["quantity"]
            self.assertEqual(after_src, before_src - 2000)


if __name__ == "__main__":
    unittest.main()
