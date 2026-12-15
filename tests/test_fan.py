import random
import threading

from octoprint.events import Events

import octoprint_mqttchambertemperature as m

from conftest import deliver, make_plugin, save_settings

TEMP = "t/temp"
SET = "f/set"
STATE = "f/state"
HEAT_STATE = "h/state"
HEAT_SET = "h/set"

FUZZ_SEEDS = 300
FUZZ_STEPS = 40


def fan_settings(**extra):
    values = dict(fanEnabled=True, fanSetTopic=SET)
    values.update(extra)
    return values


class FakeTimer(object):
    def __init__(self, seconds, fn):
        self.seconds = seconds
        self.fn = fn
        self.started = False
        self.cancelled = False
        self.fired = False

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True

    def fire(self):
        self.fired = True
        self.fn()


def timed_rig(**extra):
    rig = make_plugin(fan_settings(**extra))
    timers = []

    def factory(seconds, fn):
        timer = FakeTimer(seconds, fn)
        timers.append(timer)
        return timer

    rig.plugin._make_timer = factory
    return rig, timers


def send(rig, cmd, code):
    return rig.plugin.hook_gcode_sending(None, "queuing", cmd, None, code)


def payloads(rig, start=0):
    return [payload for _, payload in rig.mqtt.published[start:]]


def temps(rig):
    return rig.plugin.on_temperatures_received(None, {})


def test_m106_and_m107_publish_percent():
    rig = make_plugin(fan_settings())
    assert send(rig, "M106 P1 S255", "M106") == (None,)
    assert rig.mqtt.published == [(SET, "100")]
    assert rig.plugin.last_fan_commanded == 100

    assert send(rig, "M106 P1 S128", "M106") == (None,)
    assert payloads(rig) == ["100", "50"]

    assert send(rig, "M106 P1", "M106") == (None,)
    assert payloads(rig)[-1] == "100"

    assert send(rig, "M107 P1", "M107") == (None,)
    assert payloads(rig)[-1] == "0"
    assert rig.plugin.last_fan_commanded == 0


def test_p_parsing_accepts_no_spaces_and_ignores_comments_and_letter_prefixes():
    rig = make_plugin(fan_settings())
    assert send(rig, "M106P1S128", "M106") == (None,)
    assert send(rig, "M106 S128 ; P1 is only a comment", "M106") is None
    assert send(rig, "M106 XP1 S255", "M106") is None
    assert payloads(rig) == ["50"]


def test_other_index_no_p_or_disabled_fan_pass_through():
    rig = make_plugin(fan_settings())
    assert send(rig, "M106 S255", "M106") is None
    assert send(rig, "M106 P2 S255", "M106") is None
    assert send(rig, "M107 P2", "M107") is None
    assert rig.mqtt.published == []

    off = make_plugin(fan_settings(fanEnabled=False))
    assert send(off, "M106 P1 S255", "M106") is None
    assert off.mqtt.published == []

    no_topic = make_plugin(fan_settings(fanSetTopic=""))
    assert send(no_topic, "M106 P1 S255", "M106") is None
    assert no_topic.mqtt.published == []


def test_percent_rounds_to_nearest_and_clamps():
    rig = make_plugin(fan_settings())
    send(rig, "M106 P1 S2", "M106")
    assert payloads(rig) == ["1"]
    send(rig, "M106 P1 S300", "M106")
    assert payloads(rig)[-1] == "100"
    send(rig, "M106 P1 S-5", "M106")
    assert payloads(rig)[-1] == "0"


def test_onoff_style_publishes_configured_values():
    rig = make_plugin(fan_settings(fanPayload="onoff", fanOnValue="ON", fanOffValue="OFF"))
    send(rig, "M106 P1 S255", "M106")
    assert rig.mqtt.published == [(SET, "ON")]
    send(rig, "M106 P1 S0", "M106")
    assert rig.mqtt.published[-1] == (SET, "OFF")
    assert rig.plugin.last_fan_commanded == 0


def test_state_read_back_percent_field_rounds_to_one_decimal():
    rig = make_plugin(fan_settings(fanStateTopic=STATE, fanStateField="$.pct"))
    deliver(rig.plugin, STATE, b'{"pct": 40.26}')
    assert temps(rig)["exhaust"] == (40.3, None)


def test_state_read_back_on_and_off_text():
    rig = make_plugin(fan_settings(fanStateTopic=STATE))
    deliver(rig.plugin, STATE, b"on")
    assert temps(rig)["exhaust"] == (100, None)
    deliver(rig.plugin, STATE, b"off")
    assert temps(rig)["exhaust"] == (0, None)


