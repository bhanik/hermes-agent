"""Durable acknowledgement and completion delivery for direct Calendar writes.

This module deliberately owns only complete, explicit event-creation requests.
It does not inspect social sources, classify research work, or alter the normal
agent Calendar path for incomplete/ambiguous requests.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
import sys
import time
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import date, datetime, time as clock_time, timedelta
from pathlib import Path
from typing import Awaitable, Callable, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


_MONTHS = (
    "January|February|March|April|May|June|July|August|September|October|"
    "November|December"
)
_EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)
_STATUS_RE = re.compile(
    r"\b(?:was|is|did|has)\b.{0,45}\b(?:created|create|scheduled|invitation sent|invite sent)\b|"
    r"\b(?:was this|is this)\s+(?:created|scheduled)\b",
    re.I,
)


class CalendarAdapterError(RuntimeError):
    """The Calendar adapter definitively rejected or failed the request."""


class CalendarAdapterUncertain(CalendarAdapterError):
    """The adapter may have accepted the request but did not confirm it."""


@dataclass(frozen=True)
class DirectCalendarRequest:
    title: str
    event_date: str
    start_time: str
    end_time: str
    timezone: str
    location: str
    attendees: tuple[str, ...] = ()

    def _datetime(self, value: str) -> datetime:
        parsed_date = date.fromisoformat(self.event_date)
        parsed_time = clock_time.fromisoformat(value)
        return datetime.combine(parsed_date, parsed_time, ZoneInfo(self.timezone))

    @property
    def start_datetime(self) -> datetime:
        return self._datetime(self.start_time)

    @property
    def end_datetime(self) -> datetime:
        return self._datetime(self.end_time)

    def canonical_json(self) -> str:
        payload = asdict(self)
        payload["attendees"] = list(self.attendees)
        return json.dumps(payload, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str) -> "DirectCalendarRequest":
        payload = json.loads(raw)
        payload["attendees"] = tuple(payload.get("attendees") or ())
        return cls(**payload)


@dataclass(frozen=True)
class CalendarAttendeeResult:
    email: str
    rsvp_state: str | None = None


@dataclass(frozen=True)
class CalendarAdapterResult:
    confirmed: bool
    event_id: str
    title: str
    event_link: str | None = None
    attendees: tuple[CalendarAttendeeResult, ...] = ()

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str) -> "CalendarAdapterResult":
        payload = json.loads(raw)
        payload["attendees"] = tuple(
            CalendarAttendeeResult(**item) for item in payload.get("attendees") or ()
        )
        return cls(**payload)


class CalendarAdapter(Protocol):
    async def create_event(
        self,
        request: DirectCalendarRequest,
        *,
        idempotency_key: str,
    ) -> CalendarAdapterResult: ...

    async def reconcile_event(
        self,
        request: DirectCalendarRequest,
        *,
        idempotency_key: str,
    ) -> CalendarAdapterResult | None: ...


Delivery = Callable[[str], Awaitable[bool]]
RecoveryDelivery = Callable[[str, str, str], Awaitable[bool]]


def _parse_clock(value: str, meridiem: str) -> clock_time:
    raw = value.strip()
    fmt = "%I:%M %p" if ":" in raw else "%I %p"
    return datetime.strptime(f"{raw} {meridiem.upper()}", fmt).time()


def parse_direct_calendar_request(
    text: str,
    *,
    default_timezone: str,
) -> DirectCalendarRequest | None:
    """Parse the narrow, complete direct-create grammar; ambiguity falls through."""
    normalized = (
        (text or "")
        .replace("“", '"')
        .replace("”", '"')
        .replace("‘", "'")
        .replace("’", "'")
        .strip()
    )
    if not re.search(
        r"\b(?:create|add|schedule)\b.{0,35}\bcalendar\s+event\b", normalized, re.I
    ):
        return None

    title_match = re.search(
        r"\b(?:titled|called|named)\s+([\"'])(?P<title>.+?)\1",
        normalized,
        re.I,
    )
    date_match = re.search(
        rf"\b(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)?\s*,?\s*"
        rf"(?P<date>(?:{_MONTHS})\s+\d{{1,2}},\s+\d{{4}})\b",
        normalized,
        re.I,
    )
    time_match = re.search(
        r"\bfrom\s+(?P<start>\d{1,2}(?::\d{2})?)\s*(?P<start_ampm>a\.?m\.?|p\.?m\.?)"
        r"\s+(?:to|until|-)\s+(?P<end>\d{1,2}(?::\d{2})?)\s*"
        r"(?P<end_ampm>a\.?m\.?|p\.?m\.?)\b",
        normalized,
        re.I,
    )
    if not (title_match and date_match and time_match):
        return None

    location_match = re.search(
        r"\s+at\s+(?P<location>.+?)(?=(?:\.\s*|\s+)(?:invite|do not|don't)\b|$)",
        normalized[time_match.end() :],
        re.I,
    )
    if not location_match:
        return None

    try:
        event_date = datetime.strptime(date_match.group("date"), "%B %d, %Y").date()
        start = _parse_clock(
            time_match.group("start"), time_match.group("start_ampm").replace(".", "")
        )
        end = _parse_clock(
            time_match.group("end"), time_match.group("end_ampm").replace(".", "")
        )
        ZoneInfo(default_timezone)
    except (ValueError, ZoneInfoNotFoundError):
        return None
    if end <= start:
        return None

    title = re.sub(r"\s+", " ", title_match.group("title")).strip()
    location = re.sub(r"\s+", " ", location_match.group("location")).strip(" .")
    if not title or not location or len(title) > 300 or len(location) > 500:
        return None

    invite_tail = normalized[time_match.end() + location_match.end() :]
    attendees = tuple(
        dict.fromkeys(email.casefold() for email in _EMAIL_RE.findall(invite_tail))
    )
    if re.search(r"\binvite\b", invite_tail, re.I) and not attendees:
        return None
    if len(attendees) > 50:
        return None
    return DirectCalendarRequest(
        title=title,
        event_date=event_date.isoformat(),
        start_time=start.isoformat(timespec="minutes"),
        end_time=end.isoformat(timespec="minutes"),
        timezone=default_timezone,
        location=location,
        attendees=attendees,
    )


def is_calendar_status_query(text: str) -> bool:
    return bool(_STATUS_RE.search((text or "").strip()))


def calendar_action_key(session_id: str, request: DirectCalendarRequest) -> str:
    material = f"{session_id}\n{request.canonical_json()}".encode("utf-8", "replace")
    return "calendar:" + hashlib.sha256(material).hexdigest()


class DirectCalendarStore:
    """Small durable ledger/outbox for direct Calendar delivery only."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _initialize(self) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS direct_calendar_actions (
                    idempotency_key TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    source_event_id TEXT NOT NULL DEFAULT '',
                    dispatch_event_id TEXT NOT NULL DEFAULT '',
                    request_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result_json TEXT,
                    error TEXT,
                    acknowledgment_sent INTEGER NOT NULL DEFAULT 0,
                    completion_sent INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_direct_calendar_recovery "
                "ON direct_calendar_actions(completion_sent, status, updated_at)"
            )

    @staticmethod
    def _row(row: sqlite3.Row | None) -> dict | None:
        return dict(row) if row is not None else None

    def begin(
        self,
        *,
        key: str,
        session_id: str,
        platform: str,
        source_event_id: str,
        dispatch_event_id: str,
        request: DirectCalendarRequest,
    ) -> tuple[dict, bool]:
        now = time.time()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO direct_calendar_actions(
                    idempotency_key, session_id, platform, source_event_id,
                    dispatch_event_id, request_json, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    key,
                    session_id,
                    platform,
                    source_event_id,
                    dispatch_event_id,
                    request.canonical_json(),
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM direct_calendar_actions WHERE idempotency_key=?", (key,)
            ).fetchone()
            conn.commit()
        assert row is not None
        return dict(row), bool(cur.rowcount)

    def get(self, key: str) -> dict | None:
        with closing(self._connect()) as conn:
            return self._row(
                conn.execute(
                    "SELECT * FROM direct_calendar_actions WHERE idempotency_key=?",
                    (key,),
                ).fetchone()
            )

    def latest_for_session(self, session_id: str) -> dict | None:
        with closing(self._connect()) as conn:
            return self._row(
                conn.execute(
                    "SELECT * FROM direct_calendar_actions WHERE session_id=? "
                    "ORDER BY created_at DESC LIMIT 1",
                    (session_id,),
                ).fetchone()
            )

    def recoverable(self) -> list[dict]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM direct_calendar_actions WHERE completion_sent=0 "
                "ORDER BY created_at"
            ).fetchall()
        return [dict(row) for row in rows]

    def mark_acknowledgment_sent(self, key: str) -> None:
        self._update(
            key,
            "acknowledgment_sent=1, status=CASE WHEN status='pending' THEN 'acknowledged' ELSE status END",
        )

    def claim_execution(self, key: str) -> bool:
        now = time.time()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "UPDATE direct_calendar_actions SET status='executing', updated_at=? "
                "WHERE idempotency_key=? AND status='acknowledged' AND acknowledgment_sent=1",
                (now, key),
            )
            conn.commit()
        return bool(cur.rowcount)

    def mark_succeeded(self, key: str, result: CalendarAdapterResult) -> None:
        self._update(
            key, "status='succeeded', result_json=?, error=NULL", result.to_json()
        )

    def mark_failed(self, key: str, error: str) -> None:
        self._update(key, "status='failed', error=?, result_json=NULL", error[:500])

    def mark_completion_sent(self, key: str) -> None:
        self._update(key, "completion_sent=1")

    def _update(self, key: str, setters: str, *values: object) -> None:
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                f"UPDATE direct_calendar_actions SET {setters}, updated_at=? "
                "WHERE idempotency_key=?",
                (*values, time.time(), key),
            )
            conn.commit()


