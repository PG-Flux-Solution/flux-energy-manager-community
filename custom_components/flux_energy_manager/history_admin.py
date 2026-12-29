"""One-use confirmation state for authenticated history operations."""

from dataclasses import dataclass
from itertools import count
from secrets import token_urlsafe
from threading import Lock
from time import monotonic
from uuid import uuid4

from .identity_models import CatalogError


CONFIRMATION_TTL = 120


@dataclass(frozen=True)
class Confirmation:
    admin: str
    action: str
    identity: str
    entry: str
    generation: int
    manifest_digest: str
    binding_digest: str
    source: str = ""
    connection_marker: object | None = None


COPY = {
    "en": {
        "unauthorized": "Unauthorized",
        "unavailable": "History unavailable",
        "legacy_protected": "Legacy records are preserved. Historical identity evidence is required.",
        "catalogue_available": "The catalogue is available.",
        "preview": "Review the history and counter baseline before confirming.",
        "blocked": "The history operation was blocked. Review the inventory and request a new preview.",
        "published": "History assignment published. Reload the entry to use it.",
        "deletion_preview": "Review the exclusive objects before confirming deletion.",
        "deletion_new_preview": "Request a new deletion preview in the current connection and confirm it there.",
        "deletion_unconfirmed": "The deletion result could not be confirmed. Check deletion status before retrying.",
        "deletion_pending": "Deletion committed. Cleanup is pending.",
        "PURGED": "All confirmed exclusive history objects were removed.",
        "deletion_blocked": "Deletion is blocked. Legacy stores, precision data, safety locks, Recorder and backups are untouched.",
    },
    "de": {
        "unauthorized": "Nicht autorisiert",
        "unavailable": "Historie nicht verfügbar",
        "legacy_protected": "Altbestände bleiben geschützt. Ein historischer Identitätsnachweis ist erforderlich.",
        "catalogue_available": "Der Katalog ist verfügbar.",
        "preview": "Historie und Zählerbaseline vor der Bestätigung prüfen.",
        "blocked": "Der Historienvorgang wurde gesperrt. Bitte Inventar prüfen und Vorschau neu abrufen.",
        "published": "Historienzuordnung veröffentlicht. Eintrag neu laden, um sie zu verwenden.",
        "deletion_preview": "Prüfen Sie die exklusiven Objekte vor der Löschbestätigung.",
        "deletion_new_preview": "Rufen Sie in der aktuellen Verbindung eine neue Löschvorschau ab und bestätigen Sie sie dort.",
        "deletion_unconfirmed": "Das Löschergebnis konnte nicht bestätigt werden. Prüfen Sie vor einem erneuten Versuch den Löschstatus.",
        "deletion_pending": "Löschung festgeschrieben. Die Bereinigung steht noch aus.",
        "PURGED": "Alle bestätigten exklusiven Historienobjekte wurden entfernt.",
        "deletion_blocked": "Löschung gesperrt. Altbestände, Präzisionsdaten, Sicherheitssperren, Recorder und Backups bleiben erhalten.",
    },
}


async def async_prepare_history_panel(hass):
    if "frontend" not in hass.config.components or hass.data.get("flux_history_panel"):
        return
    from homeassistant.components.panel_custom import async_register_panel

    await async_register_panel(
        hass, "flux-history", "flux-approval-panel", module_url="/flux-approval-panel.js",
        sidebar_title="Flux · History", sidebar_icon="mdi:database-lock", require_admin=True,
    )
    hass.data["flux_history_panel"] = True


