import logging

import octoprint_mqttchambertemperature as m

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
