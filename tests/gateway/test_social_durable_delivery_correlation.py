"""Real-schema regression coverage for durable social delivery correlation."""

from __future__ import annotations

import asyncio
import json
import inspect
from concurrent.futures import ThreadPoolExecutor

import pytest

from gateway.config import Platform
from gateway.platforms.base import MessageEvent
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from gateway.social_work_orchestrator import (
    SOCIAL_CORRELATION_SCHEMA_VERSION,
    SocialResearchTaskStore,
    durable_chat_key,
)
from hermes_state import AsyncSessionDB, SessionDB


class _TransientSessionStore:
    def __init__(self, store, session_id: str) -> None:
        self._store = store
        self.session_id = session_id

    async def get_or_create_session(self, source):
        return type("Entry", (), {"session_id": self.session_id})()

    async def load_transcript(self, session_id):
        return []


@pytest.mark.asyncio
async def test_split_session_race_requires_canonical_durable_identity(tmp_path):
    """The transient request session is never accepted as durable identity."""
    task_store = SocialResearchTaskStore(tmp_path / "social.sqlite3")
    session_db = SessionDB(tmp_path / "state.db")
    source = SessionSource(
        platform=Platform.WHATSAPP,
        chat_id="15551234567@s.whatsapp.net",
        user_id="15551234567@s.whatsapp.net",
    )
    canonical_session_id = "canonical-persisted-session"
    session_db.create_session(canonical_session_id, "whatsapp")
    session_db.record_gateway_session_peer(
        canonical_session_id,
        source="whatsapp",
        user_id=source.user_id,
        session_key="whatsapp:durable-fixture",
        chat_id=source.chat_id,
        chat_type="dm",
        origin_json=json.dumps(source.to_dict()),
    )

    runner = object.__new__(GatewayRunner)
    runner.session_store = object()
    runner._social_research_task_store = task_store
    runner._session_db = AsyncSessionDB(session_db)
    runner._async_session_store = _TransientSessionStore(
        runner.session_store, "transient-request-session"
    )
    runner._finalize_autonomous_pending = _noop_finalize
    delivered = []

    class _Adapter:
        name = "whatsapp"

        async def send(self, chat_id, content, metadata=None):
            delivered.append((chat_id, content, metadata))
            return type("SendResult", (), {"success": True})()

    runner.adapters = {Platform.WHATSAPP: _Adapter()}
    research_calls = []

    async def _research(*args, **kwargs):
        research_calls.append((args, kwargs))
        return {"completed": True, "final_response": "one consolidated result"}

    runner._run_background_task = _research
    runner._complete_durable_social_pending = _always_reconciled
    event = MessageEvent(
        text="Read all posts in this Reddit thread and save one consolidated note.",
        source=source,
        metadata={
            "_social_work_context": {
                "routing_classification": "url_plus_actionable_instruction",
                "response_owner": "research_action_agent",
                "source_event_id": "cf2cd01595d942c2200c",
                "dispatch_event_id": "dispatch-split-session-fixture",
                "source_type": "reddit",
                "canonical_source_id": "url:a9f0cf8d351e3384",
                "canonical_url": "https://reddit.com/r/hermesagent/s/o5UdzpA8PR",
                "capture_status": "created",
                "requested_actions": ["extract", "save_notes"],
                "prior_task_constraints": ["complete_thread"],
            }
        },
    )

    acknowledgement = await asyncio.wait_for(
        runner._maybe_pre_dispatch_social_work(event, source), timeout=10.0
    )
    assert "queued" in acknowledgement.lower()
    matches = task_store.recent_for_identity(
        source_fingerprint="url:a9f0cf8d351e3384"
    )
    assert len(matches) == 1
    task = matches[0]
    assert task["session_id"] == canonical_session_id
    assert task["canonical_persisted_session_id"] == canonical_session_id
    assert "transient-request-session" not in json.dumps(task)
    persisted = task_store.path.read_bytes()
    assert b"@s.whatsapp.net" not in persisted
    assert b"15551234567" not in persisted

    claimed = task_store.claim_next("worker-fixed")
    assert claimed is not None
    await asyncio.wait_for(
        runner._process_durable_social_task(claimed, "worker-fixed"), timeout=10.0
    )
    completed = task_store.get(task["task_id"])
    assert completed["research_state"] == "succeeded"
    assert completed["delivery_phase"] == "delivered"
    assert len(research_calls) == 1
    assert len(delivered) == 1

    runner._async_session_store = _TransientSessionStore(
        runner.session_store, "reset-request-session"
    )
    status_event = MessageEvent(text="Is the report ready?", source=source)
    handled, status = await runner._handle_durable_social_control(status_event, source)
    assert handled is True
    assert task["task_id"] in status
    assert "complete" in status.lower()


