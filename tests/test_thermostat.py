import logging
from unittest import mock

import pytest

from conftest import deliver, make_plugin

TEMP = "t/temp"
STATE = "t/state"
SET = "t/set"
TARGET = "t/target"
READ = "t/tr"


def thermostat(**extra):
    values = dict(mqttTempTopic=TEMP, mqttStateTopic=STATE, mqttRequestedStateTopic=SET,
                  mqttTargetTopic=TARGET, heaterMode="thermostat")
    values.update(extra)
    return values


def m141(rig, cmd):
    return rig.plugin.hook_gcode_sending(None, "queuing", cmd, None, "M141")


def test_thermostat_sends_target_and_never_the_requested_state():
    rig = make_plugin(thermostat())
    assert m141(rig, "M141 S55") == (None,)
    assert rig.mqtt.published == [(TARGET, "55")]
    assert rig.plugin.last_chamber_temp_target == 55.0
    assert all(topic != SET for topic, _ in rig.mqtt.published)


def test_zero_is_always_off_even_in_fahrenheit():
    rig = make_plugin(thermostat(targetFahrenheit=True))
    m141(rig, "M141 S0")
    assert rig.mqtt.published == [(TARGET, "0")]

    m141(rig, "M141 S55")
    assert rig.mqtt.published[-1] == (TARGET, "131")


def test_fractional_target_uses_python_rounding_when_not_whole_numbers():
    rig = make_plugin(thermostat(targetWholeNumbers=False))
    m141(rig, "M141 S55.25")
    assert rig.mqtt.published == [(TARGET, "%g" % round(55.25, 1))]


def test_temperature_messages_publish_nothing_in_thermostat_mode():
    for one_shot in (False, True):
        rig = make_plugin(thermostat(oneShotHeating=one_shot, heaterHysteresis=1.0))
        m141(rig, "M141 S55")
        rig.plugin.last_chamber_state = "on"

        base = len(rig.mqtt.published)
        deliver(rig.plugin, TEMP, b"40")
        deliver(rig.plugin, TEMP, b"60")
        assert rig.mqtt.published[base:] == []
        assert rig.printer.sent == []


def test_gcode_comment_and_fractional_s_parse():
    rig = make_plugin(thermostat(targetWholeNumbers=False))
    assert m141(rig, "M141 S40 ; comment") == (None,)
    assert rig.plugin.last_chamber_temp_target == 40.0

    m141(rig, "M141 S40.5")
    assert rig.plugin.last_chamber_temp_target == 40.5
    assert rig.mqtt.published[-1] == (TARGET, "%g" % round(40.5, 1))


def test_m141_without_s_or_with_s_only_in_comment_passes_through():
    rig = make_plugin(thermostat())
    assert m141(rig, "M141") is None
    assert m141(rig, "M141 ; S40") is None
    assert m141(rig, "M141 XS40") is None
    assert rig.mqtt.published == []


def test_s_without_space_after_m141_is_a_value():
    rig = make_plugin(thermostat())
    assert m141(rig, "M141S40") == (None,)
    assert rig.plugin.last_chamber_temp_target == 40.0
    assert rig.mqtt.published == [(TARGET, "40")]


def test_s_with_space_before_value_is_a_value():
    rig = make_plugin(thermostat())
    assert m141(rig, "M141 S 40") == (None,)
    assert rig.plugin.last_chamber_temp_target == 40.0


def test_other_gcodes_pass_through_in_thermostat_mode():
    rig = make_plugin(thermostat())
    assert rig.plugin.hook_gcode_sending(None, "queuing", "G1 S40", None, "G1") is None
    assert rig.mqtt.published == []


def test_negative_target_is_clamped_to_zero():
    rig = make_plugin(thermostat())
    m141(rig, "M141 S-5")
    assert rig.plugin.last_chamber_temp_target == 0.0
    assert rig.mqtt.published == [(TARGET, "0")]


def test_mode_off_passes_through_and_leaves_target_unchanged():
    rig = make_plugin({"heaterMode": "off", "mqttRequestedStateTopic": SET, "mqttTargetTopic": TARGET})
    assert m141(rig, "M141 S40") is None
    assert rig.mqtt.published == []
    assert rig.plugin.last_chamber_temp_target == 0.0


def test_read_back_plain_number_is_rounded_to_one_decimal():
    rig = make_plugin(thermostat(targetReadTopic=READ, targetReadField=""))
    deliver(rig.plugin, READ, b"48.26")
    assert rig.plugin.last_chamber_temp_target == 48.3


