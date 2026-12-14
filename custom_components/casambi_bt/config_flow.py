"""Config flow for Casambi Bluetooth integration."""

from __future__ import annotations

from collections.abc import Mapping
import json
import logging
from typing import Any

import CasambiBt
from CasambiBt import Casambi
from CasambiBt.errors import (
    AuthenticationError,
    BluetoothError,
    CloudUnavailableError,
    ConnectionStateError,
    NetworkNotFoundError,
    NetworkOnlineUpdateNeededError,
    OfflineBackupError,
    ProtocolError,
)
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.components.bluetooth import (
    async_ble_device_from_address,
    async_current_scanners,
    async_scanner_count,
)
from homeassistant.components.bluetooth.models import BluetoothServiceInfoBleak
from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.const import CONF_ADDRESS, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.httpx_client import get_async_client

from . import credentials_rejected, get_cache_dir
from .backup import InvalidBackupError, async_restore_backup
from .const import (
    AUTO,
    CONF_AUXILIARY_GATEWAYS,
    CONF_BACKUP,
    CONF_BLUETOOTH_SOURCE,
    CONF_DONGLE_PORT,
    CONF_DONGLE_TX_ENABLED,
    CONF_DONGLE_UNIT_ID,
    CONF_GATEWAY_ADDRESS,
    CONF_GATEWAY_FAILOVER,
    CONF_IMPORT_GROUPS,
    CONF_TRANSPORT,
    DOMAIN,
    TRANSPORT_BLUETOOTH,
    TRANSPORT_DONGLE,
)
from .gateway import (
    Gateway,
    async_connect_with_failover,
    async_device_on_source,
    async_get_gateways,
    client_for_source,
)

_LOGGER = logging.getLogger(__name__)

USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_ADDRESS): cv.string,
        vol.Required(CONF_PASSWORD): cv.string,
        vol.Required(CONF_IMPORT_GROUPS, default=True): cv.boolean,
    }
)

REAUTH_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PASSWORD): cv.string,
    }
)

BACKUP_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_BACKUP): selector.FileSelector(
            selector.FileSelectorConfig(accept=".json,application/json")
        ),
    }
)


def _read_backup_file(hass: HomeAssistant, file_id: str) -> Any:
    """Read an uploaded backup file; runs in the executor."""
    with process_uploaded_file(hass, file_id) as path:
        return json.loads(path.read_text(encoding="utf-8"))


def _discover_dongle_ports() -> list[Any]:
    """List local USB serial ports, ordering Casambi RF Mesh Dongles first."""
    discover = getattr(CasambiBt, "discover_dongles", None)
    if discover is None:
        return []
    return discover()


def _build_dongle_port_options(
    ports: list[Any], current: str | None = None
) -> list[selector.SelectOptionDict]:
    """Format discovered USB serial ports for HA's SelectSelector dropdown."""
    options: list[selector.SelectOptionDict] = []
    seen: set[str] = set()
    for info in ports:
        dev = str(getattr(info, "device", "") or "").strip()
        if not dev or dev in seen:
            continue
        seen.add(dev)
        desc = str(getattr(info, "description", "") or dev)
        is_dongle = getattr(info, "is_casambi_dongle", False)
        prefix = "★ Casambi Dongle · " if is_dongle else ""
        label = f"{prefix}{desc} ({dev})" if desc != dev else f"{prefix}{dev}"
        options.append(selector.SelectOptionDict(value=dev, label=label))
    if current and current not in seen:
        options.insert(0, selector.SelectOptionDict(value=current, label=current))
    return options


