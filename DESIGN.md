# Pressure

A local Omarchy bar plugin for monitors that speak the Bluetooth Blood Pressure Profile. It syncs stored readings, keeps them by patient, and draws trends with the active Omarchy theme. It does not upload anything.

## What the cuff actually does

Measured on one UA-810CNBLE (advertises as UA-810BLE, firmware `PUA0810_1.01`) on 17 and 18 October 2026, with btmon on the 18th.

- **A measurement ends in a 60-second window.** After START the cuff counts down and measures, once or three times (60 s apart), then flashes its Bluetooth light for 60 s and switches off. The light goes solid while a computer is connected.
- **Of the packets decoded on 18 October, only the window is connectable.** The cuff sends four packet kinds. BlueZ keeps the last value of each manufacturer field, so one callback can pair a fresh field with a stale one. (On 17 October a link also formed after a company-105 `03…` advert; that packet was never decoded.)
  - The START burst, company 105 `01…`: `ADV_SCAN_IND`, never connectable.
  - The idle iBeacon, Apple company 76 with tail `32010040c3`: `ADV_NONCONN_IND`.
  - The transfer iBeacon, tail `a1030001c3`: `ADV_NONCONN_IND`, at the start of the window.
  - The window, company 105 `02…`: `ADV_IND`, the only connectable advert decoded.
  The fourth company-105 byte varies (`42`, `64`). It matched the battery percentage twice and contradicted it once, so it is ignored.
- **The cuff sends its oldest unsent record first, and never resends one.** Records arrive on the standard `0x2A35` or on the A&D indicate `11127003`; on every multi-record link the next record came on the characteristic subscribed most recently (the same flags-`0x1e` layout plus a tail that is stored and not decoded). Mean arterial pressure is the SFLOAT `0x07FE` (+infinity), not a parser failure.
- **Some requests between records stop the cuff.** A feature-characteristic read between records was followed by no further record on 5 of 6 links; the 17 October 14:13 drain continued after one. Three of the five also wrote Current Time after that read, so the clock write is not isolated. Subscriptions between records (6 of 6) and one `11127001` read (n = 1) did not stop it. Four links that only subscribed until the records stopped got the whole backlog (5, 3, 1 and 3 records), each within 2 s. The cuff hangs up 5.2–5.8 s after its last record.
- **A connect started at the START burst times out** (three times on 18 October, about 6 s each). Connect by address string: bleak rediscovers, then BlueZ connects on the next connectable packet. The link formed about 30 ms after that packet, and Connected came in 3.7–4.1 s with encryption and the cached GATT.

## Shape

