from __future__ import annotations

import pytest

from tests.user_critical.conftest import selected_workflows
from tests.user_critical.scenarios import run_workflow


@pytest.mark.parametrize(
    "workflow",
    selected_workflows(),
    ids=lambda workflow: workflow["id"],
)
def test_user_critical_workflow(workflow, tmp_path, monkeypatch):
    run_workflow(workflow["id"], tmp_path, monkeypatch)
