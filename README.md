# Smappee EV & Energy

> [!IMPORTANT]
> This is a personal project developed by me and I am not affiliated with Smappee in any way. Use at your own risk.

## About

This integration requires Home Assistant 2026.12 or newer.

This Home Assistant integration provides extended local control and monitoring for Smappee EV chargers, including charging modes, current limits, availability control, LED brightness, and status feedback. It is intended for users who want to integrate their Smappee EV charger more deeply into Home Assistant, EVCC, or other energy management setups. Depending on your device and configuration, energy-related data may also be available.

Feel free to join the Discord channel if you have questions, want to share feedback, or would like to contribute!

<div align="center">

[![HACS][hacs-shield]][hacs-url]
[![Release][release-shield]][release-url]
[![Issues][issues-shield]][issues-url]
[![Usage][usage-shield]][usage-url]
[![Downloads][downloads-shield]][downloads-url]
[![Downloads-latest][downloads-latest-shield]][downloads-latest-url]
[![Hassfest][hassfest-shield]][hassfest-url]
[![Lint][lint-shield]][lint-url]
[![Coverage][coverage-shield]][coverage-url]
[![License][license-shield]][license-url]
[![Commits][commits-shield]][commits-url]
[![Stars][stars-shield]][stars-url]
[![Pull Requests][pulls-shield]][pulls-url]
[![Community][community-shield]][community-url]
[![Discord][discord-shield]][discord-url]
</div>

## Help wanted: share your diagnostics

Do you have Output Modules, Comfort Plugs, Smappee Switches, gas or water
meters, a home battery, or several chargers, gateways or service locations?
Your report helps add support for more Smappee hardware.

1. Install 2026.12.4 or newer, restart Home Assistant and wait a few minutes.
2. Under **Settings → Devices & services → Smappee EV**, open the entry's menu
   and select **Download diagnostics**.
