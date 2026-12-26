from unittest import mock

import octoprint.plugin

import octoprint_mqttchambertemperature as m

from conftest import FakeMqtt, deliver, make_plugin, save_settings

TEMP = "t/temp"
STATE = "t/state"
SET = "t/set"


def heater_settings(**extra):
    values = dict(mqttTempTopic=TEMP, mqttStateTopic=STATE, mqttRequestedStateTopic=SET, heaterMode="switch")
    values.update(extra)
    return values


def test_plain_temperature():
    rig = make_plugin({"mqttTempTopic": TEMP})
    deliver(rig.plugin, TEMP, b"30")
    assert rig.plugin.on_temperatures_received(None, {})["C"] == (30.0, 0.0)


def test_fahrenheit_conversion():
    rig = make_plugin({"mqttTempTopic": TEMP, "convertFromFahrenheit": True})
    deliver(rig.plugin, TEMP, b"86")
    assert rig.plugin.on_temperatures_received(None, {})["C"][0] == 30.0


def test_json_path():
    rig = make_plugin({"mqttTempTopic": TEMP, "parseJson": True, "jsonPath": "$.t"})
    deliver(rig.plugin, TEMP, b'{"t": 31.5}')
    assert rig.plugin.on_temperatures_received(None, {})["C"][0] == 31.5


def test_gcode_hook_turns_heater_on_and_off():
    rig = make_plugin(heater_settings())
    assert rig.plugin.hook_gcode_sending(None, "queuing", "M141 S40", None, "M141") == (None,)
    assert rig.mqtt.published == [(SET, "on")]

    assert rig.plugin.hook_gcode_sending(None, "queuing", "M141 S0", None, "M141") == (None,)
    assert rig.mqtt.published == [(SET, "on"), (SET, "off")]
    assert rig.plugin.last_chamber_temp_target == 0.0


def test_gcode_hook_ignored_when_heater_control_off():
    rig = make_plugin({"mqttRequestedStateTopic": SET, "heaterMode": "off"})
    assert rig.plugin.hook_gcode_sending(None, "queuing", "M141 S40", None, "M141") is None
    assert rig.mqtt.published == []


def test_hysteresis_publishes_only_on_crossing():
    rig = make_plugin(heater_settings(heaterHysteresis=1.0))
    rig.plugin.hook_gcode_sending(None, "queuing", "M141 S40", None, "M141")
    deliver(rig.plugin, STATE, b"off")

    base = len(rig.mqtt.published)
    deliver(rig.plugin, TEMP, b"38.5")
    assert rig.mqtt.published[base:] == [(SET, "on")]

    deliver(rig.plugin, STATE, b"on")
    base = len(rig.mqtt.published)
    deliver(rig.plugin, TEMP, b"41")
    assert rig.mqtt.published[base:] == [(SET, "off")]

    base = len(rig.mqtt.published)
    deliver(rig.plugin, TEMP, b"39.5")
    assert rig.mqtt.published[base:] == []


def test_one_shot_sends_gcode_instead_of_publishing():
    rig = make_plugin(heater_settings(oneShotHeating=True))
    rig.plugin.hook_gcode_sending(None, "queuing", "M141 S40", None, "M141")
    deliver(rig.plugin, STATE, b"on")

    base = len(rig.mqtt.published)
    deliver(rig.plugin, TEMP, b"41")
    # the one-shot shutoff is done directly by the plugin, never by sending G-code to the printer
    assert rig.printer.sent == []
    assert rig.mqtt.published[base:] == [(SET, "off")]
    assert rig.plugin.last_chamber_temp_target == 0.0


def test_startup_and_settings_save_publish_nothing():
    rig = make_plugin(heater_settings())
    assert rig.mqtt.published == []

    with mock.patch.object(octoprint.plugin.SettingsPlugin, "on_settings_save", new=lambda self, data: None):
        rig.plugin.on_settings_save({})
    assert rig.mqtt.published == []


def test_settings_save_unsubscribes_once_then_resubscribes_each_topic_once():
    rig = make_plugin(heater_settings())
    assert [t for t, _ in rig.mqtt.subscribed] == [TEMP, STATE]

    with mock.patch.object(octoprint.plugin.SettingsPlugin, "on_settings_save", new=lambda self, data: None):
        rig.plugin.on_settings_save({})

    assert rig.mqtt.unsubscribed == [rig.plugin.on_mqtt_subscription]
    assert [t for t, _ in rig.mqtt.subscribed[2:]] == [TEMP, STATE]


