"""Select and maintain additional EVO gateways for wireless switch presses."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
import logging

from bleak.exc import BleakError
from CasambiBt import Casambi
from CasambiBt.errors import CasambiBtError

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry

from .const import (
    AUTO,
    CONF_AUXILIARY_GATEWAYS,
    CONF_BLUETOOTH_SOURCE,
    CONF_GATEWAY_ADDRESS,
    DOMAIN,
)
from .gateway import (
    Gateway,
    Receiver,
    async_device_on_source,
    async_get_gateways,
    async_receiver_capacity,
    client_for_source,
)

_LOGGER = logging.getLogger(__name__)
# RSSI is a link quality hint, not a distance measurement. Only trade signal for
# diversity among comparable links. When all links are weak, take the strongest.
SIGNAL_MARGIN_DB = 10
STRONG_DBM = -65
PREFERRED_MIN_DBM = -75


@dataclass(frozen=True, slots=True)
class Route:
    """One GATT node and the receiver for this connection attempt."""

    address: str
    unit: int
    receiver: Receiver


@dataclass(slots=True)
class Listener:
    """One configured row, independent of the currently assigned route."""

    address: str
    source: str
    route: Route | None = None
    connected: bool = False
    failed: set[tuple[str, str]] = field(default_factory=set)


def select_route(
    listener: Listener,
    gateways: list[Gateway],
    *,
    occupied: set[int],
    reserved: set[str],
    areas: dict[int, str],
    receiver_use: Counter[str],
    available: set[str],
) -> Route | None:
    """Keep pins strict and spread healthy automatic links across areas and receivers."""
    # Reserve aliases of pinned nodes, but only active routes cover an area.
    excluded = occupied.union(
        node.unit_id for node in gateways if node.address in reserved
    )
    candidates = [
        Route(node.address, node.unit_id, receiver)
        for node in gateways
        if node.unit_id is not None
        and node.unit_id not in excluded
        and listener.address in (AUTO, node.address)
        for receiver in node.receivers
        if receiver.source in available and listener.source in (AUTO, receiver.source)
    ]
    if not candidates:
        return None
    untried = [
        route
        for route in candidates
        if (route.address, route.receiver.source) not in listener.failed
    ]
    if not untried:
        listener.failed.clear()
        untried = candidates

    # Compare nodes by their best available receiver. Routing the very same
    # node through a more distant adapter would not expand mesh coverage.
    best: dict[int, Route] = {}
    for route in untried:
        current = best.get(route.unit)
        if current is None or (
            route.receiver.rssi,
            -receiver_use[route.receiver.source],
        ) > (current.receiver.rssi, -receiver_use[current.receiver.source]):
            best[route.unit] = route
    strongest = max(route.receiver.rssi for route in best.values())
    # One very close node should not disqualify strong links in other rooms.
    threshold = min(
        strongest, STRONG_DBM, max(PREFERRED_MIN_DBM, strongest - SIGNAL_MARGIN_DB)
    )
    area_use = Counter(areas[unit] for unit in occupied if unit in areas)

    def rank(route: Route) -> tuple[int, int, int, int, int]:
        area = areas.get(route.unit)
        count = area_use[area] if area is not None else 0
        # A known new area beats an unknown location, then a repeated area.
        coverage = 0 if area is None or not area_use else (1 if not count else -1)
        return (
            coverage,
            -count,
            -receiver_use[route.receiver.source],
            route.receiver.rssi,
            -route.unit,
        )

    return max(
        (route for route in best.values() if route.receiver.rssi >= threshold),
        key=rank,
    )


class AuxiliaryListeners:
    """Own one cancellable task per row, scoped to a single primary session."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        casa: Casambi,
        notify: Callable[[], None],
        backoff: tuple[int, ...],
    ) -> None:
        """Keep runtime assignments separate from the user's saved choices."""
        self.hass = hass
        self.entry = entry
        self.casa = casa
        self.notify = notify
        self.backoff = backoff
        self.listeners = [
            Listener(row[CONF_GATEWAY_ADDRESS], row[CONF_BLUETOOTH_SOURCE])
            for row in entry.data[CONF_AUXILIARY_GATEWAYS]
        ]
        self.tasks: list[asyncio.Task[None]] = []

    def start(self) -> None:
        """Start constrained rows first without blocking HA setup on the radio."""
        gateways = async_get_gateways(self.hass, self.entry.data[CONF_ADDRESS])
        paths = {node.address: len(node.receivers) for node in gateways}
        # Manual nodes are reserved in _select even before their task starts.
        # Give single-receiver rows first use of scarce connection slots.
        for slot in sorted(
            self.listeners,
            key=lambda item: (
                item.source == AUTO,
                item.address == AUTO,
                paths.get(item.address, 0),
            ),
        ):
            self.tasks.append(
                self.entry.async_create_background_task(
                    self.hass,
                    self._run(slot, gateways),
                    f"Casambi switch listener {slot.address}",
                )
            )

    def cancel(self) -> None:
        """Release receiver slots promptly on primary link loss."""
        for task in self.tasks:
            if not task.done() and not task.cancelling():
                task.cancel()

    async def stop(self) -> None:
        """Drain all GATT disconnects before reconnecting or unloading."""
        self.cancel()
        for task in self.tasks:
            if not task.done():
                with suppress(asyncio.CancelledError):
                    await task
        self.tasks.clear()

    def status(self) -> list[dict]:
        """Report actual connections separately from configuration, in form order."""
        return [
            {
                "configured_node": slot.address,
                "configured_receiver": slot.source,
                "connected": slot.connected,
                "unit": slot.route.unit if slot.connected and slot.route else None,
                "receiver": slot.route.receiver.name
                if slot.connected and slot.route
                else None,
                "source": slot.route.receiver.source
                if slot.connected and slot.route
                else None,
            }
            for slot in self.listeners
        ]

    def _select(self, slot: Listener, gateways: list[Gateway]) -> Route | None:
        info = self.casa.connectionInfo
        if not info or info["protocol_mode"] != "evo":
            return None
        registry = device_registry.async_get(self.hass)
        areas = {}
        for unit in self.casa.units:
            device = registry.async_get_device_by_identifier(
                (DOMAIN, unit.uuid), self.entry.entry_id
            )
            if device and device.area_id:
                areas[unit.deviceId] = device.area_id

        reserved = {info["address"].upper()}
        reserved.update(
            other.address
            for other in self.listeners
            if other is not slot and other.address != AUTO
        )
        occupied = {info["gateway_unit"]}
        routes = [other.route for other in self.listeners if other.route]
        occupied.update(route.unit for route in routes)
        receiver_use = Counter(route.receiver.source for route in routes)
        available, allocated = async_receiver_capacity(
            self.hass, tuple((route.address, route.receiver.source) for route in routes)
        )
        if info["address"] in allocated:
            receiver_use[allocated[info["address"]]] += 1
        reserved.update(allocated)
        return select_route(
            slot,
            gateways,
            occupied=occupied,
            reserved=reserved,
            areas=areas,
            receiver_use=receiver_use,
            available=available,
        )

    async def _run(self, slot: Listener, gateways: list[Gateway]) -> None:
        failures = 0

        def connected() -> None:
            nonlocal failures
            failures = 0
            slot.failed.clear()
            slot.connected = True
            self.notify()

        while self.casa.connected:
            route = self._select(slot, gateways)
            if route:
                slot.route = route
                source = route.receiver.source
                device = async_device_on_source(self.hass, route.address, source)
                try:
                    if device is not None:
                        await self.casa.listenForSwitchPresses(
                            device,
                            expectedUnit=route.unit,
                            bleakClientClass=client_for_source(route.address, source),
                            onConnected=connected,
                        )
                except (CasambiBtError, BleakError, OSError) as err:
                    slot.failed.add((route.address, source))
                    _LOGGER.warning(
                        "Casambi listener #%s via %s failed (%s), retrying",
                        route.unit,
                        route.receiver.name,
                        type(err).__name__,
                    )
                finally:
                    slot.route = None
                    if slot.connected:
                        slot.connected = False
                        self.notify()
            if not self.casa.connected:
                return
            await asyncio.sleep(self.backoff[min(failures, len(self.backoff) - 1)])
            failures += 1
            gateways = async_get_gateways(self.hass, self.entry.data[CONF_ADDRESS])
