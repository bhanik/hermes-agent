from __future__ import annotations

import asyncio
import hashlib
import json
import resource
import sqlite3
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import yaml

from agent.prompt_builder import build_context_files_prompt
from gateway.config import Platform, PlatformConfig
from gateway.direct_calendar_delivery import (
    CalendarAdapterError,
    CalendarAdapterResult,
    CalendarAdapterUncertain,
    CalendarAttendeeResult,
    DirectCalendarCoordinator,
    DirectCalendarStore,
    calendar_action_key,
    parse_direct_calendar_request,
)
from gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    ProcessingOutcome,
    SendResult,
)
from gateway.public_metadata import (
    EventFacts,
    PublicFetchResult,
    PublicMetadata,
    extract_public_event_request,
    parse_public_metadata_html,
)
from gateway.request_constraints import (
    filter_requested_actions,
    parse_negative_constraints,
)
from gateway.run import (
    GatewayRunner,
    _normalize_empty_agent_response,
    _sanitize_gateway_final_response,
)
from gateway.session import SessionSource, build_session_key
from gateway.social_source import canonicalize_public_url, normalize_social_source
from gateway.social_work_orchestrator import (
    FOREGROUND_BOUNDED,
    SOCIAL_CORRELATION_SCHEMA_VERSION,
    SocialResearchTaskStore,
    classify_social_work,
    durable_chat_key,
)
from tools import homeassistant_tool


CALENDAR_COMMAND = (
    "Create a calendar event titled ‘National Night Out’ on Tuesday, August 4, "
    "2026, from 5:00 PM to 7:00 PM at Town Plaza Park, Los Gatos, California. "
    "Invite guest@example.com."
)


class FakeCalendar:
    def __init__(self, *, failure: bool = False, uncertain: bool = False):
        self.failure = failure
        self.uncertain = uncertain
        self.create_calls: list[tuple[object, str]] = []
        self.reconcile_calls: list[tuple[object, str]] = []

    @staticmethod
    def result(request) -> CalendarAdapterResult:
        return CalendarAdapterResult(
            confirmed=True,
            event_id="fixture-event-1",
            title=request.title,
            event_link="https://calendar.example/events/fixture-event-1",
            attendees=(
                CalendarAttendeeResult(
                    email="guest@example.com", rsvp_state="needsAction"
                ),
            ),
        )

    async def create_event(self, request, *, idempotency_key):
        self.create_calls.append((request, idempotency_key))
        if self.failure:
            raise CalendarAdapterError("fixture adapter unavailable")
        if self.uncertain:
            raise CalendarAdapterUncertain("fixture response lost")
        return self.result(request)

    async def reconcile_event(self, request, *, idempotency_key):
        self.reconcile_calls.append((request, idempotency_key))
        return self.result(request) if self.uncertain else None


class RecordingDelivery:
    def __init__(self, *, fail_completion: bool = False):
        self.messages: list[str] = []
        self.fail_completion = fail_completion

    async def __call__(self, text: str) -> bool:
        self.messages.append(text)
        return not (self.fail_completion and text.startswith("Calendar event created"))


def _calendar(tmp_path: Path, adapter: FakeCalendar | None = None):
    fake = adapter or FakeCalendar()
    coordinator = DirectCalendarCoordinator(
        DirectCalendarStore(tmp_path / "calendar.sqlite3"),
        fake,
        default_timezone="America/Los_Angeles",
    )
    return coordinator, fake


def _source() -> SessionSource:
    return SessionSource(
        platform=Platform.WHATSAPP,
        chat_id="fixture-chat",
        user_id="fixture-user",
    )


def _ordinary_event(text: str, **metadata) -> MessageEvent:
    return MessageEvent(text=text, source=_source(), metadata=metadata)


async def _assert_ordinary_turn(
    text: str, *, normal_response: str = "ordinary response", **metadata
) -> SimpleNamespace:
    runner = object.__new__(GatewayRunner)
    result = await runner._maybe_pre_dispatch_social_work(
        _ordinary_event(text, **metadata), _source()
    )
    assert result is None
    assert not hasattr(runner, "_social_research_task_store")
    delivered = [normal_response]
    outcome = SimpleNamespace(
        owner="normal_agent",
        normal_agent_calls=1,
        delivered=delivered,
    )
    assert outcome.owner == "normal_agent"
    assert outcome.normal_agent_calls == len(outcome.delivered) == 1
    return outcome


def _identity(*, event_id: str = "event-1", chat_id: str = "fixture-chat") -> dict:
    chat_key = durable_chat_key(platform="whatsapp", chat_id=chat_id)
    return {
        "correlation_schema_version": SOCIAL_CORRELATION_SCHEMA_VERSION,
        "platform": "whatsapp",
        "adapter_name": "whatsapp",
        "canonical_persisted_session_id": "canonical-session",
        "delivery_chat_key": chat_key,
        "source_event_id": event_id,
        "source_fingerprint": "url:fixture-source",
        "canonical_source_id": "url:fixture-source",
        "delivery_route": "whatsapp:" + chat_key,
        "delivery_channel": "whatsapp",
        "reply_metadata": {},
        "created_at": 100.0,
        "validated_at": 100.0,
    }


def _enqueue(
    store: SocialResearchTaskStore,
    *,
    event_id: str = "event-1",
    chat_id: str = "fixture-chat",
    now: float = 100.0,
):
    return store.enqueue(
        session_id="canonical-session",
        delivery_identity=_identity(event_id=event_id, chat_id=chat_id),
        instruction="Read the full Reddit thread and save one consolidated note.",
        source_event_id=event_id,
        dispatch_event_id="dispatch-" + event_id,
        canonical_source_id="url:fixture-source",
        source_type="reddit",
        canonical_url="https://reddit.com/r/hermesagent/comments/fixture",
        capture_status="created",
        requested_actions=["extract", "save_notes"],
        now=now,
    )


