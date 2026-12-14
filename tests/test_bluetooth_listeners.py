"""Bluetooth path selection, HA config flow and listener ownership."""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from CasambiBt._client import CasambiClient, ConnectionState, ProtocolMode
from CasambiBt.errors import (
    AuthenticationError,
    BluetoothError,
    ConnectionStateError,
    ProtocolError,
)
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.casambi_bt import CasambiApi
from custom_components.casambi_bt.binary_sensor import (
    NETWORK_SENSORS,
    CasambiBinarySensorEntity,
)
from custom_components.casambi_bt.config_flow import _validate_input
from custom_components.casambi_bt.const import (
    AUTO,
    CONF_AUXILIARY_GATEWAYS,
    CONF_BLUETOOTH_SOURCE,
    CONF_GATEWAY_ADDRESS,
    CONF_GATEWAY_FAILOVER,
    DOMAIN,
)
from custom_components.casambi_bt.gateway import Gateway, Receiver, client_for_source
from custom_components.casambi_bt.listeners import Listener, select_route
from custom_components.casambi_bt.network_events import DATA_NETWORK_EVENTS
from homeassistant.config_entries import SOURCE_RECONFIGURE
from homeassistant.const import CONF_ADDRESS, CONF_PASSWORD
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import area_registry, device_registry
from homeassistant.setup import async_setup_component

NETWORK = "11:22:33:44:55:66"
LOCAL = "00:00:00:00:00:01"
PROXY = "00:00:00:00:00:02"
PASSIVE = "00:00:00:00:00:03"
COMPONENT = "custom_components.casambi_bt"


def address(unit: int) -> str:
    """Return a synthetic peripheral address distinct from its network address."""
    return f"AA:BB:CC:DD:EE:{unit:02X}"


def row(unit=None, source=AUTO) -> dict:
    """Build the same pair of choices as the HA object selector."""
    return {
        CONF_GATEWAY_ADDRESS: AUTO if unit is None else address(unit),
        CONF_BLUETOOTH_SOURCE: source,
    }


def gateway(unit: int, local=None, proxy=None) -> Gateway:
    """Create one node with a different RSSI at each receiver."""
    receivers = [
        Receiver(source, name, signal)
        for source, name, signal in ((LOCAL, "USB", local), (PROXY, "Upstairs", proxy))
        if signal is not None
    ]
    receivers.sort(key=lambda receiver: -receiver.rssi)
    return Gateway(address(unit), unit, tuple(receivers))


def scanner(source, *, free=3, allocated=()):
    """Expose the HA scanner and current slot allocation contracts."""
    device = Mock(
        source=source,
        connectable=source != PASSIVE,
        connector=None,
        adapter_idx=None,
        _clients=set(),
    )
    device.name = {LOCAL: "USB", PROXY: "Upstairs", PASSIVE: "Observer"}[source]
    device.get_allocations.return_value = SimpleNamespace(
        slots=3, free=free, allocated=list(allocated)
    )
    return device


def path(unit, receiver, rssi=-60):
    """Provide one real BLEDevice along with the scanner that can reach it."""
    details = (
        {"source": receiver.source}
        if receiver.source == PROXY
        else {"path": "/org/bluez/hci1/dev_AA_BB_CC_DD_EE_02"}
    )
    advertisement = SimpleNamespace(rssi=rssi)
    device = BLEDevice(address(unit), "Node", details)
    receiver.get_discovered_device_advertisement_data.return_value = (
        device,
        advertisement,
    )
    return SimpleNamespace(
        ble_device=device, scanner=receiver, advertisement=advertisement
    )


@pytest.mark.parametrize("requested", [LOCAL, PROXY])
async def test_selected_backend_uses_only_the_pinned_path(requested) -> None:
    """Exercise HA's real Bleak wrapper from connect through slot tracking and cleanup."""
    local, proxy = scanner(LOCAL), scanner(PROXY)
    local_backend, proxy_backend = Mock(), Mock()
    for backend in (local_backend, proxy_backend):
        backend.return_value.connect = AsyncMock()
        backend.return_value.disconnect = AsyncMock()
    proxy.connector = Mock(client=proxy_backend)
    proxy.connector.can_connect.return_value = True
    paths = [path(2, local, -42), path(2, proxy, -81)]
    manager = Mock(shutdown=False)
    manager.async_scanner_devices_by_address.return_value = paths
    manager.async_scanner_by_source.side_effect = {LOCAL: local, PROXY: proxy}.get
    manager.async_allocate_connection_slot.return_value = True
    with (
        patch("habluetooth.wrappers.get_manager", return_value=manager),
        patch(
            "habluetooth.wrappers.get_platform_client_backend_type",
            return_value=(local_backend, "bluez"),
        ),
    ):
        cls = client_for_source(address(2), requested)
        # Pass the *other* device. HA must enforce the pin when it resolves the address.
        client = cls(paths[int(requested == LOCAL)].ble_device, _is_retry_client=True)
        await client.connect()
        target, other = (local, proxy) if requested == LOCAL else (proxy, local)
        backend, unused = (
            (local_backend, proxy_backend)
            if requested == LOCAL
            else (proxy_backend, local_backend)
        )
        assert backend.call_args.args[0] is paths[int(requested == PROXY)].ble_device
        assert client in target._clients and client not in other._clients  # noqa: SLF001
        backend.return_value.connect.assert_awaited_once()
        unused.assert_not_called()
        await client.disconnect()
        assert client not in target._clients  # noqa: SLF001
        backend.return_value.disconnect.assert_awaited_once()
        manager.async_allocate_connection_slot.return_value = False
        proxy.connector.can_connect.return_value = False
        with pytest.raises(BleakError, match="No available connection"):
            await cls(paths[0].ble_device, _is_retry_client=True).connect()
        manager.async_scanner_devices_by_address.return_value = [
            p for p in paths if p.scanner is other
        ]
        with pytest.raises(BleakError, match="No available connection"):
            await cls(paths[0].ble_device, _is_retry_client=True).connect()
        unused.assert_not_called()


