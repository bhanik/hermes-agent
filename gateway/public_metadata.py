"""Bounded public HTML metadata extraction for deterministic gateway requests.

This module is deliberately independent from optional web providers.  It makes
at most one anonymous request, pins DNS to a pre-validated public address, does
not follow redirects, and parses only bounded HTML/OpenGraph/JSON-LD evidence.
"""

from __future__ import annotations

import html as html_module
import ipaddress
import json
import re
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime
from html.parser import HTMLParser
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit, urlunsplit

from gateway.request_constraints import constraint_labels, parse_negative_constraints


MAX_HTML_BYTES = 512 * 1024
MAX_JSON_LD_CHARS = 256 * 1024
_URL_RE = re.compile(r"https?://[^\s)\]>\"']+", re.I)
_TRACKING_KEYS = re.compile(r"(?i)^(?:utm_.+|igshid|fbclid|gclid|mc_[ce]id)$")


@dataclass(frozen=True)
class EventFacts:
    title: str = ""
    date: str = ""
    time: str = ""
    location: str = ""

    def missing(self) -> tuple[str, ...]:
        return tuple(
            name
            for name in ("title", "date", "time", "location")
            if not getattr(self, name)
        )

    def merge_missing(self, other: "EventFacts") -> "EventFacts":
        return EventFacts(**{
            name: getattr(self, name) or getattr(other, name)
            for name in ("title", "date", "time", "location")
        })


@dataclass(frozen=True)
class PublicMetadata:
    canonical_url: str = ""
    title: str = ""
    description: str = ""
    site_name: str = ""
    event: EventFacts = field(default_factory=EventFacts)


@dataclass(frozen=True)
class PublicFetchResult:
    status: str
    metadata: PublicMetadata = field(default_factory=PublicMetadata)
    elapsed_ms: int = 0
    detail: str = ""


@dataclass(frozen=True)
class EventExtractionResult:
    handled: bool
    response: str = ""
    facts: EventFacts = field(default_factory=EventFacts)
    evidence_source: str = ""
    fetch_status: str = "not_attempted"
    external_requests: int = 0


def _bounded_text(value: Any, limit: int) -> str:
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or ""))
    return re.sub(r"\s+", " ", html_module.unescape(text)).strip()[:limit]


def canonical_public_url(value: Any) -> str:
    try:
        parsed = urlsplit(str(value or "").strip())
    except ValueError:
        return ""
    host = (parsed.hostname or "").rstrip(".").casefold()
    if (
        parsed.scheme not in {"http", "https"}
        or not host
        or parsed.username
        or parsed.password
    ):
        return ""
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return ""
    if parsed.port not in {None, 80, 443}:
        return ""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        return ""
    pairs = []
    if parsed.query:
        from urllib.parse import parse_qsl, urlencode

        pairs = [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not _TRACKING_KEYS.match(key)
        ]
        query = urlencode(pairs, doseq=True)
    else:
        query = ""
    netloc = host
    if parsed.port and parsed.port not in {80 if parsed.scheme == "http" else 443}:
        netloc = f"{host}:{parsed.port}"
    return urlunsplit((parsed.scheme, netloc, parsed.path or "/", query, ""))


class _MetadataParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.title_parts: list[str] = []
        self.json_ld_documents: list[str] = []
        self._json_ld_parts: list[str] = []
        self._in_title = False
        self._in_json_ld = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {str(key).casefold(): str(value or "") for key, value in attrs}
        lowered = tag.casefold()
        if lowered == "meta":
            key = (values.get("property") or values.get("name") or "").casefold()
            content = values.get("content") or ""
            if key and content and key not in self.meta:
                self.meta[key] = content[:4096]
        elif lowered == "link" and (values.get("rel") or "").casefold() == "canonical":
            self.meta.setdefault("canonical", (values.get("href") or "")[:4096])
        elif lowered == "title":
            self._in_title = True
        elif lowered == "script" and "ld+json" in (values.get("type") or "").casefold():
            self._in_json_ld = True
            self._json_ld_parts = []

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.casefold()
        if lowered == "title":
            self._in_title = False
        elif lowered == "script" and self._in_json_ld:
            document = "".join(self._json_ld_parts).strip()
            if document and sum(map(len, self.json_ld_documents)) < MAX_JSON_LD_CHARS:
                self.json_ld_documents.append(document)
            self._json_ld_parts = []
            self._in_json_ld = False

    def handle_data(self, data: str) -> None:
        if self._in_title and sum(map(len, self.title_parts)) < 2048:
            self.title_parts.append(data)
        if self._in_json_ld and (
            sum(map(len, self.json_ld_documents)) + sum(map(len, self._json_ld_parts))
            < MAX_JSON_LD_CHARS
        ):
            self._json_ld_parts.append(data)


