#!/usr/bin/env python3
"""Hue Twilight: re-time a Hue bridge's wake-up sunrise and bedtime wind-down, which the bridge then runs itself.

The bridge stores both automations and runs them with the computer off; this script only rewrites their time and
fade. The automations are made once in the Hue app (Wake up = "Basic wake up routine", Go to sleep = "Go to sleep
routines"); the CLIP v2 API can PUT them but not create them.

    hue.py status                         # bridge's wake/bed times, fades, who set them
    hue.py set wake 05:20 [--fade 30]     # tomorrow's wake (time = fully bright; the fade ends there)
    hue.py set bed 22:15 [--fade 20]      # tonight's wind-down (time = fade starts)
    hue.py skip [D]                       # no sunrise on D (default tomorrow); sync re-enables after
    hue.py sync [D]                       # push the plan blocks: D's sunrise, D-1's wind-down (HUE_PLANS)
    hue.py test [--min 5]                 # a sunrise that ends --min minutes from now (≥5)
    hue.py lights-out [--fade 20]         # going to bed now: wind-down starts in ~1 min; HUE_BEDTIME_CMD (if set)
                                          # recomputes the plans from this bedtime, and tomorrow's wake is pushed
    hue.py nap [MIN | cancel]             # a nap (default settings sleep.nap_min): lamp off, a sunrise ending MIN
                                          # from now (one-off bridge schedules)
    hue.py request                        # act on the newest request in HUE_REQUEST (see cmd_request)
    hue.py cue COLOUR | off | list        # a colour cue now (e.g. green eat, blue leave, amber stop for bed);
                                          # `off` drops the pending ones; sync schedules the plans' cues (cues_for)
                                          # and the daily evening stages (settings lamp.evening → hue-eve-HHMM)
    hue.py off | on                       # everything paused until `on`

The lamp is an output only. It signals (time to wind down, time to get up, colour cues) and nothing reads it back:
no command looks at whether it is on, off or unplugged, and nothing here writes a sleep record.

Phone edits win: the config last pushed is kept in ~/.local/state/hue/last.json; when the bridge differs
from it, the change came from the Hue app and is left alone until the wake it set has passed (`set` holds the same way).
Fades are whole minutes ≥ 5 (the bridge rejects shorter).

Environment (only HUE_ENV's file is required; everything else is optional):
    HUE_ENV          file with HUE_BRIDGE (address) and HUE_APP_KEY lines (default ~/.config/hue/env)
    HUE_STATE        state folder (default ~/.local/state/hue)
    HUE_SETTINGS     a YAML file, or a Markdown note whose YAML frontmatter holds `sleep:` and `lamp:`
    HUE_PLANS        folder of daily plans, YYYY-MM-DD.md with YAML frontmatter (`blocks`, `meals`, `dropped`)
    HUE_REQUEST      request file for `hue.py request` (one JSON line)
    HUE_BEDTIME_CMD  command run by lights-out, with `--at <ISO time>` appended
    HUE_HOST_CHECK   command; `sync` and `cue sync` do nothing when it exits non-zero (one machine of several)
    HUE_WAKE_SCRIPT, HUE_BED_SCRIPT   behavior script ids, if your bridge lists different ones
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shlex
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml


def _path(var: str) -> Path | None:
    v = os.environ.get(var)
    return Path(os.path.expanduser(v)) if v else None


ENV = Path(os.path.expanduser(os.environ.get("HUE_ENV", "~/.config/hue/env")))
STATE = Path(os.path.expanduser(os.environ.get("HUE_STATE", "~/.local/state/hue"))) / "last.json"
SETTINGS = _path("HUE_SETTINGS")  # `sleep:` and `lamp:`; without it the fallbacks below are used
PLANS = _path("HUE_PLANS")  # YYYY-MM-DD.md; without it `sync` has nothing to push
REQUEST = _path("HUE_REQUEST")  # one JSON line, written by a lights-out / nap button
BEDTIME_CMD = shlex.split(os.environ.get("HUE_BEDTIME_CMD", ""))
HOST_CHECK = shlex.split(os.environ.get("HUE_HOST_CHECK", ""))
WAKE_SCRIPT = os.environ.get("HUE_WAKE_SCRIPT", "ff8957e3-2eb9-4699-a0c8-ad2cb3ede704")  # Basic wake up routine
BED_SCRIPT = os.environ.get("HUE_BED_SCRIPT", "7e571ac6-f363-42e1-809a-4cbf6523ed72")    # Go to sleep routines
DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MIN_FADE = 5
LATE = dt.timedelta(minutes=30)  # a lights-out older than this (the PC was off, a backfill) doesn't fade the lamp
# Colour cues come from the settings' `lamp:` (colours, holds, the study white, the amber lead); these are only the fallbacks.
# No "on" in the bodies: a lamp that is off (nobody home, or asleep) stays off, so the bridge needs no presence check.
LAMP = {"study": {"ct": 233, "bri": 254}, "amber_lead": 15, "meal_cue": "green", "evening": [],
        "cues": {"green": {"hue": 25500, "hold": 3}, "blue": {"hue": 46920, "hold": 15},
                 "amber": {"bri": 35, "fade": 15, "flash": False, "hold": 0}, "purple": {"hue": 50000, "hold": 3}}}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


FM_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.S)


def read_frontmatter(path: Path | None) -> tuple[dict, str]:
    """(frontmatter, body) of a Markdown note, or (the whole file, "") of a .yaml/.yml file.
    Unset, missing or invalid: ({}, ...)."""
    if path is None or not path.exists():
        return {}, ""
    text = path.read_text(encoding="utf-8")
    m = FM_RE.match(text)
    if not m and path.suffix not in (".yaml", ".yml"):
        return {}, text
    try:
        data = yaml.safe_load(m.group(1) if m else text) or {}
    except yaml.YAMLError:
        return {}, text
    if not isinstance(data, dict):
        return {}, text
    return data, text[m.end():] if m else ""


def host_inactive() -> bool:
    """HUE_HOST_CHECK exits non-zero: another machine runs the scheduled syncs."""
    return bool(HOST_CHECK) and subprocess.run(HOST_CHECK, stdout=subprocess.DEVNULL).returncode != 0


# ------------------------------------------------------------------- bridge
def env() -> dict:
    e = {}
    for line in ENV.read_text().splitlines():
        k, _, v = line.partition("=")
        if k.strip() and not k.startswith("#"):
            e[k.strip()] = v.strip()
    return e


def api(method: str, path: str, body: dict | None = None, retries: int = 4) -> dict:
    e = env()
    ctx = ssl._create_unverified_context()  # the bridge's cert is self-issued (CN = bridge id); LAN only
    req = urllib.request.Request(f"https://{e['HUE_BRIDGE']}/clip/v2/resource/{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"hue-application-key": e["HUE_APP_KEY"], "Content-Type": "application/json"})
    for i in range(retries):
        try:
            r = json.load(urllib.request.urlopen(req, context=ctx, timeout=10))
        except urllib.error.HTTPError as x:
            r = json.loads(x.read() or b"{}")
        except (urllib.error.URLError, TimeoutError):  # the bridge misses a request now and then
            if i + 1 == retries:
                raise
            time.sleep(3)
            continue
        errs = [x.get("description", "") for x in r.get("errors", [])]
        if errs and "not been initialized" in errs[0] and i + 1 < retries:
            time.sleep(4)  # the instance is still restarting from the previous write
            continue
        if errs:
            raise RuntimeError(f"{method} {path}: {'; '.join(errs)}")
        return r
    raise RuntimeError(f"{method} {path}: bridge busy")


def instance(script: str) -> dict:
    found = [b for b in api("GET", "behavior_instance")["data"] if b["script_id"] == script]
    if not found:
        raise SystemExit(f"no automation for script {script} on the bridge; create it in the Hue app first "
                         "(or set HUE_WAKE_SCRIPT / HUE_BED_SCRIPT to the ids your bridge lists under behavior_script)")
    return found[0]


def put(inst: dict, cfg: dict, enabled: bool) -> None:
    api("PUT", f"behavior_instance/{inst['id']}", {"enabled": enabled, "configuration": cfg})


def v1(method: str, path: str, body: dict | None = None) -> list | dict:
    """The v1 API, for one-off schedules (a nap's sunrise): CLIP v2 has no one-time timer, and the Wake up
    automation is the morning's. Same key, same bridge."""
    e = env()
    req = urllib.request.Request(f"https://{e['HUE_BRIDGE']}/api/{e['HUE_APP_KEY']}/{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None)
    for i in range(3):  # the bridge now and then misses one request
        try:
            r = json.load(urllib.request.urlopen(req, context=ssl._create_unverified_context(), timeout=10))
            break
        except (urllib.error.URLError, TimeoutError):
            if i == 2:
                raise
            time.sleep(2)
    errs = [x["error"].get("description", "") for x in r if isinstance(x, dict) and "error" in x] if isinstance(r, list) else []
    if errs:
        raise RuntimeError(f"{method} v1 {path}: {'; '.join(errs)}")
    return r


def room() -> dict:
    """The room the Wake up automation lights."""
    rid = instance(WAKE_SCRIPT)["configuration"]["where"][0]["group"]["rid"]
    return api("GET", f"room/{rid}")["data"][0]


# ------------------------------------------------------------------- config shapes
def hm(s: str) -> tuple[int, int]:
    h, m = s.strip().split(":")
    return int(h), int(m)


def at(cfg: dict) -> str:
    t = cfg["when"]["time_point"]["time"]
    return f"{t['hour']:02d}:{t.get('minute', 0):02d}"


def fade_key(cfg: dict) -> str:
    return "fade_in_duration" if "fade_in_duration" in cfg else "fade_out_duration"


def with_time(cfg: dict, t: str, fade_min: int | None) -> dict:
    cfg = json.loads(json.dumps(cfg))
    h, m = hm(t)
    cfg["when"] = {"recurrence_days": DAYS, "time_point": {"type": "time", "time": {"hour": h, "minute": m}}}
    if fade_min is not None:
        cfg[fade_key(cfg)] = {"seconds": 60 * max(MIN_FADE, int(fade_min))}
    return cfg


def summary(inst: dict) -> dict:
    c = inst["configuration"]
    return {"time": at(c), "fade": c[fade_key(c)]["seconds"] // 60, "enabled": inst["enabled"]}


# ------------------------------------------------------------------- state
def load() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def save(s: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=1, sort_keys=True))
    tmp.replace(STATE)


def next_fire(t: str, now: dt.datetime) -> dt.datetime:
    h, m = hm(t)
    x = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return x if x > now else x + dt.timedelta(days=1)


def push(kind: str, t: str, fade: int | None, enabled: bool, by: str, now: dt.datetime | None = None) -> str:
    """Write one automation unless the Hue app changed it since our last write (then keep the app's)."""
    now = now or dt.datetime.now()
    inst = instance(WAKE_SCRIPT if kind == "wake" else BED_SCRIPT)
    s, cur = load(), summary(inst)
    last = s.get(kind)
    if by == "sync" and last:
        held = last.get("hold_until")
        if held and now < dt.datetime.fromisoformat(held):
            return f"{kind}: {last.get('by')} override {cur['time']} kept until {held[11:16]}"
        if {k: last[k] for k in ("time", "fade", "enabled")} != cur:
            last.update(cur, hold_until=next_fire(cur["time"], now).isoformat(timespec="minutes"), by="phone")
            save(s)
            return f"{kind}: phone override {cur['time']} (Hue app) kept until it fires"
    cfg = with_time(inst["configuration"], t, fade)
    if kind == "bed":  # "basic" dims the light already showing; the app's "sunset" swaps in its own palette first
        cfg["style"] = str(sleep_goals().get("bed_style") or "basic")
    want = {"time": at(cfg), "fade": cfg[fade_key(cfg)]["seconds"] // 60, "enabled": enabled}
    if want != cur or cfg.get("style") != inst["configuration"].get("style"):
        put(inst, cfg, enabled)
    s[kind] = dict(want, by=by, at=now.isoformat(timespec="minutes"))
    if by == "hand":  # like a phone edit: the evening sync leaves it until it has fired
        s[kind]["hold_until"] = next_fire(want["time"], now).isoformat(timespec="minutes")
    save(s)
    return f"{kind}: {want['time']} fade {want['fade']} min{'' if enabled else ' (off)'}" + ("" if want != cur else " (unchanged)")


# ------------------------------------------------------------------- commands
def plan_sleep(day: dt.date) -> dict:
    """The plan's sunrise and wind-down blocks (ids `wake` and `wind-down`): wake = sunrise end, its length the
    fade; bed = wind-down start. A block whose id is listed in `dropped` turns that automation off."""
    fm, _ = read_frontmatter(PLANS / f"{day.isoformat()}.md" if PLANS else None)
    out, dropped = {}, set(fm.get("dropped") or [])
    for b in fm.get("blocks") or []:
        if b.get("id") not in ("wake", "wind-down"):
            continue
        s_, e_ = (dt.datetime.strptime(str(b[k]), "%H:%M") for k in ("start", "end"))
        fade = max(MIN_FADE, int((e_ - s_).total_seconds() // 60))
        if b["id"] == "wake":
            out.update(wake=str(b["end"]), wake_fade=fade, wake_on=b["id"] not in dropped)
        else:
            out.update(bed=str(b["start"]), bed_fade=fade, bed_on=b["id"] not in dropped)
    return out


def cmd_status() -> int:
    s = load()
    for kind, script in (("wake", WAKE_SCRIPT), ("bed", BED_SCRIPT)):
        cur = summary(instance(script))
        by = (s.get(kind) or {}).get("by", "Hue app")
        print(f"{kind:5} {cur['time']}  fade {cur['fade']:>2} min  {'on ' if cur['enabled'] else 'off'}  set by {by}")
    if s.get("off"):
        print(f"OFF   since {s['off']}: no sunrise, wind-down, nap or cues until `hue on`")
    if s.get("skip"):
        print(f"skip  {s['skip']}")
    nap = s.get("nap") or {}
    if nap and dt.datetime.now() < dt.datetime.fromisoformat(nap["end"]):
        print(f"nap   until {nap['end'][11:16]} (sunrise ends then; `hue nap cancel` to drop it)")
    print("cues  (bridge schedules; `hue cue off` drops them)")
    return cue_list()


def cmd_sync(day: dt.date, bed: bool = True) -> int:
    sl, prev = plan_sleep(day), plan_sleep(day - dt.timedelta(days=1))
    s = load()
    skip = s.get("skip") == day.isoformat()
    if s.get("off"):  # `hue off`: sunrise and wind-down stay disabled, no cues, until `hue on`
        out = [push(k, summary(instance(sc))["time"], None, False, "off") for k, sc in (("wake", WAKE_SCRIPT), ("bed", BED_SCRIPT))]
        for line in out:
            log(f"{day}: {line} (hue off since {s['off']})")
        return 0
    out = []
    if sl.get("wake"):
        out.append(push("wake", sl["wake"], sl["wake_fade"], sl["wake_on"] and not skip, "sync"))
    if bed and prev.get("bed"):
        out.append(push("bed", prev["bed"], prev["bed_fade"], prev["bed_on"], "sync"))
    if not out:
        log(f"{day}: no sunrise / wind-down blocks in the plans{'' if PLANS else ' (HUE_PLANS not set)'}; nothing pushed")
    for line in out:
        log(f"{day}: {line}")
    try:
        for line in cue_sync([day - dt.timedelta(days=1), day]):
            log(f"cue: {line}")
    except Exception as e:  # cues are extras: a failure never blocks the wake / wind-down push
        log(f"cues not scheduled: {e}")
    return 0


def cmd_lights_out(fade: int | None = None, since: dt.datetime | None = None, gid: str | None = None,
                   now: dt.datetime | None = None) -> int:
    """Going to bed: the Go to sleep fade starts within ~1 min and holds until it has run; HUE_BEDTIME_CMD (if set)
    can then recompute tomorrow's plan from this bedtime, and the plan's sunrise goes to the bridge, so the computer
    can be shut down. `since` (when it was declared: a watch activity's end, a button press) older than LATE is
    ignored: a late sync isn't a bedtime. Each `gid` counts once."""
    now = now or dt.datetime.now()
    s = load()
    if gid and gid in s.get("lights_out", {}):
        return 0
    if gid:
        s["lights_out"] = dict(list(s.get("lights_out", {}).items())[-20:], **{gid: now.isoformat(timespec="minutes")})
        save(s)
    if s.get("off"):  # after the id is noted: a press made while off doesn't fire once `hue on` comes
        log("hue off: no wind-down to start, no sunrise to recalculate; nothing done")
        return 0
    if since and now - since > LATE:
        log(f"lights-out from {since:%H:%M} is {(now - since).seconds // 60} min old; nothing done")
        return 0
    if fade is None:
        fade = sleep_goals().get("bed_fade", 20)
    t = now.replace(second=0, microsecond=0) + dt.timedelta(minutes=1 if now.second < 40 else 2)
    log(push("bed", t.strftime("%H:%M"), fade, True, "lights-out", now) + f", starts {t:%H:%M}")
    s = load()
    s["bed"]["hold_until"] = (t + dt.timedelta(minutes=max(MIN_FADE, int(fade)) + 2)).isoformat(timespec="minutes")
    save(s)
    at = (since or now).replace(second=0, microsecond=0)
    if BEDTIME_CMD:
        r = subprocess.run(BEDTIME_CMD + ["--at", at.isoformat(timespec="minutes")])
        if r.returncode:
            log("bedtime command failed; the bridge keeps the planned sunrise")
    return cmd_sync(at.date() + dt.timedelta(days=0 if at.hour < 5 else 1), bed=False)  # after midnight: this morning


def sleep_goals() -> dict:
    return read_frontmatter(SETTINGS)[0].get("sleep") or {}


def nap_clear() -> int:
    """Delete the nap schedules on the bridge (named hue-nap-*)."""
    gone = [i for i, x in v1("GET", "schedules").items() if str(x.get("name", "")).startswith("hue-nap")]
    for i in gone:
        try:
            v1("DELETE", f"schedules/{i}")
        except RuntimeError as e:  # already gone: autodeleted, or a second sync got there first
            if "not available" not in str(e):
                raise
    return len(gone)


def cmd_nap(minutes: int | None = None, since: dt.datetime | None = None, gid: str | None = None,
            now: dt.datetime | None = None) -> int:
    """A nap from `since` (default now) for `minutes` (settings sleep.nap_min, 60): the lamp is told to fade off over a
    minute (sent blind: its state is never read), and a sunrise of nap_fade minutes ends at the nap's end. The sunrise is two one-off v1 schedules on the
    bridge (warm 1 %, then up to full), deleted once they fire, so it runs with the PC off and leaves the morning's
    Wake up alone. A new nap replaces the last; each `gid` counts once."""
    now = now or dt.datetime.now()
    s = load()
    if gid and gid in s.get("naps", {}):
        return 0
    if gid:
        s["naps"] = dict(list(s.get("naps", {}).items())[-20:], **{gid: now.isoformat(timespec="minutes")})
        save(s)
    if s.get("off"):
        log(f"hue off since {s['off']}: no nap sunrise (`hue on` to resume)")
        return 0
    if since and now - since > LATE:
        log(f"nap from {since:%H:%M} is {(now - since).seconds // 60} min old; nothing done")
        return 0
    g = sleep_goals()
    minutes = int(minutes or g.get("nap_min") or 60)
    start = (since or now).replace(second=0, microsecond=0)
    end = start + dt.timedelta(minutes=minutes)
    fade = min(max(MIN_FADE, int(g.get("nap_fade") or 10)), minutes // 2)
    dawn = end - dt.timedelta(minutes=fade)
    if dawn - dt.timedelta(minutes=1) <= now:
        log(f"a {minutes}-min nap from {start:%H:%M} leaves no time for a sunrise; nothing done")
        return 1
    r = room()
    gl = next(x["rid"] for x in r["services"] if x["rtype"] == "grouped_light")
    try:
        api("PUT", f"grouped_light/{gl}", {"on": {"on": False}, "dynamics": {"duration": 60_000}})
    except RuntimeError as e:  # an unplugged lamp can't take it: the sunrise is scheduled all the same
        log(f"lamp not reached ({e}); scheduling the nap sunrise anyway")
    nap_clear()
    act = f"/api/{env()['HUE_APP_KEY']}{r['id_v1']}/action"
    for name, t, body in (("hue-nap-dawn", dawn - dt.timedelta(minutes=1), {"on": True, "bri": 1, "ct": 500, "transitiontime": 0}),
                          ("hue-nap-wake", dawn, {"on": True, "bri": 254, "ct": 366, "transitiontime": fade * 600})):
        v1("POST", "schedules", {"name": name, "localtime": t.strftime("%Y-%m-%dT%H:%M:%S"), "autodelete": True,
                                 "command": {"address": act, "method": "PUT", "body": body}})
    s = load()
    s["nap"] = {"start": start.isoformat(timespec="minutes"), "end": end.isoformat(timespec="minutes"), "id": gid}
    save(s)
    log(f"nap {start:%H:%M}–{end:%H:%M}: sunrise from {dawn:%H:%M}, full at {end:%H:%M}")
    return 0


def cmd_nap_cancel(why: str = "") -> int:
    n = nap_clear()
    s = load()
    s.pop("nap", None)
    save(s)
    log(f"nap sunrise cancelled{why}" if n else "no nap scheduled")
    return 0


def cmd_request(now: dt.datetime | None = None) -> int:
    """The newest request: one JSON line in HUE_REQUEST, written by whatever button you use (a systemd path unit can
    run this when the file changes): {"kind": "lights-out" | "nap" | "nap-cancel", "at": ISO, "min": N}. A request
    is a message to the lamp and never a clock: nothing else is written, so the lamp can't show up as sleep. One
    older than LATE does nothing, and each counts once."""
    now = now or dt.datetime.now()
    if REQUEST is None:
        log("HUE_REQUEST is not set; nothing to read")
        return 0
    try:
        r = json.loads(REQUEST.read_text(encoding="utf-8").strip() or "{}")
        kind, at_ = r["kind"], dt.datetime.fromisoformat(r["at"])
        minutes = int(r.get("min") or 0) or None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return 0
    gid = f"req:{kind}:{at_:%Y-%m-%dT%H:%M:%S}"
    if kind == "lights-out":
        return cmd_lights_out(None, at_, gid, now)
    if kind == "nap":
        return cmd_nap(minutes, at_, f"{gid}:{minutes}", now)
    if kind == "nap-cancel" and not load().get("off") and dt.timedelta(0) <= now - at_ <= LATE:
        return cmd_nap_cancel()
    return 0


# ------------------------------------------------------------------- colour cues
def lamp() -> dict:
    """The settings' `lamp:` over the LAMP fallbacks (each cue merged key by key)."""
    g = read_frontmatter(SETTINGS)[0].get("lamp") or {}
    cues = {k: dict(v) for k, v in LAMP["cues"].items()}
    for k, v in (g.get("cues") or {}).items():
        cues[k] = {**cues.get(k, {}), **(v or {})}
    return {**LAMP, **{k: v for k, v in g.items() if k != "cues"}, "cues": cues}


def cues_for(day: dt.date, cfg: dict | None = None) -> list[tuple[dt.datetime, str, str]]:
    """[(when, colour, what)] from D's plan: blocks with `cue:` at their start, meals at home (lamp.meal_cue) at
    theirs, and amber lamp.amber_lead minutes before the wind-down. Dropped ids give nothing."""
    cfg = cfg or lamp()
    lead, cues = int(cfg.get("amber_lead") or 15), cfg["cues"]
    fm, _ = read_frontmatter(PLANS / f"{day.isoformat()}.md" if PLANS else None)
    dropped, out = set(fm.get("dropped") or []), []

    def when(t) -> dt.datetime:
        t = f"{t // 60:02d}:{t % 60:02d}" if isinstance(t, int) else str(t)  # YAML 1.1 may read 12:30 as 750
        return dt.datetime.combine(day, dt.datetime.strptime(t, "%H:%M").time())
    for b in fm.get("blocks") or []:
        if b.get("id") in dropped or not b.get("start"):
            continue
        if b.get("cue") in cues:
            out.append((when(b["start"]), b["cue"], str(b.get("text", b["id"]))))
        amber = when(b["start"]) - dt.timedelta(minutes=lead)
        if b.get("id") == "wind-down" and not any(  # an explicit amber block near this wind-down replaces the derived one
                x.get("cue") == "amber" and x.get("start") and abs(when(x["start"]) - amber) <= dt.timedelta(minutes=30)
                for x in fm.get("blocks") or []):
            out.append((amber, "amber", "stopping point, get ready for bed"))
    for m in fm.get("meals") or []:
        if m.get("id") not in dropped and m.get("start") and m.get("where") == "home":
            out.append((when(m["start"]), cfg.get("meal_cue") or "green", f"{m.get('slot', 'meal')}: " + ", ".join(x.get("name", "") for x in m.get("picks") or [])))
    return sorted(out)


def cue_clear(now: dt.datetime | None = None) -> int:
    """Delete the pending cues (hue-cue-*) and the restores (hue-back-<cue MMDDHHMM>-…) of cues that haven't
    shown yet. The restore of a cue already on the lamp stays, or the lamp would keep the colour (a plan edit
    during a cue would otherwise wipe its restore)."""
    now = now or dt.datetime.now()
    gone = []
    for i, x in v1("GET", "schedules").items():
        n = str(x.get("name", ""))
        if n.startswith("hue-back-"):
            try:
                shown = dt.datetime.strptime(f"{now.year}{n.split('-')[2]}", "%Y%m%d%H%M") <= now
            except (IndexError, ValueError):
                shown = True
            if not shown:
                gone.append(i)
        elif n.startswith("hue-cue"):
            gone.append(i)
    for i in gone:
        try:
            v1("DELETE", f"schedules/{i}")
        except RuntimeError as e:  # already gone: autodeleted, or a second sync got there first
            if "not available" not in str(e):
                raise
    return len(gone)


def back_name(cue: dt.datetime, at_: dt.datetime) -> str:
    return f"hue-back-{cue:%m%d%H%M}-{at_:%m%d%H%M}"  # ≤ 32 characters (the v1 limit)


def colour_of(c: dict) -> dict:
    """The colour keys of a settings lamp entry, in the bridge's terms: xy (preferred, device-independent), ct, or
    hue+sat; none (brightness only, the colour showing is kept) when the entry names no colour."""
    if c.get("xy"):
        return {"xy": [float(v) for v in c["xy"]]}
    if c.get("ct"):
        return {"ct": int(c["ct"])}
    if c.get("hue") is not None:
        return {"hue": int(c["hue"]), "sat": int(c.get("sat", 254))}
    return {}


def hhmm(t) -> dt.time:
    t = f"{t // 60:02d}:{t % 60:02d}" if isinstance(t, int) else str(t)  # YAML 1.1 may read 17:00 as 1020
    return dt.datetime.strptime(t, "%H:%M").time()


def stage_at(when: dt.datetime | None, cfg: dict) -> dict:
    """The resting light at `when`: the latest lamp.evening stage already begun that day, else the study white."""
    st = cfg.get("study") or LAMP["study"]
    if when:
        for e in sorted(cfg.get("evening") or [], key=lambda e: hhmm(e["at"])):
            if hhmm(e["at"]) <= when.time():
                st = e
    return st


def study_body(cfg: dict | None = None, when: dt.datetime | None = None) -> dict:
    """What a held cue returns to: the study white by day, the evening stage after lamp.evening starts."""
    st = stage_at(when, cfg or lamp())
    return {**colour_of(st), "bri": int(st.get("bri", 254)), "transitiontime": 20}


def cue_bodies(colour: str, cfg: dict | None = None, when: dt.datetime | None = None) -> list[tuple[int, dict]]:
    """[(minutes after the cue, group action body)]: one flash into the colour, then back to the resting light
    (study white, or the evening stage at that time) after the hold (hold 0: it stays, as amber does into the wind-down)."""
    cfg = cfg or lamp()
    c = cfg["cues"][colour]
    first = {**colour_of(c), "bri": int(c.get("bri", 254)), "transitiontime": min(65535, int(c.get("fade") or 0) * 600 or 10)}
    if c.get("flash", True):
        first["alert"] = "select"
    out = [(0, first)]
    back = when + dt.timedelta(minutes=int(c.get("hold") or 0)) if when else None
    return out + ([(int(c["hold"]), study_body(cfg, back))] if c.get("hold") else [])


def eve_sync(cfg: dict | None = None) -> list[str]:
    """Daily bridge schedules (hue-eve-HHMM, recurring every day) for lamp.evening: at each stage's `at` the room
    fades over `fade` min to its colour and brightness. No "on": an off lamp stays off. Replaced on every sync."""
    cfg = cfg or lamp()
    for i, x in v1("GET", "schedules").items():
        if str(x.get("name", "")).startswith("hue-eve-"):
            v1("DELETE", f"schedules/{i}")
    act, out = f"/api/{env()['HUE_APP_KEY']}{room()['id_v1']}/action", []
    for e in sorted(cfg.get("evening") or [], key=lambda e: hhmm(e["at"])):
        t = hhmm(e["at"])
        body = {**colour_of(e), "bri": int(e["bri"]), "transitiontime": min(65535, int(e.get("fade", 1)) * 600)}
        v1("POST", "schedules", {"name": f"hue-eve-{t:%H%M}", "localtime": f"W127/T{t:%H:%M}:00",
                                 "command": {"address": act, "method": "PUT", "body": body}})
        out.append(f"daily {t:%H:%M} bri {e['bri']} over {e.get('fade', 1)} min")
    return out


def cue_sync(days: list[dt.date], now: dt.datetime | None = None) -> list[str]:
    """Replace the bridge's cue schedules (hue-cue-*) with the plans' cues still ahead on `days`."""
    now, cfg = now or dt.datetime.now(), lamp()
    cue_clear(now)
    act, out = f"/api/{env()['HUE_APP_KEY']}{room()['id_v1']}/action", []
    for day in days:
        for t, colour, what in cues_for(day, cfg):
            if t <= now:
                continue
            for k, (after, body) in enumerate(cue_bodies(colour, cfg, t)):
                at_ = t + dt.timedelta(minutes=after)
                v1("POST", "schedules", {"name": back_name(t, at_) if k else f"hue-cue-{colour[:6]}-{at_:%m%d%H%M}",
                                         "localtime": at_.strftime("%Y-%m-%dT%H:%M:%S"),
                                         "autodelete": True, "command": {"address": act, "method": "PUT", "body": body}})
            out.append(f"{t:%a %H:%M} {colour:6} {what}")
    return out


def cue_now(colour: str) -> int:
    """A cue right now (a test, or a reminder from another script): the colour if the lamp is on, back to the study white after the hold."""
    r = room()
    act = f"/api/{env()['HUE_APP_KEY']}{r['id_v1']}/action"
    now = dt.datetime.now()
    (_, body), *back = cue_bodies(colour, when=now)
    v1("PUT", f"{r['id_v1'].lstrip('/')}/action", body)
    for after, b in back:
        t = now + dt.timedelta(minutes=after)
        v1("POST", "schedules", {"name": back_name(now, t), "localtime": t.strftime("%Y-%m-%dT%H:%M:%S"),
                                 "autodelete": True, "command": {"address": act, "method": "PUT", "body": b}})
    log(f"cue {colour}" + (f", back to the resting light in {back[0][0]} min" if back else ""))
    return 0


def cue_list() -> int:
    for x in sorted((x for x in v1("GET", "schedules").values() if str(x.get("name", "")).startswith(("hue-cue", "hue-back", "hue-eve"))),
                    key=lambda x: x.get("localtime", "")):
        print(f"{x['localtime'][5:16].replace('T', ' ')}  {x['name']}")
    return 0


def cmd_off() -> int:
    """Until `hue on`: lamp off now, both automations disabled, pending cues/evening/nap schedules dropped."""
    s = load()
    s["off"] = dt.datetime.now().isoformat(timespec="minutes")
    save(s)
    for k, sc in (("wake", WAKE_SCRIPT), ("bed", BED_SCRIPT)):
        log(push(k, summary(instance(sc))["time"], None, False, "off"))
    log(f"{cue_clear()} pending cue schedules dropped")
    nap_clear()
    gl = next(x["rid"] for x in room()["services"] if x["rtype"] == "grouped_light")
    api("PUT", f"grouped_light/{gl}", {"on": {"on": False}})
    log("lamp off; stays off until `hue on`")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    st = sub.add_parser("set")
    st.add_argument("kind", choices=["wake", "bed"])
    st.add_argument("time")
    st.add_argument("--fade", type=int)
    sk = sub.add_parser("skip")
    sk.add_argument("day", nargs="?", type=dt.date.fromisoformat)
    sy = sub.add_parser("sync")
    sy.add_argument("day", nargs="?", type=dt.date.fromisoformat)
    sy.add_argument("--force", action="store_true", help="run even if HUE_HOST_CHECK fails")
    ts = sub.add_parser("test")
    ts.add_argument("--min", type=int, default=MIN_FADE)
    lo = sub.add_parser("lights-out")
    lo.add_argument("--fade", type=int)
    lo.add_argument("--since", type=dt.datetime.fromisoformat, help="when it was declared (a watch activity's end)")
    lo.add_argument("--id", help="the watch activity id; each one fades the lamp once")
    np = sub.add_parser("nap")
    np.add_argument("minutes", nargs="?", help="nap length (default settings sleep.nap_min), or `cancel`")
    np.add_argument("--since", type=dt.datetime.fromisoformat, help="when it began (a watch activity's end)")
    np.add_argument("--id", help="the watch activity id; each one counts once")
    sub.add_parser("request", help="act on the newest request in HUE_REQUEST")
    sub.add_parser("off", help="lamp off now; no sunrise, wind-down, nap or cues until `hue on`")
    sub.add_parser("on", help="end `hue off`: the next sync pushes the plans again")
    cu = sub.add_parser("cue")
    cu.add_argument("what", help="a colour from the settings' lamp.cues, `off` (drop the pending ones), `list`, or `sync` (re-read the plans)")
    a = ap.parse_args()
    if a.cmd == "off":
        return cmd_off()
    if a.cmd == "on":
        s = load()
        since = s.pop("off", None)
        save(s)
        log(f"hue on (was off since {since}); syncing tomorrow's plan")
        return cmd_sync(dt.date.today() + dt.timedelta(days=1))
    if a.cmd == "cue":
        if a.what != "off" and load().get("off"):
            log("hue off: cues paused (`hue on` to resume)")
            return 0
        if a.what == "off":
            log(f"{cue_clear()} pending cue schedules dropped")
            return 0
        if a.what == "sync":  # a plan changed (e.g. run by a systemd path unit on HUE_PLANS)
            if host_inactive():
                return 0
            today = dt.date.today()
            for line in cue_sync([today, today + dt.timedelta(days=1)]):
                log(f"cue: {line}")
            for line in eve_sync():
                log(f"evening: {line}")
            return 0
        if a.what == "list":
            return cue_list()
        if a.what not in lamp()["cues"]:
            raise SystemExit(f"no cue {a.what!r} in lamp.cues")
        return cue_now(a.what)
    if a.cmd == "nap":
        if a.minutes == "cancel":
            return cmd_nap_cancel()
        return cmd_nap(int(a.minutes) if a.minutes else None, a.since, a.id)
    if a.cmd == "request":
        return cmd_request()
    if a.cmd == "lights-out":
        return cmd_lights_out(a.fade, a.since, a.id)
    tomorrow = dt.date.today() + dt.timedelta(days=1)
    if a.cmd == "status":
        return cmd_status()
    if a.cmd in ("set", "test") and load().get("off"):
        raise SystemExit("hue is off (`hue on` first)")
    if a.cmd == "set":
        log(push(a.kind, a.time, a.fade, True, "hand"))
        return 0
    if a.cmd == "skip":
        day = a.day or tomorrow
        s = load()
        s["skip"] = day.isoformat()
        save(s)
        inst = instance(WAKE_SCRIPT)
        put(inst, inst["configuration"], False)
        s["wake"] = dict(summary(inst), enabled=False, by="skip", at=dt.datetime.now().isoformat(timespec="minutes"))
        save(s)
        log(f"wake: off for {day} (the next sync after that re-enables it)")
        return 0
    if a.cmd == "test":
        m = max(MIN_FADE, a.min)
        t = (dt.datetime.now() + dt.timedelta(minutes=m + 1)).strftime("%H:%M")
        log(push("wake", t, m, True, "test") + f"; the sunrise starts in ~1 min. `hue status` after, then `hue sync`")
        return 0
    if not a.force and host_inactive():
        log("HUE_HOST_CHECK: not the machine that syncs; nothing done")
        return 0
    return cmd_sync(a.day or tomorrow)


if __name__ == "__main__":
    sys.exit(main())
