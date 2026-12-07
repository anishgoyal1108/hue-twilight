# hue-twilight

Re-times the wake-up sunrise and the bedtime wind-down on a Philips Hue bridge every evening, so the bridge still runs them on its own with the computer off.

My wake-up time moves from day to day with my schedule. The Hue app's Wake up and Go to sleep automations are good at the part I care about: the bridge runs them itself, so the sunrise happens whether or not my computer is on. But each one is a fixed time on chosen weekdays, and I did not want to edit them on my phone every night. The CLIP v2 API can't create those automations, but it can change their time and fade, so this script does that from a plan for the next day and leaves the running of them to the bridge.

It does a few related things too, all with schedules stored on the bridge:

- a nap: the lamp fades off now and a short sunrise ends when the nap should;
- lights-out: the wind-down starts within a minute, for going to bed now;
- colour cues: the lamp flashes a colour at times in the plan (time to eat, time to leave, amber before bed) and goes back to its resting light afterwards;
- off and on, which pause all of it.

The lamp is only ever told what to do. Nothing reads its state back, so an unplugged lamp or one already off does not change what the script does, and a cue never switches on a lamp that is off.

If you change one of the automations in the Hue app, that change wins: the script remembers what it last pushed, sees that the bridge differs, and leaves your edit alone until the wake it set has passed. Times set by hand with `hue.py set` hold the same way.

<!-- screenshot: a terminal showing `hue.py status` against a bridge: the wake and bed lines and the list of pending cue schedules -->

## What you need

- A Hue bridge with the CLIP v2 API (the square v2 bridge or a Bridge Pro). I run it against a Bridge Pro.
- Python 3.9 or newer and PyYAML. pytest if you want to run the tests.
- The two automations, made once in the Hue app: a Wake up ("Basic wake up routine") and a Go to sleep ("Go to sleep routines"), both on the room with your lamp. The script only edits them. Nap sunrises and cues go to the room the Wake up automation uses.
- An application key for the bridge. Press the button on the bridge, then within 30 seconds:

  ```sh
  curl -sk -X POST https://<bridge address>/api -d '{"devicetype":"hue-twilight#desktop","generateclientkey":true}'
  ```

  The `username` in the reply is the key. Put it and the bridge address in `~/.config/hue/env`, in the form shown in `env.example`, and make that file readable only by you.

The script finds the two automations by the id of the Hue script they were made from. The defaults are the ids my bridge reports for "Basic wake up routine" and "Go to sleep routines". If yours are different, the script stops and says so; list them with

```sh
curl -sk -H "hue-application-key: <key>" https://<bridge address>/clip/v2/resource/behavior_script
```

and set `HUE_WAKE_SCRIPT` and `HUE_BED_SCRIPT`.

## Running it

```sh
python3 hue.py status                   # what the bridge has now, and who set it
python3 hue.py set wake 06:40 --fade 30 # fully bright at 06:40, after a 30-minute sunrise
python3 hue.py set bed 22:15 --fade 20  # wind-down starts at 22:15
python3 hue.py skip                     # no sunrise tomorrow
python3 hue.py test --min 5             # a short sunrise starting in about a minute, to see it work
python3 hue.py nap 25                   # lamp off now, sunrise ending in 25 minutes
python3 hue.py lights-out               # start the wind-down now
python3 hue.py cue blue                 # a cue right now
python3 hue.py off                      # lamp off, nothing scheduled until `on`
```

The messages call it `hue`; put it on your PATH under that name if you like.

Fades are whole minutes, at least five; the bridge refuses shorter ones. `python3 hue.py --help` and the top of `hue.py` list everything.

## Plans

`hue.py sync` is the part that runs every evening (from cron or a systemd timer). It reads plans from `HUE_PLANS`, a folder with one Markdown file per day named `YYYY-MM-DD.md`, and uses only their YAML frontmatter:

```yaml
---
blocks:
- {id: wake, start: '06:10', end: '06:40'}
- {id: leave, start: '08:15', end: '08:20', text: leave, cue: blue}
- {id: wind-down, start: '22:30', end: '22:50'}
meals:
- {id: dinner, slot: dinner, start: '19:00', where: home, picks: [{name: soup}]}
dropped: []
---
```

Run in the evening, `sync` pushes tomorrow's `wake` block (the sunrise ends at `end` and lasts as long as the block) and tonight's `wind-down` block (the fade starts at `start`). Any block with `cue:` gets that colour at its start, meals with `where: home` get the meal colour, and an amber cue comes 15 minutes before the wind-down unless a block near it already asks for amber. An id listed in `dropped` is skipped; a dropped `wake` or `wind-down` turns that automation off for the night. `hue.py cue sync` redoes only the cues, for when a plan changes during the day.

My plans come from another program, so the format is whatever that program writes. Without `HUE_PLANS` the rest still works, and `sync` says it has nothing to push.

## Settings and hooks

All of these are environment variables and all are optional except the bridge file.

- `HUE_ENV`: the file with `HUE_BRIDGE` and `HUE_APP_KEY` (default `~/.config/hue/env`).
- `HUE_STATE`: where it keeps what it last pushed (default `~/.local/state/hue`).
- `HUE_SETTINGS`: a YAML file with `sleep:` and `lamp:` (fade lengths, nap length, cue colours and holds, evening light stages). `settings.example.yaml` lists every key with its default. It can also be a Markdown note with those keys in its frontmatter.
- `HUE_BEDTIME_CMD`: a command `lights-out` runs with `--at <time>` added, so whatever writes your plans can move tomorrow's wake to fit the bedtime. The new wake is pushed right after.
- `HUE_REQUEST`: a file holding one JSON line, such as `{"kind": "nap", "at": "2026-01-10T14:00:00", "min": 25}` (kinds `lights-out`, `nap`, `nap-cancel`). `hue.py request` acts on it once, and ignores it if it is more than 30 minutes old. I use it for buttons in a note: the button writes the file and a systemd path unit runs `hue.py request`.
- `HUE_HOST_CHECK`: a command; when it exits non-zero, `sync` and `cue sync` do nothing. This is for running the same timer on more than one machine and letting only one of them push. `sync --force` skips the check.

The schedules it leaves on the bridge are named `hue-nap-*`, `hue-cue-*`, `hue-back-*` and `hue-eve-*`, and it only deletes schedules with those names.

## Tests

```sh
python3 -m pytest tests
```

They replace the bridge with a stand-in and never touch the network.

## Licence

MIT