async def _noop_finalize(*args, **kwargs):
    return None


async def _always_reconciled(*args, **kwargs):
    return True


def _identity(*, session_id="canonical-session", chat_id="fixture-chat", event_id="event-1"):
    chat_key = durable_chat_key(platform="whatsapp", chat_id=chat_id)
    return {
        "correlation_schema_version": SOCIAL_CORRELATION_SCHEMA_VERSION,
        "platform": "whatsapp",
        "adapter_name": "whatsapp",
        "canonical_persisted_session_id": session_id,
        "delivery_chat_key": chat_key,
        "source_event_id": event_id,
        "source_fingerprint": "url:a9f0cf8d351e3384",
        "canonical_source_id": "url:a9f0cf8d351e3384",
        "delivery_route": "whatsapp:" + chat_key,
        "delivery_channel": "whatsapp",
        "reply_metadata": {},
        "created_at": 100.0,
        "validated_at": 100.0,
    }


def _enqueue(store, *, identity=None, session_id="canonical-session", event_id="event-1", now=100.0):
    identity = identity or _identity(session_id=session_id, event_id=event_id)
    return store.enqueue(
        session_id=session_id,
        delivery_identity=identity,
        instruction="Read the entire Reddit thread and save one consolidated note.",
        source_event_id=event_id,
        dispatch_event_id="dispatch-" + event_id,
        canonical_source_id="url:a9f0cf8d351e3384",
        source_type="reddit",
        canonical_url="https://reddit.com/r/hermesagent/s/o5UdzpA8PR",
        capture_status="created",
        requested_actions=["extract", "save_notes"],
        now=now,
    )


def test_store_rejects_transient_session_and_requires_versioned_identity(tmp_path):
    store = SocialResearchTaskStore(tmp_path / "social.sqlite3")
    with pytest.raises(ValueError, match="transient session"):
        _enqueue(
            store,
            session_id="transient-session",
            identity=_identity(session_id="canonical-session"),
        )
    assert store.counts() == {}


@pytest.mark.asyncio
async def test_reverse_lookup_failure_emits_no_false_queued_ack(tmp_path):
    store = SocialResearchTaskStore(tmp_path / "social.sqlite3")
    runner = object.__new__(GatewayRunner)
    runner.session_store = object()
    runner._async_session_store = _TransientSessionStore(
        runner.session_store, "transient-session"
    )
    runner._social_research_task_store = store
    runner._session_db = AsyncSessionDB(SessionDB(tmp_path / "state.db"))
    runner._finalize_autonomous_pending = _noop_finalize
    source = SessionSource(
        platform=Platform.WHATSAPP, chat_id="fixture-chat", user_id="fixture-user"
    )
    event = MessageEvent(
        text="Read all posts in this Reddit thread and save notes.",
        source=source,
        metadata={
            "_social_work_context": {
                "routing_classification": "url_plus_actionable_instruction",
                "response_owner": "research_action_agent",
                "source_event_id": "event-1",
                "dispatch_event_id": "dispatch-1",
                "source_type": "reddit",
                "canonical_source_id": "url:a9f0cf8d351e3384",
                "canonical_url": "https://reddit.com/r/hermesagent/s/o5UdzpA8PR",
                "capture_status": "created",
                "requested_actions": ["extract", "save_notes"],
            }
        },
    )
    response = await runner._maybe_pre_dispatch_social_work(event, source)
    assert "couldn’t safely queue" in response
    assert "No background job was created" in response
    assert "queued" not in response.casefold()
    assert store.counts() == {}


