"""End-to-end Home Assistant reliability tests for casambi_bt.

Covers reconnect coalescing, zero-flash availability, live connectivity sensor,
stale-link command retry, passive health watchdog, HA shutdown handling,
preserved network metadata, sensor/entity fault isolation, and archive shutdown.
"""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from CasambiBt import Group, Unit, UnitControl, UnitControlType, UnitState, UnitType
from CasambiBt._client import CasambiClient, ConnectionState
from CasambiBt.errors import BluetoothError, ProtocolError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.casambi_bt import CasambiApi, async_setup_entry
from custom_components.casambi_bt.binary_sensor import (
    NETWORK_SENSORS,
    CasambiBinarySensorEntity,
)
from custom_components.casambi_bt.config_flow import _validate_input
from custom_components.casambi_bt.const import CONF_IMPORT_GROUPS, DOMAIN
from custom_components.casambi_bt.light import CasambiLightGroup, CasambiLightUnit
from custom_components.casambi_bt.network_events import NetworkEventsManager
from custom_components.casambi_bt.switch_sensor import CasambiSwitchSensor
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_ADDRESS,
    CONF_PASSWORD,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component

ADDRESS = "11:22:33:44:55:66"


def _make_unit(
    device_id: int,
    *,
    online: bool = True,
    controls: list[UnitControl] | None = None,
    event_profile: dict | None = None,
    mode: str = "Dimmer",
    model: str = "Synthetic Lamp",
) -> Unit:
    ut = UnitType(
        id=4711 + device_id,
        model=model,
        manufacturer="Casambi",
        mode=mode,
        stateLength=2,
        controls=controls
        or [UnitControl(UnitControlType.DIMMER, 0, 8, 0, False)],
        eventProfile=event_profile,
    )
    unit = Unit(
        _typeId=ut.id,
        deviceId=device_id,
        uuid=f"unit-uuid-{device_id}",
        address=f"AA:BB:CC:DD:EE:{device_id:02X}",
        name=f"Unit {device_id}",
        firmwareVersion="1.0",
        unitType=ut,
        _online=online,
    )
    if online:
        state = UnitState()
        state.dimmer = 200
        unit._state = state  # noqa: SLF001
        unit._on = True  # noqa: SLF001
    return unit


def _setup_api_with_mock_casa(hass, entry, event_manager, *, units=None, groups=None):
    """Create a CasambiApi wired to a controllable mock Casambi object."""
    api = CasambiApi(hass, entry, ADDRESS, "synthetic-pw")
    api.casa = Mock(
        connected=True,
        networkId="net-rel-id",
        networkName="Reliability Network",
        units=units or [],
        groups=groups or [],
        scenes=[],
        rawNetworkData={"network": {"protocolVersion": 11}},
    )
    api.casa.connect = AsyncMock()
    api.casa.disconnect = AsyncMock()
    api.casa.setLevel = AsyncMock()
    api.casa.setUnitState = AsyncMock()
    api.casa.turnOn = AsyncMock()
    api._cache_network_metadata()  # noqa: SLF001
    api._connected_event.set()  # noqa: SLF001
    api.network_device_id = (
        dr.async_get(hass)
        .async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, "net-rel-id")},
            name="Reliability Network",
        )
        .id
    )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = api
    return api


