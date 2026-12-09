"""Add a condition for the cause of the last state change."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .activity import Activity

DOMAIN = "last_state_cause"
type LastStateCauseConfigEntry = ConfigEntry[Activity]


async def async_setup_entry(
    hass: HomeAssistant, entry: LastStateCauseConfigEntry
) -> None:
    """Listen for live Activity contexts when the integration is enabled."""
    entry.runtime_data = Activity(hass, entry)
    entry.async_on_unload(entry.runtime_data.async_close)


async def async_unload_entry(
    hass: HomeAssistant, entry: LastStateCauseConfigEntry
) -> None:
    """Allow Core to run the registered teardown and cancel history tasks."""
