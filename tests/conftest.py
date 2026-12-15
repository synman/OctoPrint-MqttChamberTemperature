import logging
import os
import sys
from collections import namedtuple

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import octoprint_mqttchambertemperature as m  # noqa: E402

_AUTO = object()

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

    def get_boolean(self, path, *args, **kwargs):
        return bool(self.get(path))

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

    def publish(self, topic, payload, **kw):
        self.published.append((topic, payload))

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


def make_plugin(settings=None, mqtt=_AUTO, printer=None):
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
    plugin.on_after_startup()
    return Rig(plugin, mqtt, printer, pm)


def deliver(plugin, topic, payload):
    plugin.on_mqtt_subscription(topic, payload)
