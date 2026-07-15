from __future__ import annotations

import json

import pytest

from gateway.config import Platform
from gateway.direct_calendar_delivery import (
    CalendarAdapterError,
    CalendarAdapterResult,
    CalendarAttendeeResult,
    DirectCalendarCoordinator,
    DirectCalendarStore,
    calendar_action_key,
    parse_direct_calendar_request,
)
from gateway.platforms.base import MessageEvent
from gateway.run import GatewayRunner
from gateway.session import SessionSource


COMMAND = (
    "Create a calendar event titled ‘National Night Out’ on Tuesday, August 4, 2026, "
    "from 5:00 PM to 7:00 PM at Town Plaza Park, Los Gatos, California. "
    "Invite guest@example.com. Do not research the Instagram post."
)


class FakeCalendarAdapter:
    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.create_calls = []
        self.reconcile_calls = []

    async def create_event(self, request, *, idempotency_key):
        self.create_calls.append((request, idempotency_key))
        if self.fail:
            raise CalendarAdapterError("fixture adapter unavailable")
        return CalendarAdapterResult(
            confirmed=True,
            event_id="event-fixture-1",
            title=request.title,
            event_link="https://calendar.example/events/event-fixture-1",
            attendees=(
                CalendarAttendeeResult(
                    email="guest@example.com",
                    rsvp_state="needsAction",
                ),
            ),
        )

    async def reconcile_event(self, request, *, idempotency_key):
        self.reconcile_calls.append((request, idempotency_key))
        return None


class RecordingDelivery:
    def __init__(self, *, fail_completion: bool = False):
        self.messages = []
        self.fail_completion = fail_completion

    async def __call__(self, text: str) -> bool:
        self.messages.append(text)
        if self.fail_completion and text.startswith("Calendar event created"):
            return False
        return True


def make_coordinator(tmp_path, adapter=None):
    adapter = adapter or FakeCalendarAdapter()
    return (
        DirectCalendarCoordinator(
            DirectCalendarStore(tmp_path / "calendar.sqlite3"),
            adapter,
            default_timezone="America/Los_Angeles",
        ),
        adapter,
    )


@pytest.mark.asyncio
async def test_complete_command_has_one_ack_one_mutation_one_invite_and_one_completion(
    tmp_path,
):
    coordinator, adapter = make_coordinator(tmp_path)
    delivery = RecordingDelivery()

    handled = await coordinator.handle(
        text=COMMAND,
        session_id="calendar-session",
        platform="whatsapp",
        source_event_id="source-event-1",
        dispatch_event_id="dispatch-event-1",
        deliver=delivery,
    )

    assert handled is True
    assert len(adapter.create_calls) == 1
    request, _ = adapter.create_calls[0]
    assert request.attendees == ("guest@example.com",)
    assert len(delivery.messages) == 2
    assert (
        delivery.messages[0]
        == "Creating the calendar event and sending the invitation now."
    )
    completion = delivery.messages[1]
    assert "National Night Out" in completion
    assert "Tuesday, August 4, 2026" in completion
    assert "5:00 PM–7:00 PM" in completion
    assert "America/Los_Angeles" in completion
    assert "Town Plaza Park, Los Gatos, California" in completion
    assert "guest@example.com" in completion
    assert "Awaiting response" in completion
    assert "https://calendar.example/events/event-fixture-1" in completion


@pytest.mark.asyncio
async def test_adapter_failure_sends_one_visible_failure_and_no_success(tmp_path):
    coordinator, adapter = make_coordinator(tmp_path, FakeCalendarAdapter(fail=True))
    delivery = RecordingDelivery()

    assert await coordinator.handle(
        text=COMMAND,
        session_id="calendar-session",
        platform="whatsapp",
        source_event_id="source-event-1",
        dispatch_event_id="dispatch-event-1",
        deliver=delivery,
    )

    assert len(adapter.create_calls) == 1
    assert len(delivery.messages) == 2
    assert delivery.messages[0].startswith("Creating the calendar event")
    assert delivery.messages[1].startswith("I couldn’t create the calendar event")
    assert not any(
        message.startswith("Calendar event created") for message in delivery.messages
    )


@pytest.mark.asyncio
async def test_duplicate_inbound_is_silent_and_does_not_recreate_or_reinvite(tmp_path):
    coordinator, adapter = make_coordinator(tmp_path)
    delivery = RecordingDelivery()
    kwargs = {
        "text": COMMAND,
        "session_id": "calendar-session",
        "platform": "whatsapp",
        "source_event_id": "source-event-1",
        "dispatch_event_id": "dispatch-event-1",
        "deliver": delivery,
    }

    assert await coordinator.handle(**kwargs)
    assert await coordinator.handle(**kwargs)

    assert len(adapter.create_calls) == 1
    assert len(delivery.messages) == 2