def _build_dongle_config_schema(
    ports: list[Any],
    *,
    current_port: str | None = None,
    tx_enabled: bool = True,
    unit_id: int = 0,
) -> vol.Schema:
    """Build schema for RF Mesh (nRF52840 USB Dongle) transport configuration."""
    options = _build_dongle_port_options(ports, current=current_port)
    default_port = current_port or (options[0]["value"] if options else "")
    port_field = (
        vol.Required(CONF_DONGLE_PORT, default=default_port)
        if default_port
        else vol.Required(CONF_DONGLE_PORT)
    )
    return vol.Schema(
        {
            port_field: selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=options,
                    custom_value=True,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required(CONF_DONGLE_TX_ENABLED, default=tx_enabled): cv.boolean,
            vol.Optional(CONF_DONGLE_UNIT_ID, default=unit_id): vol.All(
                vol.Coerce(int), vol.Range(min=0, max=250)
            ),
        }
    )


def _gateway_schema(
    gateways: list[Gateway],
    receivers: dict[str, str],
    unit_names: dict[int, str],
    saved: Mapping[str, Any],
    *,
    classic: bool,
) -> vol.Schema:
    """Offer one primary and an ordered, editable list of independent listeners."""
    network = saved[CONF_ADDRESS]
    primary = saved.get(CONF_GATEWAY_ADDRESS, network)
    source = saved.get(CONF_BLUETOOTH_SOURCE, AUTO)
    listeners = saved.get(CONF_AUXILIARY_GATEWAYS, [])
    automatic = selector.SelectOptionDict(value=AUTO, label="Auto")
    nodes = []
    auxiliary = [automatic]
    for node in gateways:
        name = (
            f"#{node.unit_id} {unit_names.get(node.unit_id, '')}".strip()
            if node.unit_id is not None
            else node.address
        )
        label = f"{name} · {node.rssi} dBm · {node.scanner_name}"
        if node.unit_id is not None:
            label += f" · {node.address}"
        option = selector.SelectOptionDict(value=node.address, label=label)
        nodes.append(option)
        if node.unit_id is not None and node.address != network:
            auxiliary.append(option)
    for address in (network, primary):
        if not any(item["value"] == address for item in nodes):
            nodes.insert(0, selector.SelectOptionDict(value=address, label=address))

    # Keep offline pins editable, also when restoring a backup on a new host.
    sources = {
        key: f"{name} · {key}" if name != key else key
        for key, name in receivers.items()
    }
    for row in listeners:
        address = row[CONF_GATEWAY_ADDRESS]
        if not any(item["value"] == address for item in auxiliary):
            auxiliary.append(selector.SelectOptionDict(value=address, label=address))
        key = row[CONF_BLUETOOTH_SOURCE]
        if key != AUTO:
            sources.setdefault(key, key)
    if source != AUTO:
        sources.setdefault(source, source)
    receiver_options = [
        automatic,
        *(
            selector.SelectOptionDict(value=key, label=label)
            for key, label in sorted(sources.items(), key=lambda item: item[1])
        ),
    ]

    def dropdown(options: list[selector.SelectOptionDict]) -> selector.SelectSelector:
        return selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=options,
                mode=selector.SelectSelectorMode.DROPDOWN,
                translation_key="bluetooth_choice",
            )
        )

    schema: dict[Any, Any] = {
        vol.Required(CONF_GATEWAY_ADDRESS, default=primary): dropdown(nodes),
        vol.Optional(CONF_BLUETOOTH_SOURCE, default=source): dropdown(receiver_options),
    }
    if not classic:
        schema[
            vol.Optional(
                CONF_GATEWAY_FAILOVER, default=saved.get(CONF_GATEWAY_FAILOVER, False)
            )
        ] = bool
        schema[vol.Optional(CONF_AUXILIARY_GATEWAYS, default=listeners)] = (
            selector.ObjectSelector(
                selector.ObjectSelectorConfig(
                    multiple=True,
                    translation_key="auxiliary_gateway",
                    label_field=CONF_GATEWAY_ADDRESS,
                    description_field=CONF_BLUETOOTH_SOURCE,
                    fields={
                        CONF_GATEWAY_ADDRESS: selector.ObjectSelectorField(
                            selector=dropdown(auxiliary),
                            required=True,
                            default=AUTO,
                        ),
                        CONF_BLUETOOTH_SOURCE: selector.ObjectSelectorField(
                            selector=dropdown(receiver_options),
                            required=True,
                            default=AUTO,
                        ),
                    },
                )
            )
        )
    return vol.Schema(schema)


