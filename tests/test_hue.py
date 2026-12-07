import datetime as dt
import importlib.util
import json
import sys
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("hue", Path(__file__).resolve().parents[1] / "hue.py")
hue = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hue)


def cfg(h, m, fade, key="fade_in_duration"):
    return {key: {"seconds": fade * 60}, "style": "sunrise",
            "when": {"recurrence_days": hue.DAYS, "time_point": {"type": "time", "time": {"hour": h, "minute": m}}},
            "where": [{"group": {"rid": "room", "rtype": "room"}}]}


@pytest.fixture(autouse=True)
def no_real_cues(monkeypatch):
    """cmd_sync schedules colour cues over v1; keep every test off the real bridge."""
    monkeypatch.setattr(hue, "cue_sync", lambda days, now=None: [])


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    insts = {hue.WAKE_SCRIPT: {"id": "w", "script_id": hue.WAKE_SCRIPT, "enabled": True, "configuration": cfg(7, 0, 40)},
             hue.BED_SCRIPT: {"id": "b", "script_id": hue.BED_SCRIPT, "enabled": False,
                              "configuration": cfg(23, 0, 10, "fade_out_duration")}}
    puts = []

    def api(method, path, body=None, retries=4):
        if method == "GET":
            return {"data": json.loads(json.dumps(list(insts.values())))}
        i = next(x for x in insts.values() if path.endswith(x["id"]))
        i.update(enabled=body["enabled"], configuration=body["configuration"])
        puts.append(path)
        return {"data": [], "errors": []}

    monkeypatch.setattr(hue, "api", api)
    monkeypatch.setattr(hue, "STATE", tmp_path / "last.json")
    return insts, puts


EVE = dt.datetime(2026, 11, 7, 20, 30)


def test_sync_pushes_and_is_idempotent(bridge):
    insts, puts = bridge
    assert "05:30 fade 30" in hue.push("wake", "05:30", 30, True, "sync", EVE)
    assert hue.summary(insts[hue.WAKE_SCRIPT]) == {"time": "05:30", "fade": 30, "enabled": True}
    assert "unchanged" in hue.push("wake", "05:30", 30, True, "sync", EVE)
    assert len(puts) == 1


def test_phone_edit_wins_until_it_fires(bridge):
    insts, _ = bridge
    hue.push("wake", "05:30", 30, True, "sync", EVE)
    insts[hue.WAKE_SCRIPT]["configuration"] = cfg(6, 15, 30)  # changed in the Hue app at 21:00
    assert "phone override 06:15" in hue.push("wake", "05:20", 30, True, "sync", EVE.replace(hour=22, minute=30))
    assert hue.at(insts[hue.WAKE_SCRIPT]["configuration"]) == "06:15"
    # after it fired the next morning, the evening sync takes over again
    assert "05:20" in hue.push("wake", "05:20", 30, True, "sync", dt.datetime(2026, 11, 8, 20, 30))
    assert hue.at(insts[hue.WAKE_SCRIPT]["configuration"]) == "05:20"


def test_hand_set_holds_against_sync(bridge):
    insts, _ = bridge
    hue.push("wake", "05:10", 20, True, "hand", EVE)
    assert "hand override" in hue.push("wake", "05:30", 30, True, "sync", EVE.replace(hour=22, minute=30))
    assert hue.summary(insts[hue.WAKE_SCRIPT])["time"] == "05:10"


def test_fade_floor_and_bed_key(bridge):
    insts, _ = bridge
    hue.push("bed", "22:15", 2, True, "sync", EVE)
    c = insts[hue.BED_SCRIPT]["configuration"]
    assert c["fade_out_duration"] == {"seconds": 300} and "fade_in_duration" not in c
    assert insts[hue.BED_SCRIPT]["enabled"] is True


def test_next_fire_rolls_over():
    assert hue.next_fire("05:30", EVE) == dt.datetime(2026, 11, 8, 5, 30)
    assert hue.next_fire("21:00", EVE) == dt.datetime(2026, 11, 7, 21, 0)


