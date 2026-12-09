"""Issue #2: sensors the thermostat lists must not disappear."""

import sys

import pytest

import ecobee_local.controller as c

from conftest import HAP, Accessory, Char, Service, build_accessories


def tree_with_quiet_sensor():
    """The usual tree plus a remote sensor the thermostat still lists but
    that has no temperature or occupancy right now (e.g. it went dark)."""
    tree = build_accessories()
    tree.append(Accessory(3, [Service("0000003E" + HAP, [
        Char("00000023" + HAP, 2, value="105b", description="Name"),
    ])]))
    return tree


def test_sensor_without_readings_is_listed(device, pair_folder,
                                           make_controller):
    device.accessories = tree_with_quiet_sensor()
    device.values[(3, 2)] = "105b"
    ec = make_controller(pair_folder)
    ec.start()
    assert ec.wait_ready(timeout=5)
    sensors = ec.get_status("main")["sensors"]
    assert [s["name"] for s in sensors] == ["Built-in", "Bedroom", "105b"]
    quiet = sensors[2]
    assert quiet["builtin"] is False
    assert quiet["temperature"] is None and quiet["occupancy"] is None
    assert quiet["battery"] is None


def test_status_shows_sensor_without_readings(device, pair_folder,
                                              monkeypatch, capsys):
    device.accessories = tree_with_quiet_sensor()
    device.values[(3, 2)] = "105b"
    monkeypatch.setattr(sys, "argv", ["ecobee-hub", "--folder",
                                      str(pair_folder), "--status"])
    try:
        c.main()
    except SystemExit:
        pass
    assert "    - 105b: --" in capsys.readouterr().out


def test_dump_starts_with_accessory_list(device, pair_folder, monkeypatch,
                                         capsys):
    device.accessories = tree_with_quiet_sensor()
    # names as the thermostat reports them in its accessory list
    for acc in device.accessories:
        for srv in acc.services:
            for ch in srv.characteristics:
                if ch.type == "00000023" + HAP and acc.aid == 2:
                    ch.value = "Bedroom"
                if ch.type == "00000023" + HAP and acc.aid == 1:
                    ch.value = "Main Floor"
    monkeypatch.setattr(sys, "argv", ["ecobee-hub", "--folder",
                                      str(pair_folder), "--dump"])
    try:
        c.main()
    except SystemExit:
        pass
    out = capsys.readouterr().out
    table = out.index("TYPE (UUID)")
    summary = out[:table]
    assert "3 accessories" in summary
    assert "aid 1: Main Floor (thermostat" in summary
    assert "aid 2: Bedroom (temperature, occupancy, battery)" in summary
    assert "aid 3: 105b (no readings)" in summary


def test_accessory_summary_from_rows():
    rows = [
        {"aid": 7, "service": "0000003E" + HAP, "type": "00000023" + HAP,
         "value": "Den\x1b[2J"},
        {"aid": 7, "service": "0000008A" + HAP, "type": "00000011" + HAP,
         "value": 20.0},
        {"aid": 9, "service": "0000003E" + HAP, "type": "00000030" + HAP,
         "value": "serial"},
    ]
    lines = c._accessory_summary(rows)
    assert lines[0] == "2 accessories:"
    assert lines[1] == "  aid 7: Den?[2J (temperature)"     # escaped
    assert lines[2] == "  aid 9: (no name) (no readings)"
