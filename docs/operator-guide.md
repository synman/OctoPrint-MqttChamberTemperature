# Operator Guide

How to set up, configure, run and troubleshoot MQTT Chamber Temperature. For installing the plugin see the [README](../README.md). For maintainers: [local verification SOP](local-verification-sop.md) and [release runbook](releasing.md).

Source of truth for everything below: `octoprint_mqttchambertemperature/__init__.py` (behavior and setting defaults) and `octoprint_mqttchambertemperature/templates/mqttchambertemperature_settings.jinja2` (settings page). Update this guide when either changes.

## What the plugin does

- Subscribes to an MQTT topic and shows its value as OctoPrint's **chamber** temperature.
- Optionally controls an enclosure heater from `M141 S<n>`, in one of two ways: it switches the heater on and off itself, or it sends the target to a thermostat that does the regulating. With heater control on, `M141` is not sent to the printer.
- Optionally turns the heater off when a print ends.
- Optionally adds other readings, such as humidity or ambient temperature, to OctoPrint's temperature data.
- Optionally controls an exhaust fan from `M106` and `M107` for one fan index, and can keep it running for a while after a print.

The plugin is not a safety device. Keep the limits and cutoffs in the heater, the plug or the thermostat.

The plugin does not talk to the broker itself. It uses the [MQTT plugin](https://plugins.octoprint.org/plugins/mqtt/), which must be installed and connected.

## Prerequisites

1. The MQTT plugin is installed and connected to your broker. Without it, the plugin shows "MQTT Plugin does not appear to be installed" and does nothing.
2. **Heated Chamber is enabled in the printer profile** (Settings → Printer Profiles → edit → Heated Chamber). Without it OctoPrint does not display chamber temperatures, and it drops every `M141` before this plugin sees it. After changing the profile, **disconnect and reconnect the printer**: the connection reads the profile when it connects.
3. Something publishes the chamber temperature to MQTT, for example an ESP8266/ESP32 sensor or a Home Assistant automation.
4. For Switch heater control: something switches the heater from an MQTT topic and reports its state on another, for example a smart plug bridged through Home Assistant.

## Settings reference

All settings live under Settings → MQTT Chamber Temperature. Saving re-subscribes to the topics immediately.

### Temperature Monitoring

| Setting | Key | Default | What it does |
|---|---|---|---|
| Subscribed Topic | `mqttTempTopic` | empty | Topic that carries the chamber temperature. Empty disables monitoring. |
| Convert from Fahrenheit | `convertFromFahrenheit` | off | Converts the received value from °F to °C. |

### Parsing

| Setting | Key | Default | What it does |
|---|---|---|---|
| Parse from JSON | `parseJson` | off | Treat the payload as JSON instead of a bare number. |
| JSONPATH | `jsonPath` | empty | JSONPath expression selecting the temperature, for example `$.temperature`. The first match is used. |

### Temperature Control

**Heater Control** (`heaterMode`, default `off`) picks what `M141` does:

| Choice | Stored as | What it does |
|---|---|---|
| Off | `off` | The plugin leaves `M141` alone. It goes to the printer. |
| Switch heater on/off | `switch` | The plugin publishes ON and OFF and keeps the chamber near the target. |
| Send target to a thermostat | `thermostat` | The plugin publishes the target number. The thermostat does the rest. |

Versions before 0.1.0 had a **Control Temperature** checkbox. An upgrade turns a ticked box into Switch, which publishes the same values as before, and an empty box into Off.

**Turn Heater Off When Print Ends** (`heaterOffOnPrintEnd`, default off) shows for Switch and Thermostat. It sets the target to 0 and turns the heater off when a print finishes, fails or is cancelled.

#### Switch settings

| Setting | Key | Default | What it does |
|---|---|---|---|
| Current State Topic | `mqttStateTopic` | empty | Topic the heater reports its state on. Required for automatic over-temperature shutoff (see below). |
| Requested State Topic | `mqttRequestedStateTopic` | empty | Topic the plugin publishes ON/OFF requests to. Required for any heater control. |
| State ON Value | `stateOnValue` | `on` | Payload meaning "on", both received and published. |
| State OFF Value | `stateOffValue` | `off` | Payload meaning "off", published. |
| One Shot Heating | `oneShotHeating` | off | Heat once to the target, then set the target to 0. No cycling. |
| Temperature Hysteresis | `heaterHysteresis` | `1.0` | Degrees below the target before the heater is turned back on. Hidden when One Shot Heating is on. |

#### Thermostat settings

| Setting | Key | Default | What it does |
|---|---|---|---|
| Target Topic | `mqttTargetTopic` | empty | Topic the target number is published to. Required. |
| Send whole numbers | `targetWholeNumbers` | on | Rounds the target, so `M141 S40.6` sends `41`. Off sends one decimal. |
| Thermostat uses Fahrenheit | `targetFahrenheit` | off | Sends the target, and reads it back, in °F. `M141 S0` still sends `0`, meaning off. |
| Target Read-back Topic | `targetReadTopic` | empty | Optional. Topic the thermostat reports its target on. OctoPrint then shows that value. |
| Read-back JSONPATH | `targetReadField` | empty | Optional. Where the target is in a JSON payload. Empty means a plain number. |

### Exhaust Fan

| Setting | Key | Default | What it does |
|---|---|---|---|
| Control an exhaust fan | `fanEnabled` | off | Enables fan control. It also needs a Set Topic. |
| Fan Index (P) | `fanIndex` | `1` | `M106` and `M107` with this `P` go to MQTT instead of the printer. Pick an index your printer does not use. |
| Set Topic | `fanSetTopic` | empty | Topic the fan command is published to. |
| Payload Style | `fanPayload` | `percent` | `percent` sends `0` to `100`. `onoff` sends the ON or OFF value. |
| Fan ON / OFF Value | `fanOnValue`, `fanOffValue` | `on`, `off` | Payloads for the on/off style. Also recognized on the state topic in both styles. |
| State Topic | `fanStateTopic` | empty | Optional. Topic the fan reports on. Needed to see the fan in the temperature data. |
| State JSONPATH | `fanStateField` | empty | Optional. Where the state is in a JSON payload. |
| Run-on minutes after print end | `fanRunOnMinutes` | `0` | How long the fan runs after a print ends. `0` turns run-on off. Blank or not a number counts as `0`; more than 1440 (24 hours) counts as 1440. |
| Run-on percent | `fanRunOnPercent` | `100` | Fan speed during the run-on. |

### Extra Readings

| Setting | Key | Default | What it does |
|---|---|---|---|
| The table | `readings` | empty | One row per reading: Key, Label, Topic, JSONPath and Fahrenheit. |
| Drop a reading after N seconds without a message | `readingMaxAge` | `300` | Older readings are left out, so a dead sensor shows a gap. Applies to the fan state too. |

A key starts with a letter and holds only letters, digits and `_`. `T`, `T0` and so on, `B`, `C`, `exhaust`, `tool`, `tool` followed by digits, `bed`, `chamber` and `time` are reserved, in any case. A row with a bad key, a repeated key or no topic is skipped, and the plugin log says why.

A reading that is left out, removed, or whose topic, JSONPath or Fahrenheit flag you change drops its old value at once. OctoPrint then stops showing it: the plugin removes a reading or the fan from the temperature data once it is left out, so it does not repeat its last value.

## MQTT topic contract

| Topic | Direction | Payload |
|---|---|---|
| Subscribed Topic | broker → plugin | A number such as `23.4`, or JSON when Parse from JSON is on. |
| Current State Topic | broker → plugin | The heater's current state. Compared exactly to State ON Value. |
| Requested State Topic | plugin → broker | State ON Value or State OFF Value. |
| Target Topic | plugin → broker | The target number. `0` means off. |
| Target Read-back Topic | broker → plugin | A number, or JSON with a JSONPath. |
| Fan Set Topic | plugin → broker | `0` to `100`, or the fan ON or OFF value. |
| Fan State Topic | broker → plugin | A percentage, the ON or OFF value, or JSON `true` or `false`. |
| A reading's topic | broker → plugin | A number, or JSON with a JSONPath. Several readings can share one topic. |

The plugin publishes nothing at startup, at shutdown or when you save settings, and never sets the retain flag. Commands go out at QoS 1, so the MQTT client sends again one the broker did not acknowledge after a reconnect. A command sent while the MQTT plugin knows it is disconnected is kept and retried every 5 seconds. A publish that raises, for example on a bad topic, is logged once with its error and is not kept. Nothing can guarantee delivery to a device that is itself offline. In one rare case, a reconnect that lands in the same instant as a retry, an older unacknowledged command can arrive after a newer one. Only the newest command for each topic is kept, so an older value is never sent after a newer one. A kept command is sent only while your settings still mean it. If you change the heater mode or the heater topic, a kept heater command for the old topic is replaced by that topic's off value, and the heater target goes to 0. If you move the fan topic or turn the fan off, a kept fan command for the old topic is replaced by its off value. Saving publishes nothing itself, and a save that changes neither keeps everything. Shutdown drops whatever is still kept. A payload that is not a usable number, such as `nan` from a failed sensor, is logged and the last good value stays.

## How heater control behaves

If the heater cannot be commanded (the MQTT plugin is missing, the target topic or requested state topic is empty, or OctoPrint is shutting down), `M141` goes to the printer as it did before the plugin, and the plugin publishes nothing.

### Switch

- `M141 S40` (from the temperature controls, a preset, or G-code) sets the target to 40 and publishes ON. `M141 S0` sets it to 0 and publishes OFF.
- On each temperature message, if the chamber is above the target and the heater reports ON, the plugin turns it off. With One Shot Heating, it does this by setting the target to 0. This needs Current State Topic: until the heater has reported ON there, the plugin never turns it off for being over temperature. `M141 S0` still turns it off.
- Without One Shot Heating, if the chamber drops below target minus hysteresis and the heater is not ON, the plugin publishes ON.

### Thermostat

- `M141 S55` publishes `55` to the Target Topic, and `M141 S0` publishes `0`. Temperature messages never make the plugin publish anything.
- With a read-back topic set, OctoPrint shows only the target the thermostat reports. If the thermostat caps 55 at 48, you see 48. The plugin still remembers the target it asked for, and a print end turns the heater off when either one is above 0.
- Without a read-back topic, OctoPrint shows the target you last set.
- There is no maximum in the plugin. The thermostat owns its limits.

### When a print ends

- With **Turn Heater Off When Print Ends** on, a finished, failed or cancelled print sets the target to 0 and publishes OFF, or `0` in thermostat mode. A **paused** print keeps the heater running, because it expects a warm chamber on resume. A cancel fires both "cancelled" and "failed" events. OctoPrint sends the "failed" one late, and the plugin ignores it, so the cancel acts once. A failure for any other reason still counts.

### No-code alternative for print end

Without the setting, you can add `M141 S0` to Settings → GCODE Scripts → *After print job completes*. OctoPrint sends it at the end of every completed print, and the plugin turns the heater off. It runs only for completed prints, not failed or cancelled ones; the setting covers all three.

### Chamber temperature presets

OctoPrint's temperature profiles (Settings → Temperatures) already have a Chamber column. It appears once Heated Chamber is enabled in the printer profile.

## How the exhaust fan behaves

- With index 3 chosen, `M106 P3 S255` publishes `100`, `M106 P3 S128` publishes `50` and `M107 P3` publishes `0`. A fan command with another `P`, or none, goes to the printer as usual.
- The `exhaust` value in the temperature data is what the State Topic reports. The plugin never shows the speed it asked for as if it were real.
- **Run-on:** when a print finishes, fails or is cancelled, the fan goes to the run-on percent, then off after the set minutes. Starting a new print ends the run-on and turns the fan off. Sending your own fan command, by G-code or from another plugin, cancels the run-on and your command stands. If the fan topic changed since the run-on started, the run-on's off goes to its own topic first.
- If OctoPrint shuts down or restarts during a run-on, the off is not sent and the fan keeps running until something turns it off. After shutdown the plugin sends nothing, drops the commands it was keeping for delivery, and refuses helper calls.
- The plugin does not stop the fan and the heater from running together.

## Seeing humidity and other readings

OctoPrint's built-in temperature graph ignores extra readings. The [PlotlyTempGraph](https://plugins.octoprint.org/plugins/plotlytempgraph/) plugin draws them without any setup. To give one a name and its own panel, add an entry in that plugin's settings with the identifier `<key> actual`, such as `humidity actual`, and tick its sub plot option.

Readings reach OctoPrint only while a printer is connected and reporting temperatures.

## Logs

The plugin writes to its own log file, `plugin_mqttchambertemperature.log`, in OctoPrint's logs folder (Settings → Logs). It is rotated at 5 MB and keeps 3 rotated files, so it takes 20 MB at most. A rotated file not written to for 30 days is removed when OctoPrint starts. Its lines do not appear in `octoprint.log`. The default level is INFO. To change it, open Settings → Logging and set `octoprint.plugins.mqttchambertemperature` to DEBUG; it takes effect at once, needs no restart and is kept across restarts.

At INFO the log names what the plugin does by itself:

- `print ended [<event>], turning chamber heater off`
- `print ended, exhaust fan runs on at <percent>% for <minutes> minutes`, then `exhaust fan run-on ended, sending the off`
- `shutting down, exhaust fan run-on cancelled and nothing sent`

A command still waiting for the broker when OctoPrint stops is lost. The log then warns `shutting down, commands never delivered are dropped`, with each topic and its payload. If the heater's off is among them, switch the heater off yourself.

At DEBUG it also names every MQTT message received, every command sent, every retry, and each API or helper command with its answer.

## Troubleshooting

If no chamber temperature appears, check in this order:

1. Heated Chamber is enabled in the printer profile, and the printer was reconnected after enabling it.
2. The MQTT plugin is connected: `octoprint.log` shows `Connected to mqtt broker`, and no "MQTT Plugin does not appear to be installed" notice appears.
3. Subscribed Topic is set and matches the topic your sensor publishes to.
4. Something is publishing: watch the topic with an MQTT client such as MQTT Explorer or `mosquitto_sub -v -t '<topic>'`.
5. The payload is a bare number, or Parse from JSON is on with a JSONPath that matches. JSONPath errors are logged in `plugin_mqttchambertemperature.log`.

| Symptom | Likely cause | What to do |
|---|---|---|
| No chamber temperature in the UI | Heated Chamber off in the printer profile | Enable it, then reconnect the printer. |
| `octoprint.log` shows `Not sending "M141 S…", printer profile has no heated chamber` | Same as above | Same as above. |
| Notice "MQTT Plugin does not appear to be installed" | MQTT plugin missing or not loaded | Install it and restart OctoPrint. |
| Notice "Unable to subscribe to [topic]" | Topic rejected by the MQTT plugin | Check the topic name in your broker, for example with MQTT Explorer's copy button. |
| Temperature never updates | Wrong topic, or payload not a number | Turn on Parse from JSON with a JSONPath, or publish a bare number. |
| Heater Control is Thermostat and nothing is published | Target Topic is empty | Set it. The plugin log says `no target topic is set`. |
| The shown target jumps back after you set it | The thermostat reported a different target | Check the thermostat's own limits, and the Read-back topic and JSONPATH. |
| A reading is missing | No recent message, a skipped row, or no printer connected | Check the topic with an MQTT client, then the plugin log for `skipping extra reading`. |
| `M106` still drives the printer's fan | No `P` in the command, or a different index | Use `M106 P<index>` with the index from the settings. |
| Heater turns back on after you set it off | OFF was published but the target stayed above 0 | Turn heaters off with `M141 S0` or the temperature controls, not by publishing OFF yourself. |

## OctoPrint 2.0

Tested on OctoPrint 2.0.3 with its virtual printer and the bundled serial connector, alongside 1.11.8. The test suite passes on both. On 2.0.3 these all worked: the settings upgrade from before 0.1.0, Switch control with pause handling and the print-end shutoff, Thermostat mode with a read-back, extra readings, the exhaust fan with run-on, the API, the settings page, and delivery of kept commands after a broker outage. Not yet tested: 2.1, and real hardware on 2.0. Notes:

- Installing from the release zip, which is what Software Update does, works on 2.0. A development install with `pip install -e .` fails on 2.0. See the [local verification SOP](local-verification-sop.md) for the workaround.
- OctoPrint 2.0 logs a warning at startup that this plugin's templates are not autoescaped. It does not affect function on 2.0. OctoPrint 2.1.0 will enforce autoescaping, so the settings page needs a review before 2.1.
- Printers that use a non-serial connector in 2.0 have not been tested. The `M141` and `M106` hooks may not fire there.
