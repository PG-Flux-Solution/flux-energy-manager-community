"""Durable dispatch fences. Contains no approval secrets or HA calls."""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
import sqlite3
from typing import Protocol


class JournalError(Exception):
    """Storage failure or a conflicting dispatch. The caller must fail closed."""


@dataclass(frozen=True)
class Receipt:
    operation_id: str
    target_ref: str
    meter_ref: str
    started_at: datetime
    binding_ref: str | None = None


def dispatch_receipt(operation_id, target_id, meter_id, started_at, *, binding_ref=None):
    def opaque(value):
        return sha256(value.encode("utf-8")).hexdigest()

    return Receipt(operation_id, opaque(target_id), opaque(meter_id), started_at, binding_ref)


class DispatchJournal(Protocol):
    def record_dispatch(self, receipt: Receipt) -> None: ...
    def record_outcome(self, operation_id: str, outcome: str, at: datetime) -> None: ...
    def recover(self, at: datetime) -> tuple[str, ...]: ...


class SQLiteDispatchJournal:
    """Return from a write only after SQLite commits with synchronous=FULL."""

    def __init__(self, path, *, require_reservation=False):
        if not path or str(path) == ":memory:":
            raise ValueError("durable_path_required")
        self._require_reservation = require_reservation
        self._history_store = None
        self._existing_only = False
        self._path = Path(path).resolve()
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS dispatch (
                    operation_id TEXT PRIMARY KEY,
                    target_ref TEXT NOT NULL,
                    meter_ref TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    outcome TEXT NOT NULL CHECK(outcome IN ('dispatch_started', 'confirmed', 'unclear')),
                    outcome_at TEXT,
                    resolved_at TEXT
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS reservation (
                    operation_id TEXT PRIMARY KEY,
                    target_ref TEXT UNIQUE NOT NULL,
                    meter_ref TEXT UNIQUE NOT NULL,
                    acquired_at TEXT NOT NULL,
                    hold_until TEXT NOT NULL
                )
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(dispatch)")}
            if "binding_ref" not in columns:
                db.execute("ALTER TABLE dispatch ADD COLUMN binding_ref TEXT")
            if "resolved_at" not in columns:
                db.execute("ALTER TABLE dispatch ADD COLUMN resolved_at TEXT")
                db.execute("DROP INDEX IF EXISTS unresolved_target")
                db.execute("DROP INDEX IF EXISTS unresolved_meter")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS unresolved_target ON dispatch(target_ref)
                          WHERE outcome IN ('dispatch_started', 'unclear') AND resolved_at IS NULL""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS unresolved_meter ON dispatch(meter_ref)
                          WHERE outcome IN ('dispatch_started', 'unclear') AND resolved_at IS NULL""")

    @classmethod
    def open_existing(cls, path, *, store_id=None):
        """Open an already registered authority without creating or migrating it."""
        journal = cls.__new__(cls)
        journal._path = Path(path).resolve()
        journal._require_reservation = False
        journal._history_store = store_id
        journal._existing_only = True
        return journal

    @contextmanager
    def _connection(self, *, existing=False):
        try:
            retained = existing or self._existing_only
            path = self._path.as_uri() + "?mode=rw" if retained else self._path
            with closing(sqlite3.connect(path, timeout=1, uri=retained)) as db:
                db.execute("PRAGMA synchronous=FULL")
                with db:
                    if self._history_store is not None:
                        self._verify_history_store(db, self._history_store)
                    yield db
        except sqlite3.Error:
            raise JournalError("journal_write_or_conflict") from None

    @contextmanager
    def history_fence_guard(self, store_id, references, at, *, provision=False, require_clear=False):
        """Hold journal writer exclusion across the catalogue handoff."""
        with self._connection(existing=True) as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA quick_check(1)").fetchall() != [("ok",)]:
                raise JournalError("journal_integrity_failure")
            if provision:
                if any(db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
                       for table in ("dispatch", "reservation")):
                    raise JournalError("existing_safety_history")
                db.execute("CREATE TABLE managed_history_identity (id TEXT PRIMARY KEY NOT NULL)")
                db.execute("INSERT INTO managed_history_identity VALUES (?)", (store_id,))
            if store_id is not None:
                self._verify_history_store(db, store_id)
            targets = {ref[0] for ref in references}
            meters = {ref[1] for ref in references}
            if any(require_clear or target in targets or meter in meters
                   for target, meter, *_ in self._open_fences(db).values()):
                raise JournalError("history_safety_fence_open")
            holds = db.execute(
                """SELECT r.target_ref, r.meter_ref FROM reservation r JOIN dispatch d USING(operation_id)
                   WHERE d.outcome='confirmed' AND r.hold_until > ?""",
                (at.astimezone(timezone.utc).isoformat(),),
            )
            if any(require_clear or target in targets or meter in meters for target, meter in holds):
                raise JournalError("history_safety_hold_active")
            yield

    @staticmethod
    def _verify_history_store(db, store_id):
        if db.execute("SELECT id FROM managed_history_identity").fetchall() != [(store_id,)]:
            raise JournalError("journal_identity_changed")

    def reserve(self, receipt, hold_until):
        """Fence the whole meter and physical target in one durable transaction."""
        if hold_until.utcoffset() is None or hold_until <= receipt.started_at:
            raise JournalError("invalid_reservation_deadline")
        now = receipt.started_at.astimezone(timezone.utc).isoformat()
        until = hold_until.astimezone(timezone.utc).isoformat()
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                DELETE FROM reservation WHERE hold_until <= ?
                AND operation_id IN (SELECT operation_id FROM dispatch WHERE outcome='confirmed')
            """, (now,))
            if db.execute("""
                SELECT 1 FROM dispatch WHERE resolved_at IS NULL AND outcome != 'confirmed'
                AND (target_ref=? OR meter_ref=?)
            """, (receipt.target_ref, receipt.meter_ref)).fetchone():
                return False
            return db.execute("""
                INSERT OR IGNORE INTO reservation VALUES (?, ?, ?, ?, ?)
            """, (receipt.operation_id, receipt.target_ref, receipt.meter_ref, now, until)).rowcount == 1

    def release_unused(self, operation_id):
        """Release only when durable storage proves no dispatch was recorded."""
        with self._connection() as db:
            db.execute("""
                DELETE FROM reservation WHERE operation_id=?
                AND NOT EXISTS (SELECT 1 FROM dispatch WHERE operation_id=?)
            """, (operation_id, operation_id))

    def record_dispatch(self, receipt):
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("""
                SELECT operation_id, target_ref, meter_ref FROM reservation
                WHERE operation_id=? OR target_ref=? OR meter_ref=?
            """, (receipt.operation_id, receipt.target_ref, receipt.meter_ref)).fetchall()
            expected = [(receipt.operation_id, receipt.target_ref, receipt.meter_ref)]
            if rows != expected and (rows or self._require_reservation):
                raise JournalError("journal_reservation_conflict")
            db.execute(
                """INSERT INTO dispatch(operation_id, target_ref, meter_ref, started_at, binding_ref, outcome)
                   VALUES (?, ?, ?, ?, ?, 'dispatch_started')""",
                (receipt.operation_id, receipt.target_ref, receipt.meter_ref, receipt.started_at.isoformat(), receipt.binding_ref),
            )

    def record_outcome(self, operation_id, outcome, at):
        if outcome not in ("confirmed", "unclear"):
            raise JournalError("invalid_journal_outcome")
        with self._connection() as db:
            result = db.execute(
                "UPDATE dispatch SET outcome=?, outcome_at=? WHERE operation_id=? AND outcome='dispatch_started'",
                (outcome, at.isoformat(), operation_id),
            )
            if result.rowcount != 1:
                raise JournalError("no_active_dispatch")

    def recover(self, at):
        """Called by the new lifecycle owner, after the old one is stopped."""
        with self._connection() as db:
            db.execute(
                "UPDATE dispatch SET outcome='unclear', outcome_at=? WHERE outcome='dispatch_started'",
                (at.isoformat(),),
            )
            return tuple(row[0] for row in db.execute(
                "SELECT operation_id FROM dispatch WHERE outcome='unclear' AND resolved_at IS NULL ORDER BY operation_id"
            ))

    def open_fences(self):
        """Only opaque operation IDs and server-side comparison facts."""
        with self._connection() as db:
            return self._open_fences(db)

    @staticmethod
    def _open_fences(db):
        return {row[0]: row[1:] for row in db.execute("""
            SELECT operation_id, target_ref, meter_ref, binding_ref, outcome, COALESCE(outcome_at, started_at)
            FROM dispatch WHERE outcome != 'confirmed' AND resolved_at IS NULL
            UNION ALL
            SELECT operation_id, target_ref, meter_ref, NULL, 'reserved', acquired_at
            FROM reservation AS r WHERE NOT EXISTS
                (SELECT 1 FROM dispatch AS d WHERE d.operation_id=r.operation_id)
        """)}

    def fence_snapshot(self, at):
        """Read unresolved operations and active confirmed holds from one snapshot."""
        with self._connection() as db:
            db.execute("BEGIN")
            fences = self._open_fences(db)
            held = db.execute("""
                SELECT 1 FROM reservation AS r JOIN dispatch AS d USING(operation_id)
                WHERE d.outcome='confirmed' AND r.hold_until > ? LIMIT 1
            """, (at.astimezone(timezone.utc).isoformat(),)).fetchone() is not None
            return fences, held

    def resolve_bound_idle(self, operation_id, expected, *, observed_at, at):
        """CAS the inspected fence and exclude pending dispatches under the same lock."""
        target, meter, binding, status, since = expected
        if (not binding or status != "unclear" or observed_at.utcoffset() is None
                or at.utcoffset() is None or not datetime.fromisoformat(since) < observed_at <= at
                or at - observed_at > timedelta(seconds=15)):
            raise JournalError("invalid_inspection_time")
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("""
                SELECT 1 FROM reservation WHERE operation_id != ? AND (target_ref=? OR meter_ref=?)
                UNION ALL
                SELECT 1 FROM dispatch WHERE operation_id != ? AND resolved_at IS NULL
                    AND outcome != 'confirmed' AND (target_ref=? OR meter_ref=?)
            """, (operation_id, target, meter, operation_id, target, meter)).fetchone():
                raise JournalError("pending_execution")
            result = db.execute("""
                UPDATE dispatch SET resolved_at=? WHERE operation_id=? AND target_ref=?
                    AND meter_ref=? AND binding_ref=? AND outcome='unclear'
                    AND outcome_at=? AND resolved_at IS NULL
            """, (at.astimezone(timezone.utc).isoformat(), operation_id, target, meter, binding, since))
            if result.rowcount != 1:
                raise JournalError("inspection_does_not_match_open_fence")
            db.execute("DELETE FROM reservation WHERE operation_id=?", (operation_id,))

    def resolve_verified_idle(self, operation_id, target_ref, *, observed_at, at):
        """Maintenance-only boundary. Caller must independently verify physical idle."""
        if observed_at.utcoffset() is None or at.utcoffset() is None or observed_at > at:
            raise JournalError("invalid_inspection_time")
        with self._connection() as db:
            row = db.execute(
                """UPDATE dispatch SET resolved_at=? WHERE operation_id=? AND target_ref=?
                   AND binding_ref IS NULL AND outcome='unclear' AND resolved_at IS NULL AND outcome_at < ?""",
                (at.astimezone(timezone.utc).isoformat(), operation_id, target_ref,
                 observed_at.astimezone(timezone.utc).isoformat()),
            )
            if row.rowcount != 1:
                raise JournalError("inspection_does_not_match_open_fence")
            db.execute("DELETE FROM reservation WHERE operation_id=?", (operation_id,))

    def prune_terminal(self, at):
        """Keep resolved or confirmed audit entries 30 days. Never prune open fences."""
        if at.utcoffset() is None:
            raise JournalError("invalid_retention_time")
        cutoff = (at.astimezone(timezone.utc) - timedelta(days=30)).isoformat()
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                DELETE FROM reservation WHERE hold_until <= ? AND operation_id IN
                (SELECT operation_id FROM dispatch WHERE outcome='confirmed')
            """, (at.astimezone(timezone.utc).isoformat(),))
            return db.execute(
                """DELETE FROM dispatch WHERE (outcome='confirmed' AND outcome_at < ? AND operation_id NOT IN (SELECT operation_id FROM reservation))
                   OR (outcome='unclear' AND resolved_at IS NOT NULL AND resolved_at < ?)""",
                (cutoff, cutoff),
            ).rowcount
