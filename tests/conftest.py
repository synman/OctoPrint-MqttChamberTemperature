import logging
import os
import sys
from collections import namedtuple
from unittest import mock

import octoprint.plugin

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import octoprint_mqttchambertemperature as m  # noqa: E402

_AUTO = object()

# octoprint.settings.valid_boolean_trues
VALID_BOOLEAN_TRUES = {"true", "yes", "y", "1"}

Rig = namedtuple("Rig", "plugin mqtt printer pm")


def _parse_number(convert, value):
    # OctoPrint returns None for a blank or non-numeric value rather than raising
    if value is None:
        return None
    try:
        return convert(value)
    except (TypeError, ValueError):
        return None


class FakeSettings(object):
    def __init__(self, values):
        self.data = dict(values)

    def get(self, path, *args, **kwargs):
        return self.data.get(path[0])

    # the same rules as OctoPrint's settings: None is False, numbers are true when non-zero, text is true from valid_boolean_trues
    def get_boolean(self, path, *args, **kwargs):
        value = self.get(path)
        if value is None:
            return False
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value != 0
        if isinstance(value, str):
            return value.lower() in VALID_BOOLEAN_TRUES
        return True

    def get_float(self, path, *args, **kwargs):
        return _parse_number(float, self.get(path))

    def get_int(self, path, *args, **kwargs):
        return _parse_number(int, self.get(path))

    def set(self, path, value, *args, **kwargs):
        self.data[path[0]] = value

    def remove(self, path, *args, **kwargs):
        self.data.pop(path[0], None)

    def save(self, *args, **kwargs):
        pass


class FakeMqtt(object):
    def __init__(self, fail_topics=None):
        self.published = []
        self.subscribed = []
        self.unsubscribed = []
        self.fail_topics = set(fail_topics or [])
        # connected False: publish returns False and records nothing, as the MQTT plugin does while the broker is down
        self.connected = True
        # an optional exception to raise from publish
        self.error = None

    # the real signature of octoprint_mqtt's mqtt_publish; the plugin must always pass retained=False
    def publish(self, topic, payload, retained=None, qos=None, allow_queueing=False, raw_data=False):
        if retained is not False:
            raise AssertionError("publish must pass retained=False, got {!r}".format(retained))
        # every command goes out at QoS 1, so paho re-sends it after a reconnect
        if qos != 1:
            raise AssertionError("publish must pass qos=1, got {!r}".format(qos))
        if self.error is not None:
            raise self.error
        if not self.connected:
            return False
        self.published.append((topic, payload))
        return True

    def subscribe(self, topic, callback, **kw):
        if topic in self.fail_topics:
            raise RuntimeError("subscribe refused for {}".format(topic))
        self.subscribed.append((topic, callback))

    def unsubscribe(self, callback, **kw):
        self.unsubscribed.append(callback)


class FakePrinter(object):
    def __init__(self):
        self.sent = []

    def commands(self, cmd, *args, **kwargs):
        self.sent.append(cmd)


class FakePluginManager(object):
    def __init__(self, mqtt):
        self.mqtt = mqtt
        self.messages = []

    def get_helpers(self, name, *helpers, **kwargs):
        if self.mqtt is None:
            return None
        return {
            "mqtt_publish": self.mqtt.publish,
            "mqtt_subscribe": self.mqtt.subscribe,
            "mqtt_unsubscribe": self.mqtt.unsubscribe,
        }

    def send_plugin_message(self, identifier, data):
        self.messages.append((identifier, data))


def make_plugin(settings=None, mqtt=_AUTO, printer=None, started=True):
    if mqtt is _AUTO:
        mqtt = FakeMqtt()
    if printer is None:
        printer = FakePrinter()
    pm = FakePluginManager(mqtt)

    plugin = m.MqttChamberTempPlugin()
    plugin._logger = logging.getLogger("test")
    defaults = dict(plugin.get_settings_defaults())
    defaults.update(settings or {})

    plugin._settings = FakeSettings(defaults)
    plugin._printer = printer
    plugin._plugin_manager = pm
    plugin._identifier = "mqttchambertemperature"
    if started:
        # the order OctoPrint calls them in
        plugin.on_startup("127.0.0.1", 5000)
        plugin.on_after_startup()
    return Rig(plugin, mqtt, printer, pm)


def deliver(plugin, topic, payload):
    plugin.on_mqtt_subscription(topic, payload)


def save_settings(plugin, changes):
    """Run the plugin's real on_settings_save; only OctoPrint's base persistence is replaced, by a merge into the fake settings."""
    def merge(target, data):
        target._settings.data.update(data)
    with mock.patch("octoprint.plugin.SettingsPlugin.on_settings_save", side_effect=merge):
        plugin.on_settings_save(changes)
