"""Bounded SQLite checkpoint store for precision shadow accounting."""

from contextlib import closing, contextmanager
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from fractions import Fraction
from hashlib import sha256
from heapq import merge
from itertools import groupby, islice
import json
import sqlite3
from pathlib import Path
from threading import RLock
import zlib

from .precision_quarter import Observation, PrecisionQuarterEngine, QUARTER, Snapshot, quarter_start
from .precision_reporting import HistoricalQuarter, TariffPeriod, decode_revision, interval_key, validate_legacy
from .precision_authority import MAX_BATCH, normalize


_APPLICATION_ID = 0x46505145
_SCHEMA = 3
OBSERVATION_WINDOW = timedelta(hours=6)
HISTORY_WINDOW = timedelta(days=400)
MAX_OBSERVATIONS = 50_000
MAX_DATABASE_PAGES = 16_384
MAX_REVISIONS = 4


def tariff_history_for_epochs(store, meter, entry_id, epochs):
    """Read verified alias partitions without copying or rewriting tariffs."""
    if not epochs:
        return store.tariff_history(meter, entry_id)
    if epochs[-1][0] != entry_id:
        raise ValueError("unverified tariff alias")
    starts = [datetime.fromisoformat(stamp) for _, stamp in epochs]
    if any(start.utcoffset() is None for start in starts) or starts != sorted(set(starts)):
        raise ValueError("invalid tariff epochs")
    history = []
    for index, (alias, _) in enumerate(epochs):
        until = starts[index + 1] if index + 1 < len(starts) else None
        history.extend(
            revision for revision in store.tariff_history(meter, alias)
            if (index == 0 or revision.start >= starts[index]) and (until is None or revision.start < until)
        )
    return tuple(history)


class PrecisionStorageError(Exception):
    """The owner must suppress output until explicit recovery."""


def _scalar(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Fraction):
        return str(value)
    raise TypeError(type(value).__name__)


