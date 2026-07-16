import asyncio
from types import SimpleNamespace

import pytest

from gateway.config import Platform, PlatformConfig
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
    fetch_public_metadata,
    is_explicit_event_fact_extraction,
    parse_public_metadata_html,
)
from gateway.run import GatewayRunner
from gateway.session import SessionSource, build_session_key


REQUEST = (
    "https://www.instagram.com/p/disposable-fixture/ Extract the title, date, "
    "time and location from this post. Do not create a calendar event, reminder "
    "or background research task."
)


@pytest.fixture(autouse=True)
def _keep_isolated_fakes_synchronous(monkeypatch):
    async def inline_to_thread(function, /, *args, **kwargs):
        return function(*args, **kwargs)

    # These boundary tests deliberately use synchronous fake fetch/capture
    # adapters. Run their off-loop callbacks inline so the tests exercise the
    # contract without relying on executor lifecycle timing.
    monkeypatch.setattr(asyncio, "to_thread", inline_to_thread)


class FastPathBoundaryAdapter(BasePlatformAdapter):
    def __init__(self):
        super().__init__(
            PlatformConfig(enabled=True, token="fixture-token"),
            Platform.WHATSAPP,
        )
        self.delivery_ledger = []
        self.processing = []

    async def connect(self):
        return True

    async def disconnect(self):
        return None

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        result = SendResult(success=True, message_id="fixture-outbound-1")
        self.delivery_ledger.append({
            "chat_id": chat_id,
            "content": content,
            "reply_to": reply_to,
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


def test_json_ld_event_fast_path_returns_all_facts_without_model_or_tool():
    document = """
    <html><head>
      <meta property="og:title" content="Bay Area International Kite Festival 2026">
      <script type="application/ld+json">
      {"@context":"https://schema.org","@type":"Event",
       "name":"Bay Area International Kite Festival 2026",
       "startDate":"2026-07-18T11:00:00-07:00",
       "endDate":"2026-07-18T20:00:00-07:00",
       "location":{"@type":"Place","name":"Dolly Park",
         "address":{"streetAddress":"6201 Lafayette Ave","addressLocality":"Newark","addressRegion":"CA"}}}
      </script>
    </head></html>
    """
    metadata = parse_public_metadata_html(document, "https://example.org/event")

    assert metadata.event == EventFacts(
        title="Bay Area International Kite Festival 2026",
        date="July 18, 2026",
        time="11:00 AM–8:00 PM",
        location="Dolly Park, 6201 Lafayette Ave, Newark, CA",
    )
    result = extract_public_event_request(
        REQUEST,
        {"canonical_url": "https://www.instagram.com/p/disposable-fixture/"},
        fetcher=lambda _url: PublicFetchResult("accessible", metadata),
    )
    assert result.handled
    assert result.external_requests == 1
    assert "Title: Bay Area International Kite Festival 2026" in result.response
    assert "No calendar event, reminder, or background task" in result.response


def test_multiple_json_ld_scripts_keep_event_document_boundaries():
    document = """
    <script type="application/ld+json">{"@type":"WebSite","name":"Example"}</script>
    <script type="application/ld+json">
      {"@type":"Event","name":"Bounded Event",
       "startDate":"2026-08-01T09:00:00-07:00",
       "endDate":"2026-08-01T10:30:00-07:00",
       "location":{"name":"Public Hall"}}
    </script>
    """
    metadata = parse_public_metadata_html(document, "https://example.org/event")

    assert metadata.event.title == "Bounded Event"
    assert metadata.event.date == "August 1, 2026"
    assert metadata.event.time == "9:00 AM–10:30 AM"
    assert metadata.event.location == "Public Hall"


def test_native_preview_first_uses_zero_public_requests():
    calls = []
    result = extract_public_event_request(
        REQUEST,
        {
            "title": "Community Festival",
            "description": (
                "July 18, 2026 | 11:00 AM–8:00 PM | "
                "Location: Dolly Park, 6201 Lafayette Ave, Newark, CA"
            ),
        },
        fetcher=lambda url: calls.append(url),
    )

    assert result.handled
    assert result.external_requests == 0
    assert calls == []


@pytest.mark.asyncio
async def test_gateway_fast_path_returns_before_router_or_agent_construction():
    runner = object.__new__(GatewayRunner)
    calls = []
    runner._adapter_for_source = lambda _source: None
    runner._public_metadata_fetcher = lambda url: (
        calls.append(url)
        or PublicFetchResult(
            "accessible",
            PublicMetadata(
                event=EventFacts(
                    title="Bounded Event",
                    date="August 1, 2026",
                    time="9:00 AM–10:30 AM",
                    location="Public Hall",
                )
            ),
        )
    )
    event = MessageEvent(
        text=REQUEST,
        source=SessionSource(
            platform=Platform.WHATSAPP,
            chat_id="redacted-test-chat",
            chat_type="dm",
            user_id="redacted-test-user",
        ),
        message_id="fixture-message-1",
        metadata={
            "link_preview": {
                "canonical_url": "https://www.instagram.com/p/disposable-fixture/"
            }
        },
    )

    response = await runner._maybe_handle_deterministic_public_event_extraction(event)

    assert response and "Title: Bounded Event" in response
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_gateway_fast_path_dependency_exception_is_visible_and_non_mutating():
    runner = object.__new__(GatewayRunner)
    runner._adapter_for_source = lambda _source: None
    runner._public_metadata_fetcher = lambda _url: (_ for _ in ()).throw(
        RuntimeError("optional dependency unavailable")
    )
    event = MessageEvent(
        text=REQUEST,
        source=SessionSource(
            platform=Platform.WHATSAPP,
            chat_id="redacted-test-chat",
            chat_type="dm",
            user_id="redacted-test-user",
        ),
        message_id="fixture-message-2",
    )

    response = await runner._maybe_handle_deterministic_public_event_extraction(event)

    assert response
    assert "did not create or queue anything" in response


@pytest.mark.asyncio
async def test_link_capture_is_registered_after_delivery_and_not_run_inline():
    class CallbackAdapter:
        def __init__(self):
            self.callback = None
            self._active_sessions = {}

        def register_post_delivery_callback(self, session_key, callback, **_kwargs):
            assert session_key == "fixture-session-key"
            self.callback = callback

    adapter = CallbackAdapter()
    runner = object.__new__(GatewayRunner)
    capture_calls = []
    runner._adapter_for_source = lambda _source: adapter
    runner._session_key_for_source = lambda _source: "fixture-session-key"
    runner._capture_public_metadata_source = lambda url, title: (
        capture_calls.append((url, title)) or True
    )
    runner._public_metadata_fetcher = lambda _url: PublicFetchResult(
        "accessible",
        PublicMetadata(
            event=EventFacts(
                title="Bounded Event",
                date="August 1, 2026",
                time="9:00 AM–10:30 AM",
                location="Public Hall",
            )
        ),
    )
    event = MessageEvent(
        text=REQUEST,
        source=SessionSource(
            platform=Platform.WHATSAPP,
            chat_id="redacted-test-chat",
            chat_type="dm",
            user_id="redacted-test-user",
        ),
        message_id="fixture-message-capture",
    )

    response = await runner._maybe_handle_deterministic_public_event_extraction(event)

    assert response and "Title: Bounded Event" in response
    assert capture_calls == []
    assert adapter.callback is not None
    await adapter.callback()
    assert capture_calls == [
        ("https://www.instagram.com/p/disposable-fixture/", "Bounded Event")
    ]


@pytest.mark.asyncio
async def test_fast_path_reaches_outbound_adapter_and_delivery_ledger_once():
    adapter = FastPathBoundaryAdapter()
    runner = object.__new__(GatewayRunner)
    capture_calls = []
    runner._adapter_for_source = lambda _source: adapter
    runner._session_key_for_source = build_session_key
    runner._capture_public_metadata_source = lambda url, title: (
        capture_calls.append((url, title)) or True
    )
    runner._public_metadata_fetcher = lambda _url: PublicFetchResult(
        "accessible",
        PublicMetadata(
            event=EventFacts(
                title="Boundary Event",
                date="August 1, 2026",
                time="9:00 AM–10:30 AM",
                location="Public Hall",
            )
        ),
    )
    event = MessageEvent(
        text=REQUEST,
        source=SessionSource(
            platform=Platform.WHATSAPP,
            chat_id="redacted-test-chat",
            chat_type="dm",
            user_id="redacted-test-user",
        ),
        message_id="fixture-message-boundary",
    )
    adapter.set_message_handler(
        runner._maybe_handle_deterministic_public_event_extraction
    )

    await adapter._process_message_background(event, build_session_key(event.source))

    assert len(adapter.delivery_ledger) == 1
    assert adapter.delivery_ledger[0]["success"] is True
    assert "Title: Boundary Event" in adapter.delivery_ledger[0]["content"]
    assert capture_calls == [
        ("https://www.instagram.com/p/disposable-fixture/", "Boundary Event")
    ]
    assert adapter.processing == [
        ("start", "fixture-message-boundary"),
        ("complete", "fixture-message-boundary", ProcessingOutcome.SUCCESS),
    ]


def test_dependency_unavailable_is_a_visible_bounded_failure():
    result = extract_public_event_request(
        REQUEST,
        {},
        fetcher=lambda _url: PublicFetchResult("blocked"),
    )

    assert result.handled
    assert result.response
    assert "Missing:" in result.response
    assert result.external_requests == 1


def test_non_matching_request_does_not_enter_fast_path():
    assert not is_explicit_event_fact_extraction(
        "https://example.com Tell me whether this looks interesting."
    )


def test_ssrf_and_nonstandard_ports_are_rejected_before_transport():
    calls = []
    for url in (
        "http://127.0.0.1/private",
        "http://169.254.169.254/latest/meta-data",
        "https://example.com:8443/private",
    ):
        result = fetch_public_metadata(
            url,
            resolver=lambda *_args, **_kwargs: [],
            runner=lambda *_args, **_kwargs: calls.append(True),
            curl_path="/usr/bin/curl",
        )
        assert result.status == "blocked"
    assert calls == []


def test_dns_private_answer_is_rejected_before_transport():
    result = fetch_public_metadata(
        "https://example.com/event",
        resolver=lambda *_args, **_kwargs: [(2, 1, 6, "", ("10.0.0.5", 443))],
        runner=lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError()),
        curl_path="/usr/bin/curl",
    )
    assert result.status == "blocked"


def test_redirect_is_not_followed_and_is_reported():
    def runner(*_args, **_kwargs):
        return SimpleNamespace(
            stdout=(
                b"\n__HERMES_PUBLIC_METADATA__302\ttext/html\thttp://127.0.0.1/private"
            ),
            returncode=0,
        )

    result = fetch_public_metadata(
        "https://example.com/event",
        resolver=lambda *_args, **_kwargs: [(2, 1, 6, "", ("93.184.216.34", 443))],
        runner=runner,
        curl_path="/usr/bin/curl",
    )
    assert result.status == "redirect_blocked"


def test_oversized_or_non_html_response_is_rejected():
    def too_large(*_args, **_kwargs):
        return SimpleNamespace(
            stdout=(b"x" * 64) + b"\n__HERMES_PUBLIC_METADATA__200\ttext/html\t",
            returncode=63,
        )

    oversized = fetch_public_metadata(
        "https://example.com/event",
        max_bytes=64,
        resolver=lambda *_args, **_kwargs: [(2, 1, 6, "", ("93.184.216.34", 443))],
        runner=too_large,
        curl_path="/usr/bin/curl",
    )
    assert oversized.status == "unavailable"

    def json_response(*_args, **_kwargs):
        return SimpleNamespace(
            stdout=b"{}\n__HERMES_PUBLIC_METADATA__200\tapplication/json\t",
            returncode=0,
        )

    unsupported = fetch_public_metadata(
        "https://example.com/event",
        resolver=lambda *_args, **_kwargs: [(2, 1, 6, "", ("93.184.216.34", 443))],
        runner=json_response,
        curl_path="/usr/bin/curl",
    )
    assert unsupported.status == "unsupported_content_type"