def test_state_read_back_is_dropped_when_older_than_max_age():
    rig = make_plugin(fan_settings(fanStateTopic=STATE))
    rig.plugin._now = lambda: 1000.0
    deliver(rig.plugin, STATE, b"on")
    rig.plugin._now = lambda: 1300.0
    assert "exhaust" in temps(rig)
    rig.plugin._now = lambda: 1300.5
    assert "exhaust" not in temps(rig)


def test_printer_supplied_exhaust_is_kept():
    rig = make_plugin(fan_settings(fanStateTopic=STATE))
    deliver(rig.plugin, STATE, b"on")
    result = rig.plugin.on_temperatures_received(None, {"exhaust": (7, None)})
    assert result["exhaust"] == (7, None)


def test_no_state_topic_means_no_exhaust_key_even_after_command():
    rig = make_plugin(fan_settings())
    send(rig, "M106 P1 S128", "M106")
    assert "exhaust" not in temps(rig)


def test_disabled_fan_or_missing_set_topic_does_not_read_state():
    rig = make_plugin(fan_settings(fanEnabled=False, fanStateTopic=STATE))
    deliver(rig.plugin, STATE, b"on")
    assert "exhaust" not in temps(rig)

    rig = make_plugin(fan_settings(fanSetTopic="", fanStateTopic=STATE))
    deliver(rig.plugin, STATE, b"on")
    assert "exhaust" not in temps(rig)


def test_print_done_run_on_publishes_once_and_expires_to_zero():
    rig, timers = timed_rig(fanRunOnMinutes=10)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert payloads(rig) == ["100"]
    assert len(timers) == 1
    assert timers[0].seconds == 600
    assert timers[0].started

    timers[0].fire()
    assert payloads(rig) == ["100", "0"]


def test_cancel_then_fail_publishes_and_schedules_once():
    rig, timers = timed_rig(fanRunOnMinutes=10)
    rig.plugin.on_event(Events.PRINT_CANCELLED, {})
    rig.plugin.on_event(Events.PRINT_FAILED, {})
    assert payloads(rig) == ["100"]
    assert len(timers) == 1


def test_print_started_ends_run_on_with_one_off():
    rig, timers = timed_rig(fanRunOnMinutes=10)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    rig.plugin.on_event(Events.PRINT_STARTED, {})
    assert timers[0].cancelled
    assert payloads(rig) == ["100", "0"]
    assert rig.plugin.last_fan_commanded == 0
    timers[0].fire()
    assert payloads(rig) == ["100", "0"]


def test_explicit_command_before_print_started_is_not_overridden():
    rig, timers = timed_rig(fanRunOnMinutes=10)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    send(rig, "M106 P1 S255", "M106")
    rig.plugin.on_event(Events.PRINT_STARTED, {})
    assert payloads(rig) == ["100", "100"]
    assert timers[0].cancelled

def test_print_started_without_run_on_is_harmless_and_next_print_end_still_runs():
    rig, timers = timed_rig(fanRunOnMinutes=10)
    rig.plugin.on_event(Events.PRINT_STARTED, {})
    assert rig.mqtt.published == []
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert payloads(rig) == ["100"]


def test_manual_command_during_run_on_wins_and_old_timer_is_silent():
    rig, timers = timed_rig(fanRunOnMinutes=10)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    send(rig, "M106 P1 S64", "M106")
    assert payloads(rig) == ["100", "25"]
    assert timers[0].cancelled
    timers[0].fire()
    assert payloads(rig) == ["100", "25"]


def test_late_callback_from_cancelled_timer_does_not_clear_newer_timer():
    rig, timers = timed_rig(fanRunOnMinutes=10)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    rig.plugin.on_event(Events.PRINT_STARTED, {})
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert len(timers) == 2
    timers[0].fire()
    assert payloads(rig) == ["100", "0", "100"]
    assert rig.plugin._run_on_timer is timers[1]
    timers[1].fire()
    assert payloads(rig) == ["100", "0", "100", "0"]

def test_disabled_by_settings_save_still_turns_the_fan_off():
    rig, timers = timed_rig(fanRunOnMinutes=10)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    rig.plugin._settings.data["fanEnabled"] = False
    rig.plugin.on_after_startup()
    timers[0].fire()
    assert payloads(rig) == ["100", "0"]


def test_run_on_off_goes_to_topic_and_payload_stored_at_start():
    rig, timers = timed_rig(fanRunOnMinutes=10, fanPayload="onoff", fanOffValue="OFF")
    rig.plugin.on_event(Events.PRINT_DONE, {})
    rig.plugin._settings.data.update(fanSetTopic="f/other", fanPayload="percent")
    rig.plugin.on_after_startup()
    timers[0].fire()
    assert rig.mqtt.published == [(SET, "on"), (SET, "OFF")]