@pytest.mark.parametrize(
    ("nodes", "areas", "expected"),
    [
        ([gateway(2, -39), gateway(3, -63)], {8: "hall", 2: "hall", 3: "kitchen"}, 3),
        ([gateway(2, -60), gateway(3, -67)], {8: "hall", 2: "hall", 3: "kitchen"}, 3),
        ([gateway(2, -60), gateway(3, -71)], {8: "hall", 2: "hall", 3: "kitchen"}, 2),
        ([gateway(2, -69), gateway(3, -76)], {8: "hall", 2: "hall", 3: "kitchen"}, 2),
        ([gateway(2, -82), gateway(3, -80)], {8: "hall", 3: "hall"}, 3),
        ([gateway(2, -64), gateway(3, -80, -70)], {}, 3),
        ([gateway(2, -64), gateway(3, -68)], {}, 2),
        ([gateway(2, -64, -66), gateway(3, -73)], {}, 2),
    ],
)
def test_auto_balances_reception_and_coverage(nodes, areas, expected) -> None:
    """Prefer a new area or receiver only among comparable, usable signals."""
    route = select_route(
        Listener(AUTO, AUTO),
        nodes,
        occupied={8},
        reserved={address(8)},
        areas=areas,
        receiver_use=Counter({LOCAL: 1}),
        available={LOCAL, PROXY},
    )
    assert route.unit == expected
    assert route.receiver.source == (PROXY if expected == 3 and not areas else LOCAL)


