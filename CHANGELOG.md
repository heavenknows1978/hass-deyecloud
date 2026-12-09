# Changelog

## Unreleased

- New service `deyecloud.read_registers`: read raw holding registers (Modbus function 3 through `/order/customControl`) with `address` + `count`, or the whole map `0x0000`-`0x02FF` with `all: true`. Longer ranges are split into commands of 60 registers; ranges the inverter rejects (Modbus exception) or does not answer are reported under `errors` while the rest is returned. Read-only.

## 2.7.2

- Three-phase hybrids (e.g. SUN-10K-SG04LP3-EU): `deyecloud.read_settings` now decodes the inverter settings and the six time-of-use slots (time, power, target SOC, grid charge), so the **Time of use** switch, grid charge and limits show real values and the card draws the 24-hour TOU timeline (issue #31). Three-phase registers sit 0x66 below the single-phase ones and report power in 0.1 W units; verified against the Deye app schedule.
- Energy Flow card: inverters that report no separate grid import/export power (only one signed total, issue #43) now show the grid flow from the net value: the station Grid Net Power, or else the inverters' `TotalGridPower` sensors. Positive means buying from the grid, negative means selling.
- Device sensors now carry a `device_key` attribute.

## 2.7.1

- Ukrainian translation for the setup/options forms and the Energy Flow card (`uk`), also selectable as card language (#33).
- Energy Flow card: new `show_solar` option to hide the solar node on installations without PV; the diagram then shows battery, inverter and grid in one row with the load below (#34).
- Energy Flow card: battery status now follows the signed **Battery Power** when the station leaves Battery Charge/Discharge Power empty or 0. A negative value shows as **Charging**, a positive one as **Discharging**, with the matching flow animation (#35).

## 2.7.0

- Fewer API calls (issue #40), as DeyeCloud now enforces a free quota of 100k calls/month:
  - `/station/list` is cached for 1 hour instead of being requested on every poll.
  - New option **Station totals update interval** (minutes): station power flow and today/month energy can be refreshed less often than device data. Default 1 (unchanged behaviour).
  - New option **Poll station totals**: turn it off to skip `/station/latest` and the daily/monthly history entirely and only poll devices (inverter, battery, optimizers). Station-level sensors are then not created.
  - Station updates run at most two at a time to avoid HTTP 429 bursts with many stations.
- To stay under 100k calls/month with several stations, also raise the main update interval (1-60 min).
- Device sensors: the `collection_time` and `device_state` attributes are now refreshed on every poll instead of staying frozen at the value from startup (issue #38).
- `deyecloud.read_settings` and the time-of-use `slots` attribute now include `grid_charge` for each slot on single-phase hybrids (registers `0112`-`0117`, issue #41).
- Station **Today** sensors no longer drop to 0 on the last day of the month for a station created during that month (issue #30).
- Energy Flow card: fixes "Custom element doesn't exist" in Firefox and intermittently in other browsers, where Home Assistant replaced the custom element registry after the card had registered (issue #42).

## 2.6.1

- Optimizers (issue #28): new **Average Power** sensor (W) per optimizer. The OpenAPI still has no live per-panel power (`/device/latest`, `/device/measurePoints` and minute history return nothing / "device not supported" for optimizers), so the power is averaged from the growth of Production Today between refreshes.
- Each time Production Today grows, the sensor shows the energy added divided by the time since the previous growth. While it does not grow, the window stays open, so a weak panel is averaged over a longer time instead of dropping to 0 W between two 0.01 kWh steps. It reads 0 W when the optimizer is offline or has not produced for an hour; the `averaging_since` attribute shows the start of the current window.
- Production is reported in 0.01 kWh steps and refreshed every 15 minutes, so the value is a 15-minute (or longer) average, accurate to roughly ±40 W: good for comparing panels, not an instantaneous reading.

## 2.6.0

- Optimizers (issue #28): each optimizer in the station now gets its own device, linked to the station, with **Production Today** and **Production This Month** sensors (kWh, `total_increasing`), so per-panel output can be compared and added to the Energy Dashboard.
- Values come from the official OpenAPI `/device/history` (daily buckets), refreshed every 15 minutes, using the plant's local day.
- The OpenAPI does not currently return live power (W) for optimizers, so there are no per-panel power sensors yet.
- Spanish translation for the setup/options forms and the Energy Flow card (`es`), also selectable as card language.

## 2.5.2

- Energy Flow card: on wide cards (1000px and up), **Inverter control** moves into a second column next to the power-flow diagram, efficiency and today's energy.
- Each column sizes its own content, so the controls stay comfortable in the side column. The three switch tiles share one row only when there is room for their full labels.

## 2.5.1

- Energy pattern (Battery first / Load first) is now read from single-phase hybrids through a Modbus register read (`0x00F3` via `/order/customControl`), so the card and the select show the real value instead of `unknown`.
- Energy Flow card fits narrow dashboard columns: sizes now scale with the card width instead of the browser window, diagram nodes stack icon above text, the floating flow labels are hidden when they would overlap the nodes, and Today's energy uses two columns.

## 2.5.0

- Energy Flow card: new **Inverter control** section, shown when remote control is enabled.
  - Segmented pickers for work mode and energy priority.
  - Switch tiles for grid charge, solar sell and time of use.
  - A 24-hour time-of-use timeline with a now marker and the active slot's target SOC and power.
  - Inline-editable limits for charge/discharge current, grid charge current and max sell/solar power.
- Every change needs an explicit confirmation before it is sent, shows progress while the inverter confirms, then reports success or the inverter's error.
- New card option `show_controls` (visual editor: "Show inverter controls").
- Control entities expose `station_id`, `device_sn`, `control_key`, `settings_read_at` and the time-of-use `slots` for the card.

## 2.4.1

- Control entities now show the inverter's real settings instead of `unknown`. Settings are read back from the inverter shortly after startup and every 30 minutes (`/strategy/dynamicControl/read`) and decoded for Deye single-phase hybrids (SUN-xK-SG0xLP1): work mode, grid charge, solar sell, time of use, max charge/discharge current, grid charge current and max sell power.
- `deyecloud.read_settings` now also returns the decoded values, including the six time-of-use slots.
- Energy pattern and max solar power stay unknown until set, because these inverters do not report them.
- Startup no longer waits for `/config/system`; settings are read in the background.

## 2.4.0

- Added experimental remote control (#13), off by default behind the new **Enable remote control** option:
  - Selects: work mode, energy pattern.
  - Switches: grid charge, solar sell, time of use.
  - Numbers: max charge/discharge current, grid charge current, max sell/solar power.
  - Services: `deyecloud.set_time_of_use`, `deyecloud.set_battery_strategy` (force charge, self consumption/backup reserve, hold SOC, feed-in) and `deyecloud.read_settings` (#18).
- Every command is confirmed through `/order/{orderId}`, retried once if the inverter does not answer, and reported as an error otherwise.
- The data coordinator is now created once per config entry and shared by all platforms, so an unreachable DeyeCloud now raises `ConfigEntryNotReady` before any platform is set up.

## 2.2.6

- Fixed sensor setup on Home Assistant 2026.8+ by passing the config entry to the data coordinator explicitly (#19). Minimum Home Assistant version is now 2024.11.
- Fixed Today sensors freezing on the last day of every month (#25). DeyeCloud returns no daily bucket for the in-progress last day of a month, so Today is now derived from the current-month total minus the closed days.
- Current-month sensors now refresh every 15 minutes instead of up to every 6 hours (#27).
- Added a configurable update interval (1–60 minutes) to the setup and options forms (#29). Changing only the interval or start month no longer re-validates credentials.
- Reduced API calls per poll: the station device list is cached for one hour.
- Micro inverters, batteries, meters, optimizers and other non-collector devices in a station are now discovered, and devices are named after their actual type (#26, #28).
- Fixed duplicate unique ID errors (`GeneratorFrequency`, `GenVoltage`) caused by repeated keys in `/device/measurePoints`.
- Added a selectable card language (Home Assistant / English / Russian / Vietnamese) and a Russian translation (#21, thanks @hacky-swan).

## 2.2.5

- Fixed the permanent loading spinner in Home Assistant's card picker.
- Mutated `window.customCards` in place instead of replacing the registry array.
- Added a fresh `deyecloud-energy-flow-card-v3` custom element to bypass stale browser registrations.
- Corrected the backend frontend-file existence check to validate the file that is actually served.
- Added stale DeyeCloud card metadata cleanup without breaking Home Assistant's registry reference.
- Preserved legacy YAML compatibility through the existing `custom:deyecloud-energy-flow-card` alias.

## 2.2.3

- Fixed the frontend resource cache key still using `v=2.2.1`.
- Disabled long-lived HTTP caching for the bundled development resource path.
- Disabled live card-picker preview to prevent `Custom element not found` race errors.
- Replaces stale `window.customCards` metadata entries when a newer card version loads.
- Registers the frontend resource from both integration setup paths for improved reliability.
- Added the exact registered module URL to the Home Assistant log.

## 2.2.2

- Redesigned the realtime diagram section with a cleaner, more spacious layout.
- Reduced visual crowding between Solar, Battery, Inverter, Grid and Home nodes.
- Made node cards larger and easier to read in narrow dashboard columns.
- Showed line power badges only when a power flow is active to reduce clutter.
- Fixed intermittent card render errors by hardening language detection and adding render error fallback.
- Replaced the `hass-more-info` event with `CustomEvent` for better compatibility.
- Added a safe in-card error state instead of a broken card when runtime issues occur.

# Changelog

## 2.2.0

- Bundled the new `custom:deyecloud-energy-flow-card` frontend card.
- Automatically serves and loads the card through the DeyeCloud integration.
- Added animated PV, battery, grid, inverter and load power-flow visualization.
- Added automatic entity discovery by `station_id` and `metric_key`.
- Added visual card editor, multi-station selection and Home Assistant 2026.6 entity suggestions.
- Added daily energy summary and live efficiency diagnostics.
- Added Vietnamese/English labels, responsive layout and light/dark theme support.
- Added normalized sensor attributes (`sensor_type`, `metric_key`, station metadata) for reliable frontend discovery.
