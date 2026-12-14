"""Find same-network GATT nodes and bind individual connections to HA receivers."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import logging
from typing import Any

from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from CasambiBt import Casambi
from CasambiBt.errors import (
    BluetoothError,
    ConnectionStateError,
    NetworkNotFoundError,
    ProtocolError,
)
from habluetooth.wrappers import HaBleakClientWrapper

from homeassistant.components import bluetooth
from homeassistant.const import CONF_ADDRESS, CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback

from .const import (
    AUTO,
    CONF_AUXILIARY_GATEWAYS,
    CONF_BLUETOOTH_SOURCE,
    CONF_GATEWAY_ADDRESS,
)

_LOGGER = logging.getLogger(__name__)
CASAMBI_MANUFACTURER_ID = 963


@dataclass(frozen=True, slots=True)
class Receiver:
    """A connectable path to one node, identified by HA's stable scanner source."""

    source: str
    name: str
    rssi: int


@dataclass(frozen=True, slots=True)
class Gateway:
    """A reachable GATT address and its receivers, strongest first."""

    address: str
    unit_id: int | None
    receivers: tuple[Receiver, ...]

    @property
    def rssi(self) -> int:
        """Return the strongest observed signal."""
        return self.receivers[0].rssi

    @property
    def scanner_name(self) -> str:
        """Return the name of the strongest receiver."""
        return self.receivers[0].name


def gateway_unit_id(payload: bytes, network_id: bytes) -> int | None:
    """Read an EVO node's network and unit ID as in the official app's ip.s."""
    # The official long-advertisement branch consumes 23 bytes. Its first six
    # bytes identify the unit, not the Bluetooth address used for GATT.
    if (
        len(payload) >= 23
        and payload[12:18] == network_id
        and payload[18] != 0
        and (payload[19] & 31) >= 10
    ):
        return payload[18]
    return None


@callback
def async_get_gateways(hass: HomeAssistant, network_address: str) -> list[Gateway]:
    """List this network's nodes using only HA's GATT-capable scanners."""
    network_id = bytes.fromhex(network_address.replace(":", ""))
    gateways = []
    for info in bluetooth.async_discovered_service_info(hass, connectable=True):
        address = info.address.upper()
        paths = bluetooth.async_scanner_devices_by_address(
            hass, info.address, connectable=True
        )
        candidates: list[tuple[int | None, Receiver]] = []
        for path in paths:
            if not path.scanner.connectable:
                continue
            payload = path.advertisement.manufacturer_data.get(CASAMBI_MANUFACTURER_ID)
            if payload is None:
                continue
            unit_id = gateway_unit_id(payload, network_id)
            is_network = (
                address == network_address.upper()
                and 7 <= len(payload) < 22
                and payload[:6] == network_id
            )
            if is_network or unit_id is not None:
                candidates.append(
                    (
                        unit_id,
                        Receiver(
                            path.scanner.source,
                            path.scanner.name,
                            path.advertisement.rssi,
                        ),
                    )
                )
        if candidates:
            candidates.sort(key=lambda item: (-item[1].rssi, item[1].source))
            unit_id = candidates[0][0]
            gateways.append(
                Gateway(
                    address,
                    unit_id,
                    tuple(path for uid, path in candidates if uid == unit_id),
                )
            )
    return sorted(gateways, key=lambda node: (-node.rssi, node.address))


@callback
def async_device_on_source(
    hass: HomeAssistant, address: str, source: str
) -> BLEDevice | None:
    """Look up a device on the requested adapter, including its local BlueZ path."""
    if source == AUTO:
        return bluetooth.async_ble_device_from_address(hass, address, connectable=True)
    for path in bluetooth.async_scanner_devices_by_address(
        hass, address, connectable=True
    ):
        if path.scanner.connectable and path.scanner.source == source:
            return path.ble_device
    return None


