# Hoymiles Official for Home Assistant

[![Home Assistant](https://img.shields.io/badge/Home%20Assistant-2023.8%2B-41BDF5.svg)](https://www.home-assistant.io)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

Bring a **Hoymiles Micro Storage** system (MS-A2, HiBattery 4020 X / 4020 AC / 1920 AC)
and **Hoymiles micro inverters** (HiFlow 800, HiFlow Pro)
into Home Assistant.

Once installed, you can see live power flow, battery state, today's and historical
energy curves, active alarms, and control your unit directly from Home Assistant
without opening the vendor app. Most data travels over your local MQTT broker: no Hoymiles cloud account and no extra
server is required.

**English** · [简体中文](README.zh-Hans.md)

---

## What this integration gives you

- **Data stays local.** The integration reuses Home Assistant's existing MQTT
  integration. Whatever broker your devices already talk to, Home Assistant reads from
  the same place — no cloud account and no second broker.
- **Simple device setup.** The integration lists the devices already publishing on
  your broker, so you pick yours from a dropdown instead of copying identifiers.
- **A dashboard that works out of the box.** When you add a device, it can generate
  four ready-made views: System, Device, Control and Diagnostics, with live power flow,
  the battery stack, history curves, energy flow, alarms and controls already laid out.
- **Only the features your hardware actually has.** The Device and Control pages adapt
  to the model, role and capabilities the unit announces, so unsupported functions do
  not leave empty cards or dead buttons behind.
- **Visual time-of-use plans.** Read the plan stored on the device, edit the charge and
  discharge strategy for each part of the day and map plans to weekdays, then send it
  back — no protocol details or raw payloads required.
- **Reliable commands and auto-repeat.** Switching EMS modes waits for the device to
  acknowledge the command. Controls that must be refreshed continuously are resent by
  Home Assistant, and the active auto-repeat job is shown in the interface.
- **Local diagnostics.** Built-in device status, feature reporting checks, heartbeat
  and traffic statistics, recent control records and MQTT logs make it much easier to
  see why a device is not responding or where a reading comes from.
- **Chinese, English and German UI.** Switch the language in the dashboard toolbar and
  every card on the page follows; the choice is remembered in your browser.
- **Honest availability.** When a device stops publishing, its entities and cards go
  unavailable or offline instead of showing stale readings forever.

## Supported devices and requirements

| Item | Requirement |
|---|---|
| **Home Assistant** | 2023.8 or newer |
| **MQTT integration** | Installed, configured and connected to the same broker your devices use |
| **Micro Storage** | MS-A2, HiBattery 4020 X / 4020 AC / 1920 AC |
| **Micro inverters** | HiFlow 800, HiFlow Pro |
| **Device firmware** | Connected to the MQTT broker and publishing discovery under the `homeassistant/` prefix |
| **Recorder** | Optional. History charts and the energy sankey need Home Assistant Recorder data; Recorder is enabled by default in Home Assistant |

> Different models and firmware versions publish different data. Readings the device
> does not provide do not create entities or cards. That is expected, not a fault.

---

## Installation

### Install with HACS (recommended)

1. Open **HACS → Integrations**
2. Search for **Hoymiles Official** and open it
3. Click **Download**
4. **Restart Home Assistant** completely

> Use a full restart, not just a config-entry reload. Newly installed or updated
> Python code is only loaded after Home Assistant restarts completely.

### Manual installation

Copy the whole `custom_components/hoymiles/` folder into your Home Assistant
configuration directory:

```text
/config/custom_components/hoymiles/
```

Then restart Home Assistant completely. On HAOS / Supervised, upload it through the
Samba share or SSH add-on; on Home Assistant Core / Docker, use `cp -r` or `docker cp`.

### Before you start

- Home Assistant **2023.8+**
- The **MQTT integration** installed and connected to the broker your devices use
- A device already connected to that same broker and discoverable by Home Assistant

---

## Adding a device

1. Open **Settings → Devices & services**
2. Click **Add integration** and search for **Hoymiles Official**
3. The integration scans the device discovery information published on the broker and
   lists the available devices; choose yours from the dropdown
4. If no device is listed, type its identifier (`dev_id`) manually. It is normally
   `<prefix>-<serial>`; without a configured prefix it is just the serial
5. The integration asks whether to create the bundled dashboard. Choosing **Yes** is recommended

Afterwards, a new entry named after the device serial appears in the Home Assistant
sidebar. It contains the generated dashboard. The dashboard is a template; your later
edits are kept.

> Add each device separately if you have more than one. Master, stand-alone and slave
> units have slightly different pages: a slave has no System overview because
> system-level data comes from the master. The slave's Device and Control pages still
> work normally.

---

## Using the dashboard

The examples below describe the dashboard generated for a Micro Storage unit.

The generated dashboard normally has four tabs:

| Page | What it is for |
|---|---|
| **System** | Live power flow for the whole installation, today's energy, history curves and energy flow |
| **Device** | Battery details, alarms and detailed history for this unit |
| **Control** | Power, operating modes and settings, and the time-of-use plan editor |
| **Diagnostics** | Communication, heartbeat, control records and MQTT logs for troubleshooting |

### System page

The System page opens by default for the device and is the best place to check how the
whole installation is running.

- **Live power flow**: a wiring schematic showing live power for Solar1, Solar2, Grid,
  Load, Smart plug and Storage. The moving streaks show the direction energy is
  travelling — for example PV production entering the system, the battery charging or
  discharging, and importing from or exporting to the grid.
  - The numbers show the magnitude of power; the direction is shown by the moving streak.
  - When the firmware does not report Solar2 directly but the load reading allows it to
    be derived, the **Solar2** figure in the power-flow card is inferred from the
    device's power balance. Exact readings depend on what your firmware publishes.
- **Today**: PV production today, self-consumption rate, discharged today and charged
  today.
- **History data**: power curves and system SOC curves, with day / month / year
  switching and previous / next date navigation.
- **Energy flow**: a sankey diagram showing where the day's energy came from and where
  it went — PV, grid and battery to the load and the grid. History and energy flow rely
  on Home Assistant Recorder and cover the period your Recorder keeps.

### Device page

The Device page shows the state of this particular unit.

- **Battery**: the battery stack is drawn to match the actual number of installed
  battery modules, with total SOC, per-pack SOC and temperature, host temperature and
  the top status display.
- **Active alarms**: alarms appear automatically and are translated into readable text;
  the card takes no space when there are none.
- **Pack SOC history**: historical SOC curves for each battery module.
- **PV power by port**: historical production by PV input when the unit has PV inputs;
  a unit without PV inputs does not show this section.
- **Power curve**: historical PV, battery, grid-port and off-grid-port power. Curves
  for hardware that is absent or never reports are omitted automatically.

### Control page

The Control page builds its cards from the functions the device currently supports.
Different models and roles can show different cards; a missing card, or a control that
only appears in a particular mode, means the device does not announce that function or
the current mode does not support it.

#### Controls on the page

| Control | What it does |
|---|---|
| **Power** | Wake, sleep or reboot the device. A reboot takes about a minute |
| **Cut-off SOC** | Sets the discharge and charge cut-off SOC. Charge cut-off must be at least 10% above discharge cut-off; the value is sent when you drag the slider |
| **Fan** | Off, Auto or Manual. Only on units with a fan, and the fan only runs while the battery is not in standby |
| **Power control** | Input limit, output limit, feed-in limit or multi-phase import limits, depending on the model. Change a value and click **Send** on that row |
| **Heating** | Off, power mode or target-temperature mode. Temperature mode lets you pick the installed battery modules to heat; only modules actually fitted to this unit are listed |
| **EMS mode** | Chooses how the unit decides charge and discharge; the controls below it change with the selected mode |
| **Controls inside an EMS mode** | Depending on the mode: target power, grid power, PV limit, charge/discharge enable, off-grid relay, virtual meter setpoint and similar fields. Fill in the value and click **Send** |

#### Choosing an EMS mode

Click a mode button in the EMS mode area to switch. The names and meanings are:

| Mode | What the unit does |
|---|---|
| **General** (`general`) | The unit decides charge and discharge on its own; no external setpoint is needed |
| **MQTT ctrl** (`mqtt_ctrl`) | Follows the target power sent by Home Assistant. This is a lease-style control that must be refreshed continuously |
| **Fine ctrl** (`fine_ctrl`) | Uses fine-control fields such as grid power, PV limit and charge/discharge enable to constrain the unit |
| **TOU plan** (`tou_plan`) | Runs the charge and discharge strategy in the time-of-use plan |
| **Meter ctrl** (`meter_ctrl`) | Follows the setpoint of a virtual meter |

> These modes are primarily for Micro Storage units. Which modes are offered depends on
> the unit's role, model and firmware; for example, Fine ctrl is offered on stand-alone
> units. HiFlow micro inverters currently support only **General** and **MQTT ctrl**.

**What happens when you switch:**

- After you click a target mode, the card waits for the device to acknowledge the
  command and confirms the switch when the acknowledgement succeeds.
- If the device does not answer within the wait window, the card keeps the target mode
  you selected instead of rolling back to the old one. You can check **Diagnostics →
  Communication & records** to see whether the device received the command; if the
  device is offline, restore communication first.
- If the device explicitly rejects the command or returns an error, the mode is not
  changed: it returns to the previous mode and shows the reason.

#### Auto-repeat

Lease-style controls such as target power must be sent to the device repeatedly. This
repeat timer runs inside Home Assistant, not in your browser: closing the page does not
stop it, and the card shows how often it is resent and how long until the next send.

- The active auto-repeat jobs, their interval and next send time are shown in the
  **Auto-repeat** tile at the top of **Diagnostics → Communication & records**.
- Leaving `mqtt_ctrl` or another lease mode, or restarting Home Assistant, stops the
  repeat. The device returns to its own control after about a minute.
- When no job is active, the tile shows "No active auto-repeat job".

#### Setting up a time-of-use (TOU) plan

When a Micro Storage unit supports TOU plans, you can edit them in the EMS card on the
Control page:

1. Switch the EMS mode to **TOU plan** (`tou_plan`). If you edit in another mode, pressing
   Send switches to `tou_plan` automatically.
2. Click **Read** to load the plan currently stored on the device into the editor.
   Reading is explicit and replaces the draft on screen with what the device holds. If
   the device has no plan yet, it tells you there is nothing configured and you can start
   from an empty table.
3. Edit the **day plans**: add segments, choose each segment's mode (force charge, PV
   charge or discharge), set the start and end times in 15-minute steps, the charge and
   discharge cut-off SOC and the power limits. A new segment continues from where the
   previous one ended, and editing one segment only changes that segment. An end time of
   `24:00` fills the rest of the day.
4. Edit the **week plan**: choose which day plan runs on each weekday from Monday to
   Sunday. A day plan that no weekday points to can still be stored on the device, but it
   never runs.
5. Click **Send**. The card switches the unit to `tou_plan` first, sends the day plans
   and then the week plan, and checks the receipt returned by the device. Once the device
   accepts it, the plan is active — there is no need to wait for a full week read-back.

> Day plans and the week plan are two separate layers; both must be set before a plan
> runs. If sending fails, check the message, make sure the device is online, then read
> again and resend.

### Diagnostics page

The Diagnostics page helps you understand whether communication with the device is
healthy and why a control command did or did not take effect. Everything comes from the
MQTT messages Home Assistant receives locally; nothing is uploaded to the cloud. Export
and clear operations require Home Assistant administrator rights.

#### Device status

Shows whether the device is connected and online, whether its per-second heartbeat is
healthy, the model and firmware version, and its role in the system (Master,
Stand-alone or Slave). This is the quickest way to tell whether Home Assistant and the
device are communicating normally.

#### Feature check

Lists the functions the unit has actually announced since its last connection. Use it
to understand why a function is missing from the Device or Control page: a function the
device does not announce does not get a control card.

#### Communication & records

Four tiles at the top summarise the current communication state:

- **Heartbeats received**: number of heartbeats, maximum gap and stored heartbeat
  history, useful for judging whether the device stays reliably online.
- **Active topics**: number of MQTT topics seen for this device, plus total messages and
  bytes.
- **Control activity**: total control commands sent by the integration, broken down into
  confirmed, sent and failed.
- **Auto-repeat**: active auto-repeat job, its interval and countdown to the next send.
  A pulse dot blinks while a job is active; with no job the tile says "No active
  auto-repeat job".

Below these you can expand:

- **Topic statistics**: topics exchanged between Home Assistant and the device, ordered
  by recent activity, with direction, message count, average and maximum gap, and last
  seen time. Only device-related business topics are counted; the integration's internal
  helper topics are not shown.
- **Recent control records**: recent control operations from newest to oldest, with time,
  what was sent, the payload and the status (Confirmed, Sent or Failed). Records are kept
  in memory for the current run and clear when Home Assistant restarts.

#### MQTT logs

The MQTT logs record business messages exchanged between Home Assistant and the device,
showing only device-related topics and hiding the integration's internal helper topics.

- **History**: stored locally and still available after Home Assistant restarts. Filter
  by direction (All, Reported by device, Sent by HA) and search by topic or payload.
- **Live**: shows new messages while the page is open — handy for watching the device
  while you perform an action. You can pause, resume and clear what is currently shown.
- **Export**: both history and live logs can be exported to a file for offline analysis
  or to share with support.
- **Clear history**: asks for confirmation before deleting the stored history log.

> Logs can contain device serial numbers, operating data and LAN details. Remove
> sensitive information before sharing them.

---

## Common tasks

### Change the interface language

Use the language dropdown in the dashboard toolbar to choose **English / 中文 / Deutsch**.
All cards on the page switch together and the choice is remembered in your browser.
Titles and names you configure yourself can also follow the language using the
multi-language maps described in [docs/CARDS.md](docs/CARDS.md).

### Add more devices

Repeat the "Adding a device" steps for each unit. Every device gets its own dashboard and
entities; devices do not interfere with each other. The master provides system-level
data, while a slave only shows its own data.

### Rebuild the generated dashboard

If you accidentally delete the generated dashboard, call the
`hoymiles.create_dashboard` service in **Developer tools → Actions** to rebuild it. Make
sure the device has already been added first.

### Update the integration

When installed through HACS, HACS and Home Assistant notify you when a new version is
available:

1. Click Update in HACS, or open **Settings → System → Updates** and click Update
2. After the update finishes, **restart Home Assistant Core completely**

Manual installations are not updated automatically — copy
`custom_components/hoymiles/` again and restart. If the interface still looks unchanged
after an update, hard-refresh the browser (`Ctrl` + `F5`).

---

## Cards

The integration bundles and automatically registers the following cards, so there is no
manual frontend-resource step. These are the cards used by Micro Storage units; micro
inverters use their own `custom:hoymiles-g2-*` cards and dashboard.

| Card | What it does |
|---|---|
| `custom:hoymiles-power-flow` | Wiring power-flow schematic: live power and animated flow for Solar1, Solar2, Grid, Load, Smart plug and Storage |
| `custom:hoymiles-battery` | Battery stack drawn to match the actual module count, with per-pack SOC, temperature, host temperature and status |
| `custom:hoymiles-pack-list` | Compact battery module list: SOC bar, temperature and heating flag |
| `custom:hoymiles-history-chart` | Day / month / year history curves with date navigation, from long-term statistics |
| `custom:hoymiles-gauge` | Single-value gauge with unit range switching (for example Wh to kWh) |
| `custom:hoymiles-control` | Power, EMS mode, cut-off SOC, fan, power limits, heating, target power, virtual meter, fine control and reboot; hosts the TOU editor in TOU mode |
| `custom:hoymiles-tou-editor` | Visual time-of-use plan editor, also usable on its own |
| `custom:hoymiles-energy-sankey` | Energy-flow sankey diagram from long-term statistics |
| `custom:hoymiles-alarms` | Active alarms translated into readable text |
| `custom:hoymiles-diagnostics` | Device status, feature checks, communication and records, MQTT logs |

> For every card option, language setting and advanced usage, see
> **[docs/CARDS.md](docs/CARDS.md)**.

---

## Services and entities

The integration creates the device's entities automatically: power, energy,
temperature, SOC, battery module data and alarms, plus heating state, power limits, EMS
mode, power switch, TOU status and acknowledgement sensors. Readings the device does not
report do not create entities; nothing has to be configured by hand.

Everyday use only needs the cards. These services are available for automations and
Developer tools:

| Service | Purpose |
|---|---|
| `hoymiles.set_ems_mode` | Switch the EMS mode |
| `hoymiles.set_tou_day_plan` | Send one day plan (`day1`…`day8`) |
| `hoymiles.set_tou_week_plan` | Send the weekday-to-day-plan mapping |
| `hoymiles.get_tou_plan` | Read the plan for one weekday |
| `hoymiles.set_power_ctrl` / `stop_power_ctrl` | Send and repeatedly refresh target power |
| `hoymiles.set_meter_ctrl` / `stop_meter_ctrl` | Send and repeatedly refresh the virtual meter setpoint |
| `hoymiles.set_fine_ctrl` / `stop_fine_ctrl` | Send and repeatedly refresh fine-control fields |
| `hoymiles.set_phase_output_power` | Set the A / B / C phase output limits in one call |
| `hoymiles.reboot` | Restart the device |
| `hoymiles.create_dashboard` | Rebuild the bundled dashboard |
| `hoymiles.get_region` / `set_region` | Set the time zone used for the device's "today" statistics |

When calling a service, target the device with `device_id` from the UI selector
(recommended, auto-completes) or with `dev_id` (for example `MSA-280520260806`). Note
that `target.device` is not supported by service calls; use the `device_id` field instead.

---

## FAQ and troubleshooting

| Symptom | Likely cause and what to do |
|---|---|
| No devices listed when adding the integration | Check that Home Assistant's MQTT integration is connected to the right broker, and that the device is powered, connected to the same broker and has published its discovery information |
| Some entities or cards are missing | The device or firmware does not publish the corresponding field, or the model does not have that hardware. Nothing is created for readings the device does not report |
| The device is offline or entities are unavailable | The device stopped publishing to MQTT. Check its power, network and broker connection. After about two minutes of silence it is marked offline |
| A page is missing after adding a device (for example System) | A slave only shows its own data and has no System overview; Master and Stand-alone units get the full System page |
| A control card is missing on the Control page | The page only shows capabilities the device currently announces. Cards adjust after the device reports changed roles, models or firmware |
| The interface still looks old after installing or updating | Restart Home Assistant completely, then hard-refresh the browser (`Ctrl` + `F5`) |
| An EMS mode switch waits or reports a failure | Switching needs a device acknowledgement. On timeout the target mode is kept; check Diagnostics for communication. If the device explicitly rejects it, the previous mode is restored with the reason shown |
| Auto-repeat stops or the device stops following setpoints | Make sure the unit is still in a lease mode such as MQTT ctrl and that Home Assistant has not restarted. Check the active job and next send time under **Diagnostics → Communication & records → Auto-repeat** |
| A TOU plan cannot be read or is not accepted | Make sure the device is online and supports TOU plans. Switch to TOU plan before reading, check the device acknowledgement and message, and read again before resending if needed. Day plans not referenced by any weekday never run |
| History curves are empty or only cover recent data | Check that Home Assistant Recorder keeps history. History curves and the energy sankey depend on Recorder |
| Grid or Load shows 0, or differs from the vendor app | Firmware versions publish fields and refresh timing differently, and the power-flow card combines ports into the system view. The readings the device publishes are the source of truth |
| History breaks after assigning the device to an area and accepting renamed entity IDs | Cards follow the new entity IDs automatically, but Home Assistant long-term statistics are keyed by entity ID, so a rename starts a new statistics series. If you do not need a rename, decline the "update entity IDs" prompt |
| The log shows `Invalid config for [switch.mqtt]` | Some firmware republishes an old discovery payload on reconnect and the integration corrects it moments later. It is harmless as long as the entity works |

If a problem persists, open **Diagnostics → Communication & records** first to check the
heartbeat and control state, then look at the device-reported and HA-sent messages in
**MQTT logs**. When reporting an issue, you can export the relevant history log after
removing sensitive information.

---

## License

MIT — see [LICENSE](LICENSE).