def test_run_on_off_survives_a_settings_save_that_moves_the_topic():
    rig, timers = timed_rig(fanRunOnMinutes=10)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    rig.plugin._settings.data["fanSetTopic"] = "f/other"
    rig.plugin.on_after_startup()
    rig.plugin.on_event(Events.PRINT_STARTED, {})
    assert rig.mqtt.published == [(SET, "100"), (SET, "0")]

def test_settings_save_keeps_a_running_run_on():
    rig, timers = timed_rig(fanRunOnMinutes=10)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    rig.plugin._settings.data["fanRunOnPercent"] = 50
    rig.plugin.on_after_startup()
    assert not timers[0].cancelled
    timers[0].fire()
    assert payloads(rig) == ["100", "0"]


def test_shutdown_cancels_and_publishes_nothing():
    rig, timers = timed_rig(fanRunOnMinutes=10)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    rig.plugin.on_shutdown()
    assert timers[0].cancelled
    timers[0].fire()
    assert payloads(rig) == ["100"]


def test_zero_minutes_or_disabled_fan_at_print_end_publishes_nothing():
    rig, timers = timed_rig(fanRunOnMinutes=0)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert rig.mqtt.published == []
    assert timers == []

    rig, timers = timed_rig(fanRunOnMinutes=10, fanEnabled=False)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert rig.mqtt.published == []
    assert timers == []


def test_startup_publishes_nothing():
    rig, timers = timed_rig(fanRunOnMinutes=10)
    assert rig.mqtt.published == []
    assert timers == []


def test_make_timer_is_a_daemon_and_not_started():
    rig = make_plugin(fan_settings())
    timer = rig.plugin._make_timer(5, lambda: None)
    try:
        assert isinstance(timer, threading.Timer)
        assert timer.daemon is True
        assert not timer.is_alive()
    finally:
        timer.cancel()


def test_run_on_percent_is_clamped_to_zero_to_hundred():
    rig, _ = timed_rig(fanRunOnMinutes=10, fanRunOnPercent=150)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert payloads(rig) == ["100"]

    rig, _ = timed_rig(fanRunOnMinutes=10, fanRunOnPercent=-5)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert payloads(rig) == ["0"]


def test_blank_index_falls_back_to_one():
    rig = make_plugin(fan_settings(fanIndex=None))
    assert rig.plugin.fanIndex == 1
    assert send(rig, "M106 P1 S255", "M106") == (None,)
    assert payloads(rig) == ["100"]


def test_blank_minutes_and_negative_minutes_count_as_zero():
    rig, timers = timed_rig(fanRunOnMinutes="")
    assert rig.plugin.fanRunOnMinutes == 0
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert rig.mqtt.published == [] and timers == []

    rig, timers = timed_rig(fanRunOnMinutes=-5)
    assert rig.plugin.fanRunOnMinutes == 0
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert rig.mqtt.published == [] and timers == []


def test_blank_run_on_percent_falls_back_to_hundred():
    rig, _ = timed_rig(fanRunOnMinutes=10, fanRunOnPercent="")
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert payloads(rig) == ["100"]


def test_unknown_payload_style_counts_as_percent():
    rig = make_plugin(fan_settings(fanPayload="bogus"))
    assert rig.plugin.fanPayload == "percent"
    send(rig, "M106 P1 S128", "M106")
    assert payloads(rig) == ["50"]


def test_blank_heater_hysteresis_loads_as_one_degree():
    rig = make_plugin({"mqttTempTopic": TEMP, "heaterMode": "switch", "mqttStateTopic": HEAT_STATE,
                       "mqttRequestedStateTopic": HEAT_SET, "heaterHysteresis": ""})
    assert rig.plugin.heaterHysteresis == 1.0
    rig.plugin.last_chamber_temp_target = 40.0
    deliver(rig.plugin, TEMP, b"38")
    assert rig.mqtt.published == [(HEAT_SET, "on")]


def _is_retry(timer):
    return timer.seconds == m.RETRY_SECONDS


def _live(timers, retry):
    return [t for t in timers if t.started and not t.cancelled and not t.fired and _is_retry(t) == retry]


