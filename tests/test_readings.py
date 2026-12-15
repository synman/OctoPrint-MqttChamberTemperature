import logging
import time
from unittest import mock

import octoprint.plugin

from conftest import deliver, make_plugin

TEMP = "t/temp"
HUM = "sensor/bme/humidity"
AMB = "sensor/bme/ambient"
BME = "sensor/bme"


def reading(key, topic, field="", fahrenheit=False):
    return dict(key=key, label=key, topic=topic, field=field, fahrenheit=fahrenheit)


def skip_warnings(caplog):
    return [r.getMessage() for r in caplog.records if "skipping extra reading" in r.getMessage()]


def test_plain_humidity_reading_is_reported_and_chamber_is_kept():
    rig = make_plugin({"readings": [reading("humidity", HUM)]})
    deliver(rig.plugin, HUM, b"45.5")
    temps = rig.plugin.on_temperatures_received(None, {})
    assert temps["humidity"] == (45.5, None)
    assert "C" in temps


def test_two_jsonpath_readings_on_one_topic_subscribe_once_and_keep_their_own_field():
    rig = make_plugin({"readings": [reading("humidity", BME, "$.hum"), reading("ambient", BME, "$.temp")]})
    assert [t for t, _ in rig.mqtt.subscribed] == [BME]
    deliver(rig.plugin, BME, b'{"hum": 45.5, "temp": 21.25}')
    temps = rig.plugin.on_temperatures_received(None, {})
    assert temps["humidity"] == (45.5, None)
    assert temps["ambient"] == (21.25, None)


def test_fahrenheit_reading_is_converted_to_celsius():
    rig = make_plugin({"readings": [reading("ambient", AMB, fahrenheit=True)]})
    deliver(rig.plugin, AMB, b"86")
    assert rig.plugin.on_temperatures_received(None, {})["ambient"] == (30.0, None)


def test_reading_is_rounded_to_two_decimals():
    rig = make_plugin({"readings": [reading("humidity", HUM)]})
    deliver(rig.plugin, HUM, b"45.126")
    assert rig.plugin.on_temperatures_received(None, {})["humidity"] == (45.13, None)


def test_reading_is_present_at_max_age_and_absent_one_second_later():
    rig = make_plugin({"readings": [reading("humidity", HUM)]})
    with mock.patch.object(rig.plugin, "_now", return_value=1000.0):
        deliver(rig.plugin, HUM, b"45.5")
    with mock.patch.object(rig.plugin, "_now", return_value=1300.0):
        assert "humidity" in rig.plugin.on_temperatures_received(None, {})
    with mock.patch.object(rig.plugin, "_now", return_value=1301.0):
        assert "humidity" not in rig.plugin.on_temperatures_received(None, {})


def test_reading_never_received_is_absent():
    rig = make_plugin({"readings": [reading("humidity", HUM)]})
    assert "humidity" not in rig.plugin.on_temperatures_received(None, {})


def test_max_age_below_one_falls_back_to_300():
    rig = make_plugin({"readings": [reading("humidity", HUM)], "readingMaxAge": 0})
    assert rig.plugin.readingMaxAge == 300


def test_max_age_of_one_is_kept_as_one():
    rig = make_plugin({"readings": [reading("humidity", HUM)], "readingMaxAge": 1})
    with mock.patch.object(rig.plugin, "_now", return_value=0.0):
        deliver(rig.plugin, HUM, b"45.5")
    with mock.patch.object(rig.plugin, "_now", return_value=1.0):
        assert "humidity" in rig.plugin.on_temperatures_received(None, {})
    with mock.patch.object(rig.plugin, "_now", return_value=2.0):
        assert "humidity" not in rig.plugin.on_temperatures_received(None, {})


def test_real_now_is_monotonic_clock():
    rig = make_plugin()
    before = time.monotonic()
    now = rig.plugin._now()
    after = time.monotonic()
    assert before <= now <= after


