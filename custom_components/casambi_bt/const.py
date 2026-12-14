"""Constants for the Casambi Bluetooth integration."""

from datetime import timedelta
from typing import Final

from homeassistant.const import Platform

DOMAIN: Final = "casambi_bt"

PLATFORMS = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.COVER, Platform.LIGHT, Platform.SCENE, Platform.NUMBER, Platform.SENSOR, Platform.SWITCH]

CONF_IMPORT_GROUPS: Final = "import_groups"
CONF_GATEWAY_ADDRESS: Final = "gateway_address"
CONF_GATEWAY_FAILOVER: Final = "gateway_failover"
CONF_BLUETOOTH_SOURCE: Final = "bluetooth_source"
CONF_AUXILIARY_GATEWAYS: Final = "auxiliary_gateways"
AUTO: Final = "auto"
CONF_BACKUP: Final = "backup"
CONF_TRANSPORT: Final = "transport"
CONF_DONGLE_PORT: Final = "dongle_port"
CONF_DONGLE_UNIT_ID: Final = "dongle_unit_id"
CONF_DONGLE_TX_ENABLED: Final = "dongle_tx_enabled"

TRANSPORT_BLUETOOTH: Final = "bluetooth"
TRANSPORT_DONGLE: Final = "dongle"

# The network starts from its cached configuration; the cloud is only checked
# for changes in the background at this interval.
NETWORK_REFRESH_INTERVAL: Final = timedelta(hours=24)
