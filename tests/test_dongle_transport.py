"""Dual-path transport tests: Bluetooth (BLE GATT) vs nRF52840 USB RF Mesh Dongle."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock, patch

from CasambiBt import DongleInfo
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.casambi_bt import CasambiApi
from custom_components.casambi_bt.backup import (
    async_create_backup,
    async_restore_backup,
)
from custom_components.casambi_bt.config_flow import _validate_input
from custom_components.casambi_bt.const import (
    AUTO,
    CONF_AUXILIARY_GATEWAYS,
    CONF_BLUETOOTH_SOURCE,
    CONF_DONGLE_PORT,
    CONF_DONGLE_TX_ENABLED,
    CONF_DONGLE_UNIT_ID,
    CONF_GATEWAY_ADDRESS,
    CONF_IMPORT_GROUPS,
    CONF_TRANSPORT,
    DOMAIN,
    TRANSPORT_BLUETOOTH,
    TRANSPORT_DONGLE,
)
from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER
from homeassistant.const import CONF_ADDRESS, CONF_PASSWORD
from homeassistant.data_entry_flow import FlowResultType

ADDRESS = "11:22:33:44:55:66"
DONGLE_PORT = "/dev/serial/by-id/usb-Casambi_RF_Mesh_Dongle-if00"
LISTENERS = [{CONF_GATEWAY_ADDRESS: AUTO, CONF_BLUETOOTH_SOURCE: "proxy-a"}]


async def test_dongle_api_connect_and_reconnect_skip_bluetooth(
    hass, event_manager, tmp_path
) -> None:
    """Dongle entries connect and reconnect directly via donglePort without BLE APIs."""
    hass.config.config_dir = str(tmp_path)
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="network-a",
        title="Dongle Network",
        unique_id=ADDRESS,
        data={
            CONF_ADDRESS: ADDRESS,
            CONF_PASSWORD: "",
            CONF_IMPORT_GROUPS: True,
            CONF_TRANSPORT: TRANSPORT_DONGLE,
            CONF_AUXILIARY_GATEWAYS: LISTENERS,
            CONF_DONGLE_PORT: DONGLE_PORT,
            CONF_DONGLE_TX_ENABLED: True,
            CONF_DONGLE_UNIT_ID: 248,
        },
    )
    entry.add_to_hass(hass)

    api = CasambiApi(hass, entry, ADDRESS, "")
    assert api.is_dongle_transport is True
    assert api.dongle_port == DONGLE_PORT
    assert api.dongle_unit_id == 248
    assert api.dongle_tx_enabled is True
    assert api.offline is True

    api.casa = Mock(
        connected=False,
        networkId="net-dongle",
        networkName="Dongle Network",
        units=[],
        groups=[],
        scenes=[],
        rawNetworkData={"network": {"protocolVersion": 11}},
    )

    async def _fake_connect(*args, **kwargs):
        api.casa.connected = True

    api.casa.connect = AsyncMock(side_effect=_fake_connect)
    api.casa.disconnect = AsyncMock()

    with (
        patch(
            "custom_components.casambi_bt.bluetooth.async_ble_device_from_address",
            side_effect=AssertionError("BLE lookup must not run in dongle mode"),
        ),
        patch(
            "custom_components.casambi_bt.bluetooth.async_register_callback",
            side_effect=AssertionError("BLE callback must not register in dongle mode"),
        ),
    ):
        await api.connect()

    assert api.available is True
    assert api.listeners is None
    api.casa.connect.assert_awaited_once()
    call_args, call_kwargs = api.casa.connect.call_args
    assert call_args == (ADDRESS, "")
    assert call_kwargs["donglePort"] == DONGLE_PORT
    assert call_kwargs["dongleUnitId"] == 248
    assert call_kwargs["dongleTxEnabled"] is True
    assert call_kwargs["forceOffline"] is True
    assert call_kwargs["preferCache"] is True

    await api.disconnect()


async def test_config_flow_two_level_cloud_then_dongle(
    hass, enable_custom_integrations, mock_radio_setup
) -> None:
    """Level 1 picks source (cloud/backup), Level 2 picks transport (BLE/RF Mesh)."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["cloud", "backup"]

    fake_ports = [
        DongleInfo(
            device=DONGLE_PORT,
            description="Casambi RF Mesh Dongle",
            vid=0x1209,
            pid=0xCA5A,
            serial_number="SN1",
            manufacturer="CasambiBT",
            is_casambi_dongle=True,
        )
    ]

    with (
        patch(
            "custom_components.casambi_bt.config_flow._validate_cloud_input",
            new=AsyncMock(
                return_value={
                    "title": "Test Mesh",
                    "id": ADDRESS,
                    "unit_names": {1: "Ceiling"},
                }
            ),
        ) as cloud_mock,
        patch(
            "custom_components.casambi_bt.config_flow._discover_dongle_ports",
            return_value=fake_ports,
        ),
        patch(
            "custom_components.casambi_bt.config_flow._validate_input",
            new=AsyncMock(
                return_value={
                    "title": "Test Mesh",
                    "id": ADDRESS,
                    "unit_names": {1: "Ceiling"},
                }
            ),
        ) as validate_mock,
    ):
        cloud_form = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "cloud"}
        )
        assert cloud_form["type"] is FlowResultType.FORM
        assert cloud_form["step_id"] == "cloud"

        transport_menu = await hass.config_entries.flow.async_configure(
            cloud_form["flow_id"],
            {
                CONF_ADDRESS: ADDRESS,
                CONF_PASSWORD: "secret",
                CONF_IMPORT_GROUPS: True,
            },
        )
        assert transport_menu["type"] is FlowResultType.MENU
        assert transport_menu["step_id"] == "transport"
        assert transport_menu["menu_options"] == ["gateway", "dongle_config"]
        cloud_mock.assert_awaited_once()

        dongle_form = await hass.config_entries.flow.async_configure(
            transport_menu["flow_id"], {"next_step_id": "dongle_config"}
        )
        assert dongle_form["type"] is FlowResultType.FORM
        assert dongle_form["step_id"] == "dongle_config"

        created = await hass.config_entries.flow.async_configure(
            dongle_form["flow_id"],
            {
                CONF_DONGLE_PORT: DONGLE_PORT,
                CONF_DONGLE_TX_ENABLED: True,
                CONF_DONGLE_UNIT_ID: 0,
            },
        )
        assert created["type"] is FlowResultType.CREATE_ENTRY
        assert created["title"] == "Test Mesh"
        assert created["data"][CONF_TRANSPORT] == TRANSPORT_DONGLE
        assert created["data"][CONF_DONGLE_PORT] == DONGLE_PORT
        assert created["data"][CONF_DONGLE_TX_ENABLED] is True
        assert CONF_DONGLE_UNIT_ID not in created["data"]
        validate_mock.assert_awaited_once()


