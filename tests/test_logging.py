import logging
import os
from unittest import mock

import flask
import pytest
from octoprint.access.permissions import Permissions
from octoprint.events import Events

import octoprint_mqttchambertemperature as m
from conftest import make_plugin

LOGGER = "octoprint.plugins.mqttchambertemperature.test_logging"


class LogfileSettings(object):
    def __init__(self, path):
        self.path = path

    def get_plugin_logfile_path(self, *args, **kwargs):
        return self.path


def _initialized(tmp_path, level):
    logger = logging.getLogger(LOGGER)
    logger.handlers = []
    logger.propagate = True
    logger.setLevel(level)
    plugin = m.MqttChamberTempPlugin()
    plugin._logger = logger
    plugin._settings = LogfileSettings(str(tmp_path / "plugin.log"))
    plugin.initialize()
    return logger


# OctoPrint applies the level saved on its Logging page before initialize() runs
def test_initialize_keeps_a_saved_debug_level(tmp_path):
    logger = _initialized(tmp_path, logging.DEBUG)
    assert logger.level == logging.DEBUG

    logger.debug("debug line")
    logger.handlers[0].flush()
    assert "debug line" in (tmp_path / "plugin.log").read_text()


def test_initialize_leaves_an_unset_level_to_the_parent(tmp_path):
    logger = _initialized(tmp_path, logging.NOTSET)
    assert logger.level == logging.NOTSET


def test_initialize_writes_to_the_plugin_file_only(tmp_path):
    logger = _initialized(tmp_path, logging.INFO)
    assert logger.propagate is False
    assert len(logger.handlers) == 1


def _plugin_at(level, caplog, **settings):
    caplog.set_level(level)
    base = dict(heaterMode="thermostat", mqttTargetTopic="t/target", fanEnabled=True, fanSetTopic="t/fan", fanRunOnMinutes=2.5,
                fanRunOnPercent=40)
    base.update(settings)
    rig = make_plugin(base)
    timers = []

    class HeldTimer(object):
        def __init__(self, fn):
            self.fn = fn

        def start(self):
            pass

        def cancel(self):
            pass

    rig.plugin._make_timer = lambda seconds, fn: timers.append(HeldTimer(fn)) or timers[-1]
    caplog.clear()
    return rig, timers


def _lines(caplog, level):
    return [r.getMessage() for r in caplog.records if r.levelno == level]


def test_a_run_on_names_its_start_and_its_end_at_info(caplog):
    rig, timers = _plugin_at(logging.INFO, caplog)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    assert _lines(caplog, logging.INFO) == ["print ended, exhaust fan runs on at 40% for 2.5 minutes"]
    caplog.clear()
    timers[-1].fn()
    assert _lines(caplog, logging.INFO) == ["exhaust fan run-on ended, sending the off"]


def test_shutdown_names_the_dropped_commands_and_the_cancelled_run_on(caplog):
    rig, timers = _plugin_at(logging.INFO, caplog)
    rig.plugin.on_event(Events.PRINT_DONE, {})
    rig.mqtt.connected = False
    rig.plugin.helper_set_target(0)
    caplog.clear()
    rig.plugin.on_shutdown()
    assert _lines(caplog, logging.INFO) == ["shutting down, exhaust fan run-on cancelled and nothing sent"]
    (dropped,) = _lines(caplog, logging.WARNING)
    assert "commands never delivered are dropped" in dropped and "'t/target': '0'" in dropped


def test_a_shutdown_with_nothing_waiting_says_nothing(caplog):
    rig, timers = _plugin_at(logging.DEBUG, caplog)
    rig.plugin.on_shutdown()
    assert caplog.records == []


def test_debug_names_each_command_sent_refused_and_retried(caplog):
    rig, timers = _plugin_at(logging.DEBUG, caplog)
    rig.plugin.helper_set_target(45)
    assert _lines(caplog, logging.DEBUG) == ["set_target [45.0] accepted", "sent [45] to [t/target]"]
    caplog.clear()
    rig.mqtt.connected = False
    rig.plugin.helper_set_fan(60)
    assert _lines(caplog, logging.DEBUG) == ["set_fan [60.0] accepted"]
    caplog.clear()
    timers[-1].fn()
    assert _lines(caplog, logging.DEBUG) == ["retried the kept commands, 1 still waiting"]
    caplog.clear()
    rig.plugin.heaterMode = "off"
    assert rig.plugin.helper_set_target(45) is False
    assert _lines(caplog, logging.DEBUG) == ["set_target [45.0] heater mode is off"]


@pytest.mark.parametrize("command, data, mode, words", [
    ("set_target", {"target": 45}, "thermostat", "answered 200 ok"),
    ("set_target", {"target": "hot"}, "thermostat", "answered 400 could not convert"),
    ("set_target", {"target": 45}, "off", "answered 409 heater mode is off"),
    ("set_moon", {}, "off", "answered 400 unknown command [set_moon]"),
])
def test_debug_names_each_api_answer(caplog, command, data, mode, words):
    rig, timers = _plugin_at(logging.DEBUG, caplog, heaterMode=mode)
    with flask.Flask("test").test_request_context(), mock.patch.object(Permissions.CONTROL, "can", return_value=True):
        rig.plugin.on_api_command(command, data)
    (line,) = [text for text in _lines(caplog, logging.DEBUG) if text.startswith("API command")]
    assert "[%s] data=[%s]" % (command, data) in line and words in line


def test_an_old_log_that_cannot_be_removed_is_named_and_the_start_goes_on(tmp_path):
    old = tmp_path / "plugin.log.3"
    old.write_text("old\n")
    os.utime(old, (0, 0))
    with mock.patch.object(m.os, "remove", side_effect=OSError("read-only folder")):
        logger = _initialized(tmp_path, logging.INFO)
    logger.handlers[0].flush()
    said = (tmp_path / "plugin.log").read_text()
    assert "unable to remove the old log file" in said and "plugin.log.3" in said and "read-only folder" in said


def test_only_rotated_files_of_this_log_age_out(tmp_path):
    for name in ("plugin.log", "plugin.log.1", "plugin.log.2026-01-01", "other.log.1", "plugin.logbook"):
        (tmp_path / name).write_text("old\n")
        os.utime(tmp_path / name, (0, 0))
    _initialized(tmp_path, logging.INFO)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["other.log.1", "plugin.log", "plugin.logbook"]


def test_a_payload_outside_ascii_reaches_the_file(tmp_path):
    logger = _initialized(tmp_path, logging.INFO)
    assert logger.handlers[0].encoding == "utf-8"  # never the system's own, which may be ASCII on a small host
    logger.info("21 °C ☀")
    logger.handlers[0].flush()
    assert "21 °C ☀" in (tmp_path / "plugin.log").read_text(encoding="utf-8")