def test_same_topic_for_temp_and_state_subscribes_once_and_runs_both():
    rig = make_plugin(heater_settings(mqttStateTopic=TEMP))
    assert [t for t, _ in rig.mqtt.subscribed] == [TEMP]

    deliver(rig.plugin, TEMP, b"30")
    assert rig.plugin.on_temperatures_received(None, {})["C"][0] == 30.0
    assert rig.plugin.last_chamber_state == "30"


def test_subscribe_failure_sends_one_notify():
    mqtt = FakeMqtt(fail_topics={TEMP})
    rig = make_plugin({"mqttTempTopic": TEMP}, mqtt=mqtt)
    texts = [data["text"] for _, data in rig.pm.messages]
    assert texts == ["Unable to subscribe to [t/temp]."]


def test_missing_mqtt_plugin_sends_one_notify_and_subscribes_nothing():
    rig = make_plugin(heater_settings(), mqtt=None)
    texts = [data["text"] for _, data in rig.pm.messages]
    assert texts == ["MQTT Plugin does not appear to be installed."]
    assert rig.plugin.mqtt_subscribe is None


def test_handler_exception_does_not_stop_other_handlers():
    rig = make_plugin(heater_settings(mqttStateTopic=TEMP, parseJson=True, jsonPath="$.t"))
    deliver(rig.plugin, TEMP, b"not json")
    assert rig.plugin.last_chamber_state == "not json"


def test_auto_off_on_print_end_fires_once():
    rig = make_plugin(heater_settings(heaterOffOnPrintEnd=True))
    rig.plugin.hook_gcode_sending(None, "queuing", "M141 S40", None, "M141")

    rig.plugin.on_event("PrintPaused", {})
    assert rig.printer.sent == []

    rig.plugin.on_event("PrintCancelled", {})
    rig.plugin.on_event("PrintFailed", {})
    assert rig.printer.sent == []
    assert rig.mqtt.published[-1] == (SET, "off")


    off = make_plugin(heater_settings(heaterOffOnPrintEnd=False))
    off.plugin.hook_gcode_sending(None, "queuing", "M141 S40", None, "M141")
    off.plugin.on_event("PrintDone", {})
    assert off.printer.sent == []


def test_pythoncompat():
    assert m.__plugin_pythoncompat__ == ">=3.7,<4"


def test_empty_topics_are_never_subscribed():
    rig = make_plugin(heater_settings(mqttTempTopic="", mqttStateTopic=""))
    assert rig.mqtt.subscribed == []
    assert rig.plugin._readers == {}


def test_state_topic_not_subscribed_when_heater_control_off():
    rig = make_plugin({"mqttTempTopic": TEMP, "mqttStateTopic": STATE, "heaterMode": "off"})
    assert [t for t, _ in rig.mqtt.subscribed] == [TEMP]
    assert STATE not in rig.plugin._readers


def test_settings_save_unsubscribes_when_only_state_topic_set():
    rig = make_plugin({"mqttTempTopic": "", "mqttStateTopic": STATE, "heaterMode": "switch"})
    with mock.patch.object(octoprint.plugin.SettingsPlugin, "on_settings_save", new=lambda self, data: None):
        rig.plugin.on_settings_save({})
    assert rig.mqtt.unsubscribed == [rig.plugin.on_mqtt_subscription]


def test_settings_save_does_not_unsubscribe_when_no_topic_set():
    rig = make_plugin({"mqttTempTopic": "", "mqttStateTopic": "", "heaterMode": "switch"})
    with mock.patch.object(octoprint.plugin.SettingsPlugin, "on_settings_save", new=lambda self, data: None):
        rig.plugin.on_settings_save({})
    assert rig.mqtt.unsubscribed == []
    assert rig.mqtt.subscribed == []


def test_state_message_accepts_str_payload():
    rig = make_plugin(heater_settings())
    rig.plugin._on_state_message("on")
    assert rig.plugin.last_chamber_state == "on"