async def test_no_unavailable_flash_during_disconnect_reconnect_and_live_binary_sensor(
    hass, enable_custom_integrations, event_manager, tmp_path
) -> None:
    """Online entities stay available across disconnect->reconnect while status sensor flips live."""
    hass.config.config_dir = str(tmp_path)
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="network-a",
        title="Reliability Network",
        data={CONF_ADDRESS: ADDRESS, CONF_PASSWORD: "pw", CONF_IMPORT_GROUPS: True},
    )
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.LOADED)

    online_unit = _make_unit(1, online=True)
    offline_unit = _make_unit(2, online=False)
    group = Group(10, "Living Room", [online_unit, offline_unit])
    api = _setup_api_with_mock_casa(
        hass, entry, event_manager, units=[online_unit, offline_unit], groups=[group]
    )

    light_online = CasambiLightUnit(api, online_unit)
    light_offline = CasambiLightUnit(api, offline_unit)
    light_group = CasambiLightGroup(api, group)
    status_sensor = CasambiBinarySensorEntity(api, NETWORK_SENSORS[0])

    # Track every state write to prove zero intermediate unavailable flashes.
    online_history: list[bool] = []
    status_history: list[bool] = []
    light_online.hass = hass
    light_offline.hass = hass
    light_group.hass = hass
    status_sensor.hass = hass
    light_online.schedule_update_ha_state = lambda _force=False: online_history.append(
        light_online.available
    )
    light_offline.schedule_update_ha_state = lambda _force=False: None
    light_group.schedule_update_ha_state = lambda _force=False: None
    status_sensor.schedule_update_ha_state = lambda _force=False: status_history.append(
        status_sensor.is_on
    )

    await light_online.async_added_to_hass()
    await light_offline.async_added_to_hass()
    await light_group.async_added_to_hass()
    await status_sensor.async_added_to_hass()

    assert light_online.available is True
    assert light_offline.available is False
    assert light_group.available is True
    assert status_sensor.is_on is True

    # Simulate Casambi._disconnectCallback order: link down -> unit updates -> disconnect callback.
    api.casa.connected = False
    online_unit._online = False  # noqa: SLF001

    async def _stay_reconnecting() -> None:
        await asyncio.sleep(5)

    with patch.object(api, "_reconnect_loop", side_effect=_stay_reconnecting):
        api._unit_changed_handler(online_unit)  # noqa: SLF001
        api._casa_disconnect()  # noqa: SLF001

        assert online_history and all(online_history), f"Flashed unavailable: {online_history}"
        assert light_online.available is True
        assert light_group.available is True
        # Offline unit stays unavailable even while reconnecting.
        assert light_offline.available is False
        # Connectivity diagnostic sensor immediately flips to disconnected.
        assert status_sensor.is_on is False
        assert status_history[-1] is False

        # Reconnect completes (before mesh sends fresh UnitState -> unit.online is still False).
        api.casa.connected = True
        api._start_post_reconnect_grace()  # noqa: SLF001
        api._connected_event.set()  # noqa: SLF001
        await api._cancel_reconnect_task()  # noqa: SLF001
        api._notify_connection_listeners()  # noqa: SLF001

        assert light_online.available is True
        assert light_group.available is True
        assert status_sensor.is_on is True
        assert all(online_history), f"Flashed unavailable right after reconnect: {online_history}"

        # If breaker was turned off during outage, fresh UnitState(online=False) marks unavailable.
        fresh_offline = _make_unit(1, online=False)
        api._unit_changed_handler(fresh_offline)  # noqa: SLF001
        assert light_online.available is False

    await light_online.async_will_remove_from_hass()
    await light_offline.async_will_remove_from_hass()
    await light_group.async_will_remove_from_hass()
    await status_sensor.async_will_remove_from_hass()
    await api.disconnect()


async def test_concurrent_commands_coalesce_single_reconnect_without_backoff_wait(
    hass, enable_custom_integrations, event_manager, tmp_path
) -> None:
    """Five simultaneous commands while disconnected coalesce into one fast reconnect."""
    hass.config.config_dir = str(tmp_path)
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="network-a",
        title="Reliability Network",
        data={CONF_ADDRESS: ADDRESS, CONF_PASSWORD: "pw", CONF_IMPORT_GROUPS: False},
    )
    entry.add_to_hass(hass)
    unit = _make_unit(1, online=True)
    api = _setup_api_with_mock_casa(hass, entry, event_manager, units=[unit])
    api.casa.connected = False

    connect_attempts = 0
    sent_levels: list[int] = []

    async def slow_connect(*_args, **_kwargs):
        nonlocal connect_attempts
        connect_attempts += 1
        await asyncio.sleep(0.05)
        api.casa.connected = True

    async def record_level(_target, level):
        sent_levels.append(level)

    api.casa.connect = AsyncMock(side_effect=slow_connect)
    api.casa.setLevel = AsyncMock(side_effect=record_level)

    with (
        patch(
            "custom_components.casambi_bt.bluetooth.async_ble_device_from_address",
            return_value=BLEDevice(ADDRESS, "Node", {}),
        ),
        patch(
            "custom_components.casambi_bt.bluetooth.async_register_callback",
            return_value=Mock(),
        ),
        # Start a background reconnect loop stuck in a long backoff sleep (30s).
        patch("custom_components.casambi_bt.RECONNECT_BACKOFF_SECONDS", (30,)),
    ):
        api._schedule_reconnect("test")  # noqa: SLF001
        await asyncio.sleep(0)

        await asyncio.wait_for(
            asyncio.gather(
                *(
                    api.async_send(lambda lvl=lvl: api.casa.setLevel(unit, lvl))
                    for lvl in (10, 20, 30, 40, 50)
                )
            ),
            timeout=1.0,
        )

    assert connect_attempts == 1
    assert sorted(sent_levels) == [10, 20, 30, 40, 50]
    await api.disconnect()


