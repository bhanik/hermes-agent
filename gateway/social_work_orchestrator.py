"""Pre-dispatch work classification and durable social-research jobs.

This module deliberately sits at the gateway edge.  It does not decide who
owns an ordinary social response; LifeOps and Autonomous Intake continue to
make that routing decision.  It only answers the later execution question:
can the selected research/action owner finish within a messaging foreground
budget, or must the work be handed to a restart-safe worker before the normal
agent loop starts?
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

from gateway.social_source import canonicalize_public_url
from hermes_constants import get_hermes_home


FOREGROUND_SIMPLE = "FOREGROUND_SIMPLE"
FOREGROUND_BOUNDED = "FOREGROUND_BOUNDED"
BACKGROUND_REQUIRED = "BACKGROUND_REQUIRED"
REJECT_OR_CLARIFY = "REJECT_OR_CLARIFY"

FOREGROUND_MAX_ITERATIONS = 8
FOREGROUND_MAX_TOOL_OPERATIONS = 12
FOREGROUND_MAX_NETWORK_OPERATIONS = 4
FOREGROUND_MAX_ELAPSED_SECONDS = 20.0
BACKGROUND_MAX_ITERATIONS = 40
SOCIAL_CORRELATION_SCHEMA_VERSION = "social_delivery_v1"

_URL_RE = re.compile(r"https?://[^\s)\]>\"']+", re.I)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SCOPE_RE = re.compile(
    r"\b(?:whole|full|complete|entire|all|every|each)\b", re.I
)
_COLLECTION_RE = re.compile(
    r"\b(?:thread|posts?|messages?|replies|carousel|slides?|frames?|chapters?|"
    r"restaurants?|venues?|products?|items?|documents?|files?|links?|sources?|"
    r"episodes?|channels?|pages?|stories|story\s+sequence|playlists?|videos?|"
    r"recordings?|tracks?|conversations?)\b",
    re.I,
)
_DEEP_MEDIA_RE = re.compile(
    r"\b(?:video|audio|recording|podcast|webinar|carousel|slide(?:s|show)?|"
    r"stor(?:y|ies)|playlist|transcript|frames?)\b",
    re.I,
)
_DEEP_ACTION_RE = re.compile(
    r"\b(?:parse|extract|reconstruct|transcribe|watch|listen|research|verify|"
    r"compare|cross[- ]?check|inspect|analy[sz]e|read|check|visit|look\s+up)\b",
    re.I,
)
_MULTI_RE = re.compile(
    r"\b(?:multiple|several|many|various|across|one\s+by\s+one|individually)\b",
    re.I,
)
_CROSS_SOURCE_RE = re.compile(
    r"\b(?:official\s+(?:site|website|menu|documentation)|their\s+websites?|"
    r"source\s+for\s+each|cross[- ]?source|public\s+sources?)\b",
    re.I,
)
_SAVE_RE = re.compile(r"\b(?:save|store|archive|publish|add|create\s+notes?)\b", re.I)
_THREAD_RE = re.compile(
    r"\b(?:thread|conversation|reply\s+chain|message\s+chain)\b", re.I
)
_CANCEL_RE = re.compile(
    r"^\s*(?:please\s+)?(?:cancel|stop|abort)(?:\s+(?:this|the|my|it))?"
    r"(?:\s+(?:task|job|research|extraction))?[.!\s]*$",
    re.I,
)
_CONTINUATION_RE = re.compile(
    r"\b(?:as\s+(?:indicated|mentioned|requested)\s+earlier|"
    r"for\s+the\s+same\s+(?:source|post|thread|task)|that\s+task|this\s+task|"
    r"continue\s+(?:that|the|this)|resume\s+(?:that|the|this)|"
    r"make\s+sure\s+(?:that|the|this)|don't\s+forget\s+(?:that|the|this)|"
    r"do\s+not\s+forget\s+(?:that|the|this))\b",
    re.I,
)
_STATUS_RE = re.compile(
    r"\b(?:is (?:the|my) report ready|what(?:'s| is) the status|"
    r"show (?:me )?(?:the )?partial results?|task status)\b",
    re.I,
)
_RESUME_RE = re.compile(
    r"\b(?:resume|retry|continue)\b.{0,48}\b(?:task|job|research|report|reddit)\b|"
    r"\b(?:task|job|research|report|reddit)\b.{0,48}\b(?:resume|retry|continue)\b",
    re.I,
)


@dataclass(frozen=True)
class WorkClassification:
    classification: str
    estimated_tool_operations: int
    estimated_network_operations: int
    reasons: tuple[str, ...]
    foreground_max_iterations: int = FOREGROUND_MAX_ITERATIONS
    foreground_max_elapsed_seconds: float = FOREGROUND_MAX_ELAPSED_SECONDS

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["reasons"] = list(self.reasons)
        return data


def _bounded_text(value: Any, limit: int = 12_000) -> str:
    text = _CONTROL_RE.sub(" ", str(value or ""))
    text = re.sub(r"(?i)\b\d{5,}@(s\.whatsapp\.net|g\.us)\b", "[REDACTED_CHAT]", text)
    text = re.sub(
        r"(?<!\d)(?:\+?1[-.\s]?)?(?:\(?\d{3}\)?[-.\s]?)\d{3}[-.\s]?\d{4}(?!\d)",
        "[REDACTED_PHONE]",
        text,
    )
    text = re.sub(
        r"(?<![\w])\+?\d(?:[\s().-]*\d){6,14}(?!\d)",
        "[REDACTED_PHONE]",
        text,
    )
    text = re.sub(
        r"(?i)\b(?:authorization|cookie|media[_ -]?key|token|secret)\s*[:=]\s*\S+",
        "[REDACTED_SECRET]",
        text,
    )
    text = _URL_RE.sub(
        lambda match: _safe_public_url(match.group(0)) or "[REDACTED_PRIVATE_URL]",
        text,
    )
    return re.sub(r"[ \t]+", " ", text).strip()[:limit]


def _safe_public_url(value: Any) -> str:
    # Queue persistence and the canonical social contract must use exactly the
    # same credential-free identity function; parallel sanitizers drift.
    return canonicalize_public_url(value)


def is_cancel_request(text: Any) -> bool:
    return bool(_CANCEL_RE.fullmatch(_bounded_text(text, 300)))


def is_task_continuation(text: Any) -> bool:
    return bool(_CONTINUATION_RE.search(_bounded_text(text, 2_000)))


def is_status_request(text: Any) -> bool:
    return bool(_STATUS_RE.search(_bounded_text(text, 2_000)))


def is_resume_request(text: Any) -> bool:
    return bool(_RESUME_RE.search(_bounded_text(text, 2_000)))


def durable_chat_key(
    *, platform: Any, chat_id: Any, thread_id: Any = None, scope_id: Any = None
) -> str:
    """Return a restart-stable pseudonymous chat key without storing routing PII."""
    material = _canonical_json(
        {
            "platform": str(getattr(platform, "value", platform) or "").casefold(),
            "chat_id": str(chat_id or ""),
            "thread_id": str(thread_id or ""),
            "scope_id": str(scope_id or ""),
        }
    ).encode("utf-8", "replace")
    domain_key = hashlib.sha256(b"hermes-durable-social-chat-v1").digest()
    return "chat:" + hashlib.blake2b(
        material, key=domain_key, digest_size=24
    ).hexdigest()


def canonical_source_fingerprint(canonical_url: Any) -> str:
    safe = _safe_public_url(canonical_url)
    if not safe:
        return ""
    return "url:" + hashlib.sha256(safe.encode("utf-8")).hexdigest()[:16]


def _validated_delivery_identity(value: Any) -> dict[str, Any]:
    """Validate the bounded persistence contract and reject raw delivery secrets."""
    if not isinstance(value, dict):
        raise ValueError("durable delivery identity is required")
    version = str(value.get("correlation_schema_version") or "")
    if version != SOCIAL_CORRELATION_SCHEMA_VERSION:
        raise ValueError("unsupported durable delivery identity version")
    platform = re.sub(r"[^a-z0-9_-]", "", str(value.get("platform") or "").casefold())[:40]
    adapter = re.sub(r"[^a-z0-9_-]", "", str(value.get("adapter_name") or "").casefold())[:80]
    session_id = str(value.get("canonical_persisted_session_id") or "").strip()[:160]
    chat_key = str(value.get("delivery_chat_key") or "")
    if not platform or not adapter or not session_id:
        raise ValueError("incomplete durable delivery identity")
    if (
        "@" in session_id
        or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", session_id)
        or re.fullmatch(r"\+?\d{7,15}", session_id)
        or not re.fullmatch(r"chat:[0-9a-f]{48}", chat_key)
    ):
        raise ValueError("unsafe durable delivery identity")
    route = str(value.get("delivery_route") or "")[:96]
    channel = str(value.get("delivery_channel") or "")[:80]
    if not re.fullmatch(r"[a-z0-9_-]+:chat:[0-9a-f]{16,48}", route):
        raise ValueError("unsafe durable delivery route")
    if channel and not re.fullmatch(r"[a-z0-9_-]{1,80}", channel):
        raise ValueError("unsafe durable delivery channel")
    reply = value.get("reply_metadata") or {}
    if not isinstance(reply, dict) or set(reply) - {"threaded", "reply_expected"}:
        raise ValueError("unsafe reply metadata")
    source_event = _bounded_text(value.get("source_event_id"), 160)
    source_fp = _bounded_text(value.get("source_fingerprint"), 96)
    canonical_source = _bounded_text(value.get("canonical_source_id"), 256)
    encoded = _canonical_json(
        {
            "platform": platform,
            "adapter": adapter,
            "session": session_id,
            "chat_key": chat_key,
            "route": route,
            "channel": channel,
            "source_event": source_event,
            "source_fingerprint": source_fp,
            "canonical_source": canonical_source,
            "reply": reply,
        }
    )
    if re.search(r"\d{5,}@(s\.whatsapp\.net|g\.us)", encoded, re.I):
        raise ValueError("raw chat identifier rejected")
    created_at = float(value.get("created_at") or time.time())
    validated_at = float(value.get("validated_at") or time.time())
    return {
        "correlation_schema_version": version,
        "platform": platform,
        "adapter_name": adapter,
        "canonical_persisted_session_id": session_id,
        "delivery_chat_key": chat_key,
        "source_event_id": source_event,
        "source_fingerprint": source_fp,
        "canonical_source_id": canonical_source,
        "delivery_route": route,
        "delivery_channel": channel,
        "reply_metadata": {
            "threaded": bool(reply.get("threaded")),
            "reply_expected": bool(reply.get("reply_expected")),
        },
        "response_owner": "background_worker",
        "created_at": created_at,
        "validated_at": validated_at,
    }


def classify_social_work(
    instruction: Any,
    *,
    routing_classification: str = "",
    requested_actions: Optional[Iterable[Any]] = None,
    typed_actions: Optional[Iterable[Any]] = None,
    expected_item_count: Optional[int] = None,
    attachment_count: int = 0,
    public_fetches_expected: int = 0,
    normalized_source_type: str = "",
    ordered_item_count: int = 0,
    meaningful_source_evidence: bool = False,
) -> WorkClassification:
    """Estimate work before a research/action AIAgent is constructed.

    The estimate combines scope, collection shape, action count, source count,
    media depth, and cross-source verification.  No platform name or host is
    required, so equivalent thread/carousel/document tasks share one path.
    """

    text = _bounded_text(instruction, 12_000)
    visible = _URL_RE.sub(" ", text)
    visible = re.sub(r"\s+", " ", visible).strip()
    actions = [
        _bounded_text(value, 120).lower()
        for value in [*(requested_actions or ()), *(typed_actions or ())]
        if _bounded_text(value, 120)
    ][:20]
    actions = list(dict.fromkeys(actions))
    bounded_mutation = bool(
        {"calendar_create", "attendee_invite"}.intersection(actions)
    )
    url_count = len(_URL_RE.findall(text))

    # Cancellation is a bounded control operation on an existing durable job,
    # never new research work, even when the correlated source is a thread or
    # collection.  The gateway normally handles it before classification; the
    # guard keeps the shared classifier safe for every caller.
    if is_cancel_request(visible):
        return WorkClassification(
            FOREGROUND_BOUNDED, 1, 0, ("durable_task_cancellation",)
        )

    if not visible and not actions and not meaningful_source_evidence:
        return WorkClassification(REJECT_OR_CLARIFY, 0, 0, ("no_meaningful_instruction",))

    scope = bool(_SCOPE_RE.search(visible))
    collection = bool(_COLLECTION_RE.search(visible))
    deep_action = bool(_DEEP_ACTION_RE.search(visible))
    deep_media = bool(_DEEP_MEDIA_RE.search(visible))
    cross_source = bool(_CROSS_SOURCE_RE.search(visible))
    multi = bool(_MULTI_RE.search(visible))
    thread = bool(_THREAD_RE.search(visible))
    save = bool(_SAVE_RE.search(visible))
    plural_collection = bool(re.search(
        r"\b(?:posts|messages|replies|slides|frames|restaurants|venues|products|"
        r"items|documents|files|links|sources|channels|pages)\b",
        visible,
        re.I,
    ))

    actionable_route = routing_classification in {
        "url_plus_actionable_instruction",
        "pending_social_task_continuation",
    }
    source_shape = re.sub(
        r"[^a-z0-9_-]", "", str(normalized_source_type or "").casefold()
    )[:40]
    declared_ordered_count = max(0, min(int(ordered_item_count or 0), 100))
    item_count = max(0, min(int(expected_item_count or 0), 100))
    if declared_ordered_count > 1 and (scope or deep_action or actionable_route):
        item_count = max(item_count, declared_ordered_count)
    source_count = max(url_count, int(attachment_count or 0), item_count)
    estimated_network = max(0, int(public_fetches_expected or 0))
    estimated_tools = 1 if deep_action or save else 0
    reasons: list[str] = []

    if url_count:
        estimated_network += min(url_count, 8)
    if source_count > 1:
        estimated_tools += min(source_count, 10)
        estimated_network += min(source_count, 8)
        reasons.append("multiple_sources_or_items")
    if scope and collection:
        estimated_tools += 5
        estimated_network += 4
        reasons.append("complete_collection_scope")
    if thread and (scope or deep_action or plural_collection):
        estimated_tools += 5
        estimated_network += 4
        reasons.append("thread_reconstruction")
    if deep_media and (scope or deep_action):
        estimated_tools += 6
        estimated_network += 2
        reasons.append("full_media_analysis")
    if cross_source and (collection or plural_collection or multi or scope):
        estimated_tools += 5
        estimated_network += 5
        reasons.append("multi_entity_cross_source_verification")
    if multi and deep_action:
        estimated_tools += 4
        estimated_network += 3
        reasons.append("explicit_multi_item_work")
    if plural_collection and deep_action:
        estimated_tools += 3
        estimated_network += 2
        reasons.append("plural_collection_action")
    if len(actions) >= 3:
        estimated_tools += len(actions)
        reasons.append("multi_action_request")
    if source_shape in {"thread", "carousel", "collection", "story", "conversation"} and (
        scope or deep_action or actionable_route
    ):
        estimated_tools += 4
        estimated_network += 2
        reasons.append("ordered_source_sequence")
    if source_shape in {"long_video", "audio"} and (scope or deep_action):
        estimated_tools += 6
        estimated_network += 2
        reasons.append("complete_media_analysis")

    background = bool(
        (scope and collection and deep_action)
        or (thread and (scope or plural_collection or deep_action))
        or (deep_media and scope)
        or (cross_source and (plural_collection or scope or multi))
        or (multi and deep_action)
        or source_count >= 3
        or (
            source_shape in {"thread", "carousel", "collection", "story", "conversation"}
            and (scope or deep_action or actionable_route)
            and declared_ordered_count > 1
        )
        or (source_shape in {"long_video", "audio"} and (scope or deep_action))
        or estimated_tools > FOREGROUND_MAX_TOOL_OPERATIONS
        or estimated_network > FOREGROUND_MAX_NETWORK_OPERATIONS
    )
    if background and bounded_mutation:
        return WorkClassification(
            FOREGROUND_BOUNDED,
            max(1, estimated_tools),
            estimated_network,
            tuple(dict.fromkeys([*reasons, "bounded_calendar_mutation"])),
        )
    if background:
        return WorkClassification(
            BACKGROUND_REQUIRED,
            estimated_tools,
            estimated_network,
            tuple(dict.fromkeys(reasons or ["estimated_foreground_budget_exceeded"])),
        )

    if actionable_route or deep_action or save:
        bounded_reasons = list(reasons or ["bounded_action"])
        if bounded_mutation:
            bounded_reasons.append("bounded_calendar_mutation")
        return WorkClassification(
            FOREGROUND_BOUNDED,
            max(1, estimated_tools),
            estimated_network,
            tuple(dict.fromkeys(bounded_reasons)),
        )
    return WorkClassification(
        FOREGROUND_SIMPLE,
        estimated_tools,
        estimated_network,
        tuple(dict.fromkeys(reasons or ["single_source_under_budget"])),
    )


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _task_key(
    *, session_id: str, source_event_id: str, dispatch_event_id: str,
    canonical_source_id: str, instruction: str,
) -> str:
    stable = dispatch_event_id or source_event_id
    if stable:
        material = f"event:{stable}"
    else:
        normalized = re.sub(r"\s+", " ", instruction).strip().casefold()
        material = f"fallback:{session_id}:{canonical_source_id}:{normalized}"
    return hashlib.sha256(material.encode("utf-8", "replace")).hexdigest()


class SocialResearchTaskStore:
    """Small private SQLite queue with transactional idempotency and leases."""

    def __init__(self, path: Optional[Path | str] = None) -> None:
        self.path = Path(path) if path is not None else (
            get_hermes_home() / "state" / "social_research_tasks.sqlite3"
        )
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=FULL")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            conn.close()
            raise
        return conn

    @contextmanager
    def _connection(self):
        """Yield a transaction and always release the SQLite file handle."""
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _initialize(self) -> None:
        with self._connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS social_research_tasks (
                    task_id TEXT PRIMARY KEY,
                    task_key TEXT NOT NULL UNIQUE,
                    session_id TEXT NOT NULL,
                    source_event_id TEXT NOT NULL DEFAULT '',
                    dispatch_event_id TEXT NOT NULL DEFAULT '',
                    canonical_source_id TEXT NOT NULL DEFAULT '',
                    source_type TEXT NOT NULL DEFAULT '',
                    canonical_url TEXT NOT NULL DEFAULT '',
                    instruction TEXT NOT NULL,
                    requested_actions_json TEXT NOT NULL DEFAULT '[]',
                    constraints_json TEXT NOT NULL DEFAULT '[]',
                    expected_item_scope TEXT NOT NULL DEFAULT '',
                    capture_status TEXT NOT NULL DEFAULT '',
                    public_evidence_state TEXT NOT NULL DEFAULT '',
                    pending_task_id TEXT NOT NULL DEFAULT '',
                    response_owner TEXT NOT NULL DEFAULT 'background_worker',
                    status TEXT NOT NULL CHECK(status IN (
                        'queued','running','retry','completed','partial','failed','cancelled'
                    )),
                    revision INTEGER NOT NULL DEFAULT 1,
                    claimed_revision INTEGER NOT NULL DEFAULT 0,
                    lease_owner TEXT,
                    lease_expires_at REAL,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at REAL NOT NULL DEFAULT 0,
                    result_text TEXT NOT NULL DEFAULT '',
                    unresolved_json TEXT NOT NULL DEFAULT '[]',
                    delivery_state TEXT NOT NULL DEFAULT 'pending' CHECK(delivery_state IN (
                        'pending','claimed','delivered','suppressed'
                    )),
                    delivery_claimed_at REAL,
                    delivery_retry_count INTEGER NOT NULL DEFAULT 0,
                    delivery_last_error TEXT NOT NULL DEFAULT '',
                    reconciliation_state TEXT NOT NULL DEFAULT 'pending' CHECK(
                        reconciliation_state IN ('pending','completed','not_required')
                    ),
                    reconciliation_retry_count INTEGER NOT NULL DEFAULT 0,
                    reconciliation_next_attempt_at REAL NOT NULL DEFAULT 0,
                    reconciliation_claimed_revision INTEGER,
                    reconciliation_lease_expires_at REAL,
                    correlation_schema_version TEXT NOT NULL DEFAULT '',
                    delivery_platform TEXT NOT NULL DEFAULT '',
                    delivery_adapter_name TEXT NOT NULL DEFAULT '',
                    delivery_chat_key TEXT NOT NULL DEFAULT '',
                    canonical_persisted_session_id TEXT NOT NULL DEFAULT '',
                    source_fingerprint TEXT NOT NULL DEFAULT '',
                    delivery_route TEXT NOT NULL DEFAULT '',
                    delivery_channel TEXT NOT NULL DEFAULT '',
                    reply_metadata_json TEXT NOT NULL DEFAULT '{}',
                    correlation_validated_at REAL,
                    correlation_repaired_at REAL,
                    correlation_audit_json TEXT NOT NULL DEFAULT '[]',
                    research_attempt_count INTEGER NOT NULL DEFAULT 0,
                    research_state TEXT NOT NULL DEFAULT 'queued',
                    delivery_phase TEXT NOT NULL DEFAULT 'not_ready',
                    notification_state TEXT NOT NULL DEFAULT 'not_required',
                    notification_claimed_at REAL,
                    notification_retry_count INTEGER NOT NULL DEFAULT 0,
                    notification_last_error TEXT NOT NULL DEFAULT '',
                    last_error_category TEXT NOT NULL DEFAULT '',
                    recovery_count INTEGER NOT NULL DEFAULT 0,
                    recovery_history_json TEXT NOT NULL DEFAULT '[]',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    completed_at REAL,
                    expires_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_social_research_runnable
                    ON social_research_tasks(status, next_attempt_at, created_at);
                CREATE INDEX IF NOT EXISTS idx_social_research_session
                    ON social_research_tasks(session_id, status, updated_at DESC);
                """
            )
            # This queue is new, but keep startup forward-compatible with a
            # database created by an earlier activation attempt.
            columns = {
                str(row[1])
                for row in conn.execute("PRAGMA table_info(social_research_tasks)")
            }
            if "delivery_retry_count" not in columns:
                conn.execute(
                    "ALTER TABLE social_research_tasks "
                    "ADD COLUMN delivery_retry_count INTEGER NOT NULL DEFAULT 0"
                )
            if "delivery_last_error" not in columns:
                conn.execute(
                    "ALTER TABLE social_research_tasks "
                    "ADD COLUMN delivery_last_error TEXT NOT NULL DEFAULT ''"
                )
            if "reconciliation_state" not in columns:
                conn.execute(
                    "ALTER TABLE social_research_tasks "
                    "ADD COLUMN reconciliation_state TEXT NOT NULL DEFAULT 'pending'"
                )
            if "reconciliation_retry_count" not in columns:
                conn.execute(
                    "ALTER TABLE social_research_tasks "
                    "ADD COLUMN reconciliation_retry_count INTEGER NOT NULL DEFAULT 0"
                )
            if "reconciliation_next_attempt_at" not in columns:
                conn.execute(
                    "ALTER TABLE social_research_tasks "
                    "ADD COLUMN reconciliation_next_attempt_at REAL NOT NULL DEFAULT 0"
                )
            if "reconciliation_claimed_revision" not in columns:
                conn.execute(
                    "ALTER TABLE social_research_tasks "
                    "ADD COLUMN reconciliation_claimed_revision INTEGER"
                )
            if "reconciliation_lease_expires_at" not in columns:
                conn.execute(
                    "ALTER TABLE social_research_tasks "
                    "ADD COLUMN reconciliation_lease_expires_at REAL"
                )
            additive_columns = {
                "correlation_schema_version": "TEXT NOT NULL DEFAULT ''",
                "delivery_platform": "TEXT NOT NULL DEFAULT ''",
                "delivery_adapter_name": "TEXT NOT NULL DEFAULT ''",
                "delivery_chat_key": "TEXT NOT NULL DEFAULT ''",
                "canonical_persisted_session_id": "TEXT NOT NULL DEFAULT ''",
                "source_fingerprint": "TEXT NOT NULL DEFAULT ''",
                "delivery_route": "TEXT NOT NULL DEFAULT ''",
                "delivery_channel": "TEXT NOT NULL DEFAULT ''",
                "reply_metadata_json": "TEXT NOT NULL DEFAULT '{}'",
                "correlation_validated_at": "REAL",
                "correlation_repaired_at": "REAL",
                "correlation_audit_json": "TEXT NOT NULL DEFAULT '[]'",
                "research_attempt_count": "INTEGER NOT NULL DEFAULT 0",
                "research_state": "TEXT NOT NULL DEFAULT 'queued'",
                "delivery_phase": "TEXT NOT NULL DEFAULT 'not_ready'",
                "notification_state": "TEXT NOT NULL DEFAULT 'not_required'",
                "notification_claimed_at": "REAL",
                "notification_retry_count": "INTEGER NOT NULL DEFAULT 0",
                "notification_last_error": "TEXT NOT NULL DEFAULT ''",
                "last_error_category": "TEXT NOT NULL DEFAULT ''",
                "recovery_count": "INTEGER NOT NULL DEFAULT 0",
                "recovery_history_json": "TEXT NOT NULL DEFAULT '[]'",
            }
            for name, declaration in additive_columns.items():
                if name not in columns:
                    conn.execute(
                        f"ALTER TABLE social_research_tasks ADD COLUMN {name} {declaration}"
                    )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_social_research_chat "
                "ON social_research_tasks(delivery_chat_key, updated_at DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_social_research_source_fingerprint "
                "ON social_research_tasks(source_fingerprint, updated_at DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_social_research_source_event "
                "ON social_research_tasks(source_event_id, updated_at DESC)"
            )

    def enqueue(
        self,
        *,
        session_id: str,
        delivery_identity: dict[str, Any],
        instruction: str,
        source_event_id: str = "",
        dispatch_event_id: str = "",
        canonical_source_id: str = "",
        source_type: str = "",
        canonical_url: str = "",
        requested_actions: Optional[Iterable[Any]] = None,
        constraints: Optional[Iterable[Any]] = None,
        expected_item_scope: str = "",
        capture_status: str = "",
        public_evidence_state: str = "",
        pending_task_id: str = "",
        now: Optional[float] = None,
    ) -> tuple[dict[str, Any], bool]:
        now = float(now if now is not None else time.time())
        identity = _validated_delivery_identity(delivery_identity)
        if str(session_id or "").strip()[:160] != identity["canonical_persisted_session_id"]:
            raise ValueError("transient session identity rejected")
        safe_instruction = _bounded_text(instruction, 12_000)
        safe_url = _safe_public_url(canonical_url)
        raw_source = str(canonical_source_id or "").strip()
        safe_source = (
            _safe_public_url(raw_source)
            if raw_source.lower().startswith(("http://", "https://"))
            else _bounded_text(raw_source, 256)
        )
        actions = [_bounded_text(v, 120) for v in (requested_actions or ())][0:20]
        action_json = _canonical_json([v for v in actions if v])
        safe_constraints = [_bounded_text(v, 120) for v in (constraints or ())][0:24]
        constraints_json = _canonical_json([v for v in safe_constraints if v])
        safe_source_event = _bounded_text(source_event_id, 160)
        if identity["source_event_id"] and safe_source_event != identity["source_event_id"]:
            raise ValueError("source event does not match durable identity")
        source_fp = identity["source_fingerprint"] or canonical_source_fingerprint(safe_url)
        key = _task_key(
            session_id=identity["delivery_chat_key"],
            source_event_id=safe_source_event,
            dispatch_event_id=_bounded_text(dispatch_event_id, 160),
            canonical_source_id=safe_source,
            instruction=safe_instruction,
        )
        task_id = "social_" + uuid.uuid4().hex
        params = (
            task_id, key, identity["canonical_persisted_session_id"],
            safe_source_event, _bounded_text(dispatch_event_id, 160),
            safe_source, _bounded_text(source_type, 40), safe_url, safe_instruction,
            action_json, constraints_json, _bounded_text(expected_item_scope, 500),
            _bounded_text(capture_status, 40), _bounded_text(public_evidence_state, 1200),
            _bounded_text(pending_task_id, 256),
            identity["correlation_schema_version"], identity["platform"],
            identity["adapter_name"], identity["delivery_chat_key"],
            identity["canonical_persisted_session_id"], source_fp,
            identity["delivery_route"], identity["delivery_channel"],
            _canonical_json(identity["reply_metadata"]), identity["validated_at"],
            now, now, now + 30 * 86400,
        )
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM social_research_tasks WHERE task_key = ?", (key,)
            ).fetchone()
            if row is not None:
                conn.commit()
                return dict(row), False
            conn.execute(
                """
                INSERT INTO social_research_tasks (
                    task_id, task_key, session_id, source_event_id, dispatch_event_id,
                    canonical_source_id, source_type, canonical_url, instruction,
                    requested_actions_json, constraints_json, expected_item_scope,
                    capture_status, public_evidence_state, pending_task_id,
                    correlation_schema_version, delivery_platform,
                    delivery_adapter_name, delivery_chat_key,
                    canonical_persisted_session_id, source_fingerprint,
                    delivery_route, delivery_channel, reply_metadata_json,
                    correlation_validated_at, status, delivery_state,
                    research_state, delivery_phase, notification_state,
                    created_at, updated_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                          ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                          'queued', 'pending', 'queued', 'not_ready',
                          'not_required', ?, ?, ?)
                """,
                params,
            )
            row = conn.execute(
                "SELECT * FROM social_research_tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            conn.commit()
            return dict(row), True

    def active_for_session(self, session_id: str) -> Optional[dict[str, Any]]:
        with self._connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM social_research_tasks
                WHERE session_id = ? AND status IN ('queued','running','retry','partial')
                ORDER BY updated_at DESC LIMIT 1
                """,
                (_bounded_text(session_id, 160),),
            ).fetchone()
        return dict(row) if row else None

    def active_for_chat(self, delivery_chat_key: str) -> Optional[dict[str, Any]]:
        chat_key = str(delivery_chat_key or "")[:64]
        if not re.fullmatch(r"chat:[0-9a-f]{48}", chat_key):
            return None
        with self._connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM social_research_tasks
                WHERE delivery_chat_key=?
                  AND status IN ('queued','running','retry','partial')
                ORDER BY updated_at DESC LIMIT 1
                """,
                (chat_key,),
            ).fetchone()
        return dict(row) if row else None

    def recent_for_identity(
        self,
        *,
        delivery_chat_key: str = "",
        task_id: str = "",
        source_event_id: str = "",
        source_fingerprint: str = "",
        canonical_source_id: str = "",
        limit: int = 6,
    ) -> list[dict[str, Any]]:
        """Find active or terminal work without relying on the current session."""
        predicates: list[str] = []
        params: list[Any] = []
        for column, value, bound in (
            ("task_id", task_id, 160),
            ("source_event_id", source_event_id, 160),
            ("source_fingerprint", source_fingerprint, 96),
            ("canonical_source_id", canonical_source_id, 256),
            ("delivery_chat_key", delivery_chat_key, 64),
        ):
            clean = str(value or "").strip()[:bound]
            if column == "task_id" and not re.fullmatch(r"social_[0-9a-f]{32}", clean):
                clean = ""
            elif column == "delivery_chat_key" and not re.fullmatch(
                r"chat:[0-9a-f]{48}", clean
            ):
                clean = ""
            elif column == "source_fingerprint" and not re.fullmatch(
                r"[a-z0-9_-]+:[A-Za-z0-9_.:-]{1,80}", clean
            ):
                clean = ""
            if clean:
                predicates.append(f"{column} = ?")
                params.append(clean)
        if not predicates:
            return []
        params.append(max(1, min(int(limit), 20)))
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM social_research_tasks WHERE "
                + " OR ".join(predicates)
                + " ORDER BY updated_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def legacy_candidates(
        self, platform: str, *, limit: int = 20
    ) -> list[dict[str, Any]]:
        safe_platform = re.sub(r"[^a-z0-9_-]", "", str(platform or "").casefold())[:40]
        if not safe_platform:
            return []
        with self._connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM social_research_tasks
                WHERE correlation_schema_version != ?
                  AND (
                      LOWER(delivery_platform)=?
                      OR LOWER(source_event_id) LIKE ?
                  )
                ORDER BY updated_at DESC LIMIT ?
                """,
                (
                    SOCIAL_CORRELATION_SCHEMA_VERSION,
                    safe_platform,
                    safe_platform + ":%",
                    max(1, min(int(limit), 50)),
                ),
            ).fetchall()
        return [dict(row) for row in rows]

    def discard_unacknowledged(self, task_id: str) -> bool:
        """Remove only a pristine job that failed post-commit queue validation."""
        with self._connection() as conn:
            cur = conn.execute(
                """
                DELETE FROM social_research_tasks
                WHERE task_id=? AND status='queued' AND revision=1
                  AND research_attempt_count=0 AND result_text=''
                  AND delivery_state='pending' AND delivery_phase='not_ready'
                """,
                (str(task_id or "")[:160],),
            )
        return cur.rowcount == 1

    def validate_queued_task(self, task_id: str) -> tuple[bool, str]:
        row = self.get(task_id)
        if not row:
            return False, "durable task commit missing"
        if str(row.get("status") or "") != "queued":
            return False, "durable task is not queued"
        if str(row.get("correlation_schema_version") or "") != SOCIAL_CORRELATION_SCHEMA_VERSION:
            return False, "durable delivery identity missing"
        if not str(row.get("canonical_persisted_session_id") or ""):
            return False, "canonical persisted session missing"
        if not str(row.get("delivery_chat_key") or ""):
            return False, "durable chat correlation missing"
        if not (str(row.get("canonical_url") or "") or str(row.get("canonical_source_id") or "")):
            return False, "research source missing"
        if str(row.get("capture_status") or "").casefold() not in {
            "created", "existing", "enriched", "already_captured", "captured"
        }:
            return False, "source capture was not committed"
        return True, ""

    def cancel_task(
        self, task_id: str, *, now: Optional[float] = None
    ) -> Optional[dict[str, Any]]:
        now = float(now if now is not None else time.time())
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM social_research_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            if row is None or row["status"] in {"cancelled"} or row["delivery_state"] == "delivered":
                conn.commit()
                return None
            conn.execute(
                """
                UPDATE social_research_tasks
                SET status='cancelled', research_state='cancelled',
                    delivery_phase='cancelled', delivery_state='suppressed',
                    notification_state='not_required', lease_owner=NULL,
                    lease_expires_at=NULL, updated_at=?, completed_at=COALESCE(completed_at, ?)
                WHERE task_id=?
                """,
                (now, now, task_id),
            )
            updated = conn.execute(
                "SELECT * FROM social_research_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            conn.commit()
        return dict(updated) if updated else None

    def resume_task(
        self, task_id: str, *, reason: str = "operator_resume",
        now: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        """Resume the same durable row while preserving its prior failure audit."""
        now = float(now if now is not None else time.time())
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM social_research_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            if row is None or row["status"] == "cancelled" or row["delivery_state"] == "delivered":
                conn.commit()
                return None
            try:
                history = json.loads(row["recovery_history_json"] or "[]")
            except (TypeError, ValueError):
                history = []
            history.append({
                "at": now,
                "reason": _bounded_text(reason, 80),
                "prior_status": str(row["status"] or ""),
                "prior_research_state": str(row["research_state"] or ""),
                "prior_delivery_phase": str(row["delivery_phase"] or ""),
                "prior_retry_count": int(row["retry_count"] or 0),
                "prior_delivery_retry_count": int(row["delivery_retry_count"] or 0),
                "prior_error": _bounded_text(
                    row["delivery_last_error"] or row["result_text"], 300
                ),
            })
            has_result = bool(str(row["result_text"] or "").strip()) and not str(
                row["result_text"] or ""
            ).startswith("Research worker failed:")
            if has_result and str(row["research_state"] or "") in {
                "succeeded", "checkpointed"
            }:
                status = str(row["status"] or "completed")
                research_state = str(row["research_state"])
                delivery_phase = "pending"
            else:
                status = "queued"
                research_state = "queued"
                delivery_phase = "not_ready"
            conn.execute(
                """
                UPDATE social_research_tasks
                SET status=?, research_state=?, delivery_phase=?,
                    delivery_state='pending', notification_state='not_required',
                    notification_claimed_at=NULL, notification_retry_count=0,
                    notification_last_error='', lease_owner=NULL,
                    lease_expires_at=NULL, retry_count=0, next_attempt_at=0,
                    delivery_claimed_at=NULL, delivery_retry_count=0,
                    delivery_last_error='', recovery_count=recovery_count+1,
                    recovery_history_json=?, revision=revision+1,
                    updated_at=?, completed_at=CASE WHEN ?='queued' THEN NULL ELSE completed_at END
                WHERE task_id=?
                """,
                (
                    status, research_state, delivery_phase,
                    _canonical_json(history[-20:]), now, status, task_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM social_research_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            conn.commit()
        return dict(updated) if updated else None

    def repair_correlation(
        self,
        task_id: str,
        delivery_identity: dict[str, Any],
        *,
        evidence: str,
        now: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        """Repair one legacy row only after the caller proves a unique route."""
        identity = _validated_delivery_identity(delivery_identity)
        now = float(now if now is not None else time.time())
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM social_research_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            if row is None:
                conn.commit()
                return None
            try:
                audit = json.loads(row["correlation_audit_json"] or "[]")
            except (TypeError, ValueError):
                audit = []
            audit.append({
                "at": now,
                "version": identity["correlation_schema_version"],
                "evidence": _bounded_text(evidence, 300),
                "prior_session_sha256": hashlib.sha256(
                    str(row["session_id"] or "").encode("utf-8", "replace")
                ).hexdigest()[:16],
            })
            conn.execute(
                """
                UPDATE social_research_tasks
                SET session_id=?, canonical_persisted_session_id=?,
                    correlation_schema_version=?, delivery_platform=?,
                    delivery_adapter_name=?, delivery_chat_key=?,
                    source_fingerprint=CASE WHEN source_fingerprint='' THEN ? ELSE source_fingerprint END,
                    delivery_route=?, delivery_channel=?, reply_metadata_json=?,
                    correlation_validated_at=?, correlation_repaired_at=?,
                    correlation_audit_json=?, updated_at=?
                WHERE task_id=?
                """,
                (
                    identity["canonical_persisted_session_id"],
                    identity["canonical_persisted_session_id"],
                    identity["correlation_schema_version"], identity["platform"],
                    identity["adapter_name"], identity["delivery_chat_key"],
                    identity["source_fingerprint"], identity["delivery_route"],
                    identity["delivery_channel"],
                    _canonical_json(identity["reply_metadata"]),
                    identity["validated_at"], now,
                    _canonical_json(audit[-20:]), now, task_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM social_research_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            conn.commit()
        return dict(updated) if updated else None

    def append_continuation(
        self, task_id: str, instruction: str, *, constraints: Optional[Iterable[Any]] = None,
        now: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        now = float(now if now is not None else time.time())
        addition = _bounded_text(instruction, 4_000)
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM social_research_tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if row is None or row["status"] not in {"queued", "running", "retry", "partial"}:
                conn.commit()
                return None
            prior = str(row["instruction"] or "")
            if not addition or addition in prior:
                merged = prior
            else:
                separator = "\n\nFollow-up instruction:\n"
                prior_budget = max(0, 12_000 - len(separator) - len(addition))
                retained_prior = prior[:prior_budget].rstrip()
                merged = retained_prior + separator + addition
            prior_constraints = json.loads(row["constraints_json"] or "[]")
            for value in constraints or ():
                clean = _bounded_text(value, 120)
                if clean and clean not in prior_constraints:
                    prior_constraints.append(clean)
            status = "queued" if row["status"] != "running" else "running"
            conn.execute(
                """
                UPDATE social_research_tasks
                SET instruction = ?, constraints_json = ?, revision = revision + 1,
                    status = ?,
                    research_state = CASE
                        WHEN status='running' THEN 'running' ELSE 'queued' END,
                    delivery_phase = CASE
                        WHEN delivery_state='claimed' THEN delivery_phase ELSE 'not_ready' END,
                    completed_at = CASE WHEN status='partial' THEN NULL ELSE completed_at END,
                    retry_count = CASE WHEN status='partial' THEN 0 ELSE retry_count END,
                    updated_at = ?, next_attempt_at = 0
                WHERE task_id = ?
                """,
                (merged, _canonical_json(prior_constraints[-24:]), status, now, task_id),
            )
            updated = conn.execute(
                "SELECT * FROM social_research_tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            conn.commit()
        return dict(updated) if updated else None

    def cancel_active(self, session_id: str, *, now: Optional[float] = None) -> Optional[dict[str, Any]]:
        now = float(now if now is not None else time.time())
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT * FROM social_research_tasks
                WHERE session_id = ? AND status IN ('queued','running','retry','partial')
                ORDER BY updated_at DESC LIMIT 1
                """,
                (_bounded_text(session_id, 160),),
            ).fetchone()
            if row is None:
                conn.commit()
                return None
            conn.execute(
                """
                UPDATE social_research_tasks
                SET status='cancelled', research_state='cancelled',
                    delivery_phase='cancelled', delivery_state='suppressed',
                    notification_state='not_required', lease_owner=NULL,
                    lease_expires_at=NULL, updated_at=?, completed_at=?
                WHERE task_id=?
                """,
                (now, now, row["task_id"]),
            )
            conn.commit()
            updated = conn.execute(
                "SELECT * FROM social_research_tasks WHERE task_id=?", (row["task_id"],)
            ).fetchone()
        return dict(updated) if updated else None

    def claim_next(
        self, worker_id: str, *, lease_seconds: float = 1800.0,
        now: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        now = float(now if now is not None else time.time())
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT * FROM social_research_tasks
                WHERE status IN ('queued','retry','running')
                  AND research_state IN ('queued','running')
                  AND next_attempt_at <= ?
                  AND (status != 'running' OR lease_expires_at IS NULL OR lease_expires_at <= ?)
                  AND expires_at > ?
                  AND delivery_state != 'claimed'
                  AND (reconciliation_lease_expires_at IS NULL
                       OR reconciliation_lease_expires_at <= ?)
                ORDER BY created_at LIMIT 1
                """,
                (now, now, now, now),
            ).fetchone()
            if row is None:
                conn.commit()
                return None
            conn.execute(
                """
                UPDATE social_research_tasks
                SET status='running', research_state='running',
                    research_attempt_count=research_attempt_count+1,
                    lease_owner=?, lease_expires_at=?,
                    claimed_revision=revision, updated_at=?
                WHERE task_id=?
                """,
                (worker_id[:128], now + max(30.0, lease_seconds), now, row["task_id"]),
            )
            claimed = conn.execute(
                "SELECT * FROM social_research_tasks WHERE task_id=?", (row["task_id"],)
            ).fetchone()
            conn.commit()
        return dict(claimed) if claimed else None

    def finish(
        self, task_id: str, worker_id: str, result_text: str, *,
        partial: bool = False, unresolved: Optional[Iterable[Any]] = None,
        now: Optional[float] = None,
    ) -> str:
        now = float(now if now is not None else time.time())
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM social_research_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            if row is None or row["lease_owner"] != worker_id or row["status"] != "running":
                conn.commit()
                return "lost_claim"
            if int(row["revision"]) != int(row["claimed_revision"]):
                conn.execute(
                    """
                    UPDATE social_research_tasks
                    SET status='queued', research_state='queued',
                        delivery_phase='not_ready', lease_owner=NULL,
                        lease_expires_at=NULL, updated_at=?, next_attempt_at=0
                    WHERE task_id=?
                    """,
                    (now, task_id),
                )
                conn.commit()
                return "requeued_for_continuation"
            status = "partial" if partial else "completed"
            research_state = "checkpointed" if partial else "succeeded"
            unresolved_json = _canonical_json([
                _bounded_text(value, 300) for value in (unresolved or ())
                if _bounded_text(value, 300)
            ][:24])
            conn.execute(
                """
                UPDATE social_research_tasks
                SET status=?, result_text=?, unresolved_json=?, lease_owner=NULL,
                    lease_expires_at=NULL, research_state=?,
                    delivery_state='pending', delivery_phase='pending',
                    delivery_claimed_at=NULL, delivery_retry_count=0,
                    delivery_last_error='', reconciliation_state='pending',
                    notification_state='not_required', notification_claimed_at=NULL,
                    notification_retry_count=0, notification_last_error='',
                    last_error_category='',
                    reconciliation_retry_count=0,
                    reconciliation_next_attempt_at=0,
                    reconciliation_claimed_revision=NULL,
                    reconciliation_lease_expires_at=NULL,
                    updated_at=?, completed_at=?
                WHERE task_id=?
                """,
                (
                    status, _bounded_text(result_text, 32_000), unresolved_json,
                    research_state, now, now, task_id,
                ),
            )
            conn.commit()
            return status

    def retry_or_fail(
        self, task_id: str, worker_id: str, error: Any, *, max_retries: int = 2,
        now: Optional[float] = None,
    ) -> str:
        now = float(now if now is not None else time.time())
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM social_research_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            if row is None or row["lease_owner"] != worker_id:
                conn.commit()
                return "lost_claim"
            retry_count = int(row["retry_count"] or 0) + 1
            if retry_count <= max_retries and row["status"] != "cancelled":
                status = "retry"
                research_state = "queued"
                next_attempt = now + min(300.0, 15.0 * (2 ** (retry_count - 1)))
                delivery_phase = "not_ready"
                notification = "not_required"
            else:
                status = "failed"
                research_state = "failed"
                next_attempt = 0
                delivery_phase = "pending"
                notification = "pending"
            conn.execute(
                """
                UPDATE social_research_tasks
                SET status=?, retry_count=?, next_attempt_at=?, result_text=?,
                    research_state=?, delivery_state='pending', delivery_phase=?,
                    notification_state=?, notification_claimed_at=NULL,
                    last_error_category='failed_research',
                    lease_owner=NULL, lease_expires_at=NULL,
                    updated_at=?, completed_at=CASE WHEN ?='failed' THEN ? ELSE completed_at END
                WHERE task_id=?
                """,
                (
                    status, retry_count, next_attempt,
                    _bounded_text(f"Research worker failed: {error}", 1_000),
                    research_state, delivery_phase, notification,
                    now, status, now, task_id,
                ),
            )
            conn.commit()
            return status

    def claim_delivery(self, task_id: str, *, now: Optional[float] = None) -> Optional[dict[str, Any]]:
        """Claim final delivery at most once.

        The claim is durable *before* adapter I/O.  That favors at-most-once
        delivery over a duplicate after a process crash in the narrow interval
        between a successful platform send and the SQLite commit.
        """

        now = float(now if now is not None else time.time())
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT * FROM social_research_tasks
                WHERE task_id=? AND status IN ('completed','partial')
                  AND research_state IN ('succeeded','checkpointed')
                  AND delivery_state='pending'
                  AND delivery_phase IN ('pending','retrying')
                """,
                (task_id,),
            ).fetchone()
            if row is None:
                conn.commit()
                return None
            conn.execute(
                """
                UPDATE social_research_tasks
                SET delivery_state='claimed', delivery_phase='pending',
                    delivery_claimed_at=?, updated_at=?
                WHERE task_id=? AND delivery_state='pending'
                """,
                (now, now, task_id),
            )
            conn.commit()
        return dict(row)

    def claim_failure_notification(
        self, task_id: str, *, now: Optional[float] = None
    ) -> Optional[dict[str, Any]]:
        """Claim the one user-visible research-failure notice durably."""
        now = float(now if now is not None else time.time())
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT * FROM social_research_tasks
                WHERE task_id=? AND status='failed' AND research_state='failed'
                  AND notification_state IN ('pending','retrying')
                  AND delivery_state='pending'
                  AND delivery_phase IN ('pending','retrying')
                  AND next_attempt_at <= ?
                """,
                (task_id, now),
            ).fetchone()
            if row is None:
                conn.commit()
                return None
            conn.execute(
                """
                UPDATE social_research_tasks
                SET notification_state='claimed', notification_claimed_at=?,
                    delivery_state='claimed', delivery_claimed_at=?, updated_at=?
                WHERE task_id=? AND notification_state IN ('pending','retrying')
                  AND delivery_state='pending'
                """,
                (now, now, now, task_id),
            )
            conn.commit()
        return dict(row)

    def next_pending_notification(
        self, *, now: Optional[float] = None
    ) -> Optional[dict[str, Any]]:
        now = float(now if now is not None else time.time())
        with self._connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM social_research_tasks
                WHERE status='failed' AND research_state='failed'
                  AND notification_state IN ('pending','retrying')
                  AND delivery_state='pending'
                  AND delivery_phase IN ('pending','retrying')
                  AND next_attempt_at <= ?
                  AND notification_retry_count <= 3
                ORDER BY completed_at, created_at LIMIT 1
                """,
                (now,),
            ).fetchone()
        return dict(row) if row else None

    def recover_stale_delivery_claims(
        self, *, older_than: float = 600.0, now: Optional[float] = None
    ) -> int:
        """Make ambiguous stale sends visible without risking a duplicate."""
        now = float(now if now is not None else time.time())
        cutoff = now - max(30.0, float(older_than))
        with self._connection() as conn:
            cur = conn.execute(
                """
                UPDATE social_research_tasks
                SET delivery_state='pending', delivery_phase='blocked',
                    notification_state=CASE
                        WHEN status='failed' THEN 'blocked' ELSE notification_state END,
                    notification_last_error=CASE
                        WHEN status='failed' THEN 'ambiguous stale delivery claim'
                        ELSE notification_last_error END,
                    delivery_last_error='ambiguous stale delivery claim',
                    updated_at=?
                WHERE delivery_state='claimed' AND delivery_claimed_at IS NOT NULL
                  AND delivery_claimed_at <= ?
                """,
                (now, cutoff),
            )
        return int(cur.rowcount)

    def mark_delivered(self, task_id: str, *, now: Optional[float] = None) -> bool:
        now = float(now if now is not None else time.time())
        with self._connection() as conn:
            cur = conn.execute(
                """
                UPDATE social_research_tasks
                SET delivery_state='delivered', delivery_phase='delivered',
                    notification_state=CASE WHEN status='failed' THEN 'delivered' ELSE notification_state END,
                    updated_at=?
                WHERE task_id=? AND delivery_state='claimed'
                """,
                (now, task_id),
            )
        return cur.rowcount == 1

    def release_failed_delivery(
        self, task_id: str, *, retry_delay: float = 15.0,
        max_retries: int = 3, error: Any = "adapter rejected delivery",
        now: Optional[float] = None,
    ) -> str:
        """Bound retries to explicit, known-unsent adapter rejections."""
        now = float(now if now is not None else time.time())
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT delivery_retry_count FROM social_research_tasks "
                "WHERE task_id=? AND delivery_state='claimed'",
                (task_id,),
            ).fetchone()
            if row is None:
                conn.commit()
                return "lost_claim"
            retry_count = int(row["delivery_retry_count"] or 0) + 1
            if retry_count <= max_retries:
                state = "pending"
                phase = "retrying"
                next_attempt = now + max(
                    1.0, min(300.0, retry_delay * (2 ** (retry_count - 1)))
                )
            else:
                # Keep the result visible and recoverable.  A blocked phase is
                # terminal for automatic retries, never silent suppression.
                state = "blocked"
                phase = "blocked"
                next_attempt = 0.0
            conn.execute(
                """
                UPDATE social_research_tasks SET delivery_state='pending',
                    delivery_phase=?,
                    delivery_retry_count=?, delivery_last_error=?,
                    notification_state=CASE
                        WHEN status='failed' AND ?='blocked' THEN 'blocked'
                        WHEN status='failed' THEN 'retrying'
                        ELSE notification_state END,
                    notification_retry_count=CASE
                        WHEN status='failed' THEN ? ELSE notification_retry_count END,
                    notification_last_error=CASE
                        WHEN status='failed' THEN ? ELSE notification_last_error END,
                    next_attempt_at=?, updated_at=?
                WHERE task_id=? AND delivery_state='claimed'
                """,
                (
                    phase,
                    retry_count,
                    _bounded_text(error, 300),
                    state,
                    retry_count,
                    _bounded_text(error, 300),
                    next_attempt,
                    now,
                    task_id,
                ),
            )
            conn.commit()
        return state

    def next_pending_delivery(
        self, *, now: Optional[float] = None
    ) -> Optional[dict[str, Any]]:
        now = float(now if now is not None else time.time())
        with self._connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM social_research_tasks
                WHERE status IN ('completed','partial')
                  AND research_state IN ('succeeded','checkpointed')
                  AND delivery_state='pending'
                  AND delivery_phase IN ('pending','retrying')
                  AND next_attempt_at <= ?
                  AND delivery_retry_count <= 3
                ORDER BY completed_at, created_at LIMIT 1
                """,
                (now,),
            ).fetchone()
        return dict(row) if row else None

    def get(self, task_id: str) -> Optional[dict[str, Any]]:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM social_research_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
        return dict(row) if row else None

    def claim_reconciliation(
        self, task_id: Optional[str] = None, *, lease_seconds: float = 60.0,
        now: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        now = float(now if now is not None else time.time())
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            params: list[Any] = [now, now]
            task_filter = ""
            if task_id:
                task_filter = " AND task_id=?"
                params.append(task_id)
            row = conn.execute(
                """
                SELECT * FROM social_research_tasks
                WHERE status IN ('completed','partial','failed')
                  AND delivery_state='delivered'
                  AND reconciliation_state='pending'
                  AND reconciliation_next_attempt_at <= ?
                  AND (reconciliation_lease_expires_at IS NULL
                       OR reconciliation_lease_expires_at <= ?)
                """ + task_filter + " ORDER BY completed_at, created_at LIMIT 1",
                tuple(params),
            ).fetchone()
            if row is None:
                conn.commit()
                return None
            conn.execute(
                """
                UPDATE social_research_tasks
                SET reconciliation_claimed_revision=revision,
                    reconciliation_lease_expires_at=?, updated_at=?
                WHERE task_id=?
                """,
                (now + max(15.0, lease_seconds), now, row["task_id"]),
            )
            claimed = conn.execute(
                "SELECT * FROM social_research_tasks WHERE task_id=?",
                (row["task_id"],),
            ).fetchone()
            conn.commit()
        return dict(claimed) if claimed else None

    def mark_reconciled(
        self, task_id: str, *, expected_revision: int, required: bool = True,
        now: Optional[float] = None,
    ) -> str:
        now = float(now if now is not None else time.time())
        state = "completed" if required else "not_required"
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT revision, reconciliation_claimed_revision "
                "FROM social_research_tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()
            if row is None or int(row["reconciliation_claimed_revision"] or -1) != int(expected_revision):
                conn.commit()
                return "lost_claim"
            stale = int(row["revision"]) != int(expected_revision)
            conn.execute(
                """
                UPDATE social_research_tasks SET reconciliation_state=?,
                    reconciliation_next_attempt_at=0,
                    reconciliation_claimed_revision=NULL,
                    reconciliation_lease_expires_at=NULL, updated_at=?
                WHERE task_id=? AND delivery_state='delivered'
                """,
                (state, now, task_id),
            )
            conn.commit()
        return "stale_revision" if stale else state

    def defer_reconciliation(
        self, task_id: str, *, expected_revision: int,
        now: Optional[float] = None,
    ) -> str:
        now = float(now if now is not None else time.time())
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT revision, reconciliation_retry_count, "
                "reconciliation_claimed_revision FROM social_research_tasks "
                "WHERE task_id=? AND delivery_state='delivered' "
                "AND reconciliation_state='pending'",
                (task_id,),
            ).fetchone()
            if row is None:
                conn.commit()
                return "lost_claim"
            if int(row["reconciliation_claimed_revision"] or -1) != int(expected_revision):
                conn.commit()
                return "lost_claim"
            if int(row["revision"]) != int(expected_revision):
                conn.execute(
                    """
                    UPDATE social_research_tasks SET reconciliation_state='completed',
                        reconciliation_claimed_revision=NULL,
                        reconciliation_lease_expires_at=NULL, updated_at=?
                    WHERE task_id=?
                    """,
                    (now, task_id),
                )
                conn.commit()
                return "stale_revision"
            retries = int(row["reconciliation_retry_count"] or 0) + 1
            next_attempt = now + min(3600.0, 15.0 * (2 ** min(retries - 1, 8)))
            conn.execute(
                """
                UPDATE social_research_tasks SET reconciliation_retry_count=?,
                    reconciliation_next_attempt_at=?,
                    reconciliation_claimed_revision=NULL,
                    reconciliation_lease_expires_at=NULL, updated_at=?
                WHERE task_id=?
                """,
                (retries, next_attempt, now, task_id),
            )
            conn.commit()
        return "pending"

    def next_pending_reconciliation(
        self, *, now: Optional[float] = None
    ) -> Optional[dict[str, Any]]:
        now = float(now if now is not None else time.time())
        with self._connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM social_research_tasks
                WHERE status IN ('completed','partial','failed')
                  AND delivery_state='delivered'
                  AND reconciliation_state='pending'
                  AND reconciliation_next_attempt_at <= ?
                ORDER BY completed_at, created_at LIMIT 1
                """,
                (now,),
            ).fetchone()
        return dict(row) if row else None

    def compact_delivered(self, task_id: str, *, now: Optional[float] = None) -> bool:
        """Reduce resolved/failed delivery rows to an idempotency tombstone."""
        now = float(now if now is not None else time.time())
        with self._connection() as conn:
            cur = conn.execute(
                """
                UPDATE social_research_tasks
                SET instruction='', canonical_url='', canonical_source_id='',
                    requested_actions_json='[]', constraints_json='[]',
                    expected_item_scope='', public_evidence_state='', result_text='',
                    unresolved_json='[]', pending_task_id='', updated_at=?
                WHERE task_id=? AND status IN ('completed','failed')
                  AND delivery_state='delivered'
                  AND reconciliation_state IN ('completed','not_required')
                """,
                (now, task_id),
            )
        return cur.rowcount == 1

    def counts(self) -> dict[str, int]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM social_research_tasks GROUP BY status"
            ).fetchall()
        return {str(row["status"]): int(row["n"]) for row in rows}

    def expire_and_compact(self, *, now: Optional[float] = None) -> dict[str, int]:
        """Expire abandoned work and remove old delivered terminal rows."""
        now = float(now if now is not None else time.time())
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            expired = conn.execute(
                """
                UPDATE social_research_tasks
                SET status='failed', result_text='Research task expired before completion.',
                    research_state='failed', delivery_state='pending',
                    delivery_phase='pending', notification_state='pending',
                    last_error_category='failed_research', lease_owner=NULL,
                    lease_expires_at=NULL, updated_at=?, completed_at=?
                WHERE expires_at <= ? AND status IN ('queued','running','retry')
                """,
                (now, now, now),
            ).rowcount
            # An ambiguous adapter exception keeps an at-most-once delivery
            # claimed so a restart cannot duplicate a message that may have
            # reached the platform. Retention still has to be bounded.
            expired_claims = conn.execute(
                """
                UPDATE social_research_tasks
                SET delivery_state='pending', delivery_phase='blocked',
                    notification_state=CASE
                        WHEN status='failed' THEN 'blocked' ELSE notification_state END,
                    delivery_last_error='ambiguous expired delivery claim', updated_at=?
                WHERE expires_at <= ?
                  AND status IN ('completed','partial','failed')
                  AND delivery_state='claimed'
                """,
                (now, now),
            ).rowcount
            compacted = conn.execute(
                """
                DELETE FROM social_research_tasks
                WHERE expires_at <= ?
                  AND status IN ('completed','partial','failed','cancelled')
                  AND (
                      delivery_state='delivered'
                      OR (status='cancelled' AND delivery_state='suppressed')
                  )
                  AND completed_at <= ?
                """,
                (now, now - 7 * 86400),
            ).rowcount
        return {
            "expired": int(expired + expired_claims),
            "compacted": int(compacted),
        }
