"""
ecobee_local.controller
=======================
A lightweight, standalone, fully-local controller for Ecobee thermostats over
Apple HomeKit (HAP). No cloud, no OAuth, no ecobee developer key, no Home
Assistant. Pair once with ecobee-pair, then use this to read and control.

Design
------
HomeKit access via aiohomekit is async, but most apps that want to use a
thermostat (Flask servers, scripts, GUIs) are synchronous. This module runs a
dedicated asyncio event loop on its own background thread and exposes a small
*synchronous* API that marshals calls onto that loop. It keeps a persistent
connection per thermostat, subscribes for push updates when possible, and runs
a periodic health poll as a safety net. Reads hit an in-memory cache so callers
never block on the device; only writes touch the thermostat.

Pairing files
-------------
Each thermostat is one JSON file created by ecobee-pair. Besides the HomeKit
keys, a file may include these, which this module reads (they're never sent
to the thermostat):

    "_label":  short id used in code / API calls (e.g. "main")
    "_name":   friendly display name (e.g. "Main Floor")
    "_modes":  allowed modes, e.g. ["off", "heat", "cool"] (optional; the
               constructor's modes= argument takes precedence)

Older files without these still work; the label falls back to the filename stem.

Three ways to tell the controller which thermostats to use
----------------------------------------------------------
1. Auto-discover EVERY pairing file in the folder (the easy default):

       ec = EcobeeController.from_folder()
       ec.start()

2. Auto-discover files matching a glob (e.g. only pair*.json):

       ec = EcobeeController.from_folder(pattern="pair*.json")

3. Explicit mapping of label -> filename or path (full control):

       ec = EcobeeController({"main": "pair.json", "up": "pair1.json"})

Then:

    ec.get_status()               # all thermostats
    ec.get_status("main")         # one
    ec.set_temp("main", 72)       # Fahrenheit
    ec.set_mode("main", EcobeeController.MODE_HEAT)
    ec.get_name("main")           # friendly display name

Modes (HomeKit TargetHeatingCoolingState): 0=off, 1=heat, 2=cool, 3=auto.
"""

import asyncio
import concurrent.futures
import copy
import functools
import glob
import json
import os
import sys
import threading
import time

from aiohomekit.controller import Controller
from aiohomekit.controller.ip.pairing import IpPairing
from aiohomekit.exceptions import (
    AuthenticationError, IncorrectPairingIdError, InvalidAuthTagError,
    InvalidSignatureError, UnpairedError,
)

# Errors that mean the thermostat no longer accepts our pairing keys (HomeKit
# was reset on it, or it was re-paired elsewhere, which gives it a new device
# id): re-pairing is the fix. Anything else while connecting means it simply
# didn't answer (network, power).
_PAIRING_ERRORS = (AuthenticationError, IncorrectPairingIdError,
                   InvalidAuthTagError, InvalidSignatureError, UnpairedError)


# HomeKit characteristic UUID prefixes for a thermostat service.
# aid/iid vary per device, so we locate characteristics by type prefix.
# All of these are standard Apple-defined characteristics (documented in the
# HAP spec), so they behave the same across ecobee models and firmwares.
_UUID = {
    "current_temp":    "00000011",  # CurrentTemperature (read, celsius)
    "target_temp":     "00000035",  # TargetTemperature (read/write, celsius)
    "mode":            "00000033",  # TargetHeatingCoolingState 0off1heat2cool3auto
    "running_state":   "0000000F",  # CurrentHeatingCoolingState 0off1heat2cool
    "cool_threshold":  "0000000D",  # CoolingThresholdTemperature (r/w, celsius)
    "heat_threshold":  "00000012",  # HeatingThresholdTemperature (r/w, celsius)
    "humidity":        "00000010",  # CurrentRelativeHumidity (read, percent)
    "display_units":   "00000036",  # TemperatureDisplayUnits 0=C 1=F (r/w)
    "target_fan":      "000000BF",  # TargetFanState 0=manual 1=auto (r/w)
    "current_fan":     "000000AF",  # CurrentFanState 0=inactive 1=idle 2=blowing
    "target_humidity": "00000034",  # TargetRelativeHumidity (r/w, percent) *
}
# * only present on models with a humidifier/dehumidifier (e.g. Smart Premium).
#   Setters/readers skip it gracefully when the characteristic is absent.

# ecobee VENDOR-specific comfort-profile characteristics. These are NOT standard
# HomeKit; they use ecobee's own full UUIDs and only appear on models that
# support comfort profiles (Smart/Premium, not the bare 3 lite). Verified by
# hardware testing and corroborated by the Home Assistant HomeKit-controller
# project (home-assistant/core issue #99524), which reports the same UUIDs and
# 0=home/1=sleep/2=away mapping. Value 3 is a hold (manual hold, "vacation", or
# any custom comfort profile all read back as 3, since HomeKit exposes only
# these four slots). Read via _COMFORT_READ, set via _COMFORT_WRITE.
_COMFORT_READ = "B7DDB9A3-54BB-4572-91D2-F1F5B0510F8C"   # current profile (r)
_COMFORT_WRITE = "1B300BC2-CFFC-47FF-89F9-BD6CCF5F2853"  # set profile (w)
_COMFORT_NAMES = {0: "home", 1: "sleep", 2: "away", 3: "hold"}
_COMFORT_VALUES = {v: k for k, v in _COMFORT_NAMES.items()}

# Characteristics that live on remote SENSOR accessories (and the thermostat's
# own built-in sensor). Standard Apple UUIDs, so uniform across models.
_SENSOR_UUID = {
    "name":         "00000023",  # Name (which room this sensor is)
    "temperature":  "00000011",  # CurrentTemperature (celsius)
    "occupancy":    "00000071",  # OccupancyDetected 0/1
    "motion":       "00000022",  # MotionDetected bool
    "battery":      "00000068",  # BatteryLevel percent
    "low_battery":  "00000079",  # StatusLowBattery 0 ok / 1 low
}

# which of the above are temperatures (stored celsius, exposed fahrenheit)
_TEMP_KEYS = ("current_temp", "target_temp", "cool_threshold", "heat_threshold")
# which are plain integer passthroughs in the cache
_INT_KEYS = ("mode", "running_state", "display_units", "target_fan",
             "current_fan", "target_humidity")

# get_status()["limits"] keys -> the characteristic each one describes
_LIMIT_KEYS = {"target": "target_temp", "heat_threshold": "heat_threshold",
               "cool_threshold": "cool_threshold"}

_MODE_ORDER = (0, 1, 2, 3)
_MODE_LABELS = {0: "off", 1: "heat", 2: "cool", 3: "auto"}


def _raw_metadata(raw):
    """
    {(aid, iid): characteristic dict} from the /accessories JSON exactly as
    the thermostat sent it (what list_accessories_and_characteristics()
    returns). Read metadata from here, not from aiohomekit's Characteristic
    objects: those fill in generic HomeKit defaults (e.g. min/max) when the
    thermostat publishes none, which would hide that it's missing.
    """
    meta = {}
    for acc in raw or []:
        for srv in acc.get("services", []):
            for ch in srv.get("characteristics", []):
                meta[(acc.get("aid"), ch.get("iid"))] = ch
    return meta


def _printable(text):
    """Text that came from a device made safe for a terminal: control
    characters (e.g. escape codes) are replaced with '?'."""
    return "".join(c if c.isprintable() else "?" for c in str(text))


def _real(x):
    """A finite int/float (not a bool, not text)."""
    import math
    return isinstance(x, (int, float)) and not isinstance(x, bool) \
        and math.isfinite(x)


def _allowed_modes(meta, mode_id):
    """Allowed mode names in order, from the mode characteristic's
    valid-values (or valid-values-range). All four if it publishes none,
    or publishes something unusable (wrong types, no known mode)."""
    ch = meta.get(mode_id) or {}
    values = ch.get("valid-values")
    rng = ch.get("valid-values-range")
    known = []
    if isinstance(values, list) and values:
        nums = [v for v in values if _real(v)]
        known = [m for m in _MODE_ORDER if m in nums]
    elif isinstance(rng, list) and len(rng) == 2 and all(map(_real, rng)):
        known = [m for m in _MODE_ORDER if rng[0] <= m <= rng[1]]
    if not known:
        known = list(_MODE_ORDER)
    return [_MODE_LABELS[m] for m in known]


def _limits(meta, main_ids):
    """({key: [min, max] in F}, {key: [min, max] in C}); None per key when
    the thermostat doesn't publish both."""
    f, c = {}, {}
    for key, char in _LIMIT_KEYS.items():
        ch = meta.get(main_ids.get(char)) or {}
        lo, hi = ch.get("minValue"), ch.get("maxValue")
        if _real(lo) and _real(hi) and lo <= hi:
            c[key] = [float(lo), float(hi)]
            f[key] = [_c_to_f(lo), _c_to_f(hi)]
        else:
            c[key] = f[key] = None
    return f, c