def test_delivery_blocked_preserves_success_and_never_reruns_research(tmp_path):
    store = SocialResearchTaskStore(tmp_path / "social.sqlite3")
    row, _ = _enqueue(store)
    claim = store.claim_next("worker", now=101.0)
    assert store.finish(row["task_id"], "worker", "persisted result", now=102.0) == "completed"
    for attempt in range(4):
        assert store.claim_delivery(row["task_id"], now=200.0 + attempt * 100)
        state = store.release_failed_delivery(
            row["task_id"], now=200.0 + attempt * 100, retry_delay=1.0
        )
    blocked = store.get(row["task_id"])
    assert claim["research_attempt_count"] == 1
    assert blocked["research_attempt_count"] == 1
    assert blocked["research_state"] == "succeeded"
    assert blocked["delivery_phase"] == "blocked"
    assert blocked["delivery_state"] == "pending"
    assert state == "blocked"
    assert store.claim_next("worker-2", now=1000.0) is None
    assert blocked["result_text"] == "persisted result"


def test_failure_notification_claim_is_singular_bounded_and_visible(tmp_path):
    store = SocialResearchTaskStore(tmp_path / "social.sqlite3")
    row, _ = _enqueue(store)
    for attempt in range(3):
        claim = store.claim_next(f"worker-{attempt}", now=101.0 + attempt * 100)
        state = store.retry_or_fail(
            row["task_id"], f"worker-{attempt}", "research unavailable",
            now=102.0 + attempt * 100,
        )
    assert state == "failed"
    failed = store.get(row["task_id"])
    assert failed["research_state"] == "failed"
    assert failed["notification_state"] == "pending"
    for attempt in range(4):
        now = 500.0 + attempt * 100
        assert store.claim_failure_notification(row["task_id"], now=now)
        assert store.claim_failure_notification(row["task_id"], now=now) is None
        state = store.release_failed_delivery(
            row["task_id"], now=now, retry_delay=1.0,
            error="destination unavailable",
        )
    blocked = store.get(row["task_id"])
    assert state == "blocked"
    assert blocked["notification_state"] == "blocked"
    assert blocked["delivery_phase"] == "blocked"
    assert blocked["delivery_state"] != "suppressed"
    assert store.next_pending_notification(now=10_000.0) is None


def test_resume_reuses_same_task_source_and_preserves_failure_audit(tmp_path):
    store = SocialResearchTaskStore(tmp_path / "social.sqlite3")
    row, _ = _enqueue(store)
    claim = store.claim_next("worker", now=101.0)
    store.retry_or_fail(
        row["task_id"], "worker", "fatal", max_retries=0, now=102.0
    )
    resumed = store.resume_task(row["task_id"], now=200.0)
    assert resumed["task_id"] == row["task_id"]
    assert resumed["source_event_id"] == row["source_event_id"]
    assert resumed["canonical_source_id"] == row["canonical_source_id"]
    assert resumed["status"] == "queued"
    assert resumed["recovery_count"] == 1
    history = json.loads(resumed["recovery_history_json"])
    assert history[0]["prior_status"] == "failed"
    assert history[0]["prior_retry_count"] == 1
    assert sum(store.counts().values()) == 1


def test_stale_ambiguous_delivery_claim_becomes_blocked_not_retried(tmp_path):
    store = SocialResearchTaskStore(tmp_path / "social.sqlite3")
    row, _ = _enqueue(store)
    store.claim_next("worker", now=101.0)
    store.finish(row["task_id"], "worker", "persisted", now=102.0)
    assert store.claim_delivery(row["task_id"], now=103.0)
    assert store.recover_stale_delivery_claims(now=800.0, older_than=600.0) == 1
    blocked = store.get(row["task_id"])
    assert blocked["delivery_phase"] == "blocked"
    assert blocked["delivery_state"] == "pending"
    assert store.next_pending_delivery(now=900.0) is None


