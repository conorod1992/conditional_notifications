"""Isolated native delivery channels and template rendering."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from copy import deepcopy
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers.template import Template, TemplateError
from homeassistant.util import dt as dt_util
from jinja2 import StrictUndefined
from jinja2.sandbox import ImmutableSandboxedEnvironment

from .const import DOMAIN
from .models import NotificationRecord, parse_datetime
from .validation import notify_service_id

DELIVERY_TIMEOUT_SECONDS = 30
_RESTRICTED_TEMPLATES = ImmutableSandboxedEnvironment(undefined=StrictUndefined)
_RESTRICTED_TEMPLATES.globals.update(now=dt_util.now, utcnow=dt_util.utcnow)


class DeliveryInterrupted(asyncio.CancelledError):
    """Cancellation after provider dispatch, when side effects are possible."""


async def async_render(
    hass: HomeAssistant, source: str, trigger: dict[str, Any], record: NotificationRecord
) -> str:
    friendly_trigger = dict(trigger)
    if isinstance(friendly_trigger.get("timestamp"), str):
        friendly_trigger["timestamp"] = parse_datetime(friendly_trigger["timestamp"])
    variables = {"trigger": friendly_trigger, "notification": record.public_dict()}
    owner_id = getattr(record, "owner_id", None)
    if owner_id is not None:
        user = await hass.auth.async_get_user(owner_id)
        if user is None or not getattr(user, "is_active", True):
            raise TemplateError("Notification owner is no longer active")
        if not user.is_admin:
            # No HA globals, state functions, registries, or service access.
            try:
                return _RESTRICTED_TEMPLATES.from_string(source).render(variables)
            except Exception as err:
                # Jinja propagates Python errors such as ZeroDivisionError and
                # OverflowError directly. Use HA's normal rendering boundary.
                raise TemplateError(err) from err
    return str(Template(source, hass).async_render(variables, parse_result=False))


def merge_delivery(defaults: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Merge delivery targets while retaining per-notification Companion options."""
    if override.get("use_defaults", True):
        delivery = deepcopy(defaults)
    else:
        delivery = {
            "persistent_notification": bool(override.get("persistent_notification")),
            "notify_entities": list(override.get("notify_entities", [])),
            "notify_services": list(override.get("notify_services", [])),
            "assist_satellites": list(override.get("assist_satellites", [])),
        }
    if companion := override.get("companion"):
        delivery["companion"] = deepcopy(companion)
    for key in ("notify_entities", "assist_satellites"):
        if key in delivery:
            delivery[key] = list(dict.fromkeys(delivery[key]))
    if "notify_services" in delivery:
        # HA accepts both mobile_app_phone and notify.mobile_app_phone.
        delivery["notify_services"] = list(
            dict.fromkeys(notify_service_id(name) for name in delivery["notify_services"])
        )
    return delivery


def _notify_payload(title: str, message: str, delivery: dict[str, Any]) -> dict[str, Any]:
    """Build the legacy notify-service payload, including bounded Companion data."""
    payload: dict[str, Any] = {"title": title, "message": message}
    companion = delivery.get("companion")
    if not companion:
        return payload

    data: dict[str, Any] = {}
    if url := companion.get("url"):
        data["url"] = url
        data["clickAction"] = url
    if actions := companion.get("actions"):
        data["actions"] = [
            {"action": "URI", "title": item["title"], "uri": item["uri"]}
            if item.get("uri")
            else {"action": item["action"], "title": item["title"]}
            for item in actions
        ]
    if data:
        payload["data"] = data
    return payload


async def _async_service_call(
    hass: HomeAssistant,
    domain: str,
    service: str,
    data: dict[str, Any],
    *,
    target: dict[str, Any] | None = None,
    context: Context | None = None,
) -> None:
    """Bound one provider call so a stuck target cannot wedge a delivery forever."""
    kwargs: dict[str, Any] = {"blocking": True}
    if target is not None:
        kwargs["target"] = target
    if context is not None:
        kwargs["context"] = context
    async with asyncio.timeout(DELIVERY_TIMEOUT_SECONDS):
        await hass.services.async_call(domain, service, data, **kwargs)


async def _delivery_identity(
    hass: HomeAssistant, record: NotificationRecord
) -> tuple[Context | None, bool] | None:
    owner_id = getattr(record, "owner_id", None)
    if owner_id is None:
        return None, True
    user = await hass.auth.async_get_user(owner_id)
    if user is None or not getattr(user, "is_active", True):
        return None
    return Context(user_id=owner_id), bool(user.is_admin)


def _provider_failure(channel: str, err: Exception) -> dict[str, Any]:
    result: dict[str, Any] = {"channel": channel, "success": False, "error": _error_text(err)}
    if isinstance(err, TimeoutError):
        result["uncertain"] = True
        result["error"] += ". Delivery could not be confirmed."
    return result


def _error_text(err: Exception) -> str:
    if isinstance(err, TimeoutError):
        return f"Timed out after {DELIVERY_TIMEOUT_SECONDS} seconds"
    return str(err)[:300]


