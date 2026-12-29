"""Synchronous, isolated SQLite catalogue. Call from an executor, not HA's loop.

Only synthetic payloads are staged here. External store durability and HA identity
proof are deliberately outside this module's contract.
"""
from contextlib import contextmanager, closing
from pathlib import Path
import sqlite3
import os
import errno
from threading import RLock
from functools import wraps
from .identity_models import CatalogError, new_id, uuid4_text, digest, alias_digest, checked_digest, now

NAME = 'flux_identity_catalog.sqlite'
SCHEMA = 1
DDL = '''
CREATE TABLE installations(uuid TEXT PRIMARY KEY, generation INTEGER NOT NULL CHECK(generation>=0),
 status TEXT NOT NULL CHECK(status IN ('active','detached','quarantined','deleted')),
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, manifest_digest TEXT, published_operation TEXT, initial_alias TEXT NOT NULL, initial_binding TEXT NOT NULL);
CREATE TABLE aliases(alias TEXT PRIMARY KEY, installation_uuid TEXT NOT NULL REFERENCES installations(uuid),
 binding_digest TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('active','detached')),
 generation INTEGER NOT NULL CHECK(generation>=0));
CREATE UNIQUE INDEX one_active ON aliases(installation_uuid) WHERE status='active';
CREATE TABLE operations(operation_id TEXT PRIMARY KEY, installation_uuid TEXT NOT NULL REFERENCES installations(uuid),
 expected_generation INTEGER NOT NULL CHECK(expected_generation>=0), target_generation INTEGER NOT NULL CHECK(target_generation=expected_generation+1),
 manifest_digest TEXT NOT NULL, alias TEXT NOT NULL, binding_digest TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('publish','delete')), state TEXT NOT NULL CHECK(state IN ('PREPARED','STAGED','COMMITTED','CLEANUP_DONE','ABORTED')));
CREATE TABLE staged(operation_id TEXT PRIMARY KEY REFERENCES operations(operation_id), payload BLOB NOT NULL);
CREATE TABLE tombstones(installation_uuid TEXT NOT NULL REFERENCES installations(uuid), operation_id TEXT NOT NULL REFERENCES operations(operation_id),
 generation INTEGER NOT NULL, alias_digest TEXT NOT NULL UNIQUE, deletion_status TEXT NOT NULL CHECK(deletion_status='COMMITTED'),
 deleted_at TEXT NOT NULL, schema_version INTEGER NOT NULL, PRIMARY KEY(installation_uuid,alias_digest));
'''


def operation_lock(directory, operation):
    """Nonblocking OS lock; never unlink lock files (inode replacement race).

    Return None only for contention. Process death releases the OS lock.
    Lock files contain no identity or measurement data.
    """
    return file_lock(directory / ('.operation-' + uuid4_text(operation) + '.lock'))


def file_lock(path):
    try:
        handle = open(path, 'a+b', buffering=0)
        try:
            if os.name == 'nt':
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            elif os.name == 'posix':
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                raise CatalogError('unsupported operation locking platform')
        except OSError as exc:
            handle.close()
            if exc.errno in (errno.EACCES, errno.EAGAIN) or getattr(exc, 'winerror', None) == 33:
                return None
            raise
        except BaseException:
            handle.close()
            raise
        return handle
    except OSError as exc:
        raise CatalogError('operation lock unavailable') from exc