def _offline_reason(error, pairing=None):
    """"unpaired" or "unreachable" for an error raised while connecting."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, _PAIRING_ERRORS):
            return "unpaired"
        error = error.__cause__ or error.__context__
    # aiohomekit retries some failures in the background, so our own
    # timeout can fire first; the underlying error is kept on the connection
    last = getattr(getattr(pairing, "connection", None),
                   "last_connector_error", None)
    if isinstance(last, _PAIRING_ERRORS):
        return "unpaired"
    return "unreachable"


# keys ecobee-pair adds that are metadata, not HomeKit credentials
_META_KEYS = ("_label", "_name", "_modes")


def _check_modes(modes):
    """
    The allowed modes a user configured, as names in the usual order, or
    raise ValueError explaining what's wrong.
    """
    if not isinstance(modes, (list, tuple)):
        raise ValueError(f"modes must be a list of mode names "
                         f"(off/heat/cool/auto), not {modes!r}")
    if not modes:
        raise ValueError("modes needs at least one mode")
    names = []
    for m in modes:
        key = m.strip().lower() if isinstance(m, str) else m
        if key not in _MODE_LABELS.values():
            raise ValueError(f"unknown mode {m!r}: use off, heat, cool or auto")
        names.append(key)
    return [n for n in _MODE_LABELS.values() if n in names]


def _read_file_modes(path):
    """The "_modes" list from a pairing file, or None (missing or invalid;
    an invalid one is reported on stderr and ignored)."""
    try:
        with open(path, "r") as f:
            data = json.load(f)
    except Exception:
        return None
    if not isinstance(data, dict) or "_modes" not in data:
        return None
    try:
        return _check_modes(data["_modes"])
    except ValueError as e:
        print(f"[ecobee-local] warning: ignoring \"_modes\" in "
              f"{os.path.basename(path)}: {e}", file=sys.stderr)
        return None


def _blank_cache():
    """
    A fresh, all-unknown cache entry for one thermostat. Everything starts as
    "--" meaning 'not read yet / not supported by this model'. A real reading
    overwrites the fields the device actually exposes; anything the model lacks
    (e.g. target_humidity on a basic thermostat) stays "--" rather than a
    misleading 0.
    """
    entry = {"online": False}
    for k in _TEMP_KEYS:
        entry[k] = "--"
        entry[k + "_c"] = None
    for k in _INT_KEYS:
        entry[k] = "--"
    entry["humidity"] = "--"
    entry["comfort_mode"] = "--"   # home/sleep/away/hold, or -- if unsupported
    entry["comfort_raw"] = None
    entry["sensors"] = []  # list of remote-sensor dicts (Premium etc.)
    entry["modes"] = None          # allowed mode names; None until connected
    entry["limits"] = {k: None for k in _LIMIT_KEYS}      # [min, max] in F
    entry["limits_c"] = {k: None for k in _LIMIT_KEYS}    # [min, max] in C
    entry["offline_reason"] = None  # None, "unpaired" or "unreachable"
    entry["updated_at"] = None      # epoch seconds of the last reading
    return entry


# Folder name where pairing files live. Neutral by default so the library
# isn't tied to any one app. Override per-call with app_folder=... or the
# --folder CLI flag if you keep your credentials somewhere else (e.g. an
# existing project folder).
APP_NAME = "ecobee-local"


def default_app_folder():
    """Return the per-user credentials folder (matches ecobee_local.pair)."""
    if sys.platform == "win32":
        base = os.getenv("LOCALAPPDATA") or os.path.expanduser("~")
    else:
        base = os.path.expanduser("~")
    return os.path.join(base, APP_NAME)


def _c_to_f(c):
    return int(round(c * 9 / 5 + 32))


def _f_to_c_half(f):
    """Fahrenheit -> Celsius, snapped to 0.5 steps (HomeKit requirement)."""
    c = (float(f) - 32) * 5 / 9
    return round(c * 2) / 2


def _has_value(readings, cid):
    """
    True if this characteristic was read successfully. aiohomekit reports a
    characteristic it couldn't read (busy, timed out, ...) as
    {"status": <code>, "description": ...} with no "value"; such a failure
    must not take the whole thermostat offline, it just means "no new value".
    A value of None (some firmwares send null) counts as no value too.
    """
    return bool(cid) and (readings.get(cid) or {}).get("value") is not None


# what converting a value the device sent can raise: None/text where a number
# belongs (TypeError/ValueError), NaN (ValueError) or infinity (OverflowError)
_BAD_VALUE = (TypeError, ValueError, OverflowError)


def _number(value, what):
    """
    (float, None) for a usable number (numeric strings like "72" included),
    or (None, error-dict) for anything else: text, None, bools, NaN, inf.
    """
    import math
    bad = {"ok": False, "error": f"invalid {what} {value!r}"}
    if isinstance(value, bool):
        return None, bad
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None, bad
    if not math.isfinite(number) or abs(number) > 1e6:
        return None, bad   # (huge values would overflow the conversions)
    return number, None


def _write_error(result):
    """
    Return an error message if the thermostat rejected a write, else None.
    aiohomekit's put_characteristics does not raise on rejection: it returns
    {(aid, iid): {"status": <code>, "description": ...}} for the
    characteristics that failed (status 0, when present, means success).
    """
    for cid, info in (result or {}).items():
        status = (info or {}).get("status", 0)
        if status:
            desc = info.get("description") or "unknown error"
            return f"thermostat rejected the write: {desc} (status {status})"
    return None


def _is_pairing_file(path):
    """
    True if this JSON file holds HomeKit pairing credentials. Lets a folder
    scan skip an app's other JSON files (config, caches, ...) kept alongside
    the pairing files. Every pairing aiohomekit makes has AccessoryPairingID.
    """
    try:
        with open(path, "r") as f:
            data = json.load(f)
    except Exception:
        return False
    return isinstance(data, dict) and "AccessoryPairingID" in data


def _read_meta(path):
    """Return (label, name) from a pairing file, with sensible fallbacks."""
    stem = os.path.splitext(os.path.basename(path))[0]

    def text(value):
        # only non-empty strings count; anything else (lists, numbers, from a
        # hand-edited file) falls back instead of breaking label handling
        return value.strip() if isinstance(value, str) and value.strip() \
            else None
    try:
        with open(path, "r") as f:
            data = json.load(f)
        label = text(data.get("_label")) or stem
        name = text(data.get("_name")) or label
        return label, name
    except Exception:
        return stem, stem


def _notifies(method):
    """
    Decorator for async methods that take a label and may change that
    thermostat's status: tell on_change listeners afterwards (only if the
    status actually changed; see EcobeeController._notify).
    """
    @functools.wraps(method)
    async def wrapper(self, label, *args, **kwargs):
        try:
            return await method(self, label, *args, **kwargs)
        finally:
            self._notify(label)
    return wrapper


def _without_time(status):
    return {k: v for k, v in status.items() if k != "updated_at"}


_CALLBACK_THREAD_ERROR = (
    "can't be called from an on_change callback (callbacks run on the "
    "controller's own thread); hand the work to another thread instead")


class EcobeeController:
    MODE_OFF = 0
    MODE_HEAT = 1
    MODE_COOL = 2
    MODE_AUTO = 3

    # after set_comfort_mode, ignore read-backs that still show the previous
    # profile for this long (some models report the old one for a moment)
    _COMFORT_HOLD_SECONDS = 12.0

    # ecobee comfort profiles (vendor feature; Premium/Smart, not the 3 lite)
    COMFORT_HOME = "home"
    COMFORT_SLEEP = "sleep"
    COMFORT_AWAY = "away"
    COMFORT_HOLD = "hold"

    def __init__(self, pair_files=None, app_folder=None, poll_interval=30.0,
                 names=None, debug=False, comfort_warning=True, modes=None):
        """
        pair_files: dict of {label: filename_or_path}. Bare filenames are
                    resolved inside app_folder; absolute paths used as-is.
                    If None, nothing is loaded (use from_folder instead).
        app_folder: where bare filenames resolve (defaults to the app folder).
        poll_interval: seconds between safety-net health polls.
        names: optional {label: friendly_name} overrides. If not given, the
               name is read from the file's "_name" key, else equals the label.
        debug: if True, print HomeKit subscription events as they arrive
               (noisy; useful only when diagnosing push-update behaviour).
        comfort_warning: if True (default), the first time a comfort method is
               used, print a one-time note to stderr that comfort control
               depends on the thermostat's firmware and may not work on every
               model. Set False to silence it.
        modes: optional {label: ["off", "heat", "cool", ...]}: the modes each
               thermostat may be set to. get_status()["modes"], set_mode()
               and the GUI follow it. Use it when HomeKit doesn't tell (an
               Ecobee always reports all four, even with Auto Heat/Cool off)
               or to restrict what this program can choose. Takes precedence
               over a "_modes" list in the pairing file; without either, the
               thermostat's own HomeKit list is used. If the thermostat
               publishes a narrower list, only modes in both are allowed.
               Raises ValueError for unknown labels or mode names.
        """
        self.app_folder = app_folder or default_app_folder()
        self.poll_interval = poll_interval
        self.debug = debug
        self._comfort_warning = comfort_warning
        self._comfort_warned = False
        pair_files = pair_files or {}
        names = names or {}

        self._pair_paths = {}
        self._names = {}
        for label, fn in pair_files.items():
            path = fn if os.path.isabs(fn) else os.path.join(self.app_folder, fn)
            self._pair_paths[label] = path
            # priority: explicit names arg > file's _name > label
            _, file_name = _read_meta(path)
            self._names[label] = names.get(label, file_name)

        self.labels = list(self._pair_paths.keys())

        # user-configured allowed modes: constructor first, then the file
        if modes is None:
            modes = {}
        if not isinstance(modes, dict):
            raise ValueError("modes must be a dict of {label: [mode names]}")
        modes = {k: v for k, v in modes.items() if v is not None}
        unknown = [label for label in modes if label not in self._pair_paths]
        if unknown:
            raise ValueError(f"modes: unknown thermostat {unknown[0]!r} "
                             f"(have: {', '.join(self.labels) or 'none'})")
        self._configured_modes = {}
        for label, path in self._pair_paths.items():
            if label in modes:
                self._configured_modes[label] = _check_modes(modes[label])
            else:
                from_file = _read_file_modes(path)
                if from_file is not None:
                    self._configured_modes[label] = from_file

        self.cache = {label: _blank_cache() for label in self.labels}
        for label, allowed in self._configured_modes.items():
            self.cache[label]["modes"] = list(allowed)

        # per-label monotonic timestamp: until this time, device comfort
        # read-backs are ignored so a just-set profile isn't clobbered by a
        # lagging read (see _apply_reading and _set_comfort).
        self._comfort_hold = {label: 0 for label in self.labels}
        # the profile each thermostat reported before our last comfort write
        # (None: unknown, so ignore every read-back during the hold)
        self._comfort_before = {}

        self._state = {
            label: {"pairing": None, "ids": None, "sensors": None,
                    "lock": None, "meta": {}}
            for label in self.labels
        }

        # on_change listeners, and the last status each one was told about
        self._listeners = []
        self._last_seen = {label: self._snapshot(label)
                           for label in self.labels}

        self._loop = None
        self._loop_thread = None
        self._thread = None
        self._loop_ready = threading.Event()
        self._stopping = False
        # refreshes started by push events: tracked so stop() can cancel
        # them, and merged so a burst of events causes one read, not fifty
        self._push_tasks = set()
        self._push_pending = set()
        # commands submitted by _run, so stop() can cancel them too
        self._run_tasks = set()
        # each thermostat's connect-then-poll task (see _main)
        self._label_tasks = set()
        # set once every thermostat has had its first connection attempt
        self._first_connect_done = threading.Event()
        self._started = False

    # ---------------------------------------------------------- constructors

    @classmethod
    def from_folder(cls, app_folder=None, pattern="*.json", **kwargs):
        """
        Build a controller from every pairing file in a folder.

        app_folder: folder to scan (defaults to the per-user
                    ecobee-local folder, see default_app_folder()).
        pattern:    glob to match, e.g. "*.json" (default) or "pair*.json".
                    Files whose stem starts with "." are skipped, and so are
                    JSON files that aren't HomeKit pairings (so pairing files
                    can live next to other JSON files).
        Labels come from each file's "_label" key, else the filename stem.
        Duplicate labels are disambiguated by appending the stem.
        """
        folder = app_folder or default_app_folder()
        pair_files = {}
        for path in sorted(glob.glob(os.path.join(folder, pattern))):
            base = os.path.basename(path)
            if base.startswith(".") or not _is_pairing_file(path):
                continue
            label, _ = _read_meta(path)
            if label in pair_files:
                wanted = label
                label = f"{wanted}_{os.path.splitext(base)[0]}"
                n = 2
                while label in pair_files:
                    label = f"{wanted}_{os.path.splitext(base)[0]}_{n}"
                    n += 1
                print(f"[ecobee-local] warning: {base} also uses label "
                      f"'{wanted}' (already taken by "
                      f"{os.path.basename(pair_files[wanted])}); "
                      f"using '{label}' for it", file=sys.stderr)
            pair_files[label] = path
        return cls(pair_files, app_folder=folder, **kwargs)

    def add_thermostat(self, filename, label=None, name=None, modes=None):
        """
        Register one more pairing file after construction (before start()).
        modes: optional list of allowed mode names (see __init__); else the
        file's "_modes", if any. Returns the label used.
        """
        if self._started:
            raise RuntimeError("add_thermostat must be called before start()")
        path = filename if os.path.isabs(filename) \
            else os.path.join(self.app_folder, filename)
        file_label, file_name = _read_meta(path)
        label = label or file_label
        if label in self._pair_paths:
            raise ValueError(f"label '{label}' already registered")
        configured = _check_modes(modes) if modes is not None \
            else _read_file_modes(path)
        self._pair_paths[label] = path
        self._names[label] = name or file_name
        self.labels.append(label)
        self.cache[label] = _blank_cache()
        if configured is not None:
            self._configured_modes[label] = configured
            self.cache[label]["modes"] = list(configured)
        self._comfort_hold[label] = 0
        self._last_seen[label] = self._snapshot(label)
        self._state[label] = {"pairing": None, "ids": None, "sensors": None,
                              "lock": None, "meta": {}}
        return label

    # ---------------------------------------------------------------- public

    def start(self, wait_timeout=5.0, connect=True):
        """
        Spin up the background event loop. Idempotent.

        connect=True  (default): also open persistent connections to every
                      thermostat and run the health/poll loop. Use for normal
                      operation.
        connect=False: just start the loop and create locks, without opening
                      any connections. Use before a one-off dump_characteristics
                      so it's the only connection to the device (Ecobees limit
                      concurrent HomeKit connections).
        """
        if self._started:
            return
        # a previous stop() may still be finishing its shutdown in the
        # background (it only waits `timeout`); let it finish first, or it
        # would close the connections this start() opens
        old = self._thread
        if old is not None and old.is_alive():
            old.join(timeout=10)
            if old.is_alive():
                raise RuntimeError("the previous stop() is still closing "
                                   "connections; try start() again later")
        self._thread = None
        self._loop = None
        self._started = True
        self._stopping = False
        self._auto_connect = connect
        # a comfort hold from before the restart would make the first
        # readings look stale, and its re-read timer died with the old loop
        self._comfort_hold = {label: 0 for label in self.labels}
        self._comfort_before = {}
        self._first_connect_done.clear()
        self._loop_ready.clear()
        self._push_pending.clear()
        self._thread = threading.Thread(target=self._thread_main, daemon=True)
        self._thread.start()
        self._loop_ready.wait(timeout=wait_timeout)

    def __enter__(self):
        """
        with EcobeeController.from_folder() as ec: ...
        Starts the controller and waits for the first connections (see
        wait_ready), and always stops it on the way out, even on an error.
        """
        try:
            self.start()
            self.wait_ready()
        except BaseException:      # e.g. Ctrl+C while waiting to connect
            self.stop()
            raise
        return self

    def __exit__(self, exc_type, exc, tb):
        self.stop()
        return False

    def wait_ready(self, timeout=30.0):
        """
        Block until every thermostat has had its first connection attempt
        after start(), or until timeout seconds pass. Returns True if all of
        them are online. Returns quickly when a thermostat is unreachable
        (False), instead of sitting out the timeout.

        Use it right after start() when you need real readings straight
        away (get_status() is all "--" until the first connection).
        """
        if not self._started:
            return False
        self._first_connect_done.wait(timeout)
        return bool(self.labels) and all(
            self.cache[label]["online"] for label in self.labels)

    def stop(self, timeout=5.0):
        """
        Cleanly close all HomeKit connections and stop the background loop.
        Safe to call more than once. Frees the connection slots on each
        thermostat promptly instead of waiting for the process to exit.
        """
        if not self._started:
            return
        if self._on_loop_thread():
            raise RuntimeError(f"stop() {_CALLBACK_THREAD_ERROR}")
        if self._loop is None:
            # start() returned before its thread had made the loop
            self._loop_ready.wait(timeout)
        loop = self._loop
        if loop is None:
            # still no loop: tell the thread not to start one at all
            self._started = False
            self._stopping = True
            return
        # from here on, new commands fail straight away and nothing new
        # (push refreshes, reconnects) gets started
        self._started = False
        self._stopping = True

        async def _shutdown():
            # 1. Each thermostat's connect/poll task, refreshes started by
            # push events, and commands in flight (their callers get an
            # error now, and a connection they were opening gets closed).
            # Cancel each exactly once and give it time to unwind: a second
            # cancel during that cleanup makes Python 3.10's asyncio.wait_for
            # abandon the connection attempt it was cancelling. A cancel that
            # gets lost (3.10's wait_for can swallow one, and connection code
            # can turn it into its own error) is fine: with _stopping set,
            # polling ends by itself.
            pending = (set(self._push_tasks) | set(self._run_tasks)
                       | {t for t in self._label_tasks if not t.done()})
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.wait(pending, timeout=2.0)
            # 2. The main task, which normally just finished with them. Wait
            # for it too; otherwise the loop stops first and Python prints
            # "Task was destroyed but it is pending!" at exit. Cancel more
            # than once in case a cancel gets lost (see above).
            task = getattr(self, "_main_task", None)
            for _ in range(4):
                if task is None or task.done():
                    break
                task.cancel()
                await asyncio.wait({task}, timeout=0.5)
            for label in self.labels:
                st = self._state.get(label, {})
                pairing = st.get("pairing")
                if pairing is not None:
                    try:
                        await pairing.close()
                    except Exception:
                        pass
                    if st.get("pairing") is pairing:
                        st["pairing"] = None
                self.cache[label]["online"] = False
                self._notify(label)

        # The loop stops itself once the shutdown has finished, never in the
        # middle of it (that would leave connections open). stop() waits up
        # to `timeout` for that; a slower shutdown completes in the
        # background.
        try:
            fut = asyncio.run_coroutine_threadsafe(_shutdown(), loop)
            fut.add_done_callback(
                lambda _f: loop.call_soon_threadsafe(loop.stop))
        except Exception:
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
        # then release the loop, so a later start() gets a fresh one and
        # stray calls fail fast
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        if not loop.is_running():
            try:
                loop.close()
            except Exception:
                pass
        self._loop = None
        self._loop_thread = None
        if thread is None or not thread.is_alive():
            self._thread = None
        # (else keep it: the next start() waits for that shutdown to end)
        self._main_task = None

    def on_change(self, callback):
        """
        Call callback(label, status) whenever a thermostat's status changes,
        from anywhere: the thermostat itself, the ecobee app, a schedule, a
        sensor, going online/offline, or a command from this controller.
        status is the same dict get_status(label) returns (a copy).

        Returns a function that removes the callback again.

        Callbacks run on the controller's background thread, so keep them
        quick. They can't call this controller's commands (set_temp, ...):
        those return an error there. Hand such work to another thread.
        An exception in a callback is printed and otherwise ignored.
        """
        self._listeners.append(callback)

        def remove():
            try:
                self._listeners.remove(callback)
            except ValueError:
                pass    # already removed
        return remove

    def _snapshot(self, label):
        return copy.deepcopy(self._status_for(label))

    def _notify(self, label):
        """Tell listeners about label's status if it changed since last time."""
        if label not in self.cache:
            return
        status = self._snapshot(label)
        last = self._last_seen.get(label)
        if last is not None and _without_time(status) == _without_time(last):
            return   # nothing changed but the reading's timestamp
        self._last_seen[label] = status
        for callback in list(self._listeners):
            try:
                callback(label, copy.deepcopy(status))
            except Exception as e:
                print(f"[{label}] on_change callback failed: "
                      f"{type(e).__name__}: {e}", file=sys.stderr)

    def _on_loop_thread(self):
        return (self._loop_thread is not None
                and threading.get_ident() == self._loop_thread)

    def get_status(self, label=None):
        """
        Return cached status for one label, or all if label is None.

        In addition to the raw characteristics, each status includes computed
        fields so a UI never has to know HomeKit's quirks:

          setpoint_kind : "single" in heat/cool/off mode, "range" in auto mode
          display_target: the value(s) a UI should actually show:
                          - single-setpoint modes -> one number (F)
                          - auto mode              -> dict {"heat":F, "cool":F}
          target_temp   : blanked to None in auto mode, because the single
                          target is meaningless there (the device drives off
                          the heat/cool thresholds instead). Use heat_threshold
                          and cool_threshold, or display_target, in auto.
          modes         : the mode names this thermostat allows, in order,
                          e.g. ["off", "heat", "cool"]. Taken from the
                          valid-values the thermostat publishes for its mode
                          characteristic and re-read on every reconnect. If it
                          publishes none, all four are listed. None until the
                          first connect. Note: Ecobees always publish all four,
                          even with Auto Heat/Cool disabled on the thermostat
                          (and accept auto over HomeKit anyway); tested.
          limits        : {"target", "heat_threshold", "cool_threshold"} ->
                          [min, max] in F (limits_c: in C) as published by
                          the thermostat; None where it publishes no range.
          offline_reason: None while online (and before the first attempt);
                          "unpaired" if the thermostat no longer accepts our
                          pairing or the pairing file is missing/broken (fix:
                          re-pair); "unreachable" if it just didn't answer.
          updated_at    : epoch seconds of the last reading received from
                          the thermostat, or None before the first one.
        """
        if label is None:
            return {lbl: self._status_for(lbl) for lbl in self.labels}
        return self._status_for(label)

    def _status_for(self, label):
        # a deep copy: callers editing what they got (modes, limits,
        # sensors) must not change the controller's own state
        s = copy.deepcopy(self.cache[label])
        if s.get("mode") == self.MODE_AUTO:
            s["setpoint_kind"] = "range"
            s["display_target"] = {
                "heat": s.get("heat_threshold"),
                "cool": s.get("cool_threshold"),
            }
            # the lone target is not meaningful in auto; don't present it
            s["target_temp"] = None
        else:
            s["setpoint_kind"] = "single"
            s["display_target"] = s.get("target_temp")
        return s

    def get_name(self, label):
        """Friendly display name for a label."""
        return self._names.get(label, label)

    def list_thermostats(self):
        """Return [{'label':..., 'name':..., 'online':...}, ...]."""
        return [
            {"label": lbl, "name": self._names.get(lbl, lbl),
             "online": self.cache[lbl]["online"]}
            for lbl in self.labels
        ]

    def rename(self, label, name):
        """Change the in-memory display name (does not rewrite the file)."""
        if label in self._names:
            self._names[label] = name

    def _unknown(self, label):
        """Error dict if label isn't one of this controller's thermostats."""
        if label in self._state:
            return None
        return {"ok": False, "error": f"unknown thermostat {label!r}"}

    def _set_temperature(self, label, key, value, celsius, timeout):
        err = self._unknown(label)
        if err:
            return err
        number, err = _number(value, "temperature")
        if err:
            return err
        if celsius:
            coro = self._set_temp_char(label, key, temp_c=number)
        else:
            coro = self._set_temp_char(label, key, number)
        return self._run(coro, timeout=timeout)

    def set_temp(self, label, temp_f, timeout=12.0):
        """Set target temperature (Fahrenheit). Returns {'ok': bool, ...}."""
        return self._set_temperature(label, "target_temp", temp_f, False,
                                     timeout)

    def set_mode(self, label, mode_int, timeout=12.0):
        """
        Set mode: a MODE_* constant (0-3) or a name ("off", "heat", "cool",
        "auto"). Returns {'ok': bool, ...}.
        """
        err = self._unknown(label)
        if err:
            return err
        names = {"off": 0, "heat": 1, "cool": 2, "auto": 3}
        mode = None
        if isinstance(mode_int, str) and mode_int.strip().lower() in names:
            mode = names[mode_int.strip().lower()]
        else:
            number, _ = _number(mode_int, "mode")
            if number is not None and number.is_integer() \
                    and 0 <= number <= 3:
                mode = int(number)
        if mode is None:
            return {"ok": False,
                    "error": f"invalid mode {mode_int!r}: use 0-3 or "
                             f"off/heat/cool/auto"}
        allowed = self.cache[label].get("modes")
        if allowed is not None and _MODE_LABELS[mode] not in allowed:
            return {"ok": False,
                    "error": f"{_MODE_LABELS[mode]} mode is turned off on "
                             f"this thermostat"}
        return self._run(self._set_mode(label, mode), timeout=timeout)

    def set_heat_threshold(self, label, temp_f, timeout=12.0):
        """
        Set the heating threshold temperature (Fahrenheit). In auto mode the
        thermostat heats when the room falls below this. Returns {'ok': ...}.
        """
        return self._set_temperature(label, "heat_threshold", temp_f, False,
                                     timeout)

    def set_cool_threshold(self, label, temp_f, timeout=12.0):
        """
        Set the cooling threshold temperature (Fahrenheit). In auto mode the
        thermostat cools when the room rises above this. Returns {'ok': ...}.
        """
        return self._set_temperature(label, "cool_threshold", temp_f, False,
                                     timeout)

    def set_range(self, label, heat_f, cool_f, timeout=12.0):
        """
        Set both auto-mode thresholds (Fahrenheit) in one request, so the
        thermostat never sees an in-between pair that's too close together.
        heat_f must be below cool_f.

        Returns {'ok': True, 'heat_threshold': F, 'cool_threshold': F} with
        the values read back from the thermostat afterwards, which can
        differ from what was asked if a thermostat adjusts them. Ecobees
        accept any gap over HomeKit (tested down to 0.5 C in auto mode) and
        keep both values, so enforce a minimum gap yourself if you want one.
        """
        err = self._unknown(label)
        if err:
            return err
        heat, err = _number(heat_f, "temperature")
        if err:
            return err
        cool, err = _number(cool_f, "temperature")
        if err:
            return err
        heat_c, cool_c = _f_to_c_half(heat), _f_to_c_half(cool)
        if heat_c >= cool_c:
            why = "" if heat >= cool else (
                " (after rounding both to 0.5 C steps, as HomeKit takes "
                "them, they're equal)")
            return {"ok": False,
                    "error": f"heat ({heat_f}) must be below cool "
                             f"({cool_f}){why}"}
        return self._run(self._set_range(label, heat_c, cool_c),
                         timeout=timeout)

    def set_fan(self, label, auto, timeout=12.0):
        """
        Set fan mode. auto=True -> fan runs on the thermostat's schedule/auto;
        auto=False -> fan runs continuously (manual/on). Returns {'ok': ...}.
        """
        err = self._unknown(label)
        if err:
            return err
        val = 1 if auto else 0
        return self._run(
            self._set_int_char(label, "target_fan", val), timeout=timeout)

    def set_display_units(self, label, fahrenheit, timeout=12.0):
        """Set the on-device display units. fahrenheit=True -> F, False -> C."""
        err = self._unknown(label)
        if err:
            return err
        val = 1 if fahrenheit else 0
        return self._run(
            self._set_int_char(label, "display_units", val), timeout=timeout)

    # --- comfort profiles (ecobee vendor feature; Premium/Smart only) ---
    def _warn_comfort_once(self):
        """Print a one-time stderr note about comfort-firmware variability."""
        if self._comfort_warning and not self._comfort_warned:
            self._comfort_warned = True
            print(
                "[ecobee-local] note: comfort control (home/sleep/away) depends "
                "on the thermostat's firmware and does not work correctly on "
                "every model (e.g. the ecobee3 lite mis-reports it). Verify it "
                "behaves on your device. Pass comfort_warning=False to silence "
                "this.",
                file=sys.stderr,
            )

    def get_comfort_mode(self, label):
        """
        Return the current comfort profile as a string: "home", "sleep",
        "away", or "hold" (a manual hold, vacation, or any custom profile all
        report as "hold", since HomeKit exposes only these four slots).
        Returns "--" on models that don't expose comfort profiles (e.g. the
        ecobee3 lite). Reads from cache; no device round-trip.
        """
        self._warn_comfort_once()
        return self.cache.get(label, {}).get("comfort_mode", "--")

    def set_comfort_mode(self, label, mode, timeout=12.0):
        """
        Switch the comfort profile. mode is one of "home", "sleep", "away",
        or "hold" (or the COMFORT_* constants). "hold" holds the current
        temperature. Returns {'ok': bool, ...}; returns an error dict on
        models that don't expose comfort profiles.

        Note: this cannot switch to a *custom* comfort profile (those aren't
        addressable over HomeKit); it controls the three standard profiles
        plus a generic hold. Comfort control depends on device firmware and
        does not work correctly on every model (see comfort_warning).
        """
        self._warn_comfort_once()
        err = self._unknown(label)
        if err:
            return err
        key = str(mode).lower()
        if key not in _COMFORT_VALUES:
            return {"ok": False,
                    "error": f"unknown comfort mode '{mode}'; "
                             f"use home/sleep/away/hold"}
        return self._run(
            self._set_comfort(label, _COMFORT_VALUES[key]), timeout=timeout)

    # --- Celsius-direct setters (avoid the Fahrenheit round-trip) ---
    def set_temp_c(self, label, temp_c, timeout=12.0):
        """Set target temperature directly in Celsius (0.5-step)."""
        return self._set_temperature(label, "target_temp", temp_c, True,
                                     timeout)

    def set_heat_threshold_c(self, label, temp_c, timeout=12.0):
        """Set heating threshold directly in Celsius (0.5-step)."""
        return self._set_temperature(label, "heat_threshold", temp_c, True,
                                     timeout)

    def set_cool_threshold_c(self, label, temp_c, timeout=12.0):
        """Set cooling threshold directly in Celsius (0.5-step)."""
        return self._set_temperature(label, "cool_threshold", temp_c, True,
                                     timeout)

    def set_target_humidity(self, label, percent, timeout=12.0):
        """
        Set the target relative humidity (percent), on models with a
        humidifier/dehumidifier (e.g. Smart Premium). Returns an error dict
        on models that don't expose it.
        """
        err = self._unknown(label)
        if err:
            return err
        number, err = _number(percent, "humidity")
        if err or not 0 <= number <= 100:
            return {"ok": False,
                    "error": f"invalid humidity {percent!r}: use 0-100"}
        return self._run(
            self._set_int_char(label, "target_humidity", int(round(number))),
            timeout=timeout)

    def refresh(self, label, timeout=12.0):
        """Force an immediate read from the device into the cache."""
        err = self._unknown(label)
        if err:
            return err
        return self._run(self._refresh(label), timeout=timeout)

    def dump_characteristics(self, label, timeout=20.0):
        """
        Return a full inventory of every accessory/service/characteristic this
        thermostat exposes over HomeKit, including UUID type, description,
        current value, permissions (read/write/notify), unit and value range.

        Useful for discovering what a specific model supports so you can map
        extra characteristics (thresholds, humidity, air quality, ecobee
        vendor-specific ones) into the controller. Returns a list of dicts
        (one per characteristic); [{"error": ...}] if the pairing file is
        missing; or {"ok": False, "error": ...} if the pairing file is
        broken or the thermostat can't be reached.
        """
        err = self._unknown(label)
        if err:
            return err
        return self._run(self._dump(label), timeout=timeout)

    # ------------------------------------------------------------- internals

    def _run(self, coro, timeout=12.0):
        not_started = {"ok": False, "error": "controller not started"}
        if self._loop is None or not self._started:
            coro.close()
            return not_started
        if self._on_loop_thread():
            # waiting here would block the very loop that has to do the work
            coro.close()
            return {"ok": False, "error": f"commands {_CALLBACK_THREAD_ERROR}"}
        loop = self._loop          # read once: stop() may clear it any time
        if loop is None or not self._started or loop.is_closed():
            coro.close()
            return not_started

        async def tracked():
            task = asyncio.current_task()
            self._run_tasks.add(task)
            try:
                return await coro
            finally:
                self._run_tasks.discard(task)
        wrapper = tracked()
        try:
            fut = asyncio.run_coroutine_threadsafe(wrapper, loop)
        except RuntimeError:       # the loop was closed under us
            wrapper.close()
            coro.close()
            return not_started
        try:
            return fut.result(timeout=timeout)
        except concurrent.futures.CancelledError:
            return {"ok": False, "error": "controller stopped"}
        except concurrent.futures.TimeoutError:
            if fut.done():
                # the call itself finished (on Python 3.11+ a TimeoutError
                # raised inside it is this same class): pass its outcome on
                return fut.result()
            # We gave up waiting. Return an error like every other failure
            # (callers expect an {'ok': ...} dict) and cancel the call, so a
            # write that was still waiting (e.g. behind a reconnect) doesn't
            # land later after the caller was already told it failed.
            fut.cancel()
            return {"ok": False,
                    "error": "timed out (thermostat busy or reconnecting)"}

    def _thread_main(self):
        if self._stopping:
            return       # stop() came before this thread got going
        self._loop = asyncio.new_event_loop()
        self._loop_thread = threading.get_ident()
        asyncio.set_event_loop(self._loop)
        # queue _main before signalling ready, so it runs (and creates the
        # per-thermostat locks) before any call the caller makes after start()
        self._main_task = self._loop.create_task(self._main())
        self._loop_ready.set()
        self._loop.run_forever()

    async def _main(self):
        # locks are needed by every path (including dump), so always create them
        for label in self.labels:
            self._state[label]["lock"] = asyncio.Lock()
        if not getattr(self, "_auto_connect", True):
            self._first_connect_done.set()
            return  # loop-only mode; caller will drive dump/etc. explicitly
        # Each thermostat runs on its own: first connect, then poll. So one
        # that doesn't answer (up to ~20 s of timeouts per attempt) never
        # holds up the others. wait_ready() waits for every first attempt.
        remaining = set(self.labels)
        if not remaining:
            self._first_connect_done.set()

        async def run(label):
            try:
                await self._connect_first(label)
            finally:
                remaining.discard(label)
                if not remaining:
                    self._first_connect_done.set()
            await self._poll(label)
        loop = asyncio.get_running_loop()
        tasks = [loop.create_task(run(label)) for label in self.labels]
        self._label_tasks = set(tasks)       # stop() cancels these itself
        await asyncio.gather(*tasks)

    async def _connect_first(self, label):
        # go through _refresh (not _connect directly) so the initial
        # connect holds the per-thermostat lock; otherwise a refresh or
        # setter called right after start() could open a second
        # connection at the same time and the first would never be closed
        try:
            await self._refresh(label)
        except Exception as e:
            # never let one thermostat's surprise stop its polling (which
            # retries it) or the others
            print(f"[{label}] initial connect error: "
                  f"{type(e).__name__}: {e}")

    def _find_ids(self, pairing):
        """
        Return (main_ids, sensor_specs).

        main_ids: {key -> (aid, iid)} for the thermostat's own characteristics.
        sensor_specs: list of {key -> (aid,iid)} dicts, one per sensor accessory
                      (remote SmartSensors plus the thermostat's built-in
                      occupancy sensor), each carrying whatever of the
                      _SENSOR_UUID characteristics it exposes.

        Characteristics are read ONLY from inside the standard HomeKit
        Thermostat service (type 0000004A). This matters on feature-rich models
        (e.g. Smart Premium) whose accessory also exposes vendor-specific and
        Siri/Alexa services that can contain characteristics with overlapping
        type prefixes; scoping to the Thermostat service avoids grabbing the
        wrong one (which previously produced bogus mode/setpoint readings).
        """
        THERMOSTAT_SERVICE = "0000004A"
        target_prefix = _UUID["target_temp"]

        def svc_type(srv):
            return str(getattr(srv, "type", "")).upper()

        # locate the accessory + service that is the actual thermostat
        thermostat_aid = None
        thermostat_srv = None
        for acc in pairing.accessories:
            for srv in acc.services:
                if svc_type(srv).startswith(THERMOSTAT_SERVICE):
                    thermostat_aid = acc.aid
                    thermostat_srv = srv
                    break
            if thermostat_srv is not None:
                break

        # fallback: some firmwares may not label the service type as expected;
        # then fall back to "the service containing TargetTemperature"
        if thermostat_srv is None:
            for acc in pairing.accessories:
                for srv in acc.services:
                    for ch in srv.characteristics:
                        if ch.type.upper().startswith(target_prefix):
                            thermostat_aid = acc.aid
                            thermostat_srv = srv
                            break
                    if thermostat_srv is not None:
                        break
                if thermostat_srv is not None:
                    break

        # main ids: match characteristics ONLY within the thermostat service.
        # Accept either the full standard HAP UUID or the exact short form,
        # but NOT a loose prefix match (which could grab a vendor characteristic
        # that merely shares the first hex digits).
        HAP_SUFFIX = "-0000-1000-8000-0026BB765291"

        def type_matches(ch_type, prefix):
            t = ch_type.upper()
            p = prefix.upper()
            full = (prefix + HAP_SUFFIX).upper()
            # full 36-char UUID, or exact short forms like "00000035" / "35"
            return t == full or t == p or t == p.lstrip("0") or t == p + HAP_SUFFIX.upper()

        main_ids = {}
        for key, prefix in _UUID.items():
            found = None
            if thermostat_srv is not None:
                for ch in thermostat_srv.characteristics:
                    if type_matches(str(ch.type), prefix):
                        found = (thermostat_aid, ch.iid)
                        break
            main_ids[key] = found

        # comfort-profile characteristics: ecobee vendor UUIDs (full match).
        # Only present on comfort-capable models; None on the bare 3 lite.
        for key, full_uuid in (("comfort_read", _COMFORT_READ),
                               ("comfort_write", _COMFORT_WRITE)):
            found = None
            if thermostat_srv is not None:
                for ch in thermostat_srv.characteristics:
                    if str(ch.type).upper() == full_uuid.upper():
                        found = (thermostat_aid, ch.iid)
                        break
            main_ids[key] = found

        # sensor specs: per-accessory, grouped by SERVICE so a multi-service
        # accessory (thermostat with built-in occupancy) yields sensible groups.
        sensor_specs = []

        def collect_from_service(acc, srv):
            spec = {}
            for key, prefix in _SENSOR_UUID.items():
                for ch in srv.characteristics:
                    if ch.type.upper().startswith(prefix):
                        spec[key] = (acc.aid, ch.iid)
                        break
            return spec

        for acc in pairing.accessories:
            if acc.aid == thermostat_aid:
                # the thermostat's own built-in occupancy/motion. These may be
                # split across separate services; merge them into ONE builtin
                # entry so it reads like a single sensor.
                builtin = {}
                for srv in acc.services:
                    spec = collect_from_service(acc, srv)
                    if "occupancy" in spec or "motion" in spec:
                        for k, v in spec.items():
                            builtin.setdefault(k, v)
                if builtin:
                    builtin.pop("name", None)  # use a fixed label instead
                    builtin.setdefault("temperature", main_ids.get("current_temp"))
                    builtin["_builtin"] = True
                    sensor_specs.append(builtin)
            else:
                # a separate accessory: a remote SmartSensor. Merge all its
                # services into one spec (temp, occupancy, motion, battery).
                # A sensor the thermostat lists with no readings right now
                # (e.g. one that went dark) is kept too, with its values
                # unknown, rather than silently left out.
                merged = {}
                for srv in acc.services:
                    for key, val in collect_from_service(acc, srv).items():
                        merged.setdefault(key, val)
                if merged:
                    merged["_builtin"] = False
                    sensor_specs.append(merged)

        return main_ids, sensor_specs

    def _wanted(self, main_ids, sensor_specs):
        """Flatten every (aid, iid) we want to read into a list."""
        # comfort_write is write-only; never include it in a read/subscribe set
        want = [v for k, v in main_ids.items() if v and k != "comfort_write"]
        for spec in sensor_specs:
            for key, val in spec.items():
                if key == "_builtin":
                    continue
                if val:
                    want.append(val)
        # dedupe (a built-in sensor may reuse the thermostat's temp id)
        seen = set()
        out = []
        for v in want:
            if v not in seen:
                seen.add(v)
                out.append(v)
        return out

    def _apply_reading(self, label, main_ids, sensor_specs, readings):
        # A characteristic that failed to read, or sent a value that can't be
        # used, keeps its last good value (or "--" if it has never been
        # read); the thermostat stays online.
        cache = self.cache[label]
        for key in _UUID:
            cid = main_ids.get(key)
            if not _has_value(readings, cid):
                continue
            raw = readings[cid]["value"]
            try:
                if key in _TEMP_KEYS:
                    f = _c_to_f(raw)
                    cache[key] = f                 # Fahrenheit (rounded int)
                    cache[key + "_c"] = raw        # raw Celsius from device
                elif key == "humidity":
                    cache[key] = int(round(raw))
                else:  # integer state characteristics
                    cache[key] = int(raw)
            except _BAD_VALUE:
                continue

        # comfort profile (ecobee vendor characteristic), if this model has it.
        # Guard: if the user set a comfort mode within the last few seconds,
        # don't let a device read-back overwrite it. Some models (notably the
        # ecobee3 lite) briefly keep reporting the OLD profile after a change
        # (a known ecobee reporting lag), which would otherwise make the UI
        # flip back to the previous value. The optimistic value set in
        # _set_comfort wins until the device catches up.
        # Only read-backs still showing the profile from BEFORE the write are
        # ignored; anything else is a real change (e.g. made at the wall)
        # and ends the hold.
        cid = main_ids.get("comfort_read")
        stale = False
        if time.monotonic() < self._comfort_hold.get(label, 0):
            before = self._comfort_before.get(label)
            try:
                now = int(readings[cid]["value"]) \
                    if _has_value(readings, cid) else None
            except _BAD_VALUE:
                now = None
            if before is None or now is None or now == before:
                stale = True
            else:
                self._comfort_hold[label] = 0
        if stale:
            pass  # keep the optimistic value; skip this read-back
        elif _has_value(readings, cid):
            raw = readings[cid]["value"]
            try:
                cache["comfort_mode"] = _COMFORT_NAMES.get(int(raw), "hold")
                cache["comfort_raw"] = int(raw)
            except _BAD_VALUE:
                cache["comfort_mode"] = "--"
                cache["comfort_raw"] = None
        elif cid and cid in readings:
            pass  # read failed this time; keep the last good value
        else:
            cache["comfort_mode"] = "--"   # not supported on this model
            cache["comfort_raw"] = None

        # build the sensors list fresh each read
        sensors = []
        for i, spec in enumerate(sensor_specs):
            s = {"builtin": bool(spec.get("_builtin"))}
            # name
            nid = spec.get("name")
            s["name"] = (readings.get(nid, {}) or {}).get("value") if nid else None
            if not s["name"]:
                s["name"] = "Built-in" if s["builtin"] else f"Sensor {i+1}"
            # temperature -> F, plus raw Celsius
            # (a sensor value that failed or can't be used is None)
            tid = spec.get("temperature")
            s["temperature"] = s["temperature_c"] = None
            if _has_value(readings, tid):
                try:
                    s["temperature"] = _c_to_f(readings[tid]["value"])
                    s["temperature_c"] = readings[tid]["value"]
                except _BAD_VALUE:
                    pass
            # occupancy / motion -> bool
            for k in ("occupancy", "motion"):
                cid = spec.get(k)
                if _has_value(readings, cid):
                    v = readings[cid]["value"]
                    s[k] = bool(v) if not isinstance(v, str) else (v.lower() == "y")
                else:
                    s[k] = None
            # battery + low battery
            bid = spec.get("battery")
            s["battery"] = None
            if _has_value(readings, bid):
                try:
                    s["battery"] = int(readings[bid]["value"])
                except _BAD_VALUE:
                    pass
            lid = spec.get("low_battery")
            s["low_battery"] = (bool(readings[lid]["value"])
                                if _has_value(readings, lid) else None)
            sensors.append(s)
        cache["sensors"] = sensors
        cache["online"] = True
        cache["offline_reason"] = None
        cache["updated_at"] = time.time()

    def _make_callback(self, label):
        # On any subscription event we simply re-poll the floor. The exact
        # callback argument shape varies across aiohomekit versions, so rather
        # than parse it we trigger a lightweight refresh, which is always
        # correct. Events are logged only when debug=True.
        def _cb(*args, **kwargs):
            if self.debug:
                print(f"[{label}] event: args={args!r} kwargs={kwargs!r}")
            loop = self._loop
            if self._stopping or loop is None:
                return
            if label in self._push_pending:
                return      # a refresh is already queued; it will see this
            self._push_pending.add(label)
            try:
                loop.call_soon_threadsafe(self._start_push_refresh, label)
            except Exception as e:
                self._push_pending.discard(label)
                if self.debug:
                    print(f"[{label}] callback reschedule failed: {e}")
        return _cb

    def _request_refresh(self, label):
        """Runs on the loop: refresh label soon, unless one is queued."""
        if self._stopping or label in self._push_pending:
            return
        self._push_pending.add(label)
        self._start_push_refresh(label)

    def _start_push_refresh(self, label):
        """Runs on the loop: start (and track) one refresh for a push."""
        if self._stopping:
            self._push_pending.discard(label)
            return
        task = self._loop.create_task(self._push_refresh(label))
        self._push_tasks.add(task)
        task.add_done_callback(self._push_tasks.discard)

    async def _push_refresh(self, label):
        # events arriving from now on need a new read, so queue another
        self._push_pending.discard(label)
        await self._refresh(label)

    @_notifies
    async def _connect(self, label):
        if self._stopping:
            return False
        path = self._pair_paths[label]
        if not os.path.exists(path):
            print(f"[{label}] pairing file missing: {path}")
            self.cache[label]["online"] = False
            self.cache[label]["offline_reason"] = "unpaired"
            return False
        pairing = None
        try:
            try:
                with open(path, "r") as f:
                    pdata = json.load(f)
            except ValueError as e:
                # a broken pairing file: re-pairing is the fix
                print(f"[{label}] connect failed: {type(e).__name__}: {e}")
                self.cache[label]["online"] = False
                self.cache[label]["offline_reason"] = "unpaired"
                return False
            if not isinstance(pdata, dict):
                print(f"[{label}] pairing file is not a JSON object")
                self.cache[label]["online"] = False
                self.cache[label]["offline_reason"] = "unpaired"
                return False
            if not pdata:
                print(f"[{label}] pairing file empty")
                self.cache[label]["online"] = False
                self.cache[label]["offline_reason"] = "unpaired"
                return False

            # strip our metadata keys before handing creds to aiohomekit
            creds = {k: v for k, v in pdata.items() if k not in _META_KEYS}

            controller = Controller()
            pairing = IpPairing(controller, creds)

            raw = await asyncio.wait_for(
                pairing.list_accessories_and_characteristics(), timeout=10.0
            )
            main_ids, sensor_specs = self._find_ids(pairing)
            # allowed modes and setting ranges, re-read on every connect
            # (a thermostat may change what it publishes)
            # (odd metadata must never cost us the connection)
            try:
                meta = _raw_metadata(raw)
                published = _allowed_modes(meta, main_ids.get("mode"))
                limits = _limits(meta, main_ids)
            except Exception:
                meta, published = {}, [_MODE_LABELS[m] for m in _MODE_ORDER]
                limits = _limits({}, {})
            self._state[label]["meta"] = meta
            cache = self.cache[label]
            configured = self._configured_modes.get(label)
            cache["modes"] = published if configured is None else [
                m for m in configured if m in published]
            if configured is not None and not cache["modes"]:
                print(f"[{label}] warning: none of the configured modes "
                      f"({', '.join(configured)}) are available on this "
                      f"thermostat (it has {', '.join(published)}); no mode "
                      f"can be set", file=sys.stderr)
            cache["limits"], cache["limits_c"] = limits

            want = self._wanted(main_ids, sensor_specs)
            readings = await asyncio.wait_for(
                pairing.get_characteristics(want), timeout=10.0
            )
            self._apply_reading(label, main_ids, sensor_specs, readings)

            try:
                await pairing.subscribe(set(want))
                pairing.dispatcher_connect(self._make_callback(label))
                if self.debug:
                    print(f"[{label}] subscribed to {len(want)} characteristics")
            except Exception as sub_err:
                print(f"[{label}] subscribe failed ({sub_err}); polling only")

            self._state[label]["pairing"] = pairing
            self._state[label]["ids"] = main_ids
            self._state[label]["sensors"] = sensor_specs
            if self.debug:
                ns = len(sensor_specs)
                print(f"[{label}] connected "
                      f"({self.cache[label]['current_temp']}F, "
                      f"target {self.cache[label]['target_temp']}F, "
                      f"{ns} sensor(s))")
            return True
        except Exception as e:
            # close the half-open pairing, otherwise aiohomekit keeps retrying
            # it in the background forever and leaks a socket per attempt
            if pairing is not None:
                try:
                    await pairing.close()
                except Exception:
                    pass
            print(f"[{label}] connect failed: {type(e).__name__}: {e}")
            self.cache[label]["online"] = False
            self.cache[label]["offline_reason"] = _offline_reason(e, pairing)
            self._state[label]["pairing"] = None
            return False
        except BaseException:
            # cancelled (stop(), or a command that timed out): close the
            # half-open pairing too, it was never stored anywhere
            if pairing is not None:
                try:
                    await pairing.close()
                except Exception:
                    pass
            raise

    @_notifies
    async def _refresh(self, label):
        st = self._state[label]
        async with st["lock"]:
            pairing = st["pairing"]
            main_ids = st["ids"]
            sensor_specs = st.get("sensors") or []
            if pairing is None:
                await self._connect(label)
                return
            try:
                want = self._wanted(main_ids, sensor_specs)
                readings = await asyncio.wait_for(
                    pairing.get_characteristics(want), timeout=8.0
                )
                self._apply_reading(label, main_ids, sensor_specs, readings)
            except Exception as e:
                if self.debug:
                    print(f"[{label}] refresh failed ({type(e).__name__}); reconnecting")
                self.cache[label]["online"] = False
                try:
                    await pairing.close()
                except Exception:
                    pass
                st["pairing"] = None
                await self._connect(label)

    async def _set_temp(self, label, temp_f):
        return await self._set_temp_char(label, "target_temp", temp_f)

    async def _set_mode(self, label, mode_int):
        return await self._set_int_char(label, "mode", int(mode_int))

    @_notifies
    async def _set_temp_char(self, label, key, temp_f=None, temp_c=None):
        """
        Write a temperature characteristic. Provide either temp_f (Fahrenheit,
        converted to 0.5-step Celsius) or temp_c (Celsius, sent directly and
        snapped to 0.5 steps). temp_c avoids the F round-trip so a Celsius user
        can set exact half-degree values.
        """
        st = self._state[label]
        async with st["lock"]:
            pairing = st["pairing"]
            ids = st["ids"]
            if pairing is None:
                return {"ok": False, "error": "not connected"}
            if not ids or not ids.get(key):
                return {"ok": False,
                        "error": f"this thermostat does not expose '{key}'"}
            aid, iid = ids[key]
            if temp_c is not None:
                c_val = round(float(temp_c) * 2) / 2
            else:
                c_val = _f_to_c_half(temp_f)
            try:
                result = await asyncio.wait_for(
                    pairing.put_characteristics([(aid, iid, c_val)]),
                    timeout=8.0,
                )
                err = _write_error(result)
                if err:
                    return {"ok": False, "error": err}
                # update cache in both units
                self.cache[label][key] = _c_to_f(c_val)
                self.cache[label][key + "_c"] = c_val
                return {"ok": True}
            except Exception as e:
                return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    @_notifies
    async def _set_range(self, label, heat_c, cool_c):
        st = self._state[label]
        async with st["lock"]:
            pairing = st["pairing"]
            ids = st["ids"]
            if pairing is None:
                return {"ok": False, "error": "not connected"}
            hid = (ids or {}).get("heat_threshold")
            cid = (ids or {}).get("cool_threshold")
            if not hid or not cid:
                return {"ok": False, "error": "this thermostat does not "
                        "expose 'heat_threshold' and 'cool_threshold'"}
            try:
                result = await asyncio.wait_for(
                    pairing.put_characteristics(
                        [(*hid, heat_c), (*cid, cool_c)]),
                    timeout=8.0,
                )
                err = _write_error(result)
                if err:
                    return {"ok": False, "error": err}
                # read back what the thermostat actually kept (it may move
                # one threshold; Ecobees were tested not to)
                try:
                    readings = await asyncio.wait_for(
                        pairing.get_characteristics([hid, cid]), timeout=8.0)
                except Exception:
                    readings = {}
                cache = self.cache[label]
                for key, char, sent in (("heat_threshold", hid, heat_c),
                                        ("cool_threshold", cid, cool_c)):
                    value = sent
                    if _has_value(readings, char):
                        value = readings[char]["value"]
                    try:
                        cache[key] = _c_to_f(value)
                        cache[key + "_c"] = value
                    except _BAD_VALUE:
                        cache[key] = _c_to_f(sent)
                        cache[key + "_c"] = sent
                return {"ok": True, "heat_threshold": cache["heat_threshold"],
                        "cool_threshold": cache["cool_threshold"]}
            except Exception as e:
                return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    @_notifies
    async def _set_int_char(self, label, key, value):
        """Write an integer-valued state characteristic."""
        st = self._state[label]
        async with st["lock"]:
            pairing = st["pairing"]
            ids = st["ids"]
            if pairing is None:
                return {"ok": False, "error": "not connected"}
            if not ids or not ids.get(key):
                return {"ok": False,
                        "error": f"this thermostat does not expose '{key}'"}
            aid, iid = ids[key]
            try:
                result = await asyncio.wait_for(
                    pairing.put_characteristics([(aid, iid, int(value))]),
                    timeout=8.0,
                )
                err = _write_error(result)
                if err:
                    return {"ok": False, "error": err}
                self.cache[label][key] = int(value)
                return {"ok": True}
            except Exception as e:
                return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    @_notifies
    async def _set_comfort(self, label, value):
        """Write the comfort-profile selector (ecobee vendor characteristic)."""
        st = self._state[label]
        async with st["lock"]:
            pairing = st["pairing"]
            ids = st["ids"]
            if pairing is None:
                return {"ok": False, "error": "not connected"}
            if not ids or not ids.get("comfort_write"):
                return {"ok": False,
                        "error": "this thermostat does not expose comfort "
                                 "profiles"}
            aid, iid = ids["comfort_write"]
            try:
                result = await asyncio.wait_for(
                    pairing.put_characteristics([(aid, iid, int(value))]),
                    timeout=8.0,
                )
                err = _write_error(result)
                if err:
                    return {"ok": False, "error": err}
                before = self.cache[label]["comfort_raw"]
                # reflect immediately; the device will also push the new value
                self.cache[label]["comfort_mode"] = _COMFORT_NAMES.get(
                    int(value), "hold")
                self.cache[label]["comfort_raw"] = int(value)
                # protect this optimistic value from lagging read-backs for a
                # short window (some models report the old profile briefly),
                # then read the real value once the window is over
                hold = self._COMFORT_HOLD_SECONDS
                self._comfort_before[label] = before
                self._comfort_hold[label] = time.monotonic() + hold
                asyncio.get_running_loop().call_later(
                    hold + 0.5, self._request_refresh, label)
                return {"ok": True}
            except Exception as e:
                return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    async def _dump(self, label):
        st = self._state[label]
        # dump can run before a persistent connection exists; make a temp one
        pairing = st["pairing"]
        meta = st.get("meta") or {}
        temp_pairing = None
        if pairing is None:
            path = self._pair_paths[label]
            if not os.path.exists(path):
                return [{"error": f"pairing file missing: {path}"}]
            try:
                with open(path, "r") as f:
                    pdata = json.load(f)
            except (OSError, ValueError) as e:
                return {"ok": False,
                        "error": f"pairing file unreadable: {path}: {e}"}
            if not isinstance(pdata, dict):
                return {"ok": False,
                        "error": f"pairing file is not a JSON object: {path}"}
            creds = {k: v for k, v in pdata.items() if k not in _META_KEYS}
            controller = Controller()
            temp_pairing = IpPairing(controller, creds)
            try:
                meta = _raw_metadata(await asyncio.wait_for(
                    temp_pairing.list_accessories_and_characteristics(), timeout=15.0
                ))
            except BaseException as e:
                try:
                    await temp_pairing.close()
                except Exception:
                    pass
                if not isinstance(e, Exception):
                    raise   # cancelled: let it through
                return {"ok": False,
                        "error": f"could not connect: {type(e).__name__}: {e}"}
            pairing = temp_pairing

        rows = []
        try:
            for acc in pairing.accessories:
                for srv in acc.services:
                    stype = getattr(srv, "type", "")
                    for ch in srv.characteristics:
                        perms = getattr(ch, "perms", []) or []
                        # metadata as the thermostat published it (not
                        # aiohomekit's filled-in defaults); None if absent
                        m = meta.get((acc.aid, ch.iid)) or {}
                        valid = m.get("valid-values")
                        rng = m.get("valid-values-range")
                        if valid is None and rng is not None:
                            valid = ("{}-{}".format(*rng)
                                     if isinstance(rng, list) and len(rng) == 2
                                     else repr(rng))   # odd: show it as is
                        rows.append({
                            "aid": acc.aid,
                            "iid": ch.iid,
                            "service": str(stype),
                            "type": str(ch.type),
                            "description": getattr(ch, "description", "") or "",
                            "value": getattr(ch, "value", None),
                            "readable": "pr" in perms or "r" in perms,
                            "writable": "pw" in perms or "w" in perms,
                            "notifies": "ev" in perms,
                            "unit": m.get("unit", getattr(ch, "unit", None)),
                            "min": m.get("minValue"),
                            "max": m.get("maxValue"),
                            "step": m.get("minStep"),
                            "valid": valid,
                        })
        finally:
            if temp_pairing is not None:
                try:
                    await temp_pairing.close()
                except Exception:
                    pass
        return rows

    async def _health_loop(self):
        # one independent polling loop per thermostat, so a slow or dead one
        # never delays the polls of the others
        await asyncio.gather(*(self._poll(label) for label in self.labels))

    async def _poll(self, label):
        while not self._stopping:
            try:
                await self._refresh(label)
            except Exception as e:
                print(f"[{label}] health loop error: {e}")
            await asyncio.sleep(self.poll_interval)


