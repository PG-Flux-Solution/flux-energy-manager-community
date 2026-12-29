"""Isolated, fail-closed approval state machine. It never invokes a service."""
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from hashlib import sha256
from hmac import compare_digest
import re
from secrets import token_urlsafe
from threading import Lock
from typing import Protocol
from uuid import UUID

from .approval_journal import DispatchJournal, JournalError, dispatch_receipt


class State(StrEnum):
    RECOMMENDED = "recommended"
    OPEN = "approval_open"
    CHECKING = "checking"
    DISPATCH_STARTED = "dispatch_started"
    CONFIRMED = "confirmed"
    DECLINED = "declined"
    EXPIRED = "expired"
    REPLACED = "replaced"
    BLOCKED = "blocked"
    UNCLEAR = "unclear"
    SIMULATED = "simulated"


class ControlMode(StrEnum):
    READ_ONLY = "read_only"
    EXPLICIT = "explicit"


class Action(StrEnum):
    SWITCH_ON = "switch_on"


class ApprovalError(Exception):
    """A fixed diagnostic reason without request data."""


def _utc(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("aware_timestamp_required")
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class Target:
    physical_id: str
    meter_id: str
    entity_id: str

    def __post_init__(self):
        if not self.physical_id or not self.meter_id or not re.fullmatch(r"switch\.[a-z0-9_]+", self.entity_id):
            raise ValueError("invalid_target")


@dataclass(frozen=True)
class UserBinding:
    user_id: str
    session_id: str = field(repr=False)

    def __post_init__(self):
        if not self.user_id or not self.session_id:
            raise ValueError("missing_user_binding")


@dataclass(frozen=True)
class StartWindow:
    opens_at: datetime
    closes_at: datetime

    def __post_init__(self):
        object.__setattr__(self, "opens_at", _utc(self.opens_at))
        object.__setattr__(self, "closes_at", _utc(self.closes_at))
        if self.opens_at >= self.closes_at:
            raise ValueError("invalid_start_window")


@dataclass(frozen=True)
class FeedbackRequirement:
    entity_id: str
    expected_state: str
    timeout: timedelta

    def __post_init__(self):
        if (
            not re.fullmatch(r"(binary_sensor|sensor)\.[a-z0-9_]+", self.entity_id)
            or self.expected_state != "on"
            or not timedelta(0) < self.timeout <= timedelta(minutes=5)
        ):
            raise ValueError("invalid_feedback_requirement")


@dataclass(frozen=True)
class Recommendation:
    id: UUID
    entry_id: str
    profile_id: str
    target: Target
    action: Action
    authorized_user_id: str
    profile_revision: str
    capability_revision: str
    plan_fingerprint: str
    window: StartWindow
    expires_at: datetime
    feedback: FeedbackRequirement
    control_mode: ControlMode = ControlMode.READ_ONLY

    def __post_init__(self):
        object.__setattr__(self, "expires_at", _utc(self.expires_at))
        if (
            not isinstance(self.id, UUID) or not isinstance(self.action, Action)
            or not isinstance(self.control_mode, ControlMode)
            or not all((self.entry_id, self.profile_id, self.authorized_user_id,
                        self.profile_revision, self.capability_revision, self.plan_fingerprint))
            or (self.control_mode != ControlMode.READ_ONLY and self.expires_at <= self.window.opens_at)
        ):
            raise ValueError("invalid_recommendation")


@dataclass(frozen=True)
class Feedback:
    entity_id: str
    state: str
    observed_at: datetime

    def __post_init__(self):
        object.__setattr__(self, "observed_at", _utc(self.observed_at))


@dataclass(frozen=True)
class DispatchPermit:
    """One returned permit after durable recording. This is not an executor."""
    recommendation: Recommendation
    started_at: datetime


class Reservations(Protocol):
    """Acquire the physical target and shared meter together, or acquire neither."""
    def acquire(self, operation_id: UUID, target: Target) -> bool: ...
    def release(self, operation_id: UUID) -> None: ...


@dataclass(frozen=True)
class _Grant:
    digest: bytes = field(repr=False)
    binding: UserBinding
    simulation: bool


@dataclass(frozen=True)
class _Record:
    recommendation: Recommendation
    state: State = State.RECOMMENDED
    grant: _Grant | None = field(default=None, repr=False)
    started_at: datetime | None = None
    authorization_expires_at: datetime | None = None


_PENDING = {State.RECOMMENDED, State.OPEN, State.CHECKING}


class ApprovalMachine:
    def __init__(self, journal: DispatchJournal, reservations: Reservations, clock, *,
                 token_lifetime=timedelta(seconds=60)):
        if not timedelta(0) < token_lifetime <= timedelta(minutes=2):
            raise ValueError("invalid_token_lifetime")
        self._journal = journal
        self._reservations = reservations
        self._clock = clock
        self._lifetime = token_lifetime
        self._records = {}
        self._lock = Lock()
        self._closed = False
        self._clock_failed = False
        self._last_time = _utc(clock())
        self.recovered_unclear = journal.recover(self._last_time)

    def _now(self):
        now = _utc(self._clock())
        self._clock_failed |= now < self._last_time
        if self._clock_failed:
            raise ApprovalError("clock_rollback")
        self._last_time = now
        return now

    def _transition(self, record, state, **updates):
        self._records[record.recommendation.id] = replace(record, state=state, grant=None, **updates)

    def _require(self, operation_id, *states):
        record = self._records.get(operation_id)
        if self._closed or record is None or record.state not in states:
            raise ApprovalError("invalid_transition")
        return record

    @staticmethod
    def _deadline(record):
        item = record.recommendation
        return min(item.expires_at, item.window.closes_at,
                   record.authorization_expires_at or item.expires_at)

    def _pending(self, operation_id, now, *states):
        record = self._require(operation_id, *states)
        if now >= self._deadline(record):
            self._transition(record, State.EXPIRED)
            raise ApprovalError("expired")
        return record

    def recommend(self, item):
        with self._lock:
            if self._closed or item.id in self._records:
                raise ApprovalError("invalid_transition")
            if self._now() >= min(item.expires_at, item.window.closes_at):
                raise ApprovalError("expired")
            self._records[item.id] = _Record(item)

    def state(self, operation_id):
        with self._lock:
            record = self._records.get(operation_id)
            return record.state if record else None

    def open(self, operation_id, binding):
        return self._open(operation_id, binding, simulation=False)

    def open_simulation(self, operation_id, binding):
        return self._open(operation_id, binding, simulation=True)

    def _open(self, operation_id, binding, *, simulation):
        with self._lock:
            now = self._now()
            record = self._pending(operation_id, now, State.RECOMMENDED)
            item = record.recommendation
            if binding.user_id != item.authorized_user_id or (
                not simulation and item.control_mode != ControlMode.EXPLICIT
            ):
                raise ApprovalError("not_authorized")
            token = token_urlsafe(32)
            deadline = min(self._deadline(record), now + self._lifetime)
            grant = _Grant(sha256(token.encode("ascii")).digest(), binding, simulation)
            self._records[operation_id] = replace(
                record, state=State.OPEN, grant=grant, authorization_expires_at=deadline,
            )
            return token

    def _authenticate(self, operation_id, binding, token, now, *, simulation=False):
        record = self._pending(operation_id, now, State.OPEN)
        if (
            simulation != record.grant.simulation or binding != record.grant.binding or not isinstance(token, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
            or not compare_digest(record.grant.digest, sha256(token.encode("ascii")).digest())
        ):
            raise ApprovalError("invalid_approval")
        return record

    def finish_simulation(self, operation_id, binding, token, *, accepted):
        """Consume the grant without entering the dispatch-capable states."""
        with self._lock:
            now = self._now()
            record = self._authenticate(operation_id, binding, token, now, simulation=True)
            if accepted and now < record.recommendation.window.opens_at:
                raise ApprovalError("outside_start_window")
            self._transition(record, State.SIMULATED if accepted else State.DECLINED)

    def confirm(self, operation_id, binding, token):
        with self._lock:
            now = self._now()
            record = self._authenticate(operation_id, binding, token, now)
            if now < record.recommendation.window.opens_at:
                raise ApprovalError("outside_start_window")
            self._transition(record, State.CHECKING)

    def decline(self, operation_id, binding, token):
        with self._lock:
            record = self._authenticate(operation_id, binding, token, self._now())
            self._transition(record, State.DECLINED)

    def supersede(self, operation_id):
        with self._lock:
            record = self._pending(operation_id, self._now(), *_PENDING)
            self._transition(record, State.REPLACED)

    def forget_simulation(self, operation_id):
        with self._lock:
            record = self._require(
                operation_id, State.RECOMMENDED, State.OPEN, State.REPLACED,
                State.EXPIRED, State.SIMULATED, State.DECLINED,
            )
            if record.recommendation.control_mode != ControlMode.READ_ONLY:
                raise ApprovalError("invalid_transition")
            del self._records[operation_id]

    def begin_dispatch(self, operation_id, recheck):
        """Run the injected fresh plan check while both reservations are held."""
        with self._lock:
            now = self._now()
            record = self._pending(operation_id, now, State.CHECKING)
            item = record.recommendation
            try:
                acquired = self._reservations.acquire(operation_id, item.target)
            except Exception:
                self._transition(record, State.BLOCKED)
                raise ApprovalError("reservation_failed") from None
            if not acquired:
                self._transition(record, State.BLOCKED)
                raise ApprovalError("reservation_conflict")
            failure = "revalidation_failed"
            try:
                if recheck(item) is not True:
                    raise ApprovalError("revalidation_failed")
                failure = "clock_invalid"
                now = self._now()
                if not item.window.opens_at <= now < self._deadline(record):
                    failure = "expired"
                    raise ApprovalError("expired")
                failure = "journal_dispatch_failed"
                self._journal.record_dispatch(dispatch_receipt(
                    str(operation_id), item.target.physical_id, item.target.meter_id, now,
                    binding_ref=item.capability_revision,
                ))
            except Exception:
                self._transition(record, State.EXPIRED if failure == "expired" else State.BLOCKED)
                try:
                    self._reservations.release(operation_id)
                except JournalError:
                    # An uncertain cleanup leaves the durable reservation fenced.
                    pass
                raise ApprovalError(failure) from None
            self._transition(record, State.DISPATCH_STARTED, started_at=now)
            started = self._records[operation_id]
            try:
                if self._now() >= self._deadline(record):
                    raise ApprovalError("expired_after_recording")
            except ApprovalError:
                self._unclear(started, now)
                raise
            return DispatchPermit(item, now)

    def check_dispatch_ready(self, permit):
        """Recheck the durable permit deadline immediately before adapter entry."""
        with self._lock:
            record = self._require(permit.recommendation.id, State.DISPATCH_STARTED)
            now = self._now()
            if (
                permit.recommendation != record.recommendation
                or permit.started_at != record.started_at
                or now >= self._deadline(record)
                or now >= permit.started_at + record.recommendation.feedback.timeout
            ):
                raise ApprovalError("dispatch_no_longer_current")

    def _unclear(self, record, now):
        self._transition(record, State.UNCLEAR)
        try:
            self._journal.record_outcome(str(record.recommendation.id), "unclear", now)
        except JournalError:
            # The existing dispatch_started fence remains durable.
            pass

    def mark_unclear(self, operation_id):
        with self._lock:
            record = self._require(operation_id, State.DISPATCH_STARTED)
            self._unclear(record, self._now())

    def observe_feedback(self, operation_id, feedback):
        with self._lock:
            now = self._now()
            record = self._require(operation_id, State.DISPATCH_STARTED)
            requirement = record.recommendation.feedback
            if now >= record.started_at + requirement.timeout:
                self._unclear(record, now)
                raise ApprovalError("feedback_timeout")
            if (feedback.entity_id != requirement.entity_id or feedback.state != requirement.expected_state
                    or not record.started_at < feedback.observed_at <= now):
                raise ApprovalError("feedback_unverified")
            try:
                self._journal.record_outcome(str(operation_id), "confirmed", now)
            except JournalError:
                self._unclear(record, now)
                raise ApprovalError("journal_outcome_failed") from None
            self._transition(record, State.CONFIRMED)
            self._reservations.release(operation_id)

    def expire(self):
        with self._lock:
            now = self._now()
            for record in tuple(self._records.values()):
                if record.state in _PENDING and now >= self._deadline(record):
                    self._transition(record, State.EXPIRED)
                elif record.state == State.DISPATCH_STARTED and now >= record.started_at + record.recommendation.feedback.timeout:
                    self._unclear(record, now)

    def close(self):
        """Invalidate volatile approvals and leave unresolved dispatches fenced."""
        with self._lock:
            self._closed = True
            for record in tuple(self._records.values()):
                if record.state in _PENDING:
                    self._transition(record, State.REPLACED)
                elif record.state == State.DISPATCH_STARTED:
                    self._unclear(record, self._last_time)