async def test_flow_multiple_rows_validation_removal_and_offline_pins(
    hass, enable_custom_integrations, mock_radio_setup
) -> None:
    """Run the HA reconfigure flow and round-trip N mixed automatic/manual choices."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Mesh",
        unique_id=NETWORK,
        data={
            CONF_ADDRESS: NETWORK,
            CONF_PASSWORD: "",
            CONF_GATEWAY_ADDRESS: address(8),
        },
    )
    entry.add_to_hass(hass)

    async def open_form():
        menu = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        )
        return await hass.config_entries.flow.async_configure(
            menu["flow_id"], {"next_step_id": "gateway"}
        )

    with (
        patch(
            f"{COMPONENT}.config_flow.async_get_gateways",
            return_value=[gateway(8, -50, -75), gateway(2, -65, -69), gateway(3, -61)],
        ) as discover,
        patch(
            f"{COMPONENT}.config_flow.async_current_scanners",
            return_value=[scanner(LOCAL), scanner(PROXY), scanner(PASSIVE)],
        ) as scanners,
        patch.object(
            hass.config_entries, "async_reload", new=AsyncMock(return_value=True)
        ),
    ):
        form = await open_form()
        assert form["type"] is FlowResultType.FORM
        schema = form["data_schema"]
        defaults = schema({})
        assert defaults[CONF_AUXILIARY_GATEWAYS] == []
        assert defaults[CONF_BLUETOOTH_SOURCE] == AUTO
        assert defaults[CONF_GATEWAY_FAILOVER] is False
        config = schema.schema[CONF_AUXILIARY_GATEWAYS].serialize()["selector"][
            "object"
        ]
        assert config["multiple"] is True
        assert all(field["default"] == AUTO for field in config["fields"].values())
        options = config["fields"][CONF_BLUETOOTH_SOURCE]["selector"]["select"][
            "options"
        ]
        assert {o["value"] for o in options} == {AUTO, LOCAL, PROXY}
        for invalid, problem in (
            ([row(8, PROXY)], "duplicate_gateway"),
            ([row(2), row(2, PROXY)], "duplicate_gateway"),
            ([row(3, PROXY)], "receiver_unavailable"),
        ):
            form = await hass.config_entries.flow.async_configure(
                form["flow_id"], {**row(8, LOCAL), CONF_AUXILIARY_GATEWAYS: invalid}
            )
            assert form["errors"] == {"base": problem}
        rows = [row(), row(2, PROXY), row(None, LOCAL), row()]
        done = await hass.config_entries.flow.async_configure(
            form["flow_id"],
            {
                **row(8, LOCAL),
                CONF_AUXILIARY_GATEWAYS: rows,
                CONF_GATEWAY_FAILOVER: True,
            },
        )
        assert done["type"] is FlowResultType.ABORT
        assert entry.data[CONF_BLUETOOTH_SOURCE] == LOCAL
        assert entry.data[CONF_AUXILIARY_GATEWAYS] == rows

        discover.return_value = []
        scanners.return_value = []
        form = await open_form()
        saved = form["data_schema"]({})
        assert saved == {
            **row(8, LOCAL),
            CONF_AUXILIARY_GATEWAYS: rows,
            CONF_GATEWAY_FAILOVER: True,
        }
        # A removed adapter can be unpinned without losing the saved node.
        done = await hass.config_entries.flow.async_configure(
            form["flow_id"], {**row(8), CONF_AUXILIARY_GATEWAYS: [row(2)]}
        )
        assert done["type"] is FlowResultType.ABORT
        assert entry.data[CONF_AUXILIARY_GATEWAYS] == [row(2)]
        form = await open_form()
        done = await hass.config_entries.flow.async_configure(
            form["flow_id"],
            {**row(8), CONF_AUXILIARY_GATEWAYS: [], CONF_GATEWAY_FAILOVER: False},
        )
        assert done["type"] is FlowResultType.ABORT
        assert entry.data[CONF_AUXILIARY_GATEWAYS] == []
        assert entry.data[CONF_BLUETOOTH_SOURCE] == AUTO
        assert entry.data[CONF_GATEWAY_FAILOVER] is False


async def test_pinned_primary_validation_and_reconnect_never_use_another_receiver(
    hass, event_manager
) -> None:
    """Probe and reconnect use the same path even when another adapter is stronger."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="network-a",
        data={CONF_ADDRESS: NETWORK, CONF_PASSWORD: "", **row(8, PROXY)},
    )
    entry.add_to_hass(hass)
    paths = [path(8, scanner(LOCAL), -43), path(8, scanner(PROXY), -70)]
    api = CasambiApi(hass, entry, NETWORK, "")
    api.casa = Mock(
        connected=True,
        connect=AsyncMock(),
        disconnect=AsyncMock(),
        networkId="mesh",
        networkName="Mesh",
        units=[],
        rawNetworkData={"network": {"protocolVersion": 11}},
    )
    with (
        patch(
            f"{COMPONENT}.gateway.bluetooth.async_scanner_devices_by_address",
            return_value=paths,
        ),
        patch(f"{COMPONENT}.config_flow.Casambi", return_value=api.casa),
        patch(f"{COMPONENT}.bluetooth.async_register_callback", return_value=Mock()),
    ):
        await _validate_input(hass, dict(entry.data), clear_session=False)
        await api.connect()
        assert api.casa.connect.await_count == 2
        for call in api.casa.connect.await_args_list:
            assert call.args[0] is paths[1].ble_device
            assert call.kwargs["bleakClientClass"] is not None
        paths.pop()
        with pytest.raises(ConfigEntryNotReady):
            await api.try_reconnect()
        assert api.casa.connect.await_count == 2
        await api.disconnect()


