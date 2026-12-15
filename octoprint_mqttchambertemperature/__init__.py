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

import octoprint.plugin
import json
import re
from jsonpath_ng import jsonpath, parse

class MqttChamberTempPlugin(octoprint.plugin.SettingsPlugin,
                              octoprint.plugin.TemplatePlugin,
                              octoprint.plugin.AssetPlugin,
                              octoprint.plugin.SimpleApiPlugin,
                              octoprint.plugin.StartupPlugin,
                              octoprint.plugin.EventHandlerPlugin,
                              octoprint.plugin.RestartNeedingPlugin):

    def __init__(self): 
        self.settingsVersion = 3

        self.mqtt_publish = None
        self.mqtt_subscribe = None
        self.mqtt_unsubscribe = None

        # topic -> list of handler(message) callables
        self._readers = {}

        self.last_chamber_temp = 0.0
        self.last_chamber_temp_target = 0.0
        self.last_chamber_state = ""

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
            jsonPath = ""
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
        self.heaterHysteresis = self._settings.get_float(["heaterHysteresis"])
        self.oneShotHeating = self._settings.get_boolean(["oneShotHeating"])
        self.heaterOffOnPrintEnd = self._settings.get_boolean(["heaterOffOnPrintEnd"])

        self.stateOnValue = self._settings.get(["stateOnValue"])
        self.stateOffValue = self._settings.get(["stateOffValue"])

        self.parseJson = self._settings.get_boolean(["parseJson"])
        self.jsonPath = self._settings.get(["jsonPath"])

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

        self._readers = {}
        self._add_reader(self.mqttTempTopic, self._on_temp_message)
        if self.heaterMode == "switch":
            self._add_reader(self.mqttStateTopic, self._on_state_message)
        if self.heaterMode == "thermostat":
            self._add_reader(self.targetReadTopic, self._on_target_message)
        if self.mqtt_subscribe is not None:
            for topic in self._readers:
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


    # ~ SimpleApiPlugin
    def on_api_get(self, request):
        return "this space intentionally left blank (for now)\n"


    def on_mqtt_subscription(self, topic, message, retained=None, qos=None, *args, **kwargs):
        self._logger.debug("Received message for {topic}: {message}".format(**locals()))

        for handler in self._readers.get(topic, []):
            try:
                handler(message)
            except Exception:
                self._logger.exception("handler failed for topic [{}]".format(topic))

    def _add_reader(self, topic, handler):
        if not topic:
            return
        self._readers.setdefault(topic, []).append(handler)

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

            temperature = float(match[0].value)
        else:
            temperature = float(message)

        if self.convertFromFahrenheit:
            temperature = (temperature - 32.0) / 1.8

        self.last_chamber_temp = round(temperature, 2)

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

    def _on_target_message(self, message):
        target = self._read_value(message, self.targetReadField)
        if self.targetFahrenheit and target != 0:
            target = (target - 32.0) / 1.8
        self.last_chamber_temp_target = round(target, 1)

    def _read_value(self, message, field):
        text = message.decode("utf-8") if isinstance(message, bytes) else message
        if not field:
            return float(text)
        matches = parse(field).find(json.loads(text))
        if len(matches) == 0:
            raise ValueError("the jsonpath {expr} does not match in {msg}".format(expr=field, msg=text))
        return float(matches[0].value)

    def _parse_s(self, cmd):
        match = re.search(r"(?<![A-Za-z])S\s*(-?\d+(?:\.\d+)?)", cmd.split(";")[0])
        return float(match.group(1)) if match else None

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
        # self._logger.debug("on_temperatures_received: {}".format(parsed_temps))
        return parsed_temps


    def hook_gcode_sending(self, comm_instance, phase, cmd, cmd_type, gcode, *args, **kwargs):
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