# Casambi Bluetooth Revamped

[![Discord](https://img.shields.io/discord/1186445089317326888)](https://discord.gg/jgZVugfx)

An enhanced fork of the [original Casambi Bluetooth integration](https://github.com/lkempf/casambi-bt-hass) by [@lkempf](https://github.com/lkempf), with additional features for better switch and relay support.

> ⚠️ **DEVELOPMENT WARNING**: This repository is used as a development environment. Things might break at any moment. It's recommended to wait at least 1 day after a new release before updating to ensure stability. All stable changes will be merged back to the original repository.
> 
> **When to use this fork**: Use this version if you need Classic firmware support, want to use Casambi switches in Home Assistant (usable but still being improved), or need relay support. Otherwise, stick with the original integration.

## What's Enhanced

- **Dual connection paths (Bluetooth GATT or nRF52840 USB RF Mesh Dongle)** - Choose between standard Bluetooth (BLE GATT, zero extra hardware) and direct 2.4 GHz Casambi Evolution RF Mesh via a flashed nRF52840 USB Dongle (passive RX + active TX control, zero BLE contention, full raw wireless-switch capture), and switch anytime via **Reconfigure** without losing devices or entities
- **Full real-time mesh events (EVO)** - Streams live mesh invocations (lighting commands, scene switches, presence/absence, state updates, and switch inputs) over BLE GATT Type 7 (`flags=0x03`) or directly over the RF Mesh Dongle
- **Classic protocol support** - Lighting fixtures on Classic (legacy) Casambi firmware networks: on/off, dimming, and live state sync from the Casambi app. More testers welcome!
- **Switch event support** - Physical switch button press/hold/release events (wired + wireless)
- **Automation blueprints** - Ready-to-use blueprints for button automations
- **Fixed relay status** - Properly reports the status of relay units (also merged to the original integration)
- **Based on casambi-bt-revamped** - Uses an enhanced version of the underlying library (protocol-level INVOCATION parsing)

## Quick Start

### Installation

#### HACS (Recommended)
1. Add this repository as a custom repository in HACS
2. Search for "Casambi Bluetooth Revamped" and install
3. Restart Home Assistant

#### Manual
1. Copy the `custom_components/casambi_bt` folder to your `config/custom_components/`
2. Restart Home Assistant

#### Switching from the original integration

Both integrations use the `casambi_bt` folder, so HACS installs this fork only
after the original is uninstalled, and the original can only be uninstalled
once its network is removed. Your entities survive the switch:

1. Make sure you know the network password from the Casambi app.
2. Settings → Devices & Services → Casambi Bluetooth: delete the network.
3. HACS: uninstall `lkempf/casambi-bt-hass`.
4. HACS: install this repository and restart Home Assistant.
5. Add the network again ([Configuration](#configuration)) with the same password.

Add it again within 30 days: Home Assistant keeps deleted entities and devices
that long and restores their entity IDs, names, areas and labels when they come
back, so automations, dashboards and history keep working. The cached network in
`config/.storage/casambi_bt/` is not deleted by these steps.

### Configuration
1. Go to Settings → Devices & Services → Add Integration → search for **"Casambi Bluetooth"**
2. **Step 1 — Choose configuration source:**
   - **New setup (Casambi cloud):** Enter your network MAC address & password from the Casambi app (verifies credentials and downloads the network configuration — no Bluetooth adapter needed at this step).
   - **Import backup file:** Upload an exported offline backup `.json` to restore keys and configuration without contacting the cloud.
3. **Step 2 — Choose connection method:**
   - **Bluetooth (BLE GATT):** Zero extra hardware. Choose the network address or pin an individual EVO node as the GATT target.
   - **RF Mesh (nRF52840 USB Dongle):** Direct Evolution RF Mesh RX + active control without Bluetooth contention. Pick your flashed USB dongle serial port (or enter `/dev/serial/by-id/...`), and choose active RF control (TX) or passive sniffer mode.

### Connection method & Reconfigure (Bluetooth ↔ RF Mesh Dongle)

For any existing network, open Settings → Devices & Services → Casambi Bluetooth,
then use the entry's menu → **Reconfigure**. You can switch freely between the two
connection paths while keeping the exact same network identity, HA devices, entity IDs,
automations, and event history:

- **Bluetooth (BLE GATT node):** Lists connectable Bluetooth nodes with names, unit IDs,
  MAC addresses, and strongest snapshot RSSI. Selecting the network address retains
  Casambi's network-level connection behavior. An individual node remains the
  GATT target by default. Leave **Primary Bluetooth receiver** on **Auto**
  for Home Assistant's usual routing or select a specific adapter or proxy.
- **nRF52840 USB RF Mesh Dongle:** Connects directly to the Casambi Evolution 2.4 GHz
  RF mesh over USB serial using a flashed nRF52840 dongle (e.g. Makerdiary / GeeekPi
  nRF52840 MDK USB Dongle with UF2 drag-and-drop bootloader, firmware in
  `casambi-bt/firmware/nrf52840_mdk_dongle/`).
  - **Enable active RF control (TX):** Enabled by default so HA lights, groups, and scenes
    control fixtures directly over RF mesh (`pkt_type 3`). Uncheck to run as a read-only
    passive RF mesh listener.
  - **Virtual mesh unit ID (`0 = Auto`):** Automatically selects an unused unit ID
    (`250..1`) for outgoing RF mesh commands, or lets you pin a specific ID (`1..250`).
  - **Automatic USB reconnect:** Unplugging/replugging the dongle automatically recovers
    without touching Bluetooth scanners.

Saving reloads only that config entry. Existing Bluetooth setups require no changes and
continue working identically.

The integration requires Home Assistant 2026.9 or newer and a matching
`casambi-bt-revamped` library build. Install the matching library and integration
builds together.

### Primary Bluetooth failover (EVO)

In **Reconfigure → Bluetooth**, enable **Switch nodes if the primary is
unavailable** to let another node in the same network take over control.
This option is off by default. Leave **Primary Bluetooth receiver** on **Auto**
to allow another adapter or proxy to take over too. A selected receiver stays
fixed even during failover.

At startup and on reconnect, HA tries the preferred node first, then other
reachable nodes by signal strength. Nodes reserved for manual listeners are
last. Listeners release their slots before reconnection and restart after the
primary connects. If all receivers are full, HA waits and retries.

A healthy replacement stays connected until the next reconnect. The original
selection is saved. The **Status** sensor shows the preferred address, active
address, unit and failover state in `primary_gateway`.

### Auxiliary Bluetooth listeners (EVO)

Open **Reconfigure → Bluetooth → Auxiliary listeners** and add one row per extra
connection. Each row defaults to **Auto** for both the Casambi node and Bluetooth
receiver. You can pin either field or both. To improve reception near a particular
switch, try a mains-powered node in that room. Remove all rows to return to a
single connection. Existing entries start with no listeners.

Each listener needs a different EVO node and one free connection on a local
Bluetooth adapter or an active Bluetooth proxy. Receivers can be shared. A
receive-only scanner or an nRF52840 running the RF Mesh firmware cannot open
these connections. If a pinned receiver is unavailable, the row waits for it.
The network's **Status** sensor shows the actual node and receiver for each row
in `auxiliary_gateways`.

Auto checks signal strength at connection time. It favors HA device areas
with less coverage, then less-used receivers, among nodes within 10 dB of
the strongest link and at least −75 dBm. Links at −65 dBm or stronger always
qualify. When all links are weaker than −75 dBm, Auto takes the strongest.
Assign areas to the Casambi devices in HA for better coverage. Signal strength
alone cannot determine where a node sits. A dropped link retries independently
and healthy links stay in place.

### Offline start and backup files

The network starts from its cached configuration, so restarts work without the
Casambi cloud. With a password the cloud is checked in the background at startup
and every 24 hours; changes made in the Casambi app (added or removed units)
reload the entry. A rejected password starts reauthentication while the network
keeps running.

To move to a new Home Assistant:

1. Open the Casambi panel, choose the network and click **Download backup**.
2. On the new installation: Settings → Devices & Services → Add Integration →
   Casambi Bluetooth → **Backup file**, and upload the file.

The entry is created from the file without the cloud and without a Bluetooth
check; it connects as soon as Home Assistant sees the network. The file holds the
network keys and password, so store it like a password. An entry whose password
is empty never contacts the cloud.

## Features

### Battery and thermal diagnostics

Devices whose fixture profile declares `battery` or `overheat` controls gain
diagnostic sensors on their existing HA device. Battery uses HA's battery class,
percentage unit and measurement statistics. It follows Android 3.21.0 `mf3.C2`:
values 1–100 are percentages; larger values use the app's 169–203 lookup curve.
Zero means no reading, so it is shown as unknown. The received wire value remains
in the `raw_value` attribute. Sleeping battery switches retain their last reading.

Thermal status is an enum: `normal` (0), `was_overheated` (1) or `overheated` (2),
matching Android `r73` / `ud3.z1`. A past thermal event is distinct from active
overheating; the reserved code 3 is unknown and produces a warning. Entity names
and enum labels follow HA's English, German, Dutch or Simplified Chinese locale.
Only actually received fields supply readings; profile defaults and unreceived
parts of a partial state do not become sensor values. After reload, diagnostics
remain unknown until a new report arrives. No extra GATT connection is opened.

### 📱 Switch Button Events
Physical switches fire events for automations:
- Button press, hold, and release detection
- Hold/release-after-hold are emitted when the device/firmware sends them (no timer-based synthesis)
- Support for short/long press actions

> **Known limitation (wireless/battery switches):** On short clicks (~130–200 ms), wireless switches may occasionally miss `button_press` events over BLE GATT (even with EVO `flags=0x03` enabled). Evolution firmware stores non-unique `ButtonEvent` frames (`target_type=0x06`, `unique=0`) in a per-button slot where a quick `release` can overwrite an un-flushed `press` before GATT delivers it, and mains-powered nodes only mirror `NotifyInput` (`target_type=0x12`) for `release`/`hold` (not `press`).
>
> **How to mitigate:**
> - **Add an auxiliary Bluetooth listener** on another EVO node. It can supply a real press that the primary missed. Commands, state updates, holds, releases and press durations stay on the primary connection.
> - **Trigger short-press automations on `button_release` instead of `button_press`** — `release` is backed by both `ButtonEvent` and `NotifyInput` and is far more reliable on wireless switches.
> - **Pin the GATT connection to a nearby mains node** (Settings → Devices & Services → Casambi Bluetooth → Reconfigure → Bluetooth → choose a mains luminaire close to the switch) to reduce mesh hops and overwrite latency.
> - **Switch to the nRF52840 USB RF Mesh Dongle path** (Reconfigure → nRF52840 USB RF Mesh Dongle) to receive raw on-air RF mesh packets directly without gateway slot overwrites.
> - Wired switches send `NotifyInput` for both press and release and are not affected by this wireless press asymmetry.

[**→ Detailed Switch Event Documentation**](docs/SWITCH_EVENTS.md)

### Network Events

With a library build providing `registerNetworkEventHandler`, the integration fires
`casambi_bt_network_event` with `entry_id` and the library's event fields. Listen
for it in Developer Tools → Events. `source="unit_state"` reports fixture-control
changes; `source="invocation"` preserves received type 7 frames:

- `source_stream="button_event"` and `"notify_input"` carry physical switch observations.
- `source_stream="invocation"` carries live mesh invocations mirrored by the EVO gateway node (when the library sends firmware-verified handshake flag `0x03`), including unit/group/scene control commands (`FunctionSetLevel`, `FunctionSetTemperature`, `FunctionSetColor*`, `FunctionSceneSwitch`, `FunctionSetState`), presence/absence reports (`FunctionPresence`, `FunctionAbsence`), and response traces (`FunctionResponseTrace`). Decoded target metadata (`target_type_name`, `target_id`, `target_name`, `target_units`) is searchable and shown in the inspector, while generic/parameter/system payloads remain opaque. Set `CASAMBI_BT_EVO_ALL_INVOCATIONS=0` to revert to the standard filtered (`0x01`) mode.

Raw protocol indices are retained and reports from the two switch sources are not merged
into one physical click. Existing `casambi_bt_switch_event` automations keep their
semantic API and ignore non-switch invocations.

An accepted auxiliary press carries `listener_unit` in the viewer and in
`casambi_bt_switch_event`. This identifies the first node that delivered the
press. Later primary copies can still appear in the raw network archive.
Use `casambi_bt_switch_event` for one automation trigger per action.

The **Casambi** sidebar panel (`/casambi-events`, administrator accounts) shows
these observations over HA's authenticated WebSocket connection. Switch rows
include the unit ID, button label and press/release action. Select a row for
decoded fields and JSON; new events and reconnects keep the inspector open.
Click `Unit #N` to open the corresponding HA device. The inspector also lists its
current registered entities, with enabled entities opening HA's native details.

Capture continues while the panel is closed or display is paused. The dedicated
SQLite archive survives HA restarts and has no automatic row-count or age cutoff.
Search, filters, history paging and JSONL export cover the complete saved archive;
the 250-row resident page is only a display bound. BLE, HA connection and archive
failures have separate status. The panel shares the integration's existing GATT
client and does not require the Mac demo server.

Install the matching library/integration builds together and restart HA to
register the panel. See the [viewer contract and installation notes](docs/NETWORK_EVENTS_VIEWER_DESIGN.md)
for button-label provenance, storage behavior, API details and validation limits.

### 🎯 Automation Blueprints
Import ready-to-use blueprints with one click:

[![Toggle and Dim](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fraw.githubusercontent.com%2Frankjie%2Fcasambi-bt-hass%2Fmain%2Fblueprints%2Fautomation%2Fcasambi_bt%2Fbutton_toggle_and_dim.yaml) **Toggle and Dim** - All-in-one light control (short press = toggle, hold = dim)

[![Button Actions](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fraw.githubusercontent.com%2Frankjie%2Fcasambi-bt-hass%2Fmain%2Fblueprints%2Fautomation%2Fcasambi_bt%2Fbutton_short_long_press.yaml) **Button Actions** - Versatile automation for any button event

[![Cover Control](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fraw.githubusercontent.com%2Frankjie%2Fcasambi-bt-hass%2Fmain%2Fblueprints%2Fautomation%2Fcasambi_bt%2Fbutton_cover_control.yaml) **Cover Control** - Smart blind/cover control (press = open/close/stop, hold = continuous)

[**→ Blueprint Documentation & Examples**](docs/BLUEPRINTS.md)

### 💡 Supported Devices
- Lights (dimmer, color, temperature, on/off)
- Light groups
- Scenes
- Switches (as events, not entities)
- Relays

Classic (legacy) firmware notes:
- Discovery includes both EVO (`FE4D`) and Classic (`CA5A`) advertisements.
- On/off, dimming, and bidirectional state sync are working for lighting fixtures.
- Changes made in the Casambi app are reflected in HA in real time.
- More testers welcome — if you have a Classic network, please [open an issue](https://github.com/rankjie/casambi-bt-hass/issues) with your experience.

## Network Setup

**Important**: Your Casambi network must be configured correctly:
1. Enable "Bluetooth control" in the Casambi app
2. Set a network password
3. See the [original setup guide](https://github.com/lkempf/casambi-bt#casambi-network-setup) for details

## Troubleshooting

Enable debug logging in `configuration.yaml`:
```yaml
logger:
  default: info
  logs:
    CasambiBt: debug
    custom_components.casambi_bt: debug
```

For issues, please include:
- Debug logs (sanitize sensitive data)
- Your network configuration
- Device types you're trying to control

## Credits

This integration is based on the excellent work by [@lkempf](https://github.com/lkempf):
- Original integration: [casambi-bt-hass](https://github.com/lkempf/casambi-bt-hass)
- Original library: [casambi-bt](https://github.com/lkempf/casambi-bt)

## Development

For development setup and contribution guidelines, see the [original repository](https://github.com/lkempf/casambi-bt-hass#development).

## License

This project maintains the same license as the original work.
