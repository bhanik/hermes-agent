from __future__ import annotations

from tests.user_critical.conftest import load_contract


REQUIRED_FIELDS = {
    "id",
    "mode",
    "user_intent",
    "representative_input",
    "required_owner",
    "forbidden_owners",
    "required_side_effects",
    "forbidden_side_effects",
    "expected_acknowledgment",
    "expected_completion",
    "idempotency",
    "restart_behavior",
    "replay_behavior",
    "privacy",
    "timeout_behavior",
    "required_evidence",
    "failure_behavior",
    "dependencies",
    "criticality",
}


def test_v1_contract_inventory_is_complete_and_blocking():
    document = load_contract()
    workflows = document["workflows"]
    expected = {
        *(f"UC-{value:03d}" for value in range(1, 9)),
        *(f"UC-{value}" for value in range(101, 107)),
        *(f"UC-{value}" for value in range(201, 209)),
        *(f"UC-{value}" for value in range(210, 220)),
        *(f"UC-{value}" for value in range(301, 309)),
        *(f"UC-{value}" for value in range(401, 408)),
        *(f"UC-{value}" for value in range(501, 507)),
        *(f"UC-{value}" for value in range(601, 605)),
    }
    ids = {row["id"] for row in workflows}
    assert ids == expected
    assert len(workflows) == len(ids) == 57
    for workflow in workflows:
        assert REQUIRED_FIELDS <= workflow.keys(), workflow["id"]
        assert workflow["criticality"] == "BLOCKING_CRITICAL"
        assert "production_state_write" in workflow["forbidden_side_effects"]
        assert "external_network" in workflow["forbidden_side_effects"]