class Confirmations:
    def __init__(self, clock=monotonic):
        self._clock = clock
        self._lock = Lock()
        self._pending = {}
        self._reserved = set()

    def _check_capacity(self, now):
        self._pending = {
            nonce: value for nonce, value in self._pending.items()
            if 0 <= now - value[0] < CONFIRMATION_TTL
        }
        if len(self._pending) + len(self._reserved) >= 128:
            raise CatalogError("too many pending confirmations")

    def reserve(self):
        with self._lock:
            self._check_capacity(self._clock())
            marker = object()
            self._reserved.add(marker)
            return marker

    def issue(self, binding, *, active_admin):
        if not active_admin or not binding.admin:
            raise CatalogError("active administrator required")
        with self._lock:
            now = self._clock()
            if binding.connection_marker is None:
                self._check_capacity(now)
            elif binding.connection_marker in self._reserved:
                self._reserved.remove(binding.connection_marker)
            else:
                raise CatalogError("deletion preview no longer active")
            nonce = token_urlsafe(32)
            self._pending[nonce] = (now, binding)
            return nonce

    def discard(self, marker, nonce):
        with self._lock:
            self._reserved.discard(marker)
            if nonce is not None:
                self._pending.pop(nonce, None)

    def consume(self, nonce, binding, *, active_admin):
        if not active_admin or not binding.admin:
            raise CatalogError("active administrator required")
        with self._lock:
            pending = self._pending.get(nonce)
            if pending is None:
                raise CatalogError("confirmation missing")
            issued, expected = pending
            if not 0 <= self._clock() - issued < CONFIRMATION_TTL:
                del self._pending[nonce]
                raise CatalogError("confirmation expired")
            if binding != expected:
                raise CatalogError("confirmation changed")
            del self._pending[nonce]


class _DeletionPreview:
    """Track one preview against the original connection until close or cleanup."""

    def __init__(self, connection, message_id, user, confirmations, pending, reference):
        self.connection = connection
        self.message_id = message_id
        self.user = user
        self.refresh_id = connection.refresh_token_id
        self.confirmations = confirmations
        self.pending = pending
        self.reference = reference
        self.marker = confirmations.reserve()
        self.nonce = None
        self.expiry = None
        self.claimed = False
        self.closed = False
        self.on_close = self._on_close
        connection.subscriptions[message_id] = self.on_close

    @property
    def lookup_key(self):
        return self.connection, self.reference

    def matches(self, connection):
        return (
            not self.closed
            and connection is self.connection
            and connection.refresh_token_id == self.refresh_id
            and connection.subscriptions.get(self.message_id) is self.on_close
        )

    def _on_close(self):
        # HA owns removal of the subscription entry while closing/unsubscribing.
        self._invalidate()

    def _invalidate(self):
        if self.closed:
            return
        self.closed = True
        if self.expiry is not None:
            self.expiry.cancel()
        self.pending.pop(self.lookup_key, None)
        self.confirmations.discard(self.marker, self.nonce)
        self.nonce = None

    def finish(self):
        self._invalidate()
        if self.connection.subscriptions.get(self.message_id) is self.on_close:
            del self.connection.subscriptions[self.message_id]