def test_invalid_entries_are_skipped_with_one_warning_each(caplog):
    caplog.set_level(logging.WARNING)
    valid = [reading("humidity", HUM), reading("ambient", AMB)]
    invalid = [
        reading("T0", HUM),
        reading("c", HUM),
        reading("C", HUM),
        reading("b", HUM),
        reading("T", HUM),
        reading("t", HUM),
        reading("1bad", HUM),
        reading("has space", HUM),
        reading("exhaust", HUM),
        reading("EXHAUST", HUM),
        reading("humidity", "sensor/other"),
        reading("nottopic", ""),
        dict(topic=HUM),
    ]
    rig = make_plugin({"readings": valid + invalid})

    assert len(skip_warnings(caplog)) == len(invalid)
    assert list(rig.plugin._reading_defs) == ["humidity", "ambient"]
    assert [t for t, _ in rig.mqtt.subscribed] == [HUM, AMB]

    deliver(rig.plugin, HUM, b"45.5")
    deliver(rig.plugin, AMB, b"21.0")
    temps = rig.plugin.on_temperatures_received(None, {})
    assert temps["humidity"] == (45.5, None)
    assert temps["ambient"] == (21.0, None)


def test_duplicate_key_check_is_case_sensitive():
    rig = make_plugin({"readings": [reading("humidity", HUM), reading("Humidity", AMB)]})
    assert list(rig.plugin._reading_defs) == ["humidity", "Humidity"]


def test_printer_reported_key_is_not_overwritten():
    rig = make_plugin({"readings": [reading("bed", HUM)]})
    deliver(rig.plugin, HUM, b"45.5")
    temps = rig.plugin.on_temperatures_received(None, {"bed": (60.0, 61.0)})
    assert temps["bed"] == (60.0, 61.0)


def test_malformed_message_keeps_last_value_and_does_not_raise():
    rig = make_plugin({"readings": [reading("humidity", HUM)]})
    deliver(rig.plugin, HUM, b"45.5")
    deliver(rig.plugin, HUM, b"not a number")
    assert rig.plugin.on_temperatures_received(None, {})["humidity"] == (45.5, None)


def test_settings_save_drops_removed_reading_and_keeps_kept_one():
    rig = make_plugin({"readings": [reading("humidity", HUM), reading("ambient", AMB)]})
    deliver(rig.plugin, HUM, b"45.5")
    deliver(rig.plugin, AMB, b"21.0")

    rig.plugin._settings.set(["readings"], [reading("humidity", HUM)])
    with mock.patch.object(octoprint.plugin.SettingsPlugin, "on_settings_save", new=lambda self, data: None):
        rig.plugin.on_settings_save({})

    temps = rig.plugin.on_temperatures_received(None, {})
    assert temps["humidity"] == (45.5, None)
    assert "ambient" not in temps
    assert "ambient" not in rig.plugin._readings


def test_null_readings_setting_is_treated_as_empty(caplog):
    caplog.set_level(logging.WARNING)
    rig = make_plugin({"readings": None, "mqttTempTopic": TEMP})
    assert rig.plugin._reading_defs == {}
    assert [t for t, _ in rig.mqtt.subscribed] == [TEMP]
    assert "not a list" not in caplog.text


def test_blank_heater_hysteresis_still_subscribes_temperature_topic():
    rig = make_plugin({"mqttTempTopic": TEMP, "heaterHysteresis": ""})
    assert [t for t, _ in rig.mqtt.subscribed] == [TEMP]


def test_default_settings_add_only_chamber_temperature():
    rig = make_plugin()
    defaults = rig.plugin.get_settings_defaults()
    assert defaults["readings"] == []
    assert defaults["readingMaxAge"] == 300
    assert set(rig.plugin.on_temperatures_received(None, {})) == {"C"}


def test_blank_or_junk_max_age_still_subscribes_temperature_topic():
    for value in ("", "abc", None):
        rig = make_plugin({"mqttTempTopic": TEMP, "readingMaxAge": value})
        assert [t for t, _ in rig.mqtt.subscribed] == [TEMP]
        assert rig.plugin.readingMaxAge == 300


def test_readings_setting_that_is_not_a_list_is_ignored(caplog):
    caplog.set_level(logging.WARNING)
    rig = make_plugin({"mqttTempTopic": TEMP, "readings": 5})
    assert [t for t, _ in rig.mqtt.subscribed] == [TEMP]
    assert rig.plugin._reading_defs == {}
    assert "not a list" in caplog.text


def test_non_object_entries_are_skipped_with_one_warning_each(caplog):
    caplog.set_level(logging.WARNING)
    rig = make_plugin({"readings": ["junk", 5, None, ["a"], reading("humidity", HUM)]})
    assert len(skip_warnings(caplog)) == 4
    deliver(rig.plugin, HUM, b"45.5")
    assert rig.plugin.on_temperatures_received(None, {})["humidity"] == (45.5, None)