- `service` keeps a Python sidecar alive. `bar-widget` opens the panel. They share nothing but files under `$XDG_STATE_HOME/jmcanana.blood-pressure` and the database under `$XDG_DATA_HOME/jmcanana.blood-pressure` (an absolute XDG value, else `~/.local/state` and `~/.local/share`; `Service.qml`, `BarWidget.qml`, `Panel.qml`, `pressure/run` and the sidecar apply the same rule, and `run` looks for the venv under the data directory it is passed); both directories are `0700`, re-asserted by the sidecar. The database, status and response files are `0600`; the command file and the share image take the umask. The panel writes commands straight to a file (no process, so no command line carries a name) and waits for the sidecar's status file before the first one.
- One sidecar at a time. When the shell that started it dies (a dead shell does not kill its children; `pressure/run` passes the shell's pid), or on SIGTERM or SIGINT, the sidecar notices within about a second and cancels its work. Cleanup, such as a Bluetooth disconnect, gets 10 seconds before the process exits regardless. A lock in the state directory, released only after the radio has stopped, makes a new sidecar wait until the old one has gone. A sidecar from before this rule does not take the lock, so after upgrading check that only one is running.
- Restarts. A sidecar that exits 3 lost its scan; `Service.qml` starts a fresh one 4 s later. Any other exit backs off, 4 s doubling to 5 min, reset once a sidecar has run 60 s, so one that cannot start does not loop every 4 s for ever. `pressure/run` refuses a `python3` older than 3.11 (the sidecar needs `asyncio.TaskGroup`) with a `setup` status that names the version, which the panel's setup card shows, and exits 4. Quickshell discards a process's stderr, so `run` sends the sidecar's to `sidecar.log` in the state directory (0600; when a sidecar starts, a file over 256 kB becomes `sidecar.log.1`). When a lost scan and another failure end the sidecar together, the lost scan decides the exit code (3).
- The sidecar is the only BlueZ client. Quickshell's Bluetooth type can pair a device and cannot read Blood Pressure Measurement.
- A new monitor is not connected until the panel trusts it. The panel sees a name, a beacon class, and the last four hex digits. The full address stays in the database.
- Readings bind to a patient by cuff user-id byte. The person shown on screen is a separate choice, so looking at one patient does not claim the next packet.
- The bar never shows a number, a name, or a serial. It shows `BP`, `Sync`, or `New`. The theme urgent colour means AHA stage 2 or severe, ESC hypertension (from 140/90), any reading above the AHA crisis line (higher than 180 and/or 120, at any age), an irregular-pulse flag, or a sidecar error. AHA stage 1 and ESC elevated stay as the category word inside the panel. The colour follows the strongest stored reading, including ones not yet bound to a person. Changing who is on screen does not change it.
- The panel is for a household at home: numbers and patient names show without a toggle. Readings, names and the share image stay on this computer (in 0700 directories) and never enter the repository; tests and mockups use synthetic numbers only.
- The panel (design direction B, "Map") draws only; `pressure/view.py` computes every position, so the bands it draws are the bands it classifies with:
  - the latest reading on the systolic-by-diastolic map (nested L regions, previous ten readings, crosshairs on the latest);
  - systolic, diastolic and pulse trends on equal-height band lanes over a day-slot time axis, each with a plain comparison sentence over the last 10 readings;
  - a 24-hour dial whose spokes span each hour's lowest to highest systolic and diastolic, with rings at 80, 120, 140 and 180 mmHg;
  - severe guidance, notices, the trust card, the patient editor (name, age group, cuff user), the device strip, and "Copy image", which puts a PNG of the panel on the clipboard.
- Colours, type, spacing, and corner radius come from `Color` and `Style`. There is no private palette, so a theme change restyles the panel.

## Categories

Default is the American Heart Association table ("Understanding Blood Pressure Readings", page updated August 2025):

| Band | Rule |
|---|---|
| Normal | under 120 and under 80 |
| Elevated | 120–129 and under 80 |
| Stage 1 | 130–139 or 80–89 |
| Stage 2 | 140 or higher, or 90 or higher |
| Severe | higher than 180 and/or higher than 120 |

The ESC 2024 switch uses the higher of the two sides: non-elevated under 120 and under 70, elevated 120–139 or 70–89, hypertension 140 or higher or 90 or higher. The panel names which table is on. Neither table is a diagnosis. A reading above the AHA crisis line shows the AHA symptom list under either table and at any age: call emergency services if those symptoms are present; with none, wait five minutes and measure again, then contact a clinician if it is still that high.

Patients have an age group, "13 or older" (the default) or "under 13". The AAP 2017 guideline uses the adult cut-offs from 13; under 13 it uses percentiles for age, sex and height, which this plugin does not hold, so an under-13 patient's readings are shown without bands or a category. No age or birth date is stored.

Pulse uses the AHA usual adult resting range of 60–100 only as a label. The sentence next to it says a cuff pulse is taken during the measurement and is not a resting pulse. The irregular-pulse bit is the cuff's own flag.

Morning is 4:00–9:59 and evening is 18:00–1:59 on the cuff clock. Those are the windows the monitor itself uses for its AM and PM averages. The hour row is drawn from that clock. A morning-versus-evening sentence waits until a sync has read the cuff clock within two minutes of this computer, and then only when each side has at least four readings. "Wider" means the systolic medians differ by 10 mmHg or more. That threshold is a display rule.

## Deliberate limits

- No network, no account, no legal-name field, no date of birth.
- Vendor characteristic `11127001` is neither read nor written. `11127002` is not subscribed.
- Intermediate cuff pressure `0x2A36` is telemetry, not a stored reading.
- The Apple and company-105 bytes are not decoded beyond the classes above: `transfer`, `start`, `idle`, `aandd-other`, `generic`.
- Generic Blood Pressure adverts (service `0x1810`, no company-105 payload) can be trusted and synced. Any other company-105 payload is ignored.
- A START burst or window from a trusted cuff shows `ready` in the status. A START that follows idle beacons can merge with the stale idle tail and show as `idle` instead; that affects the display only. Only the window takes the link: company 105 starting `02` with Apple tail `a1030001c3`. The fourth byte is ignored. Discovery stops for that connect only, by address: bleak rediscovers, then connects, each stage with six seconds, so up to about 12 s. The sidecar calls `pair()` after connect; an unimplemented stack and an existing bond are not errors. The pair shares the connect's 6 s bound (`CONNECT_TIMEOUT_SECONDS`, pinned by a test), so pair the cuff once in Omarchy's Bluetooth panel before trusting it, as the README says; the plugin pairs only a trusted cuff. An untrusted cuff's repeating advert writes `seen` to the status once per sighting (and again only after another write moved the status off it), not on every advert.
- The drain subscribes to `0x2A35`, `0x2A36` and `11127003`, and sends nothing more until no record has arrived for 2 s. It then reads the battery and the cuff clock every time. Until model, firmware and feature bits are stored, it also reads those, then manufacturer and serial. That is seven reads at most, about 2.8 s, inside the cuff's hang-up delay; the first sync has the least margin. It waits for the cuff to hang up, releasing the link itself after 10 s quiet, or 8 s with no record at all. If the reads cut a backlog short, the rest stays on the cuff for the next sync.
- The scan starts only once bluetoothd answers and the adapter is powered. While waiting for a beacon, the sidecar reads the adapter every 10 s. If the adapter is powered but not discovering, the scan has ended underneath it: a bluetoothd restart or an adapter power cycle does that, and bleak 3.0.2 does not notice. The sidecar then records `scan-lost` and exits, and `Service.qml` starts a fresh one 4 s later. A scan that cannot be restarted after a sync ends the same way. Another client's discovery, such as the Bluetooth panel while it is open, hides a lost scan until that client stops.
- A cuff trusted from the window connects only on the window afterwards. A monitor trusted as generic connects only on a generic advert. A window tail without a company-105 payload, or a payload starting `03`, leaves discovery running.
- A pending sighting has its own token. Trust applies to that token. A sighting with a different address, name or beacon replaces the token; the same advert repeating keeps it. A generic Blood Pressure advert needs a separate confirm; it is not the same action as trusting this cuff.
- Binding a cuff user moves readings already stored for that monitor and user byte. The control names the monitor by its last four hex digits. Readings with no user byte have their own bind. The panel says when it has classed a START burst and sync is waiting for the window.
- Morning and evening are not compared until the cuff clock has been shown to match this computer. The hour row stays, labelled as the cuff clock.
- Every sync reads the cuff clock in the tail, after the records have stopped, and records whether it is within two minutes of this computer. Real links have read `0x2A2B` since 18 October (skew 0–1 s).

  When it is off (the cuff does not follow daylight saving, so expect this after 1 November 2026), the sidecar writes this computer's local time to `0x2A2B` straight away, before any device-information reads, because the cuff hangs up about 3 s later. It then reads the clock back. A date the cuff reports as unknown (year, month or day 0) counts as off.

  The write happens only while systemd reports this computer's clock as NTP-synchronized (`org.freedesktop.timedate1`), so an unsynchronized computer never overwrites a correct cuff. A refused or ignored write leaves the panel showing the offset and pointing to the cuff's own menu, and the next sync tries again.

  Readings stored in a sync that found the clock off keep their stamps but are marked (`time_source` `cuff-off`) and left out of the time-of-day dial and the morning and evening comparison. Backlog readings from before the clock went wrong are marked too, which errs on the side of leaving them out. A reading is stored as `cuff-unchecked`, and left out in the same way, until the clock has been read; `cuff` then means the clock was right. If the sync is cut short or the clock cannot be read, the reading stays unchecked, the panel says how many are waiting, and the next clock read from that cuff settles it. A monitor that offers no Current Time characteristic has no clock to read, so when its sync ends its stamps are taken as they are. One that offers the characteristic but never answers keeps its readings unchecked, and the panel keeps counting them.

  A clock read answers for the clock as it is then, so the sidecar also keeps, for each monitor, since when its clock is known to be right (`clock_right_since`). The first right read after a wrong one starts that time, whoever corrected the clock: this sidecar, the cuff's own menu, another device, or a daylight-saving change. A reading settled by a right read is `cuff` only if its stamp lies between that time and its arrival, give or take two minutes; otherwise it is `cuff-off`. Readings taken after a correction made elsewhere and before the next clock read are left out too. On an update from an earlier version, each monitor starts from its own clock reads in the telemetry; one whose clock was never read starts with none found wrong.

  Two cases remain, because nothing the cuff reports tells them apart. The clock went wrong and was corrected with no clock read in between. Or the clock was ahead, was corrected, and a reading from before that first arrives after the time it is stamped with. Each clock read records the cuff's own reason for its last clock change (`adjust_reason`), if it gives one, to show whether the first case could be seen.

  Version 0.1.4 and earlier stored every reading as `cuff` and marked it later. A sync cut short in between left no mark; to find one, join `reading.received_at` to the telemetry between one `connect-start` and the next for that address, and look for a sync with no `clock-read` or `clock-unknown` row. Going back to 0.1.4 makes it treat `cuff-unchecked` readings as right.
- Device detail shows manufacturer, model, battery and firmware. The full address stays in the database. A pending monitor's public name has that suffix removed.
- `keepLoaded` is set. A change to the service needs `omarchy restart shell` before the new sidecar code is the one running. Do not restart the shell as part of evaluation unless that is the point of the trial.

## Scan modes

The active scan above makes BlueZ create and update an object for every device in range, and the Omarchy shell (Quickshell 0.3.1) writes a debug line for every property change of every one into its log file, which has no size cap and lives in RAM. On the author's Omarchy desktop (the test machine below) on November 18, 2026 that was 99.7 % of the log: 8.5 M lines from 590 devices in 35 h, the cuff 0.5 %; the file grew 95–99 KB a minute in two 60 s measurements. A passive scan through BlueZ advertisement monitors matching only the cuff's packets would leave every other device alone. A passive trial on November 7 heard nothing; the likeliest cause is that the window needs both the company-105 `02` payload and the separate Apple iBeacon tail, and the trial's patterns did not match the Apple packet. Its branch is gone, so that cause is not confirmed. The quiet-only measurement below shows the deafness was not passive scanning as such: on this stack, monitors that include the Apple tail hear the window with no discovery running.

So passive scanning is proved in shadow before it is used (`pressure/shadow.py`), as a watched, opt-in trial:

- **active** (the default): the scan and the connect path as above, and nothing else.
- **shadow** (write `shadow` to `scan-mode` in the state directory, then disable and enable the plugin): four monitors beside the active scan record what a passive scan would have heard: `company` (company 105 at offset 0 of manufacturer data: the START burst and the window), `window` (company 105 then `02`: the window only; the START burst's payload starts `01`), `tail` (`a1030001c3` at offset 20 of Apple's manufacturer data: two company bytes, `02 15`, a 16-byte UUID) and `ibeacon` (any iBeacon, to tell an unheard packet from a wrong offset).
  - **One trial per measurement.** 30 minutes after the first arm the monitors are removed and `scan-mode` is set back to `active` (`shadow-ended`), so a sidecar restarted after a lost scan does not open a second trial. To run another, write `shadow` again and disable and enable the plugin just before the measurement. The box bounds what a trial can cost the log.
  - **Positive control.** BlueZ calls a monitor's `Activate` once the kernel has accepted its pattern; each writes `monitor-active`. A trial with no such rows heard nothing because nothing was listening. A refusal (`monitor-refused`) records BlueZ's error name.
  - BlueZ 5.87 calls a monitor without RSSI thresholds on every matching advert, so a trusted cuff's match is stored as a `monitor-seen` row once per monitor per 5-minute episode, and the reports are counted and written as `monitor-reports` rows when the monitors are removed. Other devices are counted, as distinct devices, in an hourly `monitor-others` row and never named.
  - The first Apple value from a trusted cuff in a run writes its length (`apple-shape`), which fixes the tail offset: a standard iBeacon value is 23 bytes.
  - The connect path is unchanged: the monitors are unregistered after the scanner stops and before every connect, and registered again after the scan resumes. Every BlueZ call is bounded at 1 s. A refusal turns them off for the run. A monitor BlueZ releases is unregistered and registered again, at a new object path, within 2 min.
  - **The scan itself is not unchanged.** While any monitor exists, the kernel turns off the controller's duplicate filter for active discovery (Linux 7.2 `hci_active_scan_sync`), and discovery restarts every 10.24 s, so within about 10 s bluetoothd sees every advert of every device in range. The test machine's adapter has no monitor offload. The shell log may therefore grow faster during the trial than without it (not measured).
  - **Sizing and the stop rule.** During the first trial, measure the log's growth (two 60 s readings of `log.qslog`) once, to size what the duplicate filter costs against the 95–99 KB a minute baseline; the box already ends each trial. Stop early only if `$XDG_RUNTIME_DIR` passes 80 % full: write `active` to `scan-mode` and disable and enable the plugin.

**The evidence that switches to passive has two parts, and both are met.** A shadow trial runs beside the active scan, which asks every device for its scan response; a passive scan never receives one. So a trial shows that the patterns match the cuff's packets, not that a passive scan would receive them.

1. **Three shadow trials** (pattern matching): for three real measurements, `monitor-active` rows for all four monitors, a `window` row and a `tail` row in the window (before that sync's `connect-start`), `apple-shape` at 23, and `connect-start` and `connect-end` rows showing the sync went as before. Met by three measurements on November 18, 2026; each trial ended itself after 30 minutes and set `scan-mode` back to `active`.
2. **One quiet-only measurement** (passive delivery): the same four monitors registered with the plugin disabled, so no client was discovering, and a `window` and a `tail` match heard from the trusted cuff. Met on November 19, 2026.

   All four monitors activated, and with `Discovering` false they heard the cuff's idle iBeacon, the START burst (41 company matches), and about 4.5 minutes later the window: window, company, tail and iBeacon matches within one second of each other. The plugin, enabled again while the window was still open, synced that reading.

   Limits: one measurement, and `Discovering` was polled every 10 s, not watched.

### Passive mode

**`passive` listens through one advertisement monitor, falls back to `active` by itself when listening fails, and leaves the sync unchanged from the connect onwards.** The shipped default stays `active` in this release (see Default below).

- **What it needs.** BlueZ's advertisement-monitor interface, which on the test machine's BlueZ 5.87 is enabled by `Experimental = true` in `/etc/bluetooth/main.conf`, a root change the plugin never makes. Without it registration fails and the first passive start falls back to active. Everything else is the system bus as this user: BlueZ, `org.freedesktop.DBus` and logind's signals, and `timedate1`, read already.
- **Choosing it.** `passive` joins `active` and `shadow` in the `scan-mode` file. The sidecar runs passive only when at least one cuff is trusted and every trusted device was trusted from the transfer window.

  Otherwise it runs active and says why in its `scan-mode` row (`{"mode": "active", "wanted": "passive", "why": …}`): `no-trusted-cuff`, `generic-monitor`, or `beacon-unknown` for a device trusted before the beacon was kept. A window sync in active mode records `transfer` for such a cuff, so the next start can listen passively.
- **The generic path stays active-only.** A generic monitor's `0x1810` UUID can sit anywhere in its UUID list, but an or-pattern matches at one fixed offset, and a passive scan never receives the scan response where such a monitor may carry its name. No generic monitor has been tested here. To add one, write `active`.
- **What it listens for.** One `AdvertisementMonitor1` with two or-patterns: company 105 at offset 0 of manufacturer data (`69 00`: the START burst, the window, and any other A&D device), and the transfer tail `a1030001c3` at offset 20 of Apple's manufacturer data. Offsets count from the first byte of the AD structure's data, which is the company id: `4c 00`, `02 15`, a 16-byte UUID, then the tail, so a 23-byte Apple value ends at byte 25. Both patterns matched in the shadow trials and the quiet-only run, and `apple-shape` was 23 each time.
- **No RSSI thresholds.** With thresholds BlueZ reports a device once per found state; without them it calls `DeviceFound` on every matching advert. The quiet-only run's monitors had none and counted 69 company and 31 tail matches in 5 s.
- **How a match becomes a sighting.** BlueZ calls `DeviceFound(path)` on every matching advert. The sidecar then reads that device's `Device1` properties (`Address`, `Name`, `ManufacturerData`, `UUIDs`) on the bus connection it keeps for its life, at most one read in flight per device. A read that fails, because the object went away, say, is a missed advert, not a reason to stop. It passes them to the same classifier and decisions as the active scan (`beacon_class`, `should_connect`, `should_drain`, trust and `seen`).

  BlueZ keeps the last value per company on a paired device, so a read during the window returns the `02` payload and the Apple tail together, as the active scan's callback does. The quiet-only run read lengths 23 (Apple) and 6 (company 105) this way.
  - This is the path the November 19 run proved. bleak's passive scanner would deliver the same `Device1` changes through its own callback, but bleak's monitor only logs `Release` at debug level, and November 7's deaf trial ran on that scanner with patterns that are now lost.
- **Untrusted devices.** Another A&D cuff matches the company pattern and shows the trust card as today. Other monitors are not heard.
- **The connect path is unchanged.** On the window the sidecar unregisters the monitor, then connects with an address string, so bleak rediscovers the cuff with a short active scan (up to 6 s) and connects, as today. That rediscovery briefly creates objects for neighbours, which the shell logs; bounded and accepted.

  Whatever the connect's outcome (synced, timed out, failed), it registers the monitor again, and an unregistered monitor found outside a connect is a loss. That last rule checks the sidecar's own registration, not BlueZ's; a monitor BlueZ drops is caught by the signals below or by the missed window. An error around the connect (not in it) ends the run as a counted `scan-lost` (`sync-error`).
- **The monitor must be activated.** BlueZ calls `Activate` once the kernel has taken the monitor (within 0.1 s in the quiet-only run). A monitor not activated within 5 s of registering counts as refused.
- **Scan loss in passive mode.** `Discovering` stays false under a monitor, so that rule applies only in active mode. Passive treats these as a loss (telemetry `scan-lost` with `mode` and `reason`, exit 3, restart in 4 s):
  - bluetoothd's bus name changes owner (a restart drops every monitor, and neither bleak nor BlueZ re-registers);
  - the adapter's `Powered` goes false then true (whether bluetoothd restores a monitor after power-on is not known);
  - BlueZ calls the monitor's `Release` (see the fallback below for when that is a loss and when a fallback);
  - the computer resumes from sleep (logind's `PrepareForSleep` false): a controller reset on resume may leave `Powered` true and call no `Release`, and whether bluetoothd puts the monitor back is not known;
  - the adapter's object leaves the bus while bluetoothd stays up (a controller that re-enumerates, a USB adapter back under a new index). A fresh sidecar chooses the adapter again. A failed or slow read alone is not a loss: only an adapter missing from BlueZ's object list counts.

  Signals drive all four, on one system-bus connection kept for the sidecar's life. A 10 s poll of `Powered` and of `org.bluez`'s owner stays as the backstop for a missed signal.
- **Automatic fallback to active.** The sidecar writes `active` to `scan-mode` (0600, atomic), records `scan-mode-fallback {"reason": …}`, and exits 3, when:
  - `RegisterMonitor` is refused or times out (no `Experimental = true`, or an older stack), or the monitor is not activated;
  - a third passive `scan-lost` falls within ten minutes (counted from telemetry at start, so it survives restarts);
  - BlueZ calls `Release` and no owner change or power cycle is seen within 20 s on either side of it. On a power-off bluetoothd releases its monitors before `Powered` changes, and a power-off missed as a signal is stamped only by the next 10 s poll, so the sidecar holds a `Release` for 20 s before it decides;
  - a second window in a row is missed. A miss (`window-missed`) is a trusted cuff's START burst with no window within 10 minutes; `connect-start` ends a run of misses. One miss can be a measurement abandoned after START, and a fallback is one-way, so one miss only records. The missed reading stays on the cuff and syncs at a later measurement.

    The missed window is the only catch for a deaf monitor that nothing releases: a cuff whose packets stop matching, or a monitor the kernel dropped without a signal. A 6 s active check at the miss cannot confirm it, because the window closes about 60 s after it opens, long before 10 minutes. The count has no time limit: two abandoned measurements days apart, with no sync between them, also switch to active.
- **Rollback.** Write `active` to `scan-mode`, then disable and enable the plugin. No database or state file depends on the mode.
- **What the panel shows.** `status.json` gains `scan` (`active`, `passive` or `shadow`). The device strip names it: "Full scan", "Quiet listening" or "Shadow trial".
- **What passive must achieve.** Its purpose is the shell log. Measure BlueZ property-change lines per minute in the shell's log (`quickshell log -r "*.debug=true"`, category `quickshell.dbus.properties`), counted rather than sized, because window-title churn also grows the file. Take one hour in passive and one in active at the same hour of day. Passive passes at 10 % of active's rate or less; on November 18 active ran 11–14 thousand lines a minute. Count the objects each sync's 6 s rediscovery creates as a second figure.
- **Default.** `active` stays the shipped default for this release; passive is opt-in. The evidence is one quiet-only measurement on one adapter and one BlueZ, and the first passive syncs have not run end to end. A user without `Experimental = true` gains nothing from passive. A later release can make `passive` the default after five passive measurements sync with no `window-missed` or fallback, and the log measure passes.

### Choosing the adapter (both modes)

At every start the sidecar reads BlueZ's object tree and chooses the first adapter, in path order, whose `Roles` include `central` and whose `Powered` is true. With none, it waits and reads again every 10 s. It passes that adapter by name to the scanner, the client, the monitor and the watchdog, so all four use the same one. bleak alone would take the first powered central adapter in an unordered set, and the watchdog read `hci0` only.

### Event-driven scan loss (both modes)

The watchdog keeps one system-bus connection for the sidecar's life and listens to `PropertiesChanged` on the chosen adapter, `NameOwnerChanged` for `org.bluez`, and logind's `PrepareForSleep`. A signal wakes the loop at once; the loop then reads the adapter's properties afresh and applies the rule for the mode, so the sidecar's own scanner stop around a connect is never mistaken for a loss. In active mode a change of `org.bluez` owner, a power cycle and a resume from sleep are losses too. The 10 s poll stays.

### What this release changes in the active scan

Active stays the default, and the scan itself is unchanged. What changes around it, with what covers each (tests in `tests/test_passive.py` unless named; the live check is the one that shows it on the test machine):

| Change | Before | Test | Live check |
|--|--|--|--|
| The adapter is chosen by path order, `central` role and `Powered`, and given to the scanner and the client | the watchdog read `hci0`; bleak chose for the scan and the connect | `AdapterTests` (order, roles, the name reaching scanner, client and watchdog) | the first start writes `adapter {"name": "hci0"}`, and the next sync ends `ok` |
| bluetoothd's owner changing restarts the sidecar on the signal | `Discovering` false at the next 10 s poll | `test_active_mode_restarts_on_a_signalled_owner_change_at_once`, `WatchdogRuleTests.test_owner_rules` | `systemctl restart bluetooth` (as root): one `scan-lost` `bluetoothd-restarted` within seconds, then scanning |
| A resume from sleep restarts it | nothing; a resume that kept `Discovering` true went unseen | `WatchdogRuleTests.test_a_resume_from_sleep_is_a_loss`, `SystemBusTests` | suspend and resume the test machine: one `scan-lost` `resumed-from-sleep`, then the next measurement syncs |
| An adapter object that leaves the bus restarts it | read as "not a loss yet", for ever | `test_an_adapter_gone_…`; `test_pressure.WatchdogTests.test_an_adapter_that_left_the_bus_is_a_loss` | none safe on the test machine's internal adapter; unit tests only |
| A power cycle restarts it as `adapter-power-cycle` | the same restart, as `Discovering` false after power-on | `WatchdogRuleTests.test_a_power_cycle_seen_by_signal_or_by_poll` | Bluetooth off and on in Omarchy's panel: one `scan-lost` `adapter-power-cycle`, then scanning |
| The loss check runs on every wake, from a fresh read; the scan's own stop and start around a connect are not a loss | the check ran only on the 10 s timeout | `OwnStopTests` | every normal sync: `connect-end` `ok` and no `scan-lost` after it |
| The panel re-sends an unanswered command; the sidecar runs a change once (all modes) | the guard dropped it after 4 s | `CommandOnceTests`, `CrashTests`, `PanelChannelTests` | rename a patient while the plugin is disabled, then enable it: the rename lands once |
| A window sync records `transfer` for a cuff trusted without a beacon | left empty | `ConnectPathTests.test_a_good_sync_…` | after one sync, writing `passive` gives a `scan-mode` row without `beacon-unknown` |

## The command channel

The panel writes one command at a time to `command.json` and waits for `response.json` with the same id. If no response arrives in 4 s (a sidecar restarting, say), the panel does not drop the command and send the next, which could overwrite the first while it was still unread. Instead:

- **The panel re-sends the same command, with the same id,** until its response arrives. The command waiting for a response is held apart from the queue, and the guard puts it back at the head of the queue to send it again: after 4 s, then 8, 16 and 32 s, so a restarting sidecar (4 s, longer when it backs off) is not met by a rewrite at every start. Nothing behind it goes out first, so a command is never overwritten by a different one. One file is enough for that, with one command in flight.
- **The sidecar runs each change once, even if it dies part way.** A change and the record that it ran are saved by one SQLite commit, so a restart finds both or neither. `tests/test_crash.py` kills the command loop before every statement, commit, rename, file removal and response, starts it again, sends the command again, and compares the database with an uninterrupted run's.

  It records each change's id and outcome (`ok` and the error) in the database (`command_done`, the last 64). A change that fails is undone whole and its failure recorded, unless the database itself failed (full or locked): then nothing is recorded, and sending the command again tries again. Version 0.1.4 kept the record in a file, `commands.done`; the sidecar moves it into the database at its first start and deletes it. One case cannot be told apart: if 0.1.4 died between a change and its record, and was updated before it started again, that one change runs a second time. A repeated change (`add_patient`, `rename_patient`, `bind`, `trust`, `dismiss_seen`, `set_under_13`, `set_active`, `guideline`) answers its recorded outcome with `"repeated": true` and does not run; the panel then asks for a fresh summary, as after any change. A repeated read (`summary`, `patients`, `seen`, `telemetry`) runs again.
