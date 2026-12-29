"""Offline preview of the existing v1 to v2 Config Entry migration."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from math import isfinite
from typing import ClassVar

from .devices import migrate_device_profiles


class MigrationStatus(StrEnum):
    CANDIDATE = "candidate"
    ALREADY_CURRENT = "already_current"
    UNSUPPORTED_VERSION = "unsupported_version"
    INVALID_INPUT = "invalid_input"


class MigrationIssue(StrEnum):
    MISSING_ENTRY = "missing_entry"
    INVALID_ENTRY = "invalid_entry"
    MISSING_VERSION = "missing_version"
    INVALID_VERSION = "invalid_version"
    UNSUPPORTED_VERSION = "unsupported_version"
    MISSING_ENTRY_ID = "missing_entry_id"
    INVALID_ENTRY_ID = "invalid_entry_id"
    INVALID_UNIQUE_ID = "invalid_unique_id"
    MISSING_DATA = "missing_data"
    INVALID_DATA = "invalid_data"
    MISSING_OPTIONS = "missing_options"
    INVALID_OPTIONS = "invalid_options"
    INVALID_PROFILE_CONTAINER = "invalid_profile_container"
    INVALID_PROFILE = "invalid_profile"


@dataclass(frozen=True, slots=True)
class EntryCandidate:
    entry_id: str
    unique_id: str | None
    version: int
    data: dict
    options: dict


@dataclass(frozen=True, slots=True)
class MigrationPreview:
    status: MigrationStatus
    source_version: int | None = None
    candidate: EntryCandidate | None = None
    issue: MigrationIssue | None = None
    test_only: ClassVar[bool] = True
    production_entitlement_confirmed: ClassVar[bool] = False


def _copy_value(value):
    """Clone plain Config Entry values without invoking object copy hooks."""
    kind = type(value)
    if value is None or kind in (str, bool, int) or (kind is float and isfinite(value)):
        return value
    if kind is dict:
        return _copy_mapping(value)
    if kind is list:
        return [_copy_value(item) for item in value]
    if kind is tuple:
        return tuple(_copy_value(item) for item in value)
    raise ValueError("unsupported Config Entry value")


def _copy_mapping(value):
    if not isinstance(value, Mapping) or any(type(key) is not str for key in value):
        raise ValueError("Config Entry mappings require string keys")
    return {key: _copy_value(item) for key, item in value.items()}


def _invalid(issue: MigrationIssue, version: int | None = None) -> MigrationPreview:
    return MigrationPreview(MigrationStatus.INVALID_INPUT, source_version=version, issue=issue)


def preview_config_migration(entry: Mapping | None) -> MigrationPreview:
    """Inspect an entry snapshot and produce a detached candidate for v1 only.

    The snapshot supplies entry_id, version, data and options. unique_id is
    optional, as in HA. The first structural issue is reported in a fixed order.
    No candidate is an instruction to apply changes or proof of authorization.
    """
    if entry is None:
        return _invalid(MigrationIssue.MISSING_ENTRY)
    if not isinstance(entry, Mapping):
        return _invalid(MigrationIssue.INVALID_ENTRY)
    if "version" not in entry:
        return _invalid(MigrationIssue.MISSING_VERSION)
    version = entry["version"]
    if type(version) is not int or version < 1:
        return _invalid(MigrationIssue.INVALID_VERSION)
    if version not in (1, 2):
        return MigrationPreview(
            MigrationStatus.UNSUPPORTED_VERSION, source_version=version, issue=MigrationIssue.UNSUPPORTED_VERSION,
        )

    if "entry_id" not in entry:
        return _invalid(MigrationIssue.MISSING_ENTRY_ID, version)
    entry_id, unique_id = entry["entry_id"], entry.get("unique_id")
    if type(entry_id) is not str or not entry_id.strip():
        return _invalid(MigrationIssue.INVALID_ENTRY_ID, version)
    if unique_id is not None and (type(unique_id) is not str or not unique_id.strip()):
        return _invalid(MigrationIssue.INVALID_UNIQUE_ID, version)
    if "data" not in entry:
        return _invalid(MigrationIssue.MISSING_DATA, version)
    if "options" not in entry:
        return _invalid(MigrationIssue.MISSING_OPTIONS, version)

    try:
        data = _copy_mapping(entry["data"])
    except (ValueError, RecursionError):
        return _invalid(MigrationIssue.INVALID_DATA, version)

    options = entry["options"]
    if not isinstance(options, Mapping):
        return _invalid(MigrationIssue.INVALID_OPTIONS, version)
    if "devices" in options:
        profiles = options["devices"]
        if not isinstance(profiles, (list, tuple)):
            return _invalid(MigrationIssue.INVALID_PROFILE_CONTAINER, version)
        if any(not isinstance(profile, dict) for profile in profiles):
            return _invalid(MigrationIssue.INVALID_PROFILE, version)
    try:
        options = _copy_mapping(options)
    except (ValueError, RecursionError):
        return _invalid(MigrationIssue.INVALID_OPTIONS, version)

    if version == 2:
        return MigrationPreview(MigrationStatus.ALREADY_CURRENT, source_version=version)
    if "devices" in options:
        options["devices"] = migrate_device_profiles(options["devices"])
    return MigrationPreview(
        MigrationStatus.CANDIDATE, source_version=version,
        candidate=EntryCandidate(entry_id, unique_id, 2, data, options),
    )