def _pack(value):
    return json.dumps(value, default=_scalar, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(payload):
    return sha256(payload.encode()).hexdigest()


def _unpack(payload, digest):
    if isinstance(payload, bytes):
        try:
            stream = zlib.decompressobj()
            data = stream.decompress(payload, 8 * 1024 * 1024)
            if not stream.eof or stream.unused_data:
                raise PrecisionStorageError("checkpoint_integrity")
            payload = data.decode()
        except (zlib.error, UnicodeError) as exc:
            raise PrecisionStorageError("checkpoint_integrity") from exc
    if _digest(payload) != digest:
        raise PrecisionStorageError("checkpoint_integrity")
    return json.loads(payload)


def _observation(raw):
    for name in ("measured_at", "reported_at", "received_at"):
        if raw[name] is not None:
            raw[name] = datetime.fromisoformat(raw[name])
    for name in ("value", "error_wh"):
        if raw[name] is not None:
            raw[name] = Fraction(raw[name])
    return Observation(**raw)


@dataclass(frozen=True)
class Checkpoint:
    generation: int
    snapshot: Snapshot
    last_valid: tuple[Observation, ...]
    history_generation: int
    import_prefix: tuple[tuple[datetime, str], ...] = ()
    authority_generation: int = 0


def import_prefix(observations, start):
    """Hash physical import evidence through each measurement time.

    Re-reporting an identical reading leaves the prefix intact. A late insert
    or a different reading at an existing time changes every subsequent hash.
    """
    groups = defaultdict(set)
    preceding = None
    for item in observations:
        at = item.measured_at
        if item.channel != "import" or at is None:
            continue
        if at < start:
            if preceding is None or at > preceding:
                if preceding is not None:
                    groups.pop(preceding, None)
                preceding = at
            if at != preceding:
                continue
        groups[at].add(repr(item.evidence))
    if start in groups and preceding is not None:
        groups.pop(preceding)
    digest = ""
    prefix = []
    for at, values in sorted(groups.items()):
        digest = _digest(_pack((digest, sorted(values))))
        prefix.append((at, digest))
    return tuple(prefix)


class PrecisionStore:
    """Writes a complete generation before returning its immutable snapshot."""

    def __init__(self, path, *, max_pages=MAX_DATABASE_PAGES, max_observations=MAX_OBSERVATIONS):
        self.path = path
        self.max_pages = max_pages
        self.max_observations = max_observations
        self._connection_lock = RLock()

    @contextmanager
    def _connection(self, *, write=True, ownership_store=None, provision=False):
        try:
            # Workers of one HA capture share this store. Wait before opening
            # SQLite so a long local reader cannot exhaust the writer's
            # busy timeout at COMMIT in rollback-journal mode.
            existing = ownership_store is not None and not provision
            path = Path(self.path).resolve().as_uri() + "?mode=rw" if existing else self.path
            with self._connection_lock, closing(sqlite3.connect(path, timeout=2, uri=existing)) as db, db:
                db.execute("PRAGMA synchronous=FULL")
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                app = db.execute("PRAGMA application_id").fetchone()[0]
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if write and app == version == 0 and not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                    self._create(db)
                    self._upgrade(db)
                    self._upgrade_authority(db)
                elif write and (app, version) == (_APPLICATION_ID, 1):
                    self._upgrade(db)
                    self._upgrade_authority(db)
                elif write and (app, version) == (_APPLICATION_ID, 2):
                    self._upgrade_authority(db)
                elif (app, version) != (_APPLICATION_ID, _SCHEMA):
                    raise PrecisionStorageError("unsupported_precision_schema")
                if write:
                    if not provision:
                        self._verify_store_identity(db, ownership_store)
                    db.execute(f"PRAGMA max_page_count={int(self.max_pages)}")
                    if db.execute("PRAGMA page_count").fetchone()[0] > self.max_pages:
                        raise PrecisionStorageError("storage_page_limit")
                yield db
        except sqlite3.Error as exc:
            raise PrecisionStorageError(getattr(exc, "sqlite_errorname", None) or "sqlite_error") from exc
        except (OSError, ValueError, TypeError, KeyError, OverflowError, ZeroDivisionError) as exc:
            raise PrecisionStorageError("invalid_precision_storage") from exc

    # All meter-owned tables in this store schema. Tariffs are entry partitions.
    _METER_TABLES = (
        "observations", "revisions", "checkpoints", "legacy_history",
        "legacy_migrations", "authority_binding", "authority_intervals",
    )

    @contextmanager
    def ownership_transaction(self, store_id, *, provision=False):
        with self._connection(ownership_store=store_id, provision=provision) as db:
            if provision:
                if any(db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
                       for table in (*self._METER_TABLES, "precision_tariffs")):
                    raise PrecisionStorageError("existing_precision_data")
                db.execute("CREATE TABLE managed_history_identity (id TEXT PRIMARY KEY NOT NULL)")
                db.execute("INSERT INTO managed_history_identity VALUES (?)", (store_id,))
            yield db

    @staticmethod
    def _verify_store_identity(db, store_id):
        exists = db.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='managed_history_identity' AND type='table'"
        ).fetchone()
        if store_id is None and not exists:
            return
        if store_id is None or not exists or db.execute(
            "SELECT id FROM managed_history_identity"
        ).fetchall() != [(store_id,)]:
            raise PrecisionStorageError("managed_precision_identity_changed")

    @staticmethod
    def verify_history_scope(db, meters, tariffs):
        planned = set(map(tuple, tariffs))
        for meter in meters:
            if any(tuple(row) not in planned for row in db.execute(
                "SELECT DISTINCT meter, entry_id FROM precision_tariffs WHERE meter=?", (meter,),
            )):
                raise PrecisionStorageError("unexpected_tariff_partition")

    @classmethod
    def meter_exists(cls, db, meter):
        return any(db.execute(f"SELECT 1 FROM {table} WHERE meter=? LIMIT 1", (meter,)).fetchone()
                   for table in (*cls._METER_TABLES, "precision_tariffs"))

    @classmethod
    def remove_history_objects(cls, db, meters, tariffs):
        for meter, entry in tariffs:
            db.execute("DELETE FROM precision_tariffs WHERE meter=? AND entry_id=?", (meter, entry))
        for meter in meters:
            for table in cls._METER_TABLES:
                db.execute(f"DELETE FROM {table} WHERE meter=?", (meter,))
        if any(cls.meter_exists(db, meter) for meter in meters) or any(
            db.execute("SELECT 1 FROM precision_tariffs WHERE meter=? AND entry_id=?", pair).fetchone()
            for pair in tariffs
        ):
            raise PrecisionStorageError("managed_precision_cleanup_incomplete")

    @staticmethod
    def _create(db):
        db.execute(f"PRAGMA application_id={_APPLICATION_ID}")
        db.execute("""CREATE TABLE observations (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, meter TEXT NOT NULL, stamp TEXT NOT NULL,
            digest TEXT NOT NULL, payload TEXT NOT NULL, UNIQUE(meter, digest)
        )""")
        db.execute("CREATE INDEX observation_window ON observations(meter, stamp)")
        db.execute("""CREATE TABLE revisions (
            meter TEXT NOT NULL, start TEXT NOT NULL, generation INTEGER NOT NULL,
            revision TEXT NOT NULL, payload TEXT NOT NULL, digest TEXT NOT NULL,
            PRIMARY KEY(meter, start, generation)
        )""")
        db.execute("""CREATE TABLE checkpoints (
            meter TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL
        )""")

    @staticmethod
    def _upgrade(db):
        db.execute("""CREATE TABLE legacy_history (
            meter TEXT NOT NULL, kind TEXT NOT NULL, stamp TEXT NOT NULL,
            payload TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(meter, kind, stamp)
        )""")
        db.execute("""CREATE TABLE legacy_migrations (
            meter TEXT PRIMARY KEY, version INTEGER NOT NULL, entry_id TEXT NOT NULL
        )""")
        db.execute("""CREATE TABLE precision_tariffs (
            meter TEXT NOT NULL, entry_id TEXT NOT NULL, start TEXT NOT NULL,
            payload TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(meter, entry_id, start)
        )""")

    @staticmethod
    def _upgrade_authority(db):
        db.execute("""CREATE TABLE authority_binding (
            meter TEXT PRIMARY KEY, contract TEXT NOT NULL, digest TEXT NOT NULL, generation INTEGER NOT NULL
        )""")
        db.execute("""CREATE TABLE authority_intervals (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, meter TEXT NOT NULL, start TEXT NOT NULL,
            revision INTEGER NOT NULL, final INTEGER NOT NULL, payload BLOB NOT NULL, digest TEXT NOT NULL,
            received TEXT NOT NULL,
            UNIQUE(meter, start, revision)
        )""")
        db.execute(f"PRAGMA user_version={_SCHEMA}")

    @staticmethod
    def _authority_generation(db, meter):
        result = db.execute("SELECT contract,digest,generation FROM authority_binding WHERE meter=?", (meter,)).fetchone()
        if result is None:
            return 0
        _unpack(result[0], result[1])
        return result[2]

    def import_authority(self, provider, records, now, *, ownership_store=None):
        """Append trusted revisions atomically. Provisional data never replace a final value."""
        records = tuple(islice(records, MAX_BATCH + 1))
        if not records or len(records) > MAX_BATCH:
            raise ValueError("authority_batch_size")
        floor = quarter_start(now - HISTORY_WINDOW)
        rows = tuple(normalize(provider, record, now) for record in records)
        if any(row["start"] < floor for row in rows):
            raise ValueError("authority_outside_retention")
        meter = provider.binding.meter_id
        contract = _pack(asdict(provider.binding))
        with self._connection(ownership_store=ownership_store) as db:
            saved = db.execute("SELECT contract,digest,generation FROM authority_binding WHERE meter=?", (meter,)).fetchone()
            generation = 0
            if saved:
                _unpack(saved[0], saved[1])
                if saved[0] != contract:
                    raise PrecisionStorageError("authority_contract_changed")
                generation = saved[2]
            count = 0
            for row in rows:
                stamp = row["start"].isoformat()
                payload = _pack(row)
                digest = _digest(payload)
                existing = db.execute(
                    "SELECT payload,digest FROM authority_intervals WHERE meter=? AND start=? AND revision=?",
                    (meter, stamp, row["revision"]),
                ).fetchone()
                if existing:
                    _unpack(*existing)
                    if digest != existing[1]:
                        raise PrecisionStorageError("authority_revision_conflict")
                    continue
                final = row["finality"] == "final"
                prior = db.execute(
                    "SELECT MAX(revision) FROM authority_intervals WHERE meter=? AND start=? AND final=1",
                    (meter, stamp),
                ).fetchone()[0] if final else None
                seq = db.execute(
                    "INSERT INTO authority_intervals(meter,start,revision,final,payload,digest,received) VALUES(?,?,?,?,?,?,?)",
                    (meter, stamp, row["revision"], final, zlib.compress(payload.encode(), 1), digest, now.isoformat()),
                ).lastrowid
                if final and (prior is None or row["revision"] > prior):
                    generation = seq
                count += 1
            db.execute("INSERT OR REPLACE INTO authority_binding VALUES(?,?,?,?)",
                       (meter, contract, _digest(contract), generation))
        return count, generation

    def authority_history(self, meter, start):
        """Audit all retained provider revisions, including provisional and superseded ones."""
        with self._connection(write=False) as db:
            contract = db.execute("SELECT contract,digest FROM authority_binding WHERE meter=?", (meter,)).fetchone()
            if contract is None:
                return ()
            return tuple(
                {**_unpack(*contract), **_unpack(payload, digest), "received": received}
                for payload, digest, received in db.execute(
                    "SELECT payload,digest,received FROM authority_intervals WHERE meter=? AND start=? ORDER BY revision",
                    (meter, interval_key(start.isoformat()).isoformat()),
                )
            )

    def legacy_migrated(self, meter):
        with self._connection(write=False) as db:
            return self._legacy_migrated(db, meter)

    @staticmethod
    def _legacy_migrated(db, meter):
        row = db.execute("SELECT version FROM legacy_migrations WHERE meter=?", (meter,)).fetchone()
        if row is not None and row[0] != 1:
            raise PrecisionStorageError("unsupported_legacy_migration")
        return row is not None

    def migrate_legacy(self, meter, entry_id, history, original, *, ownership_store=None):
        """Import one immutable legacy snapshot without modifying its source."""
        with self._connection(ownership_store=ownership_store) as db:
            if self._legacy_migrated(db, meter):
                return False
            intervals, months = validate_legacy(history, original)
            for kind, records in (("quarter", intervals), ("month", months)):
                for key, row in records.items():
                    payload = _pack(row)
                    db.execute("INSERT INTO legacy_history VALUES (?, ?, ?, ?, ?)",
                               (meter, kind, key, payload, _digest(payload)))
            db.execute("INSERT INTO legacy_migrations VALUES (?, 1, ?)", (meter, entry_id))
            return True

    def history(self, meter, generation=None, *, authority_generation=None):
        """Materialize a canonical view for consumers that need random access."""
        with self.history_rows(meter, generation, authority_generation=authority_generation) as (rows, summaries):
            return tuple(rows), summaries

    @contextmanager
    def history_rows(self, meter, generation=None, *, authority_generation=None):
        """Stream canonical intervals from a single read transaction."""
        with self._connection(write=False) as db:
            saved = self._previous(db, meter)
            if generation is None:
                generation = saved["generation"] if saved is not None else 0
            current_authority = self._authority_generation(db, meter)
            if authority_generation is None:
                authority_generation = current_authority
            elif not 0 <= authority_generation <= current_authority:
                raise PrecisionStorageError("authority_generation_unavailable")
            local = db.execute(
                """SELECT r.start, 0, r.revision, r.payload, r.digest FROM revisions r
                   WHERE r.meter=? AND r.generation=(SELECT MAX(t.generation) FROM revisions t
                       WHERE t.meter=r.meter AND t.start=r.start AND t.generation<=?)
                   ORDER BY r.start""", (meter, generation),
            )
            legacy = db.execute(
                """SELECT stamp, 1, kind, payload, digest FROM legacy_history
                   WHERE meter=? AND kind!='month' ORDER BY stamp""", (meter,),
            )
            authority = db.execute(
                """SELECT a.start, 2, a.revision, a.payload, a.digest FROM authority_intervals a
                   WHERE a.meter=? AND a.final=1 AND a.revision=(
                       SELECT MAX(t.revision) FROM authority_intervals t
                       WHERE t.meter=a.meter AND t.start=a.start AND t.final=1 AND t.seq<=?)
                   ORDER BY a.start""", (meter, authority_generation),
            )
            summaries = {stamp: _unpack(payload, digest) for stamp, payload, digest in db.execute(
                "SELECT stamp,payload,digest FROM legacy_history WHERE meter=? AND kind='month'", (meter,),
            )}
            yield self._canonical_history(local, legacy, authority), summaries

    @staticmethod
    def _canonical_history(local, legacy, authority):
        ordered = merge(local, legacy, authority, key=lambda item: item[:2])
        for stamp, parts in groupby(ordered, key=lambda item: item[0]):
            row = None
            for _, source, revision, payload, digest in parts:
                raw = _unpack(payload, digest)
                if source == 0:
                    row = decode_revision(stamp, revision, raw)
                elif source == 1:
                    if revision != "quarter":
                        raise PrecisionStorageError("invalid_legacy_history")
                    row = row or HistoricalQuarter(interval_key(stamp), "legacy_v1")
                    row = replace(row, legacy_import_wh=Fraction(raw["peak_kw"]) * 250)
                else:
                    start = interval_key(stamp)
                    if (raw["start"] != stamp or raw["finality"] != "final"
                            or raw["revision"] != revision or interval_key(raw["end"]) != start + QUARTER):
                        raise PrecisionStorageError("authority_interval_integrity")
                    row = row or HistoricalQuarter(start, "authority_only")
                    row = replace(
                        row, authoritative_import_wh=Fraction(raw["import_wh"]),
                        authoritative_export_wh=Fraction(raw["export_wh"]),
                        authority_revision=raw["revision"], authority_provenance=raw["provenance"],
                        authority_import_quality=raw.get("import_quality"),
                        authority_export_quality=raw.get("export_quality"),
                    )
            yield row

    def record_tariff(self, meter, entry_id, now, settings, demand, *, ownership_store=None):
        payload = _pack({"settings": settings, "demand": demand})
        with self._connection(ownership_store=ownership_store) as db:
            prior = db.execute(
                """SELECT start, payload, digest FROM precision_tariffs
                   WHERE meter=? AND entry_id=? ORDER BY start DESC LIMIT 1""", (meter, entry_id),
            ).fetchone()
            if prior:
                _unpack(prior[1], prior[2])
                if now < datetime.fromisoformat(prior[0]):
                    raise PrecisionStorageError("precision_tariff_clock_rollback")
                if prior[1] == payload:
                    return
            db.execute("INSERT OR REPLACE INTO precision_tariffs VALUES (?, ?, ?, ?, ?)",
                       (meter, entry_id, now.isoformat(), payload, _digest(payload)))
            floor = (now - HISTORY_WINDOW).isoformat()
            db.execute(
                """DELETE FROM precision_tariffs WHERE meter=? AND entry_id=? AND start<?
                   AND start < (SELECT MAX(start) FROM precision_tariffs
                                WHERE meter=? AND entry_id=? AND start<=?)""",
                (meter, entry_id, floor, meter, entry_id, floor),
            )

    def tariff_history(self, meter, entry_id):
        with self._connection(write=False) as db:
            result = []
            for start, payload, digest in db.execute(
                """SELECT start, payload, digest FROM precision_tariffs
                   WHERE meter=? AND entry_id=? ORDER BY start""", (meter, entry_id),
            ):
                raw = _unpack(payload, digest)
                demand = Fraction(raw["demand"]) if raw["demand"] is not None else None
                result.append(TariffPeriod(datetime.fromisoformat(start), raw["settings"], demand))
            return tuple(result)

    @staticmethod
    def _previous(db, meter):
        row = db.execute("SELECT payload, digest FROM checkpoints WHERE meter=?", (meter,)).fetchone()
        count, cursor = db.execute(
            "SELECT COUNT(*), COALESCE(MAX(seq),0) FROM observations WHERE meter=?", (meter,),
        ).fetchone()
        if row is None:
            if count or db.execute("SELECT 1 FROM revisions WHERE meter=? LIMIT 1", (meter,)).fetchone():
                raise PrecisionStorageError("missing_checkpoint")
            return None
        saved = _unpack(*row)
        if saved["meter"] != meter or (saved["count"], saved["cursor"]) != (count, cursor):
            raise PrecisionStorageError("checkpoint_cursor_mismatch")
        return saved

    def commit(self, meter, binding, observations, now, *, counter_moduli=None, track_import_prefix=False,
               ownership_store=None):
        with self._connection(ownership_store=ownership_store) as db:
            previous = self._previous(db, meter)
            if previous and now < datetime.fromisoformat(previous["as_of"]):
                raise PrecisionStorageError("clock_rollback")
            generation = previous["generation"] + 1 if previous else 1
            floor = quarter_start(now - OBSERVATION_WINDOW)
            retained_from = (floor - QUARTER).isoformat()
            expired = previous["expired_observations"] if previous else 0
            db.execute("DELETE FROM observations WHERE meter=? AND stamp < ?", (meter, retained_from))
            archive_changed = bool(db.execute(
                "DELETE FROM revisions WHERE meter=? AND start < ?",
                (meter, quarter_start(now - HISTORY_WINDOW).isoformat()),
            ).rowcount)
            authority_pruned = db.execute("DELETE FROM authority_intervals WHERE meter=? AND start<?",
                                          (meter, quarter_start(now - HISTORY_WINDOW).isoformat(),)).rowcount
            archive_changed = archive_changed or bool(authority_pruned)
            authority_generation = self._authority_generation(db, meter)
            for item in observations:
                if item.meter_id != meter or item.received_at > now:
                    raise PrecisionStorageError("invalid_observation_batch")
                stamp = (item.measured_at or item.received_at).isoformat()
                if stamp >= retained_from:
                    payload = _pack(asdict(item))
                    db.execute(
                        "INSERT OR IGNORE INTO observations(meter, stamp, digest, payload) VALUES (?, ?, ?, ?)",
                        (meter, stamp, _digest(payload), zlib.compress(payload.encode(), 1)),
                    )
                else:
                    expired += 1

            count, cursor = db.execute(
                "SELECT COUNT(*), COALESCE(MAX(seq),0) FROM observations WHERE meter=?", (meter,),
            ).fetchone()
            if count > self.max_observations:
                raise PrecisionStorageError("observation_limit")
            moduli = {(channel, source): Fraction(value)
                      for channel, source, value in (previous["moduli"] if previous else ())}
            for key, value in (counter_moduli or {}).items():
                if key in moduli and moduli[key] != value:
                    raise PrecisionStorageError("counter_modulus_changed")
                moduli[key] = value
            engine = PrecisionQuarterEngine(meter, counter_moduli=moduli)
            first = quarter_start(now)
            if previous:
                first = datetime.fromisoformat(previous["window_start"])
            last_valid = {}
            import_observations = []
            if previous:
                last_valid = {
                    raw["channel"]: _observation(raw)
                    for raw in previous["last_valid"]
                }
            for payload, digest in db.execute(
                "SELECT payload, digest FROM observations WHERE meter=? ORDER BY seq", (meter,),
            ):
                item = _observation(_unpack(payload, digest))
                engine.ingest(item)
                if track_import_prefix and item.channel == "import":
                    import_observations.append(item)
                if item.measured_at is not None:
                    first = min(first, quarter_start(item.measured_at))
                    prior = last_valid.get(item.channel)
                    if item.value is not None and (
                        prior is None or (item.measured_at, item.received_at) > (prior.measured_at, prior.received_at)
                    ):
                        last_valid[item.channel] = item

            start = max(first, floor)
            snapshot = engine.snapshot(start, quarter_start(now) + QUARTER, as_of=now)
            if expired:
                snapshot = replace(snapshot, diagnostics=tuple(sorted(
                    (*snapshot.diagnostics, ("expired_observation", expired)),
                )))
            recorded = {
                stamp: revision for stamp, revision in db.execute(
                    """SELECT r.start, r.revision FROM revisions r WHERE r.meter=? AND r.start>=?
                       AND r.generation=(SELECT MAX(t.generation) FROM revisions t
                                         WHERE t.meter=r.meter AND t.start=r.start)""",
                    (meter, start.isoformat()),
                )
            }
            for quarter in snapshot.quarters:
                if quarter.end > now:
                    continue
                stamp = quarter.start.isoformat()
                if recorded.get(stamp) == quarter.revision:
                    continue
                payload = _pack(asdict(quarter))
                db.execute(
                    "INSERT INTO revisions VALUES (?, ?, ?, ?, ?, ?)",
                    (meter, stamp, generation, quarter.revision, zlib.compress(payload.encode(), 1), _digest(payload)),
                )
                archive_changed = True
                db.execute(
                    """DELETE FROM revisions WHERE meter=? AND start=? AND generation NOT IN
                       (SELECT generation FROM revisions WHERE meter=? AND start=?
                        ORDER BY generation DESC LIMIT ?)""",
                    (meter, stamp, meter, stamp, MAX_REVISIONS),
                )

            latest = tuple(last_valid[key] for key in sorted(last_valid))
            active = next((asdict(row) for row in reversed(snapshot.quarters) if row.end > now), None)
            history_generation = generation if archive_changed else (
                previous.get("history_generation", previous["generation"]) if previous else 0
            )
            payload = _pack({
                "meter": meter, "binding": binding, "generation": generation,
                "history_generation": history_generation,
                "moduli": [[channel, source, str(value)] for (channel, source), value in sorted(moduli.items())],
                "as_of": now, "cursor": cursor, "count": count, "window_start": start,
                "active_start": quarter_start(now),
                "expired_observations": expired,
                "last_valid": [asdict(item) for item in latest],
                "active": active, "open_deltas": [asdict(delta) for delta in snapshot.open_deltas],
            })
            db.execute("INSERT OR REPLACE INTO checkpoints VALUES (?, ?, ?)", (meter, payload, _digest(payload)))
        return Checkpoint(generation, snapshot, latest, history_generation,
                          import_prefix(import_observations, quarter_start(now)), authority_generation)