def runtime_api(hass, listeners, *, failover=False, source=AUTO) -> CasambiApi:
    """Set up a primary on #8 with specific auxiliary choices and a fake radio."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="network-a",
        title="Mesh",
        data={
            CONF_ADDRESS: NETWORK,
            CONF_PASSWORD: "",
            **row(8, source),
            CONF_GATEWAY_FAILOVER: failover,
            CONF_AUXILIARY_GATEWAYS: listeners,
        },
    )
    entry.add_to_hass(hass)
    api = CasambiApi(hass, entry, NETWORK, "")
    api.casa = Mock(
        connected=True,
        connect=AsyncMock(),
        disconnect=AsyncMock(),
        networkId="mesh",
        networkName="Mesh",
        units=[],
        rawNetworkData={"network": {"protocolVersion": 11}},
        connectionInfo={
            "address": address(8),
            "gateway_unit": 8,
            "protocol_mode": "evo",
        },
    )
    return api


@contextmanager
def radio(nodes, scanners):
    """Provide the primary device and a mutable set of auxiliary connection paths."""
    with (
        patch(
            f"{COMPONENT}.bluetooth.async_ble_device_from_address",
            side_effect=lambda h, addr, **kwargs: BLEDevice(addr, None, {}),
        ),
        patch(
            f"{COMPONENT}.bluetooth.async_register_callback", return_value=Mock()
        ) as register,
        patch(f"{COMPONENT}.gateway.async_get_gateways", return_value=nodes),
        patch(f"{COMPONENT}.listeners.async_get_gateways", return_value=nodes),
        patch(
            f"{COMPONENT}.gateway.bluetooth.async_current_scanners",
            return_value=scanners,
        ),
        patch(
            f"{COMPONENT}.listeners.async_device_on_source",
            side_effect=lambda h, addr, src: BLEDevice(addr, None, {}),
        ),
    ):
        yield register


async def test_primary_failover_takes_an_alternate_and_keeps_network_identity(
    hass, event_manager
) -> None:
    """A missing preferred node must not block control, even on a cold start."""
    api = runtime_api(hass, [row(2)], failover=True)
    nodes = [gateway(2, proxy=-51), gateway(28, proxy=-58), gateway(14, proxy=-72)]
    receivers = [scanner(PROXY)]
    attempts = []

    async def connect(device, **kwargs):
        unit = int(device.address[-2:], 16)
        assert kwargs["expectedUnit"] == unit
        attempts.append(unit)
        api.casa.connectionInfo.update(address=device.address, gateway_unit=unit)
        api.casa.connected = True

    async def listen(device, *, expectedUnit, bleakClientClass, onConnected):
        onConnected()
        await asyncio.Event().wait()

    api.casa.connectGateway = AsyncMock(side_effect=connect)
    api.casa.rawNetworkData = None
    api.casa.fetchNetwork = AsyncMock()
    api.casa.listenForSwitchPresses = AsyncMock(side_effect=listen)
    with radio(nodes, receivers):
        try:
            await api.connect()
            assert attempts == [28]
            api.casa.fetchNetwork.assert_awaited_once_with(
                NETWORK, "", forceOffline=True, preferCache=True
            )
            api.casa.rawNetworkData = {"network": {"protocolVersion": 11}}
            assert api.listeners.status()[0]["unit"] == 2
            assert api.conf_entry.data[CONF_GATEWAY_ADDRESS] == address(8)
            assert event_manager.status("network-a")["gateway_address"] == address(28)
            status = CasambiBinarySensorEntity(api, NETWORK_SENSORS[0])
            assert status.extra_state_attributes["primary_gateway"]["unit"] == 28
            assert status.extra_state_attributes["primary_gateway"]["failover_active"]
            nodes.append(gateway(8, proxy=-75))
            await api.async_health_check()
            assert attempts == [28]
            assert await api.try_reconnect()
            assert attempts == [28, 8]
            assert not status.extra_state_attributes["primary_gateway"][
                "failover_active"
            ]
            nodes[:] = [gateway(2, proxy=-61)]
            assert await api.try_reconnect()
            assert attempts[-1] == 2
            api.casa.fetchNetwork.assert_awaited_once()
            assert not api.listeners.status()[0]["connected"]
        finally:
            await api.disconnect()


async def test_primary_failover_retries_reachable_nodes_but_not_bad_credentials(
    hass, event_manager
) -> None:
    """A stale advertisement or interrupted handshake is local to one gateway."""
    api = runtime_api(hass, [], failover=True)
    nodes = [gateway(8, -71), gateway(2, -57), gateway(3, -64)]
    api.casa.connectGateway = AsyncMock(
        side_effect=[BluetoothError("offline"), ProtocolError("timeout"), None]
    )
    with radio(nodes, [scanner(LOCAL)]):
        try:
            await api.connect()
            assert [
                c.args[0].address for c in api.casa.connectGateway.await_args_list
            ] == [address(8), address(2), address(3)]
            assert event_manager.status("network-a")["gateway_address"] == address(3)
            api.casa.connectGateway.reset_mock()
            api.casa.connectGateway.side_effect = AuthenticationError(status_code=401)
            with pytest.raises(ConfigEntryAuthFailed):
                await api.try_reconnect()
            api.casa.connectGateway.assert_awaited_once()
        finally:
            await api.disconnect()


async def test_primary_failover_respects_receiver_pin_and_full_slots(
    hass, event_manager
) -> None:
    """Setup and runtime never borrow a different adapter when a receiver is pinned."""
    api = runtime_api(hass, [], failover=True, source=PROXY)
    api.casa.connectGateway = AsyncMock()
    local, proxy = scanner(LOCAL), scanner(PROXY, free=0)
    nodes = [gateway(8, -39), gateway(3, -43, -73), gateway(28, proxy=-58)]
    receivers = [local, proxy]
    with (
        radio(nodes, receivers),
        patch(f"{COMPONENT}.config_flow.Casambi", return_value=api.casa),
        patch(
            f"{COMPONENT}.gateway.bluetooth.async_scanner_devices_by_address",
            side_effect=lambda h, addr, **kwargs: [path(int(addr[-2:], 16), proxy)],
        ),
    ):
        try:
            with pytest.raises(ConfigEntryNotReady):
                await api.connect()
            api.casa.connectGateway.assert_not_awaited()
            proxy.get_allocations.return_value.free = 1
            await _validate_input(hass, dict(api.conf_entry.data), clear_session=False)
            await api.connect()
            assert api.casa.connectGateway.await_count == 2
            for attempt in api.casa.connectGateway.await_args_list:
                assert attempt.args[0].address == address(28)
                assert attempt.kwargs["bleakClientClass"] is not None
            receivers.remove(proxy)
            with pytest.raises(ConfigEntryNotReady):
                await api.try_reconnect()
            assert api.casa.connectGateway.await_count == 2
        finally:
            await api.disconnect()


async def test_primary_failover_wakes_only_for_its_own_network(
    hass, event_manager
) -> None:
    """A same-network alternate advertisement interrupts backoff without the old node."""
    api = runtime_api(hass, [], failover=True)
    nodes = [gateway(8, -57)]
    local = scanner(LOCAL)
    recovered = asyncio.Event()

    async def connect(device, **kwargs):
        api.casa.connected = True
        if device.address == address(28):
            recovered.set()

    api.casa.connectGateway = AsyncMock(side_effect=connect)
    with (
        radio(nodes, [local]) as register,
        patch(f"{COMPONENT}.RECONNECT_BACKOFF_SECONDS", (0.01, 30)),
    ):
        try:
            await api.connect()
            notify = register.call_args.args[1]
            assert register.call_args.args[2] == {
                "manufacturer_id": 963,
                "connectable": True,
            }
            nodes.clear()
            api.casa.connected = False
            api.casa.registerDisconnectCallback.call_args.args[0]()
            async with asyncio.timeout(1):
                while not api._gateway_was_missing:  # noqa: SLF001
                    await asyncio.sleep(0.01)
            nodes.append(gateway(28, -58))
            adv = SimpleNamespace(
                address=address(28),
                source=LOCAL,
                connectable=True,
                manufacturer_data={963: bytes(18) + bytes([28, 11]) + bytes(3)},
            )
            notify(adv, None)
            assert not api._reconnect_wakeup.is_set()  # noqa: SLF001
            adv.manufacturer_data[963] = (
                bytes(12)
                + bytes.fromhex(NETWORK.replace(":", ""))
                + bytes([28, 11])
                + bytes(3)
            )
            local.get_allocations.return_value.free = 0
            notify(adv, None)
            assert not api._reconnect_wakeup.is_set()  # noqa: SLF001
            local.get_allocations.return_value.free = 1
            notify(adv, None)
            await asyncio.wait_for(recovered.wait(), 1)
            assert api.available
            assert api.casa.connectGateway.await_count == 2
        finally:
            await api.disconnect()


@pytest.mark.parametrize("constrained", [row(None, LOCAL), row(3)])
async def test_flexible_receiver_leaves_the_only_slot_for_a_constrained_row(
    hass,
    event_manager,
    constrained,
) -> None:
    """A manual node with two paths can use the proxy when another row needs local."""
    api = runtime_api(hass, [row(2), constrained])
    nodes = [gateway(2, -48, -63), gateway(3, -61)]
    scanners = [scanner(LOCAL, free=1), scanner(PROXY, free=1)]

    async def listen(device, *, expectedUnit, bleakClientClass, onConnected):
        onConnected()
        await asyncio.Event().wait()

    api.casa.listenForSwitchPresses = AsyncMock(side_effect=listen)
    with radio(nodes, scanners):
        try:
            await api.connect()
            await hass.async_block_till_done()
            assert [(s["unit"], s["source"]) for s in api.listeners.status()] == [
                (2, PROXY),
                (3, LOCAL),
            ]
        finally:
            await api.disconnect()


async def test_auto_uses_the_casambi_devices_home_assistant_areas(
    hass, event_manager
) -> None:
    """Include the primary's room, but an offline pin leaves its room uncovered."""
    api = runtime_api(hass, [row(4, PROXY), row()])
    registry = device_registry.async_get(hass)
    areas = area_registry.async_get(hass)
    hall = areas.async_create("Hall")
    kitchen = areas.async_create("Kitchen")
    for unit, area in ((8, hall), (2, hall), (3, kitchen), (4, kitchen)):
        device = SimpleNamespace(deviceId=unit, uuid=f"lamp-{unit}")
        api.casa.units.append(device)
        registry.async_get_or_create(
            config_entry_id=api.conf_entry.entry_id,
            identifiers={(DOMAIN, device.uuid)},
            suggested_area=area.name,
        )

    async def listen(device, *, expectedUnit, bleakClientClass, onConnected):
        onConnected()
        await asyncio.Event().wait()

    api.casa.listenForSwitchPresses = AsyncMock(side_effect=listen)
    with radio([gateway(2, -54), gateway(3, -62), gateway(4, -52)], [scanner(LOCAL)]):
        try:
            await api.connect()
            await hass.async_block_till_done()
            assert [s["unit"] for s in api.listeners.status()] == [None, 3]
        finally:
            await api.disconnect()


