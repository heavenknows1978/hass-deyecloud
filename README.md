
## 👤 Owner

- **Name**: Trần Công Tuấn Anh  
- **GitHub**: [@heavenknows1978](https://github.com/heavenknows1978)  
- **Repo**: [hass-deyecloud](https://github.com/heavenknows1978/hass-deyecloud)  
- **License**: MIT

# 🌞 Deye Cloud Home Assistant Integration

A custom integration to connect your Home Assistant with your Deye solar inverter via the official Deye Cloud API.

---

## 📥 Features

- 🟢 Fetch monthly data: generation, consumption, battery, grid import/export, fetching recent days information, fetching current device status
- 📈 Sensors for current & last month, today, yesterday...
- 🔃 Auto refresh every minute (no YAML needed)
- ✅ Clean and simple setup via UI
- ⚡ Bundled **DeyeCloud Energy Flow** Lovelace card (no separate frontend install)
- 🖼️ Animated realtime PV → inverter → load / battery / grid diagram
- 🔎 Automatic entity discovery by `station_id`, with multi-station selector
- 🔆 Per-panel optimizer production (today and this month) and average power for stations with Deye optimizers
- 🌗 Responsive light/dark design with English, Vietnamese, Russian, Spanish and Ukrainian labels

---

## 🛠 Installation

### Option 1: Manual

1. Download or clone this repository
2. Copy `custom_components/deyecloud/` into your `/config/custom_components/` directory in Home Assistant
3. Restart Home Assistant
4. Go to **Settings → Devices & Services → Add Integration → DeyeCloud**
5. Fill in your credentials and API details

### Option 2: Via HACS

1. Go to HACS → Integrations → 3-dot menu → Custom repositories
2. Add: `https://github.com/heavenknows1978/hass-deyecloud` (as Integration)
3. Search for "DeyeCloud" in HACS Integrations and install
4. Restart Home Assistant and add via UI

---


## ⚡ Bundled Energy Flow Card

Version 2.2.0 includes a dashboard card inside the integration itself. The integration serves and loads the card module automatically, so you do **not** need to install Sunsynk Power Flow Card or add a Lovelace resource manually.

After updating the integration and restarting Home Assistant:

1. Open a dashboard and choose **Edit dashboard → Add card**.
2. Search for **DeyeCloud Energy Flow**.
3. Select the station and options in the visual editor.

Minimal YAML:

```yaml
type: custom:deyecloud-energy-flow-card
```

Full example:

```yaml
type: custom:deyecloud-energy-flow-card
station_id: "12345678"   # optional; auto-selected when only one station exists
title: FJC Solar Plant    # optional
show_daily: true
show_efficiency: true
animation: true
show_controls: true      # inverter controls, when remote control is enabled
```

The card automatically uses the integration's station sensors for:

- Live solar generation and home consumption
- Grid import/export direction and power
- Battery charging/discharging direction, power and SOC
- Today's production, consumption, import, export, charge and discharge
- Instant self-sufficiency, on-site PV use and power-balance diagnostics

When **Enable remote control** is on, the card adds an **Inverter control** section: work mode and energy priority pickers, grid charge / solar sell / time-of-use switches, a 24-hour time-of-use timeline with the current slot highlighted, and editable current and power limits. Every change asks for confirmation before it is sent, shows progress while the inverter is confirming, and reports success or failure. Hide it with `show_controls: false`.

Each diagram node can be tapped to open the corresponding Home Assistant entity. The animation updates whenever Home Assistant receives a new state; the DeyeCloud integration currently polls the cloud every minute.

If the browser still has the old frontend after an update, restart Home Assistant and perform one hard refresh (`Ctrl+F5`).

---

## 🔐 Get your API Credentials

### Step 1 – Register developer account

👉 Go to: https://developer.deyecloud.com/home  
→ Register or login with your Deye Cloud credentials

### Step 2 – Create a new App

👉 Go to: https://developer.deyecloud.com/app  
→ Click **“Create App”**  
→ You'll get:

- `App ID`
- `App Secret`

Use these during integration setup.

### Step 3 – Choose correct Base URL

Depending on your region:

| Region | Base URL |
|--------|----------|
| 🇪🇺 Europe | `https://eu1-developer.deyecloud.com/v1.0` |
| 🇺🇸 US     | `https://us1-developer.deyecloud.com/v1.0` |

---

## ⚙️ Configuration Fields

| Field       | Description |
|-------------|-------------|
| Username    | Your Deye Cloud Username / Email |
| Password    | Your Deye password |
| App ID      | From developer portal |
| App Secret  | From developer portal |
| Base URL    | Based on your region |
| Start Month | First month to fetch history from (e.g. `2024-01`) |
| Company ID  | Optional. Required for some installer/business accounts |
| Update interval | Polling interval in minutes (1–60, default 1). Raise it if DeyeCloud API quotas are reached. Can be changed later under **Configure** without re-entering credentials. |
| Poll station totals | On by default. Turn off to skip the station-level calls (`/station/latest`, daily/monthly history) and poll only devices; this cuts API usage a lot with several stations, but station totals and power-flow sensors are not created. |
| Station totals update interval | Minutes between station-total refreshes (1–60, default 1), independent of the device update interval. |
| Enable remote control | Off by default. Adds inverter control entities and services (see below). |

---

## 🎛️ Remote Control (experimental)

Enable **Enable remote control** under **Settings → Devices & services → DeyeCloud → Configure**. These entities and services change real inverter and battery settings through the DeyeCloud OpenAPI, so test each one carefully on your system first.

Entities added to each inverter device:

| Entity | Type | DeyeCloud endpoint |
|--------|------|--------------------|
| Work mode (`SELLING_FIRST` / `ZERO_EXPORT_TO_LOAD` / `ZERO_EXPORT_TO_CT`) | select | `/order/sys/workMode/update` |
| Energy pattern (`BATTERY_FIRST` / `LOAD_FIRST`) | select | `/order/sys/energyPattern/update` |
| Grid charge | switch | `/order/battery/modeControl` |
| Solar sell | switch | `/order/sys/solarSell/control` |
| Time of use | switch | `/strategy/dynamicControl` |
| Max charge / discharge current (A) | number | `/order/battery/parameter/update` |
| Grid charge current (A) | number | `/strategy/dynamicControl` |
| Max sell / solar power (W) | number | `/order/sys/power/update` |

Services:

- `deyecloud.set_time_of_use`: replace the six time-of-use slots (time, power, SOC, grid charge) and the active days.
- `deyecloud.set_battery_strategy`: apply `force_charge`, `self_consumption` (backup reserve), `hold_soc` or `feed_in` with a target SOC. This overwrites all six time-of-use slots.
- `deyecloud.read_settings`: return the raw register map read from the inverter (plus decoded `/config/system` values where supported).
- `deyecloud.read_registers`: read raw holding registers (Modbus function 3 through `/order/customControl`) and return them as `{"0x0050": value, ...}`. Give `address` (decimal or `0x0050`) and `count`, or `all: true` for the whole map `0x0000`-`0x02FF`. Ranges longer than 60 registers are split into several commands, so the full map takes 13 commands (about two minutes); ranges the inverter rejects or does not answer are listed under `errors` and the rest is still returned. Read-only: it never writes a register.

Every command waits for the inverter to confirm it through `/order/{orderId}`. An unanswered command is retried once and then reported as an error. Most inverters cannot report these settings back in decoded form, so the entities show the last value the inverter confirmed.

Example automation action, force charging from the grid during a cheap tariff:

```yaml
action: deyecloud.set_battery_strategy
data:
  strategy: force_charge
  target_soc: 90
  power: 3000
```

Dump all registers of one inverter (Developer tools → Actions, "Return response"):

```yaml
action: deyecloud.read_registers
data:
  device_sn: "2401234567"
  all: true
```

---

## 📸 Dashboard

The bundled card provides a complete visual power-flow dashboard. A ready-to-paste example is included in [`deyecloud-card.yaml`](deyecloud-card.yaml).

---

## 🧾 Troubleshooting

- Check **Settings → System → Logs** for errors
- Ensure you restarted HA after copying files
- Ensure `custom_components/deyecloud/` has correct permissions

---

## 📄 License

[MIT License](LICENSE)
