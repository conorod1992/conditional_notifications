"""UI-only setup and preferences flow."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
)

from .const import DEFAULT_OPTIONS, DOMAIN, NAME


class ConditionalNotificationsConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):  # type: ignore[call-arg]
    """Create the single local entry."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> Any:
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        if user_input is not None:
            return self.async_create_entry(title=NAME, data={}, options=DEFAULT_OPTIONS)
        return self.async_show_form(step_id="user", data_schema=vol.Schema({}))

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> ConditionalNotificationsOptionsFlow:
        return ConditionalNotificationsOptionsFlow()


class ConditionalNotificationsOptionsFlow(config_entries.OptionsFlow):
    """Edit safe integration-wide defaults."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> Any:
        options = {**DEFAULT_OPTIONS, **self.config_entry.options}
        if user_input is not None:
            delivery = dict(options["delivery"])
            delivery["persistent_notification"] = user_input.pop("persistent_notification")
            delivery["notify_entities"] = user_input.pop("notify_entities", [])
            delivery["assist_satellites"] = user_input.pop("assist_satellites", [])
            delivery["notify_services"] = user_input.pop("notify_services", [])
            return self.async_create_entry(
                title="", data={**options, **user_input, "delivery": delivery}
            )
        schema = vol.Schema(
            {
                vol.Optional(
                    "delete_data_on_remove", default=options["delete_data_on_remove"]
                ): BooleanSelector(),
                vol.Required("panel_enabled", default=options["panel_enabled"]): BooleanSelector(),
                vol.Required(
                    "persistent_notification",
                    default=options["delivery"].get("persistent_notification", True),
                ): BooleanSelector(),
                vol.Optional(
                    "notify_entities",
                    default=options["delivery"].get("notify_entities", []),
                ): EntitySelector(EntitySelectorConfig(domain="notify", multiple=True)),
                vol.Optional(
                    "notify_services", default=options["delivery"].get("notify_services", [])
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=sorted(
                            {
                                *(
                                    f"notify.{name}"
                                    for name in self.hass.services.async_services().get(
                                        "notify", {}
                                    )
                                    if name.startswith("mobile_app_")
                                ),
                                *options["delivery"].get("notify_services", []),
                            }
                        ),
                        multiple=True,
                        custom_value=False,
                    )
                ),
                vol.Optional(
                    "assist_satellites",
                    default=options["delivery"].get("assist_satellites", []),
                ): EntitySelector(EntitySelectorConfig(domain="assist_satellite", multiple=True)),
                vol.Required(
                    "history_retention_days", default=options["history_retention_days"]
                ): NumberSelector(
                    NumberSelectorConfig(min=1, max=365, mode=NumberSelectorMode.BOX)
                ),
                vol.Required(
                    "history_max_records", default=options["history_max_records"]
                ): NumberSelector(
                    NumberSelectorConfig(min=50, max=5000, step=50, mode=NumberSelectorMode.BOX)
                ),
                vol.Required(
                    "retain_content", default=options["retain_content"]
                ): BooleanSelector(),
                vol.Required(
                    "allow_userless_llm", default=options["allow_userless_llm"]
                ): BooleanSelector(),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