def _gateway_error(
    choices: Mapping[str, Any],
    saved: Mapping[str, Any],
    gateways: list[Gateway],
    receivers: dict[str, str],
) -> str | None:
    """Validate new pins against a fresh scan while retaining unchanged offline pins."""
    network = saved[CONF_ADDRESS]
    current = saved.get(CONF_GATEWAY_ADDRESS, network)
    primary = choices[CONF_GATEWAY_ADDRESS]
    source = choices.get(CONF_BLUETOOTH_SOURCE, AUTO)
    listeners = choices.get(CONF_AUXILIARY_GATEWAYS, [])
    if not isinstance(listeners, list):
        return "invalid_listener"
    nodes = {node.address: node for node in gateways}
    if primary not in nodes and primary not in (network, current):
        return "gateway_unavailable"

    def reachable(address: str, receiver: str) -> bool:
        if receiver == AUTO:
            return True
        if receiver not in receivers:
            return False
        return address == AUTO or (
            address in nodes
            and any(path.source == receiver for path in nodes[address].receivers)
        )

    if (
        (primary, source)
        != (
            current,
            saved.get(CONF_BLUETOOTH_SOURCE, AUTO),
        )
        and not reachable(primary, source)
        and not (
            choices.get(CONF_GATEWAY_FAILOVER)
            and any(
                node.unit_id is not None and reachable(node.address, source)
                for node in gateways
            )
        )
    ):
        return "receiver_unavailable"
    addresses = {network, primary}
    units = {nodes[primary].unit_id} if primary in nodes else set()
    saved_listeners = saved.get(CONF_AUXILIARY_GATEWAYS, [])
    for row in listeners:
        address, receiver = row[CONF_GATEWAY_ADDRESS], row[CONF_BLUETOOTH_SOURCE]
        node = nodes.get(address)
        if address != AUTO:
            if address in addresses or (node and node.unit_id in units):
                return "duplicate_gateway"
            addresses.add(address)
            if node:
                units.add(node.unit_id)
        # Either field of an existing offline pin can be released independently.
        if any(
            address in (AUTO, old[CONF_GATEWAY_ADDRESS])
            and receiver in (AUTO, old[CONF_BLUETOOTH_SOURCE])
            for old in saved_listeners
        ):
            continue
        if address != AUTO and (node is None or node.unit_id is None):
            return "gateway_unavailable"
        if not reachable(address, receiver):
            return "receiver_unavailable"
    return None


def _error_key(err: Exception) -> str:
    """Map a failed connection attempt to a form error."""
    if isinstance(err, AuthenticationError):
        return "invalid_auth" if credentials_rejected(err) else "cannot_connect"
    if isinstance(err, (CloudUnavailableError, NetworkOnlineUpdateNeededError)):
        return "cloud_unavailable"
    if isinstance(err, (NetworkNotFoundError, BluetoothError, ProtocolError)):
        return "cannot_connect"
    _LOGGER.exception("Unexpected exception", exc_info=err)
    return "unknown"


async def _validate_cloud_input(
    hass: HomeAssistant, data: dict[str, Any]
) -> dict[str, Any]:
    """Validate Casambi cloud credentials and cache network config without radio."""
    client = get_async_client(hass)
    casa = Casambi(client, get_cache_dir(hass))
    if hasattr(casa, "clearSession"):
        await casa.clearSession(data[CONF_ADDRESS])
    else:
        await casa.invalidateCache(data[CONF_ADDRESS])
    try:
        await casa.fetchNetwork(data[CONF_ADDRESS], data[CONF_PASSWORD])
        return {
            "title": casa.networkName,
            "id": data[CONF_ADDRESS],
            "unit_names": {unit.deviceId: unit.name for unit in casa.units},
            "classic": casa.rawNetworkData["network"]["protocolVersion"] < 10,
        }
    finally:
        await casa.disconnect()