def run_fuzz_seed(seed):
    # the model keeps its own timers, the topic and payload each run-on stored, the heater command, what is kept for delivery
    # and the newest command per topic; it never reads the plugin's state
    rng = random.Random(seed)
    rig, timers = timed_rig(fanRunOnMinutes=10, heaterMode="thermostat", mqttTargetTopic=HEAT_SET, heaterOffOnPrintEnd=True)
    plugin = rig.plugin
    mqtt = rig.mqtt
    enabled = True
    topic = SET
    style = "percent"
    model_timer = None
    model_off = None
    last_pct = None
    heat_cmd = 0.0
    stopped = False
    broker_up = True
    undelivered = {}
    newest = {}
    expected = []
    publishing_steps = 0
    kinds = ("done", "failed", "cancelled", "failed_cancelled", "start", "cmd", "fire_current", "fire_old",
             "settings", "heat", "broker_down", "broker_up", "fire_retry")
    events = dict(done=Events.PRINT_DONE, failed=Events.PRINT_FAILED, cancelled=Events.PRINT_CANCELLED)

    def model_send(t, p):
        if stopped:
            return
        newest[t] = p
        if broker_up:
            expected.append((t, p))
            undelivered.pop(t, None)
        else:
            undelivered[t] = p

    for step in range(FUZZ_STEPS):
        kind = "shutdown" if rng.random() < 0.02 else rng.choice(kinds)
        before = len(mqtt.published)
        made = len(timers)
        del expected[:]
        start_run_on = False

        if kind in events or kind == "failed_cancelled":
            # PrintFailed with reason cancelled is ignored whole: nothing to model
            if kind != "failed_cancelled" and not stopped:
                if heat_cmd > 0:
                    model_send(HEAT_SET, "0")
                    heat_cmd = 0.0
                if enabled:
                    if model_timer is not None and model_off[0] != topic:
                        model_send(*model_off)
                        last_pct = 0
                        model_timer = None
                    if model_timer is None:
                        model_send(topic, "100" if style == "percent" else "on")
                        model_off = (topic, "0" if style == "percent" else "off")
                        start_run_on = True
                        last_pct = 100
            if kind == "failed_cancelled":
                plugin.on_event(Events.PRINT_FAILED, {"reason": "cancelled"})
            else:
                plugin.on_event(events[kind], {})
        elif kind == "start":
            if model_timer is not None:
                model_send(*model_off)
                last_pct = 0
                model_timer = None
            plugin.on_event(Events.PRINT_STARTED, {})
        elif kind == "cmd":
            send(rig, "M106 P1 S128", "M106")
            if enabled:
                if model_timer is not None and model_off[0] != topic:
                    model_send(*model_off)
                model_timer = None
                model_send(topic, "50" if style == "percent" else "on")
                last_pct = 50
        elif kind == "fire_current":
            if model_timer is not None:
                model_timer.fire()
                model_send(*model_off)
                last_pct = 0
                model_timer = None
        elif kind == "fire_old":
            old = [t for t in timers if t is not model_timer and not _is_retry(t)]
            if old:
                rng.choice(old).fire()
        elif kind == "settings":
            def off_for(style_name):
                return "0" if style_name == "percent" else "off"

            def render(pct, style_name):
                if style_name == "percent":
                    return str(pct)
                return "on" if pct > 0 else "off"

            new_enabled = not enabled
            new_topic = rng.choice([SET, "f/other"])
            new_style = rng.choice(["percent", "onoff"])
            changed = new_topic != topic or (enabled and not new_enabled)
            if changed:
                # the kept command for the old topic becomes its off, in the style it was sent with
                if topic in undelivered:
                    undelivered[topic] = off_for(style)
                    newest[topic] = off_for(style)
                    last_pct = 0
            elif new_enabled and topic in undelivered:
                # same topic and still active: the kept command is rendered again under the new style
                undelivered[topic] = render(last_pct, new_style)
                newest[topic] = render(last_pct, new_style)
            if model_timer is not None and model_off[0] == new_topic:
                model_off = (new_topic, off_for(new_style))
            enabled, topic, style = new_enabled, new_topic, new_style
            save_settings(plugin, dict(fanEnabled=enabled, fanSetTopic=topic, fanPayload=style))
        elif kind == "heat":
            value = rng.choice([0, 40, 55])
            accepted = plugin.helper_set_target(value)
            if accepted:
                model_send(HEAT_SET, "0" if value == 0 else str(value))
                heat_cmd = float(value)
        elif kind == "broker_down":
            mqtt.connected = False
            broker_up = False
        elif kind == "broker_up":
            mqtt.connected = True
            broker_up = True
        elif kind == "fire_retry":
            retries = _live(timers, retry=True)
            if retries:
                retries[0].fire()
                for t, p in list(undelivered.items()):
                    model_send(t, p)
        else:
            plugin.on_shutdown()
            stopped = True
            model_timer = None
            undelivered.clear()

        if start_run_on:
            fresh = [t for t in timers[made:] if not _is_retry(t)]
            assert len(fresh) == 1, "a run-on start must create exactly one timer ({})".format(seed)
            model_timer = fresh[0]

        new = [(t, p) for t, p in mqtt.published[before:]]
        context = "seed {} step {} kind {}".format(seed, step, kind)
        assert new == expected, "publishes {} expected {} ({})".format(new, expected, context)
        assert plugin._run_on_timer is model_timer, "plugin holds a different timer than the model ({})".format(context)
        assert plugin._undelivered == undelivered, "kept {} expected {} ({})".format(plugin._undelivered, undelivered, context)

        assert len(_live(timers, retry=False)) <= 1, "I1 two live run-on timers ({})".format(context)
        assert len(_live(timers, retry=True)) <= 1, "I2 two live retry timers ({})".format(context)
        if undelivered:
            assert len(_live(timers, retry=True)) == 1, "I3 kept commands with no retry timer ({})".format(context)
        if new:
            publishing_steps += 1

    # the end: broker up, then one retry delivers what was kept, and the last delivered payload per topic is the newest command
    if not stopped:
        mqtt.connected = True
        broker_up = True
        for _ in range(3):
            if not undelivered:
                break
            _live(timers, retry=True)[0].fire()
            for t, p in list(undelivered.items()):
                model_send(t, p)
        assert not undelivered, "commands still kept after broker up and one retry ({})".format(seed)
        last = {}
        for t, p in mqtt.published:
            last[t] = p
        for t, p in newest.items():
            assert last.get(t) == p, "topic {} last delivered {} expected newest {} (seed {})".format(t, last.get(t), p, seed)
    return publishing_steps