# ---------------------------------------------------------------------------
# tiny demo / smoke test when run directly
# ---------------------------------------------------------------------------
def _accessory_summary(rows):
    """
    Short list of the accessories in a dump, one line each with its name and
    what it reports, so it can be compared with the ecobee app at a glance.
    """
    def is_type(t, prefix):
        t = str(t).upper()
        return t.startswith(prefix) or t == prefix.lstrip("0")
    features = (("0000004A", "thermostat", "service"),
                ("00000011", "temperature", "type"),
                ("00000071", "occupancy", "type"),
                ("00000022", "motion", "type"),
                ("00000068", "battery", "type"))
    accessories = {}
    for r in rows:
        acc = accessories.setdefault(r.get("aid"), {"name": None, "has": []})
        if is_type(r.get("type"), "00000023") and acc["name"] is None:
            acc["name"] = r.get("value")
        for prefix, label, field in features:
            if is_type(r.get(field), prefix) and label not in acc["has"]:
                acc["has"].append(label)
    n = len(accessories)
    lines = [f"{n} accessor{'y' if n == 1 else 'ies'}:"]
    for aid, acc in accessories.items():
        name = _printable(acc["name"]) if acc["name"] else "(no name)"
        order = [label for _, label, _ in features if label in acc["has"]]
        if "thermostat" in order:
            # the thermostat's own temperature isn't worth listing
            order = [x for x in order if x != "temperature"]
        has = ", ".join(order) or "no readings"
        lines.append(f"  aid {aid}: {name} ({has})")
    return lines