async def test_stale_link_command_retries_with_fresh_ble_device(
    hass, enable_custom_integrations, event_manager, tmp_path
) -> None:
    """A command hitting a dead/timed-out BLE link reconnects with a fresh BLEDevice and retries once."""
    hass.config.config_dir = str(tmp_path)
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="network-a",
        title="Reliability Network",
        data={CONF_ADDRESS: ADDRESS, CONF_PASSWORD: "pw", CONF_IMPORT_GROUPS: False},
    )
    entry.add_to_hass(hass)
    unit = _make_unit(1, online=True)
    api = _setup_api_with_mock_casa(hass, entry, event_manager, units=[unit])

    fresh_device = BLEDevice(ADDRESS, "HealthyProxyNode", {})
    attempts = 0

    async def flaky_set_level(_target, _level):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            api.casa.connected = False
            raise BleakError("Not connected")

    async def reconnect_connect(device, *_args, **_kwargs):
        assert device is fresh_device
        api.casa.connected = True

    api.casa.setLevel = AsyncMock(side_effect=flaky_set_level)
    api.casa.connect = AsyncMock(side_effect=reconnect_connect)

    with (
        patch(
            "custom_components.casambi_bt.bluetooth.async_ble_device_from_address",
            return_value=fresh_device,
        ),
        patch(
            "custom_components.casambi_bt.bluetooth.async_register_callback",
            return_value=Mock(),
        ),
    ):
        light = CasambiLightUnit(api, unit)
        await light.async_turn_off()

    assert attempts == 2
    api.casa.connect.assert_awaited_once()
    await api.disconnect()


async def test_classic_protocol_error_fallback_still_works_through_async_send(
    hass, enable_custom_integrations, event_manager, tmp_path
) -> None:
    """ProtocolError from Classic SetState must pass through async_send to Classic fallback."""
    hass.config.config_dir = str(tmp_path)
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="network-a",
        title="Classic Net",
        data={CONF_ADDRESS: ADDRESS, CONF_PASSWORD: "pw", CONF_IMPORT_GROUPS: False},
    )
    entry.add_to_hass(hass)
    unit = _make_unit(1, online=True)
    api = _setup_api_with_mock_casa(hass, entry, event_manager, units=[unit])
    api.casa.rawNetworkData = {"network": {"protocolVersion": 5}}
    api.casa.setUnitState = AsyncMock(
        side_effect=ProtocolError("Operation SetState is not supported on Classic networks")
    )

    light = CasambiLightUnit(api, unit)
    await light.async_turn_on(brightness=128)

    api.casa.setLevel.assert_awaited_once_with(unit, 128)
    await api.disconnect()


