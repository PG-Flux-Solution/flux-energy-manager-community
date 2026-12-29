"""Recover isolated catalogue operations under SQLite's cross-process write lock."""
from .identity_models import CatalogError, now, checked_digest, uuid4_text
from datetime import datetime
from .identity_catalog import SCHEMA, operation_lock


def _check_authority(catalog, db, row, *, repair_marker=True):
    uid, gen = row['uuid'], row['generation']
    uuid4_text(uid)
    checked_digest(row['initial_alias'])
    initial_binding = checked_digest(row['initial_binding'])
    aliases = db.execute('SELECT * FROM aliases WHERE installation_uuid=?', (uid,)).fetchall()
    tombs = db.execute('SELECT * FROM tombstones WHERE installation_uuid=?', (uid,)).fetchall()
    active = [a for a in aliases if a['status'] == 'active']
    for a in aliases:
        checked_digest(a['alias'])
        if checked_digest(a['binding_digest']) != initial_binding:
            raise CatalogError('initial binding mismatch')
        if a['generation'] > gen:
            raise CatalogError('future alias')
    history = db.execute("SELECT * FROM operations WHERE installation_uuid=? AND state IN ('COMMITTED','CLEANUP_DONE') ORDER BY target_generation", (uid,)).fetchall()
    if gen == 0:
        if (row['published_operation'] is not None or row['manifest_digest'] is not None
                or row['status'] != 'active' or tombs or len(aliases) != 1
                or len(active) != 1 or active[0]['alias'] != row['initial_alias'] or history):
            raise CatalogError('invalid initial authority')
        return
    op = catalog._operation(db, row['published_operation'])
    if (op['installation_uuid'] != uid or op['target_generation'] != gen
            or op['state'] not in ('STAGED', 'COMMITTED', 'CLEANUP_DONE')):
        raise CatalogError('ambiguous authority')
    uuid4_text(op['operation_id'])
    checked_digest(op['manifest_digest'])
    if checked_digest(op['binding_digest']) != initial_binding:
        raise CatalogError('publication binding mismatch')
    checked_digest(op['alias'])
    prior = [h for h in history if h['operation_id'] != op['operation_id']]
    if [h['target_generation'] for h in prior] != list(range(1, gen)) or any(h['kind'] != 'publish' or h['binding_digest'] != initial_binding for h in prior):
        raise CatalogError('invalid publication history')
    if row['status'] == 'deleted':
        expected = {op['alias'], row['initial_alias']}
        expected.update(a[0] for a in db.execute(
            "SELECT alias FROM operations WHERE installation_uuid=? AND kind='publish' AND state IN ('COMMITTED','CLEANUP_DONE')", (uid,)))
        # Every historical alias is retained in the delete transaction's tombstones.
        if (op['kind'] != 'delete' or aliases or row['manifest_digest'] is not None
                or expected != {t['alias_digest'] for t in tombs}
                or not tombs or not catalog._valid_deletion_authority(db, op)):
            raise CatalogError('invalid deletion authority')
        for t in tombs:
            checked_digest(t['alias_digest'])
            try:
                if datetime.fromisoformat(t['deleted_at']).utcoffset() is None:
                    raise ValueError
            except (TypeError, ValueError) as exc:
                raise CatalogError('invalid tombstone timestamp') from exc
            if (t['operation_id'] != op['operation_id'] or t['generation'] != gen
                    or t['schema_version'] != SCHEMA or t['deletion_status'] != 'COMMITTED'):
                raise CatalogError('invalid tombstone')
    else:
        transition = None
        if catalog.schema != SCHEMA:
            transition = db.execute(
                'SELECT * FROM history_transitions WHERE operation_id=?', (op['operation_id'],)
            ).fetchone()
        detached = transition is not None and transition['action'] == 'detach'
        current = [a for a in aliases if a['alias'] == op['alias'] and a['generation'] == gen]
        if (row['status'] != ('detached' if detached else 'active') or op['kind'] != 'publish' or tombs
                or row['manifest_digest'] != op['manifest_digest'] or len(active) != (0 if detached else 1)
                or len(current) != 1 or current[0]['status'] != row['status']
                or any(a['binding_digest'] != op['binding_digest'] for a in aliases)
                or {a['alias'] for a in aliases} != ({row['initial_alias'], op['alias']} | {h['alias'] for h in prior})):
            raise CatalogError('manifest or alias mismatch')
        catalog.verify_stage(db, op)
        if transition is not None:
            catalog._read_live(db, uid, gen)
    if op['state'] == 'STAGED' and repair_marker:
        db.execute("UPDATE operations SET state='COMMITTED' WHERE operation_id=?", (op['operation_id'],))


def recover(catalog):
    quarantined = []
    with catalog.transaction() as db:
        for row in db.execute('SELECT * FROM installations').fetchall():
            try:
                if row['status'] == 'quarantined':
                    raise CatalogError('already quarantined')
                _check_authority(catalog, db, row)
            except CatalogError:
                if row['status'] != 'quarantined':
                    db.execute("UPDATE installations SET status='quarantined',updated_at=? WHERE uuid=?", (now(), row['uuid']))
                quarantined.append(row['uuid'])
        for op in db.execute("SELECT * FROM operations WHERE state IN ('PREPARED','STAGED')").fetchall():
            if op['installation_uuid'] in quarantined:
                continue
            lock = operation_lock(catalog.directory, op['operation_id'])
            if lock is None:
                continue  # live owner; do not abort between transactions
            with lock:
                if catalog.schema != SCHEMA:
                    db.execute('DELETE FROM history_stage WHERE operation_id=?', (op['operation_id'],))
                if catalog.schema >= 3:
                    db.execute('DELETE FROM history_deletions WHERE operation_id=?', (op['operation_id'],))
                db.execute('DELETE FROM staged WHERE operation_id=?', (op['operation_id'],))
                db.execute("UPDATE operations SET state='ABORTED' WHERE operation_id=?", (op['operation_id'],))
    return tuple(quarantined)