def test_fuzz_invariants_hold_for_every_seed():
    failing = []
    publishing = 0
    for seed in range(FUZZ_SEEDS):
        try:
            publishing += run_fuzz_seed(seed)
        except AssertionError as exc:
            failing.append((seed, str(exc)))
    print("fuzz: {} seeds x {} steps, {} failing, {} steps published".format(FUZZ_SEEDS, FUZZ_STEPS, len(failing), publishing))
    assert publishing > 0, "fuzz never published, the check is vacuous"
    assert failing == [], "failing seed {}: {} ({} failing in total)".format(failing[0][0], failing[0][1], len(failing))


def test_json_on_off_inside_the_field_is_read():
    rig = make_plugin(fan_settings(fanStateTopic=STATE, fanStateField="POWER", fanOnValue="ON", fanOffValue="OFF"))
    deliver(rig.plugin, STATE, b'{"POWER":"ON"}')
    assert temps(rig)["exhaust"] == (100, None)
    deliver(rig.plugin, STATE, b'{"POWER":"OFF"}')
    assert temps(rig)["exhaust"] == (0, None)


def test_json_boolean_inside_the_field_is_read():
    rig = make_plugin(fan_settings(fanStateTopic=STATE, fanStateField="$.on"))
    deliver(rig.plugin, STATE, b'{"on": true}')
    assert temps(rig)["exhaust"] == (100, None)
    deliver(rig.plugin, STATE, b'{"on": false}')
    assert temps(rig)["exhaust"] == (0, None)


def test_state_read_is_dropped_when_the_state_topic_changes():
    rig = make_plugin(fan_settings(fanStateTopic=STATE))
    deliver(rig.plugin, STATE, b"on")
    assert "exhaust" in temps(rig)
    rig.plugin._settings.data["fanStateTopic"] = "f/state2"
    rig.plugin.on_after_startup()
    assert "exhaust" not in temps(rig)


def test_state_read_is_dropped_when_the_state_field_changes():
    rig = make_plugin(fan_settings(fanStateTopic=STATE, fanStateField="$.pct"))
    deliver(rig.plugin, STATE, b'{"pct": 40}')
    rig.plugin._settings.data["fanStateField"] = "$.other"
    rig.plugin.on_after_startup()
    assert "exhaust" not in temps(rig)


def test_state_read_is_dropped_when_the_reader_goes_away_and_kept_on_an_unrelated_save():
    rig = make_plugin(fan_settings(fanStateTopic=STATE))
    deliver(rig.plugin, STATE, b"on")
    rig.plugin._settings.data["fanRunOnPercent"] = 50
    rig.plugin.on_after_startup()
    assert "exhaust" in temps(rig)
    rig.plugin._settings.data["fanEnabled"] = False
    rig.plugin.on_after_startup()
    assert "exhaust" not in temps(rig)