async def test_multiple_listener_slots_respect_pins_capacity_and_primary_reconnect(
    hass, event_manager
) -> None:
    """Reserve manual targets, avoid busy receivers and drain old links before replacement."""
    api = runtime_api(hass, [row(), row(2, PROXY), row(None, LOCAL), row()])
    local = scanner(LOCAL, free=2, allocated=[address(8)])
    proxy = scanner(PROXY, free=1)
    passive = scanner(PASSIVE)
    nodes = [
        gateway(8, -40),
        gateway(2, -48, -76),
        gateway(3, -56, -61),
        gateway(4, -63, -51),
        gateway(5, -70, -68),
    ]
    open_links = set()
    started = asyncio.Queue()

    async def listen(device, *, expectedUnit, bleakClientClass, onConnected):
        assert device.address == address(expectedUnit)
        assert bleakClientClass is not None
        assert expectedUnit not in open_links
        open_links.add(expectedUnit)
        try:
            onConnected()
            started.put_nowait(expectedUnit)
            await asyncio.Event().wait()
        finally:
            open_links.remove(expectedUnit)

    api.casa.listenForSwitchPresses = AsyncMock(side_effect=listen)
    with radio(nodes, [local, proxy, passive]):
        try:
            await api.connect()
            async with asyncio.timeout(2):
                assert {await started.get() for _ in range(3)} == {2, 3, 4}
            sensor = CasambiBinarySensorEntity(api, NETWORK_SENSORS[0])
            assert sensor.is_on
            status = sensor.extra_state_attributes[CONF_AUXILIARY_GATEWAYS]
            assert [(s["unit"], s["source"]) for s in status] == [
                (4, LOCAL),
                (2, PROXY),
                (3, LOCAL),
                (None, None),
            ]
            assert api.casa.listenForSwitchPresses.await_count == 3
            # A primary reconnect owns a fresh listener set, even if receivers
            # vanish. Existing lights stay available with no auxiliary capacity.
            local.get_allocations.return_value.free = 0
            proxy.get_allocations.return_value.free = 0
            assert await api.try_reconnect()
            assert open_links == set()
            assert sensor.is_on
            assert not any(
                s["connected"]
                for s in sensor.extra_state_attributes[CONF_AUXILIARY_GATEWAYS]
            )
            assert api.casa.connect.await_count == 2
            assert api.casa.listenForSwitchPresses.await_count == 3
        finally:
            await api.disconnect()
    assert not api.listeners.tasks


