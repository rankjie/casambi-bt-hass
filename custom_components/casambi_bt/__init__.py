"""The Casambi Bluetooth integration."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
import contextlib
from datetime import datetime, timedelta
import inspect
import json
import logging
from pathlib import Path
import time
from typing import Final, TypeVar

from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from CasambiBt import Casambi, Group, Scene, Unit, UnitControlType
from CasambiBt.errors import (
    AuthenticationError,
    BluetoothError,
    CloudUnavailableError,
    ConnectionStateError,
    NetworkNotFoundError,
    NetworkOnlineUpdateNeededError,
)
import yaml

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, CONF_PASSWORD, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import device_registry
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.httpx_client import get_async_client
from homeassistant.loader import async_get_integration

from . import frontend, http, websocket_api
from .const import (
    AUTO,
    CONF_AUXILIARY_GATEWAYS,
    CONF_BLUETOOTH_SOURCE,
    CONF_DONGLE_PORT,
    CONF_DONGLE_TX_ENABLED,
    CONF_DONGLE_UNIT_ID,
    CONF_GATEWAY_ADDRESS,
    CONF_GATEWAY_FAILOVER,
    CONF_TRANSPORT,
    DOMAIN,
    NETWORK_REFRESH_INTERVAL,
    PLATFORMS,
    TRANSPORT_BLUETOOTH,
    TRANSPORT_DONGLE,
)
from .gateway import (
    CASAMBI_MANUFACTURER_ID,
    async_connect_with_failover,
    async_device_on_source,
    async_receiver_capacity,
    client_for_source,
    gateway_unit_id,
)
from .listeners import AuxiliaryListeners
from .network_events import DATA_NETWORK_EVENTS, NetworkEventsManager

_LOGGER: Final = logging.getLogger(__name__)
RECONNECT_BACKOFF_SECONDS: Final[tuple[int, ...]] = (2, 4, 8, 15, 30)
HEALTH_CHECK_INTERVAL: Final = timedelta(seconds=30)
COMMAND_RECONNECT_WAIT_TIMEOUT: Final[float] = 15.0
POST_RECONNECT_GRACE_SECONDS: Final[float] = 15.0
# 401 rejects the password, 410 revokes the session after a password change.
# Every other cloud failure says nothing about the stored password.
CREDENTIALS_REJECTED_STATUSES: Final = frozenset({401, 410})
_T = TypeVar("_T")


def credentials_rejected(err: AuthenticationError) -> bool:
    """Return True if the cloud rejected the stored password."""
    return err.status_code in CREDENTIALS_REJECTED_STATUSES


async def async_setup(hass: HomeAssistant, _config: dict) -> bool:
    """Initialize one archive and panel independently of individual BLE entries."""
    manager = NetworkEventsManager(
        Path(hass.config.config_dir) / ".storage" / "casambi_bt_events" / "events.sqlite3"
    )
    await manager.start()
    hass.data[DATA_NETWORK_EVENTS] = manager
    websocket_api.async_register(hass)
    http.async_register(hass)
    integration = await async_get_integration(hass, DOMAIN)
    await frontend.async_register(hass, integration.version)

    async def close_archive(_event) -> None:
        await manager.close()

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, close_archive)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Casambi Bluetooth from a config entry."""
    _LOGGER.debug(
        "Setting up entry title=%s entry_id=%s unique_id=%s address=%s",
        entry.title,
        entry.entry_id,
        entry.unique_id,
        entry.data.get(CONF_ADDRESS),
    )

    # Help testers verify the installed library build quickly.
    try:
        import CasambiBt as _casambi_pkg  # local import for path logging + version

        lib_ver = getattr(_casambi_pkg, "__version__", "unknown")
        lib_path = getattr(_casambi_pkg, "__file__", "unknown")
    except Exception:
        lib_ver = "unknown"
        lib_path = "unknown"
    _LOGGER.info("Using casambi-bt-revamped=%s (%s)", lib_ver, lib_path)

    # Check if we need to migrate from old data structure
    if entry.entry_id in hass.data.get(DOMAIN, {}):
        existing_data = hass.data[DOMAIN][entry.entry_id]
        if isinstance(existing_data, CasambiApi):
            _LOGGER.warning("Migrating from old Casambi data structure")
            # Disconnect the old API instance
            with contextlib.suppress(Exception):
                await existing_data.disconnect()

    api = CasambiApi(hass, entry, entry.data[CONF_ADDRESS], entry.data[CONF_PASSWORD])
    await hass.data[DATA_NETWORK_EVENTS].attach(entry.entry_id, entry.title, api.address)
    await api.connect()

    # No buffering/dedup here; emit exactly what the library delivers.
    def _emit_event(event: dict) -> None:
        """Emit one event to HA."""
        # Convert any bytes objects to hex strings for JSON serialization
        raw_packet = event.get("raw_packet")
        decrypted_data = event.get("decrypted_data")
        payload_hex = event.get("payload_hex")
        extra_data = event.get("extra_data")

        # The library provides ASCII-hex bytes for raw_packet/decrypted_data/payload_hex.
        # Convert bytes -> str via ASCII decode directly (not .hex()).
        raw_packet_str = (
            raw_packet.decode("ascii") if isinstance(raw_packet, (bytes, bytearray)) else raw_packet
        )
        decrypted_data_str = (
            decrypted_data.decode("ascii") if isinstance(decrypted_data, (bytes, bytearray)) else decrypted_data
        )
        payload_hex_str = (
            payload_hex.decode("ascii") if isinstance(payload_hex, (bytes, bytearray)) else payload_hex
        )

        unit_id = event.get("unit_id")
        button = event.get("button")
        action = event.get("event")
        event_id = event.get("event_id")

        # Optional INVOCATION metadata (new parser)
        opcode = event.get("opcode")
        target_type = event.get("target_type")
        origin = event.get("origin")
        age = event.get("age")
        invocation_flags = event.get("invocation_flags", event.get("flags"))
        button_event_index = event.get("button_event_index")
        param_p = event.get("param_p")
        param_s = event.get("param_s")

        hass.bus.async_fire(
            f"{DOMAIN}_switch_event",
            {
                "entry_id": entry.entry_id,
                "unit_id": unit_id,
                "button": button,
                "action": action,
                "message_type": event.get("message_type"),
                "flags": invocation_flags,
                "event_id": event_id,
                **(
                    {"listener_unit": event["listener_unit"]}
                    if "listener_unit" in event
                    else {}
                ),
                "opcode": opcode,
                "target_type": target_type,
                "origin": origin,
                "age": age,
                "button_event_index": button_event_index,
                "param_p": param_p,
                "param_s": param_s,
                # Which stream reported this action, and press duration (ButtonEvent release only)
                "source": event.get("source"),
                "press_duration_ms": event.get("press_duration_ms"),
                "held": event.get("held"),
                # NotifyInput fields (target_type=0x12), exposed by casambi-bt-revamped parser
                "input_index": event.get("input_index"),
                "input_code": event.get("input_code"),
                "input_b1": event.get("input_b1"),
                "input_channel": event.get("input_channel"),
                "input_value16": event.get("input_value16"),
                "input_mapped_event": event.get("input_mapped_event"),
                "packet_sequence": event.get("packet_sequence"),
                "arrival_sequence": event.get("arrival_sequence"),
                "raw_packet": raw_packet_str,
                "decrypted_data": decrypted_data_str,
                "message_position": event.get("message_position"),
                "payload_hex": payload_hex_str,
                "extra_data": extra_data.hex()
                if isinstance(extra_data, bytes)
                else extra_data,
            },
        )

    # Register switch event handler that fires Home Assistant events
    def handle_switch_event(event_data: dict) -> None:
        """Immediately emit switch events from the library."""
        _emit_event(event_data)

    # Register the event handler if the library supports it
    if hasattr(api.casa, 'registerSwitchEventHandler'):
        api.register_switch_event_callback(handle_switch_event)
        _LOGGER.info("Switch event handler registered - events will fire as casambi_bt_switch_event")

    # Register the parent before platforms add children, regardless of load order.
    try:
        network_id = getattr(api, "network_id", None) or api.casa.networkId
        network_name = getattr(api, "network_name", None) or api.casa.networkName
        api.network_device_id = device_registry.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, network_id)},
            connections={(device_registry.CONNECTION_BLUETOOTH, api.address)},
            name=network_name,
            manufacturer="Casambi",
            model="Network",
        ).id

        hass.data.setdefault(DOMAIN, {})[entry.entry_id] = api

        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

        # Register services
        await async_setup_services(hass)
    except BaseException:
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        disconnect = getattr(api, "disconnect", None)
        if callable(disconnect):
            try:
                await disconnect()
            except Exception:
                _LOGGER.debug("Cleanup disconnect after setup failure failed.", exc_info=True)
        raise

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, api.async_handle_stop)
    )
    entry.async_on_unload(
        async_track_time_interval(
            hass,
            api.async_health_check,
            HEALTH_CHECK_INTERVAL,
            name="casambi_bt health check",
        )
    )

    if not api.offline:
        # The network started from its cached configuration. The cloud is only
        # needed to pick up changes made in the Casambi app.
        entry.async_create_background_task(
            hass, api.async_refresh_network(), "casambi_bt network refresh"
        )
        entry.async_on_unload(
            async_track_time_interval(
                hass,
                api.async_refresh_network,
                NETWORK_REFRESH_INTERVAL,
                name="casambi_bt network refresh",
            )
        )

    return True


