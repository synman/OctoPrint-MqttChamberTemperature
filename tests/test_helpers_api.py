import json
import logging
import math
from unittest import mock

import flask
import pytest
from octoprint.access.permissions import Permissions
from werkzeug.exceptions import HTTPException

import octoprint_mqttchambertemperature as m
from conftest import deliver, make_plugin

THERM = dict(heaterMode="thermostat", mqttTargetTopic="chamber/target")
SWITCH = dict(heaterMode="switch", mqttRequestedStateTopic="chamber/req", stateOnValue="on", stateOffValue="off")
FAN = dict(fanEnabled=True, fanSetTopic="fan/set")
TEMP = "t/temp"
STATE = "chamber/state"
HUM = "sensor/h"
FAN_STATE = "fan/state"


class FakeTimer(object):
    def __init__(self, seconds, fn):
        self.seconds = seconds
        self.function = fn
        self.cancelled = False

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True


def call(plugin, command, data, can=True):
    app = flask.Flask("test")
    with app.test_request_context(), mock.patch.object(Permissions.CONTROL, "can", return_value=can):
        return plugin.on_api_command(command, data)


def status_and_body(result):
    if isinstance(result, tuple):
        resp, status = result
    else:
        resp, status = result, 200
    return status, json.loads(resp.get_data(as_text=True))


# 1. set_target matches the M141 G-code path
@pytest.mark.parametrize("settings,topic", [(THERM, "chamber/target"), (SWITCH, "chamber/req")])
def test_set_target_publishes_what_m141_publishes(settings, topic):
    gcode = make_plugin(settings)
    gcode.plugin.hook_gcode_sending(None, "sending", "M141 S55", None, "M141")

    helper = make_plugin(settings)
    assert helper.plugin.helper_set_target(55) is True

    assert [t for t, _ in helper.mqtt.published] == [topic]
    assert helper.mqtt.published == gcode.mqtt.published
    assert helper.plugin.last_chamber_temp_target == gcode.plugin.last_chamber_temp_target == 55.0


# 2. set_fan matches the M106 path, and cancels a run-on
def test_set_fan_publishes_what_m106_publishes():
    gcode = make_plugin(FAN)
    gcode.plugin.hook_gcode_sending(None, "sending", "M106 P1 S128", None, "M106")

    helper = make_plugin(FAN)
    assert helper.plugin.helper_set_fan(50) is True

    assert helper.mqtt.published == [("fan/set", "50")]
    assert helper.mqtt.published == gcode.mqtt.published


def test_set_fan_rounds_to_whole_percent():
    rig = make_plugin(FAN)
    assert rig.plugin.helper_set_fan(50.6) is True
    assert rig.mqtt.published == [("fan/set", "51")]


def test_set_fan_during_run_on_cancels_the_run_on():
    rig = make_plugin(dict(FAN, fanRunOnMinutes=5, fanRunOnPercent=100))
    created = []

    def make_timer(seconds, fn):
        timer = FakeTimer(seconds, fn)
        created.append(timer)
        return timer

    rig.plugin._make_timer = make_timer
    rig.plugin._on_print_end_fan()
    run_on = created[0]
    assert rig.mqtt.published == [("fan/set", "100")]

    rig.mqtt.published.clear()
    assert rig.plugin.helper_set_fan(50) is True
    assert run_on.cancelled is True
    assert rig.mqtt.published == [("fan/set", "50")]

    rig.mqtt.published.clear()
    run_on.function()  # the late callback of the cancelled run-on
    assert rig.mqtt.published == []


# 3. off mode and inactive fan refuse and publish nothing
def test_set_target_refuses_in_mode_off():
    rig = make_plugin()
    assert rig.plugin.helper_set_target(55) is False
    assert rig.mqtt.published == []
    assert rig.plugin.last_chamber_temp_target == 0.0


@pytest.mark.parametrize("settings", [dict(), dict(fanEnabled=True, fanSetTopic=""), dict(fanEnabled=False, fanSetTopic="fan/set")])
def test_set_fan_refuses_when_fan_not_active(settings):
    rig = make_plugin(settings)
    assert rig.plugin.helper_set_fan(50) is False
    assert rig.mqtt.published == []
    assert rig.plugin.last_fan_commanded is None