def register_history_command(hass, runtime, authorized):
    """Expose authenticated preview and confirmation for a prepared catalogue."""
    import asyncio
    import voluptuous as vol
    from homeassistant.components import websocket_api
    from homeassistant.core import callback
    from .history_lifecycle import async_entry_proof, async_legacy_inventory
    from .identity_models import digest

    key = "flux_history_command"
    if hass.data.get(key):
        return
    confirmations = Confirmations()
    pending_deletions = {}
    preview_epoch = uuid4().hex
    preview_sequence = count(1)
    gate = asyncio.Lock()
    identifier = vol.All(str, vol.Length(min=1, max=128))

    async def delete(hass, connection, msg, preview):
        copy = COPY[msg.get("language", "en")]
        confirming = msg["action"] == "delete_confirm"
        keep_preview = False
        job = asyncio.current_task()

        def active_admin():
            return (
                not hass.is_stopping
                and job is not None and not job.cancelling()
                and preview.matches(connection)
                and authorized(hass, connection) == preview.user
            )

        try:
            async with gate:
                if not active_admin():
                    raise CatalogError("deletion context no longer active")
                alias = msg["entry_id"]
                details = await runtime.deletion_preview(alias)
                manifest = details.pop("manifest_digest", None)
                binding_digest = details.pop("binding_digest", None)
                if not active_admin():
                    raise CatalogError("deletion context no longer active")
                if manifest is None:
                    if confirming:
                        raise CatalogError("deletion confirmation unavailable")
                    result = {"status": "deletion_blocked", **details}
                else:
                    binding = Confirmation(
                        preview.user, "delete", details["uuid"], alias, details["generation"],
                        manifest, binding_digest, connection_marker=preview.marker,
                    )
                    if confirming:
                        def consume():
                            confirmations.consume(preview.nonce, binding, active_admin=active_admin())
                            pending_deletions.pop(preview.lookup_key, None)
                            preview.nonce = None
                            if preview.expiry is not None:
                                preview.expiry.cancel()

                        result = await runtime.confirm_deletion(alias, manifest, consume, active_admin)
                    else:
                        preview.nonce = confirmations.issue(binding, active_admin=active_admin())
                        pending_deletions[preview.lookup_key] = preview
                        preview.expiry = asyncio.get_running_loop().call_later(
                            CONFIRMATION_TTL, preview.finish,
                        )
                        result = {**details, "status": "deletion_preview", "preview_ref": preview.reference}
                if not active_admin():
                    raise CatalogError("deletion context no longer active")
                connection.send_result(msg["id"], {"message": copy[result["status"]], **result})
                keep_preview = not confirming and preview.nonce is not None
        except Exception:
            # Keep internal authorization state out of error responses and logs.
            connection.send_error(
                msg["id"], "history_blocked", copy["deletion_unconfirmed" if confirming else "blocked"],
            )
        finally:
            if not keep_preview:
                preview.finish()

    @websocket_api.websocket_command({
        "type": "flux_energy_manager/history",
        "action": vol.In(("inventory", "initialize", "restore", "delete_preview", "delete_confirm", "delete_status")),
        "entry_id": identifier,
        vol.Optional("source"): identifier,
        vol.Optional("nonce"): identifier,
        vol.Optional("preview_ref"): identifier,
        vol.Optional("language", default="en"): vol.In(("en", "de")),
    })
    @callback
    def command(hass, connection, msg):
        action = msg["action"]
        copy = COPY[msg.get("language", "en")]
        if action not in ("delete_preview", "delete_confirm"):
            if "preview_ref" in msg:
                connection.send_error(msg["id"], "history_blocked", copy["blocked"])
                return
            other_command(hass, connection, msg)
            return
        if not isinstance(connection, getattr(websocket_api, "ActiveConnection", ())):
            connection.send_error(msg["id"], "history_blocked", copy["blocked"])
            return
        try:
            user = authorized(hass, connection)
        except Exception:
            connection.send_error(msg["id"], "history_blocked", copy["blocked"])
            return
        if user is None:
            connection.send_error(msg["id"], "unauthorized", copy["unauthorized"])
            return
        if (
            "nonce" in msg or "source" in msg
            or ("preview_ref" in msg) != (action == "delete_confirm")
        ):
            connection.send_error(msg["id"], "history_blocked", copy["deletion_new_preview"])
            return
        if action == "delete_confirm":
            preview = pending_deletions.get((connection, msg["preview_ref"]))
            if preview is None or preview.claimed or not preview.matches(connection) or preview.user != user:
                connection.send_error(msg["id"], "history_blocked", copy["deletion_new_preview"])
                return
            preview.claimed = True
        else:
            try:
                if not isinstance(connection.subscriptions, dict) or msg["id"] in connection.subscriptions:
                    raise CatalogError("deletion cleanup unavailable")
                reference = f"{preview_epoch}-{next(preview_sequence)}"
                preview = _DeletionPreview(
                    connection, msg["id"], user, confirmations, pending_deletions, reference,
                )
            except CatalogError:
                connection.send_error(msg["id"], "history_blocked", copy["blocked"])
                return
        job = delete(hass, connection, msg, preview)
        try:
            task = hass.async_create_background_task(job, "Flux history deletion")
        except Exception:
            job.close()
            preview.finish()
            connection.send_error(msg["id"], "history_blocked", copy["blocked"])
            return
        task.add_done_callback(lambda finished: preview.finish() if finished.cancelled() else None)

    @websocket_api.async_response
    async def other_command(hass, connection, msg):
        async with gate:
            copy = COPY[msg.get("language", "en")]
            user = authorized(hass, connection)
            if user is None:
                connection.send_error(msg["id"], "unauthorized", copy["unauthorized"])
                return
            alias = msg["entry_id"]
            if msg["action"] == "delete_status":
                try:
                    if "nonce" in msg:
                        raise CatalogError("status cannot confirm deletion")
                    result = await runtime.deletion_status(alias)
                    if authorized(hass, connection) != user:
                        raise CatalogError("administrator no longer active")
                    connection.send_result(msg["id"], {"message": copy[result["status"]], **result})
                except (CatalogError, OSError):
                    connection.send_error(msg["id"], "history_blocked", copy["blocked"])
                return
            entry = hass.config_entries.async_get_entry(alias)
            if entry is None or entry.domain != "flux_energy_manager":
                connection.send_error(msg["id"], "history_blocked", copy["unavailable"])
                return
            try:
                legacy = await async_legacy_inventory(hass, entry)
                action = msg["action"]
                if action == "inventory":
                    status = "legacy_protected" if legacy else "catalogue_available"
                    details = await runtime.inventory(alias)
                    connection.send_result(msg["id"], {
                        "status": status, "message": copy[status], "legacy_sources": legacy, **details,
                    })
                    return
                if legacy:
                    connection.send_error(msg["id"], "legacy_protected", copy["legacy_protected"])
                    return
                proof = await async_entry_proof(hass, entry)

                def native_evidence(proof):
                    if runtime.managed_stores is None:
                        return None
                    from .precision_display import verified_history_binding

                    return verified_history_binding(hass, entry, proof, runtime.managed_stores.store_id)[1]

                try:
                    ownership = native_evidence(proof)
                except CatalogError:
                    # Preserve existing history enrolment for unqualified
                    # configurations. These epochs cannot authorize deletion.
                    ownership = None
                if action == "restore":
                    if runtime.managed_stores is not None and ownership is None:
                        raise CatalogError("restore requires verified safety binding")
                    source = msg.get("source")
                    if not source or source == alias or hass.config_entries.async_get_entry(source) is not None:
                        raise CatalogError("restore requires a detached source")
                    row, manifest, details = await runtime.restore_details(source, alias, proof)
                    roles = sorted(details["objects"])
                    identity, generation = row["uuid"], row["generation"]
                else:
                    source = ""
                    details = {"objects": {}, "baseline": "uninitialized"}
                    identity, generation, manifest, roles = "", 0, digest(b""), []
                from .history_storage import encode

                confirmation_proof = digest(proof) if ownership is None else digest(encode(ownership))
                binding = Confirmation(user, action, identity, alias, generation, manifest, confirmation_proof, source)
                if authorized(hass, connection) != user:
                    raise CatalogError("administrator no longer active")
                if "nonce" not in msg:
                    nonce = confirmations.issue(binding, active_admin=True)
                    connection.send_result(msg["id"], {
                        "status": "preview", "message": copy["preview"], "nonce": nonce, "roles": roles, **details,
                    })
                    return
                async def confirm():
                    if (hass.config_entries.async_get_entry(alias) is not entry
                            or await async_legacy_inventory(hass, entry)
                            or await async_entry_proof(hass, entry) != proof
                            or hass.config_entries.async_get_entry(alias) is not entry
                            or (source and hass.config_entries.async_get_entry(source) is not None)):
                        raise CatalogError("history confirmation inputs changed")
                    if ownership is not None and native_evidence(proof) != ownership:
                        raise CatalogError("native ownership evidence changed")
                    confirmations.consume(msg["nonce"], binding, active_admin=authorized(hass, connection) == user)

                if action == "restore":
                    await runtime.restore(source, alias, proof, identity, generation, manifest, confirm=confirm, ownership=ownership)
                else:
                    await runtime.enrol(alias, proof, confirm=confirm, ownership=ownership)
                connection.send_result(msg["id"], {"status": "published", "message": copy["published"]})
            except (CatalogError, OSError):
                connection.send_error(msg["id"], "history_blocked", copy["blocked"])

    websocket_api.async_register_command(hass, command)
    hass.data[key] = True
