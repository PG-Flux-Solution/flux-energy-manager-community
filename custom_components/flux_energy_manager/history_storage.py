"""Flux-owned SQLite history catalogue and exclusive runtime ownership."""

from contextlib import closing, contextmanager
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
from threading import RLock

from .identity_catalog import Catalog, DDL, NAME, SCHEMA, file_lock, operation_lock, serialized
from .identity_models import CatalogError, alias_digest, checked_digest, digest, new_id, now


VERSION = 3
ROLES = ("month", "original_peak", "costs")
STATEMENTS = (
    """CREATE TABLE history_transitions (
        operation_id TEXT PRIMARY KEY REFERENCES operations(operation_id),
        action TEXT NOT NULL CHECK(action IN ('initialize','import','detach','restore')),
        source_status TEXT NOT NULL CHECK(source_status IN ('active','detached')),
        source_alias TEXT NOT NULL, source_manifest BLOB NOT NULL
    )""",
    """CREATE TABLE history_stage (
        operation_id TEXT NOT NULL REFERENCES history_transitions(operation_id),
        role TEXT NOT NULL CHECK(role IN ('month','original_peak','costs')),
        payload BLOB NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(operation_id,role)
    )""",
    """CREATE TABLE history_live (
        installation_uuid TEXT NOT NULL REFERENCES installations(uuid),
        role TEXT NOT NULL CHECK(role IN ('month','original_peak','costs')),
        generation INTEGER NOT NULL CHECK(generation>=0),
        revision INTEGER NOT NULL CHECK(revision>=0),
        operation_id TEXT NOT NULL REFERENCES history_transitions(operation_id),
        payload BLOB NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(installation_uuid,role)
    )""",
    """CREATE TABLE history_bindings (
        installation_uuid TEXT PRIMARY KEY REFERENCES installations(uuid),
        proof BLOB NOT NULL, digest TEXT NOT NULL, recorded_at TEXT NOT NULL
    )""",
    """CREATE TABLE history_claims (
        source_alias TEXT NOT NULL, role TEXT NOT NULL,
        installation_uuid TEXT NOT NULL REFERENCES installations(uuid),
        operation_id TEXT NOT NULL REFERENCES history_transitions(operation_id),
        digest TEXT NOT NULL, PRIMARY KEY(source_alias,role)
    )""",
    """CREATE TABLE history_quarantine (
        alias TEXT PRIMARY KEY, reason_code TEXT NOT NULL
    )""",
    """CREATE TABLE history_write_guard (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1)
    )""",
    """CREATE TABLE history_mobile_blocks (
        installation_uuid TEXT PRIMARY KEY REFERENCES installations(uuid),
        restored_at TEXT NOT NULL
    )""",
    """CREATE TABLE history_tariff_epochs (
        installation_uuid TEXT NOT NULL REFERENCES installations(uuid),
        generation INTEGER NOT NULL,
        entry_id TEXT NOT NULL,
        started_at TEXT NOT NULL,
        PRIMARY KEY(installation_uuid,generation)
    )""",
)


DELETION_STATEMENTS = (
    """CREATE TABLE history_managed_store (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), store_id TEXT NOT NULL
    )""",
    """CREATE TABLE history_deletions (
        operation_id TEXT PRIMARY KEY REFERENCES operations(operation_id),
        manifest BLOB, store_id TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('pending','precision_done','purged'))
    )""",
)


def encode(value):
    try:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise CatalogError("invalid history payload") from exc


def decode(payload, expected_digest):
    if not isinstance(payload, bytes) or digest(payload) != expected_digest:
        raise CatalogError("history digest mismatch")
    try:
        value = json.loads(payload)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise CatalogError("unreadable history payload") from exc
    if encode(value) != payload:
        raise CatalogError("noncanonical history payload")
    return value


