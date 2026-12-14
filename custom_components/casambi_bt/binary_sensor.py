"""Binary Sensor implementation for Casambi."""

from collections.abc import Callable
import logging

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import DOMAIN, CasambiApi
from .entities import CasambiNetworkEntity

_LOGGER = logging.getLogger(__name__)


NETWORK_SENSORS: tuple[BinarySensorEntityDescription, ...] = (
    BinarySensorEntityDescription(
        key="status",
        name="Status",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


async def async_unload_entry(_hass: HomeAssistant, _entry: ConfigEntry) -> bool:
    """Support unloading of entry."""
    return True


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up binary sensor."""
    _LOGGER.debug("Setting up binary sensor entities. config_entry: %s", config_entry)
    api: CasambiApi = hass.data[DOMAIN][config_entry.entry_id]
    binary_sensors = []

    # create network sensors
    for description in NETWORK_SENSORS:
        _LOGGER.debug("Adding CasambiBinarySensorEntity for network...")
        binary_sensors.append(CasambiBinarySensorEntity(api, description))

    if binary_sensors:
        _LOGGER.debug("Adding binary sensor entities...")
        async_add_entities(binary_sensors)
    else:
        _LOGGER.debug("No binary sensor entities available.")


class CasambiBinarySensorEntity(BinarySensorEntity, CasambiNetworkEntity):
    """Defines a Casambi Binary Sensor Entity."""

    def __init__(self, api: CasambiApi, description: BinarySensorEntityDescription):
        """Initialize a Casambi Binary Sensor Entity."""
        super().__init__(api=api, description=description)
        self._remove_connection_listener: Callable[[], None] | None = None

    @callback
    def _handle_connection_change(self) -> None:
        if self.hass is not None:
            self.schedule_update_ha_state(False)

    async def async_added_to_hass(self) -> None:
        """Subscribe to connectivity changes so status reflects live link state."""
        await super().async_added_to_hass()
        self._remove_connection_listener = self._api.register_connection_listener(
            self._handle_connection_change, include_auxiliary=True
        )

    async def async_will_remove_from_hass(self) -> None:
        """Unsubscribe from connectivity changes on removal."""
        if self._remove_connection_listener is not None:
            self._remove_connection_listener()
            self._remove_connection_listener = None
        await super().async_will_remove_from_hass()

    @property
    def is_on(self) -> bool:
        """Getter for state."""
        return self._api.available

    @property
    def extra_state_attributes(self) -> dict:
        """Report listener assignments without changing the primary connectivity state."""
        attributes = {}
        if self._api.gateway_failover and not self._api.is_dongle_transport:
            info = self._api.casa.connectionInfo
            preferred = self._api.gateway_address
            attributes["primary_gateway"] = {
                "preferred_address": preferred,
                "address": info["address"] if info else None,
                "unit": info["gateway_unit"] if info else None,
                "failover_active": bool(
                    info and info["address"].upper() != preferred.upper()
                ),
            }
        if self._api.listeners is not None:
            attributes["auxiliary_gateways"] = self._api.listeners.status()
        return attributes

    @property
    def available(self) -> bool:
        """Return True if entity is available."""
        return True
