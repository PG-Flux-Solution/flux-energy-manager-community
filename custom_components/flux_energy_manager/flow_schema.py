"""Select the schema library supplied by the running Home Assistant core."""

try:
    from homeassistant.helpers.data_entry_flow import probatio as schema
except ImportError:
    import voluptuous as schema
