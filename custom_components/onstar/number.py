"""Remote start cabin temperature setting."""

from __future__ import annotations

from homeassistant.components.number import NumberDeviceClass, NumberMode, RestoreNumber
from homeassistant.const import EntityCategory, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN, MAX_CABIN_F, MIN_CABIN_F
from .coordinator import OnStarConfigEntry
from .entity import device_info, supports


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OnStarConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    # The run-time slider is gone: a start runs for the vehicle's own time unless
    # the remote_start action is given minutes.
    registry = er.async_get(hass)
    old = registry.async_get_entity_id(
        "number", DOMAIN, f"{entry.runtime_data.client.vin}_remote_start_run_time"
    )
    if old:
        registry.async_remove(old)
    if supports(entry, "start") and entry.runtime_data.remote_start.sends_temperature:
        async_add_entities([CabinTemperatureNumber(entry)])


class CabinTemperatureNumber(RestoreNumber):
    """The cabin temperature sent with a remote start, like "Set to" in GM's app."""

    _attr_has_entity_name = True
    _attr_translation_key = "remote_start_temperature"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_device_class = NumberDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
    _attr_native_min_value = MIN_CABIN_F
    _attr_native_max_value = MAX_CABIN_F
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX

    def __init__(self, entry: OnStarConfigEntry) -> None:
        self._mgr = entry.runtime_data.remote_start
        self._attr_unique_id = f"{entry.runtime_data.client.vin}_remote_start_temperature"
        self._attr_device_info = device_info(entry)
        self._attr_native_value = float(self._mgr.cabin_fahrenheit)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_number_data()) and last.native_value:
            self._attr_native_value = min(max(last.native_value, MIN_CABIN_F), MAX_CABIN_F)
        self._mgr.cabin_fahrenheit = self._attr_native_value

    async def async_set_native_value(self, value: float) -> None:
        await self._mgr.async_set_temperature(value)
        self._attr_native_value = value
        self.async_write_ha_state()
