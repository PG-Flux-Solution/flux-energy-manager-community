"""Prospective ownership and restartable deletion for managed store pairs."""

from datetime import datetime, timezone

from .approval_journal import JournalError, SQLiteDispatchJournal, dispatch_receipt
from .history_storage import decode, encode, sync_directory
from .identity_models import CatalogError, alias_digest, checked_digest, digest, new_id, uuid4_text
from .identity_recovery import _check_authority
from .precision_storage import PrecisionStorageError, PrecisionStore


def _physical_refs(proof):
    try:
        records = decode(proof, digest(proof))
        identifiers, = (record[5] for record in records if record[0] == "import")
        refs = sorted({digest(encode(pair)) for pair in identifiers
                       if isinstance(pair, list) and len(pair) == 2 and all(isinstance(part, str) and part for part in pair)})
        if refs and len(refs) == len(identifiers):
            return refs
    except (ValueError, TypeError, IndexError):
        pass
    raise CatalogError("missing verified physical meter identifiers")


def binding_evidence(store_id, entry, proof, *, meter, target_id, safety_meter_id, binding_ref):
    """Build evidence from the verified writer binding before its first write."""
    if any(not isinstance(value, str) or not value for value in (target_id, safety_meter_id)):
        raise CatalogError("missing physical safety identity")
    receipt = dispatch_receipt("", target_id, safety_meter_id, None, binding_ref=binding_ref)
    evidence = {
        "version": 1, "store": store_id, "proof": digest(proof),
        "physical": _physical_refs(proof), "partition": [meter, entry], "safety": [receipt.target_ref, receipt.meter_ref, receipt.binding_ref],
    }
    validate_evidence(evidence, entry, digest(proof))
    return evidence


def native_binding_evidence(store_id, entry, proof, meter, targets):
    """Use the same physical hashes as the HA approval journal, including meter-only scope."""
    meter_ref = dispatch_receipt("", meter, meter, None).meter_ref
    references = {(None, meter_ref, None)}
    for target, binding in targets:
        receipt = dispatch_receipt("", target, meter, None, binding_ref=binding)
        references.add((receipt.target_ref, receipt.meter_ref, receipt.binding_ref))
    result = {
        "version": 2, "store": store_id, "proof": digest(proof), "physical": _physical_refs(proof),
        "partition": [meter, entry], "safety": [list(ref) for ref in sorted(references, key=encode)],
    }
    validate_evidence(result, entry, digest(proof))
    return result


def _safety_refs(evidence):
    return [evidence["safety"]] if evidence["version"] == 1 else evidence["safety"]


def _safety_meter(evidence):
    return _safety_refs(evidence)[0][1]


def validate_evidence(evidence, entry, binding):
    if (not isinstance(evidence, dict)
            or set(evidence) != {"version", "store", "proof", "physical", "partition", "safety"}
            or evidence["version"] not in (1, 2) or evidence["proof"] != binding):
        raise CatalogError("unverified binding evidence")
    uuid4_text(evidence["store"])
    partition, safety = evidence["partition"], _safety_refs(evidence)
    if (not isinstance(partition, list) or len(partition) != 2 or partition[1] != entry
            or any(not isinstance(value, str) or not value for value in partition)
            or not isinstance(safety, list) or not safety):
        raise CatalogError("incomplete binding evidence")
    physical = evidence["physical"]
    if not isinstance(physical, list) or not physical:
        raise CatalogError("missing physical ownership reference")
    for value in physical:
        checked_digest(value)
    for ref in safety:
        if not isinstance(ref, list) or len(ref) != 3:
            raise CatalogError("invalid safety reference")
        if evidence["version"] == 2 and ref[0] is None and ref[2] is None:
            checked_digest(ref[1])
        else:
            for value in ref:
                checked_digest(value)
    if evidence["version"] == 2:
        expected_meter = dispatch_receipt("", partition[0], partition[0], None).meter_ref
        if [None, expected_meter, None] not in safety or any(ref[1] != expected_meter for ref in safety):
            raise CatalogError("unverified native safety meter")
    if physical != sorted(set(physical)):
        raise CatalogError("ambiguous physical ownership reference")