3. Review the file, because both channels are public. Serial numbers show only
   their first three and last two digits. Share it on
   [GitHub Discussions](https://github.com/myny-git/smappee_ev/discussions) or
   [Discord][discord-url] with a short list of your Smappee hardware.

## What's new in 2027.1.2

- New charging sessions appear promptly, also when one car charges right after
  another. The **RFID card** and **Session energy** sensors could stay on the
  previous session for five minutes or longer.

## What's new in 2027.1.1

- Optional **RFID card** sensor per connector, which shows the card of the
  running session. Use it to
  [identify vehicles in EVCC](docs/EVCC.md#identify-vehicles-by-rfid-card).
  The sensor is disabled by default.

## What's new in 2027.1.0

**Requires Home Assistant 2026.12 or newer.** Update Home Assistant first.

- Turn Smappee's maximum capacity on or off with the
  [capacity protection switch](docs/HA_integration.md#capacity-protection).
  While it is off, Smappee no longer guards your peak and you must do so yourself.
- New sites, chargers, connectors, CT submeters and Output Module switches
  appear automatically. [How discovery works](docs/HA_integration.md#hardware-discovery).
- Changing the offline charging current and switching offline charging at the
  same time now preserves both settings.

## What's new in 2026.12.4

- Diagnostics and logs show only the first three and last two digits of serial
  numbers.
  Use this version if you want to share a report.

## What's new in 2026.12.3

- Output Module switches report rejected logins immediately, and commands that
  cannot be sent or verified show an error.
- [Diagnostics](#service-locations-in-diagnostics) cover all service locations
  and recognise more Smappee devices. They do not add entities for them yet.
- The MQTT connectivity sensor no longer exposes `site_uuid`. Update templates
  that use this attribute.

## What's new in 2026.12.2

**Requires Home Assistant 2026.11 or newer.** Update Home Assistant first
if you still use 2026.10. After updating Smappee EV, restart Home Assistant.

- Control [Smappee Output Module](#smappee-output-module) switches and
  follow changes made in the Smappee app.
- Monitor power and energy for individual appliances with [CT submeters](#ct-submeters).
- View [Standard charging windows and Smart departures](#charging-schedules)
  and check which schedule groups are enabled for each connector.

See the [changelog](CHANGELOG.md) for site limits, LED updates and diagnostics.

## Breaking changes in the 2026.12.x version

> [!CAUTION]
> Make a Home Assistant backup before updating. Connectors become child devices
> of their charging station, and Home Assistant cannot convert them back: after
> this update, an older release can no longer load the connector entities. To
> go back, restore the backup. Automations that target a charging station by
> device now also reach its connector entities. See the [changelog](CHANGELOG.md).

## Breaking changes in the 2026.7.x version

> [!CAUTION]
> Review your Home Assistant configuration after upgrading. Entity names and
> device assignments have changed and older config entries may rebuild their
> entity/device registry during reauthentication. As a result, entity IDs can
> change.

## 🔧 Features

This custom integration unlocks **more control over your Smappee** charger and connects it directly to Home Assistant. It is based on the Smappee Dashboard API calls and mqtt.smappee.net.

### API architecture

- MQTT remains the live data source for power, current, energy and fast charger state.
- Smappee Dashboard REST API v10/v11 is used for discovery, station details, charger configuration, capacity protection, overload protection, recent sessions and charger availability.
- Dashboard v10/v11 calls are used for charging mode, start, pause, stop, percentage/current limit, LED brightness, min surplus percentage and availability.
- Dashboard configuration data refreshes at most every 30 minutes, with a forced refresh shortly after supported dashboard writes.
- Smartdevice polling runs every 30 minutes with fresh charger MQTT traffic, or every 5 minutes when MQTT is unavailable/stale or station/connector REST data is unavailable. Station and connectors share one list per service location within each station refresh. Supported writes trigger an extra check after 2 minutes; local freshness checks do not make API calls.

### MQTT measurements and connector targeting

Power, current, voltage and energy fields are processed independently. An omitted,
empty, invalid or truncated mapped measurement group keeps its previous value; an
explicit zero remains a valid measurement. Incomplete phase arrays are not filled
with synthetic zeros. This does not change the existing energy-counter reset policy.

Connector services require an unambiguous match. If two charging stations both
have connector 1, include `station_serial` to identify the intended station:

```yaml
action: smappee_ev.set_current
data:
  service_location_id: 123
  station_serial: "YOUR_STATION_SERIAL"
  connector_id: 1
  current: 10
```

The same optional field is available for start, pause, stop, resume and charging
mode actions. Ambiguous calls now fail instead of selecting the first station;
existing automations using ambiguous connector numbers must add the serial.

Capacity and overload site settings now have unique IDs independent of the
selected charging station. Existing registry entries are migrated in place during
number platform setup, preserving entity IDs and user customizations. If duplicate
entries already exist, they are retained and a warning is logged; they are not
automatically deleted.

### Charging schedules

Each connector has four **read-only** schedule entities. The Smappee web
dashboard doesn't offer schedule controls. Use the Smappee app to create,
edit, enable, disable or delete Standard and Smart schedules and to change
charging targets.

- **Standard charging schedule** shows the start time of the window Smappee
  marks as upcoming. The state is unknown when the group is disabled or no
  window is marked. Its attributes include the end time, days and whether the
  window crosses midnight.
- **Smart charging schedule** shows the next departure. It uses Smappee's
  selection first, then the weekly schedule and Home Assistant's local time
  if no departure is marked. Older Dashboard responses still work.
- **Standard charging schedules enabled** and **Smart charging schedules
  enabled** show the two group settings. A group can remain on when all
  individual schedules are off. Check `enabled_schedule_count` and the
  `schedules` attribute on the corresponding time sensor for the details.

The integration checks schedules during the regular 30-minute Dashboard
refresh. A change in charging mode, optimisation strategy or presence of
the optimisation target in MQTT charging state messages can trigger an
earlier read for the affected connector. Edits to times alone may only
appear after the regular refresh.

### CT submeters

Smappee EV automatically adds a device under the site for each non-charger
`APPLIANCE` with supported MQTT measurements. The device uses the name configured
in Smappee. New meters appear at the next successful hardware scan, normally
within six hours. Reload the integration after renaming a meter or to check
for additions immediately.

**Power** (W) and **Energy import** (kWh) are enabled by default when available.
On the device page you can also enable energy export, reactive power and
per-phase power, current and power factor. The integration uses the phases and
channels configured for each meter. It only calculates a phase's power factor
when active and reactive power arrive in the same message. The ratio is
`P / √(P² + Q²)` and is unknown when both values are zero.

Energy totals come from the meter counters. A missing phase leaves the previous
total in place. Each sensor becomes unavailable after five minutes without a
valid reading. Submeters do not change the existing household consumption,
grid, solar, battery or EV measurements.

### Diagnostics for unrecognised measurements

If a CT submeter is missing, download diagnostics from the Smappee EV entry in
**Settings → Devices & services**. Under `data.sites_detail`, each site's
`submeters` section lists recognised meters and `unmapped_measurements` lists
measurements that discovery skipped,
including available MQTT array indexes, phase labels and multipliers.
Both sections omit appliance names, raw identifiers and MQTT credentials.
Review the file before sharing it.

If `available` is false, wait for Dashboard discovery to complete and download
the report again. A count of zero in `unmapped_measurements` with `available`
true means that discovery recognised all listed measurement types.

### Site limits and diagnostics

The maximum quarter-hour peak setting for capacity protection now goes up
to **25 kW**. The overload protection setting goes up to **80 A**. Updating
the integration keeps your existing settings.

#### Smart device, phase and LED diagnostics

When you download diagnostics in normal mode, the integration requests the
smart device list once per distinct site, control or measurement location.
This includes the parent gateway when the chargers have separate locations.
The inventory adds no periodic polling and skips these requests in MQTT-only mode.

- `data.sites_detail[].smart_devices` lists device categories, recognised
  property and action names, parameter names and output counts when supplied by
  the Dashboard. It omits device names, identifier values and raw property values.
  A location with `available: false` has no usable response. An available
  location with `count: 0` returned an empty list.
- `data.stations[].phase_settings` shows recognised phase types, configured
  charging phases and module phase information from the cached station details.
  These fields describe the configuration. They do not enable phase switching.
- For LED troubleshooting, compare the station's `led_brightness` and
  `connectivity.dashboard_refresh_age_s` with `last_led_update` and `target_count`
  in the observed MQTT routes. The report includes the last receipt time, the
  presence of device identifiers and the brightness percentage when recognised.
  The normal Dashboard refresh interval is 30 minutes. A Dashboard write from
  Home Assistant can trigger an additional refresh after two minutes.

### LED updates and station modules

At setup and during hardware scans, the integration matches each station's LED
device ID to the UUID in the Dashboard smart device list for its control
location. An MQTT brightness update can then reach the correct station
immediately, including a change to 0%. If the device is unknown or matches
multiple stations, the integration waits for the regular Dashboard refresh.

To check a change made in the Smappee app, download diagnostics after changing
one station at a time. Within the same site, match `data.stations[].station_alias`
to the observed MQTT route for `devices/updated`. A successful delivery should
have `target_count` equal to 1. The station's `led_routing` shows how many
LEDs were registered and how many have a UUID.

Each station's `modules.items` preserves the original zero-based array indices.
Expand `childModules` to see nested hardware. Where available, the report shows
the module type, active state, position, firmware versions, smart device
capabilities and which identifier fields were present. It omits identifier
values and custom labels. `phase_fields_omitted` distinguishes null values
from unrecognised values. Manual phase switching remains unavailable.

### Smappee Output Module

In normal Dashboard mode the integration reads the parent site's hardware
inventory at setup. Each active Output Module with supported controls appears
as a device linked to the site. Its switches use the names configured in
Smappee. **On** activates the named action, so turning on a control named
“Block heating” requests a block.

The integration uses active controls with exactly one ON and one OFF
configuration. A channel marked `NONE` can still belong to a valid control.
Startup and diagnostics never switch outputs. If the first hardware read
fails, discovery retries after 15 seconds and doubles the delay up to five
minutes. Sites without supported outputs are checked again every six hours.
After the first supported output is found, the regular one-minute inventory
check also picks up new controls.

Each command selects one Dashboard configuration. Home Assistant checks the
reported state immediately, then waits 1, 2, 4 and 8 seconds between checks
as needed. A lost response or a server error (HTTP 5xx) can still be confirmed
by reading the state.
A rejected command gets one readback and an error. Confirmation never resends
the command. A new request for the same output replaces the pending check.
Other switches remain usable while confirmation is pending.

Switching in both directions was tested with an Output Module running
firmware 1.28. If the Smappee web dashboard or app still shows the previous
setting after a change in Home Assistant, refresh the page or reopen the app
before sending another command.

Sites with enabled output switches refresh every 60 seconds. A message on
the configured module topic or any subtopic also requests a Dashboard read.
The integration groups messages for one second and reads again ten seconds
later, because the Dashboard can lag behind the module. It allows at most one
message-triggered read every ten seconds. Only the Dashboard supplies state.
Run `homeassistant.update_entity` on a switch to request a manual refresh.

If the Dashboard rejects the login, the Output Module switches become
unavailable immediately. Home Assistant requests reauthentication and the
module stops retrying until the integration reloads. A command waiting for
another output's write or awaiting confirmation also reports the login error.
In command diagnostics, `put: not_sent` means the request was still queued.
If the Dashboard accepted the write but a login failure prevented verification,
the result is `unconfirmed`. Check the physical state before retrying.

If a Dashboard read fails temporarily, switches keep their last known state and remain
usable for up to three minutes after the last successful read. Home Assistant
usually retries every 15 seconds during that time. The switches then become
unavailable until a read succeeds. A retained state can be out of date and
never confirms a command.

#### Output diagnostics

- Under `smart_devices[].hardware_devices.items[].output_controls`, compare
  the fresh Dashboard reading (`is_on`) with the integration's current state
  (`ha_is_on`). Downloading diagnostics does not update the switch.
- Under `sites_detail[].output_modules.commands`, use the same output aliases
  to inspect the last ten commands since setup. Each record includes the
  previous and requested states, PUT result, timed readbacks, confirmation
  time and final result. `other_changed` marks a change on another control of
  that module without a matching recent Home Assistant command.
  `other_commanded` marks a change that such a command explains.
  An accepted PUT alone does not confirm the physical relay position.
- `output_modules.last_successful_read_age_s` is the age of the current states.
  `states_expired` shows whether they are too old to use.
- `output_modules.mqtt` reports registration, subscription status, message
  count and the last message's metadata for each module. All switches on a
  module share one subscription on the existing MQTT connection. The report
  omits payload values, credentials, device IDs and custom names.

### Service locations in diagnostics

In normal mode, a diagnostics download requests the account's Dashboard
location list once. See `data.service_locations.items` for all locations
returned with a valid ID, including those skipped during charger discovery.
The account overview uses aliases such as `account_location_1` and links
children to their parents via `parent_location_alias`. Each site in
`sites_detail` uses its own numbering starting at `location_1`.

- `in_runtime` shows whether this location is already used by the integration.
  `charging_station_present` refers only to the location itself. A parent
  with a charger at a child location can therefore show `false`.
- `grid_present`, `production_present` and `storage_present` describe the
  configuration. `submeter_count` counts distinct supported CT submeters.
- `energy_monitoring_supported` indicates at least one recognised MQTT
  mapping. It does not verify live data or enable setup without a charger.
- `configuration_source` is `cached` when the integration already has the
  measurement configuration. Otherwise the download tries to read it once
  from the Dashboard (`dashboard`). If unavailable, the measurement fields
  are `null`. The overview omits serial numbers, UUIDs, topics and credentials.

### Hardware and command diagnostics

For locations already in use, the download also reads `/devices` and
`/homecontrol/controllablenodes` once per distinct location in normal mode.
All inventory requests share an eight-second budget. The report can be
partial if a request fails or time runs out. If the Dashboard denies access
to the account location list, the download still requests device details for
locations already in use. A rejected login, rate limit or maintenance response
stops further inventory requests. Downloading diagnostics never operates an output.

Under `data.sites_detail[].smart_devices[]`, check each location separately.
The existing `devices` list covers smart devices. The new `hardware_devices`
and `controllable_nodes` sections have independent availability flags.
An available list with a count of zero means Smappee returned an empty list.
An unavailable section means the response was missing, skipped or unusable.
Matching `hardware_alias` values link entries with the same serial within
that report. The inventory omits serial values, user labels and raw payloads.
The site also reports a recognised gateway type when available.

For Comfort Plugs and Smappee Switches, look for `detected_type` in
`controllable_nodes.items`, `devices` and `hardware_devices.items`. When the
Dashboard supplies `states`, `stateOptions` or `configurations`, the node
summary counts all options and shows recognised on/off codes and which ones
are marked current.
The report records only the presence of `duration` and `connectionState`.

Check `configured_devices.available` to see whether a configuration was
available from the cache or the download. When available, `items` lists
recognised entries with zero-based indices. Under `sources`, each of
`sensors`, `actuators` and `measurements` has its own `available` flag.
For each available list, `count` covers all rows. Under `measurements`,
`mapped_count` counts grid, solar, battery, charger and submeter rows that
the integration already supports. `unrecognised_count` counts the remaining
rows without a match in `items`. A count of zero means the list was empty.

For gas and water meters, `meter_channels` shows the channel index, medium
and recognised volume unit when available. For BESS devices,
`soc_fields_present` lists recognised `soc` and `stateOfCharge` fields or
properties, even when their value is null. It omits the readings themselves.
These checks create no entities. During the download, the integration requests
each missing configuration at most once.

To investigate frequent commands, compare `data.dashboard.request_stats.smart_device_writes`
with `data.stations[].smart_device_writes`. The counters cover smart device
actions and property updates since the Dashboard client started. The global
summary also includes Output Module commands as `setOutputState`. They count
a command once across authentication retries. Repeats and mean intervals
compare consecutive commands to the same device. The counters cannot
identify which automation initiated a command.

Each connector's `charging_schedules` summarises group settings, schedule
counts and upcoming flags without departure times or days. `session_tracking`
shows the phase used by the integration, conflicting signals and the
station's active session polling interval when running. The update leaves
charging behaviour and refresh intervals unchanged.

### Home battery measurements

Smappee measurements configured as `STORAGE` automatically add battery sensors to
the site device. No extra integration option is needed. Battery power is negative
while charging and positive while discharging. The integration reads the configured
MQTT topics, array positions and multipliers; it does not assume a fixed channel.
Multiple battery measurements and phases are summed at site level.
Battery power becomes unavailable when any contributing battery topic has not
provided a complete, valid power measurement for five minutes (checked every
30 seconds). Grid/PV traffic and energy-only updates do not renew this timeout.

When cumulative meter readings have explicit, valid direction multipliers,
**Battery charged energy** and
**Battery discharged energy** are exposed in kWh for the Home Assistant Energy
dashboard. Negative-direction counters represent charging and positive-direction
counters represent discharging. In the supplied #301 configuration, these are
respectively `exportActiveEnergyData` and `importActiveEnergyData`. Compare their
direction with the Smappee Dashboard when validating a new installation.
These are measured counters, not estimates integrated from power. Sensors without
configured measurement paths are not created. Existing sensors are unchanged.

### Monitoring during Dashboard outages

After a successful setup, the integration saves the MQTT connection settings and
device mapping in Home Assistant storage. If Dashboard is temporarily unavailable
during a later reload or Home Assistant restart, this saved configuration lets
MQTT monitoring start independently. Maintenance responses, connection failures,
timeouts and HTTP 408, 429 and 5xx responses can activate this fallback. Authentication errors
still require reauthentication; they do not activate fallback during setup.

Saving the configuration requires valid discovery data for every expected
measurement location. A temporary failure to refresh live station or connector
REST state does not prevent this first cache from being saved. Incomplete
measurement discovery does not replace an existing cache. Cache creation is
attempted during normal setup, not periodically during operation.

The diagnostic **Connection mode** sensor shows `mqtt_only` when using this saved
configuration. Dashboard controls and REST-only entities are unavailable, and
service actions fail with an explanatory message. MQTT measurements become
available after live data arrives for the site or connector. They become
unavailable if the broker disconnects or no matching data arrives for five minutes
(checked every 30 seconds). Stored device metadata is not used as live telemetry.

Dashboard recovery runs in the background, starting after 30 seconds. Failed
attempts increase the delay, with jitter, up to ten minutes. For HTTP 429, the
server's `Retry-After` delay is respected even when longer than ten minutes; new
Dashboard requests are held back during that period. Once full discovery
succeeds and station and connector REST state is reachable, the integration
reloads automatically to restore normal operation. This
reload briefly interrupts MQTT. If recovery discovers invalid credentials, Home
Assistant requests reauthentication while the existing MQTT monitoring continues.
During normal operation, MQTT updates also leave REST polling scheduled so that
Dashboard can recover without a manual reload.

Downloaded integration diagnostics include recovery status, attempt count,
the last attempt and next retry timestamps in UTC, and the last error category.
Exception messages and response bodies are not included in this recovery section.

Fallback requires at least one successful setup with this version and a valid
saved configuration. Without it, Home Assistant retries setup normally. The last
saved configuration has no expiry time and is refreshed on successful normal
setup; changed device mappings or expired MQTT credentials can prevent monitoring
until Dashboard returns. The MQTT broker and network must remain reachable, and
missed measurements are not backfilled.

The private storage file contains MQTT credentials and device routing metadata,
but no saved live measurements or charging sessions. Like other Home Assistant
storage files, it is not separately encrypted: protect access to the configuration
directory and backups. Removing the integration entry deletes its saved MQTT
configuration. Diagnostics do not include these credentials.

### ✅ Charging Mode Control

- UI controls (select, number slider, **Set Charging Mode** button) use Dashboard v10 actions when a Dashboard token is available.
- The EVCC switch uses Dashboard v10 actions for enable (`STANDARD`) and disable (`PAUSED`) when a Dashboard token is available.
- `smappee_ev.set_charging_mode` sets mode via the same dashboard-first path: `STANDARD`, `SMART`, or `SOLAR`.

### ✅ Direct Charger Control

- Pause charging via **`smappee_ev.pause_charging`** (Dashboard v10 action)
- Stop charging sessions from Home Assistant
- Set fixed charging **currents** (in Amps, with one decimal step)
- Change Wallbox availability (set available/unavailable)
- Target a specific connector by selecting `service_location_id` and/or `connector_id`, which is especially useful in multi-station setups

### ✅ LED Brightness Control

- Adjust LED ring brightness (%) via Dashboard v10 config writes when a Dashboard token is available.

### ✅ Cable Lock Control

- Lock/unlock the charging cable in the connector socket via Dashboard v11 (`cableLocked`), matching the dashboard's charger configuration Lock/Unlock button.
- Disabled by default. Enable the **Cable lock** entity in Home Assistant's entity settings, then add it to your dashboard if desired. Only enable it if your charging station supports cable locking (socket version); it does not work on fixed-cable models. Hardware support is not detected automatically, and a reported cable lock state does not prove support.
- The entity remains unavailable when the Dashboard API does not report a cable lock state. On upgrade, existing cable lock entities are disabled once. Users with supported stations can re-enable them; subsequent reloads preserve that choice.

### ✅ Charger State Feedback

- Real-time **Session State**:
  - `charging`, `paused`, `suspended`, etc.
- **EVCC State** for in-depth diagnostics (e.g. state A/B/C/E)
- **EVCC Status** to represent the connector status similar as the dashboard
- **Always-on power** sensor for the site's background or standby consumption, based on the MQTT `alwaysOn` value
- **Session energy** sensor per connector: shows the latest Smappee cloud charging session energy in kWh and exposes the session metadata as attributes
- **RFID card** sensor per connector (disabled by default): shows the card of the running session and is empty when no session is running or no card was used. Enable it to [identify vehicles in EVCC](docs/EVCC.md#identify-vehicles-by-rfid-card). Card numbers are personal and appear in the Home Assistant history.
- **Support Grid** sensor per connector: shows the maximum grid assistance current (A) configured on the charger
- **Charging mode** is correctly restored from Home Assistant's persistent state after a restart (MQTT confirms or corrects it shortly after boot)

### ✅ Smappee Service Status

The integration polls `https://status.smappee.net/status` every 15 minutes while live MQTT data is arriving. If any configured site has no connected MQTT source with a valid measurement received in the last 5 minutes, status polling increases to every 5 minutes. Heartbeats alone do not count as live data. Normal polling resumes when MQTT data returns. Failed or empty status responses are also retried after 5 minutes.

MQTT health is checked locally every 5 minutes; healthy checks reuse the last status response without making an HTTP request. The results appear as diagnostic entities on a **Smappee Service Status** device:

- **Binary sensor per subsystem** (`website`, `dashboard`, `api`, `cloud`, `livedata`, `historical`, `evline`, `evline-ocpp`, `evline-csms`, `global`, …): `off` = OK, `on` = problem or maintenance.
- **Active incidents sensor**: counts unresolved incidents. The `incidents` attribute lists each active incident with its subsystem, level and timestamp.

Known subsystem sensors are created immediately for each Smappee account. Status
requests run in the background with a 15-second timeout and do not delay charger
monitoring. If the first request fails, the sensors become unavailable and retry
automatically; no reload is needed. Malformed responses retain the last valid
data and mark the sensors unavailable until recovery. New subsystems are added
when first reported. Unknown subsystem names or status values are logged once.

Each account has independent status entities and its own status device. Existing
status entity IDs and custom names are migrated in place when upgrading.

#### ⚡️ Advanced / Developer Notes

- Most values for currents/brightnesses are always **integers** (no floats in UI), except for current limits which are **1 decimal precision**. The integration converts the requested current to the nearest supported percentage for the connector's configured range.
- Integration tested on:  
  - **Smappee EV Wall Home** (single and double cable)
  - **Smappee EV One Business**
  - Should work similarly on other Smappee chargers using the same API

## 📘 Integration into other energy management systems

- [EVCC integration](./docs/EVCC.md) – Learn how to use these Home Assistant sensors for EVCC.
- [openEMS integration](./docs/openEMS.md) - Learn how to use these Home Assistant sensors for openEMS. (under construction)
- [emhass integration](./docs/emhass.md) - Learn how to use these Home Assistant sensors for emhass. (under construction)

<!-- Home Assistant 2026.12+ leaves the marked sections out of the Marketplace page, which has its own install button. -->
<!-- ha-marketplace:exclude-start -->
> ## ⚠️ Important
>
> This is a custom integration installed through Marketplace or HACS.
> Do **not** try to add this repository as an **add-on** in Home Assistant - it won't work that way.
<!-- ha-marketplace:exclude-end -->

## 📦 Installation Instructions

<!-- ha-marketplace:exclude-start -->
### Step 1. Install the Integration

> [!NOTE]  
> 🚀 Great news! The integration has been **officially approved by HACS**, no need to add it manually anymore! 🎉

[![Add to my Home Assistant](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=myny-git&repository=smappee_ev&category=integration)

### Marketplace

1. Open **Settings -> Marketplace** and accept the community-content notice if prompted.
2. Search for **Smappee EV**, open it, and select **Install**.
3. Follow the setup flow that opens automatically and enter your Smappee credentials
   as described in Step 2 below. A new installation does not need a restart.

Updates to an already installed integration still require a restart when prompted.

Marketplace is built into Home Assistant; installing HACS separately is unnecessary.
When upgrading an existing HACS installation to Home Assistant 2026.11, installed
repositories, custom repositories, and update entities migrate automatically.
You do not need to remove or re-add Smappee EV or enter your credentials again
just for this transition. Open Marketplace once after upgrading and accept the
notice if prompted so installations and updates can continue.

The installation button above also works with Marketplace. See the official
[Marketplace migration guide](https://hacs.netlify.app/docs/marketplace/) for details.

### Manual Installation

1. Download the latest release from GitHub.
2. Copy the `smappee_ev` folder to your Home Assistant `custom_components` directory.
3. Restart Home Assistant.
<!-- ha-marketplace:exclude-end -->

### Step 2. Configure the Integration

Open **Settings -> Devices & services -> Add integration** and search for
**Smappee EV**. Existing users keep their current integration configuration.

During setup, you will be prompted to enter:

- **Username** on the Smappee dashboard
- **Password** on the Smappee dashboard

### 🧩 Entities

More information on the specifics of the entities/buttons/services can be found in the [docs](https://github.com/myny-git/smappee_ev/blob/main/docs/HA_integration.md). Take care: names are subject to change as users can rename their Smappee device.

All main UI controls (select, buttons, number slider, EVCC switch and LED light) use Dashboard v10/v11 calls when Dashboard authentication and device ids are available. The integration no longer documents or exposes the old legacy control path.

This is the current version of the entities (for my EV Wall Home single connector)

![Smappee EV entities overview](images/Sensors_sinceversion2026.6.6.png)

> ⚠️ **Note**  
> The Smappee APP is sometimes not correct or responsive. Better to use the online Smappee Dashboard to check functionality.

## 📐 Automation Blueprints

See the [Blueprints documentation](./docs/blueprints.md) for the full list of available blueprints, including:

- **Forgot to Scan RFID Badge** – notifies you when a car is connected but no session has started.
- **Charger Status and Sun-Based LED Brightness** – adjusts LED brightness based on charger state and sun position.
- **Module Offline Warning** – alerts you when a Smappee sensor goes unavailable.

## 💡 Notes

I built this project because I own a **Smappee EV Wall Home** and wanted deeper control through Home Assistant.  
The goal is to offer reliable support for charging mode switching and eventually more smart charging controls.
I am also looking into EVCC integration.

Contributions, feedback, or bug reports are very welcome! I am not a programmer, but I like it a lot.  
If you want to contribute to this please read the [Contribution guidelines](CONTRIBUTING.md)


## ☕ Support

If this integration is useful to you, feel free to support its development:

[![BuyMeACoffee][coffee-shield]][coffee-url]
[![PayPal][paypal-shield]][paypal-url]

<!-- Shields -->

[hacs-shield]: https://img.shields.io/badge/HACS-Default-blue.svg?style=flat-square
[hacs-url]: https://hacs.xyz

[release-shield]: https://img.shields.io/github/v/release/myny-git/smappee_ev?color=green&style=flat-square
[release-url]: https://github.com/myny-git/smappee_ev/releases

[issues-shield]: https://img.shields.io/github/issues/myny-git/smappee_ev?style=flat-square
[issues-url]: https://github.com/myny-git/smappee_ev/issues

[usage-shield]: https://img.shields.io/badge/dynamic/json?style=flat-square&logo=home-assistant&logoColor=ccc&label=usage&suffix=%20installs&cacheSeconds=15600&url=https://analytics.home-assistant.io/custom_integrations.json&query=$.smappee_ev.total
[usage-url]: https://my.home-assistant.io/redirect/config_flow_start/?domain=smappee_ev

[hassfest-shield]: https://img.shields.io/github/actions/workflow/status/myny-git/smappee_ev/validate.yaml?label=Hassfest&style=flat-square
[hassfest-url]: https://github.com/myny-git/smappee_ev/actions/workflows/validate.yaml

[license-shield]: https://img.shields.io/badge/License-MIT-yellow.svg?style=flat-square
[license-url]: https://opensource.org/licenses/MIT

[commits-shield]: https://img.shields.io/github/commit-activity/t/myny-git/smappee_ev?style=flat-square
[commits-url]: https://github.com/myny-git/smappee_ev/commits/main

[stars-shield]: https://img.shields.io/github/stars/myny-git/smappee_ev?style=flat-square
[stars-url]: https://github.com/myny-git/smappee_ev/stargazers

[pulls-shield]: https://img.shields.io/github/issues-pr/myny-git/smappee_ev?style=flat-square
[pulls-url]: https://github.com/myny-git/smappee_ev/pulls

[coffee-shield]: https://img.shields.io/badge/Buy%20me%20a%20coffee-donate-yellow?logo=buymeacoffee&style=flat-square
[coffee-url]: https://www.buymeacoffee.com/mynygit

[paypal-shield]: https://img.shields.io/badge/Donate-PayPal-blue?logo=paypal&style=flat-square
[paypal-url]: https://www.paypal.me/mynygit

[lint-shield]: https://img.shields.io/github/actions/workflow/status/myny-git/smappee_ev/lint.yaml?branch=main&label=Lint&style=flat-square&logo=ruff
[lint-url]: https://github.com/myny-git/smappee_ev/actions/workflows/lint.yaml

[coverage-shield]: https://img.shields.io/badge/Coverage-95%25-brightgreen?style=flat-square
[coverage-url]: https://github.com/myny-git/smappee_ev/actions/workflows/tests.yaml

[downloads-shield]: https://img.shields.io/github/downloads/myny-git/smappee_ev/total?style=flat-square
[downloads-url]: https://my.home-assistant.io/redirect/config_flow_start/?domain=smappee_ev

[downloads-latest-shield]: https://img.shields.io/github/downloads/myny-git/smappee_ev/latest/total?style=flat-square
[downloads-latest-url]: https://my.home-assistant.io/redirect/config_flow_start/?domain=smappee_ev

[community-shield]: https://img.shields.io/badge/Forum-Home%20Assistant-blue?style=flat-square&logo=home-assistant
[community-url]: https://community.home-assistant.io/t/smappee-ev/915116

[discord-shield]: https://img.shields.io/badge/Discord-Chat-blue?style=flat-square&logo=discord&logoColor=white
[discord-url]: https://discord.gg/43uydPgaNf

## Star History

<a href="https://www.star-history.com/?repos=myny-git%2FSmappee_EV&type=date&legend=top-left">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/chart?repos=myny-git/Smappee_EV&type=date&theme=dark&legend=top-left" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/chart?repos=myny-git/Smappee_EV&type=date&legend=top-left" />
   <img alt="Star History Chart" src="https://api.star-history.com/chart?repos=myny-git/Smappee_EV&type=date&legend=top-left" />
 </picture>
</a>