def _print_dump(rows, truncate=True):
    """Pretty-print a characteristic inventory as an aligned table."""
    # tolerate an error dict (e.g. {"ok": False, "error": ...}) or empty result
    if isinstance(rows, dict):
        print("  " + rows.get("error", str(rows)))
        return
    if not rows:
        print("  (no characteristics returned)")
        return
    if isinstance(rows[0], dict) and "error" in rows[0] and len(rows[0]) == 1:
        print("  " + rows[0]["error"])
        return
    # first a short list of the accessories, then every characteristic
    for line in _accessory_summary(rows):
        print(line)
    print()
    # column order and headers
    cols = [
        ("aid", "AID"), ("iid", "IID"), ("description", "DESCRIPTION"),
        ("type", "TYPE (UUID)"), ("value", "VALUE"),
        ("readable", "R"), ("writable", "W"), ("notifies", "N"),
        ("unit", "UNIT"), ("min", "MIN"), ("max", "MAX"), ("step", "STEP"),
        ("valid", "VALID"),
    ]

    def cell(v):
        if v is True:
            return "y"
        if v is False:
            return "-"
        if v is None:
            return ""
        if isinstance(v, (list, tuple)):
            v = ",".join(str(x) for x in v)
        s = str(v)
        s = _printable(s)
        if truncate and len(s) > 40:
            return s[:37] + "..."
        return s

    widths = {k: len(h) for k, h in cols}
    for r in rows:
        for k, _ in cols:
            widths[k] = max(widths[k], len(cell(r.get(k))))
    header = "  ".join(h.ljust(widths[k]) for k, h in cols)
    print(header)
    print("-" * len(header))
    for r in rows:
        print("  ".join(cell(r.get(k)).ljust(widths[k]) for k, _ in cols))


