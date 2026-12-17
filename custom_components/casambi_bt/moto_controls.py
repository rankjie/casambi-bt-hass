"""Pan/Tilt/Speed/Reset entities for formalighting Moto luminaires (Casambi).

Measured state layout of a Moto Elio 45 PRO Trim (fixture mode EXT/1ch/Dim,
5 bytes of state, bit offsets):
  0-7   : DIMMER  0-255
  8-15  : Pan     0-255  -> 0-360 deg
  16-23 : Tilt    0-255  -> 0-40 deg
  24-31 : Speed   0-255  -> 0-100 %
  32    : Reset   (1 bit)

UnitState only knows one slider value, so like lamel_controls.py we read the
last raw state, change the bits of one control and send the whole state with
OpCode.SetState. The other controls keep their current values.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Final, cast

from CasambiBt import Unit

from homeassistant.components.button import ButtonEntity
from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import CasambiApi
from .const import DOMAIN
from .entities import CasambiUnitEntity, TypedEntityDescription
from .lamel_controls import _read_bits, _send_raw_state, _write_bits

_LOGGER = logging.getLogger(__name__)

_STATE_LEN: Final = 5

# key, name, bit offset, max value in display units, unit, icon, step
_MOTO_NUMBERS: Final = (
    ("pan", "Pan", 8, 360.0, "°", "mdi:rotate-360", 1.0),
    ("tilt", "Tilt", 16, 40.0, "°", "mdi:angle-acute", 0.1),
    ("speed", "Speed", 24, 100.0, "%", "mdi:speedometer", 1.0),
)
_RESET_OFFSET: Final = 32


def is_formalighting_moto(unit: Unit) -> bool:
    """Return True for formalighting Moto luminaires with the known layout."""
    ut = unit.unitType
    return (
        "formalighting" in (ut.manufacturer or "").lower()
        and (ut.model or "").lower().startswith("moto")
        and ut.stateLength == _STATE_LEN
    )


async def async_setup_entry_number(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create Pan/Tilt/Speed number entities."""
    casa_api: CasambiApi = hass.data[DOMAIN][config_entry.entry_id]
    entities: list[NumberEntity] = [
        CasambiMotoNumber(casa_api, unit, *spec)
        for unit in casa_api.get_units()
        if is_formalighting_moto(unit)
        for spec in _MOTO_NUMBERS
    ]
    _LOGGER.info("Creating %d formalighting Moto number entities", len(entities))
    if entities:
        async_add_entities(entities)


async def async_setup_entry_button(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create the Reset button."""
    casa_api: CasambiApi = hass.data[DOMAIN][config_entry.entry_id]
    entities = [
        CasambiMotoResetButton(casa_api, unit)
        for unit in casa_api.get_units()
        if is_formalighting_moto(unit)
    ]
    if entities:
        async_add_entities(entities)


class CasambiMotoNumber(CasambiUnitEntity, NumberEntity):
    """One 8-bit motor control of a Moto luminaire, scaled to display units."""

    def __init__(
        self,
        api: CasambiApi,
        unit: Unit,
        key: str,
        name: str,
        offset: int,
        max_value: float,
        unit_of_measurement: str,
        icon: str,
        step: float,
    ) -> None:
        desc = TypedEntityDescription(
            key=unit.uuid, name=name, entity_type=f"moto-{key}"
        )
        super().__init__(api, desc, unit)
        self._offset = offset
        self._max = max_value
        self._attr_icon = icon
        self._attr_native_min_value = 0.0
        self._attr_native_max_value = max_value
        self._attr_native_step = step
        self._attr_mode = NumberMode.SLIDER
        self._attr_native_unit_of_measurement = unit_of_measurement

    @property
    def native_value(self) -> float | None:
        unit = cast("Unit", self._obj)
        if unit.state is None or unit.state.raw_state is None:
            return None
        raw_val = _read_bits(unit.state.raw_state, self._offset, 8)
        return round(raw_val * self._max / 255, 1)

    async def async_set_native_value(self, value: float) -> None:
        unit = cast("Unit", self._obj)
        if unit.state is None or unit.state.raw_state is None:
            _LOGGER.warning("No state of %s yet, cannot set %s", unit.name, self.name)
            return
        raw_val = max(0, min(255, round(value * 255 / self._max)))
        raw = bytearray(unit.state.raw_state)
        _write_bits(raw, self._offset, 8, raw_val)
        _write_bits(raw, _RESET_OFFSET, 1, 0)
        await _send_raw_state(self._api, unit, raw)


class CasambiMotoResetButton(CasambiUnitEntity, ButtonEntity):
    """Send the Reset bit (motor reference run)."""

    def __init__(self, api: CasambiApi, unit: Unit) -> None:
        desc = TypedEntityDescription(
            key=unit.uuid, name="Reset", entity_type="moto-reset"
        )
        super().__init__(api, desc, unit)
        self._attr_icon = "mdi:restore"

    async def async_press(self) -> None:
        unit = cast("Unit", self._obj)
        if unit.state is None or unit.state.raw_state is None:
            return
        raw = bytearray(unit.state.raw_state)
        _write_bits(raw, _RESET_OFFSET, 1, 1)
        await _send_raw_state(self._api, unit, raw)

        # Release the reset bit again so the next press triggers a new reset.
        await asyncio.sleep(2)
        if unit.state is not None and unit.state.raw_state is not None:
            raw = bytearray(unit.state.raw_state)
        _write_bits(raw, _RESET_OFFSET, 1, 0)
        await _send_raw_state(self._api, unit, raw)