# 4. junk, NaN and infinity raise ValueError and publish nothing
@pytest.mark.parametrize("junk", ["abc", "nan", "inf", "-inf", float("nan"), float("inf"), float("-inf")])
def test_set_target_rejects_junk_and_non_finite(junk):
    rig = make_plugin(THERM)
    with pytest.raises(ValueError):
        rig.plugin.helper_set_target(junk)
    assert rig.mqtt.published == []
    assert rig.plugin.last_chamber_temp_target == 0.0


@pytest.mark.parametrize("junk", ["abc", "nan", "inf", "-inf", float("nan"), float("inf"), float("-inf")])
def test_set_fan_rejects_junk_and_non_finite(junk):
    rig = make_plugin(FAN)
    with pytest.raises(ValueError):
        rig.plugin.helper_set_fan(junk)
    assert rig.mqtt.published == []
    assert rig.plugin.last_fan_commanded is None


# missing MQTT plugin: both helpers refuse and change nothing
def test_helpers_refuse_and_change_nothing_without_mqtt_plugin():
    rig = make_plugin(dict(THERM, **FAN), mqtt=None)
    assert rig.plugin.helper_set_target(55) is False
    assert rig.plugin.helper_set_fan(50) is False
    assert rig.plugin.last_chamber_temp_target == 0.0
    assert rig.plugin.last_fan_commanded is None


# 5. helper_state shape
def test_helper_state_with_no_messages():
    rig = make_plugin(dict(heaterMode="off", fanEnabled=True, readings=[dict(key="humidity", label="Humidity", topic=HUM, field="", fahrenheit=False)]))
    state = rig.plugin.helper_state()
    assert state == {
        "chamber": {"actual": None, "target": 0.0, "age": None},
        "heater": {"mode": "off", "state": None, "commanded": None, "undelivered": False},
        "readings": {"humidity": {"label": "Humidity", "value": None, "age": None, "fresh": False}},
        "fan": {"enabled": False, "percent": None, "commanded": None, "age": None, "undelivered": False},
    }


def test_helper_state_after_messages_and_is_json_safe():
    rig = make_plugin(dict(SWITCH, mqttStateTopic=STATE, mqttTempTopic=TEMP, mqttTargetTopic="",
                           **dict(FAN, fanStateTopic=FAN_STATE, fanStateField=""),
                           readings=[dict(key="humidity", label="Humidity", topic=HUM, field="", fahrenheit=False)]))
    with mock.patch.object(rig.plugin, "_now", return_value=1000.0):
        deliver(rig.plugin, STATE, b"on")
        deliver(rig.plugin, TEMP, b"42.5")
        deliver(rig.plugin, HUM, b"45.5")
        deliver(rig.plugin, FAN_STATE, b"40")
    rig.plugin.helper_set_target(45)
    rig.mqtt.published.clear()

    with mock.patch.object(rig.plugin, "_now", return_value=1012.36):
        state = rig.plugin.helper_state()
        assert json.loads(json.dumps(state)) == state

    assert state["chamber"] == {"actual": 42.5, "target": 45.0, "age": 12.4}
    assert state["heater"] == {"mode": "switch", "state": "on", "commanded": 45.0, "undelivered": False}
    assert state["readings"] == {"humidity": {"label": "Humidity", "value": 45.5, "age": 12.4, "fresh": True}}
    assert state["fan"] == {"enabled": True, "percent": 40.0, "commanded": None, "age": 12.4, "undelivered": False}


def test_helper_state_heater_state_is_none_outside_switch_mode():
    rig = make_plugin(THERM)
    rig.plugin.last_chamber_state = "on"
    assert rig.plugin.helper_state()["heater"] == {"mode": "thermostat", "state": None, "commanded": 0.0, "undelivered": False}


def test_helper_state_reports_commanded_fan_percent():
    rig = make_plugin(FAN)
    rig.plugin.helper_set_fan(50)
    assert rig.plugin.helper_state()["fan"]["commanded"] == 50


