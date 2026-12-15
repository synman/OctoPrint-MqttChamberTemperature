import logging
import threading
import time

import pytest
from octoprint.events import Events
from octoprint.util.comm import TemperatureRecord

import octoprint_mqttchambertemperature as m

from conftest import deliver, make_plugin, save_settings
from test_fan import FakeTimer, fan_settings, send

TARGET = "chamber/target"
REQ = "chamber/req"
FSET = "f/set"
FSET2 = "f/other"
HEAT = dict(heaterMode="thermostat", mqttTargetTopic=TARGET, heaterOffOnPrintEnd=True)
SWITCH_SETTINGS = dict(mqttTempTopic="t/temp", mqttStateTopic="chamber/state", mqttRequestedStateTopic=REQ,
                       heaterMode="switch", stateOnValue="on", stateOffValue="off")


def retry_timers(timers):
    return [t for t in timers if t.seconds == m.RETRY_SECONDS]


def live_retry(timers):
    return [t for t in retry_timers(timers) if t.started and not t.cancelled and not t.fired]


class Factory(object):
    """Records every timer the plugin makes, through the plugin's own _make_timer seam."""

    def __init__(self, plugin, start_error=None):
        self.timers = []
        self.start_error = start_error
        plugin._make_timer = self

    def __call__(self, seconds, fn):
        timer = FakeTimer(seconds, fn)
        if self.start_error is not None:
            def boom():
                raise self.start_error
            timer.start = boom
        self.timers.append(timer)
        return timer


def heater_rig(**extra):
    settings = dict(HEAT)
    settings.update(extra)
    return make_plugin(settings)


def heat_to(rig, value):
    assert rig.plugin.helper_set_target(value) is True


def reconnect_and_retry(rig, factory):
    rig.mqtt.connected = True
    for timer in live_retry(factory.timers):
        timer.fire()


# ---- 1. delivery: a command lost while the broker is down reaches it after reconnect

def test_thermostat_zero_lost_at_print_end_arrives_after_reconnect():
    rig = heater_rig()
    factory = Factory(rig.plugin)
    heat_to(rig, 55)
    rig.mqtt.connected = False
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert rig.mqtt.published == [(TARGET, "55")]
    assert rig.plugin._undelivered == {TARGET: "0"}

    reconnect_and_retry(rig, factory)
    assert rig.mqtt.published[-1] == (TARGET, "0")
    assert rig.plugin._undelivered == {}


def test_run_on_off_lost_at_expiry_arrives_after_reconnect():
    rig = make_plugin(fan_settings(fanRunOnMinutes=10))
    factory = Factory(rig.plugin)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert rig.mqtt.published == [(FSET, "100")]

    rig.mqtt.connected = False
    factory.timers[0].fire()
    assert rig.plugin._undelivered == {FSET: "0"}
    assert rig.plugin.helper_state()["fan"]["undelivered"] is True

    reconnect_and_retry(rig, factory)
    assert rig.mqtt.published == [(FSET, "100"), (FSET, "0")]
    assert rig.plugin.helper_state()["fan"]["undelivered"] is False


def test_fifty_five_then_zero_while_down_delivers_only_zero():
    rig = heater_rig()
    factory = Factory(rig.plugin)
    rig.mqtt.connected = False
    heat_to(rig, 55)
    heat_to(rig, 0)
    assert rig.plugin._undelivered == {TARGET: "0"}

    reconnect_and_retry(rig, factory)
    assert rig.mqtt.published == [(TARGET, "0")]


def test_command_sent_after_reconnect_before_retry_is_not_overwritten_by_older_one():
    rig = heater_rig()
    factory = Factory(rig.plugin)
    rig.mqtt.connected = False
    heat_to(rig, 55)
    rig.mqtt.connected = True
    heat_to(rig, 40)
    assert rig.plugin._undelivered == {}

    for timer in live_retry(factory.timers):
        timer.fire()
    assert rig.mqtt.published == [(TARGET, "40")]


def test_one_retry_timer_however_many_sends_fail():
    rig = heater_rig()
    factory = Factory(rig.plugin)
    rig.mqtt.connected = False
    heat_to(rig, 55)
    heat_to(rig, 40)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert len(retry_timers(factory.timers)) == 1
    assert len(live_retry(factory.timers)) == 1


def test_retry_timer_is_five_seconds_and_started():
    rig = heater_rig()
    factory = Factory(rig.plugin)
    rig.mqtt.connected = False
    heat_to(rig, 55)
    timer = retry_timers(factory.timers)[0]
    assert timer.seconds == 5 == m.RETRY_SECONDS
    assert timer.started is True


def test_retry_timer_is_rearmed_while_the_broker_stays_down():
    rig = heater_rig()
    factory = Factory(rig.plugin)
    rig.mqtt.connected = False
    heat_to(rig, 55)
    live_retry(factory.timers)[0].fire()
    assert rig.plugin._undelivered == {TARGET: "55"}
    assert len(live_retry(factory.timers)) == 1


def test_all_delivered_is_logged_once(caplog):
    rig = heater_rig()
    factory = Factory(rig.plugin)
    rig.mqtt.connected = False
    heat_to(rig, 55)
    with caplog.at_level(logging.INFO):
        reconnect_and_retry(rig, factory)
    assert caplog.text.count("all undelivered commands delivered") == 1


def test_publish_returns_true_when_sent_and_none_counts_as_sent():
    rig = heater_rig()
    rig.plugin.mqtt_publish = lambda topic, payload, **kw: None
    assert rig.plugin._publish(TARGET, "5") is True
    assert rig.plugin._undelivered == {}


def test_publish_never_passes_queueing_or_retain_flags():
    rig = heater_rig()
    calls = []

    def spy(topic, payload, **kw):
        calls.append(kw)
        return True

    rig.plugin.mqtt_publish = spy
    rig.plugin._publish(TARGET, "5")
    assert calls == [dict(retained=False, qos=1)]


