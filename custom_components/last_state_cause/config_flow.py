"""Enable Last State Cause from Devices & Services."""

from homeassistant.config_entries import ConfigFlow

from . import DOMAIN


class LastStateCauseConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up the condition provider once."""

    async def async_step_user(self, user_input=None):
        """Confirm setup."""
        if user_input is not None:
            return self.async_create_entry(title="Last State Cause", data={})
        return self.async_show_form(step_id="user")