def test_legacy_repair_requires_one_unique_persisted_destination(tmp_path):
    session_db = SessionDB(tmp_path / "state.db")
    source = SessionSource(
        platform=Platform.WHATSAPP, chat_id="fixture-chat", user_id="fixture-user"
    )
    session_db.create_session("canonical-near", "whatsapp")
    session_db.record_gateway_session_peer(
        "canonical-near",
        source="whatsapp",
        user_id="fixture-user",
        session_key="whatsapp:near",
        chat_id="fixture-chat",
        chat_type="dm",
        origin_json=json.dumps(source.to_dict()),
    )
    now = session_db.get_session("canonical-near")["started_at"]
    unique = session_db.find_unique_gateway_session_near(
        platform="whatsapp", timestamp=now, window_seconds=60
    )
    assert unique["id"] == "canonical-near"

    store = SocialResearchTaskStore(tmp_path / "social.sqlite3")
    row, _ = _enqueue(store, now=now)
    with store._connection() as conn:
        conn.execute(
            """
            UPDATE social_research_tasks
            SET session_id='transient-legacy', canonical_persisted_session_id='',
                correlation_schema_version='', delivery_chat_key='',
                delivery_route='', delivery_channel='', correlation_validated_at=NULL,
                status='failed', research_state='queued', delivery_state='suppressed',
                result_text='Research worker failed: delivery session unavailable',
                retry_count=3, delivery_retry_count=4
            WHERE task_id=?
            """,
            (row["task_id"],),
        )
    repaired = store.repair_correlation(
        row["task_id"],
        _identity(session_id="canonical-near"),
        evidence="unique source fingerprint, receipt window, platform and persisted route",
        now=now + 1,
    )
    assert repaired["session_id"] == "canonical-near"
    assert repaired["source_event_id"] == row["source_event_id"]
    assert repaired["retry_count"] == 3
    assert repaired["delivery_retry_count"] == 4
    assert repaired["result_text"].endswith("delivery session unavailable")
    assert repaired["correlation_repaired_at"] == now + 1

    other = SessionSource(
        platform=Platform.WHATSAPP, chat_id="other-chat", user_id="other-user"
    )
    session_db.create_session("ambiguous-near", "whatsapp")
    session_db.record_gateway_session_peer(
        "ambiguous-near",
        source="whatsapp",
        user_id="other-user",
        session_key="whatsapp:ambiguous",
        chat_id="other-chat",
        chat_type="dm",
        origin_json=json.dumps(other.to_dict()),
    )
    assert session_db.find_unique_gateway_session_near(
        platform="whatsapp", timestamp=now, window_seconds=60
    ) is None


def test_replay_and_sqlite_contention_create_one_task(tmp_path):
    path = tmp_path / "social.sqlite3"
    store = SocialResearchTaskStore(path)

    def enqueue_once():
        local = SocialResearchTaskStore(path)
        return _enqueue(local)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: enqueue_once(), range(2)))
    task_ids = {row["task_id"] for row, _ in results}
    assert len(task_ids) == 1
    assert sum(bool(created) for _, created in results) == 1
    assert sum(store.counts().values()) == 1


@pytest.mark.asyncio
async def test_gateway_restart_and_unrelated_cron_traffic_preserve_mapping(tmp_path):
    task_path = tmp_path / "social.sqlite3"
    session_path = tmp_path / "state.db"
    source = SessionSource(
        platform=Platform.WHATSAPP, chat_id="fixture-chat", user_id="fixture-user"
    )
    session_db = SessionDB(session_path)
    session_db.create_session("canonical-session", "whatsapp")
    session_db.record_gateway_session_peer(
        "canonical-session",
        source="whatsapp",
        user_id="fixture-user",
        session_key="whatsapp:fixture-chat",
        chat_id="fixture-chat",
        chat_type="dm",
        origin_json=json.dumps(source.to_dict()),
    )
    store = SocialResearchTaskStore(task_path)
    original, _ = _enqueue(store)

    cron_identity = _identity(
        session_id="cron-session", chat_id="cron-scope", event_id="cron-event"
    )
    cron_identity.update(
        platform="local",
        adapter_name="local",
        delivery_route="local:" + cron_identity["delivery_chat_key"],
        delivery_channel="local",
    )
    _enqueue(
        store,
        identity=cron_identity,
        session_id="cron-session",
        event_id="cron-event",
        now=200.0,
    )
    before = store.get(original["task_id"])
    session_db.close()

    restarted_store = SocialResearchTaskStore(task_path)
    restarted_runner = object.__new__(GatewayRunner)
    restarted_runner._session_db = AsyncSessionDB(SessionDB(session_path))
    resolved = await restarted_runner._source_for_durable_social_task(
        restarted_store.get(original["task_id"])
    )
    after = restarted_store.get(original["task_id"])

    assert resolved is not None and resolved.chat_id == source.chat_id
    assert after["delivery_chat_key"] == before["delivery_chat_key"]
    assert after["canonical_persisted_session_id"] == "canonical-session"
    assert after["revision"] == before["revision"]
    assert after["updated_at"] == before["updated_at"]