async def async_setup_services(hass: HomeAssistant) -> None:
    """Set up services for the Casambi integration."""
    # Register get_network_config service if not already registered
    if not hass.services.has_service(DOMAIN, "get_network_config"):
        async def handle_get_network_config(call: ServiceCall) -> dict:
            """Handle the get_network_config service call."""
            unit_id = call.data.get("unit_id")
            output_format = call.data.get("format", "json")
            
            # Get the first loaded entry (could be enhanced to support multiple)
            casa_api: CasambiApi | None = next(
                (
                    api
                    for api in hass.data.get(DOMAIN, {}).values()
                    if isinstance(api, CasambiApi)
                ),
                None,
            )
            if casa_api is None:
                raise HomeAssistantError("No loaded Casambi integration available")
            
            # Get the raw network data
            raw_data = casa_api.casa.rawNetworkData
            if not raw_data:
                raise HomeAssistantError("No network data available")
            
            # If unit_id is specified, extract just that unit's data
            if unit_id is not None:
                network = raw_data.get("network", {})
                units = network.get("units", [])
                
                unit_data = None
                for unit in units:
                    if unit.get("deviceID") == unit_id:
                        unit_data = unit
                        break
                
                if not unit_data:
                    raise ValueError(f"Unit with ID {unit_id} not found")
                
                result_data = {
                    "unit": unit_data,
                    "network_id": casa_api.network_id,
                    "network_name": casa_api.network_name,
                }
            else:
                # Return full network config
                result_data = raw_data
            
            # Format the output
            if output_format == "yaml":
                return {"config": yaml.dump(result_data, default_flow_style=False)}
            else:
                return {"config": json.dumps(result_data, indent=2)}
        
        # Register the service
        hass.services.async_register(
            DOMAIN,
            "get_network_config",
            handle_get_network_config,
            supports_response="only",
        )
        _LOGGER.info("Registered get_network_config service")
    
    # Register update_button_config service if not already registered
    if not hass.services.has_service(DOMAIN, "update_button_config"):
        async def handle_update_button_config(call: ServiceCall) -> None:
            """Handle the update_button_config service call."""
            unit_id = call.data.get("unit_id")
            button_index = call.data.get("button_index")
            action_type = call.data.get("action_type")
            target_unit_id = call.data.get("target_unit_id")
            
            # Get the first available CasambiApi instance
            casa_api = None
            for entry_id in hass.data.get(DOMAIN, {}):
                casa_api = hass.data[DOMAIN][entry_id]
                break
            
            if not casa_api:
                raise ValueError("No Casambi connection available")
            
            # Update cached button config in library
            await casa_api.casa.update_button_config(
                unit_id=unit_id,
                button_index=button_index,
                action_type=action_type,
                target_id=target_unit_id,
            )

            _LOGGER.info(
                "Updated button %s on unit %s to %s targeting %s (cache)",
                button_index,
                unit_id,
                action_type,
                target_unit_id,
            )

            # Immediately apply the switchConfig to the device (auto method)
            try:
                # Fast path: try SetParameter first with default tag 1
                await casa_api.casa.apply_switch_config_ble(unit_id=unit_id, parameter_tag=1)
                _LOGGER.info(
                    "Applied switchConfig via SetParameter after update (unit=%s, tag=1)", unit_id
                )
            except Exception as e:
                _LOGGER.info(
                    "SetParameter apply failed for unit %s after update (%s). Falling back to ExtPacket.",
                    unit_id,
                    e,
                )
                await casa_api.casa.apply_switch_config_ble_large(unit_id=unit_id)
                _LOGGER.info(
                    "Applied switchConfig via ExtPacket after update (unit=%s)", unit_id
                )
    
        # Register the update_button_config service
        hass.services.async_register(
            DOMAIN,
            "update_button_config",
            handle_update_button_config,
        )
        _LOGGER.info("Registered update_button_config service")

    # Register apply_switch_config service if not already registered
    if not hass.services.has_service(DOMAIN, "apply_switch_config"):
        async def handle_apply_switch_config(call: ServiceCall) -> None:
            """Handle the apply_switch_config service call."""
            unit_id = call.data.get("unit_id")
            method = (call.data.get("method") or "auto").lower()
            parameter_tag = call.data.get("parameter_tag")

            # Get the first available CasambiApi instance
            casa_api = None
            for entry_id in hass.data.get(DOMAIN, {}):
                casa_api = hass.data[DOMAIN][entry_id]
                break
            if not casa_api:
                raise ValueError("No Casambi connection available")

            if method == "set_parameter":
                tag = 1 if parameter_tag is None else int(parameter_tag)
                await casa_api.casa.apply_switch_config_ble(unit_id=unit_id, parameter_tag=tag)
                _LOGGER.info(
                    "Applied switchConfig via SetParameter (unit=%s, tag=%s)", unit_id, tag
                )
            elif method == "ext":
                await casa_api.casa.apply_switch_config_ble_large(unit_id=unit_id)
                _LOGGER.info(
                    "Applied switchConfig via ExtPacket (unit=%s)", unit_id
                )
            else:
                # Auto: try SetParameter first, fall back to ExtPacket on size error
                try:
                    tag = 1 if parameter_tag is None else int(parameter_tag)
                    await casa_api.casa.apply_switch_config_ble(unit_id=unit_id, parameter_tag=tag)
                    _LOGGER.info(
                        "Applied switchConfig via SetParameter (unit=%s, tag=%s)", unit_id, tag
                    )
                except Exception as e:
                    # Fallback to ext method on size or protocol error
                    _LOGGER.info(
                        "SetParameter failed for unit %s (%s). Falling back to ExtPacket.",
                        unit_id,
                        e,
                    )
                    await casa_api.casa.apply_switch_config_ble_large(unit_id=unit_id)
                    _LOGGER.info(
                        "Applied switchConfig via ExtPacket (unit=%s)", unit_id
                    )

        # Register the apply_switch_config service
        hass.services.async_register(
            DOMAIN,
            "apply_switch_config",
            handle_apply_switch_config,
        )
        _LOGGER.info("Registered apply_switch_config service")

    # Register dump_classic_diagnostics service if not already registered
    if not hass.services.has_service(DOMAIN, "dump_classic_diagnostics"):
        async def handle_dump_classic_diagnostics(call: ServiceCall) -> dict:
            """Log Classic protocol diagnostics (safe for sharing).

            Returns enhanced diagnostics including:
            - Full connection state
            - Last 20 TX packets with timestamps
            - Last 20 RX packets with timestamps
            - GATT subscription status
            - Any errors encountered
            """
            entry_id = call.data.get("entry_id")
            include_packet_history = call.data.get("include_packets", True)
            include_network_config = call.data.get("include_network_config", False)
            all_networks = call.data.get("all_networks", False)

            def _collect_diag_for_api(casa_api: CasambiApi) -> dict:
                """Collect diagnostics for a single CasambiApi instance."""
                casa = casa_api.casa
                client = getattr(casa, "_casaClient", None)
                network = getattr(casa, "_casaNetwork", None)

                try:
                    units = getattr(casa, "units", []) or []
                except ConnectionStateError:
                    units = []
                units_with_security_key = sum(
                    1 for u in units if getattr(u, "securityKey", None) is not None
                )

                protocol_mode = getattr(client, "protocolMode", None)
                protocol_mode_name = getattr(protocol_mode, "name", None)

                conn_hash8 = getattr(client, "_classicConnHash8", None)
                conn_hash8_hex = conn_hash8.hex() if isinstance(conn_hash8, (bytes, bytearray)) else None

                notify_uuids = getattr(client, "_classicNotifyCharUuids", None)
                if isinstance(notify_uuids, set):
                    notify_uuids = sorted(str(u) for u in notify_uuids)

                # Get enhanced diagnostics from client if available
                client_diag = {}
                if client is not None and hasattr(client, "getClassicDiagnostics"):
                    try:
                        client_diag = client.getClassicDiagnostics()
                    except Exception as e:
                        client_diag = {"error": str(e)}

                diag = {
                    "entry_id": casa_api.conf_entry.entry_id,
                    "address": casa_api.address,
                    "transport": casa_api.transport,
                    "dongle_port": casa_api.dongle_port,
                    "dongle_tx_enabled": casa_api.dongle_tx_enabled,
                    "dongle_peer_rssi": getattr(client, "peerRssi", None),
                    "connected": getattr(casa, "connected", False),
                    "cloud_protocolVersion": getattr(network, "protocolVersion", None),
                    "cloud_grade": getattr(network, "grade", None),
                    "protocolMode": protocol_mode_name,
                    "classic_header_mode": getattr(client, "_classicHeaderMode", None),
                    "classic_hash_source": getattr(client, "_classicHashSource", None),
                    "classic_data_uuid": getattr(client, "_dataCharUuid", None),
                    "classic_tx_uuid": getattr(client, "_classicTxCharUuid", None),
                    "classic_notify_uuids": notify_uuids,
                    "classic_conn_hash8_hex": conn_hash8_hex,
                    "classic_visitorKey_present": bool(getattr(network, "classicVisitorKey", lambda: None)()),
                    "classic_managerKey_present": bool(getattr(network, "classicManagerKey", lambda: None)()),
                    "cloud_session_is_manager": bool(getattr(network, "isManager", lambda: False)()),
                    "classic_rx_stats": {
                        "frames": getattr(client, "_classicRxFrames", None),
                        "verified": getattr(client, "_classicRxVerified", None),
                        "unverifiable": getattr(client, "_classicRxUnverifiable", None),
                        "parse_fail": getattr(client, "_classicRxParseFail", None),
                        "type6_unitstate": getattr(client, "_classicRxType6", None),
                        "type7_switch": getattr(client, "_classicRxType7", None),
                        "type9_netconf": getattr(client, "_classicRxType9", None),
                        "cmdstream": getattr(client, "_classicRxCmdStream", None),
                        "unknown": getattr(client, "_classicRxUnknown", None),
                    },
                    "classic_first_rx_ts": getattr(client, "_classicFirstRxTs", None),
                    "units": len(units),
                    "units_with_securityKey": units_with_security_key,
                    "keyStore_present": bool(
                        (getattr(casa, "rawNetworkData", None) or {})
                        .get("network", {})
                        .get("keyStore")
                    ),
                }

                # Include packet history if requested
                if include_packet_history:
                    diag["classic_tx_history"] = client_diag.get("classic_tx_history", [])
                    diag["classic_rx_history"] = client_diag.get("classic_rx_history", [])
                    diag["classic_tx_count"] = client_diag.get("classic_tx_count", 0)
                    diag["classic_rx_count"] = client_diag.get("classic_rx_count", 0)

                # Include full network config if requested
                if include_network_config:
                    raw_network = casa.rawNetworkData
                    if raw_network:
                        diag["network_config"] = raw_network

                return diag

            # Dump all networks if requested
            if all_networks:
                all_diags = {}
                for eid, api in hass.data.get(DOMAIN, {}).items():
                    if isinstance(api, CasambiApi):
                        all_diags[eid] = _collect_diag_for_api(api)
                if not all_diags:
                    raise ValueError("No Casambi connections available")
                _LOGGER.warning("[CASAMBI_CLASSIC_DIAGNOSTICS_ALL] %s", all_diags)
                return {"diagnostics": all_diags}

            # Single network mode
            casa_api: CasambiApi | None = None
            if entry_id:
                casa_api = hass.data.get(DOMAIN, {}).get(entry_id)
                if casa_api is None:
                    raise ValueError(f"Entry id {entry_id} not found in hass.data[{DOMAIN!r}]")
            else:
                for _eid in hass.data.get(DOMAIN, {}):
                    casa_api = hass.data[DOMAIN][_eid]
                    break
                if casa_api is None:
                    raise ValueError("No Casambi connection available")

            diag = _collect_diag_for_api(casa_api)
            _LOGGER.warning("[CASAMBI_CLASSIC_DIAGNOSTICS] %s", diag)
            return {"diagnostics": diag}

        hass.services.async_register(
            DOMAIN,
            "dump_classic_diagnostics",
            handle_dump_classic_diagnostics,
            supports_response="optional",
        )
        _LOGGER.info("Registered dump_classic_diagnostics service")


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    casa_api: CasambiApi | None = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if casa_api is not None:
        await casa_api.disconnect()

    if unload_ok:
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)

    return unload_ok