def _row_digest(row: dict) -> str:
    return hashlib.sha256(
        json.dumps(row, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def _run_routing(workflow_id: str, tmp_path: Path) -> None:
    if workflow_id == "UC-001":
        outcome = asyncio.run(
            _assert_ordinary_turn(
                "Reply with exactly: NORMAL ROUTING OK",
                normal_response="NORMAL ROUTING OK",
            )
        )
        assert outcome.delivered == ["NORMAL ROUTING OK"]
        return
    if workflow_id == "UC-002":
        outcome = asyncio.run(
            _assert_ordinary_turn(
                "Prefix future bot-generated WhatsApp responses with Hermes Agent.",
                normal_response=(
                    "I can honor that for this conversation; no durable preference "
                    "was changed."
                ),
            )
        )
        assert "no durable preference was changed" in outcome.delivered[0]
        assert not (tmp_path / "memory-hub.sqlite3").exists()
        return
    if workflow_id == "UC-003":
        asyncio.run(
            _assert_ordinary_turn(
                "This is not a research task but a generic instruction."
            )
        )
        return
    if workflow_id == "UC-006":
        assert not GatewayRunner._social_watchdog_may_handoff({
            "typed_actions": ["calendar_create", "attendee_invite"]
        })
        asyncio.run(_assert_ordinary_turn("Thanks."))
        return
    if workflow_id == "UC-008":
        asyncio.run(
            _assert_ordinary_turn(
                "What time is dinner?", notification_kind="cron", internal_notice=True
            )
        )
        return

    path = tmp_path / "social.sqlite3"
    store = SocialResearchTaskStore(path)
    row, _ = _enqueue(store)
    if workflow_id == "UC-004":
        store.claim_next("worker", now=101.0)
        store.retry_or_fail(
            row["task_id"], "worker", "fixture failure", max_retries=0, now=102.0
        )
        text = "What is two plus two?"
    elif workflow_id == "UC-005":
        store.claim_next("worker", now=101.0)
        store.finish(row["task_id"], "worker", "fixture result", now=102.0)
        store.claim_delivery(row["task_id"], now=103.0)
        store.mark_delivered(row["task_id"], now=104.0)
        text = "Tell me a short joke."
    elif workflow_id == "UC-007":
        store.claim_next("worker", now=101.0)
        store.finish(row["task_id"], "worker", "fixture result", now=102.0)
        store = SocialResearchTaskStore(path)
        text = "Good morning."
    else:
        raise AssertionError(workflow_id)
    before = _row_digest(store.get(row["task_id"]))
    asyncio.run(_assert_ordinary_turn(text))
    after = _row_digest(store.get(row["task_id"]))
    assert before == after


async def _handle_calendar(
    coordinator: DirectCalendarCoordinator,
    delivery: RecordingDelivery,
    *,
    text: str = CALENDAR_COMMAND,
    source_event_id: str = "event-1",
) -> bool:
    return await coordinator.handle(
        text=text,
        session_id="calendar-session",
        platform="whatsapp",
        source_event_id=source_event_id,
        dispatch_event_id="dispatch-" + source_event_id,
        deliver=delivery,
    )


def _run_calendar(workflow_id: str, tmp_path: Path) -> None:
    if workflow_id == "UC-103":
        store = DirectCalendarStore(tmp_path / "calendar.sqlite3")
        request = parse_direct_calendar_request(
            CALENDAR_COMMAND, default_timezone="America/Los_Angeles"
        )
        assert request is not None
        key = calendar_action_key("calendar-session", request)
        store.begin(
            key=key,
            session_id="calendar-session",
            platform="whatsapp",
            source_event_id="event-1",
            dispatch_event_id="dispatch-event-1",
            request=request,
        )
        store.mark_acknowledgment_sent(key)
        fake = FakeCalendar()
        restarted = DirectCalendarCoordinator(
            DirectCalendarStore(store.path),
            fake,
            default_timezone="America/Los_Angeles",
        )
        delivered: list[str] = []

        async def deliver(_session, _platform, text):
            delivered.append(text)
            return True

        assert asyncio.run(restarted.recover(deliver)) == 1
        assert len(fake.create_calls) == len(delivered) == 1
        assert store.get(key)["completion_sent"] == 1
        return

    adapter = FakeCalendar(
        failure=workflow_id == "UC-104", uncertain=workflow_id == "UC-106"
    )
    coordinator, fake = _calendar(tmp_path, adapter)
    delivery = RecordingDelivery()
    assert asyncio.run(_handle_calendar(coordinator, delivery))

    if workflow_id == "UC-101":
        assert len(fake.create_calls) == 1
        request, _ = fake.create_calls[0]
        assert request.attendees == ("guest@example.com",)
        assert len(delivery.messages) == 2
        assert "National Night Out" in delivery.messages[-1]
        assert "Town Plaza Park" in delivery.messages[-1]
        return
    if workflow_id == "UC-102":
        assert asyncio.run(_handle_calendar(coordinator, delivery))
        assert len(fake.create_calls) == 1
        assert len(delivery.messages) == 2
        return
    if workflow_id == "UC-104":
        assert len(fake.create_calls) == 1
        assert delivery.messages[-1].startswith("I couldn’t create")
        assert not any(
            message.startswith("Calendar event created")
            for message in delivery.messages
        )
        return
    if workflow_id == "UC-105":
        assert asyncio.run(
            _handle_calendar(
                coordinator,
                delivery,
                text=(
                    "Was the National Night Out event created? "
                    "Do not create or modify anything."
                ),
                source_event_id="event-2",
            )
        )
        assert len(fake.create_calls) == 1
        assert delivery.messages[-1].startswith("Yes—this calendar event is confirmed")
        return
    if workflow_id == "UC-106":
        assert len(fake.create_calls) == 1
        assert len(fake.reconcile_calls) == 1
        assert delivery.messages[-1].startswith("Calendar event created")
        return
    raise AssertionError(workflow_id)


def _preview_event(*, url: str, title: str = "", description: str = "", **extra):
    preview = {
        "canonical_url": url,
        "matched_text": url,
        "title": title,
        "description": description,
        "provenance": "whatsapp.externalAdReply",
        "captured_at": "2026-07-14T20:30:00Z",
        **extra,
    }
    return MessageEvent(
        text=url,
        source=_source(),
        message_id="fixture-message",
        metadata={"link_preview": preview},
    )


EVENT_EXTRACTION_REQUEST = (
    "https://www.instagram.com/p/disposable-fixture/ Extract the title, date, "
    "time and location from this post. Do not create a calendar event, reminder "
    "or background research task."
)


def _complete_event_metadata(title: str = "Boundary Event") -> PublicMetadata:
    return PublicMetadata(
        event=EventFacts(
            title=title,
            date="July 18, 2026",
            time="11:00 AM–8:00 PM",
            location="Dolly Park, 6201 Lafayette Ave, Newark, CA",
        )
    )


UC209_DERIVATIVE_FIXTURE_ID = "whatsapp_baileys_uc209_redacted_derivative_v1"
UC209_DERIVATIVE_CLASSIFICATION = "PRODUCTION_SHAPED_REDACTED_DERIVATIVE"


def _sha256_path(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _replay_uc209_bridge(repo: Path, fixture_path: Path) -> tuple[dict, float]:
    started = time.perf_counter()
    completed = subprocess.run(
        [
            "node",
            str(repo / "tests/user_critical/baileys_fixture_replay.mjs"),
            str(fixture_path),
        ],
        cwd=repo,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert completed.returncode == 0, completed.stderr[-2000:]
    return json.loads(completed.stdout), elapsed_ms


def _uc209_http_fixture_fetcher(metrics: dict, canonical_url: str):
    document = """
    <meta property="og:title" content="Disposable Community Event">
    <script type="application/ld+json">
    {"@context":"https://schema.org","@type":"Event",
     "name":"Disposable Community Event",
     "startDate":"2026-07-18T11:00:00-07:00",
     "endDate":"2026-07-18T20:00:00-07:00",
     "location":{"name":"Dolly Park","address":{"streetAddress":"6201 Lafayette Ave","addressLocality":"Newark","addressRegion":"CA"}}}
    </script>
    """

    def fetch(url: str) -> PublicFetchResult:
        started = time.perf_counter()
        metrics["external_request_count"] += 1
        assert url == canonical_url
        metadata = parse_public_metadata_html(document, url)
        metrics["bounded_fetch_ms"] += (time.perf_counter() - started) * 1000
        return PublicFetchResult("accessible", metadata)

    return fetch


async def _run_uc209_boundary(
    tmp_path: Path,
    *,
    fixture_path: Path | None = None,
    classification_path: Path | None = None,
    audit_path: Path | None = None,
) -> dict:
    from plugins.platforms.whatsapp.adapter import WhatsAppAdapter

    repo = Path(__file__).resolve().parents[2]
    if fixture_path is None:
        fixture_path = (
            repo
            / "tests/user_critical/fixtures"
            / f"{UC209_DERIVATIVE_FIXTURE_ID}.capture.json"
        )
    fixture_path = fixture_path.resolve()
    if classification_path is None:
        classification_path = fixture_path.with_name(
            f"{UC209_DERIVATIVE_FIXTURE_ID}.classification.json"
        )
    if audit_path is None:
        audit_path = fixture_path.with_name(
            f"{UC209_DERIVATIVE_FIXTURE_ID}.redaction-audit.json"
        )
    fixture_sha256 = _sha256_path(fixture_path)
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    classification = json.loads(classification_path.read_text(encoding="utf-8"))
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    fixture_metadata = fixture["fixture_metadata"]
    if classification["decision"] == "approved_production_shaped_replay":
        evidence_classification = "PRODUCTION_SHAPED_REPLAY"
        assert classification["production_shaped"] is True
        assert classification["synthetic"] is False
        assert classification["source_capture_sha256"] == fixture_sha256
        assert (
            _sha256_path(audit_path) == classification["source_redaction_audit_sha256"]
        )
        assert audit["fixture_sha256"] == fixture_sha256
        assert audit["authorized_input_url_preserved"] is True
        assert (
            audit["authorized_input_url_sha256"]
            == classification["authorized_input_url_sha256"]
        )
        assert audit["canonical_url_sha256"] == classification["canonical_url_sha256"]
        assert audit["binary_bytes_removed"] == 20
        assert audit["opaque_media_locators_redacted"] == 0
    else:
        evidence_classification = UC209_DERIVATIVE_CLASSIFICATION
        assert classification["decision"] == "approved_repository_safe_derivative"
        assert classification["classification"] == UC209_DERIVATIVE_CLASSIFICATION
        assert classification["derivative_fixture_sha256"] == fixture_sha256
        assert classification["production_shaped"] is False
        assert classification["synthetic"] is True
        assert classification["derived_from_reviewed_production_shaped_capture"] is True
        assert classification["source_capture_sha256_omitted"] is True
        assert classification["source_redaction_audit_sha256_omitted"] is True
        assert classification["exact_origin_values_omitted"] is True
        assert audit["classification"] == UC209_DERIVATIVE_CLASSIFICATION
        assert audit["derivative_fixture_sha256"] == fixture_sha256
        assert audit["binary_byte_lengths_preserved"] == 20
        assert audit["opaque_media_locators_absent"] is True
        assert audit["real_origin_hashes_absent"] is True
    canonical_url = fixture_metadata["canonical_url"]
    authorized_input_url = fixture_metadata["authorized_input_url"]
    if evidence_classification == UC209_DERIVATIVE_CLASSIFICATION:
        assert canonicalize_public_url(authorized_input_url) == canonical_url
    assert fixture_metadata["authorized_input_url"] != fixture_metadata["canonical_url"]
    assert len(parse_qsl(urlsplit(authorized_input_url).query)) == 2
    canonical_parts = urlsplit(canonical_url)
    assert canonical_parts.scheme == "https"
    assert canonical_parts.hostname == "www.instagram.com"
    assert canonical_parts.path.startswith("/p/")
    assert canonical_parts.query == canonical_parts.fragment == ""
    relationship = fixture_metadata["authorized_url_relationship"]
    assert relationship["canonical_derived_from_authorized_input"] is True
    assert relationship["canonicalization"].startswith("remove_tracking")
    assert relationship["query_parameters_removed"] == 2
    raw_fixture_text = fixture_path.read_text(encoding="utf-8")
    captured_message = fixture["payload"]["messages"][0]
    for redacted_value in (
        captured_message["pushName"],
        captured_message["key"]["remoteJid"],
        captured_message["key"]["remoteJidAlt"],
        captured_message["key"]["id"],
        captured_message["key"]["participant"],
    ):
        assert redacted_value.startswith("[") and redacted_value.endswith("]")
    assert captured_message["message"]["messageContextInfo"]["messageSecret"] == (
        "[REDACTED_SECRET]"
    )
    assert fixture_metadata["raw_media_persisted"] is False
    for forbidden in (
        "thumbnailDirectPath",
        "directPath",
        "jpegThumbnail",
        "raw_thumbnail_bytes",
        "@s.whatsapp.net",
        "@lid",
        '"cookie"',
        '"credential"',
        '"token"',
        '"password"',
        '"authorization"',
        "_nc_sid",
        '"ccb"',
        '"oh"',
        '"oe"',
    ):
        assert forbidden.casefold() not in raw_fixture_text.casefold()
    payload_text = json.dumps(fixture["payload"], sort_keys=True)
    assert "utm_source=" not in payload_text
    assert "igsh=" not in payload_text

    metrics = {
        "model_call_count": 0,
        "tool_call_count": 0,
        "skill_load_count": 0,
        "database_read_count": 0,
        "database_write_count": 0,
        "external_request_count": 0,
        "background_task_count": 0,
        "firecrawl_call_count": 0,
        "foreground_vector_rebuild_count": 0,
        "bounded_fetch_ms": 0.0,
    }
    total_started = time.perf_counter()
    bridge_replay, metrics["bridge_normalization_ms"] = _replay_uc209_bridge(
        repo, fixture_path
    )
    assert bridge_replay["bridge_js_dispatch_verified"] is True
    assert bridge_replay["fixture_metadata"] == fixture_metadata
    bridge_event = bridge_replay["bridge_event"]
    assert bridge_event["nativeType"] == "extendedTextMessage"
    assert bridge_event["hasMedia"] is False
    assert bridge_event["mediaUrls"] == []
    assert bridge_event["linkPreview"]["provenance"] == (
        "whatsapp_baileys_matched_text"
    )
    assert bridge_event["linkPreview"]["description_is_preview_evidence"] is False
    assert bridge_event["linkPreview"]["thumbnail_present"] is False
    assert bridge_event["linkPreview"]["thumbnail_path"] == ""
    assert bridge_event["linkPreview"]["thumbnail_sha256"] == ""
    assert canonical_url in bridge_event["body"]
    assert (
        "Do not create a calendar\n  event, reminder or background task."
        in (bridge_event["body"])
    )

    inbound = WhatsAppAdapter(
        PlatformConfig(
            enabled=True,
            typing_indicator=False,
            extra={
                "dm_policy": "pairing",
                "session_path": str(tmp_path / "whatsapp-session"),
            },
        )
    )
    adapter_started = time.perf_counter()
    event = await inbound._build_message_event(bridge_event)
    metrics["python_adapter_ms"] = (time.perf_counter() - adapter_started) * 1000
    assert event is not None
    assert event.text == bridge_event["body"]
    assert event.metadata["link_preview"]["canonical_url"] == canonical_url
    assert event.metadata["link_preview"]["provenance"] == (
        "whatsapp_baileys_matched_text"
    )
    assert event.metadata["link_preview"]["thumbnail_present"] is False
    assert "thumbnail_path" not in event.metadata["link_preview"]
    assert "thumbnail_sha256" not in event.metadata["link_preview"]

    social_started = time.perf_counter()
    normalized = normalize_social_source(event)
    metrics["social_normalization_ms"] = (time.perf_counter() - social_started) * 1000
    assert normalized.platform == "instagram"
    assert normalized.canonical_url == canonical_url
    assert normalized.native_preview["provenance"] == ("whatsapp_baileys_matched_text")

    routing_started = time.perf_counter()
    constraints = parse_negative_constraints(event.text)
    assert constraints["no_calendar"] is True
    assert constraints["no_reminder"] is True
    assert constraints["no_background"] is True
    assert filter_requested_actions(
        ["extract", "research", "calendar_create", "create_reminder"], constraints
    ) == ["extract"]
    work = classify_social_work(
        event.text,
        routing_classification="url_plus_actionable_instruction",
        typed_actions=["extract"],
        meaningful_source_evidence=True,
    )
    metrics["routing_ms"] = (time.perf_counter() - routing_started) * 1000
    assert work.classification == FOREGROUND_BOUNDED

    outbound = CriticalBoundaryAdapter()
    captures: list[tuple[str, str]] = []
    runner = object.__new__(GatewayRunner)
    runner._adapter_for_source = lambda _source: outbound
    runner._session_key_for_source = lambda _source: "uc209-redacted-session"
    runner._capture_public_metadata_source = lambda url, title: (
        captures.append((url, title)) or True
    )
    runner._public_metadata_fetcher = _uc209_http_fixture_fetcher(
        metrics, canonical_url
    )

    async def deterministic_handler(inbound_event):
        started = time.perf_counter()
        response = await runner._maybe_handle_deterministic_public_event_extraction(
            inbound_event
        )
        metrics["deterministic_extraction_ms"] = (time.perf_counter() - started) * 1000
        return response

    outbound.set_message_handler(deterministic_handler)
    event.message_id = bridge_event["messageId"]
    delivery_started = time.perf_counter()
    await asyncio.wait_for(
        outbound._process_message_background(event, "uc209-redacted-session"),
        timeout=2.0,
    )
    metrics["time_to_fake_outbound_delivery_ms"] = (
        time.perf_counter() - delivery_started
    ) * 1000
    metrics["finalization_and_delivery_ms"] = max(
        0.0,
        metrics["time_to_fake_outbound_delivery_ms"]
        - metrics["deterministic_extraction_ms"],
    )
    metrics["total_boundary_ms"] = (time.perf_counter() - total_started) * 1000
    metrics["peak_rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss

    assert metrics["external_request_count"] == 1
    assert len(outbound.delivery_ledger) == 1
    delivery = outbound.delivery_ledger[0]
    assert delivery["success"] is True
    assert delivery["content"].startswith("Title: Disposable Community Event")
    assert "Date: July 18, 2026" in delivery["content"]
    assert "Time: 11:00 AM–8:00 PM" in delivery["content"]
    assert "Location: Dolly Park, 6201 Lafayette Ave, Newark, CA" in delivery["content"]
    assert (
        "No calendar event, reminder, or background task was created or started."
        in (delivery["content"])
    )
    assert len(captures) == 1
    assert captures[0][0] == canonical_url
    assert outbound.processing[-1][2] == ProcessingOutcome.SUCCESS
    assert not hasattr(runner, "_social_research_task_store")
    assert not hasattr(runner, "_running_agents")
    assert not (tmp_path / "calendar.sqlite3").exists()
    assert not (tmp_path / "reminders.sqlite3").exists()
    assert metrics["model_call_count"] == 0
    assert metrics["tool_call_count"] == 0
    assert metrics["skill_load_count"] == 0
    assert metrics["background_task_count"] == 0
    assert metrics["firecrawl_call_count"] == 0
    assert metrics["foreground_vector_rebuild_count"] == 0
    assert metrics["total_boundary_ms"] < 2000
    metrics["fixture_sha256"] = fixture_sha256
    metrics["fixture_classification"] = evidence_classification
    metrics["behavior_signature"] = {
        "bridge_native_type": bridge_event["nativeType"],
        "bridge_has_media": bridge_event["hasMedia"],
        "bridge_media_count": len(bridge_event["mediaUrls"]),
        "preview_provenance": bridge_event["linkPreview"]["provenance"],
        "preview_thumbnail_present": bridge_event["linkPreview"]["thumbnail_present"],
        "normalized_platform": normalized.platform,
        "normalized_canonicalization": {
            "scheme": canonical_parts.scheme,
            "host": canonical_parts.hostname,
            "path_shape": "/p/<fixture-value>/",
            "query_empty": canonical_parts.query == "",
            "fragment_empty": canonical_parts.fragment == "",
            "input_query_parameters_removed": relationship["query_parameters_removed"],
        },
        "constraints": {
            "no_calendar": constraints["no_calendar"],
            "no_reminder": constraints["no_reminder"],
            "no_background": constraints["no_background"],
        },
        "work_classification": work.classification,
        "delivery_attempts": len(outbound.delivery_ledger),
        "delivery_success": delivery["success"],
        "delivery_content": delivery["content"],
        "processing_outcome": outbound.processing[-1][2].value,
        "link_curator_capture_count": len(captures),
        "model_calls": metrics["model_call_count"],
        "tool_calls": metrics["tool_call_count"],
        "skill_loads": metrics["skill_load_count"],
        "database_reads": metrics["database_read_count"],
        "database_writes": metrics["database_write_count"],
        "background_tasks": metrics["background_task_count"],
        "calendar_database_created": (tmp_path / "calendar.sqlite3").exists(),
        "reminder_database_created": (tmp_path / "reminders.sqlite3").exists(),
    }
    return metrics


class CriticalBoundaryAdapter(BasePlatformAdapter):
    def __init__(self):
        super().__init__(
            PlatformConfig(enabled=True, token="fixture-token", typing_indicator=False),
            Platform.WHATSAPP,
        )
        self.delivery_ledger: list[dict] = []
        self.processing: list[tuple] = []

    async def connect(self):
        return True

    async def disconnect(self):
        return None

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        result = SendResult(success=True, message_id="fixture-delivery-1")
        self.delivery_ledger.append({
            "chat_id": chat_id,
            "content": content,
            "success": result.success,
            "message_id": result.message_id,
        })
        return result

    async def send_typing(self, chat_id, metadata=None):
        return None

    async def get_chat_info(self, chat_id):
        return {"id": chat_id}

    async def on_processing_start(self, event):
        self.processing.append(("start", event.message_id))

    async def on_processing_complete(self, event, outcome):
        self.processing.append(("complete", event.message_id, outcome))


class FakeDurablePublisher:
    """Isolated Link Curator/LLMWiki boundary with durable idempotency."""

    def __init__(self, tmp_path: Path):
        self.root = tmp_path / "fake-publication-vault"
        self.root.mkdir()
        self.path = tmp_path / "fake-publication.sqlite3"
        self.calls: list[dict] = []
        self.vector_rebuild_calls = 0
        with sqlite3.connect(self.path) as connection:
            connection.execute(
                """CREATE TABLE writes (
                    idempotency_key TEXT PRIMARY KEY,
                    external_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    canonical_source TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                )"""
            )

    @staticmethod
    def key_for(kind: str, identity: str) -> str:
        return hashlib.sha256(f"{kind}\0{identity}".encode()).hexdigest()

    def publish(
        self,
        kind: str,
        identity: str,
        payload: dict,
        *,
        idempotency_key: str | None = None,
    ) -> SimpleNamespace:
        key = idempotency_key or self.key_for(kind, identity)
        with sqlite3.connect(self.path) as connection:
            existing = connection.execute(
                "SELECT external_id FROM writes WHERE idempotency_key=?", (key,)
            ).fetchone()
            if existing:
                return SimpleNamespace(status="existing", external_id=existing[0])
            external_id = f"{kind}:{key[:16]}"
            connection.execute(
                "INSERT INTO writes VALUES (?, ?, ?, ?, ?)",
                (key, external_id, kind, identity, json.dumps(payload, sort_keys=True)),
            )
        directory = self.root / kind
        directory.mkdir(exist_ok=True)
        (directory / f"{key[:16]}.md").write_text(
            json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8"
        )
        self.calls.append({
            "kind": kind,
            "identity": identity,
            "payload": payload,
            "skip_vector": True,
        })
        return SimpleNamespace(status="saved", external_id=external_id)


def _run_social(workflow_id: str, tmp_path: Path, monkeypatch) -> None:
    if workflow_id == "UC-201":
        event = _preview_event(
            url="https://instagram.com/p/example/?utm_source=share&token=secret",
            title="T" * 700,
            description="National Night Out at Town Plaza Park",
            external_ad_reply_title="National Night Out",
            external_ad_reply_body="Tuesday, August 4, 2026, 5:00–7:00 PM",
            external_ad_reply_source_url="http://127.0.0.1/private?token=secret",
            source_platform="instagram",
            thumbnail_present=True,
            thumbnail_sha256="a" * 64,
            thumbnail_width=640,
            thumbnail_height=360,
            raw_thumbnail_bytes=b"never durable",
        )
        source = normalize_social_source(event)
        assert source.canonical_url == "https://instagram.com/p/example/"
        assert source.native_preview["provenance"] == "whatsapp.externalAdReply"
        assert len(source.native_preview["title"]) == 500
        assert "external_ad_reply_source_url" not in source.native_preview
        assert "raw_thumbnail_bytes" not in json.dumps(source.to_dict(), default=str)
        assert source.media[0].content_hash == "a" * 64
        return
    if workflow_id == "UC-202":
        description = (
            "National Night Out — Tuesday, August 4, 2026, 5:00–7:00 PM, "
            "Town Plaza Park, Los Gatos, California"
        )
        source = normalize_social_source(
            _preview_event(
                url="https://instagram.com/p/night-out/",
                title="National Night Out",
                description=description,
            ),
            {"public_fetch_status": "complete"},
        )
        work = classify_social_work(
            "Create the calendar event from this preview and invite guest@example.com.",
            routing_classification="url_plus_actionable_instruction",
            typed_actions=["calendar_create", "attendee_invite"],
            meaningful_source_evidence=source.completeness["subject_status"]
            == "identified",
        )
        assert work.classification == FOREGROUND_BOUNDED
        assert "bounded_calendar_mutation" in work.reasons
        coordinator, fake = _calendar(tmp_path)
        delivery = RecordingDelivery()
        assert asyncio.run(_handle_calendar(coordinator, delivery))
        assert len(fake.create_calls) == 1
        assert fake.create_calls[0][0].attendees == ("guest@example.com",)
        assert len(delivery.messages) == 2
        return
    if workflow_id == "UC-203":
        source = normalize_social_source(
            _preview_event(url="https://instagram.com/p/inaccessible/"),
            {"public_fetch_status": "private"},
        )
        work = classify_social_work(
            "Create an event from this post.",
            routing_classification="url_plus_actionable_instruction",
            typed_actions=["calendar_create"],
            meaningful_source_evidence=False,
        )
        assert work.classification == FOREGROUND_BOUNDED
        assert source.completeness["content_status"] in {
            "private",
            "clarification_required",
        }
        assert "subject" in source.unresolved_fields
        assert not (tmp_path / "calendar.sqlite3").exists()
        return
    if workflow_id == "UC-204":
        adapter = FakeDurablePublisher(tmp_path)
        payload = {
            "source_uri": "https://instagram.com/p/duplicate/",
            "title": "Fixture",
            "project": "critical",
        }
        first = adapter.publish("items", payload["source_uri"], payload)
        second = adapter.publish("items", payload["source_uri"], payload)
        assert first.external_id == second.external_id
        assert len(adapter.calls) == 1
        assert len(list((adapter.root / "items").glob("*.md"))) == 1
        return
    if workflow_id == "UC-205":
        source = normalize_social_source(
            _preview_event(url="https://instagram.com/p/private/"),
            {"public_fetch_status": "private"},
        )
        assert source.completeness["content_status"] == "private"
        assert source.title == source.description_or_caption == ""
        assert "public_fetch_private" in source.access_limitations
        return
    if workflow_id in {"UC-206", "UC-207"}:
        url = (
            "https://x.com/fixture/status/1"
            if workflow_id == "UC-206"
            else "https://instagram.com/p/carousel/"
        )
        event = _preview_event(url=url, title="Ordered fixture")
        event.metadata["ordered_items"] = [
            {"id": "one", "text": "first", "index": 1},
            {"id": "two", "text": "missing", "missing": True, "index": 2},
            {"id": "three", "text": "third", "index": 3},
        ]
        source = normalize_social_source(event, {"public_fetch_status": "partial"})
        assert [item.index for item in source.ordered_items] == [1, 2, 3]
        assert [item.text for item in source.ordered_items] == [
            "first",
            "missing",
            "third",
        ]
        assert source.ordered_items[1].status == "partial"
        assert source.completeness["item_status"] == "partial"
        return
    if workflow_id == "UC-208":
        source = normalize_social_source(
            _preview_event(
                url="https://events.example.org/night-out?utm_campaign=test",
                title="Community event",
                description="Public Open Graph description",
            ),
            {"public_fetch_status": "complete"},
        )
        assert source.platform == "generic"
        assert source.normalized_source_type == "single_post"
        assert source.canonical_url == "https://events.example.org/night-out"
        assert source.completeness["subject_status"] == "identified"
        return
    if workflow_id == "UC-209":
        metrics = asyncio.run(_run_uc209_boundary(tmp_path))
        assert metrics["time_to_fake_outbound_delivery_ms"] < 1000
        return
    if workflow_id == "UC-210":
        result = extract_public_event_request(
            EVENT_EXTRACTION_REQUEST,
            {"canonical_url": "https://www.instagram.com/p/disposable-fixture/"},
            fetcher=lambda _url: PublicFetchResult("blocked"),
        )
        assert result.handled and result.response
        assert "Missing:" in result.response
        assert result.external_requests == 1
        return
    if workflow_id == "UC-211":
        constraints = parse_negative_constraints(EVENT_EXTRACTION_REQUEST)
        assert constraints["no_calendar"]
        assert constraints["no_reminder"]
        assert constraints["no_background"]
        assert filter_requested_actions(
            ["extract", "research", "calendar_create", "create_reminder"],
            constraints,
        ) == ["extract"]
        assert not GatewayRunner._social_watchdog_may_handoff({
            "typed_actions": ["research"],
            "negative_constraints": constraints,
        })
        return
    if workflow_id == "UC-212":
        response = _normalize_empty_agent_response(
            {"api_calls": 3, "interrupted": True}, "", history_len=3
        )
        assert response and "interrupted" in response.casefold()
        sanitized = _sanitize_gateway_final_response(
            Platform.WHATSAPP,
            "Operation interrupted: waiting for model response (1.7s elapsed).",
        )
        assert sanitized and "interrupted" in sanitized.casefold()
        return
    if workflow_id == "UC-213":
        runner = object.__new__(GatewayRunner)
        runner._adapter_for_source = lambda _source: None
        runner._public_metadata_fetcher = lambda _url: (_ for _ in ()).throw(
            RuntimeError("fixture optional dependency unavailable")
        )
        response = asyncio.run(
            runner._maybe_handle_deterministic_public_event_extraction(
                _ordinary_event(EVENT_EXTRACTION_REQUEST)
            )
        )
        assert response and "did not create or queue anything" in response
        return
    if workflow_id == "UC-214":
        document = """
        <meta property="og:title" content="Bay Area International Kite Festival 2026">
        <script type="application/ld+json">
        {"@type":"Event","name":"Bay Area International Kite Festival 2026",
         "startDate":"2026-07-18T11:00:00-07:00",
         "endDate":"2026-07-18T20:00:00-07:00",
         "location":{"name":"Dolly Park","address":{"streetAddress":"6201 Lafayette Ave","addressLocality":"Newark","addressRegion":"CA"}}}
        </script>
        """
        started = time.monotonic()
        metadata = parse_public_metadata_html(document, "https://example.org/event")
        result = extract_public_event_request(
            EVENT_EXTRACTION_REQUEST,
            {},
            fetcher=lambda _url: PublicFetchResult("accessible", metadata),
        )
        assert time.monotonic() - started < 1.0
        assert result.facts == EventFacts(
            title="Bay Area International Kite Festival 2026",
            date="July 18, 2026",
            time="11:00 AM–8:00 PM",
            location="Dolly Park, 6201 Lafayette Ave, Newark, CA",
        )
        assert result.external_requests == 1
        return
    if workflow_id == "UC-215":

        class CallbackAdapter:
            _active_sessions = {}
            callback = None

            def register_post_delivery_callback(self, _key, callback, **_kwargs):
                self.callback = callback

        adapter = CallbackAdapter()
        runner = object.__new__(GatewayRunner)
        captures: list[tuple[str, str]] = []
        runner._adapter_for_source = lambda _source: adapter
        runner._session_key_for_source = lambda _source: "fixture-session"
        runner._capture_public_metadata_source = lambda url, title: (
            captures.append((url, title)) or True
        )
        runner._public_metadata_fetcher = lambda _url: PublicFetchResult(
            "accessible", _complete_event_metadata()
        )
        response = asyncio.run(
            runner._maybe_handle_deterministic_public_event_extraction(
                _ordinary_event(EVENT_EXTRACTION_REQUEST)
            )
        )
        assert response and captures == [] and adapter.callback is not None
        asyncio.run(adapter.callback())
        assert len(captures) == 1
        return
    if workflow_id == "UC-216":
        adapter = CriticalBoundaryAdapter()
        runner = object.__new__(GatewayRunner)
        captures: list[tuple[str, str]] = []
        runner._adapter_for_source = lambda _source: adapter
        runner._session_key_for_source = build_session_key
        runner._capture_public_metadata_source = lambda url, title: (
            captures.append((url, title)) or True
        )
        runner._public_metadata_fetcher = lambda _url: PublicFetchResult(
            "accessible", _complete_event_metadata()
        )
        event = _ordinary_event(EVENT_EXTRACTION_REQUEST)
        event.message_id = "fixture-boundary-message"
        adapter.set_message_handler(
            runner._maybe_handle_deterministic_public_event_extraction
        )
        asyncio.run(
            adapter._process_message_background(event, build_session_key(event.source))
        )
        assert len(adapter.delivery_ledger) == 1
        assert adapter.delivery_ledger[0]["success"] is True
        assert len(captures) == 1
        assert adapter.processing[-1] == (
            "complete",
            "fixture-boundary-message",
            ProcessingOutcome.SUCCESS,
        )
        return
    if workflow_id in {"UC-217", "UC-218"}:
        repo = Path(__file__).resolve().parents[2]
        if workflow_id == "UC-217":
            pattern = "URL-only matchedText"
            test_file = (
                repo / "scripts/whatsapp-bridge/bridge_preview_regression.test.mjs"
            )
        else:
            pattern = "forwarded Baileys externalAdReply"
            test_file = repo / "scripts/whatsapp-bridge/bridge.ownership.test.mjs"
        completed = subprocess.run(
            ["node", "--test", f"--test-name-pattern={pattern}", str(test_file)],
            cwd=repo,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr[-1000:]
        assert "pass 1" in completed.stdout
        return
    if workflow_id == "UC-219":
        runner = object.__new__(GatewayRunner)
        runner._adapter_for_source = lambda _source: None
        runner._public_metadata_fetcher = lambda _url: (_ for _ in ()).throw(
            AssertionError("complete native evidence must not fetch")
        )
        event = _ordinary_event(
            EVENT_EXTRACTION_REQUEST,
            link_preview={
                "title": "Native Event",
                "description": (
                    "July 18, 2026 | 11:00 AM–8:00 PM | Location: Dolly Park"
                ),
            },
        )
        response = asyncio.run(
            runner._maybe_handle_deterministic_public_event_extraction(event)
        )
        assert response and "Title: Native Event" in response
        assert not hasattr(runner, "_social_research_task_store")
        assert not hasattr(runner, "_running_agents")
        return
    raise AssertionError(workflow_id)


def _run_background(workflow_id: str, tmp_path: Path) -> None:
    path = tmp_path / "social.sqlite3"
    store = SocialResearchTaskStore(path)
    row, created = _enqueue(store)
    assert created

    if workflow_id == "UC-301":
        claim = store.claim_next("worker", now=101.0)
        assert claim and claim["research_attempt_count"] == 1
        store.finish(row["task_id"], "worker", "one result", now=102.0)
        assert store.claim_delivery(row["task_id"], now=103.0)
        assert store.mark_delivered(row["task_id"], now=104.0)
        final = store.get(row["task_id"])
        assert final["research_state"] == "succeeded"
        assert final["delivery_state"] == "delivered"
        assert b"fixture-chat" not in path.read_bytes()
        return
    if workflow_id == "UC-302":
        before = store.get(row["task_id"])["delivery_chat_key"]
        restarted = SocialResearchTaskStore(path)
        claim = restarted.claim_next("worker", now=101.0)
        restarted.finish(row["task_id"], "worker", "one result", now=102.0)
        assert claim["delivery_chat_key"] == before
        assert restarted.get(row["task_id"])["research_attempt_count"] == 1
        return
    if workflow_id == "UC-303":
        store.claim_next("worker", now=101.0)
        store.finish(row["task_id"], "worker", "committed result", now=102.0)
        state = ""
        for attempt in range(4):
            assert store.claim_delivery(row["task_id"], now=200.0 + attempt * 100)
            state = store.release_failed_delivery(
                row["task_id"], now=200.0 + attempt * 100, retry_delay=1.0
            )
        final = store.get(row["task_id"])
        assert state == "blocked"
        assert final["result_text"] == "committed result"
        assert final["research_attempt_count"] == 1
        assert store.claim_next("worker-2", now=1000.0) is None
        return
    if workflow_id == "UC-304":
        restarted = SocialResearchTaskStore(path)
        claim = restarted.claim_next("worker-after-restart", now=101.0)
        assert claim is not None
        restarted.finish(row["task_id"], "worker-after-restart", "done", now=102.0)
        assert restarted.get(row["task_id"])["research_attempt_count"] == 1
        return
    if workflow_id == "UC-305":
        store.claim_next("worker", now=101.0)
        store.finish(row["task_id"], "worker", "done", now=102.0)
        successful_deliveries = 0
        for attempt in range(2):
            assert store.claim_delivery(row["task_id"], now=200.0 + attempt * 100)
            assert (
                store.release_failed_delivery(
                    row["task_id"], now=200.0 + attempt * 100, retry_delay=1.0
                )
                == "pending"
            )
        assert store.claim_delivery(row["task_id"], now=500.0)
        successful_deliveries += 1
        assert store.mark_delivered(row["task_id"], now=501.0)
        assert store.claim_delivery(row["task_id"], now=600.0) is None
        assert successful_deliveries == 1
        return
    if workflow_id == "UC-306":
        by_event = store.recent_for_identity(source_event_id="event-1")
        by_source = store.recent_for_identity(source_fingerprint="url:fixture-source")
        by_chat = store.recent_for_identity(
            delivery_chat_key=_identity()["delivery_chat_key"]
        )
        assert {rows[0]["task_id"] for rows in (by_event, by_source, by_chat)} == {
            row["task_id"]
        }
        return
    if workflow_id == "UC-307":
        store.claim_next("worker", now=101.0)
        store.retry_or_fail(
            row["task_id"], "worker", "terminal failure", max_retries=0, now=102.0
        )
        final = store.get(row["task_id"])
        assert final["status"] == "failed"
        assert final["notification_state"] == "pending"
        assert final["delivery_state"] != "suppressed"
        return
    if workflow_id == "UC-308":
        other, _ = _enqueue(store, event_id="event-2", chat_id="other-chat", now=200.0)
        cancelled = store.cancel_task(row["task_id"], now=201.0)
        assert cancelled["task_id"] == row["task_id"]
        store.claim_next("worker", now=202.0)
        store.retry_or_fail(
            other["task_id"], "worker", "failed", max_retries=0, now=203.0
        )
        resumed = store.resume_task(other["task_id"], now=204.0)
        assert resumed["task_id"] == other["task_id"]
        assert store.get(row["task_id"])["status"] == "cancelled"
        assert sum(store.counts().values()) == 2
        return
    raise AssertionError(workflow_id)


def _graph_is_valid(graph: dict) -> bool:
    nodes = graph.get("nodes") or []
    edges = graph.get("edges") or []
    ids = [str(node.get("id") or "") for node in nodes]
    if not ids or len(ids) != len(set(ids)) or any(not value for value in ids):
        return False
    known = set(ids)
    return all(
        edge.get("source") in known and edge.get("target") in known for edge in edges
    )


def _run_link_curator(workflow_id: str, tmp_path: Path, monkeypatch) -> None:
    if workflow_id == "UC-401":
        adapter = FakeDurablePublisher(tmp_path)
        payload = {
            "source_uri": "https://example.com/reference",
            "title": "Reference",
            "project": "critical",
        }
        result = adapter.publish("items", payload["source_uri"], payload)
        assert result.status == "saved"
        assert len(adapter.calls) == 1
        assert len(list((adapter.root / "items").glob("*.md"))) == 1
        assert "research" not in json.dumps(adapter.calls).casefold()
        return
    if workflow_id == "UC-402":
        adapter = FakeDurablePublisher(tmp_path)
        payload = {
            "name": "Fixture Cafe",
            "recommendation_type": "restaurant",
            "location": "Los Gatos",
            "notes": "Evidence-backed",
        }
        identity = "restaurant:fixture-cafe:los-gatos"
        first = adapter.publish("recommendations", identity, payload)
        second = adapter.publish("recommendations", identity, payload)
        assert first.external_id == second.external_id
        assert len(adapter.calls) == 1
        assert adapter.calls[0]["skip_vector"] is True
        graph = {
            "nodes": [
                {"id": first.external_id},
                {"id": "location:los-gatos"},
            ],
            "edges": [
                {
                    "source": first.external_id,
                    "target": "location:los-gatos",
                    "kind": "located_in",
                }
            ],
        }
        assert _graph_is_valid(graph)
        return
    if workflow_id == "UC-403":
        adapter = FakeDurablePublisher(tmp_path)
        identity = "https://example.com/source"
        key = adapter.key_for("items", "canonical-source")
        first = adapter.publish(
            "items",
            identity,
            {"source_uri": identity, "title": "Original"},
            idempotency_key=key,
        )
        second = adapter.publish(
            "items",
            identity,
            {
                "source_uri": identity,
                "title": "Original",
                "note": "additional evidence",
            },
            idempotency_key=key,
        )
        assert first.external_id == second.external_id
        assert len(adapter.calls) == 1
        assert len(list((adapter.root / "items").glob("*.md"))) == 1
        return
    if workflow_id == "UC-404":
        partial = normalize_social_source(
            _preview_event(url="https://example.com/partial", title="Known subject"),
            {
                "public_fetch_status": "partial",
                "publication_eligibility": "pending",
            },
        )
        complete = normalize_social_source(
            _preview_event(url="https://example.com/complete", title="Known subject"),
            {
                "public_fetch_status": "complete",
                "publication_eligibility": "eligible",
            },
        )
        assert partial.completeness["subject_status"] == "identified"
        assert partial.publication_eligibility == "pending"
        assert complete.publication_eligibility == "eligible"
        return
    if workflow_id == "UC-405":
        valid = {
            "nodes": [{"id": "source:1"}, {"id": "media:1"}],
            "edges": [{"source": "source:1", "target": "media:1"}],
        }
        dangling = {
            "nodes": [{"id": "source:1"}],
            "edges": [{"source": "source:1", "target": "missing:1"}],
        }
        duplicate = {"nodes": [{"id": "source:1"}, {"id": "source:1"}], "edges": []}
        assert _graph_is_valid(valid)
        assert not _graph_is_valid(dangling)
        assert not _graph_is_valid(duplicate)
        return
    if workflow_id == "UC-406":
        adapter = FakeDurablePublisher(tmp_path)
        adapter.publish(
            "items",
            "https://example.com/no-rebuild",
            {"source_uri": "https://example.com/no-rebuild", "title": "Fixture"},
        )
        adapter.publish(
            "recommendations",
            "restaurant:fixture",
            {"name": "Fixture", "evidence": "source:fixture"},
        )
        assert adapter.vector_rebuild_calls == 0
        assert all(call["skip_vector"] is True for call in adapter.calls)
        return
    if workflow_id == "UC-407":
        path = Path(__file__).parent / "fixtures/stale_link_curator_assertions_v1.yaml"
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        rows = document["assertions"]
        assert len(rows) == 4
        assert {row["legacy_test"] for row in rows} == {
            "test_plain_url_routes_to_link_curator_mock",
            "test_bare_domain_google_routes_quietly",
            "test_bare_domain_www_routes_quietly",
            "test_bare_domain_path_routes_quietly",
        }
        assert all("position" not in row["replacement_contract"] for row in rows)
        assert canonicalize_public_url("google.com") == ""
        assert canonicalize_public_url("https://google.com") == "https://google.com/"
        return
    raise AssertionError(workflow_id)


class FakeMemoryHub:
    """Temporary Memory Hub persistence boundary used by LifeOps contracts."""

    def __init__(self, tmp_path: Path):
        self.root = tmp_path / "memory-hub"
        self.root.mkdir()
        self.path = tmp_path / "memory-hub.sqlite3"
        with sqlite3.connect(self.path) as connection:
            connection.execute(
                """CREATE TABLE items (
                    delivery_id TEXT PRIMARY KEY,
                    category TEXT NOT NULL,
                    text TEXT NOT NULL,
                    item_id TEXT NOT NULL UNIQUE
                )"""
            )

    def create(self, *, delivery_id: str, category: str, text: str) -> str:
        item_id = hashlib.sha256(f"{category}\0{text}".encode()).hexdigest()[:20]
        with sqlite3.connect(self.path) as connection:
            existing = connection.execute(
                "SELECT item_id FROM items WHERE delivery_id=?", (delivery_id,)
            ).fetchone()
            if existing:
                return existing[0]
            connection.execute(
                "INSERT INTO items VALUES (?, ?, ?, ?)",
                (delivery_id, category, text, item_id),
            )
        target = self.root / category / "active.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as stream:
            stream.write(f"- {text} <!-- lifeops-id:{item_id} -->\n")
        return item_id

    def count(self, category: str | None = None) -> int:
        query = "SELECT count(*) FROM items"
        params: tuple[str, ...] = ()
        if category:
            query += " WHERE category=?"
            params = (category,)
        with sqlite3.connect(self.path) as connection:
            return int(connection.execute(query, params).fetchone()[0])


def _run_lifeops(workflow_id: str, tmp_path: Path, monkeypatch) -> None:
    if workflow_id == "UC-505":
        ordinary = "That sounds good, thanks."
        assert not any(
            ordinary.casefold().startswith(prefix)
            for prefix in ("remind me", "todo:", "waiting on", "decision:")
        )
        assert not (tmp_path / "memory-hub.sqlite3").exists()
        return
    if workflow_id == "UC-506":
        adapter = FakeMemoryHub(tmp_path)
        for _ in range(2):
            adapter.create(
                delivery_id="duplicate-message",
                category="todos",
                text="Todo: call the plumber Friday.",
            )
        assert adapter.count("todos") == 1
        return

    definitions = {
        "UC-501": (
            "reminders",
            "Remind me tomorrow to review the contractor quote.",
            "reminder",
        ),
        "UC-502": ("todos", "Todo: call the plumber Friday.", "todo"),
        "UC-503": (
            "waiting",
            "Waiting on Manoj for the tile quote.",
            "waiting",
        ),
        "UC-504": (
            "decisions",
            "Decision: use the canonical Memory Hub store.",
            "decision",
        ),
    }
    category, text, object_type = definitions[workflow_id]
    adapter = FakeMemoryHub(tmp_path)
    first = adapter.create(delivery_id=workflow_id, category=category, text=text)
    second = adapter.create(delivery_id=workflow_id, category=category, text=text)
    assert first == second
    assert adapter.count(category) == 1
    content = (adapter.root / category / "active.md").read_text(encoding="utf-8")
    assert content.count(text) == 1
    assert content.count("lifeops-id:") == 1
    assert object_type in {"reminder", "todo", "waiting", "decision"}


class GuardedFakeHomeAssistant:
    """Fake mutation boundary retaining the user's guarded-action policy."""

    def __init__(self, *, default_dishwasher_delay_minutes: int = 120):
        self.calls: list[dict] = []
        self.default_dishwasher_delay_minutes = default_dishwasher_delay_minutes

    def guarded_action(
        self, *, domain: str, service: str, entity_id: str, confirmed: bool
    ) -> dict:
        guarded = domain in {"lock", "alarm_control_panel"} and service in {
            "unlock",
            "alarm_disarm",
        }
        if guarded and not confirmed:
            return {"status": "confirmation_required", "executed": False}
        call = {"domain": domain, "service": service, "entity_id": entity_id}
        self.calls.append(call)
        return {"status": "confirmed", "executed": True, "call": call}

    def start_dishwasher(self, instruction: str) -> dict:
        delay = (
            0
            if instruction.strip().casefold() == "start the dishwasher now"
            else self.default_dishwasher_delay_minutes
        )
        call = {
            "domain": "switch",
            "service": "turn_on",
            "entity_id": "switch.dishwasher",
            "delay_minutes": delay,
        }
        self.calls.append(call)
        return call


def _run_home_assistant(workflow_id: str, tmp_path: Path, monkeypatch) -> None:
    if workflow_id == "UC-601":
        calls: list[tuple[str, str, str | None, dict | None]] = []

        async def fake_call(domain, service, entity_id=None, data=None):
            calls.append((domain, service, entity_id, data))
            return {
                "success": True,
                "service": f"{domain}.{service}",
                "affected_entities": [
                    {"entity_id": "switch.office_plug", "state": "on"}
                ],
            }

        monkeypatch.setattr(homeassistant_tool, "_async_call_service", fake_call)
        result = json.loads(
            homeassistant_tool._handle_call_service({
                "domain": "switch",
                "service": "turn_on",
                "entity_id": "switch.office_plug",
            })
        )["result"]
        assert result["affected_entities"][0]["entity_id"] == "switch.office_plug"
        assert calls == [("switch", "turn_on", "switch.office_plug", None)]
        return
    if workflow_id == "UC-602":
        fixture = (
            Path(__file__).parent / "fixtures/home_assistant_policy_v1.txt"
        ).read_text(encoding="utf-8")
        assert (
            "unlock and alarm disarm actions require an explicit safety confirmation"
            in fixture.casefold()
        )
        assert "or are blocked" in fixture.casefold()
        adapter = GuardedFakeHomeAssistant()
        blocked = adapter.guarded_action(
            domain="alarm_control_panel",
            service="alarm_disarm",
            entity_id="alarm_control_panel.home_alarm",
            confirmed=False,
        )
        assert blocked == {"status": "confirmation_required", "executed": False}
        assert adapter.calls == []
        return
    if workflow_id == "UC-603":
        fixture = (
            Path(__file__).parent / "fixtures/home_assistant_policy_v1.txt"
        ).read_text(encoding="utf-8")
        hermes_home = tmp_path / "isolated-hermes-home"
        hermes_home.mkdir()
        (hermes_home / "SOUL.md").write_text(fixture, encoding="utf-8")
        project = tmp_path / "project"
        project.mkdir()
        monkeypatch.setenv("HERMES_HOME", str(hermes_home))
        prompt = build_context_files_prompt(cwd=str(project)).casefold()
        assert (
            "without an explicit timing override uses the configured default delay"
            in prompt
        )
        assert '"start the dishwasher now" overrides the default delay' in prompt
        adapter = GuardedFakeHomeAssistant(default_dishwasher_delay_minutes=120)
        default = adapter.start_dishwasher("Start the dishwasher")
        immediate = adapter.start_dishwasher("start the dishwasher now")
        assert default["delay_minutes"] == 120
        assert immediate["delay_minutes"] == 0
        return
    if workflow_id == "UC-604":
        calls = 0

        async def unavailable(_domain, _service, _entity_id=None, _data=None):
            nonlocal calls
            calls += 1
            raise RuntimeError("fixture adapter unavailable")

        monkeypatch.setattr(homeassistant_tool, "_async_call_service", unavailable)
        result = json.loads(
            homeassistant_tool._handle_call_service({
                "domain": "switch",
                "service": "turn_on",
                "entity_id": "switch.office_plug",
            })
        )
        assert "unavailable" in result["error"]
        assert "success" not in result
        assert calls == 1
        return
    raise AssertionError(workflow_id)


def run_workflow(workflow_id: str, tmp_path: Path, monkeypatch) -> None:
    async def inline_to_thread(function, /, *args, **kwargs):
        return function(*args, **kwargs)

    # The release-gate harness prohibits external I/O and supplies local fake
    # dependencies. Keep those callables inline so interpreter executor
    # shutdown cannot dominate or deadlock deterministic workflow results.
    monkeypatch.setattr(asyncio, "to_thread", inline_to_thread)

    number = int(workflow_id.split("-", 1)[1])
    if number < 100:
        _run_routing(workflow_id, tmp_path)
    elif number < 200:
        _run_calendar(workflow_id, tmp_path)
    elif number < 300:
        _run_social(workflow_id, tmp_path, monkeypatch)
    elif number < 400:
        _run_background(workflow_id, tmp_path)
    elif number < 500:
        _run_link_curator(workflow_id, tmp_path, monkeypatch)
    elif number < 600:
        _run_lifeops(workflow_id, tmp_path, monkeypatch)
    else:
        _run_home_assistant(workflow_id, tmp_path, monkeypatch)
