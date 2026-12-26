#!/usr/bin/python
# -*- coding: utf-8 -*-
#
# Written by:  Shell M. Shrader (https://github.com/synman/OctoPrint-MqttChamberTemperature/archive/main.zip)
# Copyright [2024] [Shell M. Shrader] - WTFPL

from __future__ import absolute_import
from octoprint.events import Events

import glob
import logging
import logging.handlers
import os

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
RESERVED_KEY_RE = r"(T\d*|B|C|tool\d*|bed|chamber|time)"
S_NUMBER_RE = r"-?(?:\d+\.?\d*|\.\d+)"
RETRY_SECONDS = 5
MAX_RUN_ON_MINUTES = 1440
# the plugin's own log: one file of at most LOG_BYTES and LOG_KEPT rotated ones, each dropped after LOG_DAYS days
LOG_BYTES = 5 * 1024 * 1024
LOG_KEPT = 3
LOG_DAYS = 30

def _finite_float(value):
    try:
        number = float(value)
    except OverflowError as e:
        raise ValueError("number too large: {!r}".format(value)) from e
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

        # every outgoing message goes through _publish under _out_lock, the innermost lock
        self._out_lock = threading.RLock()
        # commands kept for delivery: topic -> newest payload not yet sent
        self._undelivered = {}
        self._retry_timer = None
        self._retry_failure_logged = False
        self._raise_logged = set()
        self._stopped = False

        # heater: _commanded_target is what the plugin asked for; last_chamber_temp_target is what OctoPrint shows
        self._heater_lock = threading.Lock()
        self._commanded_target = 0.0

        # keys this plugin added to the temperature map on the last line
        self._injected = set()

    # _settings is not injected until after __init__, so the log file is set up here
    def initialize(self):
        self._logger.propagate = False

        path = self._settings.get_plugin_logfile_path()
        log_handler = logging.handlers.RotatingFileHandler(path, maxBytes=LOG_BYTES, backupCount=LOG_KEPT, encoding="utf-8")
        log_handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))

        # no setLevel here: the level comes from OctoPrint's Logging page, and a saved level must outlive a restart
        self._logger.addHandler(log_handler)
        self._drop_old_logs(path)

    # the size cap bounds the folder; this ends the life of a rotated file on a quiet node, and of the dated files
    # that an earlier version left behind
    def _drop_old_logs(self, path):
        for name in glob.glob(glob.escape(path) + ".*"):
            try:
                if time.time() - os.path.getmtime(name) > LOG_DAYS * 86400:
                    os.remove(name)
            except OSError as e:
                self._logger.warning("unable to remove the old log file %s: %s", name, e)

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

    # runs before the server takes its first request: on_after_startup comes later, and until the settings are read
    # an M141 or a fan command would pass to the printer unseen
    def on_startup(self, host, port):
        self._logger.debug("__init__: on_startup")
        self._load_config()

    # subscribing waits for this step: in on_startup the MQTT plugin is still connecting, and it can miss a topic added then
    def on_after_startup(self):
        self._logger.debug("__init__: on_after_startup")
        self._subscribe_topics()
        self._warn_without_mqtt()

    def _load_config(self):
        self.mqttTempTopic = self._settings.get(["mqttTempTopic"])
        self.mqttStateTopic = self._settings.get(["mqttStateTopic"])
        self.mqttRequestedStateTopic = self._settings.get(["mqttRequestedStateTopic"])
        self.convertFromFahrenheit = self._settings.get_boolean(["convertFromFahrenheit"])

        mode = self._settings.get(["heaterMode"])
        if mode not in ("off", "switch", "thermostat"):
            self._logger.warning("unknown heaterMode [%s], treating as off", mode)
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
        with self._heater_lock:
            # without a working read-back, what OctoPrint shows is what the plugin commanded
            if not self._readback_working():
                self.last_chamber_temp_target = self._commanded_target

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

    def _subscribe_topics(self):
        if self.mqtt_subscribe is not None:
            for topic in self._readers:
                self._subscribe(topic)

    def _warn_without_mqtt(self):
        if self.mqtt_publish is None or self.mqtt_subscribe is None or self.mqtt_unsubscribe is None:
            self._logger.warning("MQTT plugin does not appear to be installed")

            # need to rethink this
            self._plugin_manager.send_plugin_message(self._identifier, dict(type="simple_notify",
                                                                            title="MQTT Chamber Temperature",
                                                                            text="MQTT Plugin does not appear to be installed.",
                                                                            hide=True,
                                                                            delay=10000,
                                                                            notify_type="notice"))


    def get_settings_version(self):
        self._logger.debug("__init__: get_settings_version")
        return self.settingsVersion


    def on_settings_migrate(self, target, current):
        self._logger.debug("__init__: on_settings_migrate target=[%s] current=[%s]", target, current)
        if current is None or current < 2:
            mqttTopic = self._settings.get(["mqttTopic"])
            if mqttTopic is not None:
                self._settings.set(["mqttTempTopic"], mqttTopic)
                self._settings.remove(["mqttTopic"])

        if current is None or current < 3:
            enabled = self._settings.get_boolean(["controlHeater"])
            self._settings.set(["heaterMode"], "switch" if enabled else "off")
            self._settings.remove(["controlHeater"])

        self._settings.save()
        self._logger.info("Migrated to settings v%d from v%d", target, 1 if current is None else current)


    def on_settings_save(self, data):
        self._logger.debug("__init__: on_settings_save data=[%s]", data)
        self._logger.debug("saving settings")
        before = self._kept_snapshot()
        octoprint.plugin.SettingsPlugin.on_settings_save(self, data)

        # release our subscription and reload our config
        if self.mqtt_unsubscribe is not None and self._readers:
            self.mqtt_unsubscribe(self.on_mqtt_subscription)
            self._logger.debug("unsubscribed from all topics")

        self._load_config()
        self._subscribe_topics()
        self._warn_without_mqtt()
        self._reconcile_kept(before)

    # what a kept command must still mean after a save: the heater and fan topics, and the payloads each would use
    def _kept_snapshot(self):
        return dict(heater_mode=self.heaterMode, heater_topic=self._heater_topic(), heater_off=self._heater_off_payload(),
                    heater_on=self.stateOnValue, fan_active=self._fan_active(), fan_topic=self.fanSetTopic,
                    fan_off=self._fan_payload(0))

    # a save publishes nothing. A kept command whose topic the settings no longer mean becomes that topic's off; one
    # whose topic still means the same is rendered again under the current settings
    def _reconcile_kept(self, before):
        with self._heater_lock:
            topic = self._heater_topic()
            if (before["heater_mode"], before["heater_topic"]) != (self.heaterMode, topic):
                if self._replace_kept(before["heater_topic"], before["heater_off"]):
                    self._commanded_target = 0.0
                    if not self._readback_working():
                        self.last_chamber_temp_target = 0.0
            elif topic:
                self._rerender_heater_kept(topic, before["heater_on"])
        with self._fan_lock:
            if before["fan_topic"] != self.fanSetTopic or (before["fan_active"] and not self._fan_active()):
                if self._replace_kept(before["fan_topic"], before["fan_off"]):
                    self.last_fan_commanded = 0
            elif self._fan_active() and self.last_fan_commanded is not None:
                self._replace_kept(self.fanSetTopic, self._fan_payload(self.last_fan_commanded))
            if self._run_on_timer is not None and self._run_on_off[0] == self.fanSetTopic:
                self._run_on_off = (self.fanSetTopic, self._fan_payload(0))

    # the caller holds _heater_lock; the thermostat renders from the commanded target, and the switch keeps the
    # word it was sent (hysteresis sends ON or OFF without moving the target)
    def _rerender_heater_kept(self, topic, old_on):
        with self._out_lock:
            kept = self._undelivered.get(topic)
        if kept is None:
            return
        if self.heaterMode == "thermostat":
            payload = self._format_target(self._commanded_target)
        else:
            payload = self.stateOnValue if kept == old_on else self.stateOffValue
        self._replace_kept(topic, payload)

    # True when a kept command for the topic was replaced; the caller holds the heater or fan lock
    def _replace_kept(self, topic, off):
        if not topic or off is None:
            return False
        with self._out_lock:
            if topic not in self._undelivered:
                return False
            self._undelivered[topic] = off
            return True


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
        # after shutdown no print-end starts a run-on or sends anything
        if self._stopped:
            return
        # OctoPrint fires PrintFailed with reason "cancelled" late, after PrintCancelled has already ended the print: ignored whole
        if event == Events.PRINT_FAILED and isinstance(payload, dict) and payload.get("reason") == "cancelled":
            return
        # pause is deliberately excluded -- a paused print resumes and expects a warm chamber
        if event in (Events.PRINT_DONE, Events.PRINT_FAILED, Events.PRINT_CANCELLED):
            self._print_end_heater(event)
            self._on_print_end_fan()
        elif event == Events.PRINT_STARTED:
            self._end_run_on()

    def _print_end_heater(self, event):
        with self._heater_lock:
            if self.heaterMode == "off" or not self.heaterOffOnPrintEnd:
                return
            if self.last_chamber_temp_target <= 0.0 and self._commanded_target <= 0.0:
                return
            self._logger.info("print ended [%s], turning chamber heater off", event)
            self._apply_target_locked(0.0)


    # #~~ ShutdownPlugin mixin
    def on_shutdown(self):
        # _stopped is set first, and the run-on cancel is in the same hold, so no run-on can start after it
        with self._fan_lock:
            self._stopped = True
            if self._run_on_timer is not None:
                self._logger.info("shutting down, exhaust fan run-on cancelled and nothing sent")
            self._cancel_run_on_locked()
        with self._out_lock:
            if self._undelivered:
                self._logger.warning("shutting down, commands never delivered are dropped: %s", dict(self._undelivered))
            self._undelivered.clear()
            if self._retry_timer is not None:
                self._retry_timer.cancel()
                self._retry_timer = None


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
        error, status = None, 200
        try:
            if command == "set_target":
                accepted = self.helper_set_target(data.get("target"))
            elif command == "set_fan":
                accepted = self.helper_set_fan(data.get("percent"))
            else:
                accepted, error, status = False, "unknown command [{}]".format(command), 400
        except (ValueError, TypeError) as e:
            accepted, error, status = False, str(e), 400
        if not accepted and error is None:
            error, status = self._refusal(command), 409
        self._logger.debug("API command [%s] data=[%s] answered %d %s", command, data, status, error or "ok")
        if not accepted:
            return flask.jsonify(error=error), status
        return flask.jsonify(self.helper_state())

    # the one place that decides whether a helper command is refused: the reason, or None when it may run
    def _refusal(self, command):
        if self.mqtt_publish is None:
            return "the MQTT plugin is not available"
        if self._stopped:
            return "the plugin is shutting down"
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

        with self._out_lock:
            waiting = set(self._undelivered)
        heater_topic = self._heater_topic()
        fan_topic = self.fanSetTopic if self._fan_active() else ""

        return dict(
            chamber=dict(actual=None if chamber_ts is None else self.last_chamber_temp,
                         target=self.last_chamber_temp_target,
                         age=None if chamber_ts is None else round(now - chamber_ts, 1)),
            heater=dict(mode=heater_mode,
                        state=self.last_chamber_state if heater_mode == "switch" else None,
                        commanded=None if heater_mode == "off" else self._commanded_target,
                        undelivered=bool(heater_topic) and heater_topic in waiting),
            readings=readings,
            fan=dict(enabled=self._fan_active(), percent=fan_percent,
                     commanded=self.last_fan_commanded, age=fan_age,
                     undelivered=bool(fan_topic) and fan_topic in waiting))

    # True when the command was accepted: sent, or kept for delivery when the broker comes back
    def helper_set_target(self, target):
        value = _helper_number(target)
        refusal = self._refusal("set_target")
        self._logger.debug("set_target [%s] %s", value, refusal or "accepted")
        if refusal is not None:
            return False
        self._apply_target(value)
        return True

    def helper_set_fan(self, percent):
        value = _helper_number(percent)
        refusal = self._refusal("set_fan")
        self._logger.debug("set_fan [%s] %s", value, refusal or "accepted")
        if refusal is not None:
            return False
        self._fan_command(int(round(value)))
        return True


    def on_mqtt_subscription(self, topic, message, retained=None, qos=None, *args, **kwargs):
        self._logger.debug("Received message for %s: %s", topic, message)

        for handler in self._readers.get(topic, []):
            try:
                handler(message)
            except Exception:
                self._logger.exception("handler failed for topic [%s]", topic)

    def _add_reader(self, readers, topic, handler):
        if not topic:
            return
        readers.setdefault(topic, []).append(handler)

    def _subscribe(self, topic):
        try:
            self.mqtt_subscribe(topic, self.on_mqtt_subscription)
            self._logger.debug("subscribed to [%s]", topic)
        except Exception:
            self._logger.warning("unable to subscribe to [%s]", topic)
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
                self._logger.error("The jsonpath %s does not match in %s", self.jsonPath, message)
                return

            temperature = _finite_float(match[0].value)
        else:
            temperature = _finite_float(message)

        if self.convertFromFahrenheit:
            temperature = (temperature - 32.0) / 1.8

        self.last_chamber_temp = round(temperature, 2)
        self._chamber_ts = self._now()

        with self._heater_lock:
            if self.heaterMode == "switch":
                if self.last_chamber_temp > self.last_chamber_temp_target and self.last_chamber_state == self.stateOnValue:
                    if self.oneShotHeating:
                        self._apply_target_locked(0.0)
                    else:
                        self._publish(self.mqttRequestedStateTopic, self.stateOffValue)
                else:
                    if not self.oneShotHeating and self.last_chamber_temp < self.last_chamber_temp_target - self.heaterHysteresis and self.last_chamber_state != self.stateOnValue:
                        self._publish(self.mqttRequestedStateTopic, self.stateOnValue)

    def _on_state_message(self, message):
        self.last_chamber_state = message.decode("utf-8") if isinstance(message, bytes) else message
        self._logger.debug("last chamber state = [%s]", self.last_chamber_state)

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
        with self._heater_lock:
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

    def _readback_working(self):
        return self.heaterMode == "thermostat" and bool(self.targetReadTopic)

    def _heater_topic(self):
        if self.heaterMode == "thermostat":
            return self.mqttTargetTopic
        if self.heaterMode == "switch":
            return self.mqttRequestedStateTopic
        return None

    def _heater_off_payload(self):
        if self.heaterMode == "thermostat":
            return "0"
        if self.heaterMode == "switch":
            return self.stateOffValue
        return None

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

        old_defs = self._reading_defs
        defs = {}
        for entry in entries:
            if not isinstance(entry, dict):
                self._logger.warning("skipping extra reading [%s]: not an object", entry)
                continue
            key = entry.get("key")
            topic = entry.get("topic")
            field = entry.get("field")
            if field is None:
                field = ""
            problem = self._reading_problem(key, topic, field, defs)
            if problem:
                self._logger.warning("skipping extra reading [%s]: %s", key, problem)
                continue
            reading = dict(key=key, label=entry.get("label", ""), topic=topic, field=field, fahrenheit=entry.get("fahrenheit"))
            defs[key] = reading
            self._add_reader(readers, topic, self._make_reading_handler(reading))

        # a reading removed, or whose topic, JSONPath or Fahrenheit flag changed, drops its value; an unchanged one keeps it
        def shape(reading):
            return (reading["topic"], reading["field"], bool(reading["fahrenheit"]))

        for key in list(self._readings):
            if key not in defs or key not in old_defs or shape(old_defs[key]) != shape(defs[key]):
                self._readings.pop(key, None)
        self.readingMaxAge = max_age
        self._reading_defs = defs

    # the S value, or None when there is no readable number
    def _parse_s(self, cmd):
        match = re.search(r"(?<![A-Za-z])S\s*(" + S_NUMBER_RE + ")", cmd.split(";")[0])
        if match is None:
            return None
        try:
            return _finite_float(match.group(1))
        except ValueError:
            return None

    # an S word is present, readable or not
    def _has_s(self, cmd):
        return re.search(r"(?<![A-Za-z])S", cmd.split(";")[0]) is not None

    def _parse_p(self, cmd):
        match = re.search(r"(?<![A-Za-z])P\s*(\d+)", cmd.split(";")[0])
        return int(match.group(1)) if match else None

    def _load_fan(self):
        index = self._settings.get_int(["fanIndex"])
        enabled = self._settings.get_boolean(["fanEnabled"])
        set_topic = self._settings.get(["fanSetTopic"])
        payload = "onoff" if self._settings.get(["fanPayload"]) == "onoff" else "percent"
        on_value = self._settings.get(["fanOnValue"])
        off_value = self._settings.get(["fanOffValue"])
        state_topic = self._settings.get(["fanStateTopic"])
        state_field = self._settings.get(["fanStateField"])
        minutes = self._settings.get_float(["fanRunOnMinutes"])
        percent = self._settings.get_int(["fanRunOnPercent"])

        # blank or non-finite counts as 0; more than a day counts as a day
        if minutes is None or not math.isfinite(minutes) or minutes < 0:
            minutes = 0
        minutes = min(minutes, MAX_RUN_ON_MINUTES)

        with self._fan_lock:
            self.fanIndex = 1 if index is None else index
            self.fanEnabled = enabled
            self.fanSetTopic = set_topic
            self.fanPayload = payload
            self.fanOnValue = on_value
            self.fanOffValue = off_value
            self.fanStateTopic = state_topic
            self.fanStateField = state_field
            self.fanRunOnMinutes = minutes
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
        self._publish(self.fanSetTopic, self._fan_payload(pct))
        self.last_fan_commanded = pct

    # the caller holds _fan_lock; ends the run-on by sending the off stored when it started, to the topic it stored
    def _end_run_on_locked(self):
        topic, payload = self._run_on_off
        self._logger.info("exhaust fan run-on ended, sending the off")
        self._cancel_run_on_locked()
        self._publish(topic, payload)
        self.last_fan_commanded = 0

    # the caller holds _fan_lock; a run-on whose off goes to another topic ends first
    def _end_run_on_other_topic_locked(self, topic):
        if self._run_on_timer is None or self._run_on_off[0] == topic:
            return
        self._end_run_on_locked()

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
            if self._stopped or self._run_on_timer is None:
                return
            self._end_run_on_locked()

    def _fan_command(self, pct):
        with self._fan_lock:
            if self._stopped:
                return
            self._end_run_on_other_topic_locked(self.fanSetTopic)
            self._cancel_run_on_locked()
            self._fan_publish(pct)

    def _on_print_end_fan(self):
        with self._fan_lock:
            if self._stopped or not self._fan_active() or self.fanRunOnMinutes <= 0:
                return
            self._end_run_on_other_topic_locked(self.fanSetTopic)
            if self._run_on_timer is not None:
                return

            def expire():
                self._run_on_expired(timer)

            timer = self._make_timer(self.fanRunOnMinutes * 60, expire)
            self._run_on_timer = timer
            self._run_on_off = (self.fanSetTopic, self._fan_payload(0))
            try:
                timer.start()
            except Exception:
                self._logger.exception("run-on timer did not start, nothing published")
                self._cancel_run_on_locked()
                return
            self._logger.info("print ended, exhaust fan runs on at %s%% for %g minutes", self.fanRunOnPercent, self.fanRunOnMinutes)
            self._fan_publish(self.fanRunOnPercent)

    def _run_on_expired(self, timer):
        with self._fan_lock:
            # a late callback from a cancelled timer must not end a newer run-on
            if self._run_on_timer is not timer:
                return
            self._end_run_on_locked()

    # ~ every outgoing message: the one caller of mqtt_publish; returns True when sent now, False when kept
    def _publish(self, topic, payload):
        with self._out_lock:
            if self._stopped:
                return False
            if self.mqtt_publish is None:
                self._logger.warning("MQTT plugin not available, not sent to [%s]", topic)
                return False
            try:
                sent = self.mqtt_publish(topic, payload, retained=False, qos=1) is not False
            except Exception as e:
                # a raise is not a refusal the broker may take later: log once per topic, keep nothing for it
                if topic not in self._raise_logged:
                    self._raise_logged.add(topic)
                    self._logger.warning("publish to [%s] raised, not kept: %s", topic, e)
                self._undelivered.pop(topic, None)
                return False

            if sent:
                self._logger.debug("sent [%s] to [%s]", payload, topic)
                self._raise_logged.discard(topic)
                if topic in self._undelivered:
                    del self._undelivered[topic]
                    if not self._undelivered:
                        self._logger.info("all undelivered commands delivered")
                return True

            if topic not in self._undelivered:
                self._logger.warning("publish to [%s] not sent, kept for retry", topic)
            self._undelivered[topic] = payload
            self._arm_retry_locked()
            return False

    # the caller holds _out_lock; the timer is assigned only after it started, and a timer that will not start is
    # logged once and tried again by the next publish
    def _arm_retry_locked(self):
        if self._retry_timer is not None:
            return
        timer = self._make_timer(RETRY_SECONDS, self._retry)
        try:
            timer.start()
        except Exception as e:
            if not self._retry_failure_logged:
                self._retry_failure_logged = True
                self._logger.warning("retry timer did not start, kept commands wait for the next publish: %s", e)
            return
        self._retry_failure_logged = False
        self._retry_timer = timer

    # the retry timer: resends every kept command under _out_lock, newest payload per topic, and re-arms while any remain
    def _retry(self):
        with self._out_lock:
            self._retry_timer = None
            for topic, payload in list(self._undelivered.items()):
                self._publish(topic, payload)
            self._logger.debug("retried the kept commands, %d still waiting", len(self._undelivered))
            if self._undelivered:
                self._arm_retry_locked()

    def _format_target(self, target):
        if target == 0.0:
            return "0"
        value = target * 1.8 + 32 if self.targetFahrenheit else target
        if self.targetWholeNumbers:
            return str(int(round(value)))
        return "%g" % round(value, 1)

    def _apply_target(self, target):
        with self._heater_lock:
            self._apply_target_locked(target)

    # the caller holds _heater_lock
    def _apply_target_locked(self, target):
        if target < 0:
            target = 0.0
        self._commanded_target = target
        if not self._readback_working():
            self.last_chamber_temp_target = target
        if self.heaterMode == "switch":
            self._publish(self.mqttRequestedStateTopic, self.stateOffValue if target == 0.0 else self.stateOnValue)
        elif self.heaterMode == "thermostat":
            if not self.mqttTargetTopic:
                self._logger.warning("thermostat mode is on but no target topic is set, nothing published")
                return
            self._publish(self.mqttTargetTopic, self._format_target(target))


    def on_temperatures_received(self, comm, parsed_temps):
        # self._logger.debug("on_temperatures_received: {}".format(parsed_temps))
        printer_keys = set(parsed_temps)
        chamber = dict()
        chamber["C"] = (self.last_chamber_temp, self.last_chamber_temp_target)

        parsed_temps.update(chamber)

        # the for statement takes one snapshot of the published definitions; each value is read once, since a settings save may evict it at any time
        max_age = self.readingMaxAge
        now = self._now()
        added = set()
        for key in self._reading_defs:
            entry = self._readings.get(key)
            if entry is None or key in parsed_temps:
                continue
            value, received = entry
            if now - received <= max_age:
                parsed_temps[key] = (value, None)
                added.add(key)

        # read the fan state once; a printer-supplied exhaust reading wins
        fan = self._fan_read
        if fan is not None and "exhaust" not in parsed_temps and now - fan[1] <= max_age:
            parsed_temps["exhaust"] = (fan[0], None)
            added.add("exhaust")

        # OctoPrint repeats a custom value forever, so a key no longer added is removed from the printer's record
        for key in self._injected - added:
            if key in printer_keys or self._drop_custom(comm, key):
                self._injected.discard(key)
        self._injected |= added
        # self._logger.debug("on_temperatures_received: {}".format(parsed_temps))
        return parsed_temps

    # True when the key was removed; a record of the wrong shape is ignored
    def _drop_custom(self, comm, key):
        custom = getattr(getattr(comm, "last_temperature", None), "_custom", None)
        if not isinstance(custom, dict):
            return False
        custom.pop(key, None)
        return True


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
                # an S word that is not a number is passed through to the printer, nothing published
                if s is None and self._has_s(cmd):
                    return None
                s = 255.0 if s is None else s
                percent = int(round(s / 255.0 * 100))
            self._fan_command(percent)
            return (None, )

        if gcode == "M141" and self.heaterMode != "off":
            self._logger.debug("__init__: hook_gcode_sending phase=[%s] cmd=[%s] cmd_type=[%s] gcode=[%s]", phase, cmd, cmd_type, gcode)
            value = self._parse_s(cmd)
            if value is None or self._refusal("set_target") is not None:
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