def test_lights_out_fades_now_holds_then_sync_takes_over(bridge, monkeypatch):
    insts, _ = bridge
    synced, ran = [], []
    monkeypatch.setattr(hue, "cmd_sync", lambda day, bed=True: synced.append((day, bed)) or 0)
    monkeypatch.setattr(hue, "BEDTIME_CMD", ["python3", "planner.py", "bedtime"])
    monkeypatch.setattr(hue.subprocess, "run", lambda cmd, **k: ran.append(cmd) or type("R", (), {"returncode": 0})())
    now = dt.datetime(2026, 11, 7, 21, 40, 50)
    hue.cmd_lights_out(15, now - dt.timedelta(minutes=2), "123", now)
    assert hue.summary(insts[hue.BED_SCRIPT]) == {"time": "21:42", "fade": 15, "enabled": True}
    assert synced == [(dt.date(2026, 11, 8), False)]  # tomorrow's wake only; the bed fade is left alone
    assert ran[0][2:5] == ["bedtime", "--at", "2026-11-07T21:38"]  # recomputed from when it was declared
    assert "kept until" in hue.push("bed", "22:00", 20, True, "sync", now.replace(minute=50))
    hue.cmd_lights_out(15, now, "123", now.replace(minute=45))  # the poll sees it again: once only
    assert hue.at(insts[hue.BED_SCRIPT]["configuration"]) == "21:42" and len(synced) == len(ran) == 1
    assert "22:00" in hue.push("bed", "22:00", 20, True, "sync", now.replace(hour=22, minute=30))


def test_lights_out_ignores_a_stale_activity(bridge, monkeypatch):
    insts, puts = bridge
    monkeypatch.setattr(hue, "cmd_sync", lambda day, bed=True: 0)
    monkeypatch.setattr(hue.subprocess, "run", lambda *a, **k: pytest.fail("a stale lights-out ran the bedtime command"))
    hue.cmd_lights_out(15, dt.datetime(2026, 11, 7, 22, 0), "9", dt.datetime(2026, 11, 8, 7, 0))
    assert puts == [] and "9" in json.loads(hue.STATE.read_text())["lights_out"]


def ask(tmp_path, monkeypatch, **r):
    """What a lights-out / nap button leaves behind: one JSON line."""
    monkeypatch.setattr(hue, "REQUEST", tmp_path / "request.md")
    hue.REQUEST.write_text(json.dumps(r) + "\n")


def test_a_lights_out_request_starts_the_wind_down_once_and_writes_no_clock(bridge, tmp_path, monkeypatch):
    insts, _ = bridge
    ran = []
    monkeypatch.setattr(hue, "cmd_sync", lambda day, bed=True: 0)
    monkeypatch.setattr(hue, "BEDTIME_CMD", ["python3", "planner.py", "bedtime"])
    monkeypatch.setattr(hue.subprocess, "run", lambda cmd, **k: ran.append(cmd) or type("R", (), {"returncode": 0})())
    ask(tmp_path, monkeypatch, kind="lights-out", at="2026-11-07T22:06:10")
    now = dt.datetime(2026, 11, 7, 22, 6, 20)
    assert hue.cmd_request(now) == 0
    assert hue.at(insts[hue.BED_SCRIPT]["configuration"]) == "22:07" and insts[hue.BED_SCRIPT]["enabled"]
    assert ran[0][2:5] == ["bedtime", "--at", "2026-11-07T22:06"]
    hue.cmd_request(now.replace(minute=20))  # the file is touched again (a sync): the same press counts once
    assert len(ran) == 1 and hue.at(insts[hue.BED_SCRIPT]["configuration"]) == "22:07"


def test_a_stale_missing_or_garbled_request_does_nothing(bridge, tmp_path, monkeypatch):
    _, puts = bridge
    monkeypatch.setattr(hue.subprocess, "run", lambda *a, **k: pytest.fail("a stale request ran the bedtime command"))
    monkeypatch.setattr(hue, "REQUEST", tmp_path / "request.md")
    assert hue.cmd_request(dt.datetime(2026, 11, 8, 7, 0)) == 0  # no file yet
    for text in ("", "not json", "[1, 2]", '{"kind": "lights-out"}', '{"kind": "dance", "at": "2026-11-08T06:59:00"}'):
        hue.REQUEST.write_text(text)
        assert hue.cmd_request(dt.datetime(2026, 11, 8, 7, 0)) == 0
    ask(tmp_path, monkeypatch, kind="lights-out", at="2026-11-07T22:06:10")  # the PC was off: found in the morning
    assert hue.cmd_request(dt.datetime(2026, 11, 8, 7, 0)) == 0 and puts == []