def test_read_back_jsonpath_value_becomes_target():
    rig = make_plugin(thermostat(targetReadTopic=READ, targetReadField="$.target"))
    deliver(rig.plugin, READ, b'{"target": 48}')
    assert rig.plugin.last_chamber_temp_target == 48.0


def test_read_back_fahrenheit_is_converted_to_celsius():
    rig = make_plugin(thermostat(targetReadTopic=READ, targetReadField="$.target", targetFahrenheit=True))
    deliver(rig.plugin, READ, b'{"target": 131}')
    assert rig.plugin.last_chamber_temp_target == 55.0


def test_read_back_fahrenheit_zero_is_not_converted():
    rig = make_plugin(thermostat(targetReadTopic=READ, targetReadField="$.target", targetFahrenheit=True))
    deliver(rig.plugin, READ, b'{"target": 0}')
    assert rig.plugin.last_chamber_temp_target == 0.0


def test_read_value_raises_when_jsonpath_has_no_match():
    rig = make_plugin(thermostat())
    with pytest.raises(ValueError):
        rig.plugin._read_value(b'{"x": 1}', "$.target")


def test_thermostat_subscribes_temp_and_read_back_only():
    rig = make_plugin(thermostat(targetReadTopic=READ))
    assert [t for t, _ in rig.mqtt.subscribed] == [TEMP, READ]


def test_switch_mode_subscribes_state_not_read_back():
    rig = make_plugin({"mqttTempTopic": TEMP, "mqttStateTopic": STATE, "heaterMode": "switch",
                       "targetReadTopic": READ})
    assert [t for t, _ in rig.mqtt.subscribed] == [TEMP, STATE]


def test_auto_off_in_thermostat_mode_publishes_zero_without_printer():
    rig = make_plugin(thermostat(heaterOffOnPrintEnd=True))
    m141(rig, "M141 S55")
    rig.plugin.on_event("PrintDone", {})
    assert rig.mqtt.published[-1] == (TARGET, "0")
    assert rig.printer.sent == []


def test_auto_off_publishes_once_across_cancel_and_fail():
    rig = make_plugin(thermostat(heaterOffOnPrintEnd=True))
    m141(rig, "M141 S55")
    rig.plugin.on_event("PrintCancelled", {})
    rig.plugin.on_event("PrintFailed", {})
    assert [p for p in rig.mqtt.published if p == (TARGET, "0")] == [(TARGET, "0")]
    assert rig.printer.sent == []


def test_auto_off_ignores_print_paused():
    rig = make_plugin(thermostat(heaterOffOnPrintEnd=True))
    m141(rig, "M141 S55")
    base = len(rig.mqtt.published)
    rig.plugin.on_event("PrintPaused", {})
    assert rig.mqtt.published[base:] == []


def test_auto_off_does_nothing_when_mode_off():
    rig = make_plugin({"heaterMode": "off", "heaterOffOnPrintEnd": True,
                       "mqttTargetTopic": TARGET, "mqttRequestedStateTopic": SET})
    rig.plugin.last_chamber_temp_target = 40.0
    rig.plugin.on_event("PrintDone", {})
    assert rig.plugin.last_chamber_temp_target == 40.0
    assert rig.mqtt.published == []
    assert rig.printer.sent == []


def test_empty_target_topic_publishes_nothing_and_warns(caplog):
    rig = make_plugin(thermostat(mqttTargetTopic=""))
    with caplog.at_level(logging.WARNING):
        assert m141(rig, "M141 S55") == (None,)
    assert rig.mqtt.published == []
    assert "no target topic" in caplog.text


def test_migrate_v2_controlheater_true_becomes_switch(caplog):
    rig = make_plugin({"controlHeater": True})
    with caplog.at_level(logging.INFO):
        rig.plugin.on_settings_migrate(3, 2)
    assert rig.plugin._settings.data["heaterMode"] == "switch"
    assert "controlHeater" not in rig.plugin._settings.data
    assert "Migrated to settings v3 from v2" in caplog.text


@pytest.mark.parametrize("stored", [True, "true", "True", "TRUE", "yes", "y", "1", 1])
def test_migrate_truthy_controlheater_means_switch(stored):
    rig = make_plugin({"controlHeater": stored})
    rig.plugin.on_settings_migrate(3, 2)
    assert rig.plugin._settings.data["heaterMode"] == "switch"


