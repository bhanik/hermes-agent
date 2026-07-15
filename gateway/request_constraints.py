"""Deterministic, monotonic negative constraints for gateway requests.

These flags are intentionally narrow.  They preserve explicit user prohibitions
across router/model/worker handoffs without trying to replace general intent
classification.  A downstream stage may add a prohibition, but must never turn
one back off.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any


NEGATIVE_CONSTRAINT_KEYS = (
    "no_calendar",
    "no_reminder",
    "no_background",
    "no_email",
    "no_publication",
    "no_mutation",
)

_NEGATIVE_CLAUSE_RE = re.compile(
    r"(?is)\b(?:do\s+not|don't|don[’']t|never|without)\b"
    r"(?P<body>[^.!?\n]{0,320})"
)

_CATEGORY_PATTERNS = {
    "no_calendar": re.compile(
        r"(?i)\b(?:calendar|calendar\s+event|event\s+invite|invitation)\b"
    ),
    "no_reminder": re.compile(r"(?i)\b(?:remind(?:er|ers|ing)?|reminder)\b"),
    "no_background": re.compile(
        r"(?i)\b(?:background(?:\s+(?:research|task|job))?|research\s+task|"
        r"queue(?:d|ing)?|enqueue(?:d|ing)?)\b"
    ),
    "no_email": re.compile(r"(?i)\b(?:e-?mail|gmail|draft|forward)\b"),
    "no_publication": re.compile(
        r"(?i)\b(?:publish|publication|publicly|llmwiki|wiki\s+publication)\b"
    ),
}

_EXPLICIT_NO_MUTATION_RE = re.compile(
    r"(?i)\b(?:do\s+not|don't|don[’']t|never)\s+"
    r"(?:create|change|modify|mutate|write|send|schedule|add|delete)\s+"
    r"(?:anything|anything\s+at\s+all|any\s+data|any\s+record|anything\s+else)\b|"
    r"\b(?:read[ -]?only|no\s+mutations?)\b"
)

_ACTION_BLOCKS = {
    "no_calendar": {
        "calendar_create",
        "attendee_invite",
        "calendar",
        "invite",
        "schedule",
    },
    "no_reminder": {"remind", "reminder", "create_reminder"},
    "no_background": {
        "research",
        "background",
        "background_research",
        "queue",
        "enqueue",
    },
    "no_email": {"email", "gmail", "draft", "send_email", "forward"},
    "no_publication": {"publish", "publication", "llmwiki_publish", "wiki_publish"},
    "no_mutation": {
        "calendar_create",
        "attendee_invite",
        "create_reminder",
        "send_email",
        "publish",
        "publication",
        "save",
        "delete",
        "modify",
        "write",
    },
}


def parse_negative_constraints(text: Any) -> dict[str, bool]:
    """Return explicit prohibitions found in *text*.

    Only text inside a syntactically negative clause contributes category
    flags.  This prevents a positive phrase elsewhere in the request from
    being accidentally negated merely because the same noun appears.
    """

    value = re.sub(r"\s+", " ", str(text or "")).strip()
    result = {key: False for key in NEGATIVE_CONSTRAINT_KEYS}
    if not value:
        return result
    for match in _NEGATIVE_CLAUSE_RE.finditer(value):
        clause = match.group("body") or ""
        for key, pattern in _CATEGORY_PATTERNS.items():
            if pattern.search(clause):
                result[key] = True
    result["no_mutation"] = bool(_EXPLICIT_NO_MUTATION_RE.search(value))
    return result


def merge_negative_constraints(*values: Mapping[str, Any] | None) -> dict[str, bool]:
    """Monotonically merge negative-constraint mappings."""

    return {
        key: any(bool(value.get(key)) for value in values if isinstance(value, Mapping))
        for key in NEGATIVE_CONSTRAINT_KEYS
    }


def constraint_labels(value: Mapping[str, Any] | None) -> list[str]:
    """Return stable labels for persistence and handoff metadata."""

    if not isinstance(value, Mapping):
        return []
    return [key for key in NEGATIVE_CONSTRAINT_KEYS if bool(value.get(key))]


def filter_requested_actions(
    actions: Iterable[Any] | None,
    constraints: Mapping[str, Any] | None,
) -> list[str]:
    """Remove actions contradicted by explicit negative constraints."""

    blocked: set[str] = set()
    if isinstance(constraints, Mapping):
        for key, names in _ACTION_BLOCKS.items():
            if constraints.get(key):
                blocked.update(names)
    result: list[str] = []
    for raw in actions or ():
        action = re.sub(r"\s+", "_", str(raw or "").strip().casefold())[:120]
        if action and action not in blocked and action not in result:
            result.append(action)
    return result