def test_helper_state_freshness_boundary_at_reading_max_age():
    rig = make_plugin(dict(FAN, fanStateTopic=FAN_STATE, fanStateField="",
                           readings=[dict(key="humidity", label="H", topic=HUM, field="", fahrenheit=False)]))
    with mock.patch.object(rig.plugin, "_now", return_value=1000.0):
        deliver(rig.plugin, HUM, b"45.5")
        deliver(rig.plugin, FAN_STATE, b"40")

    with mock.patch.object(rig.plugin, "_now", return_value=1300.0):
        state = rig.plugin.helper_state()
    assert state["readings"]["humidity"]["fresh"] is True
    assert state["fan"]["percent"] == 40.0

    with mock.patch.object(rig.plugin, "_now", return_value=1300.5):
        state = rig.plugin.helper_state()
    assert state["readings"]["humidity"] == {"label": "H", "value": 45.5, "age": 300.5, "fresh": False}
    assert state["fan"] == {"enabled": True, "percent": None, "commanded": None, "age": 300.5, "undelivered": False}


# 6. __plugin_load__ registers exactly the three helpers, bound to the implementation
def test_plugin_load_sets_plugin_helpers():
    m.__plugin_load__()
    helpers = m.__plugin_helpers__
    assert set(helpers) == {"state", "set_target", "set_fan"}
    impl = m.__plugin_implementation__
    assert helpers["state"] == impl.helper_state
    assert helpers["set_target"] == impl.helper_set_target
    assert helpers["set_fan"] == impl.helper_set_fan


# 7. API
def test_api_is_protected_and_declares_commands():
    rig = make_plugin()
    assert rig.plugin.is_api_protected() is True
    assert rig.plugin.get_api_commands() == {"set_target": ["target"], "set_fan": ["percent"]}


def test_api_get_returns_helper_state():
    rig = make_plugin(THERM)
    app = flask.Flask("test")
    with app.test_request_context():
        body = rig.plugin.on_api_get(None).get_json()
    assert body == rig.plugin.helper_state()


def test_api_command_forbidden_without_control_permission():
    rig = make_plugin(THERM)
    with pytest.raises(HTTPException) as exc:
        call(rig.plugin, "set_target", {"target": 45}, can=False)
    assert exc.value.code == 403
    assert rig.mqtt.published == []


def test_api_set_target_success_returns_state():
    rig = make_plugin(THERM)
    status, body = status_and_body(call(rig.plugin, "set_target", {"target": 45}))
    assert status == 200
    assert body["chamber"]["target"] == 45.0
    assert rig.mqtt.published == [("chamber/target", "45")]


def test_api_set_fan_success_returns_state():
    rig = make_plugin(FAN)
    status, body = status_and_body(call(rig.plugin, "set_fan", {"percent": 50}))
    assert status == 200
    assert body["fan"]["commanded"] == 50
    assert rig.mqtt.published == [("fan/set", "50")]


@pytest.mark.parametrize("command,data", [
    ("set_target", {"target": "abc"}),
    ("set_target", {"target": "nan"}),
    ("set_target", {}),
    ("set_fan", {"percent": "inf"}),
    ("set_fan", {}),
])
def test_api_bad_values_answer_400(command, data):
    rig = make_plugin(dict(THERM, **FAN))
    status, body = status_and_body(call(rig.plugin, command, data))
    assert status == 400
    assert body["error"]
    assert rig.mqtt.published == []


def test_api_unknown_command_answers_400():
    rig = make_plugin(THERM)
    status, body = status_and_body(call(rig.plugin, "reboot", {}))
    assert status == 400
    assert "reboot" in body["error"]


def test_api_heater_off_answers_409_with_reason():
    rig = make_plugin()
    status, body = status_and_body(call(rig.plugin, "set_target", {"target": 45}))
    assert status == 409
    assert body["error"] == "heater mode is off"
    assert rig.mqtt.published == []


def test_api_fan_not_enabled_answers_409_with_reason():
    rig = make_plugin()
    status, body = status_and_body(call(rig.plugin, "set_fan", {"percent": 50}))
    assert status == 409
    assert body["error"] == "exhaust fan is not enabled"
    assert rig.mqtt.published == []


def test_api_missing_mqtt_plugin_answers_409_with_reason():
    rig = make_plugin(THERM, mqtt=None)
    status, body = status_and_body(call(rig.plugin, "set_target", {"target": 45}))
    assert status == 409
    assert body["error"] == "the MQTT plugin is not available"


TAR = "chamber/read"


