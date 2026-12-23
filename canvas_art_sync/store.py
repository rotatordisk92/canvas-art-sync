"""Settings and what was sent, as two small JSON files in the data folder."""
import json
import os
import threading

DATA = os.environ.get("DATA_DIR", "/data")
LIBRARY = os.path.join(DATA, "library")      # photos uploaded through the web page

DEFAULTS = {
    "tv_ip": "",
    "immich_url": "", "immich_key": "",
    "albums": [],                              # Immich album ids
    "latest_enabled": False, "latest_n": 50,
    "library_enabled": True,                   # the photos uploaded through this page
    "schedule": "daily", "time": "03:00", "every_hours": 6,
    "allow_when_lit": False,                   # scheduled runs also while the art is visible
    "max_per_run": 30,
    "portrait": "fit",                         # fit | skip
    "remove_unchosen": True,                   # photos no longer chosen are removed from the TV too
    "onboarded": False, "tv_tested": False,    # first-run guide finished; the TV test passed
}

_lock = threading.Lock()


def _path(name):
    return os.path.join(DATA, name)


def _read(name, default):
    try:
        with open(_path(name)) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _write(name, obj):
    os.makedirs(DATA, exist_ok=True)
    tmp = _path(name + ".tmp")
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1)
    os.replace(tmp, _path(name))


def settings():
    with _lock:
        return {**DEFAULTS, **_read("settings.json", {})}


def save_settings(**changes):
    with _lock:
        s = {**DEFAULTS, **_read("settings.json", {}), **changes}
        _write("settings.json", s)
        return s


def state():
    with _lock:
        return _read("state.json", {"sent": {}, "last_run": None, "next_run": None})


def update_state(fn):
    with _lock:
        st = _read("state.json", {"sent": {}, "last_run": None, "next_run": None})
        fn(st)
        _write("state.json", st)
        return st