def test_raising_publish_is_logged_once_with_the_error_and_not_kept(caplog):
    rig = heater_rig()
    factory = Factory(rig.plugin)
    rig.mqtt.error = RuntimeError("invalid topic")
    with caplog.at_level(logging.WARNING):
        assert rig.plugin._publish(TARGET, "55") is False
        assert rig.plugin._publish(TARGET, "56") is False
    assert rig.plugin._undelivered == {}
    assert retry_timers(factory.timers) == []
    lines = [r for r in caplog.records if "raised, not kept" in r.getMessage()]
    assert len(lines) == 1
    assert "invalid topic" in lines[0].getMessage()
    assert lines[0].exc_info is None


def test_raising_publish_drops_the_kept_command_for_its_topic():
    rig = heater_rig()
    rig.mqtt.connected = False
    heat_to(rig, 55)
    assert rig.plugin._undelivered == {TARGET: "55"}
    rig.mqtt.connected = True
    rig.mqtt.error = RuntimeError("wildcard in topic")
    heat_to(rig, 40)
    assert rig.plugin._undelivered == {}


def test_raising_publish_is_logged_again_after_it_succeeds_once(caplog):
    rig = heater_rig()
    rig.mqtt.error = RuntimeError("bad")
    with caplog.at_level(logging.WARNING):
        rig.plugin._publish(TARGET, "1")
        rig.mqtt.error = None
        rig.plugin._publish(TARGET, "2")
        rig.mqtt.error = RuntimeError("bad")
        rig.plugin._publish(TARGET, "3")
    assert len([r for r in caplog.records if "raised, not kept" in r.getMessage()]) == 2


def test_missing_mqtt_plugin_stores_nothing_and_returns_false(caplog):
    rig = heater_rig()
    rig.plugin.mqtt_publish = None
    with caplog.at_level(logging.WARNING):
        assert rig.plugin._publish(TARGET, "55") is False
    assert rig.plugin._undelivered == {}
    assert "MQTT plugin not available" in caplog.text


def test_all_delivered_is_logged_once_across_two_topics(caplog):
    rig = make_plugin(dict(HEAT, **fan_settings(fanRunOnMinutes=10)))
    factory = Factory(rig.plugin)
    rig.mqtt.connected = False
    heat_to(rig, 55)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert set(rig.plugin._undelivered) == {TARGET, FSET}
    with caplog.at_level(logging.INFO):
        reconnect_and_retry(rig, factory)
    assert caplog.text.count("all undelivered commands delivered") == 1
    assert rig.plugin._undelivered == {}


def test_publish_reports_false_when_stored_and_warns_once(caplog):
    rig = heater_rig()
    rig.mqtt.connected = False
    with caplog.at_level(logging.WARNING):
        assert rig.plugin._publish(TARGET, "55") is False
        assert rig.plugin._publish(TARGET, "56") is False
    assert caplog.text.count("not sent, kept for retry") == 1
    assert rig.plugin._undelivered == {TARGET: "56"}


# ---- 2. shutdown drops everything and later events send nothing

def test_shutdown_drops_undelivered_and_cancels_retry():
    rig = heater_rig()
    factory = Factory(rig.plugin)
    rig.mqtt.connected = False
    heat_to(rig, 55)
    rig.plugin.on_shutdown()
    assert rig.plugin._undelivered == {}
    assert rig.plugin._stopped is True
    assert all(t.cancelled for t in retry_timers(factory.timers))


def test_shutdown_publishes_nothing():
    rig = heater_rig()
    rig.plugin.on_shutdown()
    assert rig.mqtt.published == []


def test_after_shutdown_nothing_is_sent_and_nothing_is_kept_even_when_broker_returns():
    rig = make_plugin(dict(HEAT, **fan_settings(fanRunOnMinutes=10)))
    factory = Factory(rig.plugin)
    heat_to(rig, 55)
    rig.plugin.on_shutdown()
    before = list(rig.mqtt.published)

    rig.plugin.on_event(Events.PRINT_DONE, {})
    rig.plugin.on_event(Events.PRINT_STARTED, {})
    rig.plugin._retry()
    assert rig.plugin._publish(TARGET, "9") is False
    assert rig.plugin.helper_set_target(40) is False
    assert rig.plugin.helper_set_fan(50) is False
    send(rig, "M106 P1 S128", "M106")
    assert rig.mqtt.published == before
    assert rig.plugin._undelivered == {}
    assert factory.timers == []


def test_refusal_after_shutdown_has_its_own_reason():
    rig = heater_rig()
    rig.plugin.on_shutdown()
    assert rig.plugin._refusal("set_target") == "the plugin is shutting down"


# ---- 3. heater failure does not stop the run-on

def test_failed_heater_message_does_not_stop_the_fan_run_on():
    rig = make_plugin(dict(HEAT, **fan_settings(fanRunOnMinutes=10)))
    factory = Factory(rig.plugin)
    heat_to(rig, 40)
    rig.mqtt.error = RuntimeError("broker gone")
    rig.plugin.on_event(Events.PRINT_DONE, {})
    # a raise is not kept, so only the refused-then-stored path would be retried; the run-on still starts
    assert rig.plugin._undelivered == {}
    assert rig.plugin._run_on_timer is factory.timers[-1]
    assert factory.timers[-1].started is True


# ---- 4. forced interleaving: set_target in one thread, print end in another