def test_hue_off_ignores_a_lights_out(bridge, tmp_path, monkeypatch):
    _, puts = bridge
    monkeypatch.setattr(hue.subprocess, "run", lambda *a, **k: pytest.fail("ran the bedtime command while off"))
    hue.save({"off": "2026-11-19T10:54"})
    ask(tmp_path, monkeypatch, kind="lights-out", at="2026-11-20T22:00:00")
    assert hue.cmd_request(dt.datetime(2026, 11, 20, 22, 0, 30)) == 0 and puts == []
    s = hue.load()
    s.pop("off")
    hue.save(s)  # `hue on` a minute later: that press is spent, it doesn't fire now
    assert hue.cmd_request(dt.datetime(2026, 11, 20, 22, 1, 30)) == 0 and puts == []


@pytest.fixture
def nap_bridge(tmp_path, monkeypatch):
    sched, calls = {}, []
    lamp = {"on": True}

    def v1(method, path, body=None):
        calls.append((method, path))
        if method == "GET":
            return dict(sched)
        if method == "POST":
            sched[str(len(sched) + len(calls))] = body
            return [{"success": {"id": "x"}}]
        sched.pop(path.split("/")[1])
        return [{"success": path}]

    def api(method, path, body=None, retries=4):
        if path.startswith("grouped_light/") and method == "GET":
            raise AssertionError("the lamp's state is never read: unplugged, it still reports its last one")
        if path.startswith("grouped_light/"):
            if lamp.get("unplugged"):
                raise RuntimeError("PUT grouped_light: device (grouped_light) has communication issues")
            lamp.update(body["on"])
            return {"data": []}
        raise AssertionError(path)

    monkeypatch.setattr(hue, "v1", v1)
    monkeypatch.setattr(hue, "api", api)
    monkeypatch.setattr(hue, "env", lambda: {"HUE_APP_KEY": "k"})
    monkeypatch.setattr(hue, "room", lambda: {"id_v1": "/groups/81", "services": [{"rid": "g", "rtype": "grouped_light"}]})
    monkeypatch.setattr(hue, "sleep_goals", lambda: {"nap_min": 60, "nap_fade": 10})
    monkeypatch.setattr(hue, "STATE", tmp_path / "last.json")
    return sched, lamp


def test_nap_turns_the_lamp_off_and_schedules_a_sunrise_ending_on_time(nap_bridge):
    sched, lamp = nap_bridge
    now = dt.datetime(2026, 11, 7, 14, 0, 20)
    assert hue.cmd_nap(None, None, "a", now) == 0
    assert lamp["on"] is False
    got = sorted((x["localtime"], x["command"]["body"]["bri"], x["command"]["body"]["transitiontime"]) for x in sched.values())
    assert got == [("2026-11-07T14:49:00", 1, 0), ("2026-11-07T14:50:00", 254, 6000)]  # full at 15:00
    assert all(x["autodelete"] and x["command"]["address"] == "/api/k/groups/81/action" for x in sched.values())
    hue.cmd_nap(20, None, "b", now)  # a new nap replaces the last
    assert sorted(x["localtime"] for x in sched.values()) == ["2026-11-07T14:09:00", "2026-11-07T14:10:00"]
    hue.cmd_nap(90, None, "b", now)  # the same request again: once only
    assert sorted(x["localtime"] for x in sched.values()) == ["2026-11-07T14:09:00", "2026-11-07T14:10:00"]


def test_nap_stale_or_too_short_does_nothing(nap_bridge):
    sched, lamp = nap_bridge
    now = dt.datetime(2026, 11, 7, 14, 0)
    hue.cmd_nap(60, now - dt.timedelta(hours=2), "old", now)
    assert hue.cmd_nap(1, None, "short", now) == 1
    assert sched == {} and lamp["on"] is True