def test_non_text_key_topic_or_field_is_skipped_with_one_warning_each(caplog):
    caplog.set_level(logging.WARNING)
    bad = [
        dict(key=5, topic=HUM),
        dict(key=None, topic=HUM),
        dict(key="ambient", topic=None),
        dict(key="ambient", topic=5),
        dict(key="ambient", topic=AMB, field=7),
    ]
    rig = make_plugin({"readings": bad + [reading("humidity", HUM)]})
    assert len(skip_warnings(caplog)) == len(bad)
    deliver(rig.plugin, HUM, b"45.5")
    assert rig.plugin.on_temperatures_received(None, {})["humidity"] == (45.5, None)


def test_none_field_counts_as_plain_number(caplog):
    caplog.set_level(logging.WARNING)
    rig = make_plugin({"readings": [reading("humidity", HUM, field=None)]})
    deliver(rig.plugin, HUM, b"45.5")
    assert rig.plugin.on_temperatures_received(None, {})["humidity"] == (45.5, None)
    assert skip_warnings(caplog) == []


class EvictOnLookup(dict):
    """Drops each key the moment it is looked up, as a settings save on the web thread could."""

    def __contains__(self, key):
        found = dict.__contains__(self, key)
        self.pop(key, None)
        return found

    def __getitem__(self, key):
        value = dict.__getitem__(self, key)
        self.pop(key, None)
        return value

    def get(self, key, default=None):
        value = dict.get(self, key, default)
        self.pop(key, None)
        return value


class RunOnFirstIteration(dict):
    """Runs a callback the first time the hook starts iterating this map, as a web-thread save could."""

    def __init__(self, items, callback):
        dict.__init__(self, items)
        self.callback = callback

    def __iter__(self):
        iterator = dict.__iter__(self)
        if self.callback is not None:
            callback, self.callback = self.callback, None
            callback()
        return iterator


def test_hook_reads_each_value_once_when_a_save_evicts_it_mid_hook():
    rig = make_plugin({"readings": [reading("humidity", HUM)]})
    deliver(rig.plugin, HUM, b"45.5")
    rig.plugin._readings = EvictOnLookup(rig.plugin._readings)
    assert rig.plugin.on_temperatures_received(None, {})["humidity"] == (45.5, None)


def test_settings_save_during_hook_iteration_leaves_the_iterated_map_intact():
    rig = make_plugin({"readings": [reading("humidity", HUM)]})
    deliver(rig.plugin, HUM, b"45.5")

    def save_with_two_readings():
        rig.plugin._settings.set(["readings"], [reading("humidity", HUM), reading("ambient", AMB)])
        with mock.patch.object(octoprint.plugin.SettingsPlugin, "on_settings_save", new=lambda self, data: None):
            rig.plugin.on_settings_save({})

    rig.plugin._reading_defs = RunOnFirstIteration(rig.plugin._reading_defs, save_with_two_readings)
    assert rig.plugin.on_temperatures_received(None, {})["humidity"] == (45.5, None)
    assert list(rig.plugin._reading_defs) == ["humidity", "ambient"]


def test_readers_map_is_not_replaced_until_it_is_complete():
    rig = make_plugin({"mqttTempTopic": TEMP})
    old = rig.plugin._readers
    seen = []
    settings = rig.plugin._settings
    real_get_int = settings.get_int

    def probing_get_int(path, *args, **kwargs):
        # readingMaxAge is read inside _load_readings, after the temperature reader is built and before the readings are
        if path == ["readingMaxAge"]:
            seen.append(rig.plugin._readers is old)
        return real_get_int(path, *args, **kwargs)

    settings.get_int = probing_get_int
    settings.set(["readings"], [reading("humidity", HUM)])
    with mock.patch.object(octoprint.plugin.SettingsPlugin, "on_settings_save", new=lambda self, data: None):
        rig.plugin.on_settings_save({})
    assert seen == [True]


def test_readers_map_is_swapped_in_before_any_topic_is_subscribed():
    rig = make_plugin({"mqttTempTopic": TEMP})
    seen = []
    rig.plugin.mqtt_subscribe = lambda topic, callback, **kw: seen.append((topic, set(rig.plugin._readers)))
    rig.plugin._settings.set(["readings"], [reading("humidity", HUM)])
    with mock.patch.object(octoprint.plugin.SettingsPlugin, "on_settings_save", new=lambda self, data: None):
        rig.plugin.on_settings_save({})
    assert seen == [(TEMP, {TEMP, HUM}), (HUM, {TEMP, HUM})]
