"""Canonical, platform-neutral social-source normalization.

Platform adapters may describe what they received; this module turns that
description into one safe contract.  It deliberately contains no response
ownership, publication, mutation, delivery, or agent-dispatch code.  Those
decisions remain in the gateway and durable orchestration layers.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


SOCIAL_SOURCE_SCHEMA_VERSION = "hermes.social-source.v1"

NORMALIZED_SOURCE_TYPES = frozenset({
    "single_post",
    "thread",
    "story",
    "carousel",
    "collection",
    "short_video",
    "long_video",
    "image",
    "audio",
    "conversation",
    "quoted_or_shared_post",
    "live_or_expired",
    "unknown_social_source",
})

CONTENT_OUTCOMES = frozenset({
    "complete",
    "partial",
    "blocked",
    "private",
    "expired",
    "unavailable",
    "malformed",
    "timed_out",
    "unsupported_media",
    "clarification_required",
})

SHARED_EVIDENCE_ORDER = (
    "visible_or_forwarded_text",
    "native_preview",
    "native_media",
    "ocr_or_visual_understanding",
    "caption_or_post_text",
    "transcript_or_on_screen_text",
    "ordered_items",
    "public_metadata",
    "bounded_public_discovery",
    "supporting_public_comments",
)

SHARED_PIPELINE_STAGES = (
    "receive",
    "normalize",
    "validate",
    "canonicalize",
    "capture_or_deduplicate",
    "extract_native_evidence",
    "infer_subject",
    "classify_user_intent",
    "classify_workload",
    "select_response_owner",
    "foreground_answer_or_durable_job",
    "publication_eligibility",
    "idempotent_mutation",
    "single_delivery",
)

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_URL_RE = re.compile(r"https?://[^\s)\]>\"']+", re.I)
_TRACKING_QUERY_NAMES = frozenset({
    "fbclid", "gclid", "igshid", "mc_cid", "mc_eid", "si", "spm",
    "ref", "ref_src", "source", "feature",
})
_SECRET_QUERY_NAMES = frozenset({
    "access_token", "auth", "authorization", "code", "cookie", "credential",
    "api_key", "key", "media_key", "password", "session", "sessionid", "signature", "sig", "secret",
    "token", "x-amz-credential", "x-amz-security-token", "x-amz-signature",
    "x-goog-credential", "x-goog-signature",
})
_SECRET_PATH_LABEL_RE = re.compile(
    r"(?:^|/)(?:access[-_]?token|api[-_]?key|auth(?:orization)?|credential|"
    r"cookie|media[-_]?key|password|session(?:id)?|signature|secret|token)(?:/|$)",
    re.I,
)


def _bounded_text(value: Any, limit: int) -> str:
    text = _CONTROL_RE.sub(" ", str(value or ""))
    text = re.sub(r"(?i)\b\d{5,}@(s\.whatsapp\.net|g\.us)\b", "[REDACTED_CHAT]", text)
    text = re.sub(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", "[REDACTED_EMAIL]", text)
    text = re.sub(
        r"(?<![\w])\+?\d(?:[\s().-]*\d){6,14}(?!\d)",
        "[REDACTED_PHONE]",
        text,
    )
    text = re.sub(
        r"(?i)\b(?:authorization|cookie|media[_ -]?key|session|token|secret)\s*[:=]\s*\S+",
        "[REDACTED_SECRET]",
        text,
    )
    text = _URL_RE.sub(
        lambda match: canonicalize_public_url(match.group(0)) or "[REDACTED_PRIVATE_URL]",
        text,
    )
    return re.sub(r"[ \t]+", " ", text).strip()[: max(0, int(limit))]


def canonicalize_public_url(value: Any) -> str:
    """Return one public, credential-free, tracking-minimized URL."""
    candidate = str(value or "").strip()
    if not candidate:
        return ""
    try:
        parsed = urlsplit(candidate)
        host = (parsed.hostname or "").rstrip(".").casefold()
        if parsed.scheme not in {"http", "https"} or not host:
            return ""
        if parsed.username or parsed.password:
            return ""
        if host == "localhost" or host.endswith((".local", ".internal", ".localhost")):
            return ""
        try:
            if not ipaddress.ip_address(host).is_global:
                return ""
        except ValueError:
            pass
        path = re.sub(r"/{2,}", "/", parsed.path or "/")
        if _SECRET_PATH_LABEL_RE.search(path):
            return ""
        try:
            port = parsed.port
        except ValueError:
            return ""
        query = []
        for key, item in parse_qsl(parsed.query, keep_blank_values=True):
            lowered = key.casefold()
            normalized_key = re.sub(r"[^a-z0-9]+", "_", lowered).strip("_")
            if (
                lowered.startswith("utm_")
                or lowered in _TRACKING_QUERY_NAMES
                or lowered in _SECRET_QUERY_NAMES
                or normalized_key in _SECRET_QUERY_NAMES
                or lowered.endswith(("_token", "_secret", "_signature"))
                or normalized_key.endswith(("_token", "_secret", "_signature", "_credential", "_password"))
            ):
                continue
            query.append((key, item))
        display_host = f"[{host}]" if ":" in host else host
        default_port = (parsed.scheme.casefold() == "http" and port == 80) or (
            parsed.scheme.casefold() == "https" and port == 443
        )
        netloc = display_host + (f":{port}" if port and not default_port else "")
        return urlunsplit(
            (parsed.scheme.casefold(), netloc, path, urlencode(query, doseq=True), "")
        )[:2048]
    except (TypeError, ValueError):
        return ""


def _safe_opaque_id(value: Any, *, namespace: str = "source") -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if text.startswith(("http://", "https://")):
        public = canonicalize_public_url(text)
        if public:
            return public
    if re.fullmatch(r"[a-z][a-z0-9_-]{0,31}:[0-9a-f]{16,64}", text, re.I):
        return text[:128]
    return f"{namespace}:" + hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:32]


def _iso_timestamp(value: Any) -> str:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, float)):
        try:
            dt = datetime.fromtimestamp(float(value), timezone.utc)
        except (ValueError, OSError, OverflowError):
            return ""
    else:
        raw = str(value or "").strip()
        if not raw:
            return ""
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


@dataclass(frozen=True)
class PlatformCapabilities:
    platform: str
    hosts: tuple[str, ...]
    supported_source_types: tuple[str, ...]
    native_preview_fields: tuple[str, ...]
    public_metadata_methods: tuple[str, ...]
    public_text_availability: str
    media_availability: str
    sequence_discovery: str
    story_expiry_behavior: str
    comment_availability: str
    transcript_availability: str
    common_access_limitations: tuple[str, ...]
    safe_item_limit: int
    safe_timeout_seconds: float


PLATFORM_CAPABILITY_REGISTRY: dict[str, PlatformCapabilities] = {
    "instagram": PlatformCapabilities(
        "instagram", ("instagram.com", "instagr.am"),
        ("single_post", "carousel", "story", "short_video", "quoted_or_shared_post"),
        ("title", "description", "creator", "site_name", "thumbnail"),
        ("open_graph", "oembed", "public_html"), "often_partial", "public_when_available",
        "bounded_carousel", "ephemeral_or_login_limited", "supporting_only", "caption_or_public_audio_only",
        ("login_wall", "expired_story", "blocked_public_html"), 20, 6.0,
    ),
    "x": PlatformCapabilities(
        "x", ("x.com", "twitter.com"),
        ("single_post", "thread", "quoted_or_shared_post", "image", "short_video"),
        ("title", "description", "creator", "site_name", "thumbnail"),
        ("open_graph", "public_html", "public_search"), "often_partial", "public_when_available",
        "original_author_sequence", "not_applicable", "supporting_only", "public_media_only",
        ("login_wall", "reply_visibility", "deleted_posts"), 30, 6.0,
    ),
    "facebook": PlatformCapabilities(
        "facebook", ("facebook.com", "fb.com", "fb.watch"),
        ("single_post", "carousel", "story", "short_video", "long_video", "quoted_or_shared_post"),
        ("title", "description", "creator", "site_name", "thumbnail"),
        ("open_graph", "public_html"), "often_login_limited", "public_when_available",
        "bounded_album", "ephemeral_or_login_limited", "supporting_only", "public_media_only",
        ("login_wall", "privacy_controls", "expired_story"), 20, 6.0,
    ),
    "tiktok": PlatformCapabilities(
        "tiktok", ("tiktok.com",),
        ("short_video", "carousel", "image"),
        ("title", "description", "creator", "site_name", "thumbnail"),
        ("oembed", "open_graph", "public_html"), "caption_when_public", "public_when_available",
        "bounded_photo_post", "not_applicable", "supporting_only", "public_or_local_transcription",
        ("login_wall", "region_block", "dynamic_page"), 20, 6.0,
    ),
    "truth_social": PlatformCapabilities(
        "truth_social", ("truthsocial.com",),
        ("single_post", "thread", "quoted_or_shared_post", "image", "short_video"),
        ("title", "description", "creator", "site_name", "thumbnail"),
        ("open_graph", "public_html", "public_search"), "public_when_available", "public_when_available",
        "original_author_sequence", "not_applicable", "supporting_only", "public_media_only",
        ("dynamic_page", "deleted_posts", "reply_visibility"), 30, 6.0,
    ),
    "whatsapp": PlatformCapabilities(
        "whatsapp", (),
        ("single_post", "conversation", "quoted_or_shared_post", "image", "short_video", "audio"),
        ("visible_text", "forwarded_text", "quoted_text", "external_ad_reply", "thumbnail"),
        ("native_event",), "native_only", "user_supplied",
        "bounded_conversation_context", "native_evidence_only", "not_public", "user_supplied_audio",
        ("end_to_end_private", "forwarded_source_may_be_missing"), 30, 4.0,
    ),
    "youtube": PlatformCapabilities(
        "youtube", ("youtube.com", "youtu.be"),
        ("short_video", "long_video", "collection"),
        ("title", "description", "creator", "site_name", "thumbnail"),
        ("oembed", "open_graph", "public_html", "public_transcript"), "usually_public", "public_when_available",
        "playlist_or_chapters", "live_may_expire", "supporting_only", "public_when_available",
        ("transcript_disabled", "region_block", "private_video", "removed_video"), 50, 8.0,
    ),
    "generic": PlatformCapabilities(
        "generic", (),
        tuple(sorted(NORMALIZED_SOURCE_TYPES)),
        ("title", "description", "creator", "site_name", "thumbnail"),
        ("open_graph", "oembed", "public_html"), "unknown", "public_when_available",
        "none_unless_declared", "unknown", "supporting_only", "when_publicly_declared",
        ("unknown_platform", "metadata_only"), 12, 6.0,
    ),
}


def capabilities_for_url(url: Any, transport_platform: Any = "") -> PlatformCapabilities:
    public = canonicalize_public_url(url)
    host = (urlsplit(public).hostname or "").casefold() if public else ""
    for name, capability in PLATFORM_CAPABILITY_REGISTRY.items():
        if name == "generic":
            continue
        if any(host == domain or host.endswith("." + domain) for domain in capability.hosts):
            return capability
    # A public link whose host is not registered is a generic public source.
    # The transport (for example WhatsApp) describes how it arrived, not the
    # source platform.  Transport fallback is only appropriate for attached
    # media or conversations with no public source URL.
    if host:
        return PLATFORM_CAPABILITY_REGISTRY["generic"]
    transport = str(getattr(transport_platform, "value", transport_platform) or "").casefold()
    return PLATFORM_CAPABILITY_REGISTRY.get(transport, PLATFORM_CAPABILITY_REGISTRY["generic"])


@dataclass(frozen=True)
class OrderedSocialItem:
    index: int
    item_id: str = ""
    author_or_creator: str = ""
    text: str = ""
    media_kind: str = ""
    status: str = "complete"
    is_original_author: Optional[bool] = None
    published_at: str = ""
    limitations: tuple[str, ...] = ()


@dataclass(frozen=True)
class SocialMediaDescriptor:
    kind: str
    mime_type: str = ""
    width: Optional[int] = None
    height: Optional[int] = None
    duration_seconds: Optional[float] = None
    content_hash: str = ""
    status: str = "available"


@dataclass(frozen=True)
class SocialSource:
    schema_version: str
    platform: str
    platform_source_type: str
    normalized_source_type: str
    canonical_source_id: str
    canonical_url: str = ""
    parent_source_id: str = ""
    root_source_id: str = ""
    author_or_creator: str = ""
    visible_user_text: str = ""
    native_preview: Mapping[str, Any] = field(default_factory=dict)
    title: str = ""
    description_or_caption: str = ""
    published_at: str = ""
    received_at: str = ""
    ordered_items: tuple[OrderedSocialItem, ...] = ()
    media: tuple[SocialMediaDescriptor, ...] = ()
    quoted_or_shared_source: Mapping[str, Any] = field(default_factory=dict)
    comments: tuple[str, ...] = ()
    OCR_results: tuple[Mapping[str, Any], ...] = ()
    transcript: str = ""
    visual_subject_hints: tuple[str, ...] = ()
    public_metadata: Mapping[str, Any] = field(default_factory=dict)
    public_fetch_status: str = "unavailable"
    completeness: Mapping[str, str] = field(default_factory=dict)
    unresolved_fields: tuple[str, ...] = ()
    access_limitations: tuple[str, ...] = ()
    provenance: tuple[Mapping[str, Any], ...] = ()
    capture_status: str = ""
    publication_eligibility: str = "unknown"
    pending_task_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _source_type(
    capability: PlatformCapabilities,
    url: str,
    source_hint: str,
    event: Any,
    ordered_count: int,
) -> tuple[str, str]:
    hint = re.sub(r"[^a-z0-9_-]", "_", str(source_hint or "").casefold()).strip("_")[:60]
    aliases = {
        "post": "single_post", "tweet": "single_post", "status": "single_post",
        "reel": "short_video", "short": "short_video",
        "album": "carousel", "photo_post": "carousel", "playlist": "collection",
        "voice": "audio", "voice_note": "audio", "quoted_post": "quoted_or_shared_post",
        "repost": "quoted_or_shared_post", "reshare": "quoted_or_shared_post",
    }
    # Generic upstream labels do not outrank URL shape or ordered children.
    # Specific normalized hints (carousel, story, thread, short_video, etc.)
    # remain authoritative adapter evidence.
    generic_hints = {"post", "tweet", "status", "video"}
    normalized = (
        ""
        if hint in generic_hints
        else aliases.get(hint, hint if hint in NORMALIZED_SOURCE_TYPES else "")
    )
    path = urlsplit(url).path.casefold() if url else ""
    query = dict(parse_qsl(urlsplit(url).query)) if url else {}
    message_type = str(getattr(getattr(event, "message_type", None), "value", "") or "").casefold()
    if not normalized:
        if capability.platform == "instagram":
            normalized = "story" if "/stories/" in path else "short_video" if "/reel" in path else "carousel" if ordered_count > 1 else "single_post"
        elif capability.platform in {"x", "truth_social"}:
            normalized = "thread" if ordered_count > 1 else "single_post"
        elif capability.platform == "facebook":
            normalized = "story" if "/stories/" in path else "short_video" if "/reel" in path else "carousel" if ordered_count > 1 else "long_video" if "/watch" in path else "single_post"
        elif capability.platform == "tiktok":
            normalized = "carousel" if "/photo/" in path or ordered_count > 1 else "short_video"
        elif capability.platform == "youtube":
            normalized = "collection" if "list" in query else "short_video" if "/shorts/" in path else "long_video"
        elif capability.platform == "whatsapp":
            normalized = {
                "photo": "image", "video": "short_video", "audio": "audio",
                "voice": "audio", "document": "single_post",
            }.get(message_type, "quoted_or_shared_post" if getattr(event, "reply_to_text", None) else "conversation")
        elif ordered_count > 1:
            normalized = "collection"
        elif url:
            normalized = "single_post"
        else:
            normalized = {"photo": "image", "video": "short_video", "audio": "audio", "voice": "audio"}.get(message_type, "unknown_social_source")
    if normalized not in NORMALIZED_SOURCE_TYPES:
        normalized = "unknown_social_source"
    return hint or normalized, normalized


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _useful_subject_text(value: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()
    if not normalized:
        return False
    generic = {
        "facebook", "instagram", "post", "social post", "social media",
        "tiktok", "truth social", "twitter", "video", "watch", "whatsapp",
        "x", "youtube",
    }
    return normalized not in generic


def _bounded_int(value: Any, *, minimum: int = 0, maximum: int = 100_000) -> Optional[int]:
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return max(minimum, min(parsed, maximum))


def _ordered_items(raw: Any, limit: int) -> tuple[OrderedSocialItem, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    items: list[OrderedSocialItem] = []
    for position, value in enumerate(raw[:limit], start=1):
        item = _mapping(value)
        status = str(item.get("status") or ("partial" if item.get("missing") else "complete")).casefold()
        if status not in CONTENT_OUTCOMES:
            # Unknown child status is unresolved evidence, never proof of
            # completeness or publication readiness.
            status = "partial"
        original = item.get("is_original_author")
        raw_limitations = item.get("limitations")
        limitations = raw_limitations if isinstance(raw_limitations, (list, tuple)) else ()
        items.append(OrderedSocialItem(
            # Input sequence is authoritative.  A platform-supplied display
            # number is untrusted metadata and must not reorder or collide.
            index=position,
            item_id=_safe_opaque_id(item.get("item_id") or item.get("id"), namespace="item"),
            author_or_creator=_bounded_text(item.get("author_or_creator") or item.get("author"), 200),
            text=_bounded_text(item.get("text") or item.get("caption"), 2000),
            media_kind=re.sub(r"[^a-z0-9_-]", "", str(item.get("media_kind") or "").casefold())[:40],
            status=status,
            is_original_author=original if isinstance(original, bool) else None,
            published_at=_iso_timestamp(item.get("published_at")),
            limitations=tuple(_bounded_text(v, 120) for v in limitations[:8] if _bounded_text(v, 120)),
        ))
    return tuple(items)


def _media_descriptors(event: Any, preview: Mapping[str, Any], limit: int) -> tuple[SocialMediaDescriptor, ...]:
    types = list(getattr(event, "media_types", None) or [])
    count = max(len(getattr(event, "media_urls", None) or []), len(types))
    media: list[SocialMediaDescriptor] = []
    for index in range(min(count, limit)):
        mime = _bounded_text(types[index] if index < len(types) else "", 80)
        kind = mime.split("/", 1)[0] if "/" in mime else "attachment"
        media.append(SocialMediaDescriptor(kind=kind, mime_type=mime, status="user_supplied"))
    if preview.get("thumbnail_present") and len(media) < limit:
        digest = str(preview.get("thumbnail_sha256") or "")
        media.append(SocialMediaDescriptor(
            kind="image",
            mime_type="image/preview",
            width=_bounded_int(preview.get("thumbnail_width"), maximum=20_000),
            height=_bounded_int(preview.get("thumbnail_height"), maximum=20_000),
            content_hash=digest if re.fullmatch(r"[0-9a-f]{64}", digest) else "",
            status="native_preview",
        ))
    return tuple(media)


class SocialPlatformAdapter:
    """Thin normalizer: no routing, publication, mutation, or delivery methods."""

    def __init__(self, capabilities: PlatformCapabilities) -> None:
        self.capabilities = capabilities

    def normalize(self, event: Any, safe_context: Optional[Mapping[str, Any]] = None) -> SocialSource:
        context = _mapping(safe_context)
        metadata = _mapping(getattr(event, "metadata", None))
        preview = _mapping(metadata.get("link_preview") or context.get("native_preview"))
        canonical_url = canonicalize_public_url(
            context.get("canonical_url")
            or preview.get("canonical_url")
            or preview.get("source_url")
        )
        ordered_raw = context.get("ordered_items") or metadata.get("ordered_items") or preview.get("ordered_items")
        ordered = _ordered_items(ordered_raw, self.capabilities.safe_item_limit)
        ordered_truncated = bool(
            isinstance(ordered_raw, (list, tuple))
            and len(ordered_raw) > self.capabilities.safe_item_limit
        )
        platform_hint, normalized_type = _source_type(
            self.capabilities,
            canonical_url,
            str(context.get("platform_source_type") or context.get("source_type") or preview.get("source_type") or ""),
            event,
            len(ordered),
        )
        title = _bounded_text(context.get("preview_title") or preview.get("title"), 500)
        description = _bounded_text(
            context.get("preview_description") or preview.get("description"), 2000
        )
        caption_text = _bounded_text(
            context.get("caption_text") or context.get("post_text") or preview.get("caption"),
            4000,
        )
        creator = _bounded_text(context.get("creator") or preview.get("creator") or preview.get("author"), 300)
        visible = _bounded_text(context.get("visible_user_text") or getattr(event, "text", ""), 6000)
        ocr_text = _bounded_text(context.get("ocr_text") or preview.get("thumbnail_ocr") or preview.get("media_ocr"), 4000)
        visual = _bounded_text(context.get("visual_subject_hints") or preview.get("thumbnail_visual_context"), 1200)
        transcript = _bounded_text(context.get("transcript") or preview.get("audio_transcript"), 8000)
        raw_comments = context.get("comments_summary") or preview.get("public_comments") or []
        comments_input = raw_comments if isinstance(raw_comments, (list, tuple)) else ()
        comments = tuple(
            _bounded_text(value, 500)
            for value in comments_input[:4]
            if _bounded_text(value, 500)
        )
        forwarded_text = _bounded_text(
            context.get("forwarded_text") or preview.get("forwarded_text"), 4000
        )
        subject_signal = bool(
            _useful_subject_text(title)
            or _useful_subject_text(description)
            or _useful_subject_text(caption_text)
            or _useful_subject_text(creator)
            or ocr_text or visual or transcript
            or forwarded_text or any(item.text for item in ordered)
        )
        missing_items = ordered_truncated or any(item.status != "complete" for item in ordered)
        item_status = str(context.get("item_extraction_status") or "").casefold()
        if item_status not in {"complete", "partial", "unresolved"}:
            item_status = "partial" if missing_items else "complete" if ordered else "unresolved"
        elif missing_items:
            # Concrete child evidence dominates a contradictory aggregate
            # claim from an upstream extractor.
            item_status = "partial"
        fetch_status = re.sub(r"[^a-z0-9_-]", "", str(context.get("public_fetch_status") or preview.get("public_fetch_status") or "unavailable").casefold())[:40]
        access = [_bounded_text(v, 160) for v in (context.get("access_limitations") or [])[:16] if _bounded_text(v, 160)]
        if normalized_type in {"story", "live_or_expired"} and fetch_status in {"blocked", "private", "unavailable", "expired"}:
            access.append("original ephemeral source not publicly retrievable")
        if fetch_status in {"blocked", "private", "expired", "unavailable", "timed_out"}:
            access.append(f"public_fetch_{fetch_status}")
        unresolved = [_bounded_text(v, 120) for v in (context.get("unresolved_fields") or [])[:24] if _bounded_text(v, 120)]
        if subject_signal and item_status != "complete" and "exact_items" not in unresolved:
            unresolved.append("exact_items")
        if ordered_truncated and "sequence_truncated" not in unresolved:
            unresolved.append("sequence_truncated")
        if not subject_signal and "subject" not in unresolved:
            unresolved.append("subject")
        content_status = (
            "complete" if subject_signal and item_status == "complete" and fetch_status not in {"blocked", "private", "expired", "unavailable", "malformed", "timed_out", "unsupported_media"}
            else "private" if fetch_status == "private"
            else "expired" if fetch_status == "expired"
            else "malformed" if fetch_status == "malformed"
            else "timed_out" if fetch_status == "timed_out"
            else "unsupported_media" if fetch_status == "unsupported_media"
            else "partial" if subject_signal
            else "clarification_required"
        )
        source_id = context.get("canonical_source_id") or canonical_url or getattr(event, "message_id", "")
        canonical_id = _safe_opaque_id(source_id, namespace=self.capabilities.platform)
        if not canonical_id:
            canonical_id = f"{self.capabilities.platform}:" + hashlib.sha256(
                (normalized_type + "|" + visible).encode("utf-8", "replace")
            ).hexdigest()[:32]
        quoted = _mapping(context.get("quoted_or_shared_source") or metadata.get("quoted_source"))
        safe_quoted = {
            "canonical_source_id": _safe_opaque_id(quoted.get("canonical_source_id") or quoted.get("id"), namespace="quoted"),
            "title": _bounded_text(quoted.get("title"), 300),
            "text": _bounded_text(quoted.get("text"), 1200),
        }
        safe_quoted = {key: value for key, value in safe_quoted.items() if value}
        native_preview = {
            "title": title,
            "description": description,
            "creator": creator,
            "site_name": _bounded_text(context.get("site_name") or preview.get("site_name"), 200),
            "thumbnail_present": bool(preview.get("thumbnail_present")),
            "matched_text": canonicalize_public_url(preview.get("matched_text")),
            "external_ad_reply_title": _bounded_text(
                preview.get("external_ad_reply_title"), 300
            ),
            "external_ad_reply_body": _bounded_text(
                preview.get("external_ad_reply_body"), 1200
            ),
            "external_ad_reply_source_url": canonicalize_public_url(
                preview.get("external_ad_reply_source_url")
            ),
            "provenance": _bounded_text(preview.get("provenance"), 80),
            "captured_at": _iso_timestamp(preview.get("captured_at")),
            "description_is_preview_evidence": bool(
                preview.get("description_is_preview_evidence")
            ),
        }
        native_preview = {key: value for key, value in native_preview.items() if value not in {"", False}}
        evidence: list[Mapping[str, Any]] = []
        for order, kind in enumerate(SHARED_EVIDENCE_ORDER, start=1):
            present = {
                "visible_or_forwarded_text": bool(_URL_RE.sub("", visible).strip()),
                "native_preview": bool(native_preview),
                "native_media": bool(getattr(event, "media_urls", None) or preview.get("thumbnail_present")),
                "ocr_or_visual_understanding": bool(ocr_text or visual),
                "caption_or_post_text": bool(caption_text),
                "transcript_or_on_screen_text": bool(transcript or ocr_text),
                "ordered_items": bool(ordered),
                "public_metadata": bool(context.get("public_metadata_summary")),
                "bounded_public_discovery": fetch_status not in {"", "not_attempted", "unavailable"},
                "supporting_public_comments": bool(comments),
            }[kind]
            if present:
                item: dict[str, Any] = {"order": order, "kind": kind}
                if kind == "native_preview":
                    preview_provenance = _bounded_text(preview.get("provenance"), 80)
                    preview_captured_at = _iso_timestamp(preview.get("captured_at"))
                    if preview_provenance:
                        item["source"] = preview_provenance
                    if preview_captured_at:
                        item["captured_at"] = preview_captured_at
                evidence.append(item)
        ocr_results = (
            ({"status": _bounded_text(context.get("ocr_status") or preview.get("thumbnail_ocr_status") or "success", 40), "text": ocr_text},)
            if ocr_text else ()
        )
        received_at = (
            _iso_timestamp(preview.get("captured_at"))
            or _iso_timestamp(getattr(event, "timestamp", None))
            or datetime.now(timezone.utc).isoformat()
        )
        return SocialSource(
            schema_version=SOCIAL_SOURCE_SCHEMA_VERSION,
            platform=self.capabilities.platform,
            platform_source_type=platform_hint,
            normalized_source_type=normalized_type,
            canonical_source_id=canonical_id,
            canonical_url=canonical_url,
            parent_source_id=_safe_opaque_id(context.get("parent_source_id"), namespace="parent"),
            root_source_id=_safe_opaque_id(context.get("root_source_id") or source_id, namespace="root"),
            author_or_creator=creator,
            visible_user_text=visible,
            native_preview=native_preview,
            title=title,
            description_or_caption=caption_text or description,
            published_at=_iso_timestamp(context.get("published_at") or preview.get("published_at")),
            received_at=received_at,
            ordered_items=ordered,
            media=_media_descriptors(event, preview, self.capabilities.safe_item_limit),
            quoted_or_shared_source=safe_quoted,
            comments=comments,
            OCR_results=ocr_results,
            transcript=transcript,
            visual_subject_hints=(visual,) if visual else (),
            public_metadata={
                "summary": _bounded_text(context.get("public_metadata_summary"), 1600),
                "method": _bounded_text(context.get("public_metadata_method"), 80),
            },
            public_fetch_status=fetch_status or "unavailable",
            completeness={
                "subject_status": "identified" if subject_signal else "unknown",
                "item_status": item_status,
                "content_status": content_status,
            },
            unresolved_fields=tuple(dict.fromkeys(unresolved)),
            access_limitations=tuple(dict.fromkeys(access)),
            provenance=tuple(evidence),
            capture_status=_bounded_text(context.get("capture_status"), 40),
            publication_eligibility=_bounded_text(context.get("publication_eligibility") or "unknown", 40),
            pending_task_id=_safe_opaque_id(context.get("pending_task_id"), namespace="task"),
        )


def adapter_for_source(url: Any = "", transport_platform: Any = "") -> SocialPlatformAdapter:
    return SocialPlatformAdapter(capabilities_for_url(url, transport_platform))


def normalize_social_source(event: Any, safe_context: Optional[Mapping[str, Any]] = None) -> SocialSource:
    context = _mapping(safe_context)
    metadata = _mapping(getattr(event, "metadata", None))
    preview = _mapping(metadata.get("link_preview"))
    url = context.get("canonical_url") or preview.get("canonical_url") or preview.get("source_url")
    if not url:
        match = _URL_RE.search(str(getattr(event, "text", "") or ""))
        url = match.group(0) if match else ""
    if url and not context.get("canonical_url"):
        context["canonical_url"] = canonicalize_public_url(url)
    source = getattr(event, "source", None)
    transport = getattr(source, "platform", "")
    return adapter_for_source(url, transport).normalize(event, context)


def registry_snapshot() -> dict[str, dict[str, Any]]:
    """Return a serializable registry for status/tests without executable hooks."""
    return {name: asdict(value) for name, value in PLATFORM_CAPABILITY_REGISTRY.items()}
