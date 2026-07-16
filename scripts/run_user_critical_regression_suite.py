#!/usr/bin/env python3
"""Run the isolated Hermes user-critical release gate sequentially.

This runner intentionally owns no production integrations.  Every workflow is
implemented under ``tests/user_critical`` with temporary state and fake
adapters.  The runner additionally strips credential-bearing environment
variables before starting pytest.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import resource
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml


REPO_ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = (
    REPO_ROOT / "tests" / "user_critical" / "contracts" / "hermes_user_critical_v1.yaml"
)
STALE_ASSERTIONS_PATH = (
    REPO_ROOT
    / "tests"
    / "user_critical"
    / "fixtures"
    / "stale_link_curator_assertions_v1.yaml"
)
MODES = (
    "routing",
    "calendar",
    "social",
    "background",
    "link-curator",
    "lifeops",
    "home-assistant",
    "all-critical",
)
SENSITIVE_ENV_NAMES = {
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CALENDAR_ID",
    "GOOGLE_CLIENT_ID",
    "GOOGLE_CLIENT_SECRET",
    "GOOGLE_REFRESH_TOKEN",
    "HA_TOKEN",
    "HOME_ASSISTANT_TOKEN",
    "HASS_TOKEN",
    "WHATSAPP_ACCESS_TOKEN",
    "WHATSAPP_API_TOKEN",
    "WHATSAPP_TOKEN",
}
HASHED_SOURCES = (
    "agent/prompt_builder.py",
    "gateway/direct_calendar_delivery.py",
    "gateway/public_metadata.py",
    "gateway/request_constraints.py",
    "gateway/social_source.py",
    "gateway/social_work_orchestrator.py",
    "gateway/run.py",
    "tools/homeassistant_tool.py",
    "tests/user_critical/contracts/hermes_user_critical_v1.yaml",
    "tests/user_critical/conftest.py",
    "tests/user_critical/fixtures/home_assistant_policy_v1.txt",
    "tests/user_critical/fixtures/stale_link_curator_assertions_v1.yaml",
    "tests/user_critical/fixtures/whatsapp_baileys_uc209_redacted_derivative_v1.capture.json",
    "tests/user_critical/fixtures/whatsapp_baileys_uc209_redacted_derivative_v1.classification.json",
    "tests/user_critical/fixtures/whatsapp_baileys_uc209_redacted_derivative_v1.redaction-audit.json",
    "tests/user_critical/fixtures/whatsapp_baileys_uc209_redacted_derivative_v1.structural-equivalence.json",
    "tests/user_critical/fixtures/whatsapp_baileys_uc209_redacted_derivative_v1.transformation.json",
    "tests/user_critical/baileys_fixture_replay.mjs",
    "tests/user_critical/scenarios.py",
    "tests/user_critical/test_contracts.py",
    "tests/user_critical/test_workflows.py",
    "scripts/run_user_critical_regression_suite.py",
    "scripts/qualify_uc209.py",
    "scripts/whatsapp-bridge/bridge_helpers.js",
    "scripts/whatsapp-bridge/bridge.ownership.test.mjs",
    "scripts/whatsapp-bridge/bridge_preview_regression.test.mjs",
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _git(*args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _load_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as stream:
        value = yaml.safe_load(stream)
    if not isinstance(value, dict):
        raise ValueError(f"expected a YAML mapping in {path}")
    return value


def _selected_contracts(mode: str) -> list[dict[str, Any]]:
    document = _load_yaml(CONTRACT_PATH)
    workflows = document.get("workflows")
    if not isinstance(workflows, list):
        raise ValueError("contract has no workflow list")
    selected = [
        workflow
        for workflow in workflows
        if workflow.get("criticality") == "BLOCKING_CRITICAL"
        and (mode == "all-critical" or workflow.get("mode") == mode)
    ]
    if not selected:
        raise ValueError(f"no BLOCKING_CRITICAL workflows selected for {mode}")
    return selected


def _fresh_environment(mode: str, hermes_home: Path) -> dict[str, str]:
    environment = os.environ.copy()
    for name in tuple(environment):
        upper = name.upper()
        if name in SENSITIVE_ENV_NAMES or any(
            marker in upper
            for marker in ("WHATSAPP_TOKEN", "GOOGLE_REFRESH_TOKEN", "HASS_TOKEN")
        ):
            environment.pop(name, None)
    environment.update({
        "HERMES_HOME": str(hermes_home),
        "HERMES_UC_MODE": mode,
        "HERMES_USER_CRITICAL_TEST": "1",
        "LIFEOPS_LOCK_DIR": str(hermes_home / "locks"),
        "PYTEST_ADDOPTS": "",
    })
    return environment


def _testcase_workflow_id(testcase: ET.Element) -> str | None:
    name = testcase.attrib.get("name", "")
    marker = "[UC-"
    if marker not in name:
        return None
    value = "UC-" + name.split(marker, 1)[1].split("]", 1)[0]
    return value if len(value) == 6 and value[3:].isdigit() else None


def _junit_results(
    path: Path,
) -> tuple[dict[str, dict[str, str]], list[dict[str, str]]]:
    workflows: dict[str, dict[str, str]] = {}
    harness_issues: list[dict[str, str]] = []
    if not path.exists():
        return workflows, [
            {
                "classification": "fixture_failure",
                "test": "junit",
                "detail": "pytest did not produce JUnit output",
            }
        ]
    root = ET.parse(path).getroot()
    for testcase in root.iter("testcase"):
        workflow_id = _testcase_workflow_id(testcase)
        failure = testcase.find("failure")
        error = testcase.find("error")
        skipped = testcase.find("skipped")
        if failure is not None:
            status = "FAIL"
            detail = failure.attrib.get("message") or (failure.text or "failure")
            classification = "product_regression" if workflow_id else "fixture_failure"
        elif error is not None:
            status = "ERROR"
            detail = error.attrib.get("message") or (error.text or "error")
            classification = "fixture_failure"
        elif skipped is not None:
            status = "SKIP"
            detail = skipped.attrib.get("message") or (skipped.text or "skipped")
            classification = "unavailable_optional_dependency"
        else:
            status = "PASS"
            detail = ""
            classification = "pass"
        result = {
            "status": status,
            "classification": classification,
            "detail": " ".join(detail.split())[:1000],
        }
        if workflow_id:
            workflows[workflow_id] = result
        elif status != "PASS":
            harness_issues.append({
                "classification": classification,
                "test": testcase.attrib.get("name", "unknown"),
                "detail": result["detail"],
            })
    return workflows, harness_issues


def _format_table(rows: list[dict[str, str]]) -> str:
    headers = ("Workflow", "Criticality", "Mode", "Result", "Classification")
    values = [
        (
            row["id"],
            row["criticality"],
            row["mode"],
            row["status"],
            row["classification"],
        )
        for row in rows
    ]
    widths = [
        max(len(headers[index]), *(len(value[index]) for value in values))
        for index in range(len(headers))
    ]
    line = "  ".join(
        header.ljust(widths[index]) for index, header in enumerate(headers)
    )
    separator = "  ".join("-" * width for width in widths)
    body = [
        "  ".join(value[index].ljust(widths[index]) for index in range(len(headers)))
        for value in values
    ]
    return "\n".join([line, separator, *body])


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the sequential, isolated Hermes user-critical release gate."
    )
    parser.add_argument("mode", nargs="?", choices=MODES, default="all-critical")
    parser.add_argument(
        "--output-dir",
        type=Path,
        help="Report directory (default: testlogs/user-critical/<UTC timestamp>)",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    started_at = datetime.now(timezone.utc)
    stamp = started_at.strftime("%Y%m%dT%H%M%SZ")
    output_dir = (
        args.output_dir.resolve()
        if args.output_dir
        else REPO_ROOT / "testlogs" / "user-critical" / stamp
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    junit_path = output_dir / "junit.xml"
    report_path = output_dir / "report.json"
    summary_path = output_dir / "summary.txt"
    for stale_report in (junit_path, report_path, summary_path):
        stale_report.unlink(missing_ok=True)

    try:
        contracts = _selected_contracts(args.mode)
    except Exception as exc:
        print(f"FIXTURE FAILURE: {exc}", file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix="hermes-user-critical-") as state_dir:
        state_path = Path(state_dir)
        command = [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "tests/user_critical",
            "--disable-warnings",
            "--junitxml",
            str(junit_path),
        ]
        start_monotonic = time.monotonic()
        completed = subprocess.run(
            command,
            cwd=REPO_ROOT,
            env=_fresh_environment(args.mode, state_path),
            capture_output=True,
            text=True,
        )
        elapsed = time.monotonic() - start_monotonic

    if completed.stdout:
        print(completed.stdout, end="")
    if completed.stderr:
        print(completed.stderr, end="", file=sys.stderr)

    junit_workflows, harness_issues = _junit_results(junit_path)
    if (
        completed.returncode != 0
        and not harness_issues
        and all(result["status"] == "PASS" for result in junit_workflows.values())
    ):
        harness_issues.append({
            "classification": "fixture_failure",
            "test": "pytest_process",
            "detail": f"pytest exited {completed.returncode} without a workflow failure",
        })
    rows: list[dict[str, str]] = []
    for contract in contracts:
        result = junit_workflows.get(
            contract["id"],
            {
                "status": "NOT_RUN",
                "classification": "fixture_failure",
                "detail": "selected workflow produced no JUnit testcase",
            },
        )
        rows.append({
            "id": contract["id"],
            "criticality": contract["criticality"],
            "mode": contract["mode"],
            **result,
        })

    stale_document = _load_yaml(STALE_ASSERTIONS_PATH)
    stale_assertions = stale_document.get("assertions", [])
    source_hashes = {
        relative: _sha256(REPO_ROOT / relative)
        for relative in HASHED_SOURCES
        if (REPO_ROOT / relative).is_file()
    }
    child_peak_kib = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    blocking_failures = [row for row in rows if row["status"] != "PASS"]
    passed = completed.returncode == 0 and not blocking_failures and not harness_issues
    report = {
        "schema_version": "hermes.user-critical-report.v1",
        "mode": args.mode,
        "result": "PASS" if passed else "FAIL",
        "pytest_exit_code": completed.returncode,
        "started_at": started_at.isoformat(),
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "elapsed_seconds": round(elapsed, 6),
        "child_process_peak_kib": child_peak_kib,
        "worker_count": 1,
        "repository": str(REPO_ROOT),
        "commit": _git("rev-parse", "HEAD"),
        "source_hashes": source_hashes,
        "isolation": {
            "temporary_hermes_home": True,
            "temporary_databases": True,
            "fake_external_adapters": True,
            "external_credentials_removed": True,
            "parallel_pytest_disabled": True,
            "production_state_used": False,
        },
        "classifications": {
            "product_regression": "a workflow behavior assertion failed",
            "fixture_failure": "the contract or test harness could not execute reliably",
            "unavailable_optional_dependency": "an explicitly optional dependency skipped",
            "stale_advisory_assertion": "documented obsolete assertion; never hides a workflow failure",
        },
        "workflows": rows,
        "harness_issues": harness_issues,
        "stale_advisory_assertions": stale_assertions,
    }
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    table = _format_table(rows)
    summary = "\n".join([
        "Hermes User-Critical Regression Suite",
        f"Result: {report['result']}",
        f"Mode: {args.mode}",
        f"Commit: {report['commit']}",
        f"Workers: 1 (sequential)",
        f"Elapsed: {elapsed:.3f}s",
        f"Child peak memory: {child_peak_kib} KiB",
        f"JSON: {report_path}",
        f"JUnit: {junit_path}",
        "",
        table,
        "",
        f"Stale advisory assertions documented: {len(stale_assertions)}",
    ])
    summary_path.write_text(summary + "\n", encoding="utf-8")
    print(summary)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