class GoogleWorkspaceCalendarAdapter:
    """Adapter over the already-installed Google Workspace Calendar script."""

    def __init__(self, script_path: Path, *, python_executable: str | None = None):
        self.script_path = Path(script_path)
        self.python_executable = python_executable or sys.executable

    async def _run(self, *args: str, timeout: float = 120.0) -> object:
        if not self.script_path.is_file():
            raise CalendarAdapterError(
                "Google Workspace Calendar adapter is unavailable"
            )
        proc = await asyncio.create_subprocess_exec(
            self.python_executable,
            str(self.script_path),
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise CalendarAdapterUncertain("Calendar adapter timed out") from exc
        if proc.returncode != 0:
            detail = stderr.decode("utf-8", "replace").strip().splitlines()
            raise CalendarAdapterError(
                detail[-1][:300] if detail else "Calendar adapter failed"
            )
        try:
            return json.loads(stdout.decode("utf-8", "replace"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CalendarAdapterError(
                "Calendar adapter returned unreadable confirmation"
            ) from exc

    async def create_event(
        self,
        request: DirectCalendarRequest,
        *,
        idempotency_key: str,
    ) -> CalendarAdapterResult:
        args = [
            "calendar",
            "create",
            "--summary",
            request.title,
            "--start",
            request.start_datetime.isoformat(),
            "--end",
            request.end_datetime.isoformat(),
            "--location",
            request.location,
        ]
        if request.attendees:
            args.extend(["--attendees", ",".join(request.attendees)])
        payload = await self._run(*args)
        if (
            not isinstance(payload, dict)
            or payload.get("status") != "created"
            or not payload.get("id")
        ):
            raise CalendarAdapterError("Calendar adapter did not confirm creation")
        return CalendarAdapterResult(
            confirmed=True,
            event_id=str(payload["id"]),
            title=str(payload.get("summary") or request.title),
            event_link=str(payload.get("htmlLink") or "") or None,
            attendees=tuple(
                CalendarAttendeeResult(email) for email in request.attendees
            ),
        )

    async def reconcile_event(
        self,
        request: DirectCalendarRequest,
        *,
        idempotency_key: str,
    ) -> CalendarAdapterResult | None:
        payload = await self._run(
            "calendar",
            "list",
            "--start",
            (request.start_datetime - timedelta(minutes=5)).isoformat(),
            "--end",
            (request.end_datetime + timedelta(minutes=5)).isoformat(),
            "--max",
            "50",
            timeout=60.0,
        )
        if not isinstance(payload, list):
            raise CalendarAdapterError(
                "Calendar reconciliation returned unreadable data"
            )
        expected_start = request.start_datetime.isoformat()
        expected_end = request.end_datetime.isoformat()
        matches = [
            item
            for item in payload
            if isinstance(item, dict)
            and str(item.get("summary") or "") == request.title
            and str(item.get("start") or "") == expected_start
            and str(item.get("end") or "") == expected_end
            and str(item.get("location") or "") == request.location
            and str(item.get("status") or "") == "confirmed"
        ]
        if len(matches) != 1:
            return None
        item = matches[0]
        return CalendarAdapterResult(
            confirmed=True,
            event_id=str(item.get("id") or ""),
            title=request.title,
            event_link=str(item.get("htmlLink") or "") or None,
            attendees=tuple(
                CalendarAttendeeResult(email) for email in request.attendees
            ),
        )


def _display_date(request: DirectCalendarRequest) -> str:
    parsed = date.fromisoformat(request.event_date)
    return f"{parsed.strftime('%A, %B')} {parsed.day}, {parsed.year}"


def _display_time(value: str) -> str:
    parsed = clock_time.fromisoformat(value)
    rendered = datetime.combine(date.today(), parsed).strftime("%I:%M %p")
    return rendered.lstrip("0")


def _rsvp_label(value: str | None) -> str:
    labels = {
        "needsAction": "Awaiting response",
        "accepted": "Accepted",
        "declined": "Declined",
        "tentative": "Tentative",
    }
    return labels.get(value or "", value or "")


def format_completion(
    request: DirectCalendarRequest,
    result: CalendarAdapterResult,
    *,
    status_reply: bool = False,
) -> str:
    prefix = (
        "Yes—this calendar event is confirmed."
        if status_reply
        else "Calendar event created and invitation delivery requested."
    )
    lines = [
        prefix,
        f"Title: {result.title or request.title}",
        f"Date: {_display_date(request)}",
        f"Time: {_display_time(request.start_time)}–{_display_time(request.end_time)}",
        f"Timezone: {request.timezone}",
        f"Location: {request.location}",
    ]
    attendee_results = result.attendees or tuple(
        CalendarAttendeeResult(email) for email in request.attendees
    )
    lines.append(
        "Invited attendees: "
        + (
            ", ".join(item.email for item in attendee_results)
            if attendee_results
            else "None"
        )
    )
    states = [
        f"{item.email}: {_rsvp_label(item.rsvp_state)}"
        for item in attendee_results
        if item.rsvp_state
    ]
    if states:
        lines.append("RSVP: " + "; ".join(states))
    if result.event_link:
        lines.append(f"Event link: {result.event_link}")
    return "\n".join(lines)


def format_failure(
    request: DirectCalendarRequest, error: str, *, status_reply: bool = False
) -> str:
    prefix = (
        "This event was not confirmed as created."
        if status_reply
        else "I couldn’t create the calendar event."
    )
    return f"{prefix}\nTitle: {request.title}\nCalendar adapter failure: {error[:300]}"


class DirectCalendarCoordinator:
    """Execute one direct event write and durably deliver its two messages."""

    def __init__(
        self,
        store: DirectCalendarStore,
        adapter: CalendarAdapter,
        *,
        default_timezone: str,
    ):
        ZoneInfo(default_timezone)
        self.store = store
        self.adapter = adapter
        self.default_timezone = default_timezone
        self._locks: dict[str, asyncio.Lock] = {}

    def parse(self, text: str) -> DirectCalendarRequest | None:
        return parse_direct_calendar_request(
            text, default_timezone=self.default_timezone
        )

    async def handle(
        self,
        *,
        text: str,
        session_id: str,
        platform: str,
        source_event_id: str,
        dispatch_event_id: str,
        deliver: Delivery,
    ) -> bool:
        request = self.parse(text)
        if request is None:
            if not is_calendar_status_query(text):
                return False
            action = await asyncio.to_thread(self.store.latest_for_session, session_id)
            if action is None:
                return False
            await self._deliver_status(action, deliver)
            return True

        key = calendar_action_key(session_id, request)
        action, created = await asyncio.to_thread(
            self.store.begin,
            key=key,
            session_id=session_id,
            platform=platform,
            source_event_id=source_event_id,
            dispatch_event_id=dispatch_event_id,
            request=request,
        )
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            action = await asyncio.to_thread(self.store.get, key) or action
            await self._drive(action, deliver, recovering=False, duplicate=not created)
        return True

    async def recover(self, deliver: RecoveryDelivery) -> int:
        recovered = 0
        actions = await asyncio.to_thread(self.store.recoverable)
        for action in actions:

            async def action_delivery(text: str, row: dict = action) -> bool:
                return await deliver(str(row["session_id"]), str(row["platform"]), text)

            key = str(action["idempotency_key"])
            lock = self._locks.setdefault(key, asyncio.Lock())
            async with lock:
                current = await asyncio.to_thread(self.store.get, key)
                if current is None:
                    continue
                await self._drive(
                    current, action_delivery, recovering=True, duplicate=False
                )
                recovered += 1
        return recovered

    async def _drive(
        self,
        action: dict,
        deliver: Delivery,
        *,
        recovering: bool,
        duplicate: bool,
    ) -> None:
        key = str(action["idempotency_key"])
        request = DirectCalendarRequest.from_json(str(action["request_json"]))
        status = str(action["status"])

        if not int(action["acknowledgment_sent"]):
            ack = (
                "Creating the calendar event and sending the invitation now."
                if request.attendees
                else "Creating the calendar event now."
            )
            if not await deliver(ack):
                return
            await asyncio.to_thread(self.store.mark_acknowledgment_sent, key)
            action = await asyncio.to_thread(self.store.get, key) or action
            status = str(action["status"])

        if status == "acknowledged":
            claimed = await asyncio.to_thread(self.store.claim_execution, key)
            if claimed:
                try:
                    result = await self.adapter.create_event(
                        request, idempotency_key=key
                    )
                    if not result.confirmed or not result.event_id:
                        raise CalendarAdapterError(
                            "Calendar adapter did not confirm creation"
                        )
                    await asyncio.to_thread(self.store.mark_succeeded, key, result)
                except CalendarAdapterUncertain:
                    await self._reconcile_or_fail(key, request)
                except Exception as exc:
                    await asyncio.to_thread(self.store.mark_failed, key, str(exc))
            action = await asyncio.to_thread(self.store.get, key) or action
            status = str(action["status"])

        if status == "executing" and recovering:
            await self._reconcile_or_fail(key, request)
            action = await asyncio.to_thread(self.store.get, key) or action
            status = str(action["status"])

        if int(action["completion_sent"]):
            return
        if duplicate and status in {"succeeded", "failed"}:
            # Exact inbound replay is silent after its original completion.
            return
        if status == "succeeded" and action.get("result_json"):
            result = CalendarAdapterResult.from_json(str(action["result_json"]))
            if await deliver(format_completion(request, result)):
                await asyncio.to_thread(self.store.mark_completion_sent, key)
        elif status == "failed":
            if await deliver(
                format_failure(request, str(action.get("error") or "unknown failure"))
            ):
                await asyncio.to_thread(self.store.mark_completion_sent, key)

    async def _reconcile_or_fail(
        self, key: str, request: DirectCalendarRequest
    ) -> None:
        try:
            result = await self.adapter.reconcile_event(request, idempotency_key=key)
        except Exception as exc:
            await asyncio.to_thread(
                self.store.mark_failed,
                key,
                f"creation outcome could not be reconciled: {exc}",
            )
            return
        if result is not None and result.confirmed and result.event_id:
            await asyncio.to_thread(self.store.mark_succeeded, key, result)
        else:
            await asyncio.to_thread(
                self.store.mark_failed,
                key,
                "creation outcome could not be confirmed after restart or timeout",
            )

    async def _deliver_status(self, action: dict, deliver: Delivery) -> None:
        request = DirectCalendarRequest.from_json(str(action["request_json"]))
        status = str(action["status"])
        if status == "succeeded" and action.get("result_json"):
            await deliver(
                format_completion(
                    request,
                    CalendarAdapterResult.from_json(str(action["result_json"])),
                    status_reply=True,
                )
            )
        elif status == "failed":
            await deliver(
                format_failure(
                    request,
                    str(action.get("error") or "unknown failure"),
                    status_reply=True,
                )
            )
        else:
            await deliver(
                f"The Calendar request for {request.title} is still in progress. "
                "I will send its completion automatically."
            )