class ManagedHistoryStores:
    """Trusted adapter for a private precision namespace and its safety authority.

    Enrolment is an internal writer admission operation. These stores must be
    provisioned before capture/dispatch and must never serve unmanaged writers.
    """

    def __init__(self, catalogue, precision, journal, store_id):
        self.catalogue = catalogue
        self.precision = precision
        self.journal = journal
        self.store_id = uuid4_text(store_id)

    def provision(self):
        with self.catalogue._operation_mutex, self.catalogue._runtime_mutex:
            with self.journal.history_fence_guard(self.store_id, (), self._now(), provision=True):
                with self.precision.ownership_transaction(self.store_id, provision=True):
                    with self.catalogue.transaction() as db:
                        if db.execute("SELECT 1 FROM history_managed_store").fetchone():
                            raise CatalogError("managed store already registered")
                        db.execute("INSERT INTO history_managed_store VALUES (1,?)", (self.store_id,))

    def verify_registration(self):
        with self.catalogue.connection() as db:
            if not db.execute("SELECT 1 FROM history_managed_store WHERE store_id=?", (self.store_id,)).fetchone():
                raise CatalogError("managed store has no catalogue authority")

    @staticmethod
    def _now():
        return datetime.now(timezone.utc)

    def _epochs(self, db, identity):
        epochs = self.catalogue._validated_tariff_epochs(db, identity, allow_empty=True, allow_deleted=True)
        evidence, incomplete = [], False
        for row, manifest in epochs:
            item = manifest.get("ownership")
            if item is None:
                incomplete = True
                continue
            validate_evidence(item, row["entry_id"], row["binding_digest"])
            evidence.append(item)
        return evidence, incomplete

    def _owners(self, db, identity):
        for row in db.execute(
            """SELECT uuid, status FROM installations i WHERE status IN ('active','detached','quarantined')
               OR EXISTS (SELECT 1 FROM history_deletions p WHERE p.operation_id=i.published_operation
                          AND p.state!='purged')"""
        ):
            if row["uuid"] != identity:
                epochs, _ = self._epochs(db, row["uuid"])
                for item in epochs:
                    if item["store"] == self.store_id:
                        yield row, item

    def initialize(self, identity, entry, proof, objects, evidence):
        self._publish_epoch(identity, 0, entry, entry, proof, "initialize", objects, evidence)

    def restore(self, source, entry, proof, identity, generation, manifest, evidence):
        row, expected, objects = self.catalogue.preview_restore(source, entry, proof)
        if (row["uuid"], row["generation"], expected) != (identity, generation, manifest):
            raise CatalogError("restore authority changed")
        return self._publish_epoch(identity, generation, source, entry, proof, "restore", objects, evidence)

    def _publish_epoch(self, identity, generation, source, entry, proof, action, objects, evidence):
        self.verify_registration()
        validate_evidence(evidence, entry, digest(proof))
        if evidence["store"] != self.store_id or evidence["physical"] != _physical_refs(proof):
            raise CatalogError("ownership does not match the verified writer binding")
        meter, _ = evidence["partition"]
        with self.catalogue._operation_mutex, self.catalogue._runtime_mutex:
            with self.catalogue.connection() as db:
                own, incomplete = self._epochs(db, identity)
            references = _safety_refs(evidence)
            old_references = [ref for epoch in own for ref in _safety_refs(epoch)]
            changed = not own or _safety_refs(own[-1]) != references
            require_clear = action == "restore" and (incomplete or changed)
            try:
                with self.journal.history_fence_guard(
                    self.store_id, [*old_references, *references], self._now(), require_clear=require_clear,
                ):
                    with self.precision.ownership_transaction(self.store_id) as store:
                        with self.catalogue.connection() as db:
                            owners = [(row, item) for row, item in self._owners(db, identity)
                                      if item["partition"][0] == meter or set(item["physical"]) & set(evidence["physical"])]
                        if any(item["partition"][0] != meter or not set(item["physical"]) & set(evidence["physical"])
                               for _, item in owners):
                            raise CatalogError("physical ownership does not match the precision meter")
                        if any(row["status"] not in ("active", "detached") for row, _ in owners):
                            raise CatalogError("meter ownership unresolved")
                        if any(_safety_meter(item) != _safety_meter(evidence) for _, item in owners):
                            raise CatalogError("shared meter safety identity disagrees")
                        if any(item["partition"] == evidence["partition"] for _, item in owners):
                            raise CatalogError("tariff partition already owned")
                        if store.execute("SELECT 1 FROM precision_tariffs WHERE meter=? AND entry_id=?",
                                         evidence["partition"]).fetchone():
                            raise CatalogError("existing tariff partition has no prospective authority")
                        if not owners and not any(item["store"] == self.store_id and item["partition"][0] == meter
                                                  for item in own) and self.precision.meter_exists(store, meter):
                            raise CatalogError("existing meter history has no prospective authority")
                        return self.catalogue.publish_history(
                            identity, generation, source, entry, digest(proof), action, objects, ownership=evidence,
                        )
            except (JournalError, PrecisionStorageError) as exc:
                raise CatalogError("ownership admission blocked") from exc

    def verify_native_writer(self, identity, generation, entry, evidence):
        self.catalogue.read_history(identity, generation, entry)
        with self.catalogue.connection() as db:
            epochs, _ = self._epochs(db, identity)
            if not epochs or epochs[-1] != evidence or evidence["version"] != 2:
                raise CatalogError("native writer binding has no published ownership evidence")

    def write(self, identity, generation, entry, method, *args, **kwargs):
        self.verify_registration()
        with self.catalogue._runtime_mutex:
            self.catalogue.read_history(identity, generation, entry)
            with self.catalogue.connection() as db:
                epochs, _ = self._epochs(db, identity)
            if not epochs or epochs[-1]["store"] != self.store_id or epochs[-1]["partition"][1] != entry:
                raise CatalogError("precision writer has no ownership evidence")
            meter = epochs[-1]["partition"][0]
            if method == "record_tariff":
                return self.precision.record_tariff(meter, entry, *args, ownership_store=self.store_id, **kwargs)
            if method == "commit":
                binding = {"meter": meter, "safety_meter_ref": _safety_meter(epochs[-1])}
                return self.precision.commit(meter, binding, *args, ownership_store=self.store_id, **kwargs)
            raise CatalogError("unknown managed precision writer")

    def _plan(self, db, entry):
        match = db.execute("SELECT * FROM aliases WHERE alias=?", (alias_digest(entry),)).fetchone()
        if match is None:
            raise CatalogError("deletion alias unavailable")
        identity = match["installation_uuid"]
        row = self.catalogue._installation(db, identity)
        if row["status"] != "detached":
            raise CatalogError("detach and drain history before requesting deletion")
        scope = self._deletion_scope(db, identity)
        objects = self.catalogue._read_live(db, identity, row["generation"])
        return {
            "version": 1, "store": self.store_id, "uuid": identity, "generation": row["generation"],
            "alias": match["alias"], "binding": match["binding_digest"],
            "roles": {role: revision for role, (revision, _) in objects.items()},
            **scope,
        }

    def _deletion_scope(self, db, identity):
        epochs, incomplete = self._epochs(db, identity)
        if incomplete or not epochs or any(item["store"] != self.store_id for item in epochs):
            raise CatalogError("historical deletion provenance incomplete")
        tariffs = {tuple(item["partition"]) for item in epochs}
        meters = {item[0] for item in tariffs}
        physical = {ref for item in epochs for ref in item["physical"]}
        for owner in db.execute(
            """SELECT i.uuid, b.proof, b.digest FROM installations i
               JOIN history_bindings b ON b.installation_uuid=i.uuid
               WHERE i.uuid!=? AND i.status IN ('active','detached','quarantined')""",
            (identity,),
        ):
            # A matching current proof identifies a possible owner. It does
            # not establish that owner's historical precision or safety scope.
            if digest(owner["proof"]) != owner["digest"]:
                raise CatalogError("invalid physical binding evidence")
            try:
                references = _physical_refs(owner["proof"])
            except CatalogError:
                continue
            if physical.intersection(references) and self._epochs(db, owner["uuid"])[1]:
                raise CatalogError("shared physical ownership has incomplete provenance")
        shared = set()
        for owner, item in self._owners(db, identity):
            meter = item["partition"][0]
            if meter not in meters:
                continue
            if owner["status"] not in ("active", "detached") or tuple(item["partition"]) in tariffs:
                raise CatalogError("meter ownership unresolved")
            shared.add(meter)
        return {
            "meters": sorted(meters - shared), "shared": sorted(shared),
            "tariffs": sorted(map(list, tariffs)),
            "safety": sorted({tuple(ref) for item in epochs for ref in _safety_refs(item)}, key=encode),
            "require_clear_journal": any(item["version"] == 2 for item in epochs),
        }

    def preview(self, entry):
        self.verify_registration()
        with self.catalogue.connection() as db:
            db.execute("BEGIN")
            plan = self._plan(db, entry)
        try:
            with self.journal.history_fence_guard(
                self.store_id, plan["safety"], self._now(), require_clear=plan["require_clear_journal"],
            ):
                with self.precision.ownership_transaction(self.store_id) as store:
                    self.precision.verify_history_scope(store, plan["meters"], plan["tariffs"])
                    return plan
        except (JournalError, PrecisionStorageError) as exc:
            raise CatalogError("deletion authority unavailable") from exc

    def commit(self, entry, manifest, consume, authorized):
        """Check evidence and fences at the sole publication point."""
        self.verify_registration()
        with self.catalogue._operation_mutex, self.catalogue._runtime_mutex:
            return self._commit(entry, manifest, consume, authorized)

    def _commit(self, entry, manifest, consume, authorized):
        try:
            with self.journal.history_fence_guard(
                self.store_id, manifest["safety"], self._now(), require_clear=manifest.get("require_clear_journal", False),
            ):
                with self.precision.ownership_transaction(self.store_id) as store:
                    self.precision.verify_history_scope(store, manifest["meters"], manifest["tariffs"])
                    with self.catalogue.connection() as db:
                        if encode(self._plan(db, entry)) != encode(manifest):
                            raise CatalogError("deletion manifest changed")
                    consume()
                    payload = encode(manifest)
                    operation = self.catalogue.prepare(
                        manifest["uuid"], manifest["generation"], entry, manifest["binding"],
                        digest(payload), kind="delete",
                    )
                    try:
                        with self.catalogue.transaction() as db:
                            db.execute("INSERT INTO history_deletions VALUES (?,?,?,'pending')",
                                       (operation, payload, self.store_id))
                        self.catalogue.stage(operation, payload)
                        if not authorized():
                            raise CatalogError("administrator no longer active")
                        self.catalogue.publish(operation)
                    finally:
                        lock = self.catalogue._owned.pop(operation, None)
                        if lock is not None:
                            lock.close()
        except (JournalError, PrecisionStorageError) as exc:
            raise CatalogError("deletion handoff blocked") from exc
        return operation

    def resume(self):
        self.verify_registration()
        with self.catalogue._operation_mutex, self.catalogue._runtime_mutex:
            with self.catalogue.connection() as db:
                pending = db.execute(
                    """SELECT o.*, p.manifest, p.state AS cleanup_state FROM history_deletions p
                       JOIN operations o USING(operation_id) JOIN installations i
                         ON i.published_operation=o.operation_id
                       WHERE p.store_id=? AND p.state!='purged' AND i.status='deleted'""",
                    (self.store_id,),
                ).fetchall()
            for operation in pending:
                try:
                    self._resume_one(operation)
                except (JournalError, PrecisionStorageError, CatalogError):
                    # Status remains pending. Retry on startup or status request.
                    continue

    def _resume_one(self, op):
        operation = op["operation_id"]
        manifest = decode(op["manifest"], op["manifest_digest"])
        with self.catalogue.connection() as db:
            db.execute("BEGIN")
            scope = self._deletion_scope(db, op["installation_uuid"])
            confirmed = {key: manifest.get(key, False) for key in scope}
            if encode(scope) != encode(confirmed):
                raise CatalogError("committed deletion scope no longer verified")
        if op["state"] == "STAGED":
            self.catalogue._mark_committed(operation)
        with self.journal.history_fence_guard(
            self.store_id, manifest["safety"], self._now(), require_clear=manifest.get("require_clear_journal", False),
        ):
            with self.precision.ownership_transaction(self.store_id) as store:
                self.precision.remove_history_objects(store, manifest["meters"], manifest["tariffs"])
            if op["cleanup_state"] == "pending":
                with self.catalogue.transaction() as db:
                    db.execute("UPDATE history_deletions SET state='precision_done' WHERE operation_id=?", (operation,))
            self.catalogue._purge_managed_deletion(operation)

    def status(self, entry):
        self.verify_registration()
        with self.catalogue.connection() as db:
            db.execute("BEGIN")
            row = db.execute(
                """SELECT p.state, o.installation_uuid, o.target_generation FROM tombstones t
                   JOIN history_deletions p USING(operation_id) JOIN operations o USING(operation_id)
                   WHERE t.alias_digest=? AND p.store_id=?""", (alias_digest(entry), self.store_id),
            ).fetchone()
            if row is None:
                raise CatalogError("no managed deletion")
            installation = self.catalogue._installation(db, row["installation_uuid"])
            _check_authority(self.catalogue, db, installation, repair_marker=False)
            if installation["status"] != "deleted":
                raise CatalogError("deletion authority unavailable")
            return {
                "status": "PURGED" if row["state"] == "purged" else "deletion_pending",
                "uuid": row["installation_uuid"], "generation": row["target_generation"],
            }