def sync_directory(path):
    """Provisioning requires a supported directory durability primitive."""
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class HistoryCatalog(Catalog):
    """Schema 2 handle. Its runtime lock outlives every operation."""

    schema = VERSION
    ddl = DDL + ";\n".join(STATEMENTS + DELETION_STATEMENTS) + ";"

    def __init__(self, directory, *, cutover=False):
        self.directory = Path(directory).resolve()
        self.path = self.directory / NAME
        self._runtime_mutex = RLock()
        self._uncertain = False
        self._runtime_lock = file_lock(self.directory / ".runtime.lock")
        if self._runtime_lock is None:
            raise CatalogError("another history runtime owns this catalogue")
        try:
            if cutover or self._has_previous_schema():
                self._upgrade()
            super().__init__(self.directory)
            self._resume_cleanup()
        except BaseException:
            self._runtime_lock.close()
            raise

    @classmethod
    def provision(cls, directory):
        directory = Path(directory)
        if not hasattr(os, "O_DIRECTORY"):
            raise CatalogError("directory sync unavailable for provisioning")
        directory.mkdir(exist_ok=False)
        sync_directory(directory.parent)
        with closing(sqlite3.connect(directory / NAME, isolation_level=None)) as db:
            cls._configure(db)
            db.executescript("BEGIN IMMEDIATE;" + cls.ddl + f"PRAGMA user_version={VERSION}; COMMIT;")
        sync_directory(directory)
        return cls(directory)

    def _has_previous_schema(self):
        try:
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
                return db.execute("PRAGMA user_version").fetchone()[0] == 2 and bool(db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='history_tariff_epochs'"
                ).fetchone())
        except sqlite3.Error as exc:
            raise CatalogError("history schema unavailable") from exc

    def _upgrade(self):
        try:
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, isolation_level=None)) as db:
                self._configure(db)
                db.execute("BEGIN IMMEDIATE")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version == VERSION:
                    self.validate_schema(db, VERSION, self.ddl)
                    db.execute("ROLLBACK")
                    return
                if version == 2:
                    tariff_table = db.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='history_tariff_epochs'"
                    ).fetchone()
                    prior = STATEMENTS if tariff_table else STATEMENTS[:-1]
                    self.validate_schema(db, 2, DDL + ";\n".join(prior) + ";")
                    if db.execute("SELECT 1 FROM history_write_guard").fetchone():
                        raise CatalogError("history commit outcome requires offline recovery")
                    statements = DELETION_STATEMENTS if tariff_table else STATEMENTS[-1:] + DELETION_STATEMENTS
                else:
                    self.validate_schema(db, SCHEMA, DDL)
                    statements = STATEMENTS + DELETION_STATEMENTS
                for statement in statements:
                    db.execute(statement)
                db.execute(f"PRAGMA user_version={VERSION}")
                self.validate_schema(db, VERSION, self.ddl)
                db.execute("COMMIT")
        except sqlite3.Error as exc:
            raise CatalogError("history schema upgrade failed") from exc

    @classmethod
    def resolve_offline(cls, directory):
        """Re-establish durable authority after the underlying storage is repaired.

        Call only in the documented stopped-instance recovery procedure. Normal
        setup and readback never clear this guard.
        """
        if not hasattr(os, "O_DIRECTORY"):
            raise CatalogError("offline recovery requires directory sync")
        directory = Path(directory).resolve()
        lock = file_lock(directory / ".runtime.lock")
        if lock is None:
            raise CatalogError("another history runtime owns this catalogue")
        path = directory / NAME
        try:
            with lock, closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, isolation_level=None)) as db:
                cls._configure(db)
                db.execute("BEGIN IMMEDIATE")
                cls.validate_schema(db, VERSION, cls.ddl)
                if db.execute("SELECT 1 FROM history_write_guard").fetchone() is None:
                    return False
                with path.open("r+b", buffering=0) as handle:
                    os.fsync(handle.fileno())
                sync_directory(directory)
                db.execute("DELETE FROM history_write_guard WHERE singleton=1")
                db.execute("COMMIT")
                return True
        except (OSError, sqlite3.Error) as exc:
            raise CatalogError("offline history durability could not be established") from exc

    @contextmanager
    def connection(self):
        with self._runtime_mutex:
            if self._runtime_lock.closed or self._uncertain:
                raise CatalogError("history runtime unavailable")
            try:
                with super().connection() as db:
                    yield db
            except CatalogError as exc:
                code = getattr(exc.__cause__, "sqlite_errorcode", 0)
                if code & 255 == sqlite3.SQLITE_IOERR:
                    self._uncertain = True
                raise

    @contextmanager
    def transaction(self):
        """A durable intent survives an ambiguous write and a process restart."""
        with self._runtime_mutex:
            with self.connection() as db:
                try:
                    db.execute("BEGIN IMMEDIATE")
                    self._validate(db)
                    if db.execute("SELECT 1 FROM history_write_guard").fetchone():
                        raise CatalogError("history commit outcome requires offline recovery")
                    db.execute("INSERT INTO history_write_guard VALUES (1)")
                    db.execute("COMMIT")
                    try:
                        db.execute("BEGIN IMMEDIATE")
                        yield db
                    except (CatalogError, ValueError):
                        if db.in_transaction:
                            db.execute("ROLLBACK")
                        self._clear_write_guard(db)
                        raise
                    db.execute("COMMIT")
                    self._clear_write_guard(db)
                except BaseException:
                    if db.in_transaction:
                        db.execute("ROLLBACK")
                    raise

    @staticmethod
    def _clear_write_guard(db):
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM history_write_guard WHERE singleton=1")
        db.execute("COMMIT")

    def close(self):
        with self._operation_mutex, self._runtime_mutex:
            super().close()
            self._runtime_lock.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def read_history(self, identity, generation, alias):
        with self.connection() as db:
            db.execute("BEGIN")
            if db.execute("SELECT 1 FROM history_write_guard").fetchone():
                raise CatalogError("history commit outcome requires offline recovery")
            self._authorize_history(db, identity, generation, alias)
            return self._read_live(db, identity, generation)

    def enrol(self, alias, proof):
        """Record a verified prospective identity before accepting measurements."""
        binding = digest(proof)
        record = decode(proof, binding)
        if not isinstance(record, list) or not record:
            raise CatalogError("empty prospective proof")
        identity = new_id()
        hashed_alias = alias_digest(alias)
        with self.transaction() as db:
            self._available(db, hashed_alias, identity)
            if db.execute(
                """SELECT 1 FROM history_bindings b JOIN installations i
                   ON i.uuid=b.installation_uuid WHERE b.digest=? AND i.status<>'deleted'""",
                (binding,),
            ).fetchone():
                raise CatalogError("physical binding already enrolled")
            timestamp = now()
            db.execute(
                "INSERT INTO installations VALUES (?,0,'active',?,?,NULL,NULL,?,?)",
                (identity, timestamp, timestamp, hashed_alias, binding),
            )
            db.execute("INSERT INTO aliases VALUES (?, ?, ?, 'active', 0)", (hashed_alias, identity, binding))
            db.execute("INSERT INTO history_bindings VALUES (?,?,?,?)", (identity, proof, binding, timestamp))
        return identity

    def inspect_alias(self, alias):
        hashed_alias = alias_digest(alias)
        with self.connection() as db:
            db.execute("BEGIN")
            if db.execute("SELECT 1 FROM history_write_guard").fetchone():
                raise CatalogError("history commit outcome requires offline recovery")
            row = db.execute(
                """SELECT i.uuid,i.generation,i.status,i.initial_binding,i.published_operation,a.status AS alias_status
                   FROM aliases a JOIN installations i ON i.uuid=a.installation_uuid WHERE a.alias=?""",
                (hashed_alias,),
            ).fetchone()
            return dict(row) if row is not None else None

    def inspect_deletion(self, alias):
        """Inventory the UUID-owned scope without granting deletion authority."""
        from .identity_recovery import _check_authority

        with self.connection() as db:
            db.execute("BEGIN")
            if db.execute("SELECT 1 FROM history_write_guard").fetchone():
                raise CatalogError("history commit outcome requires offline recovery")
            match = db.execute(
                "SELECT installation_uuid FROM aliases WHERE alias=?", (alias_digest(alias),),
            ).fetchone()
            if match is None:
                raise CatalogError("no catalogued history for deletion")
            row = self._installation(db, match["installation_uuid"])
            if row["status"] not in ("active", "detached"):
                raise CatalogError("history unavailable")
            _check_authority(self, db, row, repair_marker=False)
            objects = self._read_live(db, row["uuid"], row["generation"])
            periods = {}
            for role, (_, data) in objects.items():
                if role == "original_peak":
                    keys = (data["month"],) if data.get("month") else ()
                else:
                    keys = data.get("days" if role == "costs" else "months", {})
                periods[role] = {"from": min(keys, default=None), "through": max(keys, default=None)}
            return {
                "uuid": row["uuid"], "generation": row["generation"], "catalogue_status": row["status"],
                "objects": periods,
                "excluded": ["legacy", "shared_precision", "precision_tariffs", "safety", "recorder", "backups"],
            }

    @classmethod
    def quota_entry_aliases(cls, directory):
        """Read the current D1 aliases for initial quota attestation only."""
        path = (Path(directory) / NAME).resolve()
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, isolation_level=None)) as db:
                db.execute("BEGIN")
                cls.validate_schema(db, cls.schema, cls.ddl)
                if (db.execute("SELECT 1 FROM history_write_guard").fetchone()
                        or db.execute("SELECT 1 FROM installations WHERE status='quarantined'").fetchone()
                        or db.execute("SELECT 1 FROM operations WHERE state IN ('PREPARED', 'STAGED')").fetchone()):
                    raise CatalogError("history authority unavailable for inventory attestation")
                aliases = {row[0] for row in db.execute(
                    """SELECT a.alias FROM installations i
                       LEFT JOIN aliases a ON a.installation_uuid=i.uuid
                           AND a.status=i.status AND a.generation=i.generation
                       WHERE i.status IN ('active', 'detached')"""
                )}
                if None in aliases:
                    raise CatalogError("missing current history alias")
                return aliases
        except sqlite3.Error as exc:
            raise CatalogError("history inventory evidence unavailable") from exc

    def published_active_entries(self):
        """Recover aliases for published managed entries from authenticated epochs."""
        with self.connection() as db:
            db.execute("BEGIN")
            if db.execute("SELECT 1 FROM history_write_guard").fetchone():
                raise CatalogError("history commit outcome requires offline recovery")
            entries = []
            for row in db.execute(
                """SELECT a.alias,o.target_generation,o.manifest_digest,t.source_manifest,e.entry_id,e.started_at
                   FROM installations i JOIN aliases a ON a.installation_uuid=i.uuid
                   JOIN operations o ON i.published_operation=o.operation_id
                   JOIN history_transitions t ON t.operation_id=o.operation_id
                   JOIN history_tariff_epochs e ON e.installation_uuid=i.uuid AND e.generation=i.generation
                   WHERE i.status='active' AND a.status='active'"""
            ):
                if alias_digest(row["entry_id"]) == row["alias"] and decode(
                    row["source_manifest"], row["manifest_digest"]
                ).get("tariff_epoch") == [row["alias"], row["target_generation"], row["started_at"]]:
                    entries.append(row["entry_id"])
            return entries

    def tariff_epochs(self, identity):
        with self.connection() as db:
            db.execute("BEGIN")
            return tuple(
                (row["entry_id"], row["started_at"]) for row, _ in self._validated_tariff_epochs(db, identity)
            )

    def _validated_tariff_epochs(self, db, identity, *, allow_empty=False, allow_deleted=False):
        """Validate the complete publication chain before interpreting any epoch."""
        if db.execute("SELECT 1 FROM history_write_guard").fetchone():
            raise CatalogError("history commit outcome requires offline recovery")
        from .identity_recovery import _check_authority
        installation = self._installation(db, identity)
        deleted = installation["status"] == "deleted"
        if deleted and not allow_deleted:
            raise CatalogError("tariff chain unavailable for deleted installation")
        if installation["status"] not in ("active", "detached", "deleted"):
            raise CatalogError("tariff chain authority unavailable")
        _check_authority(self, db, installation, repair_marker=False)
        generation = installation["generation"] - int(deleted)
        if generation == 0 and allow_empty and not deleted:
            return ()
        rows = db.execute(
            """SELECT o.operation_id,o.alias,o.expected_generation,o.target_generation,o.binding_digest,o.manifest_digest,
                      t.action,t.source_status,t.source_alias,t.source_manifest,e.entry_id,e.started_at
               FROM operations o LEFT JOIN history_transitions t ON t.operation_id=o.operation_id
               LEFT JOIN history_tariff_epochs e ON e.installation_uuid=o.installation_uuid
               AND e.generation=o.target_generation
               WHERE o.installation_uuid=? AND o.kind='publish' AND o.state IN ('COMMITTED','CLEANUP_DONE')
               ORDER BY o.target_generation""", (identity,),
        ).fetchall()
        if not rows or len(rows) != generation:
            raise CatalogError("incomplete tariff publication chain")
        epochs = []
        alias, status = installation["initial_alias"], "active"
        for generation, row in enumerate(rows, start=1):
            action = row["action"]
            if (row["target_generation"] != generation or row["expected_generation"] != generation - 1
                    or row["binding_digest"] != installation["initial_binding"]):
                raise CatalogError("invalid tariff generation chain")
            if row["source_status"] != status or row["source_alias"] != alias:
                raise CatalogError("tariff transition disagrees with predecessor")
            manifest = decode(row["source_manifest"], row["manifest_digest"])
            if not isinstance(manifest, dict) or set(manifest) - {"tariff_epoch", "ownership", "mobile_published_at"} != set(ROLES):
                raise CatalogError("invalid tariff transition manifest")
            if generation == 1:
                self._check_initial_tariff_transition(db, installation, row, manifest)
                if row["alias"] != alias:
                    raise CatalogError("tariff initialization changes alias")
            elif action == "detach" and status == "active":
                if (
                    row["alias"] != alias or {"tariff_epoch", "ownership", "mobile_published_at"} & manifest.keys()
                    or row["entry_id"] is not None
                ):
                    raise CatalogError("detached tariff transition publishes an epoch")
                status = "detached"
                continue
            elif action != "restore" or status != "detached" or row["alias"] == alias:
                raise CatalogError("invalid tariff lifecycle transition")
            if (
                row["entry_id"] is None or row["started_at"] is None
                or alias_digest(row["entry_id"]) != row["alias"]
                or manifest.get("tariff_epoch") != [row["alias"], generation, row["started_at"]]
            ):
                raise CatalogError("tariff epoch disagrees with publication")
            alias, status = row["alias"], "active"
            epochs.append((row, manifest))
        if deleted:
            if status != "detached":
                raise CatalogError("deleted history lacks a detached predecessor")
        elif status != installation["status"] or rows[-1]["operation_id"] != installation["published_operation"]:
            raise CatalogError("tariff chain disagrees with catalogue authority")
        return tuple(epochs)

    @staticmethod
    def _check_initial_tariff_transition(db, installation, row, manifest):
        claims = {
            claim["role"]: claim["digest"]
            for claim in db.execute(
                """SELECT role,digest FROM history_claims WHERE operation_id=?
                   AND installation_uuid=? AND source_alias=?""",
                (row["operation_id"], installation["uuid"], installation["initial_alias"]),
            )
        }
        if row["action"] == "initialize":
            binding = db.execute(
                "SELECT digest FROM history_bindings WHERE installation_uuid=?", (installation["uuid"],),
            ).fetchone()
            if binding is not None and binding["digest"] == installation["initial_binding"] and not claims:
                return
        if (row["action"] == "import" and not {"ownership", "mobile_published_at"} & manifest.keys()
                and claims and claims == {role: manifest[role] for role in ROLES if manifest[role] is not None}):
            return
        raise CatalogError("unverified initial tariff transition")

    def mobile_restored_at(self, identity):
        with self.connection() as db:
            db.execute("BEGIN")
            epochs = self._validated_tariff_epochs(db, identity)
            epoch, manifest = epochs[-1]
            marker = db.execute(
                "SELECT restored_at FROM history_mobile_blocks WHERE installation_uuid=?", (identity,),
            ).fetchone()
            if epoch["action"] == "import" and marker is None and "mobile_published_at" not in manifest:
                return None
            if (epoch["action"] not in ("initialize", "restore") or marker is None
                    or marker["restored_at"] != epoch["started_at"]):
                raise CatalogError("mobile hold does not match the published binding epoch")
            published_at = manifest.get("mobile_published_at")
            self._validate_mobile_publication(epoch["started_at"], published_at)
            installation = self._installation(db, identity)
            if installation["status"] == "active" and installation["updated_at"] != published_at:
                raise CatalogError("mobile hold publication time disagrees with catalogue")
            return published_at

    @staticmethod
    def _validate_mobile_publication(started_at, published_at):
        try:
            started = datetime.fromisoformat(started_at)
            published = datetime.fromisoformat(published_at)
            if (started.utcoffset() != timedelta(0) or published.utcoffset() != timedelta(0)
                    or published < started):
                raise ValueError("invalid publication time")
        except (TypeError, ValueError, OverflowError) as exc:
            raise CatalogError("invalid mobile hold authority time") from exc

    def verify_proof(self, identity, proof):
        with self.connection() as db:
            row = db.execute("SELECT proof,digest FROM history_bindings WHERE installation_uuid=?", (identity,)).fetchone()
            if row is None or row["proof"] != proof:
                raise CatalogError("historical physical binding differs")
            decode(row["proof"], row["digest"])

    def preview_restore(self, source, target, proof):
        source_row = self.inspect_alias(source)
        if source_row is None or source_row["status"] != "detached" or source_row["alias_status"] != "detached":
            raise CatalogError("no verified detached history")
        if self.inspect_alias(target) is not None:
            raise CatalogError("restore target already has catalog evidence")
        self.verify_proof(source_row["uuid"], proof)
        with self.connection() as db:
            snapshot = self._read_live(db, source_row["uuid"], source_row["generation"])
        objects = {role: value for role, (_, value) in snapshot.items()}
        return source_row, digest(encode(objects)), objects

    def restore_details(self, source, target, proof):
        row, manifest, objects = self.preview_restore(source, target, proof)
        details = {}
        for role, value in objects.items():
            periods = value.get("months", {}) if isinstance(value, dict) else {}
            if role == "costs":
                periods = value.get("days", {})
            if role == "original_peak":
                periods = (value.get("month"),) if value.get("month") else ()
            details[role] = {"from": min(periods, default=None), "through": max(periods, default=None)}
        ledger = objects.get("costs", {})
        return row, manifest, {
            "objects": details,
            "baseline": "present" if ledger.get("last") or ledger.get("meter_progress") else "uninitialized",
        }

    @serialized
    def restore_verified(self, source, target, proof, identity, generation, manifest):
        row, expected, objects = self.preview_restore(source, target, proof)
        if (identity, generation, manifest) != (row["uuid"], row["generation"], expected):
            raise CatalogError("restore preview is stale")
        return self.publish_history(identity, generation, source, target, row["initial_binding"], "restore", objects)

    @serialized
    def detach_alias(self, alias):
        row = self.inspect_alias(alias)
        if row is None or row["alias_status"] == "detached":
            return
        objects = self.read_history(row["uuid"], row["generation"], alias)
        return self.publish_history(
            row["uuid"], row["generation"], alias, alias, row["initial_binding"],
            "detach", {role: value for role, (_, value) in objects.items()},
        )

    def _authorize_history(self, db, identity, generation, alias):
        row = self._installation(db, identity)
        active = db.execute(
            "SELECT alias FROM aliases WHERE installation_uuid=? AND status='active'", (identity,)
        ).fetchone()
        if (
            row["generation"] != generation or row["status"] != "active"
            or active is None or active["alias"] != alias_digest(alias)
        ):
            raise CatalogError("stale history writer")
        from .identity_recovery import _check_authority
        _check_authority(self, db, row, repair_marker=False)
        if db.execute(
            """SELECT 1 FROM history_transitions t JOIN operations o ON o.operation_id=t.operation_id
               WHERE o.installation_uuid=? AND t.action='initialize' AND o.state IN ('COMMITTED','CLEANUP_DONE')""",
            (identity,),
        ).fetchone():
            binding = db.execute("SELECT proof,digest FROM history_bindings WHERE installation_uuid=?", (identity,)).fetchone()
            if binding is None or binding["digest"] != row["initial_binding"]:
                raise CatalogError("prospective proof missing")
            decode(binding["proof"], binding["digest"])
        return row

    def _read_live(self, db, identity, generation):
        row = self._installation(db, identity)
        active_operation = row["published_operation"]
        manifest = db.execute("SELECT payload FROM staged WHERE operation_id=?", (active_operation,)).fetchone()
        if manifest is None:
            raise CatalogError("history has no publication")
        expected = decode(manifest["payload"], row["manifest_digest"])
        if not isinstance(expected, dict) or set(expected) - {"tariff_epoch", "ownership", "mobile_published_at"} != set(ROLES):
            raise CatalogError("invalid history manifest")
        expected = {role: expected[role] for role in ROLES}
        result = {}
        for item in db.execute("SELECT * FROM history_live WHERE installation_uuid=?", (identity,)):
            if (
                item["generation"] != generation or item["operation_id"] != active_operation
                or expected[item["role"]] is None
                or (item["revision"] == 0 and item["digest"] != expected[item["role"]])
            ):
                raise CatalogError("history revision disagrees with publication")
            result[item["role"]] = (item["revision"], decode(item["payload"], item["digest"]))
        if set(result) != {role for role, value in expected.items() if value is not None}:
            raise CatalogError("required history object missing")
        return result

    def write_history(self, identity, generation, alias, role, revision, value):
        if role not in ("month", "costs") or not isinstance(value, dict):
            raise CatalogError("invalid live history write")
        payload = encode(value)
        with self.transaction() as db:
            self._authorize_history(db, identity, generation, alias)
            self._read_live(db, identity, generation)
            updated = db.execute(
                """UPDATE history_live SET revision=revision+1,payload=?,digest=?
                   WHERE installation_uuid=? AND generation=? AND role=? AND revision=?""",
                (payload, digest(payload), identity, generation, role, revision),
            )
            if updated.rowcount != 1:
                raise CatalogError("stale history revision")
        return revision + 1

    @serialized
    def publish_history(self, identity, generation, source, target, binding, action, objects, *, ownership=None):
        """Publish a validated snapshot for a known UUID without touching external stores."""
        if action not in ("initialize", "import", "detach", "restore") or set(objects) - set(ROLES):
            raise CatalogError("invalid history transition")
        if (target == source) != (action != "restore"):
            raise CatalogError("invalid target alias")
        payloads = {role: encode(value) for role, value in objects.items()}
        source_alias, target_alias = alias_digest(source), alias_digest(target)
        manifest_data = {role: digest(payloads[role]) if role in payloads else None for role in ROLES}
        if action != "detach":
            manifest_data["tariff_epoch"] = [target_alias, generation + 1, now()]
        if ownership is not None:
            from .history_deletion import validate_evidence
            if action not in ("initialize", "restore"):
                raise CatalogError("ownership requires a prospective binding epoch")
            validate_evidence(ownership, target, binding)
            manifest_data["ownership"] = ownership
        manifest = encode(manifest_data)
        binding = checked_digest(binding)
        operation = new_id()
        lock = operation_lock(self.directory, operation)
        if lock is None:
            raise CatalogError("history operation lock unavailable")
        self._owned[operation] = lock
        try:
            with self.transaction() as db:
                row = self._check_transition(db, identity, generation, binding, source_alias, target_alias, action)
                db.execute(
                    "INSERT INTO operations VALUES (?,?,?,?,?,?,?,'publish','PREPARED')",
                    (operation, identity, generation, generation + 1, digest(manifest), target_alias, binding),
                )
                db.execute(
                    "INSERT INTO history_transitions VALUES (?,?,?,?,?)",
                    (operation, action, row["status"], source_alias, manifest),
                )
            for role, payload in payloads.items():
                with self.transaction() as db:
                    db.execute("INSERT INTO history_stage VALUES (?,?,?,?)", (operation, role, payload, digest(payload)))
            self.stage(operation, manifest)
            self._publish(operation, target_entry=target)
            self.cleanup(operation)
        finally:
            self._owned.pop(operation).close()
        return generation + 1

    def _check_transition(self, db, identity, generation, binding, source, target, action):
        self._check(db, identity, generation, target, binding)
        row = self._installation(db, identity)
        expected_status = "detached" if action == "restore" else "active"
        alias = db.execute(
            "SELECT alias FROM aliases WHERE installation_uuid=? AND generation=? AND status=?",
            (identity, generation, expected_status),
        ).fetchone()
        if row["status"] != expected_status or alias is None or alias["alias"] != source:
            raise CatalogError("history source no longer owns this generation")
        if action in ("initialize", "import") and row["published_operation"] is not None:
            raise CatalogError("history already published")
        if action == "initialize":
            proof = db.execute("SELECT * FROM history_bindings WHERE installation_uuid=?", (identity,)).fetchone()
            if proof is None or proof["digest"] != binding:
                raise CatalogError("prospective proof missing")
            decode(proof["proof"], binding)
        return row

    def _publish(self, operation, *, target_entry=None):
        with self.connection() as db:
            transition = db.execute(
                "SELECT * FROM history_transitions WHERE operation_id=?", (operation,)
            ).fetchone()
        if transition is None:
            return super()._publish(operation)
        with self.transaction() as db:
            op = self._operation(db, operation)
            if op["state"] != "STAGED":
                raise CatalogError("history operation not staged")
            identity, generation = op["installation_uuid"], op["expected_generation"]
            action, source = transition["action"], transition["source_alias"]
            self._check_transition(db, identity, generation, op["binding_digest"], source, op["alias"], action)
            self.verify_stage(db, op)
            manifest = decode(transition["source_manifest"], op["manifest_digest"])
            staged = {
                item["role"]: item
                for item in db.execute("SELECT * FROM history_stage WHERE operation_id=?", (operation,))
            }
            if {role: item["digest"] for role, item in staged.items()} != {
                role: manifest[role] for role in ROLES if manifest[role] is not None
            }:
                raise CatalogError("history staging incomplete")
            if action not in ("initialize", "import"):
                current = self._read_live(db, identity, generation)
                if {role: digest(encode(value)) for role, (_, value) in current.items()} != {
                    role: item["digest"] for role, item in staged.items()
                }:
                    raise CatalogError("history changed after confirmation")
            for role, item in staged.items():
                decode(item["payload"], item["digest"])
                if action == "import":
                    db.execute("INSERT INTO history_claims VALUES (?,?,?,?,?)", (source, role, identity, operation, item["digest"]))
            db.execute("DELETE FROM history_live WHERE installation_uuid=?", (identity,))
            db.executemany(
                "INSERT INTO history_live VALUES (?,?,?,0,?,?,?)",
                [(identity, role, generation + 1, operation, item["payload"], item["digest"]) for role, item in staged.items()],
            )
            status = "detached" if action == "detach" else "active"
            if status == "active":
                if target_entry is None or alias_digest(target_entry) != op["alias"]:
                    raise CatalogError("tariff epoch alias mismatch")
                epoch = manifest.get("tariff_epoch")
                if not isinstance(epoch, list) or len(epoch) != 3 or epoch[:2] != [op["alias"], generation + 1]:
                    raise CatalogError("tariff epoch has no publication authority")
                db.execute(
                    "INSERT INTO history_tariff_epochs VALUES (?,?,?,?)",
                    (identity, generation + 1, target_entry, epoch[2]),
                )
            if action in ("initialize", "restore"):
                db.execute(
                    """INSERT INTO history_mobile_blocks VALUES (?,?)
                       ON CONFLICT(installation_uuid) DO UPDATE SET restored_at=excluded.restored_at""",
                    (identity, epoch[2]),
                )
            db.execute("UPDATE aliases SET status='detached' WHERE installation_uuid=?", (identity,))
            db.execute(
                """INSERT INTO aliases VALUES (?,?,?,?,?)
                   ON CONFLICT(alias) DO UPDATE SET status=excluded.status,generation=excluded.generation""",
                (op["alias"], identity, op["binding_digest"], status, generation + 1),
            )
            published_at = now()
            authority_digest = op["manifest_digest"]
            if action in ("initialize", "restore"):
                self._validate_mobile_publication(epoch[2], published_at)
                # Seal the verified staging manifest with the publication time.
                # The final digest and generation become authoritative together.
                manifest["mobile_published_at"] = published_at
                authority = encode(manifest)
                authority_digest = digest(authority)
                db.execute("UPDATE operations SET manifest_digest=? WHERE operation_id=?", (authority_digest, operation))
                db.execute("UPDATE staged SET payload=? WHERE operation_id=?", (authority, operation))
                db.execute("UPDATE history_transitions SET source_manifest=? WHERE operation_id=?", (authority, operation))
            db.execute(
                """UPDATE installations SET status=?,generation=?,manifest_digest=?,published_operation=?,updated_at=?
                   WHERE uuid=? AND generation=?""",
                (status, generation + 1, authority_digest, operation, published_at, identity, generation),
            )
            self._before_publication(db, op)
        self._mark_committed(operation)
        return generation + 1

    def cleanup(self, operation):
        with self.connection() as db:
            op = self._operation(db, operation)
            if op["kind"] == "delete" and db.execute(
                """SELECT 1 FROM history_transitions t JOIN operations o ON t.operation_id=o.operation_id
                   WHERE o.installation_uuid=? LIMIT 1""", (op["installation_uuid"],),
            ).fetchone():
                self._purge_managed_deletion(operation)
                return
        super().cleanup(operation)
        with self.transaction() as db:
            op = self._operation(db, operation)
            db.execute(
                """DELETE FROM history_stage WHERE operation_id IN
                   (SELECT operation_id FROM operations WHERE installation_uuid=?
                    AND state IN ('CLEANUP_DONE','ABORTED'))""",
                (op["installation_uuid"],),
            )

    def _valid_deletion_payload(self, db, op, payload):
        plan = db.execute(
            "SELECT manifest FROM history_deletions WHERE operation_id=?", (op["operation_id"],),
        ).fetchone()
        return payload == plan["manifest"] if plan is not None else super()._valid_deletion_payload(db, op, payload)

    def _valid_deletion_authority(self, db, op):
        plan = db.execute(
            "SELECT * FROM history_deletions WHERE operation_id=?", (op["operation_id"],),
        ).fetchone()
        if plan is None:
            return super()._valid_deletion_authority(db, op)
        if plan["state"] == "purged":
            return plan["manifest"] is None and op["state"] == "CLEANUP_DONE"
        manifest = decode(plan["manifest"], op["manifest_digest"])
        self.verify_stage(db, op)
        return (isinstance(manifest, dict) and manifest.get("uuid") == op["installation_uuid"]
                and manifest.get("generation") == op["expected_generation"] and manifest.get("store") == plan["store_id"]
                and manifest.get("alias") == op["alias"] and manifest.get("binding") == op["binding_digest"])

    def _purge_managed_deletion(self, operation):
        """Purge only UUID-owned catalogue rows after verified tombstone publication."""
        from .identity_recovery import _check_authority

        with self.transaction() as db:
            op = self._operation(db, operation)
            identity = op["installation_uuid"]
            installation = self._installation(db, identity)
            if (
                op["kind"] != "delete" or op["state"] not in ("COMMITTED", "CLEANUP_DONE")
                or installation["status"] != "deleted" or installation["published_operation"] != operation
            ):
                raise CatalogError("catalogue purge requires an authoritative committed tombstone")
            _check_authority(self, db, installation, repair_marker=False)
            managed = db.execute(
                "SELECT state FROM history_deletions WHERE operation_id=?", (operation,),
            ).fetchone()
            if managed is not None and managed["state"] != "precision_done":
                raise CatalogError("external deletion still pending")
            for table in (
                "history_live", "history_bindings", "history_claims", "history_mobile_blocks", "history_tariff_epochs",
            ):
                db.execute(f"DELETE FROM {table} WHERE installation_uuid=?", (identity,))
            db.execute(
                """DELETE FROM history_stage WHERE operation_id IN
                   (SELECT operation_id FROM operations WHERE installation_uuid=?)""", (identity,),
            )
            db.execute(
                """DELETE FROM history_transitions WHERE operation_id IN
                   (SELECT operation_id FROM operations WHERE installation_uuid=?)""", (identity,),
            )
            db.execute(
                """DELETE FROM staged WHERE operation_id IN
                   (SELECT operation_id FROM operations WHERE installation_uuid=?)""", (identity,),
            )
            db.execute("UPDATE operations SET state='CLEANUP_DONE' WHERE operation_id=?", (operation,))
            if managed is not None:
                db.execute(
                    "UPDATE history_deletions SET state='purged', manifest=NULL WHERE operation_id=?", (operation,),
                )

    def _resume_cleanup(self):
        with self.connection() as db:
            pending = db.execute(
                """SELECT o.operation_id FROM operations o
                   JOIN history_transitions t ON t.operation_id=o.operation_id
                   JOIN installations i ON i.uuid=o.installation_uuid
                   WHERE i.status NOT IN ('quarantined','deleted') AND (
                       o.state='COMMITTED' OR (
                           o.state='CLEANUP_DONE' AND EXISTS (
                               SELECT 1 FROM history_stage s WHERE s.operation_id=o.operation_id
                           )
                       )
                   ) ORDER BY o.target_generation"""
            ).fetchall()
            deletions = db.execute(
                """SELECT d.operation_id FROM operations d
                   JOIN installations i ON i.published_operation=d.operation_id
                   WHERE i.status='deleted' AND d.kind='delete' AND d.state='COMMITTED'
                   AND NOT EXISTS (SELECT 1 FROM history_deletions p WHERE p.operation_id=d.operation_id)
                   AND EXISTS (SELECT 1 FROM history_transitions t JOIN operations o
                               ON t.operation_id=o.operation_id WHERE o.installation_uuid=i.uuid)"""
            ).fetchall()
        for operation in pending:
            self.cleanup(operation["operation_id"])
        for operation in deletions:
            self._purge_managed_deletion(operation["operation_id"])