async def _validate_input(
    hass: HomeAssistant,
    data: dict[str, Any],
    *,
    clear_session: bool = True,
    prefer_cache: bool = False,
) -> dict[str, Any]:
    """Validate connectivity via Bluetooth (BLE GATT) or RF Mesh (USB Dongle)."""
    client = get_async_client(hass)
    casa = Casambi(client, get_cache_dir(hass))
    transport = data.get(CONF_TRANSPORT, TRANSPORT_BLUETOOTH)

    if transport == TRANSPORT_DONGLE:
        dongle_port = str(data.get(CONF_DONGLE_PORT, "") or "").strip()
        if not dongle_port:
            raise NetworkNotFoundError
        password = str(data.get(CONF_PASSWORD, "") or "")
        if clear_session and password:
            if hasattr(casa, "clearSession"):
                await casa.clearSession(data[CONF_ADDRESS])
            else:
                await casa.invalidateCache(data[CONF_ADDRESS])
        raw_uid = data.get(CONF_DONGLE_UNIT_ID)
        unit_id = (
            int(raw_uid) if isinstance(raw_uid, int) and 1 <= raw_uid <= 250 else None
        )
        try:
            await casa.connect(
                data[CONF_ADDRESS],
                password,
                forceOffline=not password,
                networkAddress=data[CONF_ADDRESS],
                preferCache=prefer_cache or not password,
                donglePort=dongle_port,
                dongleUnitId=unit_id,
                dongleTxEnabled=bool(data.get(CONF_DONGLE_TX_ENABLED, True)),
            )
            return {
                "title": casa.networkName,
                "id": data[CONF_ADDRESS],
                "unit_names": {unit.deviceId: unit.name for unit in casa.units},
            }
        finally:
            await casa.disconnect()

    address = data.get(CONF_GATEWAY_ADDRESS, data[CONF_ADDRESS])
    source = data.get(CONF_BLUETOOTH_SOURCE, AUTO)
    failover = data.get(CONF_GATEWAY_FAILOVER, False)
    if not failover:
        bt_device = (
            async_ble_device_from_address(hass, address, connectable=True)
            if source == AUTO
            else async_device_on_source(hass, address, source)
        )
        if not bt_device:
            raise NetworkNotFoundError

    # Clear only the cached session so credentials are freshly validated
    # without deleting working offline network keys if validation fails.
    if clear_session:
        if hasattr(casa, "clearSession"):
            await casa.clearSession(data[CONF_ADDRESS])
        else:
            await casa.invalidateCache(data[CONF_ADDRESS])
    try:
        if failover:
            await async_connect_with_failover(hass, casa, data, prefer_cache=prefer_cache)
        else:
            await casa.connect(
                bt_device,
                data[CONF_PASSWORD],
                bleakClientClass=client_for_source(address, source),
                networkAddress=data[CONF_ADDRESS],
                preferCache=prefer_cache,
            )
        return {
            "title": casa.networkName,
            "id": data[CONF_ADDRESS],
            "unit_names": {unit.deviceId: unit.name for unit in casa.units},
        }
    finally:
        # Release the GATT connection even if connect() failed partway through.
        await casa.disconnect()


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Casambi Bluetooth."""

    discovery_info: BluetoothServiceInfoBleak | None = None

    VERSION = 1

    def __init__(self) -> None:
        """Keep config source (cloud/backup) separate from transport (BLE/RF)."""
        super().__init__()
        self._network_data: dict[str, Any] | None = None
        self._network_info: dict[str, Any] | None = None
        self._from_backup: bool = False

    async def _async_create_casa_entry(
        self, title: str, id: str, data: dict[str, Any]
    ) -> FlowResult:
        existing_entry = await self.async_set_unique_id(id)

        if existing_entry:
            changed = self.hass.config_entries.async_update_entry(
                existing_entry, unique_id=id, title=title, data=data
            )

            if not changed:
                return self.async_abort(reason="already_configured")

            self.hass.async_create_task(
                self.hass.config_entries.async_reload(existing_entry.entry_id)
            )
            return self.async_abort(reason="reauth_successful")

        return self.async_create_entry(title=title, data=data)

    async def async_step_bluetooth_error(
        self, _user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle bluetooth errors when Bluetooth transport has no scanners."""
        return self.async_abort(reason="bluetooth_error")

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> FlowResult:
        """Handle bluetooth discovery."""
        self.discovery_info = discovery_info

        if not discovery_info.connectable:
            return self.async_abort(reason="Unsuitable discovery.")

        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()

        _LOGGER.debug(
            "Discovery: [%s] %s from %s. Advertisement: %s.",
            discovery_info.address,
            discovery_info.name,
            discovery_info.source,
            discovery_info.advertisement,
        )

        return await self.async_step_user()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Level 1: Choose configuration source (new cloud setup or backup import)."""
        return self.async_show_menu(step_id="user", menu_options=["cloud", "backup"])

    async def async_step_cloud(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Fetch and verify network config from Casambi cloud (transport-agnostic)."""
        suggested_input = {}
        if self.discovery_info:
            suggested_input[CONF_ADDRESS] = self.discovery_info.address

        if user_input:
            errors = {}
            user_input[CONF_ADDRESS] = format_mac(user_input[CONF_ADDRESS]).upper()

            if len(user_input[CONF_ADDRESS]) == 17:
                try:
                    info = await _validate_cloud_input(self.hass, user_input)
                except Exception as err:  # pylint: disable=broad-except
                    errors["base"] = _error_key(err)
                else:
                    self._network_data = dict(user_input)
                    self._network_info = info
                    self._from_backup = False
                    return await self.async_step_transport()
            else:
                errors["base"] = "invalid_address"

            return self.async_show_form(
                step_id="cloud",
                data_schema=self.add_suggested_values_to_schema(
                    USER_SCHEMA, user_input
                ),
                errors=errors,
            )

        return self.async_show_form(
            step_id="cloud",
            data_schema=self.add_suggested_values_to_schema(
                USER_SCHEMA, suggested_input
            ),
        )

    async def async_step_backup(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Restore network keys/config from a backup file, then choose transport."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                backup = await self.hass.async_add_executor_job(
                    _read_backup_file, self.hass, user_input[CONF_BACKUP]
                )
                title, data = await async_restore_backup(
                    self.hass, backup, get_cache_dir(self.hass)
                )
            except (
                UnicodeDecodeError,
                json.JSONDecodeError,
                InvalidBackupError,
                OfflineBackupError,
            ) as err:
                _LOGGER.warning("Invalid Casambi backup file: %s", err)
                errors["base"] = "invalid_backup"
            else:
                self._network_data = dict(data)
                self._network_info = {
                    "title": title,
                    "id": data[CONF_ADDRESS],
                    "unit_names": {},
                    "classic": int(
                        backup["library"]["network"]["network"]["protocolVersion"]
                    )
                    < 10,
                }
                self._from_backup = True
                return await self.async_step_transport()

        return self.async_show_form(
            step_id="backup", data_schema=BACKUP_SCHEMA, errors=errors
        )

    async def async_step_transport(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Level 2: Choose connection transport (Bluetooth BLE GATT vs RF Mesh Dongle)."""
        return self.async_show_menu(
            step_id="transport", menu_options=["gateway", "dongle_config"]
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Switch an existing network between Bluetooth (BLE GATT) and RF Mesh Dongle."""
        return self.async_show_menu(
            step_id="reconfigure", menu_options=["gateway", "dongle_config"]
        )

    async def async_step_dongle_config(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure RF Mesh transport via nRF52840 USB Dongle (cloud/backup/reconfigure)."""
        entry = None
        if self.source == config_entries.SOURCE_RECONFIGURE:
            entry = self._get_reconfigure_entry()
            data = dict(entry.data)
        else:
            assert self._network_data is not None
            assert self._network_info is not None
            data = dict(self._network_data)

        ports = await self.hass.async_add_executor_job(_discover_dongle_ports)
        current_port = data.get(CONF_DONGLE_PORT)
        current_tx = bool(data.get(CONF_DONGLE_TX_ENABLED, True))
        current_uid = int(data.get(CONF_DONGLE_UNIT_ID, 0) or 0)
        network_address = data[CONF_ADDRESS]
        errors: dict[str, str] = {}

        if user_input is not None:
            dongle_port = str(user_input.get(CONF_DONGLE_PORT, "") or "").strip()
            tx_enabled = bool(user_input.get(CONF_DONGLE_TX_ENABLED, True))
            unit_id = int(user_input.get(CONF_DONGLE_UNIT_ID, 0) or 0)
            if not dongle_port:
                errors["base"] = "dongle_not_found"
            else:
                transport_fields: dict[str, Any] = {
                    CONF_TRANSPORT: TRANSPORT_DONGLE,
                    CONF_DONGLE_PORT: dongle_port,
                    CONF_DONGLE_TX_ENABLED: tx_enabled,
                }
                if 1 <= unit_id <= 250:
                    transport_fields[CONF_DONGLE_UNIT_ID] = unit_id
                elif entry is not None:
                    transport_fields[CONF_DONGLE_UNIT_ID] = None

                # Offline backup restore allows creating the entry before plugging in
                # the dongle. For cloud setup and reconfigure, verify live dongle link
                # unless updating parameters on the exact same already-open port.
                same_active_port = False
                if entry is not None:
                    api = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
                    same_active_port = (
                        api is not None
                        and getattr(api, "is_dongle_transport", False)
                        and getattr(api, "dongle_port", None) == dongle_port
                    )

                if not self._from_backup and not same_active_port:
                    probe_data = {**data, **transport_fields}
                    try:
                        await _validate_input(
                            self.hass,
                            probe_data,
                            clear_session=False,
                            prefer_cache=True,
                        )
                    except Exception as err:  # pylint: disable=broad-except
                        errors["base"] = _error_key(err)

                if not errors:
                    if entry is not None:
                        return self.async_update_reload_and_abort(
                            entry,
                            data_updates=transport_fields,
                            reload_even_if_entry_is_unchanged=False,
                        )
                    assert self._network_info is not None
                    final_data = {**data, **transport_fields}
                    if not (1 <= unit_id <= 250):
                        final_data.pop(CONF_DONGLE_UNIT_ID, None)
                    return await self._async_create_casa_entry(
                        self._network_info["title"],
                        network_address,
                        final_data,
                    )

            schema = _build_dongle_config_schema(
                ports,
                current_port=dongle_port or current_port,
                tx_enabled=tx_enabled,
                unit_id=unit_id,
            )
            return self.async_show_form(
                step_id="dongle_config",
                data_schema=schema,
                description_placeholders={"network_address": network_address},
                errors=errors,
            )

        schema = _build_dongle_config_schema(
            ports,
            current_port=current_port,
            tx_enabled=current_tx,
            unit_id=current_uid,
        )
        return self.async_show_form(
            step_id="dongle_config",
            data_schema=schema,
            description_placeholders={"network_address": network_address},
            last_step=True,
        )

    async def async_step_gateway(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure the control link and optional EVO switch listeners."""
        entry = None
        if self.source == config_entries.SOURCE_RECONFIGURE:
            entry = self._get_reconfigure_entry()
            data = entry.data
            api = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
            unit_names = {}
            classic = api is not None and api.is_classic_network
            if api:
                try:
                    unit_names = {unit.deviceId: unit.name for unit in api.casa.units}
                except ConnectionStateError:
                    # The entry can be reconfigured before its first successful connection.
                    unit_names = {}
        else:
            assert self._network_data is not None
            assert self._network_info is not None
            data = self._network_data
            unit_names = self._network_info["unit_names"]
            classic = self._network_info.get("classic", False)

        if (
            entry is None
            and not self._from_backup
            and async_scanner_count(self.hass, connectable=True) < 1
        ):
            return self.async_show_form(step_id="bluetooth_error")

        network_address = data[CONF_ADDRESS]
        gateways = async_get_gateways(self.hass, network_address)
        receivers = {
            scanner.source: scanner.name
            for scanner in async_current_scanners(self.hass)
            if scanner.connectable
        }
        errors: dict[str, str] = {}
        if user_input is not None:
            error = _gateway_error(user_input, data, gateways, receivers)
            if error:
                errors["base"] = error
            else:
                fields = {
                    CONF_TRANSPORT: TRANSPORT_BLUETOOTH,
                    CONF_GATEWAY_ADDRESS: user_input[CONF_GATEWAY_ADDRESS],
                }
                source = user_input.get(CONF_BLUETOOTH_SOURCE, AUTO)
                listeners = user_input.get(CONF_AUXILIARY_GATEWAYS, [])
                failover = user_input.get(CONF_GATEWAY_FAILOVER, False)
                if failover or CONF_GATEWAY_FAILOVER in data:
                    fields[CONF_GATEWAY_FAILOVER] = failover
                if source != AUTO or CONF_BLUETOOTH_SOURCE in data:
                    fields[CONF_BLUETOOTH_SOURCE] = source
                if listeners or CONF_AUXILIARY_GATEWAYS in data:
                    fields[CONF_AUXILIARY_GATEWAYS] = listeners
                if entry is None and not self._from_backup:
                    try:
                        await _validate_input(
                            self.hass,
                            {**data, **fields},
                            clear_session=False,
                            prefer_cache=True,
                        )
                    except (
                        AuthenticationError,
                        CloudUnavailableError,
                        NetworkOnlineUpdateNeededError,
                        NetworkNotFoundError,
                        BluetoothError,
                        ProtocolError,
                    ) as err:
                        errors["base"] = _error_key(err)

                if not errors:
                    if entry is not None:
                        return self.async_update_reload_and_abort(
                            entry,
                            data_updates=fields,
                            reload_even_if_entry_is_unchanged=False,
                        )
                    assert self._network_info is not None
                    return await self._async_create_casa_entry(
                        self._network_info["title"],
                        network_address,
                        {**data, **fields},
                    )

        schema = _gateway_schema(gateways, receivers, unit_names, data, classic=classic)
        if user_input and isinstance(user_input.get(CONF_AUXILIARY_GATEWAYS, []), list):
            schema = self.add_suggested_values_to_schema(schema, user_input)
        return self.async_show_form(
            step_id="gateway",
            data_schema=schema,
            description_placeholders={"network_address": network_address},
            errors=errors,
            last_step=True,
        )

    async def async_step_reauth(self, _entry_data: Mapping[str, Any]) -> FlowResult:
        """Handle re-authentication with Casambi."""
        self.entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm re-authentication with Casambi."""
        errors: dict[str, str] = {}
        assert self.entry is not None

        if user_input:
            data = {
                **self.entry.data,
                **user_input,
            }

            api = self.hass.data.get(DOMAIN, {}).get(self.entry.entry_id)
            try:
                if api is not None:
                    # The running network keeps its connection and cache; the
                    # cloud session was dropped when the password was rejected,
                    # so this is a real login with the new password.
                    await api.casa.refreshNetwork(data[CONF_PASSWORD])
                else:
                    await _validate_input(self.hass, data)
            except Exception as err:  # pylint: disable=broad-except
                errors["base"] = _error_key(err)
            else:
                self.hass.config_entries.async_update_entry(
                    self.entry,
                    data=data,
                )
                await self.hass.config_entries.async_reload(self.entry.entry_id)
                return self.async_abort(reason="reauth_successful")

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=self.add_suggested_values_to_schema(
                REAUTH_SCHEMA, self.entry.data
            ),
            errors=errors,
        )