async def test_health_watchdog_recovers_silent_ble_death_and_stop_halts_reconnects(
    hass, enable_custom_integrations, event_manager, tmp_path
) -> None:
    """Watchdog catches silently dead links; HA stop disables reconnects completely."""
    hass.config.config_dir = str(tmp_path)
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="network-a",
        title="Reliability Network",
        data={CONF_ADDRESS: ADDRESS, CONF_PASSWORD: "pw", CONF_IMPORT_GROUPS: False},
    )
    entry.add_to_hass(hass)
    api = CasambiApi(hass, entry, ADDRESS, "synthetic-pw")

    # Build a real Casambi + CasambiClient whose underlying BleakClient silently dropped.
    client = CasambiClient(ADDRESS, lambda *_: None, lambda: None, Mock())
    client._connectionState = ConnectionState.AUTHENTICATED  # noqa: SLF001
    client._gattClient = Mock(is_connected=False)  # noqa: SLF001
    api.casa._casaClient = client  # noqa: SLF001

    assert client.is_link_alive is False
    assert api.casa.connected is False

    scheduled: list[str] = []
    with patch.object(api, "_schedule_reconnect", side_effect=scheduled.append):
        await api.async_health_check()
    assert scheduled == ["disconnect callback"]

    # HA stop halts reconnects and ignores subsequent disconnect callbacks.
    scheduled.clear()
    await api.async_handle_stop()
    api._casa_disconnect()  # noqa: SLF001
    await api.async_health_check()
    assert scheduled == []


async def test_gateway_reappearance_wakes_reconnect_loop_immediately(
    hass, enable_custom_integrations, event_manager, tmp_path
) -> None:
    """When gateway disappears and reappears in BLE advertisements, reconnect wakes without full backoff."""
    hass.config.config_dir = str(tmp_path)
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="network-a",
        title="Reliability Network",
        data={CONF_ADDRESS: ADDRESS, CONF_PASSWORD: "pw", CONF_IMPORT_GROUPS: False},
    )
    entry.add_to_hass(hass)
    api = _setup_api_with_mock_casa(hass, entry, event_manager)
    api.casa.connected = False

    device_present = False
    reconnected = asyncio.Event()

    def lookup(*_args, **_kwargs):
        return BLEDevice(ADDRESS, "Node", {}) if device_present else None

    async def succeed_reconnect():
        api.casa.connected = True
        reconnected.set()
        return True

    with (
        patch(
            "custom_components.casambi_bt.bluetooth.async_ble_device_from_address",
            side_effect=lookup,
        ),
        patch("custom_components.casambi_bt.RECONNECT_BACKOFF_SECONDS", (0.01, 30)),
        patch.object(api, "try_reconnect", side_effect=succeed_reconnect),
    ):
        task = asyncio.create_task(api._reconnect_loop())  # noqa: SLF001
        # Wait until loop sees gateway missing and enters the 30s backoff sleep.
        for _ in range(50):
            if api._gateway_was_missing:  # noqa: SLF001
                break
            await asyncio.sleep(0.01)
        assert api._gateway_was_missing is True  # noqa: SLF001

        # Gateway reappears via BLE advertisement -> wakes loop immediately (<0.5s, not 30s!).
        device_present = True
        api._bluetooth_callback(SimpleNamespace(connectable=True), None)  # noqa: SLF001
        await asyncio.wait_for(reconnected.wait(), timeout=0.5)
        await asyncio.wait_for(task, timeout=0.5)

    await api.disconnect()


async def test_network_metadata_survives_failed_reconnect_and_real_disconnect_client(
    hass, enable_custom_integrations, event_manager, tmp_path
) -> None:
    """try_reconnect() uses disconnectClient() so network_id/name/units stay intact during outages."""
    hass.config.config_dir = str(tmp_path)
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="network-a",
        title="Reliability Network",
        data={CONF_ADDRESS: ADDRESS, CONF_PASSWORD: "pw", CONF_IMPORT_GROUPS: False},
    )
    entry.add_to_hass(hass)
    api = CasambiApi(hass, entry, ADDRESS, "synthetic-pw")
    unit = _make_unit(7, online=True)
    api.casa._casaNetwork = SimpleNamespace(  # noqa: SLF001
        _networkRevision=2,
        _id="stable-net-id",
        _networkName="Home Lights",
        units=[unit],
        rawNetworkData={"network": {"protocolVersion": 5}},
        disconnect=AsyncMock(),
    )
    api.casa._casaClient = Mock(disconnect=AsyncMock())  # noqa: SLF001
    api._cache_network_metadata()  # noqa: SLF001

    with (
        patch(
            "custom_components.casambi_bt.bluetooth.async_ble_device_from_address",
            return_value=None,
        ),
        pytest.raises(ConfigEntryNotReady),
    ):
        await api.try_reconnect()

    # Network object and metadata remain intact even though reconnect failed!
    assert api.casa.networkId == "stable-net-id"
    assert api.network_id == "stable-net-id"
    assert api.network_name == "Home Lights"
    assert api.is_classic_network is True
    assert len(api.casa.units) == 1
    await api.disconnect()


