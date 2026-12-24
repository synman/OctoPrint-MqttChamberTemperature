"""The logging this plugin owes, proven on its real code. Fitted from the testing kit's template.

Carried beside `tests/log_reader.py`, copied whole from the kit. Nothing here reaches a printer, broker or camera:
the MQTT plugin is `conftest.FakeMqtt` and every log file lives in a temp folder.

- pervasive: each callback OctoPrint, MQTT or a timer calls, and each except block, writes a line or is named
  below with a reason. Each log call that builds its text early is named too.
- effective: a real operation at DEBUG writes lines that name it, and a real fault writes WARNING or above.
- switchable: the level flips on the running handler through OctoPrint's own Logging page code.
- bounded: the plugin's own rotating file, driven on the real handler set up by `initialize()`.

A reason starting "FINDING:" is a fault in the plugin that the owner has not ruled on. Fix it in the plugin and
delete the entry: each table turns red when an entry stops being true, and the check then guards the fix.

The template's content block (canary, single argument, forged line, full disk) is left out: the brief for this fit
asks for the four properties above. Its real-fault check is kept, under "effective".
"""

import ast
import datetime
import logging
import logging.handlers
import os
import re
import time
from pathlib import Path

import pytest
from octoprint.events import Events
from octoprint.plugins import logging as octoprint_logging_page

import log_reader
import octoprint_mqttchambertemperature as m
from conftest import deliver, make_plugin, save_settings

ROOT = Path(__file__).resolve().parent.parent
FILES = log_reader.python_files(ROOT)
SOURCE = "octoprint_mqttchambertemperature/__init__.py"
TREE = ast.parse((ROOT / SOURCE).read_text())
LOGGER = "octoprint.plugins.mqttchambertemperature"
LOG_FILE = "plugin_mqttchambertemperature.log"

# Files with no logger of their own. path: reason.
NO_LOGGER_NEEDED = {SOURCE: "logs through self._logger, the plugin logger OctoPrint injects"}
# Files that print. path: reason.
PRINTS_TO_STDOUT = {"setup.py": "the install script; pip shows the print when OctoPrint's setuptools is missing"}
# The owner ruled: initialize() cuts the logger off and adds its own rotating handler on purpose. function: reason.
OWN_HANDLER = {"initialize": "the plugin writes plugin_mqttchambertemperature.log itself, on purpose"}
# Except blocks that write no line and raise nothing. function: reason.
SILENT_BY_DESIGN = {
    "_parse_s": "None means no readable number, so the quiet except is right",
    "on_api_command": "answers 400 with the cause, and the line after the block logs both",
    "<module>": "setup.py prints why it cannot import OctoPrint's setuptools and exits",
}
# Callbacks with no log call of their own. name: reason.
QUIET_CALLBACKS = {
    "initialize": "it sets the log handler up; on_after_startup writes the first line",
    "is_api_protected": "answers a fixed value",
    "get_api_commands": "answers a fixed value",
    "get_update_information": "answers a fixed dictionary",
    "on_api_get": "a read that changes nothing",
    "helper_state": "a read that changes nothing",
    "on_temperatures_received": "runs on every temperature line from the printer, a line here would flood the file",
    "_on_fan_state_message": "on_mqtt_subscription writes topic and payload before it calls this",
    "_on_target_message": "on_mqtt_subscription writes topic and payload before it calls this",
    "handler": "on_mqtt_subscription writes topic and payload before it calls this",
    "on_event": "the heater and run-on code it calls writes the line when a print start or end does something",
    "expire": "_end_run_on_locked writes the line; a late callback of a cancelled timer does nothing",
}
# Log calls that build their text before the level is checked. "function: start of the message": reason.
EAGER_CALLS = {}
# Real operations that write no line at DEBUG. operation: reason.
SILENT_OPERATIONS = {}
# Levels of OctoPrint's Logging page that hide a warning. level: reason. The plugin adds no switch of its own.
HOST_LEVELS_THAT_HIDE = {
    "ERROR": "the operator's choice on OctoPrint's own Logging page, which every plugin obeys",
    "CRITICAL": "the operator's choice on OctoPrint's own Logging page, which every plugin obeys",
}
# What the plugin's own log file lacks. what: reason.
BOUND_FINDINGS = {
    "compress": "rotated files stay plain text; the README states the folder's largest size, 20 MB",
}


# --- pervasive: read from disk ----------------------------------------------------------------------


def _function_of(line, tree=TREE):
    holders = [f for f in log_reader._functions(tree) if f.lineno <= line <= f.end_lineno]
    return max(holders, key=lambda f: f.lineno).name if holders else "<module>"


