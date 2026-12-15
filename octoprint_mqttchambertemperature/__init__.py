#!/usr/bin/python
# -*- coding: utf-8 -*-
#
# Written by:  Shell M. Shrader (https://github.com/synman/OctoPrint-MqttChamberTemperature/archive/main.zip)
# Copyright [2024] [Shell M. Shrader] - WTFPL

from __future__ import absolute_import
from octoprint.events import Events
from octoprint.logging.handlers import CleaningTimedRotatingFileHandler

import logging
import logging.handlers

import octoprint.access.permissions
import octoprint.plugin
import flask
import json
import math
import re
import threading
import time
from jsonpath_ng import jsonpath, parse

READING_KEY_RE = r"[A-Za-z][A-Za-z0-9_]*"
RESERVED_KEY_RE = r"(T\d*|B|C)"

def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("not a finite number: {!r}".format(value))
    return number

def _helper_number(value):
    # a JSON boolean is a number to Python, but never a temperature or a percent here
    if isinstance(value, bool):
        raise ValueError("boolean is not a number: {!r}".format(value))
    return _finite_float(value)

class MqttChamberTempPlugin(octoprint.plugin.SettingsPlugin,
                              octoprint.plugin.TemplatePlugin,
                              octoprint.plugin.AssetPlugin,
                              octoprint.plugin.SimpleApiPlugin,
                              octoprint.plugin.StartupPlugin,
                              octoprint.plugin.EventHandlerPlugin,
                              octoprint.plugin.ShutdownPlugin,
                              octoprint.plugin.RestartNeedingPlugin):

    def __init__(self): 
        self.settingsVersion = 3

        self.mqtt_publish = None
        self.mqtt_subscribe = None
        self.mqtt_unsubscribe = None

        # topic -> list of handler(message) callables
        self._readers = {}

        # extra readings: key -> definition, and key -> (value, monotonic time received)
        self._reading_defs = {}
        self._readings = {}
        self.readingMaxAge = 300

        self.last_chamber_temp = 0.0
        self.last_chamber_temp_target = 0.0
        self.last_chamber_state = ""
        # monotonic time of the last chamber temperature message, or None until one arrives
        self._chamber_ts = None

        self.mqttTempTopic = ""
        self.mqttStateTopic = ""
        self.mqttRequestedStateTopic = ""

        self.convertFromFahrenheit = False

        self.heaterMode = "off"
        self.mqttTargetTopic = ""
        self.targetWholeNumbers = True
        self.targetFahrenheit = False
        self.targetReadTopic = ""
        self.targetReadField = ""
        self.heaterHysteresis = 0.0
        self.oneShotHeating = False
        self.heaterOffOnPrintEnd = False

        self.stateOnValue = ""
        self.stateOffValue = ""

        self.parseJson = False
        self.jsonPath = ""

        # exhaust fan: _run_on_timer and last_fan_commanded change only under _fan_lock
        self._fan_lock = threading.Lock()
        self._run_on_timer = None
        # (topic, off payload) stored when the run-on started, so its off reaches the same place
        self._run_on_off = None
        self._fan_source = None
        self.last_fan_commanded = None
        # (percent, monotonic time) from the fan state topic, or None
        self._fan_read = None
        self.fanEnabled = False
        self.fanIndex = 1
        self.fanSetTopic = ""
        self.fanPayload = "percent"
        self.fanOnValue = "on"
        self.fanOffValue = "off"
        self.fanStateTopic = ""
        self.fanStateField = ""
        self.fanRunOnMinutes = 0
        self.fanRunOnPercent = 100

    # _settings is not injected until after __init__, so the log file is set up here
    def initialize(self):
        self._logger.propagate = False

        log_handler = CleaningTimedRotatingFileHandler(self._settings.get_plugin_logfile_path(), when="D", backupCount=3)
        log_handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))

        self._logger.addHandler(log_handler)
        self._logger.setLevel(logging.INFO)

    # #~~ SettingsPlugin mixin
    def get_settings_defaults(self):
        self._logger.debug("__init__: get_settings_defaults")

        return dict(
            mqttTempTopic = "",
            mqttStateTopic = "",
            mqttRequestedStateTopic = "",
            convertFromFahrenheit = False,
            heaterMode = "off",
            mqttTargetTopic = "",
            targetWholeNumbers = True,
            targetFahrenheit = False,
            targetReadTopic = "",
            targetReadField = "",
            heaterHysteresis = 1.0,
            oneShotHeating = False,
            heaterOffOnPrintEnd = False,
            stateOnValue = "on",
            stateOffValue = "off",
            parseJson = False,
            jsonPath = "",
            readings = [],
            readingMaxAge = 300,
            fanEnabled = False,
            fanIndex = 1,
            fanSetTopic = "",
            fanPayload = "percent",
            fanOnValue = "on",
            fanOffValue = "off",
            fanStateTopic = "",
            fanStateField = "",
            fanRunOnMinutes = 0,
            fanRunOnPercent = 100
        )

    def on_after_startup(self):
        self._logger.debug("__init__: on_after_startup")

        self.mqttTempTopic = self._settings.get(["mqttTempTopic"])
        self.mqttStateTopic = self._settings.get(["mqttStateTopic"])
        self.mqttRequestedStateTopic = self._settings.get(["mqttRequestedStateTopic"])
        self.convertFromFahrenheit = self._settings.get_boolean(["convertFromFahrenheit"])

        mode = self._settings.get(["heaterMode"])
        if mode not in ("off", "switch", "thermostat"):
            self._logger.warning("unknown heaterMode [{}], treating as off".format(mode))
            mode = "off"
        self.heaterMode = mode
        self.mqttTargetTopic = self._settings.get(["mqttTargetTopic"])
        self.targetWholeNumbers = self._settings.get_boolean(["targetWholeNumbers"])
        self.targetFahrenheit = self._settings.get_boolean(["targetFahrenheit"])
        self.targetReadTopic = self._settings.get(["targetReadTopic"])
        self.targetReadField = self._settings.get(["targetReadField"])
        hysteresis = self._settings.get_float(["heaterHysteresis"])
        self.heaterHysteresis = 1.0 if hysteresis is None else hysteresis
        self.oneShotHeating = self._settings.get_boolean(["oneShotHeating"])
        self.heaterOffOnPrintEnd = self._settings.get_boolean(["heaterOffOnPrintEnd"])

        self.stateOnValue = self._settings.get(["stateOnValue"])
        self.stateOffValue = self._settings.get(["stateOffValue"])

        self.parseJson = self._settings.get_boolean(["parseJson"])
        self.jsonPath = self._settings.get(["jsonPath"])

        self._load_fan()

        helpers = self._plugin_manager.get_helpers("mqtt", "mqtt_publish", "mqtt_subscribe", "mqtt_unsubscribe")

        if helpers:
            if "mqtt_publish" in helpers and self.mqtt_publish is None:
                self.mqtt_publish = helpers["mqtt_publish"]
                self._logger.debug("mqtt_publish registered")
            if "mqtt_subscribe" in helpers and self.mqtt_subscribe is None:
                self.mqtt_subscribe = helpers["mqtt_subscribe"]
            if "mqtt_unsubscribe" in helpers and self.mqtt_unsubscribe is None:
                self.mqtt_unsubscribe = helpers["mqtt_unsubscribe"]
                self._logger.debug("mqtt_unsubscribe registered")

        # built whole, then swapped in once, so the MQTT thread never sees a partial map
        readers = {}
        self._add_reader(readers, self.mqttTempTopic, self._on_temp_message)
        if self.heaterMode == "switch":
            self._add_reader(readers, self.mqttStateTopic, self._on_state_message)
        if self.heaterMode == "thermostat":
            self._add_reader(readers, self.targetReadTopic, self._on_target_message)
        if self._fan_active():
            self._add_reader(readers, self.fanStateTopic, self._on_fan_state_message)
        # a stale read survives only while its topic and field stay configured
        source = (self.fanStateTopic, self.fanStateField) if self._fan_active() and self.fanStateTopic else None
        if source != self._fan_source:
            self._fan_read = None
        self._fan_source = source
        self._load_readings(readers)
        self._readers = readers
        if self.mqtt_subscribe is not None:
            for topic in readers:
                self._subscribe(topic)

        if self.mqtt_publish is None or self.mqtt_subscribe is None or self.mqtt_unsubscribe is None:
            self._logger.warn("MQTT plugin does not appear to be installed")

            # need to rethink this
            self._plugin_manager.send_plugin_message(self._identifier, dict(type="simple_notify",
                                                                            title="MQTT Chamber Temperature",
                                                                            text="MQTT Plugin does not appear to be installed.",
                                                                            hide=True,
                                                                            delay=10000,
                                                                            notify_type="notice"))
            return


    def get_settings_version(self):
        self._logger.debug("__init__: get_settings_version")
        return self.settingsVersion


    def on_settings_migrate(self, target, current):
        self._logger.debug("__init__: on_settings_migrate target=[{}] current=[{}]".format(target, current))
        if current is None or current < 2:
            mqttTopic = self._settings.get(["mqttTopic"])
            if mqttTopic is not None:
                self._settings.set(["mqttTempTopic"], mqttTopic)
                self._settings.remove(["mqttTopic"])

        if current is None or current < 3:
            controlHeater = self._settings.get(["controlHeater"])
            enabled = controlHeater is True or controlHeater in ("true", "True")
            self._settings.set(["heaterMode"], "switch" if enabled else "off")
            self._settings.remove(["controlHeater"])

        self._settings.save()
        self._logger.info("Migrated to settings v%d from v%d", target, 1 if current is None else current)


    def on_settings_save(self, data):
        self._logger.debug("__init__: on_settings_save data=[{}]".format(data))
        self._logger.debug("saving settings")
        octoprint.plugin.SettingsPlugin.on_settings_save(self, data)

        # release our subscription and reload our config
        if self.mqtt_unsubscribe is not None and self._readers:
            self.mqtt_unsubscribe(self.on_mqtt_subscription)
            self._logger.debug("unsubscribed from all topics")

        self.on_after_startup()


    # #~~ AssetPlugin mixin
    def get_assets(self):
        self._logger.debug("__init__: get_assets")

        # Define your plugin's asset files to automatically include in the
        # core UI here.
        return dict(js=['js/mqttchambertemperature_settings.js'],
                    css=['css/mqttchambertemperature_settings.css'],
                    less=['less/mqttchambertemperature_settings.less'])


    # #~~ TemplatePlugin mixin
    def get_template_configs(self):
        self._logger.debug("__init__: get_template_configs")

        return [
            {
                    "type": "settings",
                    "template": "mqttchambertemperature_settings.jinja2",
                    "custom_bindings": True
            }
        ]


    # #-- EventHandlerPlugin mix-in
    def on_event(self, event, payload):
        # pause is deliberately excluded -- a paused print resumes and expects a warm chamber
        if event in (Events.PRINT_DONE, Events.PRINT_FAILED, Events.PRINT_CANCELLED):
            if self.heaterMode != "off" and self.heaterOffOnPrintEnd and self.last_chamber_temp_target > 0.0:
                self._logger.info("print ended [{}], turning chamber heater off".format(event))
                # a cancel fires both PrintCancelled and PrintFailed -- _apply_target(0.0) zeroes the target so the second publishes nothing
                self._apply_target(0.0)
            self._on_print_end_fan()
        elif event == Events.PRINT_STARTED:
            self._end_run_on()


    # #~~ ShutdownPlugin mixin
    def on_shutdown(self):
        self._cancel_run_on()


    # ~ SimpleApiPlugin
    def is_api_protected(self):
        return True

    def get_api_commands(self):
        return dict(set_target=["target"], set_fan=["percent"])

    def on_api_get(self, request):
        return flask.jsonify(self.helper_state())

    def on_api_command(self, command, data):
        if not octoprint.access.permissions.Permissions.CONTROL.can():
            flask.abort(403)
        try:
            if command == "set_target":
                accepted = self.helper_set_target(data.get("target"))
            elif command == "set_fan":
                accepted = self.helper_set_fan(data.get("percent"))
            else:
                return flask.jsonify(error="unknown command [{}]".format(command)), 400
        except (ValueError, TypeError) as e:
            return flask.jsonify(error=str(e)), 400
        if not accepted:
            return flask.jsonify(error=self._refusal(command)), 409
        return flask.jsonify(self.helper_state())

    # the one place that decides whether a helper command is refused: the reason, or None when it may run
    def _refusal(self, command):
        if self.mqtt_publish is None:
            return "the MQTT plugin is not available"
        if command == "set_target":
            if self.heaterMode == "off":
                return "heater mode is off"
            if self.heaterMode == "thermostat" and not self.mqttTargetTopic:
                return "no target topic is set"
            if self.heaterMode == "switch" and not self.mqttRequestedStateTopic:
                return "no requested state topic is set"
            return None
        if not self._fan_active():
            return "exhaust fan is not enabled"
        return None

    # ~ helpers for other plugins and scripts; each returns plain values and runs the same code as the G-code path
    def helper_state(self):
        now = self._now()
        max_age = self.readingMaxAge
        chamber_ts = self._chamber_ts
        fan_read = self._fan_read
        heater_mode = self.heaterMode
        defs = self._reading_defs

        readings = {}
        for key, reading in defs.items():
            entry = self._readings.get(key)
            if entry is None:
                readings[key] = dict(label=reading["label"], value=None, age=None, fresh=False)
            else:
                value, received = entry
                readings[key] = dict(label=reading["label"], value=value,
                                     age=round(now - received, 1), fresh=now - received <= max_age)

        fan_percent = None
        fan_age = None
        if fan_read is not None:
            percent, received = fan_read
            fan_age = round(now - received, 1)
            if now - received <= max_age:
                fan_percent = percent

        return dict(
            chamber=dict(actual=None if chamber_ts is None else self.last_chamber_temp,
                         target=self.last_chamber_temp_target,
                         age=None if chamber_ts is None else round(now - chamber_ts, 1)),
            heater=dict(mode=heater_mode,
                        state=self.last_chamber_state if heater_mode == "switch" else None),
            readings=readings,
            fan=dict(enabled=self._fan_active(), percent=fan_percent,
                     commanded=self.last_fan_commanded, age=fan_age))

    def helper_set_target(self, target):
        value = _helper_number(target)
        if self._refusal("set_target") is not None:
            return False
        self._apply_target(value)
        return True

    def helper_set_fan(self, percent):
        value = _helper_number(percent)
        if self._refusal("set_fan") is not None:
            return False
        self._fan_command(int(round(value)))
        return True


    def on_mqtt_subscription(self, topic, message, retained=None, qos=None, *args, **kwargs):
        self._logger.debug("Received message for {topic}: {message}".format(**locals()))

        for handler in self._readers.get(topic, []):
            try:
                handler(message)
            except Exception:
                self._logger.exception("handler failed for topic [{}]".format(topic))

    def _add_reader(self, readers, topic, handler):
        if not topic:
            return
        readers.setdefault(topic, []).append(handler)

    def _subscribe(self, topic):
        try:
            self.mqtt_subscribe(topic, self.on_mqtt_subscription)
            self._logger.debug("subscribed to [" + topic + "]")
        except Exception:
            self._logger.warning("unable to subscribe to [" + topic + "]")
            self._plugin_manager.send_plugin_message(self._identifier, dict(type="simple_notify",
                                                                            title="MQTT Chamber Temperature",
                                                                            text="Unable to subscribe to [" + topic + "].",
                                                                            hide=True,
                                                                            delay=10000,
                                                                            notify_type="notice"))

    def _on_temp_message(self, message):
        if self.parseJson:
            if len(self.jsonPath) == 0:
                self._logger.error("It seems there is no jsonpath configured")
                return

            jsonpath_expression = parse(self.jsonPath)

            json_data = json.loads(message)

            match = jsonpath_expression.find(json_data)

            if len(match) == 0:
                self._logger.error("The jsonpath {expr} does not match in {msg}".format(expr = self.jsonPath, msg = message))
                return

            temperature = _finite_float(match[0].value)
        else:
            temperature = _finite_float(message)

        if self.convertFromFahrenheit:
            temperature = (temperature - 32.0) / 1.8

        self.last_chamber_temp = round(temperature, 2)
        self._chamber_ts = self._now()

        if self.heaterMode == "switch":
            if self.last_chamber_temp > self.last_chamber_temp_target and self.last_chamber_state == self.stateOnValue:
                if self.oneShotHeating:
                    self._printer.commands("M141 S0")
                else:
                    self.mqtt_publish(self.mqttRequestedStateTopic, self.stateOffValue)
            else:
                if not self.oneShotHeating and self.last_chamber_temp < self.last_chamber_temp_target - self.heaterHysteresis and self.last_chamber_state != self.stateOnValue:
                    self.mqtt_publish(self.mqttRequestedStateTopic, self.stateOnValue)

    def _on_state_message(self, message):
        self.last_chamber_state = message.decode("utf-8") if isinstance(message, bytes) else message
        self._logger.debug("last chamber state = [" + self.last_chamber_state + "]")

    def _on_fan_state_message(self, message):
        raw = self._extract_value(message, self.fanStateField)
        # JSON true is on; false reads as 0 through float()
        if raw is True or raw == self.fanOnValue:
            value = 100
        elif raw == self.fanOffValue:
            value = 0
        else:
            value = _finite_float(raw)
        self._fan_read = (round(value, 1), self._now())

    def _on_target_message(self, message):
        target = self._read_value(message, self.targetReadField)
        if self.targetFahrenheit and target != 0:
            target = (target - 32.0) / 1.8
        self.last_chamber_temp_target = round(target, 1)

    # the raw value: the whole text when there is no field, else the value the jsonpath points at
    def _extract_value(self, message, field):
        text = message.decode("utf-8") if isinstance(message, bytes) else message
        if not field:
            return text
        matches = parse(field).find(json.loads(text))
        if len(matches) == 0:
            raise ValueError("the jsonpath {expr} does not match in {msg}".format(expr=field, msg=text))
        return matches[0].value

    def _read_value(self, message, field):
        return _finite_float(self._extract_value(message, field))

    def _now(self):
        return time.monotonic()

    def _reading_problem(self, key, topic, field, defs):
        if not all(isinstance(value, str) for value in (key, topic, field)):
            return "key, topic and field must be text"
        if not re.fullmatch(READING_KEY_RE, key):
            return "key must start with a letter and contain only letters, digits or _"
        if re.fullmatch(RESERVED_KEY_RE, key, re.IGNORECASE):
            return "key is reserved for the chamber temperature"
        if key.lower() == "exhaust":
            return "key is reserved"
        if key in defs:
            return "duplicate key"
        if not topic:
            return "topic is empty"
        return None

    def _make_reading_handler(self, reading):
        def handler(message):
            value = self._read_value(message, reading["field"])
            if reading["fahrenheit"]:
                value = (value - 32.0) / 1.8
            self._readings[reading["key"]] = (round(value, 2), self._now())
        return handler

    def _load_readings(self, readers):
        # the temperatures hook reads self._reading_defs on the printer thread, so it is built whole and assigned once
        entries = self._settings.get(["readings"])
        if entries is None:
            entries = []
        elif not isinstance(entries, list):
            self._logger.warning("readings setting is not a list, ignoring it")
            entries = []
        max_age = self._settings.get_int(["readingMaxAge"])
        max_age = max_age if max_age is not None and max_age >= 1 else 300

        defs = {}
        for entry in entries:
            if not isinstance(entry, dict):
                self._logger.warning("skipping extra reading [{}]: not an object".format(entry))
                continue
            key = entry.get("key")
            topic = entry.get("topic")
            field = entry.get("field")
            if field is None:
                field = ""
            problem = self._reading_problem(key, topic, field, defs)
            if problem:
                self._logger.warning("skipping extra reading [{}]: {}".format(key, problem))
                continue
            reading = dict(key=key, label=entry.get("label", ""), topic=topic, field=field, fahrenheit=entry.get("fahrenheit"))
            defs[key] = reading
            self._add_reader(readers, topic, self._make_reading_handler(reading))

        # a reading removed by a settings save drops its value; kept readings keep theirs
        for key in list(self._readings):
            if key not in defs:
                del self._readings[key]
        self.readingMaxAge = max_age
        self._reading_defs = defs

    def _parse_s(self, cmd):
        match = re.search(r"(?<![A-Za-z])S\s*(-?\d+(?:\.\d+)?)", cmd.split(";")[0])
        return float(match.group(1)) if match else None

    def _parse_p(self, cmd):
        match = re.search(r"(?<![A-Za-z])P\s*(\d+)", cmd.split(";")[0])
        return int(match.group(1)) if match else None

    def _load_fan(self):
        index = self._settings.get_int(["fanIndex"])
        self.fanIndex = 1 if index is None else index
        self.fanEnabled = self._settings.get_boolean(["fanEnabled"])
        self.fanSetTopic = self._settings.get(["fanSetTopic"])
        self.fanPayload = "onoff" if self._settings.get(["fanPayload"]) == "onoff" else "percent"
        self.fanOnValue = self._settings.get(["fanOnValue"])
        self.fanOffValue = self._settings.get(["fanOffValue"])
        self.fanStateTopic = self._settings.get(["fanStateTopic"])
        self.fanStateField = self._settings.get(["fanStateField"])
        minutes = self._settings.get_float(["fanRunOnMinutes"])
        self.fanRunOnMinutes = 0 if minutes is None or minutes < 0 else minutes
        percent = self._settings.get_int(["fanRunOnPercent"])
        self.fanRunOnPercent = 100 if percent is None else percent

    def _fan_active(self):
        return self.fanEnabled and bool(self.fanSetTopic)

    def _make_timer(self, seconds, fn):
        timer = threading.Timer(seconds, fn)
        timer.daemon = True
        return timer

    def _fan_payload(self, pct):
        if self.fanPayload == "onoff":
            return self.fanOnValue if pct > 0 else self.fanOffValue
        return str(pct)

    # the caller holds _fan_lock
    def _fan_publish(self, pct):
        pct = int(min(max(pct, 0), 100))
        self.mqtt_publish(self.fanSetTopic, self._fan_payload(pct))
        self.last_fan_commanded = pct

    # the caller holds _fan_lock; the off goes to the topic and payload stored when the run-on started
    def _finish_run_on_locked(self):
        topic, payload = self._run_on_off
        self._run_on_timer = None
        self._run_on_off = None
        self.mqtt_publish(topic, payload)
        self.last_fan_commanded = 0

    # the caller holds _fan_lock; publishes nothing
    def _cancel_run_on_locked(self):
        if self._run_on_timer is not None:
            self._run_on_timer.cancel()
        self._run_on_timer = None
        self._run_on_off = None

    # shutdown: cancel and publish nothing
    def _cancel_run_on(self):
        with self._fan_lock:
            self._cancel_run_on_locked()

    # PrintStarted: a run-on still active is ended with its off
    def _end_run_on(self):
        with self._fan_lock:
            if self._run_on_timer is None:
                return
            self._run_on_timer.cancel()
            self._finish_run_on_locked()

    def _fan_command(self, pct):
        with self._fan_lock:
            self._cancel_run_on_locked()
            self._fan_publish(pct)

    def _on_print_end_fan(self):
        minutes = self.fanRunOnMinutes
        if not self._fan_active() or minutes <= 0:
            return
        with self._fan_lock:
            if self._run_on_timer is not None:
                return

            def expire():
                self._run_on_expired(timer)

            timer = self._make_timer(minutes * 60, expire)
            self._run_on_timer = timer
            self._run_on_off = (self.fanSetTopic, self._fan_payload(0))
            timer.start()
            self._fan_publish(self.fanRunOnPercent)

    def _run_on_expired(self, timer):
        with self._fan_lock:
            # a late callback from a cancelled timer must not end a newer run-on
            if self._run_on_timer is not timer:
                return
            self._finish_run_on_locked()

    def _format_target(self, target):
        if target == 0.0:
            return "0"
        value = target * 1.8 + 32 if self.targetFahrenheit else target
        if self.targetWholeNumbers:
            return str(int(round(value)))
        return "%g" % round(value, 1)

    def _apply_target(self, target):
        if target < 0:
            target = 0.0
        self.last_chamber_temp_target = target
        if self.heaterMode == "switch":
            if target == 0.0:
                self.mqtt_publish(self.mqttRequestedStateTopic, self.stateOffValue)
            else:
                self.mqtt_publish(self.mqttRequestedStateTopic, self.stateOnValue)
        elif self.heaterMode == "thermostat":
            if not self.mqttTargetTopic:
                self._logger.warning("thermostat mode is on but no target topic is set, nothing published")
                return
            self.mqtt_publish(self.mqttTargetTopic, self._format_target(target))


    def on_temperatures_received(self, comm, parsed_temps):
        # self._logger.debug("on_temperatures_received: {}".format(parsed_temps))
        chamber = dict()
        chamber["C"] = (self.last_chamber_temp, self.last_chamber_temp_target)

        parsed_temps.update(chamber)

        # the for statement takes one snapshot of the published definitions; each value is read once, since a settings save may evict it at any time
        max_age = self.readingMaxAge
        now = self._now()
        for key in self._reading_defs:
            entry = self._readings.get(key)
            if entry is None or key in parsed_temps:
                continue
            value, received = entry
            if now - received <= max_age:
                parsed_temps[key] = (value, None)

        # read the fan state once; a printer-supplied exhaust reading wins
        fan = self._fan_read
        if fan is not None and "exhaust" not in parsed_temps and now - fan[1] <= max_age:
            parsed_temps["exhaust"] = (fan[0], None)
        # self._logger.debug("on_temperatures_received: {}".format(parsed_temps))
        return parsed_temps


    def hook_gcode_sending(self, comm_instance, phase, cmd, cmd_type, gcode, *args, **kwargs):
        if gcode in ("M106", "M107") and self._fan_active():
            # no P gives None, which never equals fanIndex
            if self._parse_p(cmd) != self.fanIndex:
                return None
            if gcode == "M107":
                percent = 0
            else:
                # _fan_publish clamps the percent to 0..100, which is the 0..255 clamp of S
                s = self._parse_s(cmd)
                s = 255.0 if s is None else s
                percent = int(round(s / 255.0 * 100))
            self._fan_command(percent)
            return (None, )

        if gcode == "M141" and self.heaterMode != "off":
            self._logger.debug("__init__: hook_gcode_sending phase=[{}] cmd=[{}] cmd_type=[{}] gcode=[{}]".format(phase, cmd, cmd_type, gcode))
            value = self._parse_s(cmd)
            if value is None:
                return None
            self._apply_target(value)
            return (None, )


    def get_update_information(self):
        return dict(
            mqttchambertemperature=dict(
                displayName="MQTT Chamber Temperature",
                displayVersion=self._plugin_version,

                type='github_release',
                user='synman',
                repo='OctoPrint-MqttChamberTemperature',
                current=self._plugin_version,
                stable_branch={
                        "name": "Stable",
                        "branch": "main",
                        "commitish": ["main"],
                    },
                prerelease_branches=[
                        {
                            "name": "Release Candidate",
                            "branch": "rc",
                            "commitish": ["rc", "main"],
                        }
                    ],
                pip='https://github.com/synman/OctoPrint-MqttChamberTemperature/archive/{target_version}.zip'
            )
        )
    

__plugin_name__ = 'MQTT Chamber Temperature'
__plugin_pythoncompat__ = ">=3.7,<4"

def __plugin_load__():
    global __plugin_implementation__
    __plugin_implementation__ = MqttChamberTempPlugin()

    global __plugin_hooks__
    __plugin_hooks__ = \
        { "octoprint.comm.protocol.temperatures.received": __plugin_implementation__.on_temperatures_received,
          "octoprint.comm.protocol.gcode.sending": __plugin_implementation__.hook_gcode_sending,
          "octoprint.plugin.softwareupdate.check_config": __plugin_implementation__.get_update_information }

    global __plugin_helpers__
    __plugin_helpers__ = dict(state=__plugin_implementation__.helper_state,
                              set_target=__plugin_implementation__.helper_set_target,
                              set_fan=__plugin_implementation__.helper_set_fan)
