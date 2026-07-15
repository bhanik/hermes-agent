import pytest
from unittest.mock import AsyncMock

from gateway.config import Platform
from gateway.platforms.base import MessageEvent
from gateway.request_constraints import (
    constraint_labels,
    filter_requested_actions,
    merge_negative_constraints,
    parse_negative_constraints,
)
from gateway.run import GatewayRunner
from gateway.session import SessionSource


def test_event_extraction_prohibitions_are_structured_and_monotonic():
    constraints = parse_negative_constraints(
        "Extract the title, date, time and location. Do not create a calendar "
        "event, reminder or background research task."
    )

    assert constraints == {
        "no_calendar": True,
        "no_reminder": True,
        "no_background": True,
        "no_email": False,
        "no_publication": False,
        "no_mutation": False,
    }
    assert constraint_labels(constraints) == [
        "no_calendar",
        "no_reminder",
        "no_background",
    ]
    assert filter_requested_actions(
        ["extract", "research", "calendar_create", "create_reminder"],
        constraints,
    ) == ["extract"]
    assert (
        merge_negative_constraints(
            constraints, {"no_email": True, "no_background": False}
        )["no_background"]
        is True
    )


def test_positive_actions_are_not_negated_by_unrelated_prose():
    constraints = parse_negative_constraints(
        "Research the post, create a calendar event, and email me the result."
    )

    assert not any(constraints.values())


def test_explicit_read_only_or_no_mutation_is_preserved():
    assert parse_negative_constraints("Read-only: summarize this page.")["no_mutation"]
    assert parse_negative_constraints("Do not modify anything.")["no_mutation"]


def test_publication_and_email_prohibitions_are_scoped():
    constraints = parse_negative_constraints(
        "Do not email, forward, or publish this result. Summarize it here."
    )

    assert constraints["no_email"]
    assert constraints["no_publication"]
    assert filter_requested_actions(
        ["email", "forward", "publish", "summarize"], constraints
    ) == ["summarize"]


def test_no_background_disables_watchdog_handoff():
    assert not GatewayRunner._social_watchdog_may_handoff({
        "typed_actions": ["research"],
        "negative_constraints": {"no_background": True},
    })


@pytest.mark.asyncio
async def test_router_handoff_cannot_reintroduce_negated_actions():
    runner = object.__new__(GatewayRunner)
    runner._autonomous_route_locks = {}
    route = {
        "enabled": True,
        "ownership_contract_version": 1,
        "response_owner": "research_action_agent",
        "response_owner_claims": ["research_action_agent"],
        "meaningful_social_evidence": True,
        "continue_to_agent": True,
        "dispatch_event_id": "dispatch-fixture-1",
        "decision": {
            "routing_classification": "url_plus_actionable_instruction",
            "source_event_id": "source-fixture-1",
            "intent": "extract",
        },
        "safe_social_context": {
            "canonical_url": "https://www.instagram.com/p/disposable-fixture/",
            "source_type": "instagram_post",
            "requested_actions": [
                "extract",
                "research",
                "calendar_create",
                "create_reminder",
            ],
            "typed_actions": ["research", "calendar_create"],
            "evidence_signals": ["url"],
        },
    }

    async def run_router(*_args, **_kwargs):
        return route

    runner._run_autonomous_intake = run_router
    event = MessageEvent(
        text=(
            "https://www.instagram.com/p/disposable-fixture/ Extract the title, "
            "date, time and location. Do not create a calendar event, reminder "
            "or background research task."
        ),
        source=SessionSource(
            platform=Platform.WHATSAPP,
            chat_id="redacted-test-chat",
            chat_type="dm",
            user_id="redacted-test-user",
        ),
        message_id="fixture-message-constraints",
    )

    routed, response, handled = await runner._orchestrate_autonomous_route(event)

    assert response is None and not handled
    social = routed.metadata["_social_work_context"]
    assert social["requested_actions"] == ["extract"]
    assert social["typed_actions"] == []
    assert social["negative_constraints"]["no_calendar"]
    assert social["negative_constraints"]["no_reminder"]
    assert social["negative_constraints"]["no_background"]
    assert set(social["prior_task_constraints"]) >= {
        "no_calendar",
        "no_reminder",
        "no_background",
    }


@pytest.mark.asyncio
async def test_direct_calendar_seam_honors_structured_mutation_prohibition():
    runner = object.__new__(GatewayRunner)
    runner._read_user_config = lambda: {"timezone": "America/Los_Angeles"}
    runner._reply_anchor_for_event = lambda _event: "fixture-message-calendar"
    runner._send_direct_calendar_text = AsyncMock(return_value=True)
    event = MessageEvent(
        text=(
            "Create a calendar event titled ‘National Night Out’ on Tuesday, "
            "August 4, 2026, from 5:00 PM to 7:00 PM at Town Plaza Park. "
            "Do not create or modify anything."
        ),
        source=SessionSource(
            platform=Platform.WHATSAPP,
            chat_id="redacted-test-chat",
            chat_type="dm",
            user_id="redacted-test-user",
        ),
        message_id="fixture-message-calendar",
        metadata={
            "_social_work_context": {
                "negative_constraints": {"no_calendar": True, "no_mutation": True}
            }
        },
    )

    handled = await runner._maybe_handle_direct_calendar(event, event.source)

    assert handled
    runner._send_direct_calendar_text.assert_awaited_once()
    assert (
        "did not create or modify"
        in runner._send_direct_calendar_text.await_args.args[1]
    )
    assert not hasattr(runner, "async_session_store")