async def async_deliver(
    hass: HomeAssistant,
    record: NotificationRecord,
    title: str,
    message: str,
    defaults: dict[str, Any],
    *,
    test: bool = False,
    is_current: Callable[[], bool] | None = None,
) -> list[dict[str, Any]]:
    """Deliver independently and concurrently across configured channels."""
    delivery = merge_delivery(defaults, record.definition.get("delivery", {}))
    identity = await _delivery_identity(hass, record)

    def obsolete(channel: str) -> dict[str, Any] | None:
        # Owner lookup and scheduling concurrent channels can both yield to
        # a deletion, expiry, edit, reload or newer occurrence.
        if is_current is None or is_current():
            return None
        return {"channel": channel, "success": False, "error": "Watch changed before delivery"}

    if skipped := obsolete("watch"):
        return [skipped]
    if identity is None:
        return [
            {
                "channel": "owner",
                "success": False,
                "error": "Notification owner is no longer active",
            }
        ]
    context, owner_is_admin = identity
    # HA adds the target to the service event payload, and providers can
    # change nested Companion data. Give every call its own payload.
    results: list[dict[str, Any]] = []
    notification_id = f"{DOMAIN}_{record.id}"
    if test:
        notification_id += "_test"
    if delivery.get("persistent_notification"):
        try:
            persistent_notification.async_create(
                hass, message, title=title, notification_id=notification_id
            )
            results.append({"channel": "persistent_notification", "success": True})
        except Exception as err:
            results.append(
                {
                    "channel": "persistent_notification",
                    "success": False,
                    "error": _error_text(err),
                }
            )

    async def deliver_notify_entity(entity_id: str) -> dict[str, Any]:
        if skipped := obsolete(entity_id):
            return skipped
        state = hass.states.get(entity_id)
        # HA can silently skip unavailable entities. Notify entities without
        # a previous send can legitimately have an unknown state.
        if state is None or state.state == STATE_UNAVAILABLE:
            return {
                "channel": entity_id,
                "success": False,
                "error": "Target missing or unavailable",
            }
        try:
            await _async_service_call(
                hass,
                "notify",
                "send_message",
                {"title": title, "message": message},
                target={"entity_id": entity_id},
                context=context,
            )
            return {"channel": entity_id, "success": True}
        except Exception as err:
            return _provider_failure(entity_id, err)

    async def deliver_assist_satellite(entity_id: str) -> dict[str, Any]:
        if skipped := obsolete(entity_id):
            return skipped
        state = hass.states.get(entity_id)
        # HA can silently skip unavailable entities. Notify entities without
        # a previous send can legitimately have an unknown state.
        if state is None or state.state == STATE_UNAVAILABLE:
            return {
                "channel": entity_id,
                "success": False,
                "error": "Target missing or unavailable",
            }
        try:
            await _async_service_call(
                hass,
                "assist_satellite",
                "announce",
                {"message": message},
                target={"entity_id": entity_id},
                context=context,
            )
            return {"channel": entity_id, "success": True}
        except Exception as err:
            return _provider_failure(entity_id, err)

    async def deliver_notify_service(service: str) -> dict[str, Any]:
        if skipped := obsolete(service):
            return skipped
        if context is not None and not owner_is_admin:
            return {
                "channel": service,
                "success": False,
                "error": "Legacy notify services require an administrator-owned notification",
            }
        try:
            domain, service_name = service.split(".", 1) if "." in service else ("notify", service)
            if domain != "notify":
                raise ValueError("only notify services are allowed")
            await _async_service_call(
                hass,
                "notify",
                service_name,
                _notify_payload(title, message, delivery),
                context=context,
            )
            return {"channel": f"notify.{service_name}", "success": True}
        except Exception as err:
            return _provider_failure(service, err)

    tasks = [
        *(deliver_notify_entity(entity_id) for entity_id in delivery.get("notify_entities", [])),
        *(
            deliver_assist_satellite(entity_id)
            for entity_id in delivery.get("assist_satellites", [])
        ),
        *(deliver_notify_service(service) for service in delivery.get("notify_services", [])),
    ]
    if tasks:
        try:
            results.extend(await asyncio.gather(*tasks))
        except asyncio.CancelledError as err:
            # A sibling channel may already have accepted the notification.
            raise DeliveryInterrupted from err

    if not results:
        results.append(
            {"channel": "none", "success": False, "error": "No delivery channel configured"}
        )
    if delivery.get("companion") and not delivery.get("notify_services"):
        results.append(
            {
                "channel": "companion_options",
                "success": False,
                "error": "Links and buttons require a compatible legacy mobile_app service target; "
                "notify entities receive title and message only",
            }
        )
    return results


def async_clear(hass: HomeAssistant, notification_id: str) -> None:
    """Clear only the integration-owned persistent notification tag."""
    persistent_notification.async_dismiss(hass, f"{DOMAIN}_{notification_id}")
