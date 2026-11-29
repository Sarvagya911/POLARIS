"""Unit tests for the 5 specialist agents and tool allowlist enforcement."""

from __future__ import annotations

import asyncio
import os
import unittest

os.environ["POLARIS_OFFLINE_WEATHER"] = "1"

from app.agents.specialized_agents import (
    EmergencyCoordinatorAgent,
    ExpeditionPlannerAgent,
    InventoryAgent,
    SafetyComplianceAgent,
    WeatherRiskAgent,
)
from app.domain.models import AgentStatus, SafetyVerdict


class TestFiveSpecialistAgents(unittest.TestCase):
    def test_tool_allowlist_enforced(self) -> None:
        weather_agent = WeatherRiskAgent()
        with self.assertRaises(PermissionError):
            asyncio.run(
                weather_agent.invoke_tool("EXP-1", "execute_stock_transfer", lambda: None)
            )

    def test_all_five_agents_produce_typed_findings(self) -> None:
        planner = ExpeditionPlannerAgent()
        weather = WeatherRiskAgent()
        inventory = InventoryAgent()
        emergency = EmergencyCoordinatorAgent()
        safety = SafetyComplianceAgent()

        p_f = asyncio.run(planner.assess("EXP-A", "T1", "STN-BHARATI", "STN-MAITRI", "Send medical kits"))
        self.assertEqual(p_f.status, AgentStatus.DONE)
        w_f = asyncio.run(weather.assess("EXP-A", "T2", p_f.structured_data["route"], "STN-MAITRI"))
        self.assertEqual(w_f.status, AgentStatus.DONE)
        i_f = asyncio.run(inventory.assess("EXP-A", "T3", "STN-MAITRI", "MED-TRAUMA-KIT", 3))
        self.assertEqual(i_f.status, AgentStatus.DONE)
        e_f = asyncio.run(emergency.assess("EXP-A", "T4", "STN-MAITRI", "Send medical kits", w_f.structured_data["destination_weather"], is_emergency=False))
        self.assertEqual(e_f.status, AgentStatus.DONE)
        self.assertFalse(e_f.structured_data["applicable"])

        s_f = asyncio.run(safety.review("EXP-A", "T5", "Send medical kits", "STN-BHARATI", p_f, w_f, i_f))
        self.assertEqual(s_f.structured_data["verdict"], SafetyVerdict.PASS.value)


if __name__ == "__main__":
    unittest.main()