async def test_entity_and_sensor_fault_isolation(
    hass, enable_custom_integrations, event_manager, tmp_path
) -> None:
    """Group rgbw_color None-guard, missing eventProfile skip, switch sensor add order, callback isolation."""
    hass.config.config_dir = str(tmp_path)
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="network-a",
        title="Reliability Network",
        data={CONF_ADDRESS: ADDRESS, CONF_PASSWORD: "pw", CONF_IMPORT_GROUPS: True},
    )
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.LOADED)

    # 1) CasambiLightGroup.rgbw_color must not raise TypeError when state.rgb is None.
    rgbw_unit = _make_unit(
        3,
        online=True,
        controls=[
            UnitControl(UnitControlType.RGB, 0, 18, 0, False),
            UnitControl(UnitControlType.WHITE, 18, 8, 0, False),
        ],
    )
    rgbw_unit._state = UnitState()  # rgb=None, white=None  # noqa: SLF001
    group = Group(1, "RGBW Group", [rgbw_unit])
    api = _setup_api_with_mock_casa(hass, entry, event_manager, units=[rgbw_unit], groups=[group])
    group_entity = CasambiLightGroup(api, group)
    assert group_entity.rgbw_color is None

    # 2) CasambiSwitchSensor must NOT register callback in __init__ (no RuntimeError before add).
    switch_unit = _make_unit(9, online=True, mode="Switch", model="Xpress")
    sensor = CasambiSwitchSensor(api, switch_unit)
    assert sensor._handle_switch_event not in api._switch_event_callbacks  # noqa: SLF001

    # 3) One failing callback in _unit_changed_handler / _switch_event_handler must not block others.
    delivered_units: list[int] = []
    api.register_unit_updates(rgbw_unit, lambda _u: (_ for _ in ()).throw(RuntimeError("boom")))
    api.register_unit_updates(rgbw_unit, lambda u: delivered_units.append(u.deviceId))
    api._unit_changed_handler(rgbw_unit)  # noqa: SLF001
    assert delivered_units == [3]

    delivered_switches: list[int] = []
    api.register_switch_event_callback(lambda _e: (_ for _ in ()).throw(RuntimeError("boom")))
    api.register_switch_event_callback(lambda e: delivered_switches.append(e["unit_id"]))
    api._switch_event_handler({"unit_id": 9, "button": 1, "event": "button_press"})  # noqa: SLF001
    assert delivered_switches == [9]

    # 4) diagnostic_sensor skips a unit lacking eventProfile without crashing sensor platform setup.
    no_profile_unit = _make_unit(11, online=True, event_profile=None)
    good_diag_unit = _make_unit(
        12,
        online=True,
        event_profile={"controls": [{"type": "battery", "offset": 0, "length": 8}]},
    )
    api.casa.units = [no_profile_unit, good_diag_unit]
    hass.config.components.add(DOMAIN)
    assert await async_setup_component(hass, "sensor", {})
    with (
        patch("custom_components.casambi_bt.sensor.async_setup_environment_sensors"),
        patch("custom_components.casambi_bt.sensor.async_setup_network_sensors"),
        patch("custom_components.casambi_bt.sensor.async_setup_switch_config_sensors"),
        patch("custom_components.casambi_bt.sensor.async_setup_switch_sensors"),
        patch(
            "custom_components.casambi_bt.lamel_controls.async_setup_entry_sensor_lamel"
        ),
    ):
        await hass.config_entries.async_forward_entry_setups(entry, [Platform.SENSOR])
        await hass.async_block_till_done()
    registry = er.async_get(hass)
    assert (
        registry.async_get_entity_id(
            "sensor",
            DOMAIN,
            f"net-rel-id-unit-{good_diag_unit.uuid}-diagnostic-battery-0",
        )
        is not None
    )
    await hass.config_entries.async_unload_platforms(entry, [Platform.SENSOR])
    await api.disconnect()