def client_for_source(address: str, source: str) -> type[HaBleakClientWrapper] | None:
    """Restrict HA's connection-time backend choice without changing other clients."""
    if source == AUTO:
        return None

    # HA keeps only the address from BLEDevice and ranks all paths again on
    # every connect. Reuse its slot acquisition, cleanup and proxy ownership.
    class BoundClient(HaBleakClientWrapper):
        def _async_get_best_available_backend_and_device(self, manager):
            for path in manager.async_scanner_devices_by_address(address, True):
                scanner = path.scanner
                if scanner.connectable and scanner.source == source:
                    backend = self._async_get_backend_for_ble_device(
                        manager, scanner, path.ble_device
                    )
                    if backend is not None:
                        return backend
                    break
            raise BleakError(f"No available connection from {source} to {address}")

    return BoundClient


@callback
def async_receiver_capacity(
    hass: HomeAssistant, pending: tuple[tuple[str, str], ...] = ()
) -> tuple[set[str], dict[str, str]]:
    """Return receivers with space and the receiver owning each allocated device."""
    available: set[str] = set()
    allocated: dict[str, str] = {}
    for scanner in bluetooth.async_current_scanners(hass):
        if not scanner.connectable:
            continue
        allocation = scanner.get_allocations()
        if allocation is not None:
            allocated.update(dict.fromkeys(allocation.allocated, scanner.source))
            opening = sum(
                source == scanner.source and address not in allocation.allocated
                for address, source in pending
            )
            if allocation.slots > 0 and allocation.free <= opening:
                continue
        if scanner.connector is None or scanner.connector.can_connect():
            available.add(scanner.source)
    return available, allocated


@callback
def async_primary_candidates(
    hass: HomeAssistant, data: Mapping[str, Any]
) -> list[Gateway]:
    """Prefer the configured node, then spare nodes, then manual listeners."""
    network = data[CONF_ADDRESS]
    preferred = data.get(CONF_GATEWAY_ADDRESS, network)
    source = data.get(CONF_BLUETOOTH_SOURCE, AUTO)
    pinned = {
        row[CONF_GATEWAY_ADDRESS] for row in data.get(CONF_AUXILIARY_GATEWAYS, [])
    }
    available, allocated = async_receiver_capacity(hass)
    if source != AUTO:
        available.intersection_update({source})
    if not available:
        return []
    candidates = []
    for node in async_get_gateways(hass, network):
        if node.address in allocated or (
            node.unit_id is None and node.address != preferred
        ):
            continue
        paths = tuple(path for path in node.receivers if path.source in available)
        if paths:
            candidates.append(Gateway(node.address, node.unit_id, paths))
    return sorted(
        candidates,
        key=lambda node: (
            node.address != preferred,
            node.address in pinned,
            -node.rssi,
            node.address,
        ),
    )


async def async_connect_with_failover(
    hass: HomeAssistant,
    casa: Casambi,
    data: Mapping[str, Any],
    *,
    prefer_cache: bool,
    on_attempt: Callable[[str], None] | None = None,
) -> str:
    """Try each reachable EVO node once without retrying network authentication."""
    candidates = async_primary_candidates(hass, data)
    if not candidates:
        raise NetworkNotFoundError
    if casa.rawNetworkData is None:
        await casa.fetchNetwork(
            data[CONF_ADDRESS],
            data[CONF_PASSWORD],
            forceOffline=not data[CONF_PASSWORD],
            preferCache=prefer_cache,
        )
    source = data.get(CONF_BLUETOOTH_SOURCE, AUTO)
    last_error = None
    for node in candidates:
        device = async_device_on_source(hass, node.address, source)
        if device is None:
            continue
        if on_attempt is not None:
            on_attempt(node.address)
        try:
            await casa.connectGateway(
                device,
                expectedUnit=node.unit_id,
                bleakClientClass=client_for_source(node.address, source),
            )
        except (
            BluetoothError,
            BleakError,
            ConnectionStateError,
            NetworkNotFoundError,
            ProtocolError,
            OSError,
        ) as err:
            last_error = err
            _LOGGER.warning(
                "Casambi gateway %s failed (%s)", node.address, type(err).__name__
            )
            continue
        return node.address
    if last_error is not None:
        raise BluetoothError(
            "All discovered Casambi gateways failed to connect"
        ) from last_error
    raise NetworkNotFoundError