async def test_reconfigure_switches_between_bluetooth_and_dongle(
    hass, enable_custom_integrations, mock_radio_setup
) -> None:
    """Existing Bluetooth entry can switch to Dongle and back via Reconfigure."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Existing Network",
        unique_id=ADDRESS,
        data={
            CONF_ADDRESS: ADDRESS,
            CONF_PASSWORD: "secret",
            CONF_IMPORT_GROUPS: True,
            CONF_GATEWAY_ADDRESS: ADDRESS,
            CONF_AUXILIARY_GATEWAYS: LISTENERS,
        },
    )
    entry.add_to_hass(hass)

    with (
        patch(
            "custom_components.casambi_bt.config_flow._discover_dongle_ports",
            return_value=[],
        ),
        patch(
            "custom_components.casambi_bt.config_flow._validate_input",
            new=AsyncMock(return_value={"title": "Existing Network", "id": ADDRESS, "unit_names": {}}),
        ),
        patch.object(hass.config_entries, "async_reload", new=AsyncMock(return_value=True)),
    ):
        init = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
        )
        assert init["type"] is FlowResultType.MENU
        assert init["menu_options"] == ["gateway", "dongle_config"]

        # Switch Bluetooth -> Dongle
        form = await hass.config_entries.flow.async_configure(
            init["flow_id"], {"next_step_id": "dongle_config"}
        )
        assert form["step_id"] == "dongle_config"
        done = await hass.config_entries.flow.async_configure(
            form["flow_id"],
            {
                CONF_DONGLE_PORT: DONGLE_PORT,
                CONF_DONGLE_TX_ENABLED: False,
                CONF_DONGLE_UNIT_ID: 240,
            },
        )
        assert done["type"] is FlowResultType.ABORT
        assert entry.data[CONF_TRANSPORT] == TRANSPORT_DONGLE
        assert entry.data[CONF_DONGLE_PORT] == DONGLE_PORT
        assert entry.data[CONF_DONGLE_TX_ENABLED] is False
        assert entry.data[CONF_DONGLE_UNIT_ID] == 240
        assert entry.data[CONF_AUXILIARY_GATEWAYS] == LISTENERS

    # Switch Dongle -> Bluetooth
    with (
        patch(
            "custom_components.casambi_bt.config_flow.async_get_gateways",
            return_value=[],
        ),
        patch(
            "custom_components.casambi_bt.config_flow.async_current_scanners",
            return_value=[],
        ),
        patch.object(hass.config_entries, "async_reload", new=AsyncMock(return_value=True)),
    ):
        init2 = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
        )
        form2 = await hass.config_entries.flow.async_configure(
            init2["flow_id"], {"next_step_id": "gateway"}
        )
        assert form2["step_id"] == "gateway"
        assert form2["data_schema"]({})[CONF_AUXILIARY_GATEWAYS] == LISTENERS
        done2 = await hass.config_entries.flow.async_configure(
            form2["flow_id"], {CONF_GATEWAY_ADDRESS: ADDRESS}
        )
        assert done2["type"] is FlowResultType.ABORT
        assert entry.data[CONF_TRANSPORT] == TRANSPORT_BLUETOOTH
        assert entry.data[CONF_GATEWAY_ADDRESS] == ADDRESS
        assert entry.data[CONF_AUXILIARY_GATEWAYS] == LISTENERS


async def test_validate_input_dongle_bypasses_bluetooth(hass, tmp_path) -> None:
    """_validate_input dispatches to donglePort without querying HA Bluetooth."""
    hass.config.config_dir = str(tmp_path)
    fake_casa = Mock(networkName="Mesh Net", units=[])
    fake_casa.connect = AsyncMock()
    fake_casa.disconnect = AsyncMock()
    fake_casa.clearSession = AsyncMock()

    with (
        patch("custom_components.casambi_bt.config_flow.get_async_client", return_value=Mock()),
        patch("custom_components.casambi_bt.config_flow.Casambi", return_value=fake_casa),
        patch(
            "custom_components.casambi_bt.config_flow.async_ble_device_from_address",
            side_effect=AssertionError("BLE lookup must not run for dongle"),
        ),
    ):
        info = await _validate_input(
            hass,
            {
                CONF_ADDRESS: ADDRESS,
                CONF_PASSWORD: "",
                CONF_TRANSPORT: TRANSPORT_DONGLE,
                CONF_DONGLE_PORT: DONGLE_PORT,
                CONF_DONGLE_TX_ENABLED: True,
            },
        )

    assert info["title"] == "Mesh Net"
    fake_casa.clearSession.assert_not_awaited()
    fake_casa.connect.assert_awaited_once()
    _, kwargs = fake_casa.connect.call_args
    assert kwargs["donglePort"] == DONGLE_PORT
    assert kwargs["forceOffline"] is True
    fake_casa.disconnect.assert_awaited_once()


async def test_backup_roundtrip_preserves_dongle_fields(hass, tmp_path) -> None:
    """Backup export/import preserves dongle transport settings while staying optional."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Dongle Net",
        data={
            CONF_ADDRESS: ADDRESS,
            CONF_PASSWORD: "",
            CONF_IMPORT_GROUPS: True,
            CONF_TRANSPORT: TRANSPORT_DONGLE,
            CONF_DONGLE_PORT: DONGLE_PORT,
            CONF_DONGLE_TX_ENABLED: True,
            CONF_DONGLE_UNIT_ID: 245,
        },
    )
    fake_api = Mock(conf_entry=entry)
    fake_api.casa = Mock()
    fake_api.casa.exportOfflineBackup = AsyncMock(
        return_value={"address": ADDRESS, "network": {}}
    )
    backup = await async_create_backup(fake_api)
    assert backup["entry"][CONF_TRANSPORT] == TRANSPORT_DONGLE
    assert backup["entry"][CONF_DONGLE_PORT] == DONGLE_PORT

    fake_casa = Mock()
    fake_casa.importOfflineBackup = AsyncMock()
    with (
        patch("custom_components.casambi_bt.backup.get_async_client", return_value=Mock()),
        patch("custom_components.casambi_bt.backup.Casambi", return_value=fake_casa),
    ):
        title, data = await async_restore_backup(hass, backup, tmp_path)
    assert title == "Dongle Net"
    assert data[CONF_TRANSPORT] == TRANSPORT_DONGLE
    assert data[CONF_DONGLE_PORT] == DONGLE_PORT
    assert data[CONF_DONGLE_UNIT_ID] == 245
