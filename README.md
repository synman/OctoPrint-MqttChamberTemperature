[![Usage Statistics](https://github.com/synman/OctoPluginStats/actions/workflows/get-data.yaml/badge.svg)](https://synman.github.io/OctoPluginStats/#mqttchambertemperatureContainer)
# MQTT Chamber Temperature Plugin for Octoprint

Shows an enclosure ("chamber") temperature in OctoPrint from an MQTT topic, and can drive an enclosure heater and an exhaust fan over MQTT.

* Requires the [MQTT](https://plugins.octoprint.org/plugins/mqtt/) Plugin to be installed and configured
* Subscribed topic configurable via Plugin Settings
* Enable heated chamber in the print profile
* ![image](https://github.com/user-attachments/assets/fa2fa3de-dc2d-44c5-bfde-926c15a78a20)
* Can convert retrieved temperature to Celsius if provided in Fahrenheit
* Can read the temperature from a JSON payload using a JSONPath expression
* Control an enclosure heater over MQTT, by switching it on and off or by sending the target to a thermostat such as Home Assistant's
* Show humidity, ambient temperature and other MQTT readings next to the chamber temperature
* Control an exhaust fan with `M106` and `M107`, with an optional run-on after a print
* Helpers and an API for other plugins and scripts
* Optionally turn the heater off when a print ends (done, failed or cancelled) — enable "Turn Heater Off When Print Ends" under Temperature Control
* Chamber temperature presets appear in OctoPrint's temperature profiles once heated chamber is enabled in the printer profile

## Installation

Install from OctoPrint's Plugin Manager (search for "MQTT Chamber Temperature"), or with this URL in Plugin Manager → Get More → from URL:

```
https://github.com/synman/OctoPrint-MqttChamberTemperature/archive/main.zip
```

Restart OctoPrint after installing. Updates arrive through OctoPrint's Software Update, from the Stable channel or, if you opt in, the Release Candidate channel.

## Dependencies

Always needed:

* OctoPrint, the host this plugin runs in. The plugin never installs OctoPrint itself.
* The [MQTT plugin](https://plugins.octoprint.org/plugins/mqtt/) and an MQTT broker it can reach. Install the plugin yourself; this one does not pull it in.
* `flask` and `jsonpath_ng`, named in `setup.py`. OctoPrint already installs `flask`, which the API answers use. `jsonpath_ng` reads a value out of a JSON payload and is installed with this plugin.

Only to run the tests: `pytest` and the other packages in `requirements-dev.txt`.

## Quick start

1. Install and configure the [MQTT plugin](https://plugins.octoprint.org/plugins/mqtt/) so it connects to your broker.
2. Enable **Heated Chamber** in your printer profile, then disconnect and reconnect the printer.
3. In Settings → MQTT Chamber Temperature, set **Subscribed Topic** to the topic your sensor publishes to.
4. Optional: pick a **Heater Control** mode. *Switch heater on/off* needs the state topics and ON/OFF values your heater uses. *Send target to a thermostat* needs the topic your thermostat takes its target from.

Full settings reference, heater behavior and troubleshooting: [Operator Guide](docs/operator-guide.md).

## Log

The plugin writes its own file, `plugin_mqttchambertemperature.log`, in OctoPrint's logs folder. The file is rotated at 5 MB and 3 rotated files are kept, so the log takes 20 MB at most. A rotated file not written to for 30 days is removed when OctoPrint starts. To see every message and command, set `octoprint.plugins.mqttchambertemperature` to DEBUG under Settings → Logging. It takes effect at once.

## Screenshots

<img width="430" alt="Screenshot 2024-01-02 at 3 33 09 AM" src="https://github.com/synman/OctoPrint-MqttChamberTemperature/assets/1299716/f483b6dc-27bd-4d91-a873-d530db5e4fd8">
 
<img width="986" alt="Screenshot 2024-01-02 at 3 32 49 AM" src="https://github.com/synman/OctoPrint-MqttChamberTemperature/assets/1299716/1d2d5f69-cae6-4d78-824b-feabee421490">

<img width="967" alt="Screenshot 2024-01-05 at 10 24 33 AM" src="https://github.com/synman/OctoPrint-MqttChamberTemperature/assets/1299716/420e3b8d-e6a8-4c6a-a408-a9aec3a13c12">

## Temperature Sensor Ideas

* ESP8266/ESP32 BME280 - https://github.com/synman/BME280
* ESP8266/ESP32 SHT30 & LCD - https://github.com/synman/SHT-Sensor

## Heater and Power Plug Reference

The easiest way to manage temperature control is by use of a [miniature heater](https://www.amazon.com/dp/B07573FKSG) connected to a Home Assistant integrated power plug such as the [TP-LINK HS103](https://www.tp-link.com/us/home-networking/smart-plug/hs103/).  Creating automations for managing the requested and actual power state values via MQTT is then fairly trivial.

## Humidity and other readings

A reading is any other number your sensor publishes over MQTT, such as humidity or ambient temperature. Each reading has a key, a label, an MQTT topic, an optional JSONPath (empty means the payload is a plain number) and a Fahrenheit checkbox. Readings are passed to OctoPrint's temperature data under their key.

Example: a BME280 sensor publishing `{"humidity": 45.5, "temperature": 21.3}` to `sensor/bme280` needs two readings:

* key `humidity`, topic `sensor/bme280`, JSONPath `$.humidity`
* key `ambient`, topic `sensor/bme280`, JSONPath `$.temperature`

OctoPrint's built-in temperature graph ignores readings. The [PlotlyTempGraph](https://plugins.octoprint.org/plugins/plotlytempgraph/) plugin draws them. To name one or give it its own panel, use the entry `<key> actual` (for example `humidity actual`) in that plugin's settings, and turn on its sub plot option.

A reading is dropped after the "Drop a reading after N seconds without a message" value (default 300) passes with no message. Readings only update while the printer is connected and reporting temperatures.

## For other plugins and scripts

The plugin publishes three helpers. They run the same code as the G-code path (`M141` and `M106`) and return plain values.

* `state()` returns a JSON-safe dict with `chamber` (`actual`, `target`, `age`), `heater` (`mode`, `state`, `commanded`, `undelivered`), `readings` (per key: `label`, `value`, `age`, `fresh`) and `fan` (`enabled`, `percent`, `commanded`, `age`, `undelivered`). Ages are seconds since the last message, or `None` when none arrived. `fan.percent` is `None` when its reading is older than the max age. `chamber.target` is what OctoPrint shows; `heater.commanded` is the target the plugin last asked for, and `None` in mode off. `undelivered` is `True` when a command for the current heater or fan topic is waiting for the broker.
* `set_target(target)` returns `True` when the command was accepted: sent now, or kept for delivery when the broker is down. It returns `False`, and changes nothing, when the heater mode is off, the MQTT plugin is missing, the plugin is shutting down, or the target topic (thermostat) or requested state topic (switch) is empty. Text that is not a number, NaN, infinity, a number too large to read, or a JSON boolean raises `ValueError`.
* `set_fan(percent)` returns `True` when the command was accepted: sent now, or kept for delivery when the broker is down. It returns `False`, and changes nothing, when the exhaust fan is not enabled, the MQTT plugin is missing or the plugin is shutting down. Text that is not a number, NaN, infinity, a number too large to read, or a JSON boolean raises `ValueError`.

```python
helpers = self._plugin_manager.get_helpers("mqttchambertemperature", "state", "set_target", "set_fan")
if helpers:
    state = helpers["state"]()
    print(state["chamber"]["actual"], state["fan"]["percent"])
    helpers["set_target"](45)   # False when the heater mode is off
    helpers["set_fan"](60)      # False when the exhaust fan is not enabled
```

A command the MQTT client rejects outright, such as one for a malformed topic, is logged and dropped, and the helper still returns `True`.

The same operations are available over the API at `/api/plugin/mqttchambertemperature`. A `GET` returns the state. A `POST` with `command` set to `set_target` (field `target`) or `set_fan` (field `percent`) runs the command and returns the state. The POST needs the OctoPrint Control permission, and it answers 400 for a bad value, 409 with a reason when the command is refused, and 403 without the permission.

```
curl -s -H "X-Api-Key: <api-key>" http://<octoprint-host>/api/plugin/mqttchambertemperature
curl -s -X POST -H "X-Api-Key: <api-key>" -H "Content-Type: application/json" \
  -d '{"command":"set_target","target":45}' http://<octoprint-host>/api/plugin/mqttchambertemperature
```

## Project structure

| Path | What it is |
|---|---|
| `octoprint_mqttchambertemperature/__init__.py` | The plugin: settings, MQTT handling, heater control, OctoPrint hooks |
| `octoprint_mqttchambertemperature/templates/mqttchambertemperature_settings.jinja2` | Settings page |
| `octoprint_mqttchambertemperature/static/js/mqttchambertemperature_settings.js` | Settings page view model and notifications |
| `setup.py` | Packaging; `plugin_version` is the release version |
| `tests/` | Test suite; see `requirements-dev.txt` |
| `docs/` | Operator guide, verification SOP, release runbook, [rig proof for 0.1.0rc1](docs/verification-0.1.0-rig.md) |

## Contributing

Pull requests are welcome. Run the tests with `python -m pytest tests -q`, using a Python that can import OctoPrint, and describe what else you tested. Maintainers verify changes with the [local verification SOP](docs/local-verification-sop.md) and publish with the [release runbook](docs/releasing.md).
