from __future__ import annotations

import os
import socket
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[2]
CONTRACT_PATH = ROOT / "tests/user_critical/contracts/hermes_user_critical_v1.yaml"


def load_contract() -> dict:
    with CONTRACT_PATH.open("r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def pytest_configure(config):
    worker_count = getattr(config.option, "numprocesses", None)
    if worker_count not in (None, 0):
        raise pytest.UsageError(
            "the user-critical release gate must run sequentially with one worker"
        )


@pytest.fixture(autouse=True)
def _isolate_user_critical_environment(tmp_path, monkeypatch):
    hermes_home = tmp_path / "hermes-home"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("LIFEOPS_LOCK_DIR", str(tmp_path / "locks"))
    monkeypatch.setenv("HERMES_USER_CRITICAL_TEST", "1")
    for name in (
        "HASS_TOKEN",
        "HOME_ASSISTANT_TOKEN",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "WHATSAPP_ALLOWED_JIDS",
        "WHATSAPP_CONNECTOR_ENABLED",
    ):
        monkeypatch.delenv(name, raising=False)

    original_connect = socket.socket.connect

    def reject_external_connect(sock, address):
        if sock.family in {socket.AF_INET, socket.AF_INET6}:
            raise AssertionError(
                f"user-critical tests prohibit external network access: {address!r}"
            )
        return original_connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", reject_external_connect)
    yield
    assert Path(os.environ["HERMES_HOME"]).is_relative_to(tmp_path)
    forbidden_durable_bytes = (
        b"never durable",
        b"RAW_THUMBNAIL_SENTINEL",
        b"fixture-phone@s.whatsapp.net",
        b"fixture-secret-token",
    )
    for path in tmp_path.rglob("*"):
        if not path.is_file():
            continue
        content = path.read_bytes()
        for sentinel in forbidden_durable_bytes:
            assert sentinel not in content, f"privacy sentinel persisted in {path}"


def selected_workflows() -> list[dict]:
    workflows = load_contract()["workflows"]
    mode = os.environ.get("HERMES_UC_MODE", "all-critical")
    if mode == "all-critical":
        return [row for row in workflows if row["criticality"] == "BLOCKING_CRITICAL"]
    return [row for row in workflows if row["mode"] == mode]