def open_ha_history_stores(catalogue, root):
    """Use the regular HA store paths only after clean prospective provisioning."""
    precision_path = root / "flux_precision_quarter.sqlite"
    journal_path = root / "flux_approvals.sqlite"
    with catalogue.connection() as db:
        registered = db.execute("SELECT store_id FROM history_managed_store").fetchone()
    if registered is None and any(
        next(root.glob(path.name + "*"), None) is not None for path in (precision_path, journal_path)
    ):
        return None
    store_id = registered["store_id"] if registered else new_id()
    try:
        if registered is None:
            try:
                sync_directory(root)
            except (OSError, AttributeError) as exc:
                raise CatalogError("HA history store directory sync unavailable") from exc
            adapter = ManagedHistoryStores(
                catalogue, PrecisionStore(precision_path), SQLiteDispatchJournal(journal_path), store_id,
            )
            adapter.provision()
            sync_directory(root)
        journal = SQLiteDispatchJournal.open_existing(journal_path, store_id=store_id)
        adapter = ManagedHistoryStores(catalogue, PrecisionStore(precision_path), journal, store_id)
        with journal.history_fence_guard(store_id, (), adapter._now()):
            with adapter.precision.ownership_transaction(store_id):
                pass
        return adapter
    except (JournalError, PrecisionStorageError, OSError) as exc:
        raise CatalogError("registered HA history stores unavailable") from exc