@pytest.mark.parametrize("failover", [False, True])
async def test_primary_reclaims_the_last_proxy_slot_on_adapter_loss(
    hass, event_manager, failover
) -> None:
    """Lose the primary adapter while an auxiliary owns the only remaining slot."""
    api = runtime_api(hass, [row(2)], failover=failover)
    proxy = scanner(PROXY, free=1)
    local = scanner(LOCAL, free=1)
    scanners = [local, proxy]
    nodes = [gateway(8, -72), gateway(2, proxy=-58), gateway(28, proxy=-65)]
    allocation = proxy.get_allocations.return_value
    recovered, listening = asyncio.Event(), asyncio.Event()
    order = []

    async def connect(device, *args, **kwargs):
        assert kwargs["bleakClientClass"] is None
        if len(scanners) == 1:
            unit = 28 if failover else 8
            assert device.address == address(unit)
            assert allocation.free == 1
            allocation.free = 0
            allocation.allocated = [device.address]
            api.casa.connectionInfo.update(address=device.address, gateway_unit=unit)
            order.append("primary on proxy")
            recovered.set()
        else:
            assert device.address == address(8)
            local.get_allocations.return_value.free = 0
            local.get_allocations.return_value.allocated = [device.address]
        api.casa.connected = True

    async def listen(device, *, expectedUnit, bleakClientClass, onConnected):
        assert allocation.free == 1
        allocation.free = 0
        allocation.allocated.append(device.address)
        order.append("listener on proxy")
        onConnected()
        listening.set()
        try:
            await asyncio.Event().wait()
        finally:
            allocation.free = 1
            allocation.allocated.remove(device.address)
            order.append("listener released")

    api.casa.connectGateway = AsyncMock()
    connector = api.casa.connectGateway if failover else api.casa.connect
    connector.side_effect = connect
    api.casa.listenForSwitchPresses = AsyncMock(side_effect=listen)
    with (
        patch(f"{COMPONENT}.RECONNECT_BACKOFF_SECONDS", (0.01,)),
        radio(nodes, scanners),
    ):
        try:
            await api.connect()
            await asyncio.wait_for(listening.wait(), 1)
            listening.clear()
            scanners.remove(scanners[0])
            api.casa.connected = False
            api.casa.registerDisconnectCallback.call_args.args[0]()
            await asyncio.wait_for(recovered.wait(), 1)
            assert order == [
                "listener on proxy",
                "listener released",
                "primary on proxy",
            ]
            assert not api.listeners.status()[0]["connected"]
            assert api.casa.connectionInfo["gateway_unit"] == (28 if failover else 8)
            command = AsyncMock(return_value="sent")
            assert await api.async_send(command) == "sent"
            command.assert_awaited_once()
            allocation.free = 1
            await asyncio.wait_for(listening.wait(), 1)
            assert api.listeners.status()[0]["source"] == PROXY
            assert connector.await_count == 2
        finally:
            await api.disconnect()


