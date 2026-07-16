#!/usr/bin/env python3
"""Run the isolated UC-209 boundary against an explicit fixture bundle."""

from __future__ import annotations

import asyncio
import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.user_critical.scenarios import _run_uc209_boundary


async def _inline_to_thread(function, /, *args, **kwargs):
    """Keep the isolated harness deterministic; production code is unchanged."""
    return function(*args, **kwargs)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--fixture", type=Path)
    parser.add_argument("--classification", type=Path)
    parser.add_argument("--audit", type=Path)
    parser.add_argument("--compare-repository-derivative", action="store_true")
    return parser.parse_args()


def _json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (int, float)):
        return "number"
    raise TypeError(type(value).__name__)


def _flatten(value: Any, path: str = "$") -> dict[str, tuple[str, Any]]:
    flattened = {path: (_json_type(value), value)}
    if isinstance(value, dict):
        for key in sorted(value):
            flattened.update(_flatten(value[key], f"{path}.{key}"))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            flattened.update(_flatten(item, f"{path}[{index}]"))
    return flattened


ALLOWED_VALUE_SUBSTITUTIONS = frozenset({
    "$.fixture_metadata.classification",
    "$.fixture_metadata.library_version",
    "$.fixture_metadata.captured_at",
    "$.fixture_metadata.authorized_input_url",
    "$.fixture_metadata.canonical_url",
    "$.fixture_metadata.authorization_scope",
    "$.fixture_metadata.authorized_url_relationship.canonicalization",
    "$.fixture_metadata.authorization_nonce_sha256",
    "$.payload.messages[0].key.remoteJid",
    "$.payload.messages[0].key.remoteJidAlt",
    "$.payload.messages[0].key.id",
    "$.payload.messages[0].key.participant",
    "$.payload.messages[0].messageTimestamp",
    "$.payload.messages[0].pushName",
    "$.payload.messages[0].message.extendedTextMessage.text",
    "$.payload.messages[0].message.extendedTextMessage.matchedText",
    "$.payload.messages[0].message.extendedTextMessage.description",
    "$.payload.messages[0].message.messageContextInfo.deviceListMetadata.senderKeyHash.sha256",
    "$.payload.messages[0].message.messageContextInfo.deviceListMetadata.senderTimestamp.low",
    "$.payload.messages[0].message.messageContextInfo.deviceListMetadata.recipientKeyHash.sha256",
    "$.payload.messages[0].message.messageContextInfo.deviceListMetadata.recipientTimestamp.low",
})


def _compare_structure(exact_path: Path, derivative_path: Path) -> dict[str, Any]:
    exact = _flatten(json.loads(exact_path.read_text(encoding="utf-8")))
    derivative = _flatten(json.loads(derivative_path.read_text(encoding="utf-8")))
    assert exact.keys() == derivative.keys()
    assert all(exact[path][0] == derivative[path][0] for path in exact)
    changed = sorted(
        path
        for path in exact
        if exact[path][0] not in {"object", "array"}
        and exact[path][1] != derivative[path][1]
    )
    unexpected = sorted(set(changed) - ALLOWED_VALUE_SUBSTITUTIONS)
    missing = sorted(ALLOWED_VALUE_SUBSTITUTIONS - set(changed))
    assert not unexpected, unexpected
    assert not missing, missing
    return {
        "result": "PASS",
        "field_paths_equal": True,
        "field_types_equal": True,
        "field_path_count": len(exact),
        "changed_value_paths": changed,
        "changed_value_count": len(changed),
        "unexpected_changed_paths": [],
        "missing_expected_changed_paths": [],
        "original_values_in_report": False,
        "original_hashes_in_report": False,
    }


def _run(fixture: Path | None, classification: Path | None, audit: Path | None) -> dict:
    with tempfile.TemporaryDirectory(prefix="hermes-uc209-") as directory:
        return asyncio.run(
            _run_uc209_boundary(
                Path(directory),
                fixture_path=fixture,
                classification_path=classification,
                audit_path=audit,
            )
        )


def main() -> int:
    args = _parse_args()
    supplied = (args.fixture, args.classification, args.audit)
    if any(supplied) and not all(supplied):
        raise SystemExit(
            "--fixture, --classification, and --audit must be supplied together"
        )
    if args.compare_repository_derivative and not all(supplied):
        raise SystemExit(
            "--compare-repository-derivative requires the exact local fixture bundle"
        )
    asyncio.to_thread = _inline_to_thread
    if args.compare_repository_derivative:
        derivative_base = (
            ROOT
            / "tests/user_critical/fixtures"
            / "whatsapp_baileys_uc209_redacted_derivative_v1"
        )
        derivative_fixture = derivative_base.with_suffix(".capture.json")
        derivative_classification = derivative_base.with_suffix(".classification.json")
        derivative_audit = derivative_base.with_suffix(".redaction-audit.json")
        exact_metrics = _run(args.fixture, args.classification, args.audit)
        derivative_metrics = _run(
            derivative_fixture, derivative_classification, derivative_audit
        )
        structural = _compare_structure(args.fixture, derivative_fixture)
        assert (
            exact_metrics["behavior_signature"]
            == derivative_metrics["behavior_signature"]
        )
        metrics = {
            "result": "PASS",
            "exact": exact_metrics,
            "derivative": derivative_metrics,
            "structural_equivalence": structural,
            "behavior_signature_equal": True,
        }
    else:
        metrics = _run(args.fixture, args.classification, args.audit)
    print(json.dumps(metrics, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