def _split(item):
    path, _, line = item.partition(" ")[0].rpartition(":")
    return path, int(line)


def test_the_reader_saw_the_project():
    assert SOURCE in FILES and "setup.py" in FILES
    assert len(log_reader.log_calls(TREE)) >= 30


def test_modules_prints_and_switching_off():
    assert log_reader.modules_without_logger(ROOT, FILES) == sorted(NO_LOGGER_NEEDED)
    assert sorted({_split(i)[0] for i in log_reader.prints(ROOT, FILES)}) == sorted(PRINTS_TO_STDOUT)
    assert log_reader.disable_calls(ROOT, FILES) == []
    assert log_reader.set_level_calls(ROOT, FILES) == []
    assert log_reader.setups(ROOT, FILES) == []
    assert log_reader.unlogged_outside_calls(ROOT, FILES) == []
    # the owner's ruling covers one handler and one propagate = False, both in initialize()
    for found in (log_reader.propagate_off(ROOT, FILES), log_reader.handler_setups(ROOT, FILES)):
        assert [_function_of(_split(i)[1]) for i in found] == list(OWN_HANDLER), found
    # the one log file the reader finds is the one the bound tests below drive
    files = log_reader.log_files(ROOT, FILES)
    assert [_function_of(_split(i)[1]) for i in files] == list(OWN_HANDLER), files
    assert log_reader.unbounded_sinks(ROOT, FILES) == []


def test_each_except_block_writes_a_line_or_is_named():
    silent = []
    for name in FILES:
        tree = ast.parse((ROOT / name).read_text())
        calls = {id(c) for c in log_reader.log_calls(tree)}
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler):
                continue
            inner = [n for statement in node.body for n in ast.walk(statement)]
            if not any(id(n) in calls or isinstance(n, ast.Raise) for n in inner):
                silent.append(_function_of(node.lineno, tree))
    assert sorted(silent) == sorted(SILENT_BY_DESIGN)


def test_a_caught_fault_is_logged_at_warning_or_above():
    """The detail is off by default, so a fault written at DEBUG or INFO is a fault nobody sees."""
    low, seen = [], 0
    for name in FILES:
        parsed = ast.parse((ROOT / name).read_text())
        inside = {id(n) for h in ast.walk(parsed) if isinstance(h, ast.ExceptHandler) for s in h.body for n in ast.walk(s)}
        for call in log_reader.log_calls(parsed):
            if id(call) in inside:
                seen += 1
                if call.func.attr not in ("warning", "error", "exception", "critical"):
                    low.append("%s:%d" % (name, call.lineno))
    assert seen >= 5, "the scan saw too few lines in except blocks"
    assert low == []


def _named(node):
    """The function a callback argument names: `self.x`, `x`, or the handler a factory call returns."""
    if isinstance(node, ast.Call):
        factory = next(f for f in log_reader._functions(TREE) if f.name == node.func.attr)
        returned = next(n for n in ast.walk(factory) if isinstance(n, ast.Return) and isinstance(n.value, ast.Name))
        return returned.value.id
    return node.attr if isinstance(node, ast.Attribute) else node.id


def _callbacks():
    """Every function something outside the plugin calls, read from the class, __plugin_load__ and the source."""
    own = vars(m.MqttChamberTempPlugin)
    mixins = [b for b in m.MqttChamberTempPlugin.__mro__[1:] if b.__module__.startswith("octoprint.")]
    found = {n for n in own if not n.startswith("__") and any(n in dir(b) for b in mixins)}
    m.__plugin_load__()
    found |= {f.__name__ for f in [*m.__plugin_hooks__.values(), *m.__plugin_helpers__.values()]}
    # which argument of each registering call is the callback
    registrars = {"_make_timer": 1, "_add_reader": 2, "mqtt_subscribe": 1}
    for node in ast.walk(TREE):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", None) in registrars:
            found.add(_named(node.args[registrars[node.func.attr]]))
    return found


def test_each_callback_writes_a_line_or_is_named():
    callbacks = _callbacks()
    assert {"on_api_command", "hook_gcode_sending", "_retry", "expire", "_on_temp_message", "handler"} <= callbacks
    calls = log_reader.log_calls(TREE)
    quiet = {f.name for f in log_reader._functions(TREE)
             if f.name in callbacks and not any(f.lineno <= c.lineno <= f.end_lineno for c in calls)}  # fmt: skip
    # the first 1.11 releases do not ask a plugin whether its API is protected
    uncalled = {"is_api_protected"} - callbacks
    assert sorted(quiet) == sorted(set(QUIET_CALLBACKS) - uncalled)