def test_an_unplugged_lamp_still_gets_its_nap_sunrise(nap_bridge):
    sched, lamp = nap_bridge
    lamp["unplugged"] = True
    assert hue.cmd_nap(30, None, "u", dt.datetime(2026, 11, 7, 14, 0)) == 0
    assert sorted(x["localtime"] for x in sched.values())[-1] == "2026-11-07T14:20:00"


def test_a_nap_request_and_its_cancel(nap_bridge, tmp_path, monkeypatch):
    sched, _ = nap_bridge
    start = dt.datetime(2026, 11, 7, 14, 0)
    ask(tmp_path, monkeypatch, kind="nap", min=30, at="2026-11-07T14:00:00")
    hue.cmd_request(start + dt.timedelta(minutes=1))
    assert sorted(x["localtime"] for x in sched.values())[-1] == "2026-11-07T14:20:00"  # 30 min, sunrise 14:20–14:30
    assert hue.load()["nap"]["end"] == "2026-11-07T14:30"
    ask(tmp_path, monkeypatch, kind="nap-cancel", at="2026-11-07T14:12:00")
    hue.cmd_request(start + dt.timedelta(minutes=12))
    assert sched == {} and "nap" not in hue.load()


def test_cues_from_blocks_home_meals_and_amber_before_wind_down(tmp_path, monkeypatch):
    monkeypatch.setattr(hue, "PLANS", tmp_path)
    (tmp_path / "2026-11-09.md").write_text("""---
dropped: [snack-2]
meals:
- {id: snack-1, slot: snack, start: '10:00', end: '10:15', where: home, picks: [{name: shake}]}
- {id: snack-2, slot: snack, start: '16:00', end: '16:15', where: home, picks: [{name: yogurt}]}
- {id: lunch, slot: lunch, start: '12:00', end: '12:45', where: out, picks: []}
blocks:
- {id: go-class, start: '12:30', end: '12:45', text: leave, cue: blue}
- {id: wind-down, start: '22:30', end: '22:50', text: wind}
---
""")
    got = [(t.strftime("%H:%M"), c) for t, c, _ in hue.cues_for(dt.date(2026, 11, 9))]
    assert got == [("10:00", "green"), ("12:30", "blue"), ("22:15", "amber")]


def test_an_explicit_amber_block_replaces_the_derived_one(tmp_path, monkeypatch):
    monkeypatch.setattr(hue, "PLANS", tmp_path)
    (tmp_path / "2026-11-07.md").write_text("""---
blocks:
- {id: stop, start: '23:45', end: '23:59', text: stop, cue: amber}
- {id: wind-down, start: '23:30', end: '23:50', text: wind}
---
""")
    assert [c for _, c, _ in hue.cues_for(dt.date(2026, 11, 7))] == ["amber"]


def test_cue_bodies_never_switch_the_lamp_on():
    cfg = hue.LAMP
    for colour in cfg["cues"]:
        assert all("on" not in body for _, body in hue.cue_bodies(colour, cfg))
    assert [m for m, _ in hue.cue_bodies("amber", cfg)] == [0]  # held until the wind-down


def test_settings_lamp_overrides_merge_into_the_fallbacks(monkeypatch):
    monkeypatch.setattr(hue, "read_frontmatter", lambda p: ({"lamp": {"amber_lead": 20, "cues": {"green": {"hue": 21000}}}}, ""))
    cfg = hue.lamp()
    assert cfg["amber_lead"] == 20 and cfg["cues"]["green"] == {"hue": 21000, "hold": 3}
    assert cfg["cues"]["blue"]["hold"] == 15 and cfg["study"]["ct"] == 233


def test_an_amber_block_hours_away_does_not_hide_the_wind_down_amber(tmp_path, monkeypatch):
    monkeypatch.setattr(hue, "PLANS", tmp_path)
    (tmp_path / "2026-11-08.md").write_text("""---
blocks:
- {id: stop-0, start: '00:15', end: '00:30', text: last night, cue: amber}
- {id: wind-down, start: '23:30', end: '23:50', text: wind}
---
""")
    assert [t.strftime("%H:%M") for t, c, _ in hue.cues_for(dt.date(2026, 11, 8))] == ["00:15", "23:15"]


