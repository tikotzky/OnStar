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


# Read-only questions to GM's vehicle state service, to learn what it can report.
PROBES = {
    # Asks the car to report in; the other readings may be fresher on the next download.
    "live_probe": 'query q{vehicle(vin:"VIN",auth:AUTHZ,region:NA){vehicleStatus{diagnostics{REMOTE_START_STATUS{value cts} CABIN_PRECONDITIONING_REQUEST{value cts} ESTIMATED_CABIN_TEMPERATURE{value cts} SYSTEM_POWER_MODE{value cts}} ev{CABIN_PRECOND_REQUEST{value cts} IGNITION_STATE{value cts}} liveProbe{requestId requestTime completionTime status}}}}',
    "common": 'query q{vehicle(vin:"VIN",auth:AUTHZ,region:NA){vehicleStatus{commonElements{IGN_CYL{value cts} IGN_STATE{value cts} CURRENT_SPEED{value cts}}}}}',
    "diagnostics": 'query q{vehicle(vin:"VIN",auth:AUTHZ,region:NA){vehicleStatus{diagnostics{REMOTE_START_STATUS{value cts} CABIN_PRECONDITIONING_REQUEST{value cts} ESTIMATED_CABIN_TEMPERATURE{value cts} SYSTEM_POWER_MODE{value cts} SYSTEM_POWER_MODE_AUTHENTICATED{value cts} AMBIENT_AIR_TEMPERATURE{value cts}}}}}',
    "ev": 'query q{vehicle(vin:"VIN",auth:AUTHZ,region:NA){vehicleStatus{ev{CABIN_PRECOND_REQUEST{value cts} IGNITION_STATE{value cts} VEHICLE_MOTION_MOVEMENT_STATE{value cts} VEH_IN_HOME_LOCATION{value cts} SCHEDULED_CABIN_PRECONDTION_CUSTOM_SET_REQ_ACTIVE{value cts} SCHEDULED_CABIN_PRECONDTION_CUSTOM_SET_VALUE{value cts} EV_PLUG_STATE{value cts} CHARGE_STATE{value cts}}}}}',
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: OnStarConfigEntry
) -> dict[str, Any]:
    data = entry.runtime_data
    manager = data.remote_start
    vin = data.client.vin
    probes: dict[str, Any] = {}
    for name, query in PROBES.items():
        try:
            probes[name] = await data.client.graphql(query.replace("VIN", vin))
        except Exception as err:  # noqa: BLE001 - a probe must never break the download
            probes[name] = f"failed: {err}"
    return _without(
        async_redact_data(
            {
                "vehicle_state_probes": probes,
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
