"""One unresponsive thermostat must not hold up the others (issue #3)."""

import time

import pytest

import ecobee_local.controller as c
from ecobee_local import EcobeeController

from conftest import FakeDevice, FakePairing, write_pair_file


@pytest.fixture
def good_and_dead(monkeypatch, tmp_path):
    good, dead = FakeDevice(), FakeDevice()
    dead.hang = True                      # never answers HomeKit
    monkeypatch.setattr(c, "Controller", lambda *a, **k: object())

    def pairing(controller, creds):
        dev = dead if creds["AccessoryPairingID"] == "DEAD" else good
        return FakePairing(dev, controller, creds)
    monkeypatch.setattr(c, "IpPairing", pairing)
    # the dead one sorts first, so it would be connected first
    write_pair_file(tmp_path, "a_dead.json", label="dead",
                    AccessoryPairingID="DEAD")
    write_pair_file(tmp_path, "b_good.json", label="good")
    made = []
    yield good, dead, tmp_path, made
    for ec in made:
        ec.stop()


def test_healthy_thermostat_usable_right_away(good_and_dead):
    good, dead, folder, made = good_and_dead
    ec = EcobeeController.from_folder(app_folder=str(folder),
                                      poll_interval=3600)
    made.append(ec)
    t0 = time.monotonic()
    ec.start()
    # a command straight after start() waits for this thermostat's own
    # connection, not for the dead one to time out
    assert ec.set_temp("good", 70) == {"ok": True}
    assert time.monotonic() - t0 < 2
    assert ec.get_status("good")["online"] is True
    assert ec.get_status("dead")["online"] is False


def test_polling_not_held_up_by_dead_thermostat(good_and_dead):
    good, dead, folder, made = good_and_dead
    ec = EcobeeController.from_folder(app_folder=str(folder),
                                      poll_interval=0.05)
    made.append(ec)
    ec.start()
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and good.reads < 5:
        time.sleep(0.05)
    # several polls of the healthy one while the dead one is still hanging
    assert good.reads >= 5


@pytest.mark.filterwarnings("error::pytest.PytestUnraisableExceptionWarning")
def test_stop_after_commands_to_dead_thermostat_is_clean(good_and_dead):
    good, dead, folder, made = good_and_dead
    ec = EcobeeController.from_folder(app_folder=str(folder),
                                      poll_interval=3600)
    ec.start()
    assert ec.set_temp("good", 70) == {"ok": True}
    assert ec.set_temp("dead", 70, timeout=0.5)["ok"] is False
    assert ec.dump_characteristics("dead", timeout=0.5)["ok"] is False
    ec.stop()
    import gc
    gc.collect()


@pytest.mark.filterwarnings("error::pytest.PytestUnraisableExceptionWarning")
def test_stop_while_dead_thermostat_is_reconnecting(good_and_dead,
                                                    monkeypatch):
    # The dead thermostat's first attempt has timed out and its polling is
    # in a second attempt when stop() comes. Its task used to be left
    # unfinished when the loop stopped (and its polling then kept running
    # on a dead loop as Python cleaned it up).
    import asyncio
    good, dead, folder, made = good_and_dead
    real_wait_for = asyncio.wait_for
    monkeypatch.setattr(c.asyncio, "wait_for",
                        lambda aw, timeout: real_wait_for(aw, min(timeout, 2)))
    ec = EcobeeController.from_folder(app_folder=str(folder),
                                      poll_interval=3600)
    ec.start()
    assert ec.wait_ready(timeout=10) is False
    ec.set_temp("dead", 70, timeout=0.5)
    ec.dump_characteristics("dead", timeout=0.5)
    loop = ec._loop
    left = {}
    real_stop = loop.stop

    def note_unfinished_tasks():
        left["tasks"] = [t for t in asyncio.all_tasks(loop) if not t.done()]
        real_stop()
    loop.stop = note_unfinished_tasks
    ec.stop()
    assert left["tasks"] == []
