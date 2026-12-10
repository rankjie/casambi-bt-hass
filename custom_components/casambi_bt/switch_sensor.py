"""Sensor entities for displaying Casambi switch last event data."""

from __future__ import annotations

import logging
from typing import Any

from CasambiBt import Unit

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import CasambiApi
from .const import DOMAIN
from .switch_detection import is_switch_unit as _is_switch_unit

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Casambi switch sensor entities."""
    casa_api: CasambiApi = hass.data[DOMAIN][config_entry.entry_id]
    
    # Get all units and filter for switches
    switch_units = [unit for unit in casa_api.casa.units if _is_switch_unit(unit)]
    
    _LOGGER.info(f"Creating {len(switch_units)} switch sensor entities")
    
    # Create sensor entities for each switch unit
    sensor_entities = []
    for unit in switch_units:
        # Add last event sensor
        sensor_entities.append(CasambiSwitchSensor(casa_api, unit))
        # Add unit ID diagnostic sensor
        sensor_entities.append(CasambiSwitchUnitIdSensor(casa_api, unit))
    
    async_add_entities(sensor_entities)


class CasambiSwitchSensor(SensorEntity):
    """Sensor entity showing last event for a Casambi switch unit."""
    
    def __init__(self, api: CasambiApi, unit: Unit) -> None:
        """Initialize the switch sensor entity."""
        # Store references
        self._api = api
        self._unit = unit
        
        # Set entity attributes
        self._attr_has_entity_name = True
        self._attr_name = "Last Event"
        self._attr_unique_id = f"{api.network_id}-unit-{unit.uuid}-last-event"
        self._attr_icon = "mdi:button-pointer"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        
        # Store last event data
        self._last_event_data: dict[str, Any] = {}
        self._callback_registered = False
    
    async def async_added_to_hass(self) -> None:
        """Register switch event handler once entity is attached to hass."""
        await super().async_added_to_hass()
        if not self._callback_registered:
            self._api.register_switch_event_callback(self._handle_switch_event)
            self._callback_registered = True
    
    async def async_will_remove_from_hass(self) -> None:
        """Unregister handlers when entity is removed."""
        if self._callback_registered:
            self._api.unregister_switch_event_callback(self._handle_switch_event)
            self._callback_registered = False
        await super().async_will_remove_from_hass()
    
    @callback
    def _handle_switch_event(self, event_data: dict[str, Any]) -> None:
        """Handle incoming switch events."""
        # Check if this event is for our unit
        if event_data.get("unit_id") != self._unit.deviceId:
            return
        
        _LOGGER.debug(
            f"Switch sensor event for {self.name}: button={event_data.get('button')}, "
            f"event={event_data.get('event')}"
        )
        
        # Store the event data
        self._last_event_data = event_data
        
        # Update the entity state
        if self.hass is not None:
            self.async_write_ha_state()
    
    @property
    def device_info(self):
        """Return device info."""
        from homeassistant.helpers.device_registry import DeviceInfo
        return DeviceInfo(
            identifiers={(DOMAIN, self._unit.uuid)},
            name=self._unit.name,
            manufacturer=self._unit.unitType.manufacturer,
            model=self._unit.unitType.model,
            model_id=f"Unit ID: {self._unit.deviceId}",
            sw_version=self._unit.firmwareVersion,
            via_device_id=self._api.network_device_id,
        )
    
    @property
    def native_value(self) -> str:
        """Return the state showing last event info."""
        if not self._last_event_data:
            return "No events"
        
        button = self._last_event_data.get("button", "?")
        event_type = self._last_event_data.get("event", "unknown")
        
        # Create a readable state string
        event_map = {
            "button_press": "pressed",
            "button_hold": "held",
            "button_release": "released",
            "button_release_after_hold": "released (held)",
        }
        
        event_text = event_map.get(event_type, event_type)
        return f"Button {button} {event_text}"
    
    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes."""
        attrs = {}
        
        # Add all event data if available
        if self._last_event_data:
            attrs.update({
                "event_type": self._last_event_data.get("event"),
                "action": self._last_event_data.get("event"),  # Match HA event format
                "button": self._last_event_data.get("button"),
                "unit_id": self._last_event_data.get("unit_id"),
                "message_type": self._last_event_data.get("message_type"),
                "flags": self._last_event_data.get("flags"),
                "source": self._last_event_data.get("source"),
                "press_duration_ms": self._last_event_data.get("press_duration_ms"),
                "held": self._last_event_data.get("held"),
            })
        
        # Add unit information
        attrs.update({
            "device_id": self._unit.deviceId,
            "online": self._unit.online,
        })
        
        return attrs


class CasambiSwitchUnitIdSensor(SensorEntity):
    """Diagnostic sensor showing the unit ID for a Casambi switch."""
    
    def __init__(self, api: CasambiApi, unit: Unit) -> None:
        """Initialize the unit ID sensor."""
        # Store references
        self._api = api
        self._unit = unit
        
        # Set entity attributes
        self._attr_has_entity_name = True
        self._attr_name = "Unit ID"
        self._attr_unique_id = f"{api.network_id}-unit-{unit.uuid}-unit-id"
        self._attr_icon = "mdi:identifier"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_native_value = str(unit.deviceId)
    
    @property
    def device_info(self):
        """Return device info."""
        from homeassistant.helpers.device_registry import DeviceInfo
        return DeviceInfo(
            identifiers={(DOMAIN, self._unit.uuid)},
            name=self._unit.name,
            manufacturer=self._unit.unitType.manufacturer,
            model=self._unit.unitType.model,
            model_id=f"Unit ID: {self._unit.deviceId}",
            sw_version=self._unit.firmwareVersion,
            via_device_id=self._api.network_device_id,
        )
