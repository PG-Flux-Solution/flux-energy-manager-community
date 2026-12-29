"""Isolated identity catalogue contracts; no Home Assistant dependencies."""
from datetime import datetime, timezone
from hashlib import sha256
from uuid import UUID, uuid4


class CatalogError(RuntimeError):
    """An operation cannot safely proceed."""


def new_id():
    return str(uuid4())


def uuid4_text(value):
    try:
        parsed = UUID(value)
        if parsed.version != 4 or str(parsed) != value:
            raise ValueError
    except (ValueError, TypeError, AttributeError) as exc:
        raise CatalogError("invalid UUIDv4") from exc
    return value


def digest(data):
    return sha256(data).hexdigest()


def alias_digest(alias):
    if not isinstance(alias, str) or not alias or len(alias) > 1024:
        raise CatalogError("invalid alias")
    return digest(alias.encode('utf-8'))


def checked_digest(value):
    if not isinstance(value, str) or len(value) != 64 or any(c not in '0123456789abcdef' for c in value):
        raise CatalogError("invalid digest")
    return value


def now():
    return datetime.now(timezone.utc).isoformat()