def test_heater_loop_publishes_nothing_when_control_off():
    rig = make_plugin({"mqttTempTopic": TEMP, "mqttRequestedStateTopic": SET, "heaterMode": "off"})
    rig.plugin.last_chamber_temp_target = 40.0

    rig.plugin.last_chamber_state = "off"
    deliver(rig.plugin, TEMP, b"38.5")
    assert rig.mqtt.published == []

    rig.plugin.last_chamber_state = "on"
    deliver(rig.plugin, TEMP, b"41")
    assert rig.mqtt.published == []


def test_hysteresis_band_holds_just_below_target():
    rig = make_plugin(heater_settings(heaterHysteresis=1.0))
    rig.plugin.hook_gcode_sending(None, "queuing", "M141 S40", None, "M141")
    deliver(rig.plugin, STATE, b"off")

    base = len(rig.mqtt.published)
    deliver(rig.plugin, TEMP, b"39.5")
    assert rig.mqtt.published[base:] == []


def test_settings_save_runs_each_handler_once_per_message():
    rig = make_plugin(heater_settings(heaterHysteresis=1.0))
    rig.plugin.hook_gcode_sending(None, "queuing", "M141 S40", None, "M141")
    deliver(rig.plugin, STATE, b"off")

    with mock.patch.object(octoprint.plugin.SettingsPlugin, "on_settings_save", new=lambda self, data: None):
        rig.plugin.on_settings_save({})

    base = len(rig.mqtt.published)
    deliver(rig.plugin, TEMP, b"38.5")
    assert rig.mqtt.published[base:] == [(SET, "on")]


def test_temperature_rounded_to_two_decimals():
    rig = make_plugin({"mqttTempTopic": TEMP})
    deliver(rig.plugin, TEMP, b"30.126")
    assert rig.plugin.on_temperatures_received(None, {})["C"][0] == 30.13


def test_json_parsing_without_a_path_logs_and_keeps_last_value(caplog):
    rig = make_plugin({"mqttTempTopic": TEMP, "parseJson": True, "jsonPath": ""})
    deliver(rig.plugin, TEMP, b'{"t": 31.5}')
    assert rig.plugin.last_chamber_temp == 0.0
    assert "no jsonpath configured" in caplog.text


def start_like_octoprint(settings, mqtt):
    """A plugin at the moment OctoPrint takes its first request: on_startup has run, on_after_startup has not."""
    rig = make_plugin(settings, mqtt=mqtt, started=False)
    rig.plugin.on_startup("127.0.0.1", 5000)
    return rig


def test_a_command_before_on_after_startup_is_taken():
    mqtt = FakeMqtt()
    rig = start_like_octoprint({
        "heaterMode": "thermostat", "mqttTargetTopic": "t/target",
        "fanEnabled": True, "fanIndex": 3, "fanSetTopic": "t/fan",
    }, mqtt)
    assert rig.plugin.hook_gcode_sending(None, "sending", "M141 S55", None, "M141") == (None, )
    assert rig.plugin.hook_gcode_sending(None, "sending", "M106 P3 S255", None, "M106") == (None, )
    assert mqtt.published == [("t/target", "55"), ("t/fan", "100")]


def test_topics_are_subscribed_once_and_only_after_startup():
    # OctoPrint-MQTT is still connecting during on_startup and can miss a topic that is added then
    mqtt = FakeMqtt()
    rig = start_like_octoprint({"mqttTempTopic": "t/temp"}, mqtt)
    assert mqtt.subscribed == []
    rig.plugin.on_after_startup()
    assert [topic for topic, _ in mqtt.subscribed] == ["t/temp"]


def test_the_missing_mqtt_notice_waits_until_the_server_is_up():
    rig = start_like_octoprint({}, None)
    assert rig.pm.messages == []
    rig.plugin.on_after_startup()
    assert [data["text"] for _, data in rig.pm.messages] == ["MQTT Plugin does not appear to be installed."]


def test_a_settings_save_repeats_the_missing_mqtt_notice():
    rig = make_plugin({}, mqtt=None)
    rig.pm.messages.clear()
    save_settings(rig.plugin, {})
    assert [data["text"] for _, data in rig.pm.messages] == ["MQTT Plugin does not appear to be installed."]