def test_set_target_and_print_end_interleaved_end_with_state_and_last_message_agreeing():
    rig = heater_rig()
    plugin = rig.plugin
    entered = threading.Event()
    release = threading.Event()
    inner = rig.mqtt.publish

    def paused(topic, payload, **kw):
        if topic == TARGET and payload == "55":
            entered.set()
            release.wait(5)
        return inner(topic, payload, **kw)

    plugin.mqtt_publish = paused
    heat = threading.Thread(target=plugin.helper_set_target, args=(55,))
    heat.start()
    assert entered.wait(5)

    # the print end needs the heater state the set_target is still writing, so it waits behind it
    done = threading.Thread(target=plugin.on_event, args=(Events.PRINT_DONE, {}))
    done.start()
    done.join(0.2)
    assert done.is_alive()

    release.set()
    heat.join(5)
    done.join(5)
    assert not heat.is_alive() and not done.is_alive()

    assert rig.mqtt.published == [(TARGET, "55"), (TARGET, "0")]
    assert plugin.last_chamber_temp_target == 0.0
    assert plugin._commanded_target == 0.0


def test_print_end_decision_is_not_overwritten_by_a_command_made_after_it():
    # the print end checks the target, then is held before it acts; a set_target must wait for it, so the later 55 is the last word
    rig = heater_rig()
    plugin = rig.plugin
    heat_to(rig, 40)
    paused = threading.Event()
    release = threading.Event()

    class HoldAtInfo(object):
        def __init__(self, inner):
            self.inner = inner
            self.held = False

        def info(self, msg, *args, **kwargs):
            if not self.held:
                self.held = True
                paused.set()
                release.wait(5)
            self.inner.info(msg, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self.inner, name)

    plugin._logger = HoldAtInfo(plugin._logger)
    done = threading.Thread(target=plugin.on_event, args=(Events.PRINT_DONE, {}))
    done.start()
    assert paused.wait(5)

    heat = threading.Thread(target=plugin.helper_set_target, args=(55,))
    heat.start()
    heat.join(0.2)
    assert heat.is_alive(), "set_target ran inside the print end"

    release.set()
    done.join(5)
    heat.join(5)
    assert not done.is_alive() and not heat.is_alive()
    assert rig.mqtt.published == [(TARGET, "40"), (TARGET, "0"), (TARGET, "55")]
    assert plugin.last_chamber_temp_target == 55.0
    assert plugin._commanded_target == 55.0


def test_print_end_turns_off_when_only_the_shown_target_is_above_zero():
    # the thermostat reports 48 (someone set it there); the plugin commanded 0, but the shown target still counts
    rig = make_plugin(dict(HEAT, targetReadTopic="chamber/read", targetReadField=""))
    deliver(rig.plugin, "chamber/read", b"48")
    assert rig.plugin._commanded_target == 0.0
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert rig.mqtt.published == [(TARGET, "0")]


# ---- 5b. a save never publishes; a kept command the settings no longer mean becomes its topic's off

def test_switch_mode_kept_on_becomes_off_when_the_save_changes_to_thermostat():
    rig = make_plugin(dict(SWITCH_SETTINGS))
    factory = Factory(rig.plugin)
    rig.mqtt.connected = False
    heat_switch = rig.plugin.hook_gcode_sending(None, "queuing", "M141 S40", None, "M141")
    assert heat_switch == (None,)
    assert rig.plugin._undelivered == {REQ: "on"}

    save_settings(rig.plugin, dict(heaterMode="thermostat", mqttTargetTopic=TARGET))
    assert rig.mqtt.published == []
    assert rig.plugin._undelivered == {REQ: "off"}
    assert rig.plugin._commanded_target == 0.0

    reconnect_and_retry(rig, factory)
    assert rig.mqtt.published == [(REQ, "off")]


def test_switch_kept_on_becomes_off_when_the_save_moves_the_state_topic():
    rig = make_plugin(dict(SWITCH_SETTINGS))
    factory = Factory(rig.plugin)
    rig.mqtt.connected = False
    rig.plugin.hook_gcode_sending(None, "queuing", "M141 S40", None, "M141")

    save_settings(rig.plugin, dict(mqttRequestedStateTopic="chamber/other"))
    assert rig.plugin._undelivered == {REQ: "off"}

    reconnect_and_retry(rig, factory)
    assert rig.mqtt.published == [(REQ, "off")]


def test_thermostat_kept_target_becomes_zero_when_the_save_changes_to_switch():
    rig = make_plugin(dict(HEAT))
    factory = Factory(rig.plugin)
    rig.mqtt.connected = False
    heat_to(rig, 55)
    assert rig.plugin._undelivered == {TARGET: "55"}

    save_settings(rig.plugin, dict(heaterMode="switch", mqttRequestedStateTopic=REQ, stateOnValue="on", stateOffValue="off"))
    assert rig.plugin._undelivered == {TARGET: "0"}
    assert rig.plugin._commanded_target == 0.0
    assert rig.plugin.last_chamber_temp_target == 0.0

    reconnect_and_retry(rig, factory)
    assert rig.mqtt.published == [(TARGET, "0")]


def test_kept_heater_command_is_zeroed_and_shown_target_kept_when_read_back_works():
    rig = make_plugin(dict(HEAT, targetReadTopic="chamber/read", targetReadField=""))
    factory = Factory(rig.plugin)
    deliver(rig.plugin, "chamber/read", b"48")
    rig.mqtt.connected = False
    heat_to(rig, 55)
    save_settings(rig.plugin, dict(mqttTargetTopic="chamber/target2"))
    assert rig.plugin._undelivered == {TARGET: "0"}
    assert rig.plugin._commanded_target == 0.0
    assert rig.plugin.last_chamber_temp_target == 48.0
    reconnect_and_retry(rig, factory)
    assert rig.mqtt.published == [(TARGET, "0")]


def test_kept_heater_command_zeroes_the_shown_target_when_there_is_no_read_back():
    rig = make_plugin(dict(HEAT))
    rig.mqtt.connected = False
    heat_to(rig, 55)
    save_settings(rig.plugin, dict(mqttTargetTopic="chamber/target2"))
    assert rig.plugin._commanded_target == 0.0
    assert rig.plugin.last_chamber_temp_target == 0.0