def launch_gui(ec, poll_ms=2000):
    """
    Open a simple Tkinter control window: one card per thermostat with current
    temperature, an adjustable setpoint, mode and fan controls, and any remote
    sensors. Auto-refreshes so physical changes at the thermostat show up too.

    tkinter is imported here (not at module top) so importing this module as a
    library never loads GUI code. Raises RuntimeError if no display is available
    so the caller can fall back to headless mode.
    """
    try:
        import tkinter as tk
        from tkinter import ttk
    except Exception as e:  # pragma: no cover
        raise RuntimeError(f"tkinter unavailable: {e}")

    try:
        root = tk.Tk()
    except Exception as e:
        # e.g. TclError: no display name — headless machine
        raise RuntimeError(f"no display available: {e}")

    root.title("Ecobee Hub")
    root.configure(bg="#f4f4f5")

    MODE_NAMES = {0: "Off", 1: "Heat", 2: "Cool", 3: "Auto", "--": "--"}
    MODE_COLORS = {0: "#9e9e9e", 1: "#e53935", 2: "#1e88e5", 3: "#7e57c2"}

    widgets = {}  # per-label dict of the tk widgets we update on each poll

    # hub display unit ("F" or "C"). The controller always stores temps in F;
    # this only affects what the window shows. Default to F.
    ui = {"units": "F"}

    def fmt_temp(f_val, c_val=None):
        """
        Format a temperature for display. In F mode: show the rounded
        Fahrenheit int. In C mode: show the device's own raw Celsius value
        (which is what the ecobee actually reports over HomeKit), with one
        decimal only when it isn't a whole number, e.g. 25 or 25.5. This avoids
        double-rounding through Fahrenheit.
        """
        if ui["units"] == "C":
            if not isinstance(c_val, (int, float)):
                # fall back to converting F if raw C wasn't provided
                if not isinstance(f_val, (int, float)):
                    return "--\u00b0"
                c_val = (f_val - 32) * 5 / 9
            # show a decimal only if meaningful (25.0 -> "25", 25.5 -> "25.5")
            rounded = round(c_val * 2) / 2  # snap to HomeKit's 0.5 steps
            if rounded == int(rounded):
                return f"{int(rounded)}\u00b0"
            return f"{rounded:.1f}\u00b0"
        if not isinstance(f_val, (int, float)):
            return "--\u00b0"
        return f"{int(f_val)}\u00b0"

    def to_c_half(entered_c):
        """Snap a typed Celsius value to HomeKit's 0.5 step."""
        return round(float(entered_c) * 2) / 2

    def unit_label():
        return "\u00b0C" if ui["units"] == "C" else "\u00b0F"

    def run_bg(fn):
        """Run a blocking controller call off the UI thread."""
        threading.Thread(target=fn, daemon=True).start()

    def build_card(parent, label):
        name = ec.get_name(label)
        card = tk.Frame(parent, bg="white", bd=0, highlightthickness=1,
                        highlightbackground="#e5e5ea", width=260)
        card.pack(side="left", fill="y", padx=12, pady=12, ipadx=10, ipady=8)
        card.pack_propagate(False)  # keep a consistent column width

        tk.Label(card, text=name, bg="white", fg="#111",
                 font=("Segoe UI Semibold", 15)).pack(pady=(12, 0))

        cur = tk.Label(card, text="--\u00b0", bg="white", fg="#111",
                       font=("Segoe UI", 40, "bold"))
        cur.pack()

        sub = tk.Label(card, text="", bg="white", fg="#666",
                       font=("Segoe UI", 10))
        sub.pack()

        # target row (read-only label; editing happens in a popup)
        trow = tk.Frame(card, bg="white")
        trow.pack(pady=8)
        tk.Label(trow, text="Target", bg="white", fg="#888",
                 font=("Segoe UI", 10)).pack()
        tgt = tk.Label(trow, text="--", bg="white", fg="#111",
                       font=("Segoe UI", 30, "bold"))
        tgt.pack()

        def open_temp_popup():
            st = ec.get_status(label)
            is_range = st.get("setpoint_kind") == "range"

            pop = tk.Toplevel(root)
            pop.title("Change temperature")
            pop.configure(bg="white")
            pop.resizable(False, False)
            pop.transient(root)
            pop.grab_set()

            tk.Label(pop, text=f"{ec.get_name(label)}", bg="white", fg="#111",
                     font=("Segoe UI Semibold", 13)).pack(padx=28, pady=(18, 2))

            err = tk.Label(pop, text="", bg="white", fg="#dc2626",
                           font=("Segoe UI", 9))

            if is_range:
                # AUTO mode: two setpoints, heat-to and cool-to
                tk.Label(pop, text=f"Auto mode: set the heat/cool range ({unit_label()})",
                         bg="white", fg="#666", font=("Segoe UI", 10)).pack(padx=28)
                dt = st.get("display_target") or {}
                fields = tk.Frame(pop, bg="white")
                fields.pack(padx=28, pady=10)

                tk.Label(fields, text="Heat to", bg="white", fg="#e53935",
                         font=("Segoe UI", 10)).grid(row=0, column=0, padx=8)
                tk.Label(fields, text="Cool to", bg="white", fg="#1e88e5",
                         font=("Segoe UI", 10)).grid(row=0, column=1, padx=8)

                heat_e = tk.Entry(fields, font=("Segoe UI", 22), justify="center", width=5)
                heat_e.grid(row=1, column=0, padx=8)
                cool_e = tk.Entry(fields, font=("Segoe UI", 22), justify="center", width=5)
                cool_e.grid(row=1, column=1, padx=8)
                h = st.get("heat_threshold"); hc = st.get("heat_threshold_c")
                c = st.get("cool_threshold"); cc = st.get("cool_threshold_c")
                # prefill in the displayed unit
                if isinstance(h, int):
                    heat_e.insert(0, fmt_temp(h, hc).rstrip("\u00b0"))
                if isinstance(c, int):
                    cool_e.insert(0, fmt_temp(c, cc).rstrip("\u00b0"))
                heat_e.focus_set()
                err.pack()

                def submit(*_):
                    try:
                        h_typed = float(heat_e.get().strip())
                        c_typed = float(cool_e.get().strip())
                    except ValueError:
                        err.config(text="Enter numbers for both.")
                        return
                    if h_typed >= c_typed:
                        err.config(text="Heat must be lower than cool.")
                        return
                    pop.destroy()
                    status.config(text="\u25cf sending\u2026", fg="#d97706")
                    in_c = ui["units"] == "C"

                    def work():
                        if in_c:
                            r1 = ec.set_heat_threshold_c(label, to_c_half(h_typed))
                            r2 = ec.set_cool_threshold_c(label, to_c_half(c_typed))
                        else:
                            r1 = ec.set_heat_threshold(label, int(round(h_typed)))
                            r2 = ec.set_cool_threshold(label, int(round(c_typed)))
                        ok = r1.get("ok") and r2.get("ok")
                        errmsg = r1.get("error") or r2.get("error")
                        root.after(0, lambda: status.config(
                            text="\u25cf updated" if ok else f"\u25cf {errmsg}",
                            fg="#16a34a" if ok else "#dc2626"))
                        root.after(800, lambda: refresh_one(label))
                    run_bg(work)
            else:
                # HEAT / COOL / OFF: single target
                tk.Label(pop, text=f"New target temperature ({unit_label()})",
                         bg="white", fg="#666", font=("Segoe UI", 10)).pack(padx=28)
                current = st.get("target_temp")
                current_c = st.get("target_temp_c")
                entry = tk.Entry(pop, font=("Segoe UI", 24), justify="center", width=6)
                entry.pack(padx=28, pady=10)
                if isinstance(current, int):
                    entry.insert(0, fmt_temp(current, current_c).rstrip("\u00b0"))
                entry.select_range(0, "end")
                entry.focus_set()
                err.pack()

                def submit(*_):
                    raw = entry.get().strip()
                    try:
                        typed = float(raw)
                    except ValueError:
                        err.config(text="Enter a number.")
                        return
                    pop.destroy()
                    status.config(text="\u25cf sending\u2026", fg="#d97706")
                    in_c = ui["units"] == "C"

                    def work():
                        res = (ec.set_temp_c(label, to_c_half(typed)) if in_c
                               else ec.set_temp(label, int(round(typed))))
                        ok = res.get("ok")
                        root.after(0, lambda: status.config(
                            text="\u25cf updated" if ok else f"\u25cf {res.get('error')}",
                            fg="#16a34a" if ok else "#dc2626"))
                        root.after(800, lambda: refresh_one(label))
                    run_bg(work)

            btns = tk.Frame(pop, bg="white")
            btns.pack(pady=(4, 18))
            tk.Button(btns, text="Cancel", relief="flat", bg="#eee", fg="#111",
                      width=8, command=pop.destroy).pack(side="left", padx=6)
            tk.Button(btns, text="Set", relief="flat", bg="#22c55e", fg="white",
                      activebackground="#16a34a", activeforeground="white",
                      width=8, command=submit).pack(side="left", padx=6)
            pop.bind("<Return>", submit)
            pop.bind("<Escape>", lambda e: pop.destroy())

        change_btn = tk.Button(card, text="change temp", relief="flat",
                               bg="#22c55e", fg="white",
                               activebackground="#16a34a", activeforeground="white",
                               font=("Segoe UI Semibold", 11),
                               command=open_temp_popup)
        change_btn.pack(pady=(0, 8))

        # mode buttons
        mrow = tk.Frame(card, bg="white")
        mrow.pack(pady=(2, 6))
        mode_btns = {}
        for mval, mname in [(1, "Heat"), (2, "Cool"), (3, "Auto"), (0, "Off")]:
            b = tk.Button(mrow, text=mname, width=6, relief="flat",
                          bg="#eee", fg="#111", font=("Segoe UI", 10),
                          command=lambda mv=mval: set_mode(mv))
            b.pack(side="left", padx=3)
            mode_btns[mval] = b

        def set_mode(mv):
            status.config(text=f"\u25cf {MODE_NAMES[mv].lower()}\u2026", fg="#d97706")

            def work():
                res = ec.set_mode(label, mv)
                ok = res.get("ok")
                root.after(0, lambda: status.config(
                    text="\u25cf updated" if ok else f"\u25cf {res.get('error')}",
                    fg="#16a34a" if ok else "#dc2626"))
                root.after(800, lambda: refresh_one(label))
            run_bg(work)

        # fan buttons
        frow = tk.Frame(card, bg="white")
        frow.pack(pady=(0, 6))
        tk.Label(frow, text="Fan", bg="white", fg="#888",
                 font=("Segoe UI", 10)).pack(side="left", padx=(0, 6))
        fan_btns = {}
        for fname, fauto in [("Auto", True), ("On", False)]:
            b = tk.Button(frow, text=fname, width=5, relief="flat", bg="#eee",
                          fg="#111", font=("Segoe UI", 10),
                          command=lambda fa=fauto: set_fan(fa))
            b.pack(side="left", padx=3)
            fan_btns[1 if fauto else 0] = b  # key by target_fan value (1=auto,0=on)

        def set_fan(fauto):
            status.config(text="\u25cf fan\u2026", fg="#d97706")

            def work():
                res = ec.set_fan(label, fauto)
                ok = res.get("ok")
                root.after(0, lambda: status.config(
                    text="\u25cf updated" if ok else f"\u25cf {res.get('error')}",
                    fg="#16a34a" if ok else "#dc2626"))
                root.after(800, lambda: refresh_one(label))
            run_bg(work)

        # comfort-profile buttons. HIDDEN by default and toggled per-thermostat
        # in Settings, because comfort reporting over HomeKit is buggy or wrong
        # on some models (notably the ecobee3 lite, a known ecobee firmware bug
        # where the mode always reads back as one value). On models where it
        # works (Premium/Smart) the user can switch it on. The library API
        # (get/set_comfort_mode) always works regardless of this GUI toggle.
        comfort_btns = {}
        crow = tk.Frame(card, bg="white")
        # NOT packed yet; shown only when the user enables it in Settings
        tk.Label(crow, text="Comfort", bg="white", fg="#888",
                 font=("Segoe UI", 10)).pack(side="left", padx=(0, 6))

        def set_comfort(mode):
            status.config(text="\u25cf comfort\u2026", fg="#d97706")

            def work():
                res = ec.set_comfort_mode(label, mode)
                ok = res.get("ok")
                root.after(0, lambda: status.config(
                    text="\u25cf updated" if ok else f"\u25cf {res.get('error')}",
                    fg="#16a34a" if ok else "#dc2626"))
                root.after(800, lambda: refresh_one(label))
            run_bg(work)

        for cname, cval in [("Home", "home"), ("Sleep", "sleep"),
                            ("Away", "away")]:
            b = tk.Button(crow, text=cname, width=5, relief="flat",
                          bg="#eee", fg="#111", font=("Segoe UI", 9),
                          command=lambda m=cval: set_comfort(m))
            b.pack(side="left", padx=2)
            comfort_btns[cval] = b

        # shown by default; a per-thermostat toggle in Settings can hide it for
        # models whose firmware reports comfort incorrectly (see Settings note)
        crow.pack(pady=(0, 6))

        # optional: target humidity, only on models that expose it
        st0 = ec.get_status(label)
        if st0.get("target_humidity") != "--":
            hrow = tk.Frame(card, bg="white")
            hrow.pack(pady=(0, 6))
            tk.Label(hrow, text="Humidity", bg="white", fg="#888",
                     font=("Segoe UI", 10)).pack(side="left", padx=(0, 6))
            hum_val = tk.Label(hrow, text="--", bg="white", fg="#111",
                               font=("Segoe UI Semibold", 10))
            hum_val.pack(side="left", padx=(0, 6))

            def open_hum_popup():
                cur_h = ec.get_status(label).get("target_humidity")
                pop = tk.Toplevel(root)
                pop.title("Target humidity")
                pop.configure(bg="white")
                pop.resizable(False, False)
                pop.transient(root); pop.grab_set()
                tk.Label(pop, text="Target humidity (%)", bg="white", fg="#666",
                         font=("Segoe UI", 10)).pack(padx=28, pady=(18, 4))
                e = tk.Entry(pop, font=("Segoe UI", 22), justify="center", width=5)
                e.pack(padx=28, pady=8)
                if isinstance(cur_h, int):
                    e.insert(0, str(cur_h))
                e.focus_set()
                herr = tk.Label(pop, text="", bg="white", fg="#dc2626",
                                font=("Segoe UI", 9))
                herr.pack()

                def hsub(*_):
                    try:
                        v = int(round(float(e.get().strip())))
                    except ValueError:
                        herr.config(text="Enter a number."); return
                    pop.destroy()
                    status.config(text="\u25cf sending\u2026", fg="#d97706")

                    def work():
                        res = ec.set_target_humidity(label, v)
                        ok = res.get("ok")
                        root.after(0, lambda: status.config(
                            text="\u25cf updated" if ok else f"\u25cf {res.get('error')}",
                            fg="#16a34a" if ok else "#dc2626"))
                        root.after(800, lambda: refresh_one(label))
                    run_bg(work)

                bf = tk.Frame(pop, bg="white"); bf.pack(pady=(4, 18))
                tk.Button(bf, text="Cancel", relief="flat", bg="#eee", fg="#111",
                          width=8, command=pop.destroy).pack(side="left", padx=6)
                tk.Button(bf, text="Set", relief="flat", bg="#22c55e", fg="white",
                          width=8, command=hsub).pack(side="left", padx=6)
                pop.bind("<Return>", hsub)
                pop.bind("<Escape>", lambda e: pop.destroy())

            tk.Button(hrow, text="set", relief="flat", bg="#eee", fg="#111",
                      font=("Segoe UI", 9), command=open_hum_popup).pack(side="left")
        else:
            hum_val = None

        # sensors area
        sensors_lbl = tk.Label(card, text="", bg="white", fg="#444",
                               font=("Segoe UI", 9), justify="center")
        sensors_lbl.pack(pady=(2, 4))

        status = tk.Label(card, text="\u25cf loading\u2026", bg="white",
                          fg="#777", font=("Segoe UI", 10))
        status.pack(pady=(0, 8))

        widgets[label] = {
            "cur": cur, "sub": sub, "tgt": tgt, "hum_val": hum_val,
            "mode_btns": mode_btns, "fan_btns": fan_btns,
            "shown_modes": list(mode_btns),
            "comfort_btns": comfort_btns, "comfort_row": crow,
            "comfort_shown": True,
            "sensors": sensors_lbl, "status": status,
        }

    def paint(label, st):
        w = widgets[label]
        cur = st.get("current_temp")
        cur_c = st.get("current_temp_c")
        w["cur"].config(text=fmt_temp(cur, cur_c) if cur not in (None, "--") else "--\u00b0")

        mode = st.get("mode")
        online = st.get("online")
        hum = st.get("humidity")
        subbits = []
        subbits.append(MODE_NAMES.get(mode, "--"))
        if hum not in (None, "--"):
            subbits.append(f"{hum}% RH")
        # current_fan: 0 inactive, 1 idle, 2 blowing -> only note when blowing
        if st.get("current_fan") == 2:
            subbits.append("fan on")
        if not online:
            subbits.append("offline")
        w["sub"].config(text="   ".join(subbits))

        # target: single number, or a heat-cool range in auto mode.
        # This is now a read-only label; editing happens in the popup.
        if st.get("setpoint_kind") == "range":
            h, hc = st.get("heat_threshold"), st.get("heat_threshold_c")
            c, cc = st.get("cool_threshold"), st.get("cool_threshold_c")
            ht = fmt_temp(h, hc).rstrip("\u00b0") if isinstance(h, int) else "--"
            ct = fmt_temp(c, cc) if isinstance(c, int) else "--\u00b0"
            w["tgt"].config(text=f"{ht}\u2013{ct}")
        else:
            tt = st.get("target_temp")
            ttc = st.get("target_temp_c")
            w["tgt"].config(text=fmt_temp(tt, ttc) if isinstance(tt, int) else "--")

        # offer only the modes this thermostat says it allows over HomeKit;
        # all of them until known
        allowed = st.get("modes")
        shown = [mv for mv in w["mode_btns"]
                 if allowed is None or MODE_NAMES[mv].lower() in allowed]
        if shown != w["shown_modes"]:
            for b in w["mode_btns"].values():
                b.pack_forget()
            for mv in shown:
                w["mode_btns"][mv].pack(side="left", padx=3)
            w["shown_modes"] = shown

        # recolor mode buttons
        for mv, b in w["mode_btns"].items():
            if mv == mode:
                b.config(bg=MODE_COLORS.get(mv, "#555"), fg="white")
            else:
                b.config(bg="#eee", fg="#111")

        # recolor fan buttons to show the current fan setting
        tf = st.get("target_fan")  # 1 = auto, 0 = on/continuous
        for fv, b in w["fan_btns"].items():
            if tf != "--" and fv == tf:
                b.config(bg="#555555", fg="white")
            else:
                b.config(bg="#eee", fg="#111")

        # highlight the active comfort profile (green when it's one of the three;
        # when in "hold"/custom, none is highlighted)
        cm = st.get("comfort_mode")
        for cv, b in w.get("comfort_btns", {}).items():
            if cm == cv:
                b.config(bg="#16a34a", fg="white")
            else:
                b.config(bg="#eee", fg="#111")

        # target humidity value (only present on supporting models)
        if w.get("hum_val") is not None:
            th = st.get("target_humidity")
            w["hum_val"].config(text=f"{th}%" if isinstance(th, int) else "--")

        # sensors
        lines = []
        for s in st.get("sensors", []):
            t = (fmt_temp(s["temperature"], s.get("temperature_c"))
                 if s.get("temperature") is not None else "--")
            occ = ""
            if s.get("occupancy") is not None:
                occ = " \u25cf occupied" if s["occupancy"] else " \u25cb empty"
            batt = f"  {s['battery']}%" if s.get("battery") is not None else ""
            low = " (low batt)" if s.get("low_battery") else ""
            lines.append(f"{s['name']}: {t}{occ}{batt}{low}")
        w["sensors"].config(text="\n".join(lines))

        if widgets[label]["status"].cget("text") == "\u25cf loading\u2026":
            widgets[label]["status"].config(text="\u25cf live", fg="#16a34a")

    def refresh_one(label):
        # One-shot confirming read after the USER makes a change, so the card
        # reflects what actually landed. This is a single read, not a loop --
        # routine freshness comes from the push subscription, not from here.
        def work():
            try:
                ec.refresh(label)
            except Exception:
                pass
            st = ec.get_status(label)
            root.after(0, lambda: paint(label, st))
        run_bg(work)

    def poll():
        # Repaint from cache on a light timer. The cache is kept current by the
        # controller's HomeKit push subscription (the device notifies us on
        # change) plus its slow background health poll. We do NOT hit the device
        # on this timer -- frequent forced reads make HomeKit drop the
        # connection. This is display-only.
        for label in ec.labels:
            paint(label, ec.get_status(label))
        root.after(poll_ms, poll)

    def open_settings():
        pop = tk.Toplevel(root)
        pop.title("Settings")
        pop.configure(bg="white")
        pop.resizable(False, False)
        pop.transient(root)
        pop.grab_set()

        tk.Label(pop, text="Settings", bg="white", fg="#111",
                 font=("Segoe UI Semibold", 14)).pack(padx=32, pady=(18, 2))
        tk.Label(pop, text="Temperature units", bg="white", fg="#666",
                 font=("Segoe UI", 10)).pack(padx=32, pady=(4, 8))

        note = tk.Label(pop, text="", bg="white", fg="#777", font=("Segoe UI", 9))

        row = tk.Frame(pop, bg="white")
        row.pack(padx=32)
        fbtn = tk.Button(row, text="\u00b0F", width=6, relief="flat")
        cbtn = tk.Button(row, text="\u00b0C", width=6, relief="flat")
        fbtn.pack(side="left", padx=4)
        cbtn.pack(side="left", padx=4)

        def highlight():
            f = ui["units"] == "F"
            fbtn.config(bg="#555555" if f else "#eee", fg="white" if f else "#111")
            cbtn.config(bg="#555555" if not f else "#eee", fg="white" if not f else "#111")

        def set_units(unit):
            ui["units"] = unit
            highlight()
            # repaint immediately so the hub reflects the new unit at once
            for lbl in ec.labels:
                paint(lbl, ec.get_status(lbl))
            # also push the setting to every thermostat's own display
            note.config(text="updating thermostats\u2026", fg="#d97706")

            def work():
                results = [ec.set_display_units(lbl, unit == "F") for lbl in ec.labels]
                ok = all(r.get("ok") for r in results)
                root.after(0, lambda: note.config(
                    text="all set" if ok else "hub updated (some devices declined)",
                    fg="#16a34a" if ok else "#d97706"))
            run_bg(work)

        fbtn.config(command=lambda: set_units("F"))
        cbtn.config(command=lambda: set_units("C"))
        highlight()

        tk.Label(pop, text="Applies to the hub display and pushes to all\n"
                          "thermostats' on-device screens.",
                 bg="white", fg="#999", font=("Segoe UI", 8),
                 justify="center").pack(padx=32, pady=(10, 0))

        # --- per-thermostat comfort-control toggles ---
        ttk_sep = tk.Frame(pop, bg="#e5e5ea", height=1)
        ttk_sep.pack(fill="x", padx=24, pady=(16, 8))
        tk.Label(pop, text="Comfort controls", bg="white", fg="#666",
                 font=("Segoe UI", 10)).pack(padx=32)
        tk.Label(pop, text="Home / Sleep / Away switching. This depends on the\n"
                          "thermostat's firmware; if switching doesn't reflect\n"
                          "correctly on a thermostat, turn it off for that one.",
                 bg="white", fg="#999", font=("Segoe UI", 8),
                 justify="center").pack(padx=32, pady=(2, 6))

        def make_comfort_toggle(lbl):
            w = widgets[lbl]
            rowf = tk.Frame(pop, bg="white")
            rowf.pack(padx=32, pady=2)
            tk.Label(rowf, text=ec.get_name(lbl), bg="white", fg="#111",
                     font=("Segoe UI", 10), width=14, anchor="w").pack(side="left")
            btn = tk.Button(rowf, width=8, relief="flat")

            def refresh_btn():
                on = w["comfort_shown"]
                btn.config(text="On" if on else "Off",
                           bg="#16a34a" if on else "#eee",
                           fg="white" if on else "#111")

            def toggle():
                if w["comfort_shown"]:
                    w["comfort_row"].pack_forget()
                    w["comfort_shown"] = False
                else:
                    # place the comfort row just above the sensors area
                    w["comfort_row"].pack(pady=(0, 6), before=w["sensors"])
                    w["comfort_shown"] = True
                    paint(lbl, ec.get_status(lbl))  # highlight current profile
                refresh_btn()

            btn.config(command=toggle)
            refresh_btn()
            btn.pack(side="left")

        for lbl in ec.labels:
            make_comfort_toggle(lbl)

        note.pack(pady=(8, 0))
        tk.Button(pop, text="Close", relief="flat", bg="#eee", fg="#111",
                  width=10, command=pop.destroy).pack(pady=16)
        pop.bind("<Escape>", lambda e: pop.destroy())

    # build UI
    headbar = tk.Frame(root, bg="#f4f4f5")
    headbar.pack(fill="x", pady=(12, 4))
    tk.Label(headbar, text="Ecobee Hub", bg="#f4f4f5", fg="#111",
             font=("Segoe UI", 18, "bold")).pack(side="left", padx=(18, 0))
    tk.Button(headbar, text="\u2699 Settings", relief="flat", bg="#e5e5ea",
              fg="#111", font=("Segoe UI", 10), command=open_settings).pack(
              side="right", padx=(0, 16))

    container = tk.Frame(root, bg="#f4f4f5")
    container.pack(fill="both", expand=True, padx=6, pady=(0, 8))
    for label in ec.labels:
        build_card(container, label)

    # size the window: width scales with number of cards, fixed comfortable height
    n = max(1, len(ec.labels))
    win_w = min(n * 284 + 20, 1400)   # ~284px per card column, capped
    win_h = 600
    root.geometry(f"{win_w}x{win_h}")
    root.minsize(300, 460)

    def on_close():
        # free the thermostats' HomeKit connection slots on exit
        try:
            ec.stop()
        except Exception:
            pass
        root.destroy()
    root.protocol("WM_DELETE_WINDOW", on_close)

    root.after(200, poll)
    root.mainloop()


