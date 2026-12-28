"""Vehicle location from OnStar's digital twin."""

from __future__ import annotations

from typing import Any

from homeassistant.components.device_tracker import TrackerEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import OnStarConfigEntry, OnStarLocationCoordinator
from .entity import OnStarEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OnStarConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([OnStarTracker(entry)])


class OnStarTracker(OnStarEntity[OnStarLocationCoordinator], TrackerEntity):
    _attr_translation_key = "location"
    _attr_name = None  # use the device name

    def __init__(self, entry: OnStarConfigEntry) -> None:
        super().__init__(entry, "location", entry.runtime_data.location)

    @property
    def _telemetry(self) -> dict[str, Any]:
        loc = self.coordinator.data or {}
        return ((loc.get("telemetry") or {}).get("data")) or {}

    @property
    def latitude(self) -> float | None:
        try:
            return float(self._telemetry["position"]["lat"])
        except (KeyError, TypeError, ValueError):
            return None

    @property
    def longitude(self) -> float | None:
        try:
            return float(self._telemetry["position"]["lng"])
        except (KeyError, TypeError, ValueError):
            return None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        velocity = self._telemetry.get("velocity") or {}
        fix = self.coordinator.fix
        attrs = {
            "speed_kph": velocity.get("spdInKph"),
            "heading": velocity.get("dir"),
            "updated": fix.occurred_at and fix.occurred_at.isoformat(),
            "source": fix.source,
            "live": fix.is_live(),
        }
        return {k: v for k, v in attrs.items() if v is not None} or None
