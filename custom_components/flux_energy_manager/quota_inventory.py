"""Durable quota evidence, independent of meter history and its deletion authority."""

from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile

from .identity_catalog import Catalog
from .identity_models import CatalogError, new_id

DIRECTORY = "flux_consumer_inventory"
WITNESS = ".flux_consumer_inventory"
SCHEMA = """
CREATE TABLE inventory (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    installation TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK(generation>=0),
    predecessor TEXT,
    payload TEXT NOT NULL,
    digest TEXT NOT NULL,
    pending TEXT
);
"""


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def fingerprint(value):
    return sha256(encode(value).encode()).hexdigest()


def _sync_directory(path):
    if hasattr(os, "O_DIRECTORY"):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class InventoryCatalog(Catalog):
    """Reuse the D1 connection, integrity, transaction and sync contracts.

    Meter aliases and their history tombstones describe a different authority.
    Keep the licence schema and its independent checkpoint outside their database.
    """

    schema = 1
    ddl = SCHEMA

    def __init__(self, storage, witness):
        self.directory = Path(storage) / DIRECTORY
        self.path = self.directory / "inventory.sqlite"
        self.witness = Path(witness)

    def is_unprovisioned(self):
        for path in (self.directory, self.witness):
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            return False
        return True

    def establish(self, rows):
        if not self.is_unprovisioned():
            raise CatalogError("existing or incomplete inventory")
        self.directory.mkdir(exist_ok=False)
        _sync_directory(self.directory.parent)
        installation = new_id()
        head = self._head(installation, 0, rows)
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            self._configure(db)
            db.executescript(f"BEGIN IMMEDIATE;{self.ddl}PRAGMA user_version={self.schema};")
            db.execute("INSERT INTO inventory VALUES (1, ?, 0, NULL, ?, ?, NULL)",
                       (installation, encode(rows), head["digest"]))
            db.execute("COMMIT")
        _sync_directory(self.directory)
        self._write_witness(head)
        return head

    @staticmethod
    def _head(installation, generation, rows):
        return {"installation": installation, "generation": generation,
                "digest": fingerprint([installation, generation, rows])}

    def _write_witness(self, head):
        name = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.witness.parent,
                                    prefix=self.witness.name + ".", delete=False) as handle:
                name = handle.name
                handle.write(encode(head))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(name, self.witness)
            _sync_directory(self.witness.parent)
        finally:
            if name is not None:
                Path(name).unlink(missing_ok=True)

    def _read_witness(self):
        return json.loads(self.witness.read_text(encoding="utf-8"))

    def _read(self, db):
        record = db.execute("SELECT * FROM inventory WHERE singleton=1").fetchone()
        if record is None:
            raise CatalogError("missing inventory root")
        rows = json.loads(record["payload"])
        if not isinstance(rows, dict) or any(
            not isinstance(row, dict) or set(row) != {"removed", "evidence"}
            or type(row["removed"]) is not bool or not isinstance(row["evidence"], dict)
            or set(row["evidence"]) != {"receipt", "profiles"}
            or not isinstance(row["evidence"]["profiles"], dict)
            or any(not isinstance(item, list) or len(item) != 2 or not isinstance(item[0], str)
                   or (item[1] is not None and (not isinstance(item[1], str) or not item[1]))
                   for item in row["evidence"]["profiles"].values())
            for row in rows.values()
        ):
            raise CatalogError("invalid inventory rows")
        head = self._head(record["installation"], record["generation"], rows)
        if head["digest"] != record["digest"]:
            raise CatalogError("inventory digest mismatch")
        witness = self._read_witness()
        if witness != head:
            # One committed transition may have reached SQLite before fsync of
            # the witness. Never accept a database older than its witness.
            previous = {"installation": record["installation"], "generation": record["generation"] - 1,
                        "digest": record["predecessor"]}
            if witness != previous or record["pending"] is not None:
                raise CatalogError("inventory checkpoint mismatch")
            self._write_witness(head)
        pending = json.loads(record["pending"]) if record["pending"] is not None else None
        if pending is not None:
            if (not isinstance(pending, dict) or set(pending) != {"alias", "before", "after", "digest"}
                    or not isinstance(pending["alias"], str) or not isinstance(pending["after"], dict)
                    or fingerprint([head, pending["alias"], pending["before"], pending["after"]])
                    != pending["digest"]):
                raise CatalogError("invalid pending inventory transition")
        return head, rows, pending

    def _commit(self, db, head, rows):
        successor = self._head(head["installation"], head["generation"] + 1, rows)
        db.execute("""UPDATE inventory SET generation=?, predecessor=?, payload=?, digest=?, pending=NULL
                      WHERE singleton=1""", (successor["generation"], head["digest"], encode(rows), successor["digest"]))
        return successor

    def reconcile(self, observed):
        """Settle a staged write only against its exact HA before or after image."""
        successor = None
        with self.transaction() as db:
            head, rows, pending = self._read(db)
            if pending is not None:
                alias = pending["alias"]
                actual = observed.get(alias)
                if actual == pending["after"]["evidence"]:
                    rows[alias] = pending["after"]
                    successor = self._commit(db, head, rows)
                    pending = None
                elif actual == pending["before"]:
                    # The installation lock proves no writer still holds this
                    # intent. No other admission used this uncommitted transition.
                    db.execute("UPDATE inventory SET pending=NULL WHERE singleton=1")
                    pending = None
            if pending is None and successor is None:
                # A manifest-backed reappearance keeps the old identity and
                # consumes capacity again. Record it before exposing capacity.
                restored = {alias: {"removed": False, "evidence": row["evidence"]}
                            for alias, row in rows.items() if row["removed"]
                            and observed.get(alias) == row["evidence"]}
                if restored:
                    rows.update(restored)
                    successor = self._commit(db, head, rows)
        if successor is not None:
            self._write_witness(successor)
        return successor or head, rows, pending

    def stage(self, head, alias, before, after):
        with self.transaction() as db:
            current, rows, pending = self._read(db)
            record = rows.get(alias)
            if (head != current or pending is not None or
                    record is not None and (record["removed"] or record["evidence"] != before)):
                raise CatalogError("inventory changed before staging")
            target = {"removed": False, "evidence": after}
            data = {"alias": alias, "before": before, "after": target,
                    "digest": fingerprint([head, alias, before, target])}
            db.execute("UPDATE inventory SET pending=? WHERE singleton=1", (encode(data),))

    def retire(self, head, alias, evidence):
        """Accept only an explicit HA removal with exactly the recorded entry."""
        with self.transaction() as db:
            current, rows, pending = self._read(db)
            row = rows.get(alias)
            if current != head or pending is not None or row is None or row["evidence"] != evidence:
                raise CatalogError("entry removal has no verified inventory")
            if row["removed"]:
                return
            rows[alias] = {"removed": True, "evidence": evidence}
            successor = self._commit(db, head, rows)
        self._write_witness(successor)