async def test_failed_automatic_route_reselects_while_pinned_route_stays_online(
    hass, event_manager
) -> None:
    """A failed new link tries another node without touching a healthy sibling or control."""
    api = runtime_api(hass, [row(), row(2, LOCAL)])
    nodes = [gateway(2, -42), gateway(3, -51), gateway(4, -60)]
    attempts = []
    dropped = []
    ready = asyncio.Event()
    release = asyncio.Event()
    reconnected = asyncio.Event()
    unit_update = Mock()
    api.register_connection_listener(unit_update)
    status = CasambiBinarySensorEntity(api, NETWORK_SENSORS[0])
    status.hass = hass
    status.schedule_update_ha_state = Mock()
    await status.async_added_to_hass()

    async def listen(device, *, expectedUnit, bleakClientClass, onConnected):
        attempts.append(expectedUnit)
        if expectedUnit == 3:
            raise BluetoothError("synthetic connection failure")
        onConnected()
        try:
            if expectedUnit == 4:
                if attempts.count(4) == 1:
                    ready.set()
                    await release.wait()
                    return
                reconnected.set()
            await asyncio.Event().wait()
        finally:
            dropped.append(expectedUnit)

    api.casa.listenForSwitchPresses = AsyncMock(side_effect=listen)
    with (
        patch(f"{COMPONENT}.RECONNECT_BACKOFF_SECONDS", (0.01,)),
        radio(nodes, [scanner(LOCAL)]),
    ):
        try:
            await api.connect()
            await asyncio.wait_for(ready.wait(), 1)
            assert attempts == [2, 3, 4]
            assert dropped == []
            unit_update.reset_mock()
            status.schedule_update_ha_state.reset_mock()
            nodes[:] = [gateway(2, -42), gateway(4, -60)]
            release.set()
            await asyncio.wait_for(reconnected.wait(), 1)
            assert attempts == [2, 3, 4, 4]
            assert dropped == [4]
            assert api.available
            unit_update.assert_not_called()
            assert status.schedule_update_ha_state.call_count == 2
            api.casa.connect.assert_awaited_once()
            api.casa.disconnect.assert_not_awaited()
        finally:
            await status.async_will_remove_from_hass()
            await api.disconnect()
    assert sorted(dropped) == [2, 4, 4]


async def test_stopping_during_listener_handshake_closes_link_without_retry(
    hass,
    event_manager,
) -> None:
    """Cancel an unfinished GATT handshake even before a connected callback exists."""
    api = runtime_api(hass, [row(2)])
    pending, closed = asyncio.Event(), asyncio.Event()

    async def listen(*args, **kwargs):
        pending.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    api.casa.listenForSwitchPresses = AsyncMock(side_effect=listen)
    with radio([gateway(2, -51)], [scanner(LOCAL)]):
        await api.connect()
        await asyncio.wait_for(pending.wait(), 1)
        await api.async_handle_stop()
    assert closed.is_set()
    api.casa.listenForSwitchPresses.assert_awaited_once()
    api.casa.disconnect.assert_awaited_once()


async def test_inline_command_recovery_restarts_the_listeners(
    hass, event_manager
) -> None:
    """The library can recover a command before HA's reconnect loop gets a turn."""
    api = runtime_api(hass, [row(2)])
    starts = asyncio.Queue()
    in_use = set()

    async def listen(device, *, expectedUnit, bleakClientClass, onConnected):
        assert expectedUnit not in in_use
        in_use.add(expectedUnit)
        onConnected()
        starts.put_nowait(expectedUnit)
        try:
            await asyncio.Event().wait()
        finally:
            in_use.remove(expectedUnit)

    async def recovered_command():
        api.casa.connected = False
        api.casa.registerDisconnectCallback.call_args.args[0]()
        api.casa.connected = True
        return "sent"

    api.casa.listenForSwitchPresses = AsyncMock(side_effect=listen)
    with radio([gateway(2, -51)], [scanner(LOCAL)]):
        try:
            await api.connect()
            assert await asyncio.wait_for(starts.get(), 1) == 2
            assert await api.async_send(recovered_command) == "sent"
            assert await asyncio.wait_for(starts.get(), 1) == 2
            api.casa.connect.assert_awaited_once()
        finally:
            await api.disconnect()
    assert not in_use


