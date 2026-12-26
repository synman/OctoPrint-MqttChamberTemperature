# Rig Verification: 0.1.0rc1 on a Virtual Printer

Run on 2026-12-25 at 20:16 EST with the plugin installed from the `0.1.0rc1` release archive. All 5 installed package files matched the tag, commit `b2ec9ca74491e38ee065418f525445ae5126a58e`.

All five checks passed. The work also found one startup fault in 0.1.0rc1, fixed in 0.1.0rc2 and described [below](#fault-found-a-command-in-the-first-second-was-lost).

## Versions

| Part | Version |
|---|---|
| OctoPrint | 2.0.3 |
| OctoPrint-MQTT | 0.8.20, from `master` at `58065e4514c16b61cdd13220a1534bb4e0adaf78` |
| PlotlyTempGraph | 0.1.9 |
| Python | 3.12.1 |
| mosquitto | 2.1.4 |

## What this does not prove

- No real heater, fan or printer was used, only OctoPrint's bundled virtual printer and a local broker.
- Only the bundled serial connector was used, not another OctoPrint 2.0 connector.

## Results

The heater was in thermostat mode with `heaterOffOnPrintEnd` on and the fan on index 3.

| Check | Sent | Came back | Result |
|---|---|---|---|
| Thermostat | `M141 S55` | `test/chamber/target 55` once, and nothing on `test/chamber/set` in the whole run | pass |
| Humidity | `{"humidity":45.5}` on `test/bme` | `/api/printer` lists `humidity` at 45.5, and the graph draws it on the sub plot | pass |
| Fan command | `M106 P3 S255` | `test/fan/set 100` | pass |
| Fan read-back | `{"pct":40}` on `test/fan/state` | `/api/printer` lists `exhaust` at 40.0. Before the message it listed none, though the fan had been sent 100 | pass |
| Failed print | `M141 S55`, print `long.gcode`, close the printer connection | `test/chamber/target 0` once in the 15 seconds after, and the plugin log names `PrintFailed` | pass |

Every MQTT message of the run, times in EST:

```text
20:16:59 test/chamber/temp 30
20:16:59 test/chamber/target 55
20:17:02 test/bme {"humidity":45.5}
20:17:02 test/fan/set 100
20:17:05 test/fan/state {"pct":40}
20:18:10 test/chamber/target 55
20:18:10 test/chamber/target 0
```

The plugin log's line for the failed print. Its only other line is OctoPrint's startup warning that the templates are not autoescaped:

```text
2026-12-25 20:18:10,463 print ended [PrintFailed], turning chamber heater off
```

![Temperature tab after 60 seconds of data](verification-0.1.0-rig-graph.png)

Humidity is the red line, alone on the upper panel, at 45.5. On the lower panel the chamber is green at 30, the exhaust fan is purple at 40, and the tool and bed share the orange line at 21.3. The chamber target reads off because the rig sets a read-back topic and never sent a read-back.

## Fault found: a command in the first second was lost

0.1.0rc1 reads its settings in `on_after_startup`, which OctoPrint runs after the server already answers. On this rig the gap was 0.95 to 1.22 seconds. Until then the heater mode is still `off`, so an `M141` or a fan command goes to the printer and nothing is published. An `M141 S0` would be lost the same way.

The fix, `db68ac7` and `4a77f37` on `devel`, reads them in `on_startup`, before the first request. Both builds got the same test: `M141 S55` as soon as the server answered.

| Build | Sent after the first answer | Heater mode at the first answer | `test/chamber/target 55` | `M141` lines the printer got |
|---|---|---|---|---|
| 0.1.0rc1 | 0.07 s | `off` | 0 | 1 |
| `4a77f37` | 0.09 s | `thermostat` | 1 | 0 |

The early command ran at 19:39 EST on 0.1.0rc1 and at 21:42 EST on `4a77f37`. All five checks then passed on `4a77f37` too, at 22:04 EST. The first release with the fix is 0.1.0rc2.

The plugin still subscribes to its topics about a second after the first answer, on both builds. It does that in `on_after_startup`, since a topic added while the MQTT plugin is still connecting can be missed for good. A sensor message sent in that second is missed and the next one is taken.

## Run it again

Follow [local-verification-sop.md](local-verification-sop.md) with these changes:

- Install the plugin from its release archive with `pip install --no-build-isolation`, and do not link the working tree.
- Install PlotlyTempGraph 0.1.9 and give its `name_map` an entry with `identifier` `humidity actual` and `use_sub_plot` on.
- Create the user with `--group admins --group users` in place of `--admin`. PlotlyTempGraph 0.1.9 hides its graph from an account outside `users`.
- Add `"fanStateTopic":"test/fan/state"` and `"fanStateField":"pct"` to the thermostat settings.
- Subscribe to `test/#`.
- For the picture, open the page in a headless browser, with `autologinLocal` on and usage tracking set to off. If tracking is unset, OctoPrint's setup wizard covers the tab.
- On 0.1.0rc1, wait until `/api/plugin/mqttchambertemperature` reports the heater mode `thermostat` before the first command.