def test_resync_keeps_the_restore_of_a_cue_already_showing(monkeypatch):
    now = dt.datetime(2026, 11, 7, 19, 31)
    sched = {"1": {"name": "hue-back-11071930-11071933"},   # purple shown at 19:30: its restore must survive
             "2": {"name": "hue-back-11072100-11072103"},   # a cue not shown yet: re-made by the sync
             "3": {"name": "hue-cue-green-11072100"}, "4": {"name": "hue-nap-wake"}}
    deleted = []
    monkeypatch.setattr(hue, "v1", lambda m, path, body=None: sched if m == "GET" else deleted.append(path))
    assert hue.cue_clear(now) == 2
    assert sorted(deleted) == ["schedules/2", "schedules/3"]


def test_evening_stages_set_the_resting_light_a_held_cue_returns_to():
    cfg = {**hue.LAMP, "evening": [{"at": "19:30", "xy": [0.55, 0.4], "bri": 120}, {"at": "17:00", "xy": [0.55, 0.4], "bri": 190},
                                   {"at": "20:30", "xy": [0.55, 0.4], "bri": 55}]}
    d = dt.date(2026, 11, 16)
    def back(h, m):
        return hue.cue_bodies("purple", cfg, dt.datetime.combine(d, dt.time(h, m)))[-1][1]
    assert back(12, 0)["ct"] == 233 and back(12, 0)["bri"] == 254          # by day: the study white
    assert back(16, 58)["bri"] == 190 and "ct" not in back(16, 58)          # cue 16:58 + hold 3 → restores at 17:01
    assert back(19, 40)["bri"] == 120 and back(21, 0)["bri"] == 55
    assert all("on" not in b for _, b in hue.cue_bodies("purple", cfg, dt.datetime.combine(d, dt.time(21, 0))))


def test_the_bedtime_amber_only_dims_slowly_keeping_the_colour(monkeypatch):
    cfg = {**hue.LAMP, "cues": {**hue.LAMP["cues"], "amber": {"bri": 35, "fade": 15, "flash": False, "hold": 0}}}
    [(after, body)] = hue.cue_bodies("amber", cfg)
    assert after == 0
    assert body == {"bri": 35, "transitiontime": 9000}


def test_settings_from_a_yaml_file_or_a_note(tmp_path, monkeypatch):
    (tmp_path / "settings.yaml").write_text("sleep: {nap_min: 25}\nlamp: {amber_lead: 10}\n")
    (tmp_path / "Settings.md").write_text("---\nsleep: {nap_min: 40}\n---\nanything below is ignored\n")
    monkeypatch.setattr(hue, "SETTINGS", tmp_path / "settings.yaml")
    assert hue.sleep_goals() == {"nap_min": 25} and hue.lamp()["amber_lead"] == 10
    monkeypatch.setattr(hue, "SETTINGS", tmp_path / "Settings.md")
    assert hue.sleep_goals() == {"nap_min": 40} and hue.lamp()["amber_lead"] == 15
    monkeypatch.setattr(hue, "SETTINGS", None)  # no settings: the fallbacks
    assert hue.sleep_goals() == {} and hue.lamp()["cues"]["blue"]["hold"] == 15


def test_without_plans_sync_pushes_nothing(bridge, monkeypatch):
    _, puts = bridge
    monkeypatch.setattr(hue, "PLANS", None)
    assert hue.plan_sleep(dt.date(2026, 11, 9)) == {} and hue.cues_for(dt.date(2026, 11, 9)) == []
    assert hue.cmd_sync(dt.date(2026, 11, 9)) == 0 and puts == []


def test_lights_out_without_a_bedtime_command_still_pushes_tomorrow(bridge, monkeypatch):
    insts, _ = bridge
    synced = []
    monkeypatch.setattr(hue, "BEDTIME_CMD", [])
    monkeypatch.setattr(hue, "cmd_sync", lambda day, bed=True: synced.append((day, bed)) or 0)
    monkeypatch.setattr(hue.subprocess, "run", lambda *a, **k: pytest.fail("ran a bedtime command that is not set"))
    assert hue.cmd_lights_out(15, None, "x", dt.datetime(2026, 11, 7, 21, 40, 10)) == 0
    assert hue.at(insts[hue.BED_SCRIPT]["configuration"]) == "21:41" and synced == [(dt.date(2026, 11, 8), False)]