def test_save_that_changes_no_heater_setting_keeps_the_kept_command():
    rig = make_plugin(dict(SWITCH_SETTINGS))
    factory = Factory(rig.plugin)
    rig.mqtt.connected = False
    rig.plugin.hook_gcode_sending(None, "queuing", "M141 S40", None, "M141")

    save_settings(rig.plugin, dict(readingMaxAge=120))
    assert rig.plugin._undelivered == {REQ: "on"}
    assert rig.plugin._commanded_target == 40.0

    reconnect_and_retry(rig, factory)
    assert rig.mqtt.published == [(REQ, "on")]


def test_save_that_changes_no_fan_setting_keeps_the_kept_fan_command():
    rig = make_plugin(fan_settings())
    factory = Factory(rig.plugin)
    rig.mqtt.connected = False
    send(rig, "M106 P1 S128", "M106")

    save_settings(rig.plugin, dict(fanRunOnPercent=70))
    assert rig.plugin._undelivered == {FSET: "50"}

    reconnect_and_retry(rig, factory)
    assert rig.mqtt.published == [(FSET, "50")]


def test_kept_fan_command_becomes_the_old_off_when_the_set_topic_changes():
    rig = make_plugin(fan_settings())
    factory = Factory(rig.plugin)
    rig.mqtt.connected = False
    send(rig, "M106 P1 S128", "M106")

    save_settings(rig.plugin, dict(fanSetTopic=FSET2))
    assert rig.mqtt.published == []
    assert rig.plugin._undelivered == {FSET: "0"}

    reconnect_and_retry(rig, factory)
    assert rig.mqtt.published == [(FSET, "0")]


def test_kept_onoff_fan_command_becomes_the_old_off_value_when_the_topic_changes():
    rig = make_plugin(fan_settings(fanPayload="onoff", fanOnValue="ON", fanOffValue="OFF"))
    factory = Factory(rig.plugin)
    rig.mqtt.connected = False
    send(rig, "M106 P1 S128", "M106")
    assert rig.plugin._undelivered == {FSET: "ON"}

    save_settings(rig.plugin, dict(fanSetTopic=FSET2))
    assert rig.plugin._undelivered == {FSET: "OFF"}

    reconnect_and_retry(rig, factory)
    assert rig.mqtt.published == [(FSET, "OFF")]


def test_kept_fan_command_becomes_off_when_the_fan_is_disabled():
    rig = make_plugin(fan_settings())
    factory = Factory(rig.plugin)
    rig.mqtt.connected = False
    send(rig, "M106 P1 S128", "M106")

    save_settings(rig.plugin, dict(fanEnabled=False))
    assert rig.plugin._undelivered == {FSET: "0"}

    reconnect_and_retry(rig, factory)
    assert rig.mqtt.published == [(FSET, "0")]


def test_save_that_moves_the_fan_topic_with_nothing_kept_publishes_nothing():
    rig = make_plugin(fan_settings())
    rig.mqtt.connected = True
    send(rig, "M106 P1 S128", "M106")
    before = list(rig.mqtt.published)
    save_settings(rig.plugin, dict(fanSetTopic=FSET2))
    assert rig.mqtt.published == before
    assert rig.plugin._undelivered == {}


# ---- 5. read-back and commanded target

def test_readback_changes_only_the_commanded_target_until_a_read_back_arrives():
    rig = make_plugin(dict(HEAT, targetReadTopic="chamber/read", targetReadField=""))
    heat_to(rig, 55)
    assert rig.plugin._commanded_target == 55.0
    assert rig.plugin.last_chamber_temp_target == 0.0
    deliver(rig.plugin, "chamber/read", b"55")
    assert rig.plugin.last_chamber_temp_target == 55.0


def test_without_readback_the_shown_target_follows_the_command():
    rig = heater_rig()
    heat_to(rig, 55)
    assert rig.plugin.last_chamber_temp_target == 55.0
    assert rig.plugin._commanded_target == 55.0


def test_print_end_fires_when_only_the_commanded_target_is_above_zero():
    rig = make_plugin(dict(HEAT, targetReadTopic="chamber/read", targetReadField=""))
    heat_to(rig, 55)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert rig.mqtt.published == [(TARGET, "55"), (TARGET, "0")]
    assert rig.plugin._commanded_target == 0.0


def test_print_end_does_nothing_when_both_targets_are_zero():
    rig = make_plugin(dict(HEAT, targetReadTopic="chamber/read", targetReadField=""))
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert rig.mqtt.published == []


def test_saving_a_mode_without_readback_makes_the_shown_target_the_commanded_one():
    rig = make_plugin(dict(HEAT, targetReadTopic="chamber/read", targetReadField=""))
    heat_to(rig, 55)
    assert rig.plugin.last_chamber_temp_target == 0.0
    rig.plugin._settings.data["targetReadTopic"] = ""
    rig.plugin.on_after_startup()
    assert rig.plugin.last_chamber_temp_target == 55.0


def test_helper_state_reports_commanded_target_and_none_in_off_mode():
    rig = heater_rig()
    heat_to(rig, 55)
    assert rig.plugin.helper_state()["heater"]["commanded"] == 55.0
    off = make_plugin(dict(heaterMode="off"))
    assert off.plugin.helper_state()["heater"]["commanded"] is None


def test_helper_state_undelivered_flags_only_the_current_topics():
    rig = heater_rig()
    rig.mqtt.connected = False
    heat_to(rig, 55)
    assert rig.plugin.helper_state()["heater"]["undelivered"] is True
    assert rig.plugin.helper_state()["fan"]["undelivered"] is False
    rig.plugin._settings.data.update(heaterMode="off")
    rig.plugin.on_after_startup()
    assert rig.plugin.helper_state()["heater"]["undelivered"] is False


