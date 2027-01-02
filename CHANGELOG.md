# Changelog

All notable changes for stable releases are documented here.

Non-stable versions are intentionally omitted.

References point to the related GitHub issues, pull requests or discussions
where the bug report, testing notes or design discussion can be found.

## [Unreleased]

## [2027.1.2] - 2027-01-02

This release fixes charging sessions that appeared too late.

### Charging sessions

- Fetch a new charging session promptly, also when it starts right after the
  previous one. The **RFID card** and **Session energy** sensors could stay on
  the previous session for five minutes or longer
  ([Discussion #382](https://github.com/myny-git/smappee_ev/discussions/382)).

## [2027.1.1] - 2027-01-01

This release adds an optional RFID card sensor for charging sessions.

### Charging sessions

- Add an optional **RFID card** sensor for each connector. It shows the card of
  the running session, for example to identify the vehicle in EVCC. The sensor
  is disabled by default because card numbers are personal
  ([Discussion #382](https://github.com/myny-git/smappee_ev/discussions/382)).

## [2027.1.0] - 2027-01-01

This release adds a switch for Smappee's maximum capacity and requires
Home Assistant 2026.12.

### Breaking change

- Requires Home Assistant 2026.12 or newer. Update Home Assistant before
  installing this release.

### Capacity protection

- Added a switch per site that turns Smappee's maximum capacity limit on or off,
  like the Smappee app does. The maximum capacity itself stays unchanged. While
  the switch is off, Smappee no longer guards the capacity and you must do so
  yourself. ([#246](https://github.com/myny-git/smappee_ev/issues/246))
- Toggling the switch preserves the exact limit returned by Smappee, including
  values with more than one decimal place.

### Hardware discovery

- Detect new sites, chargers, connectors, LED controls and CT submeters every
  six hours. Only the affected site reconnects to MQTT. Existing devices stay
  in place when the Dashboard returns an incomplete inventory.
- Discover new Output Module switches on the next inventory read, even if the
  site had no supported controls at startup.

### Other changes

- Preserve both offline charging settings when the switch and current are
  changed at the same time.
- Hide serial numbers and device IDs in Dashboard action errors.
- Include the capacity protection state and the maximum capacity per station
  in diagnostics.
- Update Home Assistant integration categories and connectivity metadata,
  and use the new config entry setup, migration and unload conventions.

## [2026.12.4] - 2026-12-23

This release hides more of your serial numbers in diagnostics and logs.

### Privacy

- Show only the first three and last two digits of serial numbers in
  diagnostics and logs. Diagnostics previously showed eight of the ten digits.
  Other device identifiers in diagnostics also hide their last characters.
  UUIDs in diagnostics keep their first and last four characters.

### Diagnostics

- Count supported grid, solar, battery, charger and submeter measurements
  separately, so they no longer appear as unrecognised configuration entries.

## [2026.12.3] - 2026-12-23

This release improves Output Module login handling and expands diagnostics
to prepare support for more Smappee hardware.

### Privacy

- Removed the `site_uuid` attribute from the MQTT connectivity binary sensor.
  Smappee can use this UUID as an MQTT credential. Update any templates or
  automations that read the attribute. Existing history may still contain it.

### Output Module

- Make switches unavailable immediately and request reauthentication when the
  Dashboard rejects the login. Reads stop until the integration reloads.
- Report an error when a login failure prevents a command from being sent or
  verified, including commands waiting for another output.

### Diagnostics

- List all service locations in the account, including those without a charger,
  with their available grid, solar, battery and submeter measurements.
- Recognise Comfort Plugs, Smappee Switches, gas and water meters and BESS
  devices. This adds no entities or periodic requests.
- Count unrecognised configuration entries and report which battery
  state-of-charge fields are present, without their values.

## [2026.12.2] - 2026-12-22

This release adds Output Module switches, CT submeter sensors and Standard
charging schedules. It also improves LED updates on sites with several chargers.

### Breaking change

**Home Assistant 2026.11 or newer is required.** If you use 2026.10,
update Home Assistant before installing this release.

### Output Module

- Control each active ON/OFF switch by its Smappee name. In normal Dashboard
  mode, supported modules appear as devices under the site.
- Verify each switch command against the Dashboard and allow time for delayed
  state changes. A pending check leaves other switches available.
- Refresh active output switches every minute and on module MQTT messages.
  All switches on a module share one subscription on the existing connection.
- Retry discovery after a failed initial inventory read. If later reads fail,
  keep the last known state for up to three minutes.
- If the Smappee web dashboard or app still shows an old setting after a
  change in Home Assistant, refresh the page or reopen the app.

### CT submeters and site limits

- Discover supported appliance meters automatically. Power and imported energy
  are enabled by default when available. Optional sensors include exported
  energy, reactive power and per-phase measurements.
- Raise the maximum quarter-hour peak setting from 10 to 25 kW and the
  overload protection limit from 32 to 80 A. Existing settings stay unchanged.

### Charging schedules and station updates

- Show the upcoming Standard charging window
  ([#374](https://github.com/myny-git/smappee_ev/issues/374)) alongside the
  existing Smart departure time and charging targets
  ([#287](https://github.com/myny-git/smappee_ev/issues/287)). Each connector
  now shows whether each schedule group is enabled.
- Both schedule types are **read-only** in Home Assistant. The Smappee web
  dashboard doesn't offer schedule controls. Manage schedules and charging
  targets in the Smappee app.
- Refresh schedules earlier when relevant MQTT charging settings change.
  Changes to times alone can take up to the regular 30-minute refresh.
- Match MQTT LED brightness updates to the correct station by Dashboard UUID,
  including changes to 0%. Ambiguous matches wait for a Dashboard refresh.
- Skip malformed smart device properties so one device cannot interrupt updates
  for other devices on the site. An invalid grid support value no longer
  appears as zero.

### Diagnostics

- Include recognised and unmapped CT measurements, hardware and smart device
  capabilities, phase settings, LED routing and charging schedule summaries.
- Compare Home Assistant and Dashboard output states, inspect the last ten
  switch commands and check MQTT subscription results and message counts.
  Dashboard request statistics also include smart device writes.

### Updating

Update Smappee EV and restart Home Assistant. If upgrading from a version
before 2026.12.0, make a backup first and review the device changes in the
2026.12.0 release notes below.

Special thanks to [@MarkDQ1975](https://github.com/MarkDQ1975) for sharing
diagnostics and testing CT submeters and Output Module switches during the
beta ([#366](https://github.com/myny-git/smappee_ev/issues/366)).

## [2026.12.1] - 2026-12-15

Smappee has updated its API. This release restores Dashboard sign-in and token
renewal after the December 15 change and adds a **Smart charging schedule**
sensor for each connector.

### Dashboard access

- Use the new Dashboard login and refresh endpoints and explicitly request a
  refresh token when signing in.
- Keep the saved refresh token if the Dashboard returns no usable replacement.
- Keep sensitive error details out of the sign-in logs.

### Smart charging schedules

The new read-only sensor shows the next scheduled departure as `HH:MM`. When
Smappee does not flag the next departure, the sensor uses the weekly schedule
and Home Assistant's local time. It skips disabled schedules and invalid times.

The `schedules` attribute lists all schedules, including days, operating windows
and range, energy or battery targets. Continue to edit schedules in the Smappee
app. The sensor uses existing Dashboard data without extra requests.

### Updating

Update the integration and restart Home Assistant. Existing configurations
with valid credentials should reconnect automatically. If Home Assistant asks
you to sign in, reauthenticate the existing entry. You do not need to remove it.

If upgrading from a version before 2026.12.0, make a backup first and read the
breaking changes below.

Related changes include
[Issue #357](https://github.com/myny-git/smappee_ev/issues/357),
[Issue #360](https://github.com/myny-git/smappee_ev/issues/360),
[PR #358](https://github.com/myny-git/smappee_ev/pull/358),
[PR #361](https://github.com/myny-git/smappee_ev/pull/361),
[Issue #287](https://github.com/myny-git/smappee_ev/issues/287)
and [PR #359](https://github.com/myny-git/smappee_ev/pull/359).

## [2026.12.0] - 2026-12-04

This release shows connectors as parts of their charging station and keeps
charging sessions, controls and energy totals correct when MQTT or the
Dashboard is unavailable. It requires Home Assistant 2026.10 or newer, and the
device conversion cannot be undone: make a backup before updating.

The January release (2027.1.0) will require Home Assistant 2026.12 or newer.

### Breaking changes

- Requires Home Assistant 2026.10 or newer. HACS and Marketplace no longer
  offer this update on older versions; those installations keep the previous
  release.
- Connectors are now child devices of their charging station. Home Assistant
  converts them at the first start and cannot convert them back, so **an older
  release can no longer load the connector entities after this update**. To go
  back, restore a Home Assistant backup made before updating.
- An action or automation that targets a charging station device now also
  reaches the entities of its connectors. Review automations that target a
  charging station by device. The Smappee EV actions are not affected: they
  select a config entry, not a device.

### Devices

- Connectors are shown as parts of their charging station. Disabling or
  deleting a charging station also disables or deletes its connectors, and a
  connector without an area of its own follows the station's area. Device IDs,
  entity IDs, history, the Energy dashboard, user device names, areas and
  labels are kept. Connector names still include the station name, so entity
  names stay unambiguous with several charging stations. Service locations,
  charging stations and the service-status device stay regular devices, and
  LED entities stay on the charging station.

- Devices are no longer removed automatically after discovery. The unofficial
  Dashboard API can return an incomplete topology, which previously could
  remove a charging station or connector that still existed. A device that is
  no longer part of the topology can be deleted from its device page.
- Device names and models no longer change twice at every start. Setup and the
  entities now use the same names, so the site and connector names users saw
  after startup stay as they were. The site no longer shows a charging-station
  serial number as its own when the gateway serial is unknown.

### Charging sessions

- A charging session that starts or ends while MQTT is unavailable is now
  handled through the REST poll: stale connector power is cleared, session
  refreshes follow the session, and the final session values are fetched. With
  live MQTT charger state the behaviour is unchanged.
- The session energy sensor now marks the start of each session as a reset.
  Long-term statistics no longer record the drop to zero at a new session as
  negative consumption. A late Dashboard answer that still lists the previous
  session, or an older energy value of the current one, is ignored, so it
  cannot be counted twice. This also holds right after a restart. When the
  Dashboard lists several sessions, the one that started last is reported,
  whatever order the Dashboard uses. A Dashboard record of the current session
  without an energy value keeps the last reported energy, so a delayed answer
  afterwards still cannot pull it back.
- The charging state sensor stays available when MQTT drops while the REST poll
  still reports the session state. Automations waiting for `started` no longer
  miss it during an MQTT outage. The sensor only relies on REST when the last
  poll reported the same state it shows, so an old `started` cannot look
  current. In cached monitoring mode the sensor still becomes unavailable.

### Entities and actions

- From Home Assistant 2026.12, changing the entity ID of a Smappee EV entity
  takes effect in place, as Home Assistant now asks of integrations. The
  entity is no longer removed and added again, so restored values such as
  the EVCC charging intent are kept as they are.
- The `set_current` action now updates the connector's setpoint as soon as
  Smappee confirms it, like the current slider already did. An automation that
  lowered the limit and then called `start_charging` could start at the old
  limit, for example back at 32 A.
- Changing the capacity or overload protection limit no longer switches that
  protection on or off. Smappee needs the on/off state with every limit change.
  The integration used to send a guess when it did not know the state yet, or
  the state from its last refresh, which could undo a change made in the
  Smappee app. It now reads the current state from Smappee right before each
  change and refuses the change if that fails. The offline charging switch and
  failsafe current do the same for each other's setting.
- Starting or pausing charging with the charging switch now reports a failure
  as a translated error instead of a raw Smappee or connection error.
- When Smappee rejects the stored credentials during an entity action (a
  switch, button, number, select, light or lock), reauthentication now starts
  and the error explains it. Previously the action failed with an unexplained
  error and no reauthentication was offered.
- The support grid sensor is shown in whole amperes.
- Some entity names now use sentence case or an en dash, for example
  **MQTT connected**, **Min surplus percentage** and **Grid current (L1–L3)**.
  Entity IDs are unchanged; only names you did not customize look different.
- The `config_entry_id` field of every action offers a picker for Smappee EV
  config entries.
- The charging state sensor shows the `Smart` state reported by the charger
  instead of becoming unknown.
- LED brightness now follows the charging station's own Dashboard details.
  With several stations on one service location, the periodic poll could show
  another station's brightness.
- The **Station available** switch no longer shows on before the station has
  reported its availability. After a restart it showed on until the first MQTT
  message, even for a station set to unavailable. It now shows the setting from
  the Dashboard until MQTT or a command reports, and unknown without either.
- When setup has to retry, the integration card now explains why in the user's
  language, for example that no charging station was found yet or that the
  Dashboard could not be reached. A failed first data refresh previously showed
  no reason at all.
- Energy totals now follow a real meter reset, for example after a gateway is
  replaced. Previously they stayed at the old value until the new meter passed
  it. A drop below 90% of the last total is shown once at least three
  separate MQTT measurements over five minutes report it, each at or above the
  previous one. A short run of wrong readings, zero or a small correction is
  still ignored, so a glitch cannot make the statistics count the old total
  twice.

### Stability

- A setup that fails after its platforms were loaded now unloads them again.
- Cancelling an unload no longer cancels the shared runtime shutdown.
- A failing status coordinator shutdown no longer skips the remaining cleanup.
- The Dashboard maintenance state of a removed config entry is released.
- An unexpected error in the MQTT connection loop now leads to a reconnect
  with backoff. Previously MQTT stayed down until the integration was reloaded.
- The MQTT reconnect delay only starts over at 1 s after a connection that
  stayed up for a minute. A connection that drops right after subscribing
  keeps the longer delay instead of retrying every second.
- After an MQTT outage the integration reads the configuration from Smappee
  again as soon as the connection is back. Settings changed during the outage
  previously stayed outdated for up to 30 minutes. A repeatedly dropping
  connection leads to at most one such read per minute in each direction.
- A confirmed command, a restored value or a session refresh no longer reports
  a failed Smappee connection as recovered, which made entities available for
  a moment and unavailable again.
- With several batteries on separate MQTT topics, the battery energy sensors
  are only available while every battery has reported recently, like battery
  power. One battery's old counter no longer keeps them available.
- The periodic Dashboard refresh no longer requests the appliance list, which
  the integration never used. A successful answer to only that request could
  delay the next read of the charging station settings by about 30 minutes.
- From Home Assistant 2026.12, a Smappee outage (no connection, a timeout, a
  server error or Dashboard maintenance) is logged once at info level instead
  of as an error. Rejected or malformed answers are still logged as errors.
  Older Home Assistant versions log as before.
- An unload that fails because a platform could not be unloaded, and a config
  entry created by a newer release, now show a translated reason on the
  integration card instead of a generic error.

### Diagnostics

- Diagnostics now show, per connector, the connection status and
  configuration errors that Smappee reports, and how long ago the connector
  last sent telemetry. Per station they show separate ages for the MQTT
  heartbeat, charger telemetry and the last Dashboard read, and the REST poll
  interval in use. This is groundwork for a per-station connectivity sensor
  ([#339](https://github.com/myny-git/smappee_ev/issues/339)).
- Diagnostics list the field names of the Dashboard station and smartdevice
  payloads, with the values of short status-like fields only. Identifiers,
  names and topics stay out of the export. Serial numbers, card numbers, UUIDs
  and e-mail addresses are also masked when they appear in a field name or in
  a status text, and fields such as RFID, card, badge, plate, phone, user or
  owner are never exported as status.
- Diagnostics count Dashboard requests per endpoint and rate-limit answers,
  without serial numbers or IDs, so the API load of large installations
  becomes visible.

### Documentation

- From Home Assistant 2026.12, the Marketplace page leaves out the installation
  steps of the README, because Marketplace has its own install button. GitHub
  and older Home Assistant versions still show the whole README.

### Upgrade notes

- **Make a Home Assistant backup before updating.** The conversion of
  connectors to child devices cannot be undone; to go back to an older
  release, restore that backup.
- Restart Home Assistant after updating the integration.
- Review automations, scripts and scenes that target a charging station by
  device: they now also reach the entities of its connectors.
- If the log says that a connector device stays a regular device or is left
  unchanged, that connector was not converted. Its entities keep working and
  the conversion is retried at the next restart. Please report it with the
  diagnostics attached.
- Existing accounts do not need to be removed or configured again.
- **The January release (2027.1.0) will require Home Assistant 2026.12 or
  newer.** HACS and Marketplace will not offer it on 2026.10 or 2026.11; those
  installations keep 2026.12.0 until Home Assistant is updated.

References:
[Issue #339](https://github.com/myny-git/smappee_ev/issues/339),
[PR #343](https://github.com/myny-git/smappee_ev/pull/343),
[PR #344](https://github.com/myny-git/smappee_ev/pull/344),
[PR #345](https://github.com/myny-git/smappee_ev/pull/345),
[PR #346](https://github.com/myny-git/smappee_ev/pull/346),
[changes since 2026.11.0](https://github.com/myny-git/smappee_ev/compare/2026.11.0...2026.12.0).

## [2026.11.0] - 2026-11-02

This release adds Smappee service-status diagnostics and prepares installation
instructions for Home Assistant's built-in Marketplace. It includes all
intervening changes to Dashboard recovery, charging sessions, state consistency,
MQTT reconnection and release packaging since `2026.10.0`.

### Smappee service status

- Adds a **Smappee Service Status** diagnostic device per configured account.
  Problem binary sensors report the public status of Smappee's Website,
  Dashboard, API, Cloud, Live data, Historical data, EV Line and related services.
  Sensors are off for `ok` and on for errors or maintenance.
- Adds an **Active incidents** sensor with unresolved incident count and
  attributes containing subsystem, level and timestamp.
- Fetches public status every 15 minutes while live MQTT data is arriving.
  If any configured site has no connected MQTT source with a valid measurement
  received in the last five minutes, polling increases to every five minutes.
  Heartbeats alone do not count; fresh measurements restore the normal interval.
  Local five-minute checks reuse cached status when no HTTP request is due.
- Runs the first status request in the background after charger monitoring
  starts, with a 15-second total timeout and five-second connection timeout.
  An unavailable status website cannot hold up integration setup.
- Creates known subsystem sensors immediately. A failed first request marks
  status entities unavailable and retries automatically without a reload.
  New subsystems are added dynamically; unknown names or status values are
  logged once.
- Validates response structure, subsystem fields and incident timestamps.
  Failed, empty or malformed responses preserve the last valid data, mark status
  entities unavailable and retry after five minutes. Invalid timestamps cannot
  break incident attributes; a valid timestamp of zero is supported.
- Separates entity and device identifiers per account. Existing registrations
  migrate in place, preserving entity IDs, custom names and disabled state.
  Status timers and pending startup requests are stopped during unload.

### Marketplace and Home Assistant compatibility

- Documents installation through **Settings -> Marketplace** on Home Assistant
  2026.11 and newer, and through HACS on earlier versions. The existing
  `hacs.json`, catalog entry, installation link and ZIP format remain in use.
- Explains automatic migration of existing HACS installations. Smappee EV does
  not need to be removed or configured again solely for this transition. A new
  Marketplace installation opens configuration without a restart; updates to
  an installed integration still require one.
- Fixes Probatio schema typing in config flows and service registration while
  retaining the runtime validation import used by older Home Assistant versions.
- Removes the status/runtime-model import cycle reported by CodeQL and adds an
  architecture regression guard, including imports under `TYPE_CHECKING`.
- Uses the current device ownership API during registry cleanup, retaining the
  legacy path for older versions and preserving devices owned by other accounts.

### Dashboard recovery and diagnostics

- Fixes coordinator refresh handling during recovery probes for an already
  loaded entry. Temporary probe coordinators manage their own lifecycle instead
  of accumulating unload callbacks on the active entry.
- Cleans up partially prepared site coordinators when an initial refresh fails.
  Cached MQTT monitoring continues until discovery and REST access to the
  expected stations and connectors have recovered.
- Adds recovery status, attempt count, last-attempt and next-retry UTC
  timestamps, and the last error category to integration diagnostics. This
  section excludes response bodies, exception messages and credentials.
- Tracks waiting, probing, reauthentication, recovered and stopped states.
  Cancellation and shutdown clear pending retry timestamps. Rate-limit retries
  continue to respect the server's `Retry-After` delay.
- Removes completed background tasks during cleanup even when their completion
  callback has not yet run.

### Charging sessions, state consistency and controls

- Schedules final session checks once per connector, after 30 seconds, two
  minutes and five minutes. Repeated terminal messages no longer postpone them,
  and another connector's activity no longer cancels them. Starting a new
  session resets only that connector's final-check deadlines.
- Normalizes charging-state and EVSE-status ENUM values to supported options.
  Unsupported values now produce an unknown sensor state instead of a rejected
  Home Assistant state, and remain visible in `raw_status`. Restored EVSE status
  is validated too; session tracking keeps using the original connector data.
- Preserves the previous percentage/current-limit setting when a partial REST
  response omits `percentageLimit`.
- Protects successful cable-lock writes, including confirmations of an unchanged
  value, against older Dashboard responses received while a command was pending.
- Gives numeric controls consistent translated errors for failed current-limit,
  connector maximum-current, minimum-surplus, capacity-protection,
  overload-protection and offline-failsafe writes. Authentication and cancellation
  retain their normal handling; uncertain writes still schedule reconciliation.

### MQTT, release packaging and maintenance

- Resets MQTT reconnect backoff only after topic subscriptions succeed,
  preventing rapid retries when connection succeeds but subscriptions keep failing.
- Builds release ZIPs from the published tag instead of the current `main`
  branch. The tagged manifest must already match the release version; a mismatch
  fails before an archive is created. Builds no longer modify or push source
  files. Bytecode and Python cache directories are excluded from packages.
- Documents version preparation and local package checks for maintainers.
- Expands regression coverage for recovery, diagnostics, control races,
  connector-specific session deadlines, status validation and retry, multiple
  accounts, registry migration, import dependencies and release packaging.
- Updates Home Assistant development dependencies, Ruff, pre-commit hooks and
  GitHub Actions. Regular setup tests mock the public status endpoint so they
  do not depend on the live website.

### Upgrade notes

- Restart Home Assistant after updating this integration.
- This integration release does not require upgrading Home Assistant to 2026.11.
  Continue using HACS on Home Assistant 2026.10 and older. From Home Assistant
  2026.11, use Marketplace; existing HACS installations migrate automatically.
  Accept the Marketplace community-content notice if prompted to enable updates
  and installations.
- Existing accounts do not need to be removed or configured again for the new
  status sensors or Marketplace preparation.
- Automations using `charging_state` or `evse_status` should handle unknown
  values when Smappee reports an unsupported status. Inspect `raw_status` when
  troubleshooting a new firmware value.
- Public service status is separate from charger state and MQTT connectivity.
  A healthy public status page does not prove an individual installation is connected.

References:
[PR #315](https://github.com/myny-git/smappee_ev/pull/315),
[PR #327](https://github.com/myny-git/smappee_ev/pull/327),
[intervening recovery fixes](https://github.com/myny-git/smappee_ev/commit/c9e94b5),
[changes since 2026.10.0](https://github.com/myny-git/smappee_ev/compare/2026.10.0...2026.11.0),
[official HACS-to-Marketplace guide](https://hacs.netlify.app/docs/marketplace/).

## [2026.10.0] - 2026-10-06

This release adds automatic home battery monitoring, optional cable lock control
and a serial-number fallback for charging station discovery. It also prevents
older API responses from overwriting newer state, makes MQTT measurement
freshness more precise and reduces redundant Dashboard requests.

### Home battery monitoring

- Automatically adds site-level battery sensors when Smappee exposes measurements
  configured as `STORAGE`. No additional integration option is required; sensors
  are only created for configured measurement paths.
- Battery power is negative while charging and positive while discharging.
  Multiple battery measurements and phases are summed at site level.
- Adds **Battery charged energy** and **Battery discharged energy** in kWh for
  the Home Assistant Energy dashboard when cumulative readings have explicit,
  valid direction mappings. These are measured counters, not estimates from power.
- Battery power becomes unavailable if any contributing battery topic has not
  delivered a complete, valid power measurement for five minutes. Other topics
  and energy-only updates cannot keep stale battery power available.

### Optional cable lock control

- Adds a **Cable lock** entity for compatible socket-equipped charging stations.
  It is disabled by default and can be enabled manually in the entity settings.
- Missing API lock state remains unknown instead of being treated as unlocked.
  The entity is unavailable without a reported lock state or Dashboard access.
- Failed or interrupted lock commands preserve current state and schedule
  reconciliation with Dashboard.

### Charging station discovery

- When automatic discovery returns no charging stations, setup asks for a station
  serial number to discover its service location and connectors. Existing entries
  can use **Reconfigure** to enter the serial number.
- Validates the returned station identity and handles missing parent locations.
  Automatic discovery remains the default when it succeeds.

### State consistency and MQTT freshness

- Prevents older REST and Dashboard responses from overwriting newer MQTT data,
  charging sessions or successful control changes received during a refresh.
  Repeated confirmations of an unchanged value are protected as well.
- Applies control changes to the current state after successful writes. Timeouts,
  transport failures and cancellation schedule reconciliation because the server
  may have accepted the command before its response was lost.
- Tracks freshness separately for each accepted measurement and connector.
  Power, current, voltage, energy and MQTT charging state cannot renew each other.
  Empty, invalid or incomplete measurement groups preserve values and timestamps;
  valid zeros and unchanged readings renew their own timestamps.
- Preserves the last valid charging state when MQTT charging-state payloads are
  malformed. Charging-state sensors retain REST fallback in normal operation;
  cached MQTT-only operation requires fresh MQTT charging-state data.
- Shares one local 30-second freshness timer per site/station coordinator.
  These checks make no API requests. Timers are cancelled when the last listener
  is removed or the coordinator shuts down, without using private Home Assistant
  listener attributes. Removed duplicate MQTT listener notifications.

### API efficiency and maintenance

- Station and connector refreshes share one smartdevice list request per service
  location within each station refresh, including failed requests.
- Smartdevice polling runs every 30 minutes while charger MQTT telemetry is fresh
  and REST state is reachable, falling back to five minutes otherwise. Supported
  writes schedule an additional Dashboard check after two minutes.
- Fetches recent charging sessions once per physical station rather than once
  per connector.
- Adds a versioned `smappee_ev/<installed version>` User-Agent to all Dashboard
  requests, including authentication, without account or device information.
- Expands regression coverage for concurrent updates, repeated confirmations,
  uncertain writes, malformed payloads, measurement expiry and timer cleanup.
  Adds a real aiomqtt/Mosquitto transport test to CI.
- Resolves coordinator import cycles, aligns development tooling and dependency
  updates, removes committed test output and documents state-update rules.

### Upgrade notes

- Only enable **Cable lock** on socket-equipped stations that support cable
  locking. Fixed-cable models are unsupported; a reported lock state does not
  prove hardware support. Existing cable lock entities are disabled once during
  the upgrade and can then be re-enabled; later reloads preserve that choice.
- Compare battery power and energy direction with the Smappee Dashboard when
  validating a new installation.
- Availability and offline-charging switches now update their displayed state
  after a successful API write, so toggles can take an API round trip to respond.
- Settings changed outside Home Assistant without a matching MQTT update can
  take about 30 minutes to appear while MQTT is healthy.

References:
[Issue #301](https://github.com/myny-git/smappee_ev/issues/301),
[PR #297](https://github.com/myny-git/smappee_ev/pull/297),
[Issue #300](https://github.com/myny-git/smappee_ev/issues/300).

## [2026.9.1] - 2026-09-09

This release keeps MQTT monitoring available during temporary Smappee Dashboard
outages and restores normal operation automatically when Dashboard recovers.
It also improves charging-session status, connector targeting and measurement
handling.

### Monitoring during Dashboard outages

- After successful setup, the integration saves MQTT connection settings and
  device mappings locally. A later reload or Home Assistant restart can use this
  configuration to resume MQTT monitoring during Dashboard maintenance,
  connection failures, timeouts, HTTP 429 rate limits or server errors.
- Added a diagnostic **Connection mode** sensor. In `mqtt_only` mode, live MQTT
  measurements remain available while Dashboard controls and REST-only entities
  are unavailable. Service actions explain why control is temporarily blocked.
- Cached metadata is not presented as live telemetry. In `mqtt_only` mode,
  measurements require fresh messages and become unavailable after a broker
  disconnect or five minutes without matching data.
- Dashboard recovery runs in the background with increasing retry delays. Once
  discovery and REST access to the expected stations and connectors recover, an
  automatic integration reload restores normal operation. This briefly
  interrupts MQTT. Recovery probes do not start duplicate MQTT clients.
- Temporary failures of individual live REST endpoints no longer prevent saving
  valid bootstrap configuration. Incomplete discovery preserves an existing
  valid cache, and recovery checks use the expected connector topology.
- HTTP 408 and 429 are handled as transient failures. Dashboard requests and
  recovery attempts respect `Retry-After`, including delays over ten minutes.
  Genuine authentication failures retain Home Assistant's reauthentication flow.

### Bug fixes

- Restored Python 3.13-compatible exception syntax so the integration can import
  on installations such as Home Assistant 2025.8.3. Ruff now targets Python 3.13,
  with a syntax regression test and a separate Python 3.13 compilation CI check.
- Fixed stale `PAUSED` charging modes overriding explicit session status. Active,
  paused and finished detection now use the same priority: session state, then
  status/cause, then the charging mode and fallback state.
- Resumed sessions return to the five-minute refresh interval. Explicit finished
  or idle states override stale pause flags, stop active-session polling when no
  other sessions remain active, clear stale power/current readings and schedule
  final session refreshes after 30 seconds, two minutes and five minutes.
- Unknown charging modes no longer default to `standard`. Explicitly unknown
  MQTT modes clear the previous selection; partial messages without mode fields
  preserve the last known selection.
- Continuous MQTT updates no longer postpone REST polling, allowing REST-only
  connector settings to recover without a manual reload.
- Fixed a disconnect race where a REST refresh could restore an outdated MQTT
  connection status. The disconnect state is now applied before starting the
  fallback refresh.
- Power, current, voltage and energy measurements are processed independently,
  including separately configured measurement topics. Missing, invalid or
  incomplete mapped groups preserve previous values instead of introducing
  synthetic zeros; valid single-phase voltage readings remain supported.
- Connector services now reject ambiguous matches instead of silently selecting
  the first station. Added optional `station_serial` targeting for start, pause,
  stop, resume, charging-mode and current-limit actions.
- Capacity and overload settings now use stable site-level unique IDs independent
  of station ordering. Existing registry entries are migrated while preserving
  entity IDs and user customizations. Pre-existing duplicates are retained with
  a warning rather than deleted automatically.
- Failed Dashboard writes now raise an error when authentication is unavailable,
  preventing settings from appearing successfully changed when no write occurred.
- Current-range validation now rejects negative minimums and nonpositive
  maximums, including invalid previous ranges. Valid `0-32 A` and fixed positive
  ranges such as `6-6 A` remain supported.
- Repaired German and French connector-selection translations.

### Upgrade notes

- Outage startup requires a valid configuration saved by a successful setup with
  this version, plus a reachable MQTT broker. Without that cache, Home Assistant
  retries setup normally. Expired MQTT credentials or changed device mappings
  can prevent monitoring until Dashboard returns; missed data is not backfilled.
- Automations targeting connector numbers shared by multiple stations must add
  `station_serial`. Automations reading the charging-mode select should handle
  `unknown` when no supported mode can be determined.

### Documentation and maintenance

- Documented outage monitoring, recovery, connector targeting and measurement
  handling. Consolidated transient API errors under a shared exception class.
- Expanded regression coverage for cached startup, recovery, rate limiting,
  service targeting, registry migration, partial measurements and session state.
- Added a reconnect regression covering the MQTT transport, routing, coordinators
  and Home Assistant entities: disconnect, cloud/network recovery, reconnect and
  restoration without reload. It verifies both preservation and refresh of
  `min_surpluspct`, using simulated broker and cloud responses.
- Validation: 905 tests passed, together with Ruff, mypy and formatting checks.

## [2026.9.0] - 2026-09-06

This release improves charging-current control, compatibility with Home Assistant
and error reporting during Smappee Dashboard maintenance. It includes all changes
tested in `2026.8.0-beta.0` through `2026.8.0-beta.2`, plus subsequent fixes.

### Bug fixes

- Starting charging from the button or `smappee_ev.start_charging` now preserves
  the connector's configured current limit instead of resetting it to the maximum.
  The last reported percentage is preferred, with the Ampere setpoint as a
  fallback. When no setpoint is known, the existing 100% fallback is retained.
  See [PR #292](https://github.com/myny-git/smappee_ev/pull/292).
- REST polling can now correct a stale selected-current value from the reported
  percentage limit in Standard mode, while preserving optimizer-driven behavior
  in Smart and Solar modes.
- Preserved known connector settings when partial REST updates omit the minimum
  solar-surplus percentage, support-grid setting or current bounds. Dashboard
  property parsing now handles both direct values and typed value lists.
- Hardened minimum/maximum current handling across REST, Dashboard and MQTT
  updates. Missing or invalid bounds no longer replace a valid known range, and
  partial or disjoint range updates keep the connector limits coherent.
- Fixed entity ID generation to follow Home Assistant device naming conventions,
  including user-defined device names. Existing entity IDs and unique IDs remain
  unchanged; newly generated or regenerated IDs use the standard naming rules.
- Updated device relationships to use `via_device_id` where supported, with a
  `via_device` fallback for older Home Assistant registry APIs. Centralized
  site-to-station-to-connector registration and preserved device IDs across
  repeated setup. Legacy LED-device cleanup still respects shared devices on
  older Home Assistant versions.
- Recognized the explicit Smappee Dashboard maintenance notice, case-insensitively,
  before parsing login and token-refresh responses as JSON, including responses
  with HTTP 200. HTTP 502/503 alone is not treated as proof of maintenance.
- Replaced the misleading setup failure during recognized maintenance with a
  translated reason in Settings > Devices & services:
  "Smappee Dashboard under maintenance. Home Assistant will retry automatically."
  Setup continues to retry without starting reauthentication or changing stored
  credentials. Maintenance is logged once at WARNING and successful
  authentication after maintenance once at INFO, without logging response HTML
  or credentials. Existing handling of genuine authentication and other server
  errors is preserved.

### New blueprint

- Added **Smappee: Module Offline Warning**, which notifies a selected notify
  entity or group when a monitored Smappee sensor remains `unavailable` or
  `unknown` for a configurable delay. Notification text is customizable.
  See [PR #281](https://github.com/myny-git/smappee_ev/pull/281).

### Documentation and maintenance

- Added instructions for using connector energy consumption in the Home Assistant
  Energy Dashboard under **Individual devices**.
- Consolidated blueprint documentation in `docs/blueprints.md` and updated the
  start-charging action documentation to explain current-limit preservation.
- Modernized background reauthentication to use Home Assistant's supported
  config-entry helper.
- Strengthened typing and static analysis across API, coordinator, entity and
  runtime code, aligned checks with Home Assistant's mypy settings, and updated
  the Home Assistant test stack and GitHub Actions dependencies.
- Expanded regression coverage for partial connector updates, current ranges,
  charging setpoints, entity naming, device-registry compatibility, maintenance
  detection, setup retries and recovery.

Thanks to [@striekels](https://github.com/striekels) for the charging-current fix
in PR #292 and [@geertmeersman](https://github.com/geertmeersman) for the offline
warning blueprint and documentation in PR #281.

## [2026.8.0] - 2026-08-05

This release improves charging-session state handling and connector measurements
after a charging session ends.

### Bug fixes

- Fixed Home Assistant `ValueError` errors caused by restoring unsupported
  `unknown` or `unavailable` enum states. Restored EVSE states are normalized and
  validated before use.
  Fixes [#268](https://github.com/myny-git/smappee_ev/issues/268) via
  [PR #269](https://github.com/myny-git/smappee_ev/pull/269).
- Fixed connector power and current readings remaining at their last measured
  values when charging is stopped from the vehicle. Connector power is reset
  when the session ends, even without a final zero-power MQTT measurement.
  Fixes [#270](https://github.com/myny-git/smappee_ev/issues/270) via
  [PR #272](https://github.com/myny-git/smappee_ev/pull/272).
- Fixed the charging-state sensor returning to `initialize` after a completed
  session. REST updates without a meaningful charging state no longer overwrite
  the more recent MQTT state.
  Fixes [#271](https://github.com/myny-git/smappee_ev/issues/271) via
  [PR #273](https://github.com/myny-git/smappee_ev/pull/273).

### Documentation and maintenance

- Updated EVCC documentation to use the current Home Assistant entity ID naming
  scheme and clarified charging-station versus service-location serial numbers.
  See [PR #257](https://github.com/myny-git/smappee_ev/pull/257).
- Grouped related Dependabot updates for the Home Assistant test stack and
  GitHub Actions dependencies.

Thanks to [@geertmeersman](https://github.com/geertmeersman) for investigating and
fixing the charging issues in PRs #269, #272 and #273, and to
[@walterbrebels](https://github.com/walterbrebels) for the EVCC documentation.

## [2026.7.3] - 2026-07-20

- Added `initialize` to the supported charging-state enum and its English,
  Dutch, French and German translations, preventing Home Assistant listener
  errors during charger startup or reconnects.
- Fixed connector power, current and energy sensors remaining `unknown` when a
  Dashboard measurement does not expose a direct connector identifier or
  position. Measurements can now be resolved through an exact, unambiguous
  Dashboard device-name match, with a safe single-connector fallback.
- Centralized car-charger measurement classification and made it accept common
  `CAR_CHARGER` and `CARCHARGER` category variants consistently in discovery,
  live power mapping and diagnostics.
- Reworked multi-location setup so all control locations belonging to one
  physical site are collected and merged before coordinators and MQTT clients
  are created. Physical stations are deduplicated deterministically and each
  physical site now has one routing setup using the complete station map.
- Made MQTT routing station-specific: mapped power routes take priority,
  control-location matching provides the safe fallback, and unresolved power
  measurements are no longer broadcast to every station.
- Correctly route wildcard charger and LED `/devices/updated` topics using the
  payload `deviceUUID` instead of treating `updated` as a device identifier.
- Made MQTT freshness tracking route-aware so only coordinators that received a
  relevant charger or power message are refreshed.
- Expanded diagnostics with power-mapping resolution details, multi-location
  topology and setup counts, configured and observed MQTT routes, coordinator
  identity checks, per-topic traffic, unrouted messages and delivery failures.
  Diagnostic identifiers and topics remain redacted.
- Added regression coverage for multi-location setup order, coordinator
  identity, targeted routing, `/devices/updated`, unload cleanup, ambiguous
  connector names and route-aware freshness. Also removed cyclic-import and
  static-analysis warnings introduced during the diagnostics work.

References:
[Issue #251](https://github.com/myny-git/smappee_ev/issues/251) and
[Issue #252](https://github.com/myny-git/smappee_ev/issues/252).

## [2026.7.2] - 2026-07-16

- Fixed site-level MQTT routing so aggregate consumption, solar and always-on
  power values from child service locations no longer overwrite the parent
  site's values.
- Added an always-on power sensor for site background or standby consumption,
  using the MQTT `alwaysOn` value.
- Defined charging-state and EVSE-status sensors as Home Assistant enum sensors
  with explicit supported options, so their states are translated correctly.
- Added the EVSE `initialize` state and its English, Dutch, French and German
  translations.
- Removed raw MQTT protocol logging from the integration manifest to avoid
  exposing complete MQTT topic UUIDs in logs.

References:
[PR #249](https://github.com/myny-git/smappee_ev/pull/249) and
[PR #250](https://github.com/myny-git/smappee_ev/pull/250).

## [2026.7.1] - 2026-07-14

- Restored `translations/en.json` so Home Assistant can load the English
  translations bundled with this custom integration, as required by the
  [Home Assistant custom integration localization documentation](https://developers.home-assistant.io/docs/internationalization/custom_integration/).

## [2026.7.0] - 2026-07-14

- Migrated the integration from the legacy Smappee API v3 to the Smappee
  Dashboard API v10/v11. Discovery, charger control and configuration now use
  the Dashboard API, while live power, current, energy and charger state
  updates continue to use MQTT.
- Simplified setup to Smappee Dashboard username and password authentication;
  client ID and client secret are no longer required. Added refresh-token
  handling plus reauthentication and reconfiguration flows.
- Refactored the integration into typed API, discovery, runtime, topology,
  entity and coordinator modules.
- Refactored runtime lifecycle management with transactional setup, rollback on
  initialization failures, coordinated shutdown and safer background-task
  cleanup.
- Removed the legacy `set_charging_mode_chargingstations` and
  `pause_charging_chargingstations` actions. The remaining charging actions now
  use the Dashboard device-action path.
- Added `resume_charging`, which restores the selected charging mode or falls
  back to Standard when no previous mode is known.
- Replaced the LED brightness number with a Home Assistant `light` entity and
  associated the LED with the charging-station device.
- Added controls for connector maximum current, minimum solar-surplus
  percentage, site capacity limit, overload-protection limit, offline failsafe
  current and offline charging.
- Added station-level restart support and improved start, pause, stop, resume,
  availability, charging-mode and current-limit validation and error feedback.
- Added connector devices linked to their charging station, clearer connector
  device names and more reliable serial-number and entity identification.
- Added two automation blueprints: an RFID badge reminder and charger-aware,
  sun-based LED brightness control. The RFID blueprint now ignores unavailable
  state transitions and supports Home Assistant notify entities and groups.
- Added formatted charging-session duration attributes, improved session refresh
  scheduling and excluded RFID tokens from session attributes.
- Improved multi-site and multi-account support, including multiple MQTT clients
  per site and explicit validation when a service target is ambiguous.
- Improved availability handling by distinguishing Dashboard availability, MQTT
  connectivity and live data freshness.
- Corrected MQTT freshness tracking, routed aggregate updates, connection
  recovery, heartbeat handling, malformed `jsonContent` parsing and shutdown
  cleanup.
- Corrected Dashboard-derived MQTT channel mapping for grid, solar and connector
  power, current and energy, including routed topics and `activePowerData` versus
  `channelData` payloads for multi-site and multi-station installations.
- Improved API fallback behavior, delayed Dashboard refreshes after writes and
  cancellation of background work during reload or shutdown.
- Preserved Dashboard authentication failures so Home Assistant starts the
  built-in reauthentication flow instead of reporting a generic setup or update
  failure.
- Hardened diagnostics and logging redaction for credentials, UUIDs, MQTT topics
  and runtime data; added a bundled brand-icon fallback.
- Added translated entity names, states and service errors and refreshed Dutch,
  French and German translations. English now correctly uses Home Assistant's
  `strings.json` translation model.
- Standardized charging-mode, charging-state and EVSE-status raw states to
  lowercase values for Home Assistant translation support.
- Updated the entity, service, setup, MQTT and API documentation and added
  contribution, security and code-of-conduct documentation.
- Substantially improved compliance with the Home Assistant Integration Quality
  Scale, expanded the automated regression test suite and enforced a minimum CI
  coverage of 95%.

References:
[PR #186](https://github.com/myny-git/smappee_ev/pull/186),
[PR #195](https://github.com/myny-git/smappee_ev/pull/195),
[PR #196](https://github.com/myny-git/smappee_ev/pull/196),
[PR #197](https://github.com/myny-git/smappee_ev/pull/197),
[PR #199](https://github.com/myny-git/smappee_ev/pull/199),
[PR #200](https://github.com/myny-git/smappee_ev/pull/200),
[PR #201](https://github.com/myny-git/smappee_ev/pull/201),
[PR #202](https://github.com/myny-git/smappee_ev/pull/202),
[PR #204](https://github.com/myny-git/smappee_ev/pull/204),
[PR #205](https://github.com/myny-git/smappee_ev/pull/205),
[PR #209](https://github.com/myny-git/smappee_ev/pull/209),
[PR #213](https://github.com/myny-git/smappee_ev/pull/213),
[PR #214](https://github.com/myny-git/smappee_ev/pull/214),
[PR #218](https://github.com/myny-git/smappee_ev/pull/218),
[PR #226](https://github.com/myny-git/smappee_ev/pull/226),
[PR #236](https://github.com/myny-git/smappee_ev/pull/236) and
[PR #237](https://github.com/myny-git/smappee_ev/pull/237).

## [2026.6.5] - 2026-06-12

- Fixed connector-to-station mapping bugs reported in
  [#122](https://github.com/myny-git/smappee_ev/issues/122).
- Added `ConnectorSessionEnergySensor` for current or most recent charging session energy.
- Added session details as sensor attributes.
- Improved code quality for Home Assistant integration standards.

References:
[PR #184](https://github.com/myny-git/smappee_ev/pull/184),
[Discussion #177](https://github.com/myny-git/smappee_ev/discussions/177).

## [2026.6.4] - 2026-06-07

- Promoted the June 2026 testing work to a stable release.
- Added charging current control with 0.1 A precision.
- Added the `set_current` action to set charging current directly in Ampere.
- Cleaned up Smappee API endpoint handling for smartdevices and chargingstations.
- Improved service/action behavior for charging mode and start/pause flows.
- Improved Home Assistant reauthentication, reconfigure, restore and config entry lifecycle handling.
- Improved MQTT state handling, station availability, MQTT connection updates and heartbeat updates.
- Added typed runtime data support and `py.typed`.
- Improved diagnostics redaction and safer OAuth logging.
- Updated translations in English, Dutch, French and German.
- Renamed `pause_charging_smartdevices` to `pause_charging_chargingstations`.
- Normal mode is shown as Standard where applicable.

References:
[Discussion #175](https://github.com/myny-git/smappee_ev/discussions/175),
[Discussion #163](https://github.com/myny-git/smappee_ev/discussions/163),
[Discussion #108](https://github.com/myny-git/smappee_ev/discussions/108).

## [2026.5.4] - 2026-05-30

- Reintroduced the former pause charging behavior as Home Assistant services/actions.
- Updated documentation.
- Added a link to the Discord server.

References:
[Discussion #163](https://github.com/myny-git/smappee_ev/discussions/163).

## [2026.5.3] - 2026-05-29

- Added individual current and voltage values.

## [2026.5.2] - 2026-05-29

- Restored the `start_charging` button.
- Fixed [#170](https://github.com/myny-git/smappee_ev/issues/170).

## [2026.5.1] - 2026-05-25

- Unified charging mode handling through the chargingstations endpoint.
- Preserved backward compatibility with the existing `set_charging_mode` service.
- Updated UI controls to use the stable endpoint and avoid session timeouts.
- Added grid sensor support.
- Restored charging mode after restart.
- Removed stale button entities from previous versions.
- Potentially fixed [#143](https://github.com/myny-git/smappee_ev/issues/143),
  [#103](https://github.com/myny-git/smappee_ev/issues/103),
  [#40](https://github.com/myny-git/smappee_ev/issues/40) and
  [#38](https://github.com/myny-git/smappee_ev/issues/38).

References:
[Discussion #169](https://github.com/myny-git/smappee_ev/discussions/169).

## [2026.5.0] - 2026-05-03

- Fixed charging mode reverting to Normal after Home Assistant restart.
- Fixed incorrect energy sensor values after connector replacement.
- Added rank-based index mapping for power and energy arrays.
- Included contributions from
  [PR #135](https://github.com/myny-git/smappee_ev/pull/135) and
  [PR #148](https://github.com/myny-git/smappee_ev/pull/148).

## [2026.4.0] - 2026-04-04

- Added `smappee_ev.set_charging_mode_chargingstations`.
- Added direct connector mode changes with `NORMAL`, `SMART` and `PAUSED`.
- Added optional limit support for `NORMAL` mode with `AMPERE` or `PERCENTAGE` units.
- Documented the difference between the regular charging mode flow and the chargingstations endpoint.
- Updated README and Home Assistant integration documentation.

References:
[Discussion #2](https://github.com/myny-git/smappee_ev/discussions/2).

## [2026.1.0] - 2026-01-07

- Added Home Assistant 2026.1 compatibility.
- Changed the `aiomqtt` dependency from a fixed version to a supported version range.
- Fixed [#89](https://github.com/myny-git/smappee_ev/issues/89).

## [2025.11.1] - 2025-11-16

- Improved start charging logic and validation.
- Added handling for missing current values by inferring them from the connector client.
- Fixed [#62](https://github.com/myny-git/smappee_ev/issues/62).

## [2025.10.1] - 2025-10-31

- Improved OAuth token refresh error handling.
- Added better exception handling for connection issues.
- Improved logging during token refresh failures.
- Fixed [#47](https://github.com/myny-git/smappee_ev/issues/47).

## [2025.9.2] - 2025-09-04

- Fixed EVSE status and EVCC state sensors showing `None` after Home Assistant restart.
- Added state restoration for EVCC and EVSE sensors.
- Added pytest coverage for the integration.
- Fixed [#26](https://github.com/myny-git/smappee_ev/issues/26).

## [2025.9.1] - 2025-09-03

- Removed the user-facing update interval option.
- Disabled MQTT last seen sensor by default.
- Added async service registration and unregistration.
- Added runtime data based service targeting.
- Added optional `config_entry_id` service parameter.
- Improved diagnostics redaction and MQTT error logging.
- Updated README and translations.
- Included [PR #24](https://github.com/myny-git/smappee_ev/pull/24) and fixed
  [#23](https://github.com/myny-git/smappee_ev/issues/23).

References:
[Discussion #25](https://github.com/myny-git/smappee_ev/discussions/25).

## [2025.8.14] - 2025-08-28

- Standardized entity names across all platforms.
- Added multi-station support.
- Made energy sensors monotonic for Home Assistant Energy Dashboard compatibility.
- Stabilized unique ID generation.
- Improved charging mode select behavior.
- Refactored platform setup for stations and connectors.
- Filtered stations/connectors using metering configuration to avoid duplicate or ghost devices.
- Fixed MQTT energy values being three times too high.
- Disabled MQTT last seen sensor by default.
- Documented required entity and automation review after upgrade.

References:
[#20](https://github.com/myny-git/smappee_ev/issues/20),
[#21](https://github.com/myny-git/smappee_ev/issues/21).

## [2025.8.12] - 2025-08-20

- Moved power, current and energy values to MQTT updates.
- Reduced the need for Modbus for live values.
- Removed unused services and buttons.
- Changed `set_charging_mode` so current is no longer required.
- Improved EVCC state handling, including state `F` and unknown states.
- Added real connector state and heartbeat sensors.
- Improved timestamp display.

References:
[Discussion #4](https://github.com/myny-git/smappee_ev/discussions/4).

## [2025.8.11] - 2025-08-20

- Added live updates from `mqtt.smappee.net`.
- Used the API mainly for initial values, with MQTT providing live updates.
- Added additional linting.
- Fixed max current equal to min current edge case.
- Added EVCC state `F` support and unknown state handling.
- Added real connector state and heartbeat sensors.
- Improved human-readable MQTT update times.
- Removed unused services.

References:
[Discussion #4](https://github.com/myny-git/smappee_ev/discussions/4).

## [2025.8.10] - 2025-08-14

- Fixed the charging speed slider not updating immediately after EVCC changes.
- Mirrored EVCC current changes locally so Home Assistant, EVCC and the Smappee app stay consistent.

## [2025.8.9] - 2025-08-13

- Fixed dynamic slider range and max-current handling.
- Fixed [#14](https://github.com/myny-git/smappee_ev/issues/14).
- Cleaned code with ruff and linting.

## [2025.8.8] - 2025-08-12

- Added `data.py` and `coordinator.py` for better Home Assistant architecture alignment.
- Centralized entity state through the coordinator.
- Improved entity rename compatibility.
- Improved EVCC switch logic.
- Fixed charging current slider persistence.
- Fixed missing `_refresh` method errors.
- Fixed setup unpacking errors.
- Disabled switching to Normal when pausing.
- Cleaned up service registration.
- Updated README, EVCC and Home Assistant integration docs.

## [2025.8.7] - 2025-08-11

- Added support for single and dual connector chargers.
- Generated entities per connector.
- Renamed entities to include connector number.
- Optimized services and removed reload.
- Switched to Home Assistant aiohttp sessions.
- Included minor fixes.

References:
[Discussion #7](https://github.com/myny-git/smappee_ev/discussions/7).

## [2025.8.6] - 2025-08-06

- Restored unavailable state handling.
- Fixed [#9](https://github.com/myny-git/smappee_ev/issues/9).

## [2025.8.5] - 2025-08-06

- Added minimum surplus percentage slider.
- Allowed control of the required solar surplus percentage before charging starts.
- Documented known Smappee app/dashboard refresh behavior for the new setting.

References:
[Discussion #1](https://github.com/myny-git/smappee_ev/discussions/1).

## [2025.8.4] - 2025-08-05

- Added EVCC switch integration.
- Added `switch.charging_control` to start and pause charging from Home Assistant.
- Grouped the switch under the Smappee EV Wallbox device.

## [2025.8.3] - 2025-08-04

- Replaced percentage-based charging logic with unified current-based control.
- Added `SmappeeCombinedCurrentSlider`.
- Updated `start_charging` to accept current in Amps only.
- Updated the start charging button to use the combined slider.
- Removed legacy percentage/current limit entity dependencies.
- Added callbacks to sync percentage and current values.
- Updated translations and service definitions.
- Cleaned up services, entities and buttons.

## [2025.8.2] - 2025-08-01

- Updated polling behavior.
- Fixed sensor names and related issues.
- Referenced
  [gvnuland/smappee_ev#16](https://github.com/gvnuland/smappee_ev/issues/16).

References:
[Discussion #5](https://github.com/myny-git/smappee_ev/discussions/5).

## [2025.8.1] - 2025-08-01

- Fixed reload so services are reloaded correctly.

## [2025.7.11] - 2025-07-30

- Added HACS availability.
- Added state synchronization for number and select entities.
- Made button entities call services for consistent automation and UI behavior.
- Added callback mechanism for backend updates.
- Cleaned API state handling and polling behavior.
- Added central service registration through `services.py`.
- Refactored callback and state logic.

## [2025.7.10] - 2025-07-27

- Completed a major async refactor and modernization.
- Reworked the config flow.
- Added configurable update interval.
- Made controls and sensors integer-only.
- Removed the energy counter sensor.
- Improved entity naming.
- Improved service handling.
- Aligned API usage with Smappee documentation.
- Required removing and re-adding the integration because of breaking changes.

## [2025.7.9] - 2025-07-27

- Refactored the integration structure.
- Added configurable update interval.
- Made controls and sensors integer-only.
- Reworked config flow.
- Removed the total kWh energy counter.
- Improved entity naming.
- Added more API calls for charging operations.
- Required removing and re-adding the integration because of breaking changes.

## [2025.7.8] - 2025-07-25

- Expanded charging mode selection with `SMART`, `SOLAR`, `NORMAL` and `NORMAL_PERCENTAGE`.
- Improved start, pause and stop handling.
- Added LED brightness control.
- Added charger available/unavailable handling.
- Improved error logging and robustness.
- Added EVCC state sensor.
- Added button entities for charging profile changes.

## [2025.7.6] - 2025-07-24

- Extended charging mode selection with `SMART`, `SOLAR`, `NORMAL` and `NORMAL_PERCENTAGE`.
- Improved pause and stop charging behavior with automatic mode reset.
- Improved error handling and logging.
- Added EVCC state sensor.
- Added charging profile button.

## [2025.7.4] - 2025-07-24

- Extended charging mode selection with `SMART`, `SOLAR`, `NORMAL` and `NORMAL_PERCENTAGE`.
- Improved pause and stop charging behavior with automatic mode reset.
- Improved error handling and logging.
- Added EVCC state sensor.
- Added charging profile button.

## [2025.7.3] - 2025-07-24

- Extended charging mode selection with `SMART`, `SOLAR`, `NORMAL` and `NORMAL_PERCENTAGE`.
- Improved pause and stop charging behavior with automatic mode reset.
- Improved error handling and logging.
- Added charging profile button.

## [2025.7.2] - 2025-07-24

- Extended charging mode selection with `SMART`, `SOLAR`, `NORMAL` and `NORMAL_PERCENTAGE`.
- Improved pause charging behavior with automatic mode reset.
- Improved error handling and logging.
- Added charging profile button.

## [2025.7.1] - 2025-07-23

- Initial HACS release of the Smappee EV integration for Home Assistant.
- Added charging mode selection for `SMART`, `SOLAR` and `STANDARD`.
- Added support for EV Wall Home with one cable.
- Added charging profile button.
- Added number entities for current and percentage limits.

References:
[Discussion #6](https://github.com/myny-git/smappee_ev/discussions/6).
