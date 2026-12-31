"""Diagnostics download: what GM reports for the vehicle and its last commands."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .coordinator import OnStarConfigEntry

TO_REDACT = {
    "vin",
    "id",
    "vehicleId",
    "accountNumber",
    "accountId",
    "email",
    "phone",
    "phoneNumber",
    "firstName",
    "lastName",
    "address",
    "licensePlate",
    "lat",
    "lng",
    "position",
    "url",
    "imageUrl",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: OnStarConfigEntry
) -> dict[str, Any]:
    data = entry.runtime_data
    manager = data.remote_start
    vin = data.client.vin
    return _without(
        async_redact_data(
            {
                "options": dict(entry.options),
                "details": data.details,
                "health": (data.coordinator.data or {}).get("diagnostics"),
                "last_command_replies": data.client.last_replies,
                "remote_start": {
                    "minutes_per_start": manager.per_start_minutes,
                    "extension_type": manager.extension_type,
                    "cabin_temperature_entitled": manager.temperature_entitled,
                    "sends_cabin_temperature": manager.sends_temperature,
                    "started_at": manager.started_at,
                    "ends_at": manager.ends_at,
                    "ignition": manager.ignition,
                    "ignition_changed": manager.ignition_changed,
                    "last_error": manager.last_error,
                },
            },
            TO_REDACT,
        ),
        vin,
    )


def _without(data: Any, secret: str) -> Any:
    """Blank the VIN wherever it appears inside a value, such as a URL."""
    if isinstance(data, str):
        return data.replace(secret, "**VIN**")
    if isinstance(data, dict):
        return {key: _without(value, secret) for key, value in data.items()}
    if isinstance(data, list):
        return [_without(value, secret) for value in data]
    return data