def test_set_target_returns_true_when_kept_for_delivery():
    rig = heater_rig()
    rig.mqtt.connected = False
    assert rig.plugin.helper_set_target(55) is True


# ---- 6. print-end events: PrintFailed with reason cancelled is ignored whole

def test_print_failed_with_reason_cancelled_is_ignored_for_heater_and_fan():
    rig = make_plugin(dict(HEAT, **fan_settings(fanRunOnMinutes=10)))
    factory = Factory(rig.plugin)
    heat_to(rig, 55)
    rig.plugin.on_event(Events.PRINT_CANCELLED, None)
    before = list(rig.mqtt.published)
    timers_before = len(factory.timers)
    rig.plugin.on_event(Events.PRINT_FAILED, {"reason": "cancelled"})
    assert rig.mqtt.published == before
    assert len(factory.timers) == timers_before


def test_print_failed_with_another_reason_still_counts():
    rig = heater_rig()
    heat_to(rig, 55)
    rig.plugin.on_event(Events.PRINT_CANCELLED, None)
    heat_to(rig, 40)
    rig.plugin.on_event(Events.PRINT_FAILED, {"reason": "error"})
    assert rig.mqtt.published[-1] == (TARGET, "0")


def test_print_failed_with_no_payload_still_counts():
    rig = heater_rig()
    heat_to(rig, 55)
    rig.plugin.on_event(Events.PRINT_FAILED, None)
    assert rig.mqtt.published[-1] == (TARGET, "0")


def test_print_cancelled_payload_is_not_read_for_a_reason():
    rig = heater_rig()
    heat_to(rig, 55)
    rig.plugin.on_event(Events.PRINT_CANCELLED, {"reason": "cancelled"})
    assert rig.mqtt.published[-1] == (TARGET, "0")


# ---- 7. fan: run-on timer, topic change, limits

def test_run_on_timer_that_will_not_start_publishes_nothing():
    rig = make_plugin(fan_settings(fanRunOnMinutes=10))
    factory = Factory(rig.plugin, start_error=RuntimeError("no thread"))
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert rig.mqtt.published == []
    assert rig.plugin._run_on_timer is None
    assert rig.plugin._run_on_off is None


def test_explicit_command_to_another_topic_sends_the_stored_off_first():
    rig = make_plugin(fan_settings(fanRunOnMinutes=10))
    factory = Factory(rig.plugin)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    rig.plugin._settings.data.update(fanSetTopic=FSET2)
    rig.plugin.on_after_startup()
    send(rig, "M106 P1 S128", "M106")
    assert rig.mqtt.published == [(FSET, "100"), (FSET, "0"), (FSET2, "50")]
    assert factory.timers[0].cancelled is True


def test_explicit_command_to_the_same_topic_sends_no_extra_off():
    rig = make_plugin(fan_settings(fanRunOnMinutes=10))
    Factory(rig.plugin)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    send(rig, "M106 P1 S128", "M106")
    assert rig.mqtt.published == [(FSET, "100"), (FSET, "50")]


def test_new_run_on_on_another_topic_ends_the_old_one_first():
    rig = make_plugin(fan_settings(fanRunOnMinutes=10))
    factory = Factory(rig.plugin)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    rig.plugin._settings.data.update(fanSetTopic=FSET2)
    rig.plugin.on_after_startup()
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert rig.mqtt.published == [(FSET, "100"), (FSET, "0"), (FSET2, "100")]
    assert factory.timers[0].cancelled is True
    assert rig.plugin._run_on_timer is factory.timers[-1]


def test_new_run_on_on_the_same_topic_keeps_the_running_one():
    rig = make_plugin(fan_settings(fanRunOnMinutes=10))
    factory = Factory(rig.plugin)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert rig.mqtt.published == [(FSET, "100")]
    assert len(factory.timers) == 1


@pytest.mark.parametrize("raw, seconds", [
    (float("inf"), 0),
    (float("nan"), 0),
    (-3, 0),
    (5000, 1440 * 60),
    (1440, 1440 * 60),
    (2, 120),
])
def test_run_on_minutes_limits(raw, seconds):
    rig = make_plugin(fan_settings(fanRunOnMinutes=raw))
    factory = Factory(rig.plugin)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    if seconds == 0:
        assert rig.mqtt.published == [] and factory.timers == []
    else:
        assert factory.timers[0].seconds == seconds


def test_settings_save_rebuilds_all_fan_settings_together():
    rig = make_plugin(fan_settings(fanRunOnMinutes=10, fanRunOnPercent=30))
    rig.plugin._settings.data.update(fanRunOnPercent=70, fanRunOnMinutes=4)
    rig.plugin.on_after_startup()
    assert rig.plugin.fanRunOnPercent == 70
    assert rig.plugin.fanRunOnMinutes == 4


# ---- 8. values

@pytest.mark.parametrize("cmd, percent", [
    ("M106 P1 S255", "100"),
    ("M106 P1 S5", "2"),
    ("M106 P1 S5.", "2"),
    ("M106 P1 S.5", "0"),
    ("M106 P1 S-5", "0"),
    ("M106 P1 S 128", "50"),
    ("M106 P1", "100"),
])
def test_s_forms_are_read(cmd, percent):
    rig = make_plugin(fan_settings())
    send(rig, cmd, "M106")
    assert rig.mqtt.published == [(FSET, percent)]


@pytest.mark.parametrize("cmd", ["M106 P1 S", "M106 P1 Sabc", "M106 P1 S ; comment S5"])
def test_s_word_without_a_number_passes_through_and_publishes_nothing(cmd):
    rig = make_plugin(fan_settings())
    assert send(rig, cmd, "M106") is None
    assert rig.mqtt.published == []