def _iter_json_objects(value: Any):
    if isinstance(value, Mapping):
        yield value
        for nested in value.values():
            yield from _iter_json_objects(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from _iter_json_objects(nested)


def _is_event_object(value: Mapping[str, Any]) -> bool:
    raw = value.get("@type")
    types = raw if isinstance(raw, list) else [raw]
    return any(str(item or "").casefold() == "event" for item in types)


def _format_date_time(value: Any) -> tuple[str, str]:
    raw = str(value or "").strip()
    if not raw:
        return "", ""
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return "", ""
    date = f"{parsed.strftime('%B')} {parsed.day}, {parsed.year}"
    time_value = parsed.strftime("%I:%M %p").lstrip("0") if "T" in raw else ""
    return date, time_value


def _location_text(value: Any) -> str:
    if isinstance(value, str):
        return _bounded_text(value, 500)
    if not isinstance(value, Mapping):
        return ""
    address = value.get("address")
    if isinstance(address, Mapping):
        address_text = ", ".join(
            _bounded_text(address.get(key), 160)
            for key in (
                "streetAddress",
                "addressLocality",
                "addressRegion",
                "postalCode",
            )
            if _bounded_text(address.get(key), 160)
        )
    else:
        address_text = _bounded_text(address, 400)
    name = _bounded_text(value.get("name"), 200)
    if name and address_text and name.casefold() not in address_text.casefold():
        return f"{name}, {address_text}"[:500]
    return (name or address_text)[:500]


def _event_from_json_ld(documents: list[str]) -> EventFacts:
    candidates: list[Any] = []
    for document in documents[:32]:
        try:
            candidates.append(json.loads(document[:MAX_JSON_LD_CHARS]))
        except (json.JSONDecodeError, TypeError):
            continue
    for root in candidates:
        for value in _iter_json_objects(root):
            if not _is_event_object(value):
                continue
            date, start_time = _format_date_time(value.get("startDate"))
            _, end_time = _format_date_time(value.get("endDate"))
            time_text = (
                f"{start_time}–{end_time}"
                if start_time and end_time
                else start_time or end_time
            )
            return EventFacts(
                title=_bounded_text(value.get("name"), 300),
                date=date,
                time=time_text,
                location=_location_text(value.get("location")),
            )
    return EventFacts()


_DATE_RE = re.compile(
    r"(?i)\b((?:January|February|March|April|May|June|July|August|September|"
    r"October|November|December)\s+\d{1,2}(?:st|nd|rd|th)?(?:,\s*|\s+)\d{4})\b"
)
_TIME_RANGE_RE = re.compile(
    r"(?i)\b(\d{1,2}(?::\d{2})?\s*(?:AM|PM))\s*(?:[–—-]|to)\s*"
    r"(\d{1,2}(?::\d{2})?\s*(?:AM|PM))\b"
)
_LOCATION_RE = re.compile(r"(?i)\b(?:location|where|venue)\s*[:\-]\s*([^\n|;]{3,500})")


def _event_from_text(title: str, description: str) -> EventFacts:
    body = str(description or "")[:5000]
    date_match = _DATE_RE.search(body)
    time_match = _TIME_RANGE_RE.search(body)
    location_match = _LOCATION_RE.search(body)
    return EventFacts(
        title=_bounded_text(title, 300),
        date=_bounded_text(date_match.group(1), 80) if date_match else "",
        time=(
            f"{_bounded_text(time_match.group(1), 40)}–{_bounded_text(time_match.group(2), 40)}"
            if time_match
            else ""
        ),
        location=_bounded_text(location_match.group(1), 500) if location_match else "",
    )


def parse_public_metadata_html(
    raw_html: str | bytes, source_url: str
) -> PublicMetadata:
    raw = (
        raw_html[:MAX_HTML_BYTES]
        if isinstance(raw_html, bytes)
        else str(raw_html)[:MAX_HTML_BYTES]
    )
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    parser = _MetadataParser()
    parser.feed(text)
    title = _bounded_text(
        parser.meta.get("og:title")
        or parser.meta.get("twitter:title")
        or " ".join(parser.title_parts),
        300,
    )
    description = _bounded_text(
        parser.meta.get("og:description")
        or parser.meta.get("twitter:description")
        or parser.meta.get("description"),
        2000,
    )
    json_event = _event_from_json_ld(parser.json_ld_documents)
    text_event = _event_from_text(title, description)
    return PublicMetadata(
        canonical_url=canonical_public_url(parser.meta.get("canonical"))
        or canonical_public_url(source_url),
        title=title,
        description=description,
        site_name=_bounded_text(parser.meta.get("og:site_name"), 200),
        event=json_event.merge_missing(text_event),
    )


def _resolve_public_addresses(
    host: str,
    port: int,
    resolver: Callable[..., Any] = socket.getaddrinfo,
) -> list[str]:
    addresses: list[str] = []
    for item in resolver(host, port, type=socket.SOCK_STREAM):
        address = str(item[4][0])
        parsed = ipaddress.ip_address(address)
        if not parsed.is_global:
            return []
        if address not in addresses:
            addresses.append(address)
    return addresses


def fetch_public_metadata(
    url: str,
    *,
    timeout_seconds: float = 6.0,
    max_bytes: int = MAX_HTML_BYTES,
    resolver: Callable[..., Any] = socket.getaddrinfo,
    runner: Callable[..., Any] = subprocess.run,
    curl_path: str | None = None,
) -> PublicFetchResult:
    started = time.monotonic()
    canonical = canonical_public_url(url)
    if not canonical:
        return PublicFetchResult("blocked", elapsed_ms=0, detail="unsafe_url")
    parsed = urlsplit(canonical)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        addresses = _resolve_public_addresses(str(parsed.hostname), port, resolver)
    except (OSError, ValueError, socket.gaierror):
        addresses = []
    curl = curl_path or shutil.which("curl")
    if not addresses or not curl:
        return PublicFetchResult(
            "blocked",
            elapsed_ms=int((time.monotonic() - started) * 1000),
            detail="public_dns_or_transport_unavailable",
        )
    deadline = started + max(0.5, min(float(timeout_seconds), 10.0))
    remaining = max(0.2, deadline - time.monotonic())
    address = addresses[0]
    resolve_address = f"[{address}]" if ":" in address else address
    escaped = (
        canonical
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", "")
        .replace("\n", "")
    )
    marker = "__HERMES_PUBLIC_METADATA__"
    config = (
        "\n".join((
            "silent",
            "show-error",
            f'max-time = "{remaining:.3f}"',
            f'connect-timeout = "{min(2.0, remaining):.3f}"',
            f'max-filesize = "{max(1, min(int(max_bytes), MAX_HTML_BYTES))}"',
            f'proto = "={parsed.scheme}"',
            'user-agent = "Mozilla/5.0 HermesPublicMetadata/1.0"',
            'header = "Accept: text/html,application/xhtml+xml;q=0.9"',
            f'resolve = "{parsed.hostname}:{port}:{resolve_address}"',
            f'url = "{escaped}"',
            f'write-out = "\\n{marker}%{{http_code}}\\t%{{content_type}}\\t%{{redirect_url}}"',
        ))
        + "\n"
    )
    try:
        completed = runner(
            [curl, "--disable", "--config", "-"],
            input=config.encode("utf-8"),
            capture_output=True,
            timeout=remaining + 0.5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return PublicFetchResult(
            "timed_out",
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )
    body, separator, trailer = bytes(completed.stdout or b"").rpartition(
        ("\n" + marker).encode("ascii")
    )
    elapsed_ms = int((time.monotonic() - started) * 1000)
    if not separator:
        return PublicFetchResult(
            "unavailable", elapsed_ms=elapsed_ms, detail="missing_status"
        )
    status_raw, _, remainder = trailer.partition(b"\t")
    content_type_raw, _, redirect_raw = remainder.partition(b"\t")
    status = int(status_raw[:3]) if status_raw[:3].isdigit() else 0
    if 300 <= status < 400 or redirect_raw.strip():
        return PublicFetchResult("redirect_blocked", elapsed_ms=elapsed_ms)
    if status in {401, 403, 429}:
        return PublicFetchResult("blocked", elapsed_ms=elapsed_ms)
    if status < 200 or status >= 300 or int(getattr(completed, "returncode", 1)) != 0:
        detail = "response_too_large" if len(body) >= max_bytes else "http_unavailable"
        return PublicFetchResult("unavailable", elapsed_ms=elapsed_ms, detail=detail)
    content_type = content_type_raw.decode("utf-8", "replace").casefold()
    if content_type and not any(
        value in content_type for value in ("text/html", "application/xhtml+xml")
    ):
        return PublicFetchResult("unsupported_content_type", elapsed_ms=elapsed_ms)
    if len(body) > max_bytes:
        return PublicFetchResult(
            "unavailable", elapsed_ms=elapsed_ms, detail="response_too_large"
        )
    return PublicFetchResult(
        "accessible",
        metadata=parse_public_metadata_html(body, canonical),
        elapsed_ms=elapsed_ms,
    )


def is_explicit_event_fact_extraction(text: Any) -> bool:
    value = str(text or "")
    if len(_URL_RE.findall(value)) != 1:
        return False
    without_url = _URL_RE.sub(" ", value)
    return bool(
        re.search(r"(?i)\b(?:extract|identify|give|find|tell)\b", without_url)
        and all(
            re.search(rf"(?i)\b{field}\b", without_url)
            for field in ("title", "date", "time", "location")
        )
    )


def _metadata_from_preview(
    preview: Mapping[str, Any] | None, url: str
) -> PublicMetadata:
    value = preview if isinstance(preview, Mapping) else {}
    title = _bounded_text(
        value.get("title") or value.get("external_ad_reply_title"), 300
    )
    description = _bounded_text(
        value.get("description") or value.get("external_ad_reply_body"), 2000
    )
    return PublicMetadata(
        canonical_url=canonical_public_url(
            value.get("canonical_url") or value.get("matched_text") or url
        ),
        title=title,
        description=description,
        site_name=_bounded_text(value.get("site_name"), 200),
        event=_event_from_text(title, description),
    )


def _constraint_suffix(text: str) -> str:
    labels = constraint_labels(parse_negative_constraints(text))
    names = {
        "no_calendar": "calendar event",
        "no_reminder": "reminder",
        "no_background": "background task",
        "no_email": "email",
        "no_publication": "publication",
        "no_mutation": "mutation",
    }
    blocked = [names[label] for label in labels]
    if not blocked:
        return ""
    if len(blocked) == 1:
        joined = blocked[0]
    else:
        joined = ", ".join(blocked[:-1]) + f", or {blocked[-1]}"
    return f"\n\nNo {joined} was created or started."


def extract_public_event_request(
    text: str,
    preview: Mapping[str, Any] | None = None,
    *,
    fetcher: Callable[[str], PublicFetchResult] = fetch_public_metadata,
) -> EventExtractionResult:
    """Handle one explicitly bounded title/date/time/location extraction."""

    if not is_explicit_event_fact_extraction(text):
        return EventExtractionResult(False)
    url = canonical_public_url(_URL_RE.search(text).group(0))
    if not url:
        return EventExtractionResult(
            True,
            "I couldn’t safely use that URL, so I did not extract or create anything."
            + _constraint_suffix(text),
            fetch_status="blocked",
        )
    native = _metadata_from_preview(preview, url)
    facts = native.event
    if not facts.missing():
        return EventExtractionResult(
            True,
            _format_event_response(facts) + _constraint_suffix(text),
            facts=facts,
            evidence_source="native_preview",
        )
    fetched = fetcher(url)
    if fetched.status == "accessible":
        facts = facts.merge_missing(fetched.metadata.event)
    if facts.missing():
        missing = ", ".join(facts.missing())
        response = (
            "I couldn’t reliably extract all four event fields from the native "
            f"preview and one bounded public metadata request. Missing: {missing}. "
            "Please send the caption or a screenshot with those details."
        )
    else:
        response = _format_event_response(facts)
    return EventExtractionResult(
        True,
        response + _constraint_suffix(text),
        facts=facts,
        evidence_source="public_metadata"
        if not facts.missing()
        else "partial_bounded_evidence",
        fetch_status=fetched.status,
        external_requests=1,
    )


def _format_event_response(facts: EventFacts) -> str:
    return (
        f"Title: {facts.title}\n"
        f"Date: {facts.date}\n"
        f"Time: {facts.time}\n"
        f"Location: {facts.location}"
    )