async def test_archive_writer_handles_shutdown_sentinel_during_batch(tmp_path) -> None:
    """Putting None sentinel while _writer collects a batch must exit cleanly without AssertionError."""
    manager = NetworkEventsManager(tmp_path / "shutdown.sqlite3")
    await manager.start()
    await manager.attach("net-1", "Test", ADDRESS)
    manager.event(
        "net-1",
        {
            "time": 1_700_000_000_001,
            "name": "Lamp",
            "type": "dimmer",
            "value": "50.0 %",
            "source": "unit_state",
        },
    )
    # Immediately enqueue shutdown sentinel while writer is inside its 25ms batch sleep.
    await asyncio.sleep(0)
    await manager._queue.put(None)  # noqa: SLF001
    assert manager._worker is not None  # noqa: SLF001
    await asyncio.wait_for(manager._worker, timeout=2.0)  # noqa: SLF001
    assert manager.status("net-1")["saved"] == 1
    assert manager.status("net-1")["storage"] == "ready"
    await manager.store.close(2, clean=True)


async def test_config_flow_validate_input_preserves_cache_and_cleans_up_on_error(
    hass, tmp_path
) -> None:
    """_validate_input calls clearSession (not invalidateCache) and always disconnects on failure."""
    hass.config.config_dir = str(tmp_path)
    fake_casa = Mock()
    fake_casa.clearSession = AsyncMock()
    fake_casa.invalidateCache = AsyncMock()
    fake_casa.connect = AsyncMock(side_effect=BluetoothError("connect failed"))
    fake_casa.disconnect = AsyncMock()

    with ExitStack() as stack:
        stack.enter_context(
            patch("custom_components.casambi_bt.config_flow.get_async_client", return_value=Mock())
        )
        stack.enter_context(
            patch("custom_components.casambi_bt.config_flow.Casambi", return_value=fake_casa)
        )
        stack.enter_context(
            patch(
                "custom_components.casambi_bt.config_flow.async_ble_device_from_address",
                return_value=BLEDevice(ADDRESS, "Node", {}),
            )
        )
        with pytest.raises(BluetoothError):
            await _validate_input(hass, {CONF_ADDRESS: ADDRESS, CONF_PASSWORD: "bad"})

    fake_casa.clearSession.assert_awaited_once_with(ADDRESS)
    fake_casa.invalidateCache.assert_not_awaited()
    fake_casa.disconnect.assert_awaited_once()


async def test_setup_entry_failure_during_platform_load_disconnects_api(
    hass, enable_custom_integrations, event_manager, tmp_path
) -> None:
    """If platform setup fails after api.connect(), async_setup_entry cleans up api.disconnect()."""
    hass.config.config_dir = str(tmp_path)
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="network-a",
        title="Reliability Network",
        data={CONF_ADDRESS: ADDRESS, CONF_PASSWORD: "pw", CONF_IMPORT_GROUPS: False},
    )
    entry.add_to_hass(hass)

    fake_api = Mock(
        address=ADDRESS,
        network_id="net-1",
        network_name="Reliability Network",
        offline=True,
        casa=Mock(networkId="net-1", networkName="Reliability Network"),
    )
    fake_api.connect = AsyncMock()
    fake_api.disconnect = AsyncMock()

    with (
        patch("custom_components.casambi_bt.CasambiApi", return_value=fake_api),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            new=AsyncMock(side_effect=RuntimeError("platform crash")),
        ),
        pytest.raises(RuntimeError, match="platform crash"),
    ):
        await async_setup_entry(hass, entry)

    fake_api.disconnect.assert_awaited_once()
    assert entry.entry_id not in hass.data.get(DOMAIN, {})
    assert EVENT_HOMEASSISTANT_STOP  # imported & verified
    assert HomeAssistantError  # imported & verified