def test_s_number_too_large_for_a_float_is_a_bad_s_and_passes_through():
    rig = heater_rig()
    assert rig.plugin.hook_gcode_sending(None, "queuing", "M141 S" + "9" * 400, None, "M141") is None
    fan = make_plugin(fan_settings())
    assert send(fan, "M106 P1 S" + "9" * 400, "M106") is None
    assert rig.mqtt.published == [] and fan.mqtt.published == []


def test_m141_with_s_word_but_no_number_passes_through_and_publishes_nothing():
    rig = heater_rig()
    assert rig.plugin.hook_gcode_sending(None, "queuing", "M141 S", None, "M141") is None
    assert rig.mqtt.published == []


def test_huge_integer_target_is_a_value_error_not_an_overflow():
    rig = heater_rig()
    with pytest.raises(ValueError):
        rig.plugin.helper_set_target(10 ** 400)


def test_overflowing_float_text_in_a_message_is_a_value_error():
    with pytest.raises(ValueError):
        m._finite_float(10 ** 400)


@pytest.mark.parametrize("key", ["tool", "Tool", "tool3", "bed", "BED", "chamber", "Chamber", "time", "TIME"])
def test_reserved_keys_are_refused_ignoring_case(key):
    rig = make_plugin(dict(readings=[dict(key=key, label="x", topic="sensor/x", field="", fahrenheit=False)]))
    assert rig.plugin._reading_defs == {}


def test_reading_with_a_changed_topic_drops_its_value():
    rig = make_plugin(dict(readings=[dict(key="h", label="H", topic="a", field="", fahrenheit=False)]))
    rig.plugin._readings["h"] = (45.0, 1.0)
    rig.plugin._settings.data["readings"] = [dict(key="h", label="H", topic="b", field="", fahrenheit=False)]
    rig.plugin.on_after_startup()
    assert "h" not in rig.plugin._readings


def test_reading_with_a_changed_json_path_drops_its_value():
    rig = make_plugin(dict(readings=[dict(key="h", label="H", topic="a", field="$.x", fahrenheit=False)]))
    rig.plugin._readings["h"] = (45.0, 1.0)
    rig.plugin._settings.data["readings"] = [dict(key="h", label="H", topic="a", field="$.y", fahrenheit=False)]
    rig.plugin.on_after_startup()
    assert "h" not in rig.plugin._readings


def test_reading_with_a_changed_fahrenheit_flag_drops_its_value():
    rig = make_plugin(dict(readings=[dict(key="h", label="H", topic="a", field="", fahrenheit=False)]))
    rig.plugin._readings["h"] = (45.0, 1.0)
    rig.plugin._settings.data["readings"] = [dict(key="h", label="H", topic="a", field="", fahrenheit=True)]
    rig.plugin.on_after_startup()
    assert "h" not in rig.plugin._readings


def test_reading_with_only_a_label_change_keeps_its_value():
    rig = make_plugin(dict(readings=[dict(key="h", label="H", topic="a", field="", fahrenheit=False)]))
    rig.plugin._readings["h"] = (45.0, 1.0)
    rig.plugin._settings.data["readings"] = [dict(key="h", label="Humidity", topic="a", field="", fahrenheit=False)]
    rig.plugin.on_after_startup()
    assert rig.plugin._readings["h"] == (45.0, 1.0)


# ---- 9. stale custom values, with the real TemperatureRecord

class FakeComm(object):
    def __init__(self):
        self.last_temperature = TemperatureRecord()

    def apply(self, parsed):
        # what the printer's line processing does with the hook's result
        for key, (actual, target) in parsed.items():
            # the chamber is a built-in record, not a custom one
            if key == "C":
                continue
            self.last_temperature.set_custom(key, actual=actual, target=target)


def test_stale_custom_value_is_removed_from_the_printer_record():
    rig = make_plugin(fan_settings(fanStateTopic="fan/state", fanStateField=""))
    comm = FakeComm()
    deliver(rig.plugin, "fan/state", b"40")
    comm.apply(rig.plugin.on_temperatures_received(comm, {}))
    assert "exhaust" in comm.last_temperature.custom

    rig.plugin._settings.data["fanStateTopic"] = ""
    rig.plugin.on_after_startup()
    comm.apply(rig.plugin.on_temperatures_received(comm, {}))
    assert "exhaust" not in comm.last_temperature.custom


def test_stale_reading_is_removed_when_the_reading_is_removed():
    rig = make_plugin(dict(readings=[dict(key="h", label="H", topic="sensor/h", field="", fahrenheit=False)]))
    comm = FakeComm()
    deliver(rig.plugin, "sensor/h", b"45")
    comm.apply(rig.plugin.on_temperatures_received(comm, {}))
    assert "h" in comm.last_temperature.custom

    rig.plugin._settings.data["readings"] = []
    rig.plugin.on_after_startup()
    comm.apply(rig.plugin.on_temperatures_received(comm, {}))
    assert "h" not in comm.last_temperature.custom


def test_key_the_printer_reports_this_line_is_never_removed():
    rig = make_plugin(fan_settings(fanStateTopic="fan/state", fanStateField=""))
    comm = FakeComm()
    deliver(rig.plugin, "fan/state", b"40")
    comm.apply(rig.plugin.on_temperatures_received(comm, {}))
    rig.plugin._settings.data["fanStateTopic"] = ""
    rig.plugin.on_after_startup()
    comm.last_temperature.set_custom("exhaust", actual=7, target=None)
    rig.plugin.on_temperatures_received(comm, {"exhaust": (7, None)})
    assert comm.last_temperature.custom["exhaust"] == (7, None)