@pytest.mark.asyncio
async def test_durable_status_cancel_and_resume_ignore_current_session(tmp_path):
    store = SocialResearchTaskStore(tmp_path / "social.sqlite3")
    source = SessionSource(
        platform=Platform.WHATSAPP, chat_id="fixture-chat", user_id="fixture-user"
    )
    runner = object.__new__(GatewayRunner)
    runner._social_research_task_store = store
    runner._session_db = None

    queued, _ = _enqueue(store, event_id="queued-event")
    status_event = MessageEvent(
        text=f"What is the status of {queued['task_id']}?", source=source
    )
    handled, response = await runner._handle_durable_social_control(status_event, source)
    assert handled and queued["task_id"] in response and "queued" in response

    # An unrelated chat/task cannot replace this task's durable ownership.
    other_identity = _identity(chat_id="other-chat", event_id="other-event")
    other, _ = _enqueue(
        store,
        identity=other_identity,
        session_id="canonical-session",
        event_id="other-event",
    )
    store.cancel_task(other["task_id"], now=150.0)
    cancel_event = MessageEvent(text="Cancel it.", source=source)
    handled, response = await runner._handle_durable_social_control(cancel_event, source)
    assert handled and response.startswith("I cancelled the queued research task")
    assert store.get(queued["task_id"])["status"] == "cancelled"

    failed, _ = _enqueue(store, event_id="failed-event", now=300.0)
    store.claim_next("failed-worker", now=301.0)
    store.retry_or_fail(
        failed["task_id"], "failed-worker", "failed", max_retries=0, now=302.0
    )
    failed_status = MessageEvent(
        text=f"What is the status of {failed['task_id']}?", source=source
    )
    handled, response = await runner._handle_durable_social_control(failed_status, source)
    assert handled and "Research failed" in response
    resume = MessageEvent(
        text=f"Resume the Reddit task {failed['task_id']}", source=source
    )
    handled, response = await runner._handle_durable_social_control(resume, source)
    assert handled and "resumed the existing task" in response
    resumed = store.get(failed["task_id"])
    assert resumed["status"] == "queued" and resumed["recovery_count"] == 1
    store.cancel_task(failed["task_id"], now=400.0)

    pending, _ = _enqueue(store, event_id="pending-event", now=500.0)
    store.claim_next("pending-worker", now=501.0)
    store.finish(pending["task_id"], "pending-worker", "saved result", now=502.0)
    pending_status = MessageEvent(
        text=f"Show partial results for {pending['task_id']}", source=source
    )
    handled, response = await runner._handle_durable_social_control(
        pending_status, source
    )
    assert handled and "final delivery is pending" in response
    assert "saved result" in response


def test_candidate_contains_no_vector_rebuild_self_improvement_or_skill_write_surface():
    runtime = (
        inspect.getsource(GatewayRunner._process_durable_social_task)
        + inspect.getsource(GatewayRunner._deliver_durable_social_result)
    ).casefold()
    prompt = GatewayRunner._durable_social_worker_prompt({})
    assert "never rebuild vectors" in prompt.casefold()
    assert "do not invoke self-improvement" in prompt.casefold()
    assert "do not edit skills" in prompt.casefold()
    assert "rebuild_vector" not in runtime
    assert "self_improve(" not in runtime
    assert "skill.md" not in runtime