# empty target topics refuse with a reason and change nothing
def test_set_target_refuses_thermostat_without_target_topic():
    rig = make_plugin(dict(heaterMode="thermostat", mqttTargetTopic=""))
    assert rig.plugin.helper_set_target(45) is False
    assert rig.mqtt.published == []
    assert rig.plugin.last_chamber_temp_target == 0.0
    status, body = status_and_body(call(rig.plugin, "set_target", {"target": 45}))
    assert status == 409
    assert body["error"] == "no target topic is set"


def test_set_target_refuses_switch_without_requested_state_topic():
    rig = make_plugin(dict(heaterMode="switch", mqttRequestedStateTopic=""))
    assert rig.plugin.helper_set_target(45) is False
    assert rig.mqtt.published == []
    assert rig.plugin.last_chamber_temp_target == 0.0
    status, body = status_and_body(call(rig.plugin, "set_target", {"target": 45}))
    assert status == 409
    assert body["error"] == "no requested state topic is set"


# a non-finite value on any input is logged and the last good value and its time stay
NON_FINITE_CASES = []
for _name, _settings, _topic, _good, _bads in [
    ("temperature", dict(mqttTempTopic=TEMP), TEMP, b"42.5", [b"nan", b"inf"]),
    ("temperature jsonpath", dict(mqttTempTopic=TEMP, parseJson=True, jsonPath="$.t"), TEMP,
     b'{"t": 42.5}', [b'{"t": NaN}', b'{"t": Infinity}']),
    ("reading", dict(readings=[dict(key="humidity", label="H", topic=HUM, field="", fahrenheit=False)]), HUM,
     b"45.5", [b"nan", b"-inf"]),
    ("target read-back", dict(heaterMode="thermostat", mqttTargetTopic="chamber/target", targetReadTopic=TAR), TAR,
     b"45", [b"nan", b"inf"]),
    ("fan state", dict(fanEnabled=True, fanSetTopic="fan/set", fanStateTopic=FAN_STATE), FAN_STATE,
     b"40", [b"nan", b"inf"]),
]:
    for _bad in _bads:
        NON_FINITE_CASES.append(pytest.param(_settings, _topic, _good, _bad, id="{}-{!r}".format(_name, _bad)))


@pytest.mark.parametrize("settings,topic,good,bad", NON_FINITE_CASES)
def test_non_finite_message_is_logged_and_last_good_value_stays(caplog, settings, topic, good, bad):
    rig = make_plugin(settings)
    with mock.patch.object(rig.plugin, "_now", return_value=1000.0):
        deliver(rig.plugin, topic, good)
    with mock.patch.object(rig.plugin, "_now", return_value=1001.0):
        before = rig.plugin.helper_state()
        with caplog.at_level(logging.ERROR, logger="test"):
            deliver(rig.plugin, topic, bad)
        after = rig.plugin.helper_state()

    assert after == before
    assert json.dumps(after, allow_nan=False)
    assert any("handler failed" in r.getMessage() for r in caplog.records)
    temps = rig.plugin.on_temperatures_received(None, {})
    assert all(value is None or math.isfinite(value) for value, _ in temps.values())


# JSON booleans are not numbers for the helpers
@pytest.mark.parametrize("value", [True, False])
def test_helpers_reject_json_booleans(value):
    rig = make_plugin(dict(THERM, **FAN))
    with pytest.raises(ValueError):
        rig.plugin.helper_set_target(value)
    with pytest.raises(ValueError):
        rig.plugin.helper_set_fan(value)
    assert rig.mqtt.published == []
    assert rig.plugin.last_chamber_temp_target == 0.0
    assert rig.plugin.last_fan_commanded is None


def test_api_rejects_json_boolean_target_with_400():
    rig = make_plugin(THERM)
    status, body = status_and_body(call(rig.plugin, "set_target", {"target": True}))
    assert status == 400
    assert body["error"]
    assert rig.mqtt.published == []


# a JSON boolean fan state still reads as on or off
@pytest.mark.parametrize("payload,percent", [(b'{"on": true}', 100), (b'{"on": false}', 0)])
def test_fan_state_json_boolean_still_reads_as_on_or_off(payload, percent):
    rig = make_plugin(dict(FAN, fanStateTopic=FAN_STATE, fanStateField="$.on"))
    with mock.patch.object(rig.plugin, "_now", return_value=1000.0):
        deliver(rig.plugin, FAN_STATE, payload)
        state = rig.plugin.helper_state()
    assert state["fan"]["percent"] == percent