@pytest.mark.asyncio
async def test_gateway_restart_after_ack_executes_once_and_delivers_completion(
    tmp_path,
):
    store = DirectCalendarStore(tmp_path / "calendar.sqlite3")
    adapter = FakeCalendarAdapter()
    request = parse_direct_calendar_request(
        COMMAND, default_timezone="America/Los_Angeles"
    )
    assert request is not None
    key = calendar_action_key("calendar-session", request)
    store.begin(
        key=key,
        session_id="calendar-session",
        platform="whatsapp",
        source_event_id="source-event-1",
        dispatch_event_id="dispatch-event-1",
        request=request,
    )
    store.mark_acknowledgment_sent(key)

    restarted = DirectCalendarCoordinator(
        DirectCalendarStore(store.path),
        adapter,
        default_timezone="America/Los_Angeles",
    )
    delivered = []

    async def recovery_delivery(session_id, platform, text):
        delivered.append((session_id, platform, text))
        return True

    assert await restarted.recover(recovery_delivery) == 1
    assert len(adapter.create_calls) == 1
    assert adapter.create_calls[0][0].attendees == ("guest@example.com",)
    assert len(delivered) == 1
    assert delivered[0][2].startswith("Calendar event created")
    row = store.get(key)
    assert row["status"] == "succeeded"
    assert row["completion_sent"] == 1


@pytest.mark.asyncio
async def test_delayed_completion_survives_restart_without_second_mutation(tmp_path):
    coordinator, adapter = make_coordinator(tmp_path)
    first_delivery = RecordingDelivery(fail_completion=True)
    assert await coordinator.handle(
        text=COMMAND,
        session_id="calendar-session",
        platform="whatsapp",
        source_event_id="source-event-1",
        dispatch_event_id="dispatch-event-1",
        deliver=first_delivery,
    )
    assert len(adapter.create_calls) == 1

    restarted = DirectCalendarCoordinator(
        DirectCalendarStore(tmp_path / "calendar.sqlite3"),
        adapter,
        default_timezone="America/Los_Angeles",
    )
    delivered = []

    async def recovery_delivery(session_id, platform, text):
        delivered.append(text)
        return True

    assert await restarted.recover(recovery_delivery) == 1
    assert len(adapter.create_calls) == 1
    assert len(delivered) == 1
    assert delivered[0].startswith("Calendar event created")


@pytest.mark.asyncio
async def test_status_followup_reports_existing_result_without_mutation(tmp_path):
    coordinator, adapter = make_coordinator(tmp_path)
    delivery = RecordingDelivery()
    assert await coordinator.handle(
        text=COMMAND,
        session_id="calendar-session",
        platform="whatsapp",
        source_event_id="source-event-1",
        dispatch_event_id="dispatch-event-1",
        deliver=delivery,
    )

    assert await coordinator.handle(
        text="Was this created?",
        session_id="calendar-session",
        platform="whatsapp",
        source_event_id="source-event-2",
        dispatch_event_id="dispatch-event-2",
        deliver=delivery,
    )

    assert len(adapter.create_calls) == 1
    assert len(delivery.messages) == 3
    assert delivery.messages[-1].startswith("Yes—this calendar event is confirmed")


@pytest.mark.asyncio
async def test_incomplete_calendar_request_falls_through_without_side_effects(tmp_path):
    coordinator, adapter = make_coordinator(tmp_path)
    delivery = RecordingDelivery()

    handled = await coordinator.handle(
        text="Create a calendar event for next week.",
        session_id="calendar-session",
        platform="whatsapp",
        source_event_id="source-event-1",
        dispatch_event_id="dispatch-event-1",
        deliver=delivery,
    )

    assert handled is False
    assert adapter.create_calls == []
    assert delivery.messages == []


@pytest.mark.asyncio
async def test_gateway_direct_hook_uses_calendar_coordinator_not_agent_or_research(
    tmp_path,
):
    coordinator, adapter = make_coordinator(tmp_path)
    runner = object.__new__(GatewayRunner)
    runner._direct_calendar_coordinator = coordinator
    runner._read_user_config = lambda: {"timezone": "America/Los_Angeles"}
    runner.session_store = object()

    class AsyncStore:
        def __init__(self, store):
            self._store = store

        async def get_or_create_session(self, source):
            return type("Entry", (), {"session_id": "calendar-session"})()

    runner._async_session_store = AsyncStore(runner.session_store)
    delivered = []

    async def send_direct(source, text, *, reply_to_message_id=None):
        delivered.append(text)
        return True

    runner._send_direct_calendar_text = send_direct
    source = SessionSource(
        platform=Platform.WHATSAPP,
        chat_id="fixture-chat",
        user_id="fixture-user",
    )
    event = MessageEvent(
        text=COMMAND,
        source=source,
        message_id="fixture-message",
        metadata={
            "_social_work_context": {
                "source_event_id": "source-event-1",
                "dispatch_event_id": "dispatch-event-1",
            }
        },
    )

    assert await runner._maybe_handle_direct_calendar(event, source) is True
    assert len(adapter.create_calls) == 1
    assert len(delivered) == 2
    row = coordinator.store.latest_for_session("calendar-session")
    assert json.loads(row["request_json"])["title"] == "National Night Out"
