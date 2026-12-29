"""Provider-neutral historical interval contract. Trust is explicitly injected."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from zoneinfo import ZoneInfo

from .precision_quarter import QUARTER, quarter_start


MAX_BATCH = 5_000


@dataclass(frozen=True)
class ProviderBinding:
    meter_id: str
    provider_id: str
    source_id: str
    zone: str
    trust_id: str


@dataclass(frozen=True)
class ProviderInterval:
    meter_id: str
    provider_id: str
    source_id: str
    zone: str
    start: datetime
    end: datetime
    import_value: str | int
    export_value: str | int
    unit: str
    epoch: str
    revision: int
    finality: str
    provenance: str
    supersedes: int | None = None
    import_quality: str | None = None
    export_quality: str | None = None


@dataclass(frozen=True)
class TrustedProvider:
    binding: ProviderBinding
    verify: Callable[[ProviderInterval], bool]


def _identifier(value):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 256


def _energy(value, factor):
    if type(value) not in (str, int) or len(str(value)) > 40:
        raise ValueError("invalid_authority_energy")
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("invalid_authority_energy") from exc
    if not number.is_finite() or number < 0 or abs(number.as_tuple().exponent) > 12 or number > 10**12:
        raise ValueError("invalid_authority_energy")
    return Fraction(number) * factor


def normalize(provider, record, now):
    binding = provider.binding
    if not all(_identifier(field) for field in (
        binding.meter_id, binding.provider_id, binding.source_id, binding.zone, binding.trust_id,
        record.provenance, record.epoch,
    )):
        raise ValueError("invalid_authority_identity")
    ZoneInfo(binding.zone)
    if (record.meter_id, record.provider_id, record.source_id, record.zone) != (
        binding.meter_id, binding.provider_id, binding.source_id, binding.zone,
    ):
        raise ValueError("authority_binding_mismatch")
    if (not all(isinstance(stamp, datetime) and stamp.utcoffset() == timedelta(0)
                for stamp in (record.start, record.end, now))
            or record.start != quarter_start(record.start) or record.end != record.start + QUARTER or record.end > now):
        raise ValueError("invalid_authority_interval")
    if (type(record.revision) is not int or not 1 <= record.revision <= 2**31 - 1
            or (record.revision == 1 and record.supersedes is not None)
            or (record.revision > 1 and (type(record.supersedes) is not int or record.supersedes != record.revision - 1))
            or record.finality not in ("provisional", "final")):
        raise ValueError("invalid_authority_revision")
    if record.unit not in ("Wh", "kWh"):
        raise ValueError("invalid_authority_unit")
    factor = 1 if record.unit == "Wh" else 1000
    imported, exported = _energy(record.import_value, factor), _energy(record.export_value, factor)
    quality = {}
    for field in ("import_quality", "export_quality"):
        value = getattr(record, field)
        if value is not None:
            if value not in ("measured", "statutory_replacement"):
                raise ValueError("invalid_authority_measurement_quality")
            quality[field] = value
    # The adapter must authenticate the entire record, including provenance,
    # revision/previous revision and the source's assertion of finality.
    if provider.verify(record) is not True:
        raise ValueError("authority_provenance_unverified")
    return {
        "start": record.start.astimezone(timezone.utc), "end": record.end.astimezone(timezone.utc),
        "import_wh": imported, "export_wh": exported, "epoch": record.epoch,
        "revision": record.revision, "finality": record.finality,
        "provenance": record.provenance, "supersedes": record.supersedes,
        **quality,
    }


async def async_import_history(hass, owner, provider, records):
    """Explicit in-process entry point. No HA service or provider is auto-enabled."""
    if owner.closed or owner.issue or owner.authority_pending or not owner._valid_binding():
        raise ValueError("authority_capture_unavailable")
    if provider.binding.meter_id != owner.binding.meter or provider.binding.zone != hass.config.time_zone:
        raise ValueError("authority_binding_mismatch")
    from .precision_capture import _settle
    from .precision_planning import publish_planning_evidence

    owner.authority_pending = True
    try:
        publish_planning_evidence(hass, entry_ids=owner.planning_entries)
        return await _settle(_import_and_publish(hass, owner, provider, records))
    finally:
        owner.authority_pending = False
        publish_planning_evidence(hass, entry_ids=owner.planning_entries)


async def _import_and_publish(hass, owner, provider, records):
    count, revision = await owner.write_store(None, owner.store.import_authority, provider, records, owner.clock())
    await owner.flush()
    if owner.checkpoint is None or owner.checkpoint.authority_generation < revision:
        await owner.flush()
    if owner.checkpoint is None or owner.checkpoint.authority_generation < revision:
        owner._fail("authority_checkpoint_unavailable")
        raise ValueError("authority_checkpoint_unavailable")
    return count, revision
