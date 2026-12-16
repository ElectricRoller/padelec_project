"""Configuration loading for the GUI.

Built-in defaults are merged with GUI/config.json, so the JSON file only needs
to contain the values you want to change.
"""
import copy
import json
import logging
from pathlib import Path

log = logging.getLogger(__name__)

CONFIG_PATH = Path(__file__).resolve().parent / "config.json"

DEFAULTS = {
    "serial": {
        "default_port": "",
        "baudrate": 115200,
        "baudrates": [9600, 19200, 38400, 57600, 115200, 230400],
        "timeout_s": 0.3,
    },
    "polling": {
        "period_ms": 200,
    },
    "pwm": {
        "max_percent": 100,
        "zero_on_disconnect": True,
    },
    "ui": {
        "port_autorefresh_ms": 2000,
    },
    "console": {
        "max_lines": 1000,
    },
}


def _deep_merge(base, override):
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
    return base


def load_config(path=CONFIG_PATH):
    config = copy.deepcopy(DEFAULTS)
    try:
        with open(path, encoding="utf-8") as f:
            _deep_merge(config, json.load(f))
    except FileNotFoundError:
        log.info("No %s found, using built-in defaults", path)
    except (OSError, ValueError) as exc:
        log.warning("Could not read %s (%s), using built-in defaults", path, exc)
    return config