@pytest.mark.parametrize("stored", [False, None, "false"])
def test_migrate_falsy_controlheater_means_off(stored):
    rig = make_plugin({"controlHeater": stored})
    rig.plugin.on_settings_migrate(3, 2)
    assert rig.plugin._settings.data["heaterMode"] == "off"


def test_migrate_with_no_controlheater_stored_becomes_off():
    rig = make_plugin({})
    rig.plugin.on_settings_migrate(3, 2)
    assert rig.plugin._settings.data["heaterMode"] == "off"
    assert "controlHeater" not in rig.plugin._settings.data


def test_migrate_saves_settings_once():
    rig = make_plugin({"controlHeater": False})
    rig.plugin._settings.save = mock.Mock()
    rig.plugin.on_settings_migrate(3, 2)
    assert rig.plugin._settings.save.call_count == 1


def test_migrate_from_none_copies_mqtt_topic_to_temp_topic():
    rig = make_plugin({"mqttTopic": "x", "controlHeater": False})
    rig.plugin.on_settings_migrate(3, None)
    assert rig.plugin._settings.data["mqttTempTopic"] == "x"
    assert "mqttTopic" not in rig.plugin._settings.data


def test_migrate_from_none_without_mqtt_topic_leaves_temp_topic_alone():
    rig = make_plugin({"mqttTempTopic": "keep", "controlHeater": False})
    rig.plugin.on_settings_migrate(3, None)
    assert rig.plugin._settings.data["mqttTempTopic"] == "keep"


def test_migrate_from_v2_does_not_touch_old_topic():
    rig = make_plugin({"mqttTopic": "x", "mqttTempTopic": "keep", "controlHeater": False})
    rig.plugin.on_settings_migrate(3, 2)
    assert rig.plugin._settings.data["mqttTempTopic"] == "keep"


def test_invalid_heater_mode_behaves_as_off_and_warns(caplog):
    with caplog.at_level(logging.WARNING):
        rig = make_plugin({"heaterMode": "bogus", "mqttTempTopic": TEMP,
                           "mqttRequestedStateTopic": SET, "mqttTargetTopic": TARGET})
    assert rig.plugin.heaterMode == "off"
    assert "bogus" in caplog.text
    assert m141(rig, "M141 S40") is None
    assert rig.mqtt.published == []


def test_switch_mode_on_and_off_publish_state_values():
    rig = make_plugin({"heaterMode": "switch", "mqttRequestedStateTopic": SET,
                       "stateOnValue": "on", "stateOffValue": "off"})
    m141(rig, "M141 S40")
    m141(rig, "M141 S0")
    assert rig.mqtt.published == [(SET, "on"), (SET, "off")]


def test_switch_mode_auto_off_publishes_state_off_once_without_printer():
    rig = make_plugin({"heaterMode": "switch", "heaterOffOnPrintEnd": True,
                       "mqttRequestedStateTopic": SET, "stateOnValue": "on", "stateOffValue": "off"})
    m141(rig, "M141 S40")
    rig.plugin.on_event("PrintDone", {})
    rig.plugin.on_event("PrintFailed", {})
    assert [p for p in rig.mqtt.published if p == (SET, "off")] == [(SET, "off")]
    assert rig.printer.sent == []


def test_whole_numbers_round_rather_than_truncate():
    rig = make_plugin(thermostat())
    m141(rig, "M141 S55.6")
    assert rig.mqtt.published == [(TARGET, "56")]


def test_auto_off_disabled_leaves_target_alone():
    rig = make_plugin(thermostat(heaterOffOnPrintEnd=False))
    m141(rig, "M141 S55")
    rig.plugin.on_event("PrintDone", {})
    assert rig.mqtt.published == [(TARGET, "55")]
    assert rig.plugin.last_chamber_temp_target == 55.0


def test_migrate_from_v1_copies_topic():
    rig = make_plugin({"mqttTopic": "x", "mqttTempTopic": "keep", "controlHeater": False})
    rig.plugin.on_settings_migrate(3, 1)
    assert rig.plugin._settings.data["mqttTempTopic"] == "x"


@pytest.mark.parametrize("event", ["PrintDone", "PrintFailed", "PrintCancelled"])
def test_auto_off_fires_on_each_print_end_event_alone(event):
    rig = make_plugin(thermostat(heaterOffOnPrintEnd=True))
    m141(rig, "M141 S55")
    rig.plugin.on_event(event, {})
    assert rig.mqtt.published == [(TARGET, "55"), (TARGET, "0")]