@pytest.mark.parametrize("failure", [None, "transport", "disconnected"])
async def test_real_switch_delivery_archive_and_entry_reload(
    hass, tmp_path, enable_custom_integrations, mock_radio_setup, failure
) -> None:
    """Exercise the real HA bus, client, network decoder and archive with synthetic BLE."""
    failover = failure is not None
    hass.config.config_dir = str(tmp_path)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Mesh",
        data={
            CONF_ADDRESS: NETWORK,
            CONF_PASSWORD: "",
            **row(8),
            CONF_GATEWAY_FAILOVER: failover,
            CONF_AUXILIARY_GATEWAYS: [row(2)],
        },
    )
    entry.add_to_hass(hass)
    network = SimpleNamespace(
        _networkRevision=1,
        _networkName="Mesh",
        _id="synthetic",
        rawNetworkData={"network": {"protocolVersion": 11}},
        units=[],
        groups=[],
        scenes=[],
        disconnect=AsyncMock(),
    )
    clients = {}
    nodes = [gateway(8, -70), gateway(2, -60)]
    presses = []
    hass.bus.async_listen(
        f"{DOMAIN}_switch_event", lambda event: presses.append(event.data)
    )

    async def open_link(client):
        client._unit = int(client.address[-2:], 16)  # noqa: SLF001
        client._protocolMode = ProtocolMode.EVO  # noqa: SLF001
        client._gattClient = Mock(is_connected=True, disconnect=AsyncMock())  # noqa: SLF001
        clients[client.address] = client

    async def authenticate(client):
        client._connectionState = ConnectionState.AUTHENTICATED  # noqa: SLF001

    with (
        patch(
            "CasambiBt._casambi.Casambi._loadNetwork",
            new=AsyncMock(return_value=network),
        ) as load,
        patch.object(CasambiClient, "connect", open_link),
        patch.object(CasambiClient, "exchangeKey", new=AsyncMock()),
        patch.object(CasambiClient, "authenticate", authenticate),
        patch.object(CasambiClient, "send", autospec=True) as send,
        radio(nodes, [scanner(LOCAL)]),
        patch.object(
            hass.config_entries, "async_forward_entry_setups", new=AsyncMock()
        ),
        patch.object(
            hass.config_entries,
            "async_unload_platforms",
            new=AsyncMock(return_value=True),
        ),
    ):
        assert await async_setup_component(hass, DOMAIN, {})
        await hass.async_block_till_done()
        api = hass.data[DOMAIN][entry.entry_id]
        primary, listener = clients[address(8)], clients[address(2)]
        load.assert_awaited_once()
        await api.casa.setLevel(None, 90)
        send.assert_awaited_once()
        assert send.await_args.args[0] is primary
        frame = bytes.fromhex("0803 1e 1701 1706 0004 890002")
        distinct = bytes.fromhex("0803 1e 1702 1706 0005 890002")
        release = bytes.fromhex("0803 1e 1703 1706 0007 09000e")
        primary._parseSwitchEvent(frame, 7)  # noqa: SLF001
        listener._parseSwitchEvent(frame + distinct + release, 7)  # noqa: SLF001
        primary._parseSwitchEvent(release, 8)  # noqa: SLF001
        await hass.async_block_till_done()
        assert [(p["action"], p.get("listener_unit")) for p in presses] == [
            ("button_press", None),
            ("button_press", 2),
            ("button_release", None),
        ]
        assert presses[-1]["press_duration_ms"] == 140
        manager = hass.data[DATA_NETWORK_EVENTS]
        await manager.flush()
        saved = (await manager.store.query(entry.entry_id, {}, upper=3))["events"]
        assert [(e["input_action"], e.get("listener_unit")) for e in saved] == [
            ("release", None),
            ("press", 2),
            ("press", None),
        ]
        assert manager.status(entry.entry_id)["connection"]["gateway_unit"] == 8
        if failover:
            # The command failed before delivery. Only the replacement controller retries it.
            nodes[:] = [gateway(28, -55), gateway(2, -60)]
            send.reset_mock()

            async def fail_once(client, packet):
                if send.await_count > 1:
                    return
                if failure == "transport":
                    raise BluetoothError("adapter lost")
                client._on_disconnect(client._gattClient)  # noqa: SLF001
                raise ConnectionStateError(
                    ConnectionState.AUTHENTICATED, ConnectionState.NONE
                )

            send.side_effect = fail_once
            await api.async_send(lambda: api.casa.setLevel(None, 42))
            assert [call.args[0] for call in send.await_args_list] == [
                primary,
                clients[address(28)],
            ]
            assert not primary.is_link_alive and not listener.is_link_alive
            assert clients[address(2)].is_link_alive
            assert manager.status(entry.entry_id)["connection"]["gateway_unit"] == 28
            assert manager.status(entry.entry_id)["gateway_address"] == address(28)
            load.assert_awaited_once()
            # A relay can deliver another copy during a fast handover.
            clients[address(28)]._parseSwitchEvent(distinct, 1)  # noqa: SLF001
            await hass.async_block_till_done()
            assert len(presses) == 3
            next_press = bytes.fromhex("0803 1e 1704 1706 0005 890002")
            clients[address(28)]._parseSwitchEvent(next_press, 2)  # noqa: SLF001
            await hass.async_block_till_done()
            assert len(presses) == 4
            assert presses[-1]["action"] == "button_press"
            nodes.append(gateway(8, -70))

        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_AUXILIARY_GATEWAYS: []}
        )
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert not listener.is_link_alive
        assert not primary.is_link_alive
        assert hass.data[DOMAIN][entry.entry_id].listeners is None
        assert clients[address(8)].is_link_alive
        assert await hass.config_entries.async_unload(entry.entry_id)