_MODE_NAMES = {"off": 0, "heat": 1, "cool": 2, "auto": 3}

# what ecobee-hub --watch compares (the Fahrenheit/rounded fields; the raw
# Celsius ones wobble by 0.1 without anything visible changing)
_WATCH_KEYS = ("online", "current_temp", "target_temp", "heat_threshold",
               "cool_threshold", "mode", "running_state", "target_fan",
               "current_fan", "humidity", "target_humidity", "comfort_mode",
               "display_units", "offline_reason", "modes")
_WATCH_SENSOR_KEYS = ("temperature", "occupancy", "motion", "battery",
                      "low_battery")


def _describe_changes(old, new):
    """List of 'what old -> new' strings between two get_status() dicts."""
    changes = [f"{k} {old.get(k)} -> {new.get(k)}"
               for k in _WATCH_KEYS if old.get(k) != new.get(k)]
    old_s = {s["name"]: s for s in old.get("sensors") or []}
    new_s = {s["name"]: s for s in new.get("sensors") or []}
    for name, sensor in new_s.items():
        before = old_s.get(name)
        if before is None:
            changes.append(f"sensor {name} added")
            continue
        changes += [f"{name} {k} {before.get(k)} -> {sensor.get(k)}"
                    for k in _WATCH_SENSOR_KEYS
                    if before.get(k) != sensor.get(k)]
    changes += [f"sensor {name} removed" for name in old_s if name not in new_s]
    return changes