def test_a_record_of_the_wrong_shape_is_ignored_and_the_key_is_kept_for_later():
    rig = make_plugin(fan_settings(fanStateTopic="fan/state", fanStateField=""))
    deliver(rig.plugin, "fan/state", b"40")
    rig.plugin.on_temperatures_received(None, {})
    assert "exhaust" in rig.plugin._injected

    class Broken(object):
        last_temperature = object()

    rig.plugin._settings.data["fanStateTopic"] = ""
    rig.plugin.on_after_startup()
    rig.plugin.on_temperatures_received(Broken(), {})
    assert "exhaust" in rig.plugin._injected


def test_removed_key_leaves_the_injected_set():
    rig = make_plugin(fan_settings(fanStateTopic="fan/state", fanStateField=""))
    comm = FakeComm()
    deliver(rig.plugin, "fan/state", b"40")
    comm.apply(rig.plugin.on_temperatures_received(comm, {}))
    rig.plugin._settings.data["fanStateTopic"] = ""
    rig.plugin.on_after_startup()
    rig.plugin.on_temperatures_received(comm, {})
    assert rig.plugin._injected == set()


# ---- 10. migration

@pytest.mark.parametrize("stored", ["yes", "Y", "1", 1, "TRUE"])
def test_migration_reads_controlheater_like_octoprint(stored):
    rig = make_plugin({"controlHeater": stored})
    rig.plugin.on_settings_migrate(3, 2)
    assert rig.plugin._settings.data["heaterMode"] == "switch"


@pytest.mark.parametrize("stored", ["no", "0", 0, "maybe"])
def test_migration_falsy_or_unknown_controlheater_means_off(stored):
    rig = make_plugin({"controlHeater": stored})
    rig.plugin.on_settings_migrate(3, 2)
    assert rig.plugin._settings.data["heaterMode"] == "off"


# ---- 11. a kept command is rendered again under the current settings when its topic still means the same

def test_fahrenheit_kept_target_is_rendered_again_when_fahrenheit_is_unticked():
    rig = heater_rig(targetFahrenheit=True)
    factory = Factory(rig.plugin)
    rig.mqtt.connected = False
    heat_to(rig, 55)
    assert rig.plugin._undelivered == {TARGET: "131"}

    save_settings(rig.plugin, dict(targetFahrenheit=False))
    assert rig.mqtt.published == []
    assert rig.plugin._undelivered == {TARGET: "55"}

    reconnect_and_retry(rig, factory)
    assert rig.mqtt.published == [(TARGET, "55")]


def test_switch_kept_on_is_rendered_again_when_the_on_value_changes():
    rig = make_plugin(dict(SWITCH_SETTINGS))
    factory = Factory(rig.plugin)
    rig.mqtt.connected = False
    rig.plugin.hook_gcode_sending(None, "queuing", "M141 S40", None, "M141")
    assert rig.plugin._undelivered == {REQ: "on"}

    save_settings(rig.plugin, dict(stateOnValue="ON", stateOffValue="OFF"))
    assert rig.plugin._undelivered == {REQ: "ON"}

    reconnect_and_retry(rig, factory)
    assert rig.mqtt.published == [(REQ, "ON")]


def test_switch_kept_off_is_rendered_again_when_the_off_value_changes():
    rig = make_plugin(dict(SWITCH_SETTINGS))
    factory = Factory(rig.plugin)
    rig.mqtt.connected = False
    rig.plugin.hook_gcode_sending(None, "queuing", "M141 S0", None, "M141")
    assert rig.plugin._undelivered == {REQ: "off"}

    save_settings(rig.plugin, dict(stateOffValue="OFF"))
    assert rig.plugin._undelivered == {REQ: "OFF"}


def test_kept_fan_percent_becomes_onoff_when_the_style_changes():
    rig = make_plugin(fan_settings())
    factory = Factory(rig.plugin)
    rig.mqtt.connected = False
    send(rig, "M106 P1 S128", "M106")
    assert rig.plugin._undelivered == {FSET: "50"}

    save_settings(rig.plugin, dict(fanPayload="onoff", fanOnValue="ON"))
    assert rig.plugin._undelivered == {FSET: "ON"}

    reconnect_and_retry(rig, factory)
    assert rig.mqtt.published == [(FSET, "ON")]


def test_kept_onoff_becomes_percent_of_the_last_commanded_speed():
    rig = make_plugin(fan_settings(fanPayload="onoff"))
    rig.mqtt.connected = False
    send(rig, "M106 P1 S128", "M106")
    assert rig.plugin._undelivered == {FSET: "on"}

    save_settings(rig.plugin, dict(fanPayload="percent"))
    assert rig.plugin._undelivered == {FSET: "50"}


def test_kept_fan_command_renders_a_changed_on_value_in_onoff_style():
    rig = make_plugin(fan_settings(fanPayload="onoff", fanOnValue="on"))
    rig.mqtt.connected = False
    send(rig, "M106 P1 S128", "M106")
    save_settings(rig.plugin, dict(fanOnValue="ON"))
    assert rig.plugin._undelivered == {FSET: "ON"}


def test_active_run_on_off_is_rendered_again_for_an_unchanged_topic():
    rig = make_plugin(fan_settings(fanRunOnMinutes=10))
    factory = Factory(rig.plugin)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert rig.mqtt.published == [(FSET, "100")]

    save_settings(rig.plugin, dict(fanPayload="onoff"))
    factory.timers[0].fire()
    assert rig.mqtt.published == [(FSET, "100"), (FSET, "off")]


def test_run_on_off_for_a_moved_topic_keeps_its_stored_payload():
    rig = make_plugin(fan_settings(fanRunOnMinutes=10))
    factory = Factory(rig.plugin)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    save_settings(rig.plugin, dict(fanSetTopic=FSET2, fanPayload="onoff"))
    factory.timers[0].fire()
    assert rig.mqtt.published == [(FSET, "100"), (FSET, "0")]