def test_each_early_built_log_text_is_named():
    built = []
    for item in log_reader.eager_log_calls(ROOT, FILES):
        path, line = _split(item)
        assert path == SOURCE, item
        call = next(c for c in log_reader.log_calls(TREE) if c.lineno == line)
        texts = [n for n in ast.walk(call.args[0]) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
        text = min(texts, key=lambda n: (n.lineno, n.col_offset)).value  # the start of the message
        built.append("%s: %s" % (_function_of(line), text))
    unnamed = [b for b in built if sum(b.startswith(key) for key in EAGER_CALLS) != 1]
    stale = [key for key in EAGER_CALLS if sum(b.startswith(key) for b in built) != 1]
    assert (unnamed, stale) == ([], [])


def test_every_allowance_names_its_reason():
    tables = (NO_LOGGER_NEEDED, PRINTS_TO_STDOUT, OWN_HANDLER, SILENT_BY_DESIGN, QUIET_CALLBACKS, EAGER_CALLS,
              SILENT_OPERATIONS, HOST_LEVELS_THAT_HIDE, BOUND_FINDINGS)  # fmt: skip
    assert all(reason.strip() for table in tables for reason in table.values())


# --- the real plugin on its real handler -------------------------------------------------------------


class HeldTimer:
    """Stands in for threading.Timer, so a timer fires only when the test says so."""

    def __init__(self, seconds, fn):
        self.fn = fn
        self.daemon = True

    def start(self):
        pass

    def cancel(self):
        pass


@pytest.fixture
def logger():
    """The logger OctoPrint gives the plugin, clean before and after."""
    found = logging.getLogger(LOGGER)

    def reset():
        for handler in list(found.handlers):
            found.removeHandler(handler)
            handler.close()
        found.setLevel(logging.NOTSET)
        found.propagate = True

    reset()
    yield found
    reset()


class Running:
    """A started plugin whose initialize() writes its own file in a temp folder."""

    def __init__(self, folder, logger, **settings):
        self.path = folder / LOG_FILE
        base = dict(mqttTempTopic="t/temp", heaterMode="thermostat", mqttTargetTopic="t/target", fanEnabled=True,
                    fanSetTopic="t/fan", fanRunOnMinutes=1, readings=[dict(key="hum", topic="t/hum")])  # fmt: skip
        base.update(settings)
        self.rig = make_plugin(base)
        self.plugin, self.mqtt = self.rig.plugin, self.rig.mqtt
        self.timers = []
        self.plugin._make_timer = lambda seconds, fn: self.timers.append(HeldTimer(seconds, fn)) or self.timers[-1]
        self.plugin._logger = logger
        self.plugin._settings.get_plugin_logfile_path = lambda *a, **k: str(self.path)
        self.plugin.initialize()
        self.handler = logger.handlers[0]

    def read(self):
        self.handler.flush()
        return self.path.read_text() if self.path.exists() else ""

    def new(self, run):
        """The lines one operation adds."""
        before = len(self.read())
        run()
        return self.read()[before:]


@pytest.fixture
def running(tmp_path, logger):
    logger.setLevel(logging.DEBUG)
    return Running(tmp_path, logger)


# --- effective --------------------------------------------------------------------------------------


def test_debug_lines_name_what_happened(running):
    plugin = running.plugin
    said = running.new(lambda: deliver(plugin, "t/temp", "41.5"))
    assert "t/temp" in said and "41.5" in said
    said = running.new(lambda: plugin.hook_gcode_sending(None, "sending", "M141 S45", None, "M141"))
    assert "M141 S45" in said
    said = running.new(lambda: save_settings(plugin, dict(heaterMode="switch", mqttStateTopic="t/state")))
    assert "saving settings" in said and "unsubscribed from all topics" in said
    assert "subscribed to [t/state]" in said
    said = running.new(lambda: deliver(plugin, "t/state", b"on"))
    assert "last chamber state = [on]" in said


def test_the_silent_operations_are_the_named_ones(running):
    plugin = running.plugin

    def down():
        running.mqtt.connected = False
        plugin.helper_set_target(50)
        running.mqtt.connected = True

    operations = {
        "M106 sets the exhaust fan": lambda: plugin.hook_gcode_sending(None, "sending", "M106 P1 S255", None, "M106"),
        "set_target sends the heater target": lambda: plugin.helper_set_target(45),
        "a finished print starts the fan run-on": lambda: plugin.on_event(Events.PRINT_DONE, {}),
        "the run-on timer ends the fan": lambda: running.timers[-1].fn(),
        "shutdown drops a kept command": plugin.on_shutdown,
    }
    silent = []
    for what, run in operations.items():
        if what == "shutdown drops a kept command":
            down()
            assert plugin._undelivered
        sent = len(running.mqtt.published)
        if not running.new(run):
            silent.append(what)
        if what != "shutdown drops a kept command":
            assert len(running.mqtt.published) > sent, what + " sent nothing, so it drove nothing"
    assert not plugin._undelivered
    assert sorted(silent) == sorted(SILENT_OPERATIONS)


def _bad_payload(running):
    deliver(running.plugin, "t/temp", "not a number")


def _refused_subscribe(running):
    running.mqtt.fail_topics.add("t/temp")
    running.plugin.on_after_startup()


def _raising_publish(running):
    running.mqtt.error = ValueError("bad topic")
    running.plugin.helper_set_target(45)


def _broker_down(running):
    running.mqtt.connected = False
    running.plugin.helper_set_target(45)


def _timer_that_will_not_start(running):
    def refuse():
        raise RuntimeError("no more threads")

    def make(seconds, fn):
        timer = HeldTimer(seconds, fn)
        timer.start = refuse
        return timer

    running.plugin._make_timer = make


def _retry_timer_fails(running):
    _timer_that_will_not_start(running)
    _broker_down(running)


def _run_on_timer_fails(running):
    _timer_that_will_not_start(running)
    running.plugin.on_event(Events.PRINT_DONE, {})


# fault: (how to drive it, the lowest level its line may have, words the file must then hold; the first is its message)
FAULTS = {
    "a payload that is no number": (_bad_payload, logging.ERROR, ("handler failed for topic [t/temp]", "not a number")),
    "a refused subscribe": (_refused_subscribe, logging.WARNING, ("unable to subscribe to [t/temp]",)),
    "a publish that raises": (_raising_publish, logging.WARNING, ("publish to [t/target] raised", "bad topic")),
    "a broker that is down": (_broker_down, logging.WARNING, ("publish to [t/target] not sent, kept for retry",)),
    "a retry timer that will not start": (_retry_timer_fails, logging.WARNING,
                                          ("retry timer did not start", "no more threads")),  # fmt: skip
    "a run-on timer that will not start": (_run_on_timer_fails, logging.ERROR,
                                           ("run-on timer did not start", "no more threads")),  # fmt: skip
}


@pytest.mark.parametrize("fault", FAULTS)
def test_a_real_fault_writes_a_warning_at_the_default_level(tmp_path, logger, fault):
    logger.setLevel(logging.WARNING)
    running = Running(tmp_path, logger)
    drive, wanted, words = FAULTS[fault]
    # the plugin's file format holds no level name, so a second handler on the same logger reads it
    levels = []
    probe = logging.Handler()
    probe.emit = lambda record: levels.append((record.levelno, record.getMessage()))
    logger.addHandler(probe)
    said = running.new(lambda: drive(running))
    logger.removeHandler(probe)
    assert all(word in said for word in words), said
    assert any(level >= wanted and words[0] in text for level, text in levels), levels


def test_an_info_line_is_written_at_octoprints_own_default_levels(tmp_path, logger, monkeypatch):
    """OctoPrint starts with the root at WARNING and `octoprint` at INFO, and sets no level on the plugin's logger. A
    logger whose name is not under `octoprint` would lose every INFO line there."""
    identifier = re.search(r'plugin_identifier = "([^"]+)"', (ROOT / "setup.py").read_text()).group(1)
    assert LOGGER == "octoprint.plugins." + identifier
    monkeypatch.setattr(logging.getLogger(), "level", logging.WARNING)
    monkeypatch.setattr(logging.getLogger("octoprint"), "level", logging.INFO)
    monkeypatch.setattr(logging.getLogger("octoprint.plugins"), "level", logging.NOTSET)
    logging.root.manager._clear_cache()
    running = Running(tmp_path, logger)
    try:
        said = running.new(lambda: running.plugin.on_settings_migrate(running.plugin.get_settings_version(), None))
        assert "Migrated to settings" in said
        assert not logger.isEnabledFor(logging.DEBUG)
    finally:
        logging.root.manager._clear_cache()


# --- switchable: OctoPrint's Logging page -----------------------------------------------------------


@pytest.fixture
def logging_page(tmp_path):
    """OctoPrint's bundled Logging plugin: set(levels) is what its Save button runs."""

    class Settings:
        def getBaseFolder(self, kind):
            return str(tmp_path)

    page = octoprint_logging_page.LoggingPlugin()
    page._settings = Settings()
    page._logger = logging.getLogger("octoprint.plugins.logging")
    return page


def test_debug_flips_on_and_off_with_no_restart(running, logger, logging_page, tmp_path):
    handler = running.handler

    def heard(text):
        return text in running.new(lambda: deliver(running.plugin, "t/temp", text))

    logger.setLevel(logging.NOTSET)
    logging_page._set_logging_levels({LOGGER: "DEBUG"})
    assert heard("31.25")
    logging_page._set_logging_levels({})
    assert not heard("32.25")
    logging_page._set_logging_levels({LOGGER: "DEBUG"})
    assert heard("33.25")
    # newer pytest versions put their own capture handlers on this logger, so only the plugin's kind counts
    own = [h for h in logger.handlers if isinstance(h, logging.handlers.RotatingFileHandler)]
    assert own == [handler], "the flip needed a new handler"
    # the page keeps the level in logging.yaml, so it outlives a restart
    assert LOGGER in (tmp_path / "logging.yaml").read_text()


def test_no_level_up_to_warning_hides_a_warning(running, logger, logging_page):
    # OctoPrint 1.11 has no such list and its page offers the same five
    offered = getattr(octoprint_logging_page, "VALID_LOG_LEVELS", ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"])
    assert set(HOST_LEVELS_THAT_HIDE) == {name for name in offered if getattr(logging, name) > logging.WARNING}
    assert running.handler.level == logging.NOTSET and not running.handler.filters and not logger.filters
    for level in offered:
        if level in HOST_LEVELS_THAT_HIDE:
            continue
        logging_page._set_logging_levels({LOGGER: level})
        said = running.new(lambda: _bad_payload(running))
        assert "handler failed for topic [t/temp]" in said, level
        running.mqtt.connected = False
        running.plugin._undelivered.clear()
        said = running.new(lambda: running.plugin.helper_set_target(45))
        assert "kept for retry" in said, level


# --- bounded: the plugin's own rotating file --------------------------------------------------------


def _files(folder):
    return sorted(p.name for p in folder.iterdir() if p.name.startswith(LOG_FILE))


def _dated(folder, days_ago):
    day = datetime.date.today() - datetime.timedelta(days=days_ago)
    path = folder / ("%s.%s" % (LOG_FILE, day.isoformat()))
    path.write_text("old\n")
    then = time.time() - days_ago * 86400
    os.utime(path, (then, then))
    return path.name


def test_three_rotated_files_are_kept(running, logger, tmp_path):
    handler = running.handler
    assert type(handler) is logging.handlers.RotatingFileHandler
    assert (handler.maxBytes, handler.backupCount) == (5 * 1024 * 1024, 3)
    handler.maxBytes = 200
    for number in range(40):
        logger.debug("line %d %s", number, "x" * 60)
        assert len(_files(tmp_path)) <= 1 + 3, _files(tmp_path)
    assert len(_files(tmp_path)) == 1 + 3
    assert "line 39" in (tmp_path / LOG_FILE).read_text()


def test_a_start_keeps_the_files_younger_than_the_age_rule(tmp_path, logger):
    logger.setLevel(logging.DEBUG)
    made = {_dated(tmp_path, days_ago) for days_ago in (1, 29)}
    _dated(tmp_path, 31)
    Running(tmp_path, logger)
    assert {n for n in _files(tmp_path) if n != LOG_FILE} == made


# Each of these four reads one property and holds it against BOUND_FINDINGS. When the plugin gains the property the
# test turns red until the entry is deleted, and from then on it guards the property.


def test_the_size_of_one_file_is_capped(running, logger, tmp_path):
    line = "x" * 1000
    for _ in range(12000):
        logger.debug(line)
    running.handler.flush()
    written = 12_000_000
    assert ((tmp_path / LOG_FILE).stat().st_size < written) == ("size" not in BOUND_FINDINGS)


def test_old_files_age_out(tmp_path, logger):
    logger.setLevel(logging.DEBUG)
    old = {_dated(tmp_path, days_ago) for days_ago in (400, 401, 402)}
    Running(tmp_path, logger)
    assert (not old & set(_files(tmp_path))) == ("age" not in BOUND_FINDINGS)


def test_a_rotated_file_is_compressed(running, logger, tmp_path):
    logger.debug("before the rotation")
    running.handler.doRollover()
    logger.debug("after the rotation")
    (rotated,) = [n for n in _files(tmp_path) if n != LOG_FILE]
    gzipped = (tmp_path / rotated).read_bytes()[:2] == b"\x1f\x8b"
    assert gzipped == ("compress" not in BOUND_FINDINGS)


def test_the_readme_states_the_bound():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert (LOG_FILE in readme and "rotat" in readme.lower()) == ("readme" not in BOUND_FINDINGS)