def _parse_mode(text):
    """argparse type for --set-mode: a name (off/heat/cool/auto) or 0-3."""
    import argparse
    key = text.strip().lower()
    if key in _MODE_NAMES:
        return _MODE_NAMES[key]
    if key in ("0", "1", "2", "3"):
        return int(key)
    raise argparse.ArgumentTypeError(
        f"invalid mode '{text}': use off, heat, cool, auto or 0-3")


def _parse_celsius(text):
    """argparse type for the --set-*-c options: a finite number."""
    import argparse
    import math
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError(
            f"invalid temperature '{text}': use a number like 21.5")
    return value


def main():
    import argparse
    import time

    parser = argparse.ArgumentParser(
        description="Local Ecobee HomeKit controller / inspector"
    )
    parser.add_argument(
        "--dump", action="store_true",
        help="print every characteristic each thermostat exposes, then exit",
    )
    parser.add_argument(
        "--label", default=None,
        help="only act on this label (default: all discovered)",
    )
    parser.add_argument(
        "--set-temp", type=int, default=None, metavar="F",
        help="set target temperature in Fahrenheit (requires --label)",
    )
    parser.add_argument(
        "--set-mode", type=_parse_mode, default=None, metavar="MODE",
        help="set mode: off, heat, cool or auto (or 0-3) (requires --label)",
    )
    parser.add_argument(
        "--set-heat", type=int, default=None, metavar="F",
        help="set heating threshold in F for auto mode (requires --label)",
    )
    parser.add_argument(
        "--set-cool", type=int, default=None, metavar="F",
        help="set cooling threshold in F for auto mode (requires --label)",
    )
    for name, what in (("temp", "target temperature"),
                       ("heat", "heating threshold"),
                       ("cool", "cooling threshold")):
        parser.add_argument(
            f"--set-{name}-c", type=_parse_celsius, default=None, metavar="C",
            help=f"set {what} in Celsius, 0.5 steps (requires --label)",
        )
    parser.add_argument(
        "--set-range", type=int, nargs=2, default=None,
        metavar=("HEAT", "COOL"),
        help="set both auto-mode thresholds in F at once (requires --label)",
    )
    parser.add_argument(
        "--set-fan", choices=["auto", "on"], default=None,
        help="set fan to auto or on/continuous (requires --label)",
    )
    parser.add_argument(
        "--set-humidity", type=int, default=None, metavar="PCT",
        help="set target humidity %% (Premium etc.; requires --label)",
    )
    parser.add_argument(
        "--set-comfort", choices=["home", "sleep", "away", "hold"],
        default=None,
        help="set comfort profile (Premium/Smart only; requires --label)",
    )
    parser.add_argument(
        "--raw", action="store_true",
        help="with --dump, do not truncate long values (e.g. status strings)",
    )
    parser.add_argument(
        "--debug", action="store_true",
        help="print HomeKit connection and subscription events (noisy)",
    )
    parser.add_argument(
        "--status", action="store_true",
        help="print each thermostat's status (or just --label's), then exit",
    )
    parser.add_argument(
        "--watch", action="store_true",
        help="keep running and print a line whenever a thermostat (or just "
             "--label's) changes; Ctrl+C to stop",
    )
    parser.add_argument(
        "--headless", action="store_true",
        help="run as a background service (print status, stay alive) instead "
             "of opening the control window",
    )
    parser.add_argument(
        "--folder", default=None,
        help="folder holding pairing files (default: per-user ecobee-local folder)",
    )
    args = parser.parse_args()

    def fail(message):
        # like parser.error(), minus the full usage text, which only buries
        # the one line that matters for these mistakes
        print(f"{parser.prog}: error: {message}", file=sys.stderr)
        sys.exit(2)

    # one-shot actions change a specific thermostat, so they need --label
    actions = {
        "--set-temp": args.set_temp, "--set-mode": args.set_mode,
        "--set-heat": args.set_heat, "--set-cool": args.set_cool,
        "--set-fan": args.set_fan, "--set-humidity": args.set_humidity,
        "--set-comfort": args.set_comfort,
        "--set-temp-c": args.set_temp_c, "--set-heat-c": args.set_heat_c,
        "--set-cool-c": args.set_cool_c, "--set-range": args.set_range,
    }
    requested = [flag for flag, value in actions.items() if value is not None]
    if requested and not args.label:
        fail(f"{requested[0]} needs --label (which thermostat?)")
    if requested and args.dump:
        fail(f"--dump can't be combined with {requested[0]}")
    if args.dump:
        for flag in ("--watch", "--status", "--headless"):
            if getattr(args, flag[2:]):
                fail(f"--dump can't be combined with {flag}")

    ec = EcobeeController.from_folder(app_folder=args.folder, debug=args.debug)
    if not ec.labels:
        print(f"No pairing files found in {ec.app_folder}. Run ecobee-pair "
              f"first, or point --folder at the folder that has them.")
        # an error if something specific was asked for
        asked = requested or args.label or args.status or args.dump \
            or args.watch
        sys.exit(1 if asked else 0)
    if args.label and args.label not in ec.labels:
        fail(f"no thermostat labelled '{args.label}' "
                     f"(found: {', '.join(ec.labels)})")

    targets = [args.label] if args.label else list(ec.labels)

    if args.dump:
        # start the event loop WITHOUT opening persistent connections, so the
        # dump's own temp connection is the only one to each device
        ec.start(connect=False)
        failed = False
        for label in targets:
            print()
            print(f"=== {label} ({ec.get_name(label)}) ===")
            rows = ec.dump_characteristics(label)
            if isinstance(rows, dict) or (
                    rows and len(rows[0]) == 1 and "error" in rows[0]):
                failed = True
            _print_dump(rows, truncate=not args.raw)
        ec.stop()
        sys.exit(1 if failed else 0)

    # Did the user request a specific one-shot action?
    any_action = any(v is not None for v in actions.values())
    # run once and exit (vs. the GUI or the --headless service)
    one_shot = (any_action or args.status) and not args.watch

    # Default (no action flags, not --headless): open the control window.
    if not one_shot and not args.headless and not args.watch:
        ec.start()
        print("opening control window (use --headless for no GUI)...")
        try:
            launch_gui(ec)
            sys.exit(0)
        except RuntimeError as e:
            print(f"GUI unavailable ({e}); falling back to headless mode.")
            args.headless = True    # run on as a service, like --headless

    ec.start()
    print("waiting for initial connections...")
    ec.wait_ready()

    failures = []

    def report(name, result):
        print(f"{name}:", result)
        if not (isinstance(result, dict) and result.get("ok")):
            failures.append(name)

    if args.label:
        if args.set_temp is not None:
            report("set-temp", ec.set_temp(args.label, args.set_temp))
        if args.set_mode is not None:
            report("set-mode", ec.set_mode(args.label, args.set_mode))
        if args.set_heat is not None:
            report("set-heat", ec.set_heat_threshold(args.label, args.set_heat))
        if args.set_cool is not None:
            report("set-cool", ec.set_cool_threshold(args.label, args.set_cool))
        if args.set_temp_c is not None:
            report("set-temp-c", ec.set_temp_c(args.label, args.set_temp_c))
        if args.set_heat_c is not None:
            report("set-heat-c", ec.set_heat_threshold_c(args.label, args.set_heat_c))
        if args.set_cool_c is not None:
            report("set-cool-c", ec.set_cool_threshold_c(args.label, args.set_cool_c))
        if args.set_range is not None:
            report("set-range", ec.set_range(args.label, *args.set_range))
        if args.set_fan is not None:
            report("set-fan", ec.set_fan(args.label, args.set_fan == "auto"))
        if args.set_humidity is not None:
            report("set-humidity", ec.set_target_humidity(args.label, args.set_humidity))
        if args.set_comfort is not None:
            report("set-comfort", ec.set_comfort_mode(args.label, args.set_comfort))

    for t in ec.list_thermostats():
        if (args.status or args.watch) and args.label \
                and t["label"] != args.label:
            continue
        st = ec.get_status(t["label"])
        sensors = st.pop("sensors", [])
        print(_printable(t["label"]), f"({_printable(t['name'])})", st)
        for s in sensors:
            temp = f"{s['temperature']}F" if s["temperature"] is not None else "--"
            occ = "" if s["occupancy"] is None else (" occupied" if s["occupancy"] else " empty")
            batt = "" if s["battery"] is None else f" batt {s['battery']}%"
            print(_printable(f"    - {s['name']}: {temp}{occ}{batt}"))

    # In headless mode with no action, keep running as a live service so the
    # cache stays fresh (useful as a backend for another app).
    if args.watch:
        watched = [args.label] if args.label else list(ec.labels)
        previous = {label: ec.get_status(label) for label in watched}

        def show_change(label, status):
            if label not in previous:
                return
            changes = _describe_changes(previous[label], status)
            previous[label] = status
            if changes:
                print(_printable(f"{time.strftime('%H:%M:%S')} {label} "
                                 f"({ec.get_name(label)}): "
                                 f"{', '.join(changes)}"), flush=True)

        stop_watching = ec.on_change(show_change)
        print("watching for changes; Ctrl+C to stop.", flush=True)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            print("\nstopping...")
            stop_watching()     # our own shutdown isn't a change to report
            ec.stop()
    elif args.headless and not one_shot:
        print("headless service running; Ctrl+C to stop.")
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            print("\nstopping...")
            ec.stop()
    else:
        ec.stop()   # one-shot run: close the connections cleanly
        if failures:
            sys.exit(1)


if __name__ == "__main__":
    main()