def test_kept_fan_command_for_a_moved_topic_becomes_the_old_off_and_zeroes_the_commanded_speed():
    rig = make_plugin(fan_settings(fanPayload="onoff", fanOffValue="OFF"))
    rig.mqtt.connected = False
    send(rig, "M106 P1 S128", "M106")
    save_settings(rig.plugin, dict(fanSetTopic=FSET2))
    assert rig.plugin._undelivered == {FSET: "OFF"}
    assert rig.plugin.last_fan_commanded == 0


def test_moved_back_topic_does_not_resurrect_a_speed_from_the_replaced_command():
    rig = make_plugin(fan_settings())
    rig.mqtt.connected = False
    send(rig, "M106 P1 S128", "M106")
    save_settings(rig.plugin, dict(fanSetTopic=FSET2))
    save_settings(rig.plugin, dict(fanSetTopic=FSET))
    assert rig.plugin._undelivered == {FSET: "0"}


# ---- 12. M141 goes to the printer when nothing can be sent, and publishes nothing

def test_m141_with_an_empty_requested_state_topic_passes_through():
    rig = make_plugin(dict(SWITCH_SETTINGS, mqttRequestedStateTopic=""))
    assert rig.plugin.hook_gcode_sending(None, "queuing", "M141 S40", None, "M141") is None
    assert rig.mqtt.published == []
    assert rig.plugin.last_chamber_temp_target == 0.0


def test_m141_with_an_empty_target_topic_passes_through():
    rig = make_plugin(dict(HEAT, mqttTargetTopic=""))
    assert rig.plugin.hook_gcode_sending(None, "queuing", "M141 S40", None, "M141") is None
    assert rig.mqtt.published == []


def test_m141_with_no_mqtt_plugin_passes_through():
    rig = make_plugin(dict(HEAT), mqtt=None)
    assert rig.plugin.hook_gcode_sending(None, "queuing", "M141 S40", None, "M141") is None
    assert rig.plugin.last_chamber_temp_target == 0.0


def test_m141_that_can_be_sent_is_still_swallowed():
    rig = make_plugin(dict(HEAT))
    assert rig.plugin.hook_gcode_sending(None, "queuing", "M141 S40", None, "M141") == (None,)
    assert rig.mqtt.published == [(TARGET, "40")]


# ---- 13. the retry timer is assigned only after it started

def test_retry_timer_that_will_not_start_is_logged_once_and_the_next_publish_arms_it(caplog):
    rig = heater_rig()
    factory = Factory(rig.plugin, start_error=RuntimeError("no threads"))
    rig.mqtt.connected = False
    with caplog.at_level(logging.WARNING):
        assert rig.plugin._publish(TARGET, "55") is False
        assert rig.plugin._publish(TARGET, "56") is False
    assert rig.plugin._retry_timer is None
    assert rig.plugin._undelivered == {TARGET: "56"}
    assert caplog.text.count("retry timer did not start") == 1

    factory.start_error = None
    assert rig.plugin._publish(TARGET, "57") is False
    assert rig.plugin._retry_timer is not None
    assert rig.plugin._retry_timer.started is True


def test_retry_start_failure_is_logged_again_after_a_success(caplog):
    rig = heater_rig()
    factory = Factory(rig.plugin, start_error=RuntimeError("no threads"))
    rig.mqtt.connected = False
    with caplog.at_level(logging.WARNING):
        rig.plugin._publish(TARGET, "1")
        factory.start_error = None
        rig.plugin._publish(TARGET, "2")
        assert rig.plugin._retry_timer is not None
        factory.start_error = RuntimeError("no threads again")
        factory.timers[-1].fire()
    assert rig.plugin._retry_timer is None
    assert caplog.text.count("retry timer did not start") == 2


def test_helper_set_target_does_not_raise_when_the_retry_timer_will_not_start():
    rig = heater_rig()
    Factory(rig.plugin, start_error=RuntimeError("no threads"))
    rig.mqtt.connected = False
    assert rig.plugin.helper_set_target(55) is True
    assert rig.plugin._undelivered == {TARGET: "55"}


# ---- 14. shutdown: no run-on starts after it, even when the print end comes straight after

def test_print_done_after_shutdown_starts_no_run_on_and_publishes_nothing():
    rig = make_plugin(dict(HEAT, **fan_settings(fanRunOnMinutes=10)))
    factory = Factory(rig.plugin)
    rig.plugin.on_shutdown()
    before = list(rig.mqtt.published)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert factory.timers == []
    assert rig.mqtt.published == before
    assert rig.plugin._run_on_timer is None


def test_fan_entry_points_check_stopped_inside_the_fan_lock():
    rig = make_plugin(fan_settings(fanRunOnMinutes=10))
    factory = Factory(rig.plugin)
    rig.plugin.on_shutdown()
    rig.plugin._on_print_end_fan()
    rig.plugin._fan_command(50)
    assert factory.timers == []
    assert rig.mqtt.published == []
    assert rig.plugin.last_fan_commanded is None

    class StaleTimer(object):
        cancelled = False

        def cancel(self):
            self.cancelled = True

    stale = StaleTimer()
    rig.plugin._run_on_timer = stale
    rig.plugin._run_on_off = (FSET, "0")
    rig.plugin._end_run_on()
    assert rig.mqtt.published == []
    assert rig.plugin._run_on_timer is stale and not stale.cancelled


def test_print_end_after_shutdown_changes_no_heater_state():
    rig = heater_rig()
    heat_to(rig, 40)
    rig.plugin.on_shutdown()
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert rig.plugin._commanded_target == 40.0
    assert rig.plugin.last_chamber_temp_target == 40.0
    assert rig.mqtt.published == [(TARGET, "40")]
