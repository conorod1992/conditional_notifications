"""Conditional Notifications integration setup."""

from __future__ import annotations

from pathlib import Path

from homeassistant.components import frontend
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN, PANEL_PATH, PANEL_URL, PLATFORMS, VERSION
from .llm import async_register_llm_api
from .optimized_manager import LifecycleNotificationManager
from .services import async_register_services, async_unregister_services
from .storage import NotificationStore
from .websocket import async_register_websocket

type ConditionalNotificationsConfigEntry = ConfigEntry[LifecycleNotificationManager]

# Relative module imports do not inherit an entry-point query string.
_PANEL_ASSET_PREFIX = f"/conditional_notifications_assets/{VERSION}-6"
_PANEL_MODULE_FILES = (
    "conditional-notifications-panel.js",
    "conditional-notifications-panel-status.js",
    "conditional-notifications-panel-correlation.js",
    "conditional-notifications-panel-lifecycle.js",
    "conditional-notifications-panel-entry.js",
    "conditional-notifications-panel-native-automation.js",
    "conditional-notifications-panel-editor-ux.js",
)


async def async_remove_entry(
    hass: HomeAssistant, entry: ConditionalNotificationsConfigEntry
) -> None:
    """Reload and ordinary unload must never discard user watches."""
    if entry.options.get("delete_data_on_remove") is True:
        await NotificationStore(hass).async_remove()


async def async_setup_entry(
    hass: HomeAssistant, entry: ConditionalNotificationsConfigEntry
) -> bool:
    """Set up the sole config entry."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    domain_data.setdefault("subscribers", set())

    manager = LifecycleNotificationManager(hass, dict(entry.options))
    manager.defer_before_start = True
    initialized = False
    try:
        await manager.async_initialize()
        initialized = True
        entry.runtime_data = manager
        domain_data["manager"] = manager
        await _async_register_entry(hass, entry)
    except BaseException:
        # HA runs the entry's on_unload callbacks on setup failure. The manager
        # and services must also be retired before HA can retry this entry.
        if domain_data.get("manager") is manager:
            domain_data.pop("manager")
            async_unregister_services(hass)
        await manager.async_shutdown(save=initialized)
        raise
    return True


async def _async_register_entry(
    hass: HomeAssistant, entry: ConditionalNotificationsConfigEntry
) -> None:
    manager = entry.runtime_data
    domain_data = hass.data[DOMAIN]
    async_register_services(hass, manager)
    if not domain_data.get("websocket_registered"):
        async_register_websocket(hass)
        domain_data["websocket_registered"] = True
    entry.async_on_unload(async_register_llm_api(hass, manager))

    if manager.options.get("panel_enabled", True):
        panel_dir = Path(__file__).parent / "frontend"
        panel_file = panel_dir / "conditional-notifications-panel-performance.js"
        if not domain_data.get("static_paths_registered"):
            static_paths = [
                StaticPathConfig(
                    f"{_PANEL_ASSET_PREFIX}{PANEL_URL}", str(panel_file), cache_headers=False
                ),
                *(
                    StaticPathConfig(
                        f"{_PANEL_ASSET_PREFIX}/{filename}",
                        str(panel_dir / filename),
                        cache_headers=False,
                    )
                    for filename in _PANEL_MODULE_FILES
                ),
            ]
            await hass.http.async_register_static_paths(static_paths)
            domain_data["static_paths_registered"] = True
        frontend.async_register_built_in_panel(
            hass,
            component_name="custom",
            sidebar_title="Conditional Notifications",
            sidebar_icon="mdi:bell-badge-outline",
            frontend_url_path=PANEL_PATH,
            config={
                "_panel_custom": {
                    "name": "conditional-notifications-panel",
                    "module_url": f"{_PANEL_ASSET_PREFIX}{PANEL_URL}",
                    "embed_iframe": False,
                    "trust_external": False,
                    "handle_safe_area": True,
                }
            },
            require_admin=False,
        )
        entry.async_on_unload(lambda: frontend.async_remove_panel(hass, PANEL_PATH))

    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    manager.broadcast_reload()


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(
    hass: HomeAssistant, entry: ConditionalNotificationsConfigEntry
) -> bool:
    """Unload every listener and integration-owned registration."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unloaded:
        return False
    await entry.runtime_data.async_shutdown()
    domain_data = hass.data.get(DOMAIN)
    if domain_data is not None and domain_data.get("manager") is entry.runtime_data:
        async_unregister_services(hass)
        domain_data.pop("manager", None)
    return True
