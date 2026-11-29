"""Unit tests for Phase 1 domain contracts and mission state transitions."""

from __future__ import annotations

import unittest

from app.domain.models import (
    AGENT_STATUS_LABELS,
    AgentFinding,
    AgentStatus,
    ApprovalRecord,
    ApprovalStatus,
    DataSourceType,
    Mission,
    MissionStatus,
    SafetyVerdict,
    can_transition,
)


class TestDomainContracts(unittest.TestCase):
    def test_valid_and_invalid_mission_transitions(self) -> None:
        self.assertTrue(can_transition(MissionStatus.DRAFT, MissionStatus.VALIDATING))
        self.assertTrue(can_transition(MissionStatus.SAFETY_REVIEW, MissionStatus.NEEDS_REVISION))
        self.assertTrue(can_transition(MissionStatus.SAFETY_REVIEW, MissionStatus.BLOCKED))
        self.assertTrue(can_transition(MissionStatus.AWAITING_APPROVAL, MissionStatus.EXECUTING))
        # Terminal states cannot transition further
        self.assertFalse(can_transition(MissionStatus.BLOCKED, MissionStatus.EXECUTING))
        self.assertFalse(can_transition(MissionStatus.COMPLETED, MissionStatus.ASSESSING))

    def test_agent_finding_and_labels(self) -> None:
        finding = AgentFinding(
            mission_id="EXP-TEST01",
            task_id="TSK-01",
            agent_run_id="RUN-01",
            agent_name="WeatherRiskAgent",
            role="Weather & Environmental Risk",
            status=AgentStatus.DONE,
            summary="Clear conditions at STN-DEPOT7.",
            source_type=DataSourceType.SIMULATED,
            tools_used=["get_current_weather"],
        )
        self.assertEqual(finding.source_type, DataSourceType.SIMULATED)
        self.assertEqual(AGENT_STATUS_LABELS[AgentStatus.DONE], "Assessment complete")
        self.assertEqual(SafetyVerdict.BLOCKED.value, "BLOCKED")

    def test_approval_record_and_mission_defaults(self) -> None:
        mission = Mission(
            mission_id="EXP-TEST02",
            objective="Resupply 3 medical kits to Maitri.",
            origin_station="STN-BHARATI",
            destination_station="STN-MAITRI",
            created_by="commander",
        )
        self.assertEqual(mission.status, MissionStatus.DRAFT)
        approval = ApprovalRecord(
            approval_id="APR-001",
            mission_id=mission.mission_id,
            action_type="STOCK_TRANSFER",
            action_payload={"from_station": "STN-BHARATI", "to_station": "STN-MAITRI", "sku": "MED-TRAUMA-KIT", "quantity": 3},
            impact_summary="Move 3 MED-TRAUMA-KIT from Bharati to Maitri.",
            required_permission="inventory:write",
            requested_by="commander",
        )
        self.assertEqual(approval.status, ApprovalStatus.PROPOSED)


if __name__ == "__main__":
    unittest.main()