def get_cache_dir(hass: HomeAssistant) -> Path:
    """Return the cache dir that should be used by CasambiBt."""
    conf_path = Path(hass.config.config_dir)
    return conf_path / ".storage" / DOMAIN


class CasambiApi:
    """Defines a Casambi API."""

    def __init__(
        self,
        hass: HomeAssistant,
        conf_entry: ConfigEntry,
        address: str,
        password: str,
    ) -> None:
        """Initialize a Casambi API."""

        self.network_device_id: str
        self.hass = hass
        self.conf_entry = conf_entry
        self.address = address
        self.gateway_address = conf_entry.data.get(CONF_GATEWAY_ADDRESS, address)
        self.gateway_failover = conf_entry.data.get(CONF_GATEWAY_FAILOVER, False)
        self.bluetooth_source = conf_entry.data.get(CONF_BLUETOOTH_SOURCE, AUTO)
        self.listeners: AuxiliaryListeners | None = None
        self.transport: str = conf_entry.data.get(CONF_TRANSPORT, TRANSPORT_BLUETOOTH)
        self.dongle_port: str | None = conf_entry.data.get(CONF_DONGLE_PORT)
        raw_unit_id = conf_entry.data.get(CONF_DONGLE_UNIT_ID)
        self.dongle_unit_id: int | None = (
            int(raw_unit_id)
            if isinstance(raw_unit_id, int) and 1 <= raw_unit_id <= 250
            else None
        )
        self.dongle_tx_enabled: bool = bool(
            conf_entry.data.get(CONF_DONGLE_TX_ENABLED, True)
        )
        self.password = password
        # Entries restored from an offline backup without a password never
        # contact the Casambi cloud.
        self.offline = not password
        self._refreshing = False
        self._events_manager: NetworkEventsManager = hass.data[DATA_NETWORK_EVENTS]
        self.casa: Casambi = Casambi(
            get_async_client(hass),
            get_cache_dir(hass),
            reconnectOnSend=not (self.gateway_failover and not self.is_dongle_transport),
        )

        self._callback_map: dict[int, list[Callable[[Unit], None]]] = {}
        self.unit_diagnostic_values: dict[tuple[int, str, int], int] = {}
        self._switch_event_callbacks: list[Callable[[dict], None]] = []
        self._connection_listeners: list[tuple[Callable[[], None], bool]] = []
        self._cancel_bluetooth_callback: Callable[[], None] | None = None
        self._reconnect_lock = asyncio.Lock()
        self._reconnect_task: asyncio.Task[None] | None = None
        self._reconnect_attempt_done: asyncio.Event | None = None
        self._connected_event = asyncio.Event()
        self._reconnect_wakeup = asyncio.Event()
        self._stopping = False
        self._auth_failed = False
        self._gateway_was_missing = False
        self._network_id: str | None = None
        self._network_name: str | None = None
        self._protocol_version: int | None = None
        self._reconnect_grace_until: float = 0.0
        self._grace_timer: asyncio.TimerHandle | None = None

    def register_connection_listener(
        self, listener: Callable[[], None], *, include_auxiliary: bool = False
    ) -> Callable[[], None]:
        """Only network diagnostics need updates when an auxiliary link changes."""
        subscription = (listener, include_auxiliary)
        self._connection_listeners.append(subscription)

        def _remove() -> None:
            with contextlib.suppress(ValueError):
                self._connection_listeners.remove(subscription)

        return _remove

    def _notify_connection_listeners(self, *, auxiliary: bool = False) -> None:
        for listener, include_auxiliary in tuple(self._connection_listeners):
            if auxiliary and not include_auxiliary:
                continue
            try:
                listener()
            except Exception:
                _LOGGER.exception("Error in Casambi connection listener")

    def _cache_network_metadata(self) -> None:
        """Snapshot immutable network identity so entities never break mid-reconnect."""
        try:
            self._network_id = self.casa.networkId
        except (ConnectionStateError, AttributeError):
            pass
        try:
            self._network_name = self.casa.networkName
        except (ConnectionStateError, AttributeError):
            pass
        raw = getattr(self.casa, "rawNetworkData", None) or {}
        pv = raw.get("network", {}).get("protocolVersion")
        if isinstance(pv, int):
            self._protocol_version = pv

    @property
    def network_id(self) -> str:
        """Return the network ID, falling back to the cached value mid-reconnect."""
        try:
            network_id = self.casa.networkId
        except (ConnectionStateError, AttributeError):
            network_id = None
        if network_id is not None:
            self._network_id = network_id
            return network_id
        if self._network_id is not None:
            return self._network_id
        return self.address

    @property
    def network_name(self) -> str:
        """Return the network name, falling back to the cached value mid-reconnect."""
        try:
            network_name = self.casa.networkName
        except (ConnectionStateError, AttributeError):
            network_name = None
        if network_name is not None:
            self._network_name = network_name
            return network_name
        if self._network_name is not None:
            return self._network_name
        return self.conf_entry.title

    def _register_bluetooth_callback(self) -> None:
        matcher = (
            {"manufacturer_id": CASAMBI_MANUFACTURER_ID, "connectable": True}
            if self.gateway_failover
            else {"address": self.gateway_address, "connectable": True}
        )
        self._cancel_bluetooth_callback = bluetooth.async_register_callback(
            self.hass,
            self._bluetooth_callback,
            matcher,
            bluetooth.BluetoothScanningMode.ACTIVE,
        )

    async def async_handle_stop(self, _event=None) -> None:
        """Stop automatic reconnects and cleanly close the BLE link on HA shutdown."""
        self._stopping = True
        await self.disconnect()

    async def async_refresh_network(self, _now: datetime | None = None) -> None:
        """Check the Casambi cloud for a changed network configuration.

        A newer configuration is cached and applied by reloading the entry, which
        adds new units and removes deleted ones. Without the cloud the cached
        configuration simply stays in use.
        """
        if self.offline or self._refreshing or self._stopping:
            return
        self._refreshing = True
        try:
            changed = await self.casa.refreshNetwork(self.password)
        except AuthenticationError as err:
            if not credentials_rejected(err):
                raise
            # The network keeps running from the cache meanwhile.
            _LOGGER.warning(
                "The Casambi cloud rejected the password of network %s", self.address
            )
            self.conf_entry.async_start_reauth(self.hass)
            return
        except CloudUnavailableError as err:
            _LOGGER.info(
                "Casambi cloud unavailable (%s), keeping the cached configuration of %s",
                err,
                self.address,
            )
            return
        except ConnectionStateError:
            # A reconnect dropped the loaded network; the next interval retries.
            _LOGGER.debug("Network %s not loaded, skipping refresh", self.address)
            return
        finally:
            self._refreshing = False

        if changed:
            _LOGGER.info(
                "The configuration of Casambi network %s changed, reloading",
                self.address,
            )
            self.hass.config_entries.async_schedule_reload(self.conf_entry.entry_id)

    @property
    def is_dongle_transport(self) -> bool:
        """Return True when this entry uses a direct nRF52840 RF Mesh USB Dongle."""
        return self.transport == TRANSPORT_DONGLE and bool(self.dongle_port)

    @callback
    def _gateway_device(self) -> BLEDevice | None:
        """Resolve the primary device through its configured receiver on every attempt."""
        if self.bluetooth_source != AUTO:
            return async_device_on_source(
                self.hass, self.gateway_address, self.bluetooth_source
            )
        return bluetooth.async_ble_device_from_address(
            self.hass, self.gateway_address, connectable=True
        )

    async def connect(self) -> None:
        """Connect to the Casambi network via Bluetooth GATT or nRF52840 Mesh Dongle."""

        def start_session(target: str) -> None:
            self._events_manager.start_session(
                self.conf_entry.entry_id, target, transport=self.transport
            )

        try:
            self._register_casambi_callbacks()
            if self.is_dongle_transport:
                assert self.dongle_port is not None
                target = self.dongle_port
                start_session(target)
                await self.casa.connect(
                    self.address,
                    self.password,
                    forceOffline=self.offline,
                    networkAddress=self.address,
                    # Start from the cached configuration; async_refresh_network
                    # checks the cloud for changes in the background.
                    preferCache=True,
                    donglePort=self.dongle_port,
                    dongleUnitId=self.dongle_unit_id,
                    dongleTxEnabled=self.dongle_tx_enabled,
                )
            elif self.gateway_failover and not self.is_classic_network:
                target = await async_connect_with_failover(
                    self.hass,
                    self.casa,
                    self.conf_entry.data,
                    prefer_cache=True,
                    on_attempt=start_session,
                )
            else:
                device = self._gateway_device()
                if not device:
                    raise NetworkNotFoundError  # noqa: TRY301

                target = self.gateway_address
                start_session(target)
                await self.casa.connect(
                    device,
                    self.password,
                    bleakClientClass=client_for_source(
                        self.gateway_address, self.bluetooth_source
                    ),
                    forceOffline=self.offline,
                    networkAddress=self.address,
                    # Start from the cached configuration; async_refresh_network
                    # checks the cloud for changes in the background.
                    preferCache=True,
                )
            self._auth_failed = False
            self._gateway_was_missing = False
            self._cache_network_metadata()
            self._start_post_reconnect_grace()
            self._connected_event.set()
            self._events_manager.set_state(self.conf_entry.entry_id, "connected")
            self._notify_connection_listeners()
            _LOGGER.info(
                "[CASAMBI_HA_NETWORK] address=%s transport=%s endpoint=%s protocolVersion=%s is_classic=%s",
                self.address,
                self.transport,
                target,
                self.protocol_version,
                self.is_classic_network,
            )
        except BluetoothError as err:
            self._connected_event.clear()
            self._events_manager.set_state(self.conf_entry.entry_id, "failed")
            msg = (
                f"Failed to open Casambi RF Mesh Dongle at {self.dongle_port}"
                if self.is_dongle_transport
                else "Failed to use bluetooth"
            )
            raise ConfigEntryNotReady(msg) from err
        except NetworkNotFoundError as err:
            self._connected_event.clear()
            self._gateway_was_missing = True
            self._events_manager.set_state(self.conf_entry.entry_id, "disconnected")
            if self.gateway_failover and not self.is_dongle_transport:
                raise ConfigEntryNotReady(
                    f"No available Bluetooth gateway for network {self.address}"
                ) from err
            raise ConfigEntryNotReady(
                f"Gateway {self.gateway_address} for network {self.address} wasn't found"
            ) from err
        except AuthenticationError as err:
            self._connected_event.clear()
            self._events_manager.set_state(self.conf_entry.entry_id, "failed")
            if credentials_rejected(err):
                raise ConfigEntryAuthFailed(
                    f"Failed to authenticate to network {self.address}"
                ) from err
            raise ConfigEntryNotReady(
                f"Casambi cloud login for {self.address} failed ({err})"
            ) from err
        except NetworkOnlineUpdateNeededError as err:
            self._connected_event.clear()
            self._events_manager.set_state(self.conf_entry.entry_id, "failed")
            if self.offline:
                # Nothing cached and the cloud must not be used: retrying can't
                # help, only restoring an offline backup does.
                raise ConfigEntryError(
                    f"No cached configuration for {self.address}. Add the network "
                    "again from an offline backup."
                ) from err
            raise ConfigEntryNotReady(
                f"Casambi cloud unavailable and {self.address} isn't cached"
            ) from err
        except Exception as err:  # pylint: disable=broad-except
            self._connected_event.clear()
            self._events_manager.set_state(self.conf_entry.entry_id, "failed")
            # Treat as transient (e.g. BLE exchangeKey race at HA startup).
            # ConfigEntryNotReady causes HA to retry automatically; do NOT use
            # ConfigEntryError here or the user must reload manually every time.
            _LOGGER.warning(
                "Transient error connecting to %s (%s: %s) — HA will retry",
                self.address, type(err).__name__, err,
            )
            raise ConfigEntryNotReady(
                f"Unexpected error creating network {self.address}"
            ) from err

        # Only register bluetooth callback after BLE connection.
        # Otherwise we get an immediate callback and attempt two connections at once.
        if not self.is_dongle_transport and not self._cancel_bluetooth_callback:
            self._register_bluetooth_callback()
        if self.is_dongle_transport:
            await self._async_emit_dongle_stats()
        elif (
            self.conf_entry.data.get(CONF_AUXILIARY_GATEWAYS)
            and not self.is_classic_network
            and not self._stopping
        ):
            self.listeners = AuxiliaryListeners(
                self.hass,
                self.conf_entry,
                self.casa,
                lambda: self._notify_connection_listeners(auxiliary=True),
                RECONNECT_BACKOFF_SECONDS,
            )
            self.listeners.start()

    async def _async_emit_dongle_stats(self) -> None:
        """Query and publish live RF counters from the nRF52840 dongle."""
        client = getattr(self.casa, "_casaClient", None)
        get_stats = getattr(client, "getStats", None)
        if not callable(get_stats) or not self.casa.connected:
            return
        try:
            stats = await get_stats()
        except Exception:  # pylint: disable=broad-except
            _LOGGER.debug("Skipping dongle stats poll.", exc_info=True)
            return
        self._receive_diagnostic_handler(
            {
                "stage": "dongle_stats",
                "rx_ok": stats.rx_ok,
                "rx_crc_err": stats.rx_crc_err,
                "rx_dropped": stats.rx_dropped,
                "tx_ok": stats.tx_ok,
                "tx_err": stats.tx_err,
                "peer_count": len(getattr(client, "peerRssi", {}) or {}),
            }
        )

    def _register_casambi_callbacks(self) -> None:
        """Register Casambi callbacks without accumulating duplicates on reconnect."""
        with contextlib.suppress(ValueError):
            self.casa.unregisterDisconnectCallback(self._casa_disconnect)
        self.casa.registerDisconnectCallback(self._casa_disconnect)

        with contextlib.suppress(ValueError):
            self.casa.unregisterUnitChangedHandler(self._unit_changed_handler)
        self.casa.registerUnitChangedHandler(self._unit_changed_handler)

        # Register switch event handler if available (new in casambi-bt 0.3.0)
        if hasattr(self.casa, "registerSwitchEventHandler"):
            with contextlib.suppress(ValueError):
                self.casa.unregisterSwitchEventHandler(self._switch_event_handler)
            self.casa.registerSwitchEventHandler(self._switch_event_handler)
        else:
            _LOGGER.warning(
                "Switch event handler not available in casambi-bt library. "
                "Please update to latest version."
            )

        if hasattr(self.casa, "registerNetworkEventHandler"):
            with contextlib.suppress(ValueError):
                self.casa.unregisterNetworkEventHandler(self._network_event_handler)
            self.casa.registerNetworkEventHandler(self._network_event_handler)

        with contextlib.suppress(ValueError):
            self.casa.unregisterReceiveDiagnosticHandler(self._receive_diagnostic_handler)
        self.casa.registerReceiveDiagnosticHandler(self._receive_diagnostic_handler)

    @property
    def available(self) -> bool:
        """Return True if the controller is available."""
        return self.casa.connected

    @property
    def reconnecting(self) -> bool:
        """Return True if a reconnect loop is active."""
        task = self._reconnect_task
        return task is not None and not task.done()

    @property
    def assumed_available(self) -> bool:
        """Return True if the fixed in-home network is connected or retrying."""
        return self.available or self.reconnecting

    @property
    def in_reconnect_grace(self) -> bool:
        """Return True while reconnecting or waiting briefly for post-reconnect unit states."""
        return self.reconnecting or (
            self.available and time.monotonic() < self._reconnect_grace_until
        )

    def _start_post_reconnect_grace(self) -> None:
        """Keep previously online entities steady while initial post-reconnect states arrive."""
        if self._grace_timer is not None:
            self._grace_timer.cancel()
            self._grace_timer = None
        self._reconnect_grace_until = time.monotonic() + POST_RECONNECT_GRACE_SECONDS
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._grace_timer = loop.call_later(
            POST_RECONNECT_GRACE_SECONDS, self._on_reconnect_grace_expired
        )

    def _on_reconnect_grace_expired(self) -> None:
        self._grace_timer = None
        if not self._stopping:
            self._notify_connection_listeners()

    @property
    def protocol_version(self) -> int | None:
        """Return the cloud protocolVersion for the network if available."""
        raw = getattr(self.casa, "rawNetworkData", None) or {}
        pv = raw.get("network", {}).get("protocolVersion")
        if isinstance(pv, int):
            self._protocol_version = pv
            return pv
        return self._protocol_version

    @property
    def is_classic_network(self) -> bool:
        """Best-effort Classic detection for HA behavior.

        Classic networks should remain controllable even if unit online status is unknown.
        """
        pv = self.protocol_version
        return pv is not None and pv < 10

    def get_units(
        self, control_types: list[UnitControlType] | None = None
    ) -> Iterable[Unit]:
        """Return all units in the network optionally filtered by control type."""

        if not control_types:
            return self.casa.units

        return filter(
            lambda u: any(uc.type in control_types for uc in u.unitType.controls),  # type: ignore[arg-type]
            self.casa.units,
        )

    def get_groups(self) -> Iterable[Group]:
        """Return all groups in the network."""

        return self.casa.groups

    def get_scenes(self) -> Iterable[Scene]:
        """Return all scenes in the network."""

        return self.casa.scenes

    async def disconnect(self) -> None:
        """Disconnects from the controller and disables automatic reconnect."""
        self._stopping = True
        self._reconnect_grace_until = 0.0
        if self._grace_timer is not None:
            self._grace_timer.cancel()
            self._grace_timer = None
        self._connected_event.clear()
        self._reconnect_wakeup.set()
        self._events_manager.set_state(self.conf_entry.entry_id, "unloaded")
        await self._cancel_reconnect_task()

        async with self._reconnect_lock:
            if self.listeners is not None:
                await self.listeners.stop()
            if self._cancel_bluetooth_callback is not None:
                self._cancel_bluetooth_callback()
                self._cancel_bluetooth_callback = None

            # This needs to happen before we disconnect.
            # We don't want to be informed about disconnects initiated by us.
            with contextlib.suppress(ValueError):
                self.casa.unregisterDisconnectCallback(self._casa_disconnect)

            try:
                await self.casa.disconnect()
            except Exception:
                _LOGGER.exception("Error during disconnect.")
            with contextlib.suppress(ValueError):
                self.casa.unregisterUnitChangedHandler(self._unit_changed_handler)

            # Unregister switch event handler if available
            if hasattr(self.casa, "unregisterSwitchEventHandler"):
                with contextlib.suppress(ValueError):
                    self.casa.unregisterSwitchEventHandler(self._switch_event_handler)

            if hasattr(self.casa, "unregisterNetworkEventHandler"):
                with contextlib.suppress(ValueError):
                    self.casa.unregisterNetworkEventHandler(self._network_event_handler)

            with contextlib.suppress(ValueError):
                self.casa.unregisterReceiveDiagnosticHandler(self._receive_diagnostic_handler)

        self._notify_connection_listeners()

    async def _cancel_reconnect_task(self) -> None:
        """Cancel the background reconnect loop during unload/reload."""
        task = self._reconnect_task
        if task is None:
            return

        self._reconnect_task = None
        if task.done() or task is asyncio.current_task():
            return

        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    @callback
    def _casa_disconnect(self) -> None:
        self._connected_event.clear()
        if self.listeners is not None:
            self.listeners.cancel()
        self._events_manager.set_state(self.conf_entry.entry_id, "disconnected")
        if not self._stopping and not getattr(self.hass, "is_stopping", False):
            self._schedule_reconnect("disconnect callback")
        self._notify_connection_listeners()

    def _schedule_reconnect(self, reason: str) -> None:
        """Ensure there is one reconnect loop running."""
        if (
            self._stopping
            or self._auth_failed
            or getattr(self.hass, "is_stopping", False)
        ):
            return
        task = self._reconnect_task
        if task is not None and not task.done():
            return

        _LOGGER.debug("Scheduling Casambi reconnect for %s (%s).", self.address, reason)
        self._reconnect_task = self.conf_entry.async_create_background_task(
            self.hass, self._reconnect_loop(), "Casambi reconnect"
        )

    async def _sleep_reconnect_backoff(self, delay: float) -> None:
        """Wait for backoff delay while waking immediately on reconnect, stop, or gateway reappearance."""
        self._reconnect_wakeup.clear()
        sleep_task = asyncio.create_task(asyncio.sleep(delay))
        connected_task = asyncio.create_task(self._connected_event.wait())
        wakeup_task = asyncio.create_task(self._reconnect_wakeup.wait())
        tasks = (sleep_task, connected_task, wakeup_task)
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _reconnect_loop(self) -> None:
        """Keep reconnecting until the fixed in-home Casambi network is back."""
        failures = 0
        try:
            while (
                not self._stopping
                and not getattr(self.hass, "is_stopping", False)
                and not self.casa.connected
            ):
                delay = RECONNECT_BACKOFF_SECONDS[
                    min(failures, len(RECONNECT_BACKOFF_SECONDS) - 1)
                ]
                _LOGGER.debug(
                    "Waiting %s seconds before reconnecting to Casambi network %s.",
                    delay,
                    self.address,
                )
                await self._sleep_reconnect_backoff(delay)

                if (
                    self._stopping
                    or getattr(self.hass, "is_stopping", False)
                    or self.casa.connected
                ):
                    return

                if not self.is_dongle_transport and not self.gateway_failover:
                    device = self._gateway_device()
                    if device is None:
                        self._gateway_was_missing = True
                        failures += 1
                        _LOGGER.debug(
                            "Skipping Casambi reconnect. HA reports %s not present.",
                            self.gateway_address,
                        )
                        continue
                    self._gateway_was_missing = False

                try:
                    connected = await self.try_reconnect()
                except ConfigEntryAuthFailed:
                    self._auth_failed = True
                    _LOGGER.exception(
                        "Authentication failed reconnecting to Casambi network %s. "
                        "Stopping reconnect loop.",
                        self.address,
                    )
                    return
                except Exception as err:
                    failures += 1
                    _LOGGER.warning(
                        "Error reconnecting to Casambi network %s (%s: %s). "
                        "Retrying.",
                        self.address,
                        type(err).__name__,
                        err,
                        exc_info=True,
                    )
                    continue

                if connected or self.casa.connected:
                    _LOGGER.info("Reconnected to Casambi network %s.", self.address)
                    return

                failures += 1
                _LOGGER.debug(
                    "Casambi reconnect attempt for %s did not connect. Retrying.",
                    self.address,
                )
        finally:
            if self._reconnect_task is asyncio.current_task():
                self._reconnect_task = None
            self._notify_connection_listeners()

    async def try_reconnect(self) -> bool:
        """Attempt to reconnect to the Casambi network after cleanup."""
        if self._stopping or getattr(self.hass, "is_stopping", False):
            return False
        if self._reconnect_lock.locked():
            return False

        # Use locking to ensure that only one reconnect can happen at a time.
        await self._reconnect_lock.acquire()
        attempt_done = asyncio.Event()
        self._reconnect_attempt_done = attempt_done

        try:
            if self.listeners is not None:
                await self.listeners.stop()
            try:
                if isinstance(self.casa, Casambi):
                    # Preserve loaded network metadata/units across reconnects.
                    await self.casa.disconnectClient()
                else:
                    await self.casa.disconnect()
            # HACK: This is a workaround for https://github.com/lkempf/casambi-bt-hass/issues/26
            # We don't actually need to disconnect except to clean up so this should be ok to ignore.
            except AttributeError:
                _LOGGER.debug("Unexpected failure during disconnect.")
            await self.connect()
            return self.casa.connected
        finally:
            attempt_done.set()
            if self._reconnect_attempt_done is attempt_done:
                self._reconnect_attempt_done = None
            self._reconnect_lock.release()

    async def _wait_for_inflight_reconnect(self) -> bool:
        """Wait for an in-flight try_reconnect() attempt without sleeping on backoff timers."""
        attempt_done = self._reconnect_attempt_done
        if attempt_done is None:
            return self.casa.connected
        with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
            await asyncio.wait_for(
                attempt_done.wait(), timeout=COMMAND_RECONNECT_WAIT_TIMEOUT
            )
        return self.casa.connected

    async def ensure_connected(self) -> None:
        """Connect immediately before sending a command, or fail loudly."""
        if self.casa.connected:
            return
        if self._stopping:
            raise HomeAssistantError(
                f"Casambi network {self.address} is shutting down; command not sent"
            )

        if self._reconnect_lock.locked():
            if await self._wait_for_inflight_reconnect():
                return

        self._schedule_reconnect("on-demand command")
        try:
            connected = await self.try_reconnect()
        except ConfigEntryAuthFailed:
            raise
        except Exception as err:
            self._schedule_reconnect("on-demand command failed")
            raise HomeAssistantError(
                f"Casambi network {self.address} is reconnecting; command not sent"
            ) from err

        if not connected and not self.casa.connected:
            # Another concurrent command may have grabbed _reconnect_lock right before us.
            if self._reconnect_lock.locked() and await self._wait_for_inflight_reconnect():
                return
            self._schedule_reconnect("on-demand command still disconnected")
            raise HomeAssistantError(
                f"Casambi network {self.address} is reconnecting; command not sent"
            )

    async def async_send(self, action: Callable[[], Awaitable[_T]]) -> _T:
        """Run a BLE command with transparent one-shot reconnect+retry on stale links."""
        await self.ensure_connected()
        try:
            result = await action()
            if self.casa.connected and not self._connected_event.is_set():
                self._start_post_reconnect_grace()
                self._connected_event.set()
                self._events_manager.set_state(self.conf_entry.entry_id, "connected")
                # The library can reconnect inside send(), bypassing connect().
                if self.listeners is not None:
                    await self.listeners.stop()
                    if not self._stopping and self.casa.connected:
                        self.listeners.start()
                self._notify_connection_listeners()
            return result
        except (
            ConnectionStateError,
            BluetoothError,
            NetworkNotFoundError,
            BleakError,
            TimeoutError,
            asyncio.TimeoutError,
        ) as first_err:
            if self._stopping:
                raise HomeAssistantError(
                    f"Casambi network {self.address} is shutting down; command not sent"
                ) from first_err
            _LOGGER.warning(
                "Casambi command on %s failed due to transport error (%s: %s); "
                "reconnecting and retrying once.",
                self.address,
                type(first_err).__name__,
                first_err,
            )
            self._connected_event.clear()
            self._schedule_reconnect("command transport failure")
            self._notify_connection_listeners()
            try:
                if self._reconnect_lock.locked():
                    reconnected = await self._wait_for_inflight_reconnect()
                else:
                    reconnected = await self.try_reconnect()
                if not reconnected and not self.casa.connected:
                    if self._reconnect_lock.locked():
                        reconnected = await self._wait_for_inflight_reconnect()
                if not reconnected and not self.casa.connected:
                    raise HomeAssistantError(
                        f"Casambi network {self.address} lost connection; command not sent"
                    ) from first_err
                return await action()
            except HomeAssistantError:
                raise
            except ConfigEntryAuthFailed:
                raise
            except Exception as retry_err:
                self._schedule_reconnect("command retry failed")
                raise HomeAssistantError(
                    f"Casambi network {self.address} failed to send command after reconnect"
                ) from retry_err

    async def async_health_check(self, _now: datetime | None = None) -> None:
        """Passively detect silently dead links or stopped reconnect loops without BLE traffic."""
        if (
            self._stopping
            or self._auth_failed
            or getattr(self.hass, "is_stopping", False)
        ):
            return
        if isinstance(self.casa, Casambi):
            client = getattr(self.casa, "_casaClient", None)
            if (
                client is not None
                and not getattr(client, "is_link_alive", True)
                and not self.reconnecting
                and not self._reconnect_lock.locked()
            ):
                _LOGGER.warning(
                    "Casambi health watchdog detected dead %s link for %s; scheduling reconnect.",
                    self.transport,
                    self.address,
                )
                self._casa_disconnect()
                return
        if (
            not self.casa.connected
            and not self.reconnecting
            and not self._reconnect_lock.locked()
        ):
            _LOGGER.warning(
                "Casambi health watchdog found %s disconnected without active reconnect; restarting loop.",
                self.address,
            )
            self._connected_event.clear()
            self._schedule_reconnect("health watchdog")
            self._notify_connection_listeners()
            return
        if self.is_dongle_transport and self.casa.connected:
            await self._async_emit_dongle_stats()

    def register_unit_updates(self, unit: Unit, c: Callable[[Unit], None]) -> None:
        """Register a callback for unit updates.

        :param unit: The unit for which changes should be reported.
        :param c: The callback.
        """
        self._callback_map.setdefault(unit.deviceId, []).append(c)

    def unregister_unit_updates(self, unit: Unit, c: Callable[[Unit], None]) -> None:
        """Unregister a callback for unit updates.

        :param unit: The unit for which changes should no longer be reported.
        :param c: The callback.
        """
        callbacks = self._callback_map.get(unit.deviceId)
        if callbacks is None:
            return
        with contextlib.suppress(ValueError):
            callbacks.remove(c)

    @callback
    def _unit_changed_handler(self, unit: Unit) -> None:
        if (
            not self.casa.connected
            and not self._stopping
            and not self._auth_failed
            and not self.reconnecting
            and not getattr(self.hass, "is_stopping", False)
        ):
            # Ensure entities see reconnecting=True before state updates run so
            # brief disconnects do not flash unavailable.
            self._schedule_reconnect("disconnect unit update")
        callbacks = self._callback_map.get(unit.deviceId)
        if not callbacks:
            return
        for c in tuple(callbacks):
            try:
                c(unit)
            except Exception:
                _LOGGER.exception(
                    "Error in unit update callback for unit %s", unit.deviceId
                )

    @callback
    def _network_event_handler(self, event_data: dict) -> None:
        """Expose profile changes and input notifications to HA's event stream."""
        kind = event_data["type"]
        if kind in ("battery", "overheat") and event_data["source"] == "unit_state":
            raw = event_data["raw_value"]
            if type(raw) is not int or raw < 0:
                raise ValueError("Invalid Casambi diagnostic wire value")
            self.unit_diagnostic_values[
                (event_data["unit"], kind, event_data["control_index"])
            ] = raw
            if kind == "overheat" and raw not in (0, 1, 2):
                _LOGGER.warning(
                    "Unrecognized thermal status %s for Unit %s, control %s",
                    raw, event_data["unit"], event_data["control_index"],
                )
        try:
            self._events_manager.event(self.conf_entry.entry_id, event_data)
        except Exception:
            _LOGGER.exception("Failed to submit Casambi network event to archive")
        self.hass.bus.async_fire(
            f"{DOMAIN}_network_event",
            {**event_data, "entry_id": self.conf_entry.entry_id},
        )

    @callback
    def _receive_diagnostic_handler(self, diagnostic: dict) -> None:
        """Forward safe receive metadata without duplicating the BLE connection."""
        try:
            self._events_manager.diagnostic(self.conf_entry.entry_id, diagnostic)
        except Exception:
            _LOGGER.exception("Failed to submit Casambi receive diagnostic to archive")

    @callback
    def _switch_event_handler(self, event_data: dict) -> None:
        """Handle switch events from the Casambi network."""
        _LOGGER.debug("Switch event received: %s", event_data)
        for cb in tuple(self._switch_event_callbacks):
            try:
                if inspect.iscoroutinefunction(cb):
                    self.conf_entry.async_create_task(
                        self.hass, cb(event_data), "switch_event_callback"
                    )
                else:
                    cb(event_data)
            except Exception:
                _LOGGER.exception("Error in switch event callback %r", cb)

    def register_switch_event_callback(self, callback: Callable[[dict], None]) -> None:
        """Register a callback for switch events."""
        self._switch_event_callbacks.append(callback)
        _LOGGER.debug("Registered switch event callback: %s", callback)

    def unregister_switch_event_callback(self, callback: Callable[[dict], None]) -> None:
        """Unregister a callback for switch events."""
        if callback in self._switch_event_callbacks:
            self._switch_event_callbacks.remove(callback)
            _LOGGER.debug("Unregistered switch event callback: %s", callback)

    @callback
    def _bluetooth_callback(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
        _change: bluetooth.BluetoothChange,
    ) -> None:
        if self._stopping or self._auth_failed:
            return
        if not self.casa.connected and service_info.connectable:
            if self.gateway_failover:
                if self.bluetooth_source not in (AUTO, service_info.source):
                    return
                if service_info.address.upper() != self.gateway_address.upper():
                    payload = service_info.manufacturer_data.get(
                        CASAMBI_MANUFACTURER_ID
                    )
                    network = bytes.fromhex(self.address.replace(":", ""))
                    if not payload or gateway_unit_id(payload, network) is None:
                        return
                if self._gateway_was_missing:
                    # Busy receivers still advertise. Keep the retry timer in
                    # effect until this advertisement offers a usable path.
                    available, allocated = async_receiver_capacity(self.hass)
                    if (
                        service_info.source not in available
                        or service_info.address.upper() in allocated
                    ):
                        return
            if self._gateway_was_missing:
                self._gateway_was_missing = False
                self._reconnect_wakeup.set()
            self._schedule_reconnect("bluetooth advertisement")
