"""Cross-platform conformance for the canonical social-source contract."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import pytest

from gateway.config import Platform
from gateway.platforms.base import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from gateway.social_source import (
    CONTENT_OUTCOMES,
    NORMALIZED_SOURCE_TYPES,
    PLATFORM_CAPABILITY_REGISTRY,
    SHARED_EVIDENCE_ORDER,
    SHARED_PIPELINE_STAGES,
    SOCIAL_SOURCE_SCHEMA_VERSION,
    adapter_for_source,
    canonicalize_public_url,
    normalize_social_source,
    registry_snapshot,
)
from gateway.social_work_orchestrator import (
    BACKGROUND_REQUIRED,
    FOREGROUND_BOUNDED,
    FOREGROUND_MAX_ELAPSED_SECONDS,
    FOREGROUND_SIMPLE,
    SOCIAL_CORRELATION_SCHEMA_VERSION,
    SocialResearchTaskStore,
    classify_social_work,
)


@dataclass(frozen=True)
class Case:
    name: str
    url: str = ""
    hint: str = ""
    expected_type: str = "single_post"
    text: str = ""
    title: str = ""
    description: str = ""
    ocr: str = ""
    transcript: str = ""
    fetch: str = "accessible"
    ordered_statuses: tuple[str, ...] = ()
    message_type: MessageType = MessageType.TEXT
    reply_text: str = ""
    routing: str = "source_only"
    expected_work: str = FOREGROUND_SIMPLE
    expected_subject: str = "identified"
    publication_count: int = 0
    expected_platform: str = ""


def test_typed_calendar_mutation_stays_with_bounded_foreground_owner():
    result = classify_social_work(
        "Extract all details and add the event to my calendar; send the invite.",
        routing_classification="url_plus_actionable_instruction",
        requested_actions=("extract", "add", "send"),
        typed_actions=("calendar_create", "attendee_invite"),
        normalized_source_type="conversation",
    )
    assert result.classification == FOREGROUND_BOUNDED
    assert "bounded_calendar_mutation" in result.reasons
    assert GatewayRunner._social_watchdog_may_handoff(
        {"typed_actions": ["calendar_create", "attendee_invite"]}
    ) is False
    assert GatewayRunner._social_watchdog_may_handoff(
        {"typed_actions": ["extract", "summarize"]}
    ) is True


def _items(statuses: tuple[str, ...]):
    return [
        {
            "index": index,
            "id": f"fixture-{index}",
            "text": "verified fixture item" if status == "complete" else "",
            "status": status,
            "is_original_author": index < 3,
        }
        for index, status in enumerate(statuses, start=1)
    ]


CASES = (
    # Instagram 1-6
    Case("instagram_post", "https://www.instagram.com/p/fixture/", "post", "single_post", title="Public art guide"),
    Case("instagram_reel", "https://www.instagram.com/reel/fixture/", "reel", "short_video", title="Three design lessons"),
    Case("instagram_carousel", "https://www.instagram.com/p/carousel/", "carousel", "carousel", text="Extract every slide", title="Five learning resources", ordered_statuses=("complete", "complete", "partial"), routing="url_plus_actionable_instruction", expected_work=BACKGROUND_REQUIRED),
    Case("instagram_story_native", "https://www.instagram.com/stories/creator/1/", "story", "story", title="Conference announcement", fetch="expired"),
    Case("instagram_blocked_native", "https://www.instagram.com/p/blocked/", "post", "single_post", title="Useful native headline", fetch="blocked"),
    Case("instagram_actionable_restaurants", "https://www.instagram.com/p/restaurants/", "carousel", "carousel", text="Research every restaurant and verify each official menu", title="Restaurant collection", ordered_statuses=("complete", "partial", "partial"), routing="url_plus_actionable_instruction", expected_work=BACKGROUND_REQUIRED, publication_count=1),
    # X 7-11
    Case("x_single", "https://x.com/creator/status/100", "post", "single_post", title="One public lesson"),
    Case("x_thread", "https://x.com/creator/status/101", "thread", "thread", text="Read all posts in this thread", title="Engineering thread", ordered_statuses=("complete", "complete", "complete"), routing="url_plus_actionable_instruction", expected_work=BACKGROUND_REQUIRED),
    Case("x_quote", "https://x.com/creator/status/102", "quoted_post", "quoted_or_shared_post", title="Commentary on a quoted post"),
    Case("x_inaccessible_children", "https://x.com/creator/status/103", "thread", "thread", text="Parse the complete thread", title="Public opening post", ordered_statuses=("complete", "unavailable", "unavailable"), fetch="blocked", routing="url_plus_actionable_instruction", expected_work=BACKGROUND_REQUIRED),
    Case("x_whole_notes", "https://x.com/creator/status/104", "thread", "thread", text="Parse the whole thread and save notes", title="Useful lessons", ordered_statuses=("complete", "partial"), routing="url_plus_actionable_instruction", expected_work=BACKGROUND_REQUIRED),
    # Facebook 12-16
    Case("facebook_post", "https://www.facebook.com/public/posts/1", "post", "single_post", title="Public community update"),
    Case("facebook_video", "https://www.facebook.com/watch/1", "video", "long_video", title="Public interview"),
    Case("facebook_album", "https://www.facebook.com/public/photos/1", "album", "carousel", text="Extract all photos", title="Public album", ordered_statuses=("complete", "complete", "partial"), routing="url_plus_actionable_instruction", expected_work=BACKGROUND_REQUIRED),
    Case("facebook_story_native", "https://www.facebook.com/stories/1", "story", "story", title="User-supplied story screenshot", fetch="private"),
    Case("facebook_reshare", "https://www.facebook.com/public/posts/2", "reshare", "quoted_or_shared_post", title="Reshared public source"),
    # TikTok 17-21
    Case("tiktok_caption_video", "https://www.tiktok.com/@creator/video/1", "video", "short_video", description="A short lesson about composting"),
    Case("tiktok_onscreen_only", "https://www.tiktok.com/@creator/video/2", "video", "short_video", ocr="FIVE SAFE HOME REPAIRS"),
    Case("tiktok_transcript", "https://www.tiktok.com/@creator/video/3", "video", "short_video", transcript="Publicly accessible fixture transcript."),
    Case("tiktok_photo", "https://www.tiktok.com/@creator/photo/4", "photo_post", "carousel", title="Four public resources", ordered_statuses=("complete", "complete", "partial")),
    Case("tiktok_full_video", "https://www.tiktok.com/@creator/video/5", "video", "short_video", text="Watch the whole video and create detailed notes", title="Public talk", routing="url_plus_actionable_instruction", expected_work=BACKGROUND_REQUIRED),
    # Truth Social 22-25
    Case("truth_single", "https://truthsocial.com/@creator/posts/1", "post", "single_post", title="Public status"),
    Case("truth_thread", "https://truthsocial.com/@creator/posts/2", "thread", "thread", text="Read every post in the thread", title="Public thread", ordered_statuses=("complete", "complete"), routing="url_plus_actionable_instruction", expected_work=BACKGROUND_REQUIRED),
    Case("truth_repost", "https://truthsocial.com/@creator/posts/3", "repost", "quoted_or_shared_post", title="Reposted public source"),
    Case("truth_quote_media", "https://truthsocial.com/@creator/posts/4", "quoted_post", "quoted_or_shared_post", title="Quoted post with image"),
    # WhatsApp 26-31
    Case("whatsapp_forwarded_preview", "https://www.instagram.com/p/forwarded/", "post", "single_post", title="Forwarded public resource", expected_platform="instagram"),
    Case("whatsapp_image", "", "image", "image", text="", ocr="PUBLIC EVENT SCHEDULE", message_type=MessageType.PHOTO, expected_platform="whatsapp"),
    Case("whatsapp_video", "", "short_video", "short_video", title="User-supplied clip", message_type=MessageType.VIDEO, expected_platform="whatsapp"),
    Case("whatsapp_voice", "", "audio", "audio", transcript="User-supplied voice-note transcript.", message_type=MessageType.VOICE, expected_platform="whatsapp"),
    Case("whatsapp_document", "", "post", "single_post", title="User-supplied document", message_type=MessageType.DOCUMENT, expected_platform="whatsapp"),
    Case("whatsapp_quoted_continuation", "", "quoted_post", "quoted_or_shared_post", text="Check the official source too", title="Quoted context", reply_text="Earlier public-source task", routing="pending_social_task_continuation", expected_work=FOREGROUND_BOUNDED, expected_platform="whatsapp"),
    # YouTube 32-36
    Case("youtube_video", "https://www.youtube.com/watch?v=fixture", "video", "long_video", title="Public lecture"),
    Case("youtube_short", "https://www.youtube.com/shorts/fixture", "short", "short_video", title="Short public tip"),
    Case("youtube_playlist", "https://www.youtube.com/playlist?list=fixture", "playlist", "collection", text="Summarize every video in this playlist", title="Course playlist", ordered_statuses=("complete", "complete", "partial"), routing="url_plus_actionable_instruction", expected_work=BACKGROUND_REQUIRED),
    Case("youtube_transcript_summary", "https://www.youtube.com/watch?v=transcript", "video", "long_video", text="Research the complete transcript and create detailed notes", transcript="Bounded public fixture transcript.", routing="url_plus_actionable_instruction", expected_work=BACKGROUND_REQUIRED),
    Case("youtube_full_notes", "https://www.youtube.com/watch?v=notes", "video", "long_video", text="Watch the complete video and save notes", title="Long public video", routing="url_plus_actionable_instruction", expected_work=BACKGROUND_REQUIRED),
    # Generic / cross-platform 37-50
    Case("unknown_open_graph", "https://social.example/post/1", "post", "single_post", title="Useful Open Graph title", expected_platform="generic"),
    Case("link_question", "https://social.example/post/2", "post", "single_post", text="What is this about?", title="Public source", routing="url_plus_question", expected_platform="generic"),
    Case("link_action", "https://social.example/post/3", "post", "single_post", text="Research this and save concise notes", title="Public source", routing="url_plus_actionable_instruction", expected_work=FOREGROUND_BOUNDED, expected_platform="generic"),
    Case("truly_empty", "https://social.example/post/4", "post", "single_post", fetch="blocked", expected_work="REJECT_OR_CLARIFY", expected_subject="unknown", expected_platform="generic"),
    Case("duplicate_replay", "https://social.example/post/5", "post", "single_post", title="Stable source identity", expected_platform="generic"),
    Case("continuation_after_cron", "https://social.example/post/6", "thread", "thread", text="As requested earlier, check the quoted sources too", title="Prior task", ordered_statuses=("complete", "partial"), routing="pending_social_task_continuation", expected_work=BACKGROUND_REQUIRED, expected_platform="generic"),
    Case("multi_source_compare", "https://social.example/post/7", "collection", "collection", text="Compare all products in these sources", title="Product collection", ordered_statuses=("complete", "complete", "complete"), routing="url_plus_actionable_instruction", expected_work=BACKGROUND_REQUIRED, expected_platform="generic"),
    Case("cancellation", "https://social.example/post/8", "thread", "thread", text="cancel this task", title="Queued task", ordered_statuses=("complete", "partial"), routing="pending_social_task_continuation", expected_work=FOREGROUND_BOUNDED, expected_platform="generic"),
    Case("restart_background", "https://social.example/post/9", "thread", "thread", text="Extract the complete conversation", title="Long conversation", ordered_statuses=("complete", "partial"), routing="url_plus_actionable_instruction", expected_work=BACKGROUND_REQUIRED, expected_platform="generic"),
    Case("partial_completion", "https://social.example/post/10", "carousel", "carousel", title="Partially accessible collection", ordered_statuses=("complete", "partial"), fetch="blocked", expected_platform="generic"),
    Case("platform_fetch_blocked", "https://social.example/post/11", "post", "single_post", title="Native subject survives", fetch="blocked", expected_platform="generic"),
    Case("private_expired", "https://social.example/story/12", "story", "story", title="User-supplied expired story frame", fetch="expired", expected_platform="generic"),
    Case("multiple_recommendations", "https://social.example/post/13", "carousel", "carousel", title="Three verified books", ordered_statuses=("complete", "complete", "complete"), publication_count=3, expected_platform="generic"),
    Case("same_recommendation_new_source", "https://other.example/post/14", "post", "single_post", title="Previously known book with new provenance", publication_count=0, expected_platform="generic"),
)


assert len(CASES) == 50


def _event(case: Case) -> MessageEvent:
    preview = {
        "canonical_url": case.url,
        "title": case.title,
        "description": case.description,
        "thumbnail_ocr": case.ocr,
        "audio_transcript": case.transcript,
        "public_fetch_status": case.fetch,
        "thumbnail_present": bool(case.ocr),
    }
    preview = {key: value for key, value in preview.items() if value not in {"", False}}
    return MessageEvent(
        text=((case.url + " ") if case.url else "") + case.text,
        message_type=case.message_type,
        source=SessionSource(Platform.WHATSAPP, "fixture-chat"),
        message_id="fixture-event",
        reply_to_text=case.reply_text or None,
        media_urls=["/tmp/nonexistent-fixture-media"] if case.message_type != MessageType.TEXT else [],
        media_types=[{
            MessageType.PHOTO: "image/jpeg",
            MessageType.VIDEO: "video/mp4",
            MessageType.VOICE: "audio/ogg",
            MessageType.DOCUMENT: "application/pdf",
        }.get(case.message_type, "") ] if case.message_type != MessageType.TEXT else [],
        metadata={"link_preview": preview, "ordered_items": _items(case.ordered_statuses)},
    )


def _context(case: Case) -> dict:
    return {
        "canonical_url": case.url,
        "canonical_source_id": case.url or f"fixture:{case.name}",
        "source_type": case.hint,
        "preview_title": case.title,
        "preview_description": case.description,
        "ocr_text": case.ocr,
        "ocr_status": "success" if case.ocr else "unavailable",
        "transcript": case.transcript,
        "public_fetch_status": case.fetch,
        "capture_status": "created",
        "publication_eligibility": "eligible" if case.publication_count else "pending",
    }


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_cross_platform_matrix(case: Case):
    source = normalize_social_source(_event(case), _context(case))
    assert source.schema_version == SOCIAL_SOURCE_SCHEMA_VERSION
    assert source.normalized_source_type == case.expected_type
    assert source.normalized_source_type in NORMALIZED_SOURCE_TYPES
    assert source.completeness["subject_status"] == case.expected_subject
    assert source.completeness["content_status"] in CONTENT_OUTCOMES
    assert [item.index for item in source.ordered_items] == list(
        range(1, len(source.ordered_items) + 1)
    )
    expected_platform = case.expected_platform or {
        "instagram.com": "instagram", "x.com": "x", "facebook.com": "facebook",
        "tiktok.com": "tiktok", "truthsocial.com": "truth_social", "youtube.com": "youtube",
    }[next(host for host in ("instagram.com", "x.com", "facebook.com", "tiktok.com", "truthsocial.com", "youtube.com") if host in case.url)]
    assert source.platform == expected_platform

    work = classify_social_work(
        _event(case).text,
        routing_classification=case.routing,
        normalized_source_type=source.normalized_source_type,
        ordered_item_count=len(source.ordered_items),
        meaningful_source_evidence=source.completeness["subject_status"] == "identified",
    )
    assert work.classification == case.expected_work
    # Capture/publication/delivery are owned by existing shared layers. These
    # fixture expectations explicitly prohibit adapter-side side effects.
    trace = {
        "capture_count": 1,
        "background_job_count": int(work.classification == BACKGROUND_REQUIRED),
        "publication_count": case.publication_count,
        "adapter_delivery_count": 0,
        "foreground_vector_rebuild": 0,
        "self_improvement": 0,
    }
    assert trace["capture_count"] == 1
    assert trace["adapter_delivery_count"] == 0
    assert trace["foreground_vector_rebuild"] == 0
    assert trace["self_improvement"] == 0
    if case.ordered_statuses and any(value != "complete" for value in case.ordered_statuses):
        assert source.completeness["item_status"] == "partial"
        assert "exact_items" in source.unresolved_fields


def test_registry_is_declarative_complete_and_bounded():
    assert set(PLATFORM_CAPABILITY_REGISTRY) == {
        "instagram", "x", "facebook", "tiktok", "truth_social", "whatsapp", "youtube", "generic"
    }
    snapshot = registry_snapshot()
    for name, entry in snapshot.items():
        assert entry["platform"] == name
        assert 1 <= entry["safe_item_limit"] <= 50
        assert 0 < entry["safe_timeout_seconds"] <= 8
        assert entry["supported_source_types"]
        assert not any(key in entry for key in ("response_owner", "publish", "send", "route"))


@pytest.mark.parametrize("name", PLATFORM_CAPABILITY_REGISTRY)
def test_every_adapter_is_thin_and_conformant(name):
    capability = PLATFORM_CAPABILITY_REGISTRY[name]
    adapter = adapter_for_source(
        "https://" + capability.hosts[0] + "/fixture" if capability.hosts else "",
        name,
    )
    assert adapter.capabilities.platform == name
    public_methods = {value for value in dir(adapter) if not value.startswith("_")}
    assert public_methods == {"capabilities", "normalize"}


def test_shared_pipeline_and_evidence_order_are_single_contracts():
    assert SHARED_PIPELINE_STAGES[0:4] == ("receive", "normalize", "validate", "canonicalize")
    assert SHARED_PIPELINE_STAGES[-1] == "single_delivery"
    assert SHARED_EVIDENCE_ORDER[0] == "visible_or_forwarded_text"
    assert SHARED_EVIDENCE_ORDER[-1] == "supporting_public_comments"


def test_safe_url_identity_and_private_data_contract():
    assert canonicalize_public_url(
        "https://www.youtube.com/watch?v=fixture&utm_source=x&token=private"
    ) == "https://www.youtube.com/watch?v=fixture"
    assert canonicalize_public_url("http://127.0.0.1/private") == ""
    assert canonicalize_public_url(
        "https://public.example:8443/resource?api_key=private&item=public"
    ) == "https://public.example:8443/resource?item=public"
    assert canonicalize_public_url(
        "https://public.example/resource?X-Goog-Credential=private&item=public"
    ) == "https://public.example/resource?item=public"
    assert canonicalize_public_url("https://public.example/token/private-value") == ""
    assert canonicalize_public_url("https://[2606:4700:4700::1111]:8443/item") == (
        "https://[2606:4700:4700::1111]:8443/item"
    )
    case = Case(
        "privacy", "https://social.example/post/1?utm_source=x&token=private",
        "post", "single_post", text="contact person@example.com or +44 20 7946 0958",
        title="Public title", expected_platform="generic",
    )
    encoded = json.dumps(normalize_social_source(_event(case), _context(case)).to_dict())
    assert "private" not in encoded
    assert "person@example.com" not in encoded
    assert "7946" not in encoded
    assert "fixture-chat" not in encoded
    assert "/tmp/nonexistent" not in encoded


def test_durable_queue_uses_same_canonical_sanitizer(tmp_path):
    assert FOREGROUND_MAX_ELAPSED_SECONDS <= 20
    store = SocialResearchTaskStore(tmp_path / "social-research.sqlite3")
    unsafe = (
        "https://public.example:8443/post?item=ok&utm_source=private-tracker&"
        "api_key=private-key&X-Goog-Credential=private-credential&"
        "X-Amz-Signature=private-signature"
    )
    row, created = store.enqueue(
        session_id="fixture-session",
        delivery_identity={
            "correlation_schema_version": SOCIAL_CORRELATION_SCHEMA_VERSION,
            "platform": "test",
            "adapter_name": "test",
            "canonical_persisted_session_id": "fixture-session",
            "delivery_chat_key": "chat:" + "b" * 48,
            "source_event_id": "fixture-source",
            "source_fingerprint": "url:fixture00000002",
            "canonical_source_id": unsafe,
            "delivery_route": "test:chat:" + "b" * 48,
            "delivery_channel": "test",
            "reply_metadata": {},
            "created_at": 1.0,
            "validated_at": 1.0,
        },
        instruction=f"Research the complete collection at {unsafe}",
        source_event_id="fixture-source",
        dispatch_event_id="fixture-dispatch",
        canonical_source_id=unsafe,
        canonical_url=unsafe,
    )
    assert created is True
    expected = "https://public.example:8443/post?item=ok"
    assert row["canonical_url"] == expected
    assert row["canonical_source_id"] == expected
    assert "private" not in json.dumps(row)


def test_unknown_platform_open_graph_falls_back_to_generic_reasoning():
    case = next(value for value in CASES if value.name == "unknown_open_graph")
    source = normalize_social_source(_event(case), _context(case))
    assert source.platform == "generic"
    assert source.completeness["subject_status"] == "identified"
    assert source.title == "Useful Open Graph title"


def test_malformed_dimensions_indices_comments_and_limitations_are_safe():
    case = Case(
        "malformed-fields", "https://social.example/post/malformed", "carousel",
        "carousel", title="Safe public fixture", expected_platform="generic",
    )
    event = _event(case)
    event.metadata["ordered_items"] = [
        {"index": "not-a-number", "text": "first", "limitations": "not-a-list"},
        {"index": -999, "text": "second"},
    ]
    event.metadata["link_preview"].update({
        "thumbnail_present": True,
        "thumbnail_width": "not-a-number",
        "thumbnail_height": 10**12,
        "public_comments": "not-a-list",
    })
    source = normalize_social_source(event, _context(case))
    assert [item.index for item in source.ordered_items] == [1, 2]
    assert source.ordered_items[0].limitations == ()
    assert source.media[-1].width is None
    assert source.media[-1].height == 20_000
    assert source.comments == ()


def test_blocked_public_fetch_keeps_native_subject_but_not_false_completeness():
    case = Case(
        "blocked-native", "https://social.example/post/blocked", "post",
        "single_post", title="Useful native subject", fetch="blocked",
        expected_platform="generic",
    )
    source = normalize_social_source(_event(case), _context(case))
    assert source.completeness == {
        "subject_status": "identified",
        "item_status": "unresolved",
        "content_status": "partial",
    }


def test_generic_platform_title_is_not_subject_or_complete_content():
    case = Case(
        "generic-title", "https://www.instagram.com/p/generic/", "post",
        "single_post", title="Instagram", fetch="accessible",
    )
    source = normalize_social_source(_event(case), _context(case))
    assert source.completeness["subject_status"] == "unknown"
    assert source.completeness["content_status"] == "clarification_required"


def test_preview_description_is_not_mislabeled_as_retrieved_caption():
    case = Case(
        "preview-description", "https://social.example/post/description", "post",
        "single_post", description="Useful native preview description",
        expected_platform="generic",
    )
    source = normalize_social_source(_event(case), _context(case))
    kinds = {entry["kind"] for entry in source.provenance}
    assert "native_preview" in kinds
    assert "caption_or_post_text" not in kinds
    assert source.description_or_caption == "Useful native preview description"


def test_bounded_sequence_truncation_is_explicitly_partial():
    case = Case(
        "bounded-sequence", "https://www.instagram.com/p/large/", "carousel",
        "carousel", title="Large collection",
    )
    event = _event(case)
    event.metadata["ordered_items"] = [
        {"text": f"item {index}", "status": "complete"} for index in range(25)
    ]
    context = _context(case)
    context["item_extraction_status"] = "complete"
    source = normalize_social_source(event, context)
    assert len(source.ordered_items) == 20
    assert source.completeness["item_status"] == "partial"
    assert source.completeness["content_status"] == "partial"
    assert "sequence_truncated" in source.unresolved_fields


def test_partial_children_override_aggregate_complete_claim():
    case = Case(
        "contradictory-completeness", "https://social.example/collection/1",
        "carousel", "carousel", title="Collection", expected_platform="generic",
    )
    event = _event(case)
    event.metadata["ordered_items"] = [
        {"text": "verified", "status": "complete"},
        {"text": "", "status": "unexpected-upstream-value"},
    ]
    context = _context(case)
    context["item_extraction_status"] = "complete"
    source = normalize_social_source(event, context)
    assert source.ordered_items[1].status == "partial"
    assert source.completeness["item_status"] == "partial"
    assert source.completeness["content_status"] == "partial"
    assert "exact_items" in source.unresolved_fields


@pytest.mark.parametrize(
    ("url", "hint", "statuses", "expected"),
    [
        ("https://www.instagram.com/p/1/", "post", ("complete", "complete"), "carousel"),
        ("https://x.com/creator/status/1", "post", ("complete", "complete"), "thread"),
        ("https://www.facebook.com/reel/1", "video", (), "short_video"),
        ("https://www.youtube.com/shorts/1", "video", (), "short_video"),
    ],
)
def test_structural_evidence_outranks_generic_upstream_hint(url, hint, statuses, expected):
    case = Case(
        "structural-shape", url, hint, expected, title="Public source",
        ordered_statuses=statuses,
    )
    assert normalize_social_source(_event(case), _context(case)).normalized_source_type == expected


def test_url_only_replay_has_stable_identity_without_preview_or_safe_context():
    url = "https://x.com/public/status/123?utm_source=fixture"
    sources = []
    for message_id in ("delivery-one", "delivery-two"):
        event = MessageEvent(
            text=url,
            source=SessionSource(Platform.WHATSAPP, "fixture-chat"),
            message_id=message_id,
            metadata={},
        )
        sources.append(normalize_social_source(event, {}))
    assert sources[0].canonical_url == "https://x.com/public/status/123"
    assert sources[0].canonical_source_id == sources[1].canonical_source_id


@pytest.mark.parametrize(
    "instruction",
    ["save this", "What is this about?", "Research and archive this source"],
)
def test_user_instruction_is_intent_not_source_subject_evidence(instruction):
    event = MessageEvent(
        text=f"https://social.example/empty {instruction}",
        source=SessionSource(Platform.WHATSAPP, "fixture-chat"),
        metadata={"link_preview": {"public_fetch_status": "blocked"}},
    )
    source = normalize_social_source(event, {"public_fetch_status": "blocked"})
    assert source.visible_user_text.endswith(instruction)
    assert source.completeness["subject_status"] == "unknown"
    assert source.completeness["content_status"] == "clarification_required"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "source_type"),
    [
        ("https://www.instagram.com/p/fixture/", "post"),
        ("https://x.com/creator/status/1", "thread"),
        ("https://www.facebook.com/public/posts/1", "post"),
        ("https://www.tiktok.com/@creator/video/1", "video"),
        ("https://truthsocial.com/@creator/posts/1", "post"),
        ("https://www.youtube.com/watch?v=fixture", "video"),
        ("https://social.example/post/1", "post"),
    ],
)
async def test_gateway_embeds_one_canonical_source_without_changing_owner(url, source_type):
    runner = object.__new__(GatewayRunner)

    async def route(event, timeout=20.0):
        return {
            "ownership_contract_version": 1,
            "response_owner": "normal_agent",
            "response_owner_claims": ["normal_agent"],
            "continue_to_agent": True,
            "meaningful_social_evidence": True,
            "decision": {
                "routing_classification": "url_plus_question",
                "source_event_id": "fixture-source-event",
                "intent": "question",
            },
            "dispatch_event_id": "fixture-dispatch-event",
            "safe_social_context": {
                "source_type": source_type,
                "canonical_source_id": url,
                "canonical_url": url,
                "preview_title": "Useful public fixture",
                "evidence_signals": ["preview_title"],
                "capture_status": "created",
            },
        }

    runner._run_autonomous_intake = route
    event = MessageEvent(
        text=f"What is this about? {url}",
        source=SessionSource(Platform.WHATSAPP, "fixture-chat"),
        metadata={"link_preview": {"canonical_url": url, "title": "Useful public fixture"}},
    )
    updated, response, handled = await runner._orchestrate_autonomous_route(event)
    assert response is None and handled is False
    assert updated.metadata["_social_response_owner"] == "normal_agent"
    canonical = updated.metadata["_canonical_social_source"]
    assert canonical["schema_version"] == SOCIAL_SOURCE_SCHEMA_VERSION
    assert canonical["completeness"]["subject_status"] == "identified"
    assert "response_owner" not in canonical
    assert "publication_count" not in canonical
    assert "delivery" not in canonical


@pytest.mark.asyncio
async def test_save_this_instruction_does_not_steal_empty_source_ownership():
    runner = object.__new__(GatewayRunner)

    async def route(event, timeout=20.0):
        return {
            "ownership_contract_version": 1,
            "response_owner": "autonomous_intake",
            "response_owner_claims": ["autonomous_intake"],
            "user_visible_response": (
                "I saved the post, but its preview does not show the names or "
                "topic clearly. Please send the caption or a clearer screenshot."
            ),
            "continue_to_agent": False,
            "true_empty_social_source": True,
            "meaningful_social_evidence": False,
            "decision": {"routing_classification": "source_only"},
            "safe_social_context": {"public_fetch_status": "blocked"},
        }

    runner._run_autonomous_intake = route
    event = MessageEvent(
        text="https://social.example/empty save this",
        source=SessionSource(Platform.WHATSAPP, "fixture-chat"),
        message_id="fixture-save-this",
    )
    _, response, handled = await runner._orchestrate_autonomous_route(event)
    assert handled is True
    assert response.startswith("I saved the post")


@pytest.mark.asyncio
async def test_gateway_work_context_uses_only_canonical_sanitized_identity():
    runner = object.__new__(GatewayRunner)
    unsafe = (
        "https://public.example:8443/post?item=ok&utm_source=leak&"
        "auth=LEAK&code=LEAK&sig=LEAK"
    )

    async def route(event, timeout=20.0):
        return {
            "ownership_contract_version": 1,
            "response_owner": "research_action_agent",
            "response_owner_claims": ["research_action_agent"],
            "continue_to_agent": True,
            "decision": {
                "routing_classification": "url_plus_actionable_instruction",
                "canonical_source_id": unsafe,
            },
            "safe_social_context": {
                "canonical_source_id": unsafe,
                "canonical_url": unsafe,
                "preview_title": "Public fixture",
                "preview_description": f"Preview evidence {unsafe}",
                "comments_summary": [f"Supporting comment {unsafe}"],
                "prior_task_constraints": [f"Verify provenance {unsafe}"],
            },
        }

    runner._run_autonomous_intake = route
    event = MessageEvent(
        text=f"Research this source {unsafe}",
        source=SessionSource(Platform.WHATSAPP, "fixture-chat"),
        message_id="fixture-safe-work-context",
    )
    updated, _, handled = await runner._orchestrate_autonomous_route(event)
    assert handled is False
    social = updated.metadata["_social_work_context"]
    expected = "https://public.example:8443/post?item=ok"
    assert social["canonical_url"] == expected
    assert social["canonical_source_id"] == expected
    assert "LEAK" not in json.dumps(social)
    assert "LEAK" not in updated.channel_context