def serialized(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with self._operation_mutex:
            return method(self, *args, **kwargs)
    return call


class Catalog:
    schema = SCHEMA
    ddl = DDL

    def __init__(self, directory):
        self.directory = Path(directory)
        self.path = self.directory / NAME
        self._operation_mutex = RLock()
        self._owned = {}
        from .identity_recovery import recover
        recover(self)

    @classmethod
    def provision(cls, directory):
        """Explicit first use only: exclusive directory is the provisioning marker.

        A failed provision leaves the directory in place for manual inspection.
        Never call this as a fallback to open().
        """
        directory = Path(directory)
        directory.mkdir(exist_ok=False)
        path = directory / NAME
        with closing(sqlite3.connect(path, isolation_level=None)) as db:
            cls._configure(db)
            db.executescript('BEGIN IMMEDIATE;'+cls.ddl+f'PRAGMA user_version={cls.schema}; COMMIT;')
        return cls(directory)

    @staticmethod
    def _configure(db):
        db.execute('PRAGMA busy_timeout=5000')
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA synchronous=EXTRA')
        if db.execute('PRAGMA journal_mode').fetchone()[0] != 'delete':
            raise CatalogError('unexpected journal mode')
        if db.execute('PRAGMA synchronous').fetchone()[0] != 3 or db.execute('PRAGMA foreign_keys').fetchone()[0] != 1:
            raise CatalogError('unsafe SQLite settings')

    @contextmanager
    def connection(self):
        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri()+'?mode=rw', uri=True, isolation_level=None)) as db:
                db.row_factory = sqlite3.Row
                self._configure(db)
                if db.execute('PRAGMA user_version').fetchone()[0] != self.schema:
                    raise CatalogError('unknown schema')
                yield db
        except sqlite3.Error as exc:
            raise CatalogError('SQLite operation failed; outcome must be checked') from exc

    @contextmanager
    def transaction(self):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                self._validate(db)
                yield db
                db.execute('COMMIT')
            except BaseException:
                if db.in_transaction:
                    db.execute('ROLLBACK')
                raise

    def _validate(self, db):
        """Validate schema and integrity under the same lock as recovery."""
        self.validate_schema(db, self.schema, self.ddl)

    @staticmethod
    def validate_schema(db, schema, ddl):
        if db.execute('PRAGMA user_version').fetchone()[0] != schema:
            raise CatalogError('unknown schema')
        if [r[0] for r in db.execute('PRAGMA integrity_check')] != ['ok'] or db.execute('PRAGMA foreign_key_check').fetchone():
            raise CatalogError('integrity failure')
        with closing(sqlite3.connect(':memory:')) as reference:
            reference.executescript(ddl)
            query = "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
            actual = [tuple(r) for r in db.execute(query)]
            expected = reference.execute(query).fetchall()
            if actual != expected:
                raise CatalogError('schema mismatch')

    def create(self, alias, binding, identity=None):
        identity = uuid4_text(identity or new_id())
        alias, binding = alias_digest(alias), checked_digest(binding)
        with self.transaction() as db:
            self._available(db, alias, identity)
            t = now()
            db.execute('INSERT INTO installations VALUES (?,0,\'active\',?,?,NULL,NULL,?,?)', (identity,t,t,alias,binding))
            db.execute('INSERT INTO aliases VALUES (?,?,?,\'active\',0)', (alias,identity,binding))
        return identity

    @staticmethod
    def _available(db, alias, identity):
        if db.execute("SELECT 1 FROM installations WHERE status='quarantined' AND (uuid=? OR initial_alias=? OR uuid IN (SELECT installation_uuid FROM operations WHERE alias=?))", (identity,alias,alias)).fetchone():
            raise CatalogError('quarantined identity or alias')
        if db.execute('SELECT 1 FROM tombstones WHERE alias_digest=? OR installation_uuid=?',(alias,identity)).fetchone():
            raise CatalogError('deleted identity')
        row = db.execute('SELECT installation_uuid FROM aliases WHERE alias=?',(alias,)).fetchone()
        if row and row[0] != identity:
            raise CatalogError('foreign alias')

    @staticmethod
    def _installation(db, identity):
        row = db.execute('SELECT * FROM installations WHERE uuid=?',(identity,)).fetchone()
        if row is None:
            raise CatalogError('unknown identity')
        return row

    @staticmethod
    def _operation(db, operation):
        row = db.execute('SELECT * FROM operations WHERE operation_id=?',(operation,)).fetchone()
        if row is None:
            raise CatalogError('unknown operation')
        return row

    def snapshot(self, identity):
        with self.connection() as db:
            return dict(self._installation(db,identity))

    @serialized
    def prepare(self, identity, generation, alias, binding, manifest, *, operation=None, kind='publish'):
        operation = uuid4_text(operation or new_id())
        alias, binding, manifest = alias_digest(alias), checked_digest(binding), checked_digest(manifest)
        if type(generation) is not int or generation < 0 or kind not in ('publish','delete'):
            raise CatalogError('invalid operation')
        lock = operation_lock(self.directory, operation)
        if lock is None:
            raise CatalogError('operation already owned')
        try:
            with self.transaction() as db:
                self._check(db, identity, generation, alias, binding)
                db.execute('INSERT INTO operations VALUES (?,?,?,?,?,?,?,?,\'PREPARED\')', (operation,identity,generation,generation+1,manifest,alias,binding,kind))
        except BaseException:
            lock.close()
            raise
        self._owned[operation] = lock
        return operation

    def _check(self, db, identity, generation, alias, binding):
        row = self._installation(db,identity)
        if row['status'] not in ('active','detached') or row['generation'] != generation:
            raise CatalogError('stale or unavailable identity')
        if row['published_operation'] is not None:
            current = self._operation(db, row['published_operation'])
            if current['state'] not in ('COMMITTED','CLEANUP_DONE'):
                raise CatalogError('publication marker pending; reopen for recovery')
        from .identity_recovery import _check_authority
        _check_authority(self, db, row)
        self._available(db,alias,identity)
        bindings = db.execute('SELECT DISTINCT binding_digest FROM aliases WHERE installation_uuid=?',(identity,)).fetchall()
        if not bindings or {r[0] for r in bindings} != {binding}:
            raise CatalogError('unverified binding')

    @serialized
    def stage(self, operation, payload):
        if operation not in self._owned:
            raise CatalogError('operation not owned')
        if not isinstance(payload, bytes):
            raise CatalogError('payload must be bytes')
        with self.transaction() as db:
            op = self._operation(db,operation)
            if op['state'] != 'PREPARED' or digest(payload) != op['manifest_digest']:
                raise CatalogError('invalid staging')
            if op['kind']=='delete' and not self._valid_deletion_payload(db, op, payload):
                raise CatalogError('delete payload must be empty')
            db.execute('INSERT INTO staged VALUES (?,?)',(operation,payload))
            db.execute("UPDATE operations SET state='STAGED' WHERE operation_id=?",(operation,))

    def _valid_deletion_payload(self, db, op, payload):
        return payload == b""

    def _valid_deletion_authority(self, db, op):
        return op["manifest_digest"] == digest(b"")

    @staticmethod
    def verify_stage(db, op):
        row = db.execute('SELECT payload FROM staged WHERE operation_id=?',(op['operation_id'],)).fetchone()
        if row is None or digest(row[0]) != op['manifest_digest']:
            raise CatalogError('missing or invalid manifest')

    @serialized
    def publish(self, operation):
        if operation not in self._owned:
            raise CatalogError('operation not owned')
        try:
            return self._publish(operation)
        finally:
            self._owned.pop(operation).close()

    @serialized
    def close(self):
        """Abandon pending operations; next recovery resolves their journal."""
        for lock in self._owned.values():
            lock.close()
        self._owned.clear()

    def _publish(self, operation):
        with self.transaction() as db:
            op = self._operation(db,operation)
            if op['state'] != 'STAGED':
                raise CatalogError('not staged')
            uid, gen = op['installation_uuid'], op['target_generation']
            self._check(db,uid,op['expected_generation'],op['alias'],op['binding_digest'])
            self.verify_stage(db,op)
            if op['kind']=='delete':
                aliases = {r[0] for r in db.execute('SELECT alias FROM aliases WHERE installation_uuid=?',(uid,))} | {op['alias']}
                db.executemany("INSERT INTO tombstones VALUES (?,?,?,?, 'COMMITTED',?,?)", [(uid,operation,gen,a,now(),SCHEMA) for a in aliases])
                db.execute('DELETE FROM aliases WHERE installation_uuid=?',(uid,))
                status, manifest = 'deleted', None
            else:
                db.execute("UPDATE aliases SET status='detached' WHERE installation_uuid=?",(uid,))
                db.execute("INSERT INTO aliases VALUES (?,?,?,'active',?) ON CONFLICT(alias) DO UPDATE SET status='active',generation=excluded.generation",(op['alias'],uid,op['binding_digest'],gen))
                status, manifest = 'active', op['manifest_digest']
            changed = db.execute(
                'UPDATE installations SET generation=?,status=?,manifest_digest=?,published_operation=?,updated_at=? '
                'WHERE uuid=? AND generation=?',
                (gen,status,manifest,operation,now(),uid,op['expected_generation']),
            )
            if changed.rowcount != 1:
                raise CatalogError('stale generation at publication')
            self._before_publication(db, op)
        self._mark_committed(operation)
        return gen

    def _before_publication(self, db, op):
        """Test seam inside the actual publication transaction."""

    def _mark_committed(self, operation):
        with self.transaction() as db:
            op = self._operation(db, operation)
            row = self._installation(db, op['installation_uuid'])
            if row['status'] == 'quarantined' or row['published_operation'] != operation or row['generation'] != op['target_generation']:
                raise CatalogError('publication authority changed')
            if op['state'] == 'STAGED':
                db.execute("UPDATE operations SET state='COMMITTED' WHERE operation_id=?", (operation,))
            elif op['state'] not in ('COMMITTED', 'CLEANUP_DONE'):
                raise CatalogError('invalid journal marker')

    def cleanup(self, operation):
        """Only mark catalogue cleanup; never claim physical history deletion."""
        with self.transaction() as db:
            op = self._operation(db,operation)
            if op['state']=='CLEANUP_DONE':
                return
            if op['state']!='COMMITTED':
                raise CatalogError('not committed')
            row = self._installation(db, op['installation_uuid'])
            if row['status'] == 'quarantined':
                raise CatalogError('quarantined identity')
            # Keep current publication payload; remove superseded or deletion payloads.
            db.execute("""DELETE FROM staged WHERE operation_id IN
                (SELECT operation_id FROM operations WHERE installation_uuid=?
                 AND state IN ('COMMITTED','CLEANUP_DONE','ABORTED')
                 AND (operation_id != ? OR kind='delete'))""",
                (row['uuid'], row['published_operation']))
            db.execute("UPDATE operations SET state='CLEANUP_DONE' WHERE operation_id=?",(operation,))
