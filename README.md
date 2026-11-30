# adcp-relay

Control a Sony projector over the network with plain HTTP requests, with named
picture presets and a small web page for editing them.

The relay is a single Python process. It takes HTTP GET or POST requests, the
kind a universal-remote hub, home-automation system or `curl` can send, and
turns them into Sony ADCP commands using
[pyadcp](https://github.com/johnmschoonover/sony-adcp). Optionally it also
watches the projector itself and runs one preset for HDR pictures and another
for SDR ([Active management](#active-management)).

```
remote / hub ────── HTTP GET + X-Token ──▶ relay.py :8080 ── ADCP (TCP 53595) ──▶ Sony projector
                                               ▲
browser ── /ui (preset editor) ────────────────┘
```

## Intended use

- **Reliable power.** Separate power-on and power-off commands replace an IR
  toggle that can get out of sync.
- **Picture presets per source.** Switching to a game console can put the
  projector in Game mode with Input lag reduction on and Motionflow off.
  Switching back to a film source can put it back in Cinema Film 1.
  A preset is an ordered list of settings, and the relay applies them in order.
- **Editing presets without touching the remote.** The remote only stores a URL
  such as `/preset/game`. What that preset does lives on the relay and can be
  changed from the web page at any time.
- **A preset for HDR and one for SDR.** With active management on, the relay
  notices when the projector starts or stops processing an HDR picture and runs
  the preset you chose for it. A default install switches between the built-in
  `hdr` (Cinema Film 1) and `sdr` (Cinema Film 2) presets once you turn it on.

It is built for one home theater on a trusted LAN. It is not a multi-user
service, and it is not hardened for exposure to the internet.

Tested with a **Sony VPL-VW295ES**. Other Sony projectors
that speak ADCP should work, but expect differences (see [Known gaps](#known-gaps)).

## Requirements

- A Sony projector with ADCP enabled (Network settings on the projector; default port 53595).
- Python 3.12 or newer on an always-on host on the same network. A small LXC
  container or VM is plenty.
- Something that sends the HTTP requests: a universal-remote hub, a
  home-automation system, a script. Sending the token as an `X-Token` header
  needs a client that can set custom headers; otherwise use `?token=`.
- That client must be able to reach the relay's port. They can be on different
  subnets if those subnets are routed to each other.

## Setup

### 1. Prepare the projector

- Enable ADCP and note the port (53595 by default).
- Note whether ADCP authentication is on. If it is, the relay needs the
  projector's administrator password. If you turned authentication off, leave
  the password empty.
- Make sure the projector can be woken over the network. On the VPL-VW295ES,
  with network management off, the network interface sleeps in standby and only
  a Wake-on-LAN packet brings it back. Either turn network management on, or
  turn Remote start on and give the relay the projector's MAC address (see
  `PROJECTOR_MAC` below). Menu names differ between models; check your manual.

### 2. Install the relay

On a Debian or Ubuntu host (run as root):

```sh
useradd --system --home /opt/adcp-relay --shell /usr/sbin/nologin adcp
mkdir -p /opt/adcp-relay
cp relay.py ui.html /opt/adcp-relay/
python3 -m venv /opt/adcp-relay/.venv
/opt/adcp-relay/.venv/bin/pip install 'aiohttp>=3.14,<4' pyadcp==1.0.0
```

`pyproject.toml` and `uv.lock` pin the exact versions CI tests with; with
[uv](https://docs.astral.sh/uv/) you can install those instead
(`uv sync --no-dev` in a checkout of this repository).

Create `/etc/adcp-relay.env`, readable only by root:

```sh
PROJECTOR_HOST=192.168.1.50          # the projector's IP address
PROJECTOR_PASSWORD=                  # empty if ADCP authentication is off
PROJECTOR_MAC=                       # optional, enables Wake-on-LAN
RELAY_TOKEN=                         # openssl rand -hex 16
RELAY_PORT=8080
PRESETS_FILE=/var/lib/adcp-relay/presets.json   # active.json and last_preset.json are kept next to it
UI_AUTO_LOGIN=192.168.1.0/24         # see "Signing in to the web page"
LOG_LEVEL=INFO
```

```sh
chmod 600 /etc/adcp-relay.env
```

Create `/etc/systemd/system/adcp-relay.service`:

```ini
[Unit]
Description=HTTP -> Sony ADCP relay
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=adcp
Group=adcp
EnvironmentFile=/etc/adcp-relay.env
ExecStart=/opt/adcp-relay/.venv/bin/python /opt/adcp-relay/relay.py
Restart=on-failure
RestartSec=5
StateDirectory=adcp-relay
StateDirectoryMode=0750
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
RestrictNamespaces=yes
LockPersonality=yes
MemoryMax=256M

[Install]
WantedBy=multi-user.target
```

`ProtectSystem=strict` makes the whole filesystem read-only to the service.
`StateDirectory=` gives it one writable directory, `/var/lib/adcp-relay`, which
is where the presets file, `active.json` and `last_preset.json` live.

Seed the presets file and start the relay:

```sh
install -d -o adcp -g adcp -m 750 /var/lib/adcp-relay
install -o adcp -g adcp -m 640 presets.json /var/lib/adcp-relay/presets.json
systemctl daemon-reload
systemctl enable --now adcp-relay
```

Check that the relay is up and can reach the projector:

```sh
. /etc/adcp-relay.env
curl -s localhost:8080/healthz                                  # {"ok": true}
curl -s -H "X-Token: $RELAY_TOKEN" localhost:8080/status        # {"ok": true, "power": "standby", "hdr": null}
curl -s -H "X-Token: $RELAY_TOKEN" localhost:8080/caps | head   # what this model supports
```

### Configuration reference

| Variable | Default | Meaning |
|---|---|---|
| `PROJECTOR_HOST` | required | Projector IP address or hostname. |
| `PROJECTOR_PASSWORD` | `Projector` | ADCP password; set it empty when ADCP authentication is off. |
| `PROJECTOR_MAC` | unset | Sends a Wake-on-LAN packet before power-on. |
| `RELAY_TOKEN` | unset | Shared secret. Every request needs it as an `X-Token` header or `?token=`, except `/healthz` and the web page's sign-in routes. Unset means no authentication at all. |
| `RELAY_PORT` / `RELAY_BIND` | `8080` / `0.0.0.0` | Listen address. |
| `PRESETS_FILE` | unset | JSON file of presets. Without it the built-in `hdr`, `sdr` and `game` presets are used, and edits from the web page cannot be saved. |
| `ACTIVE_FILE` | `active.json` next to `PRESETS_FILE` | Active management settings. With neither variable set they are kept in memory and reset to off when the relay restarts. |
| `UI_AUTO_LOGIN` | `open` | Which browsers are signed in to the web page without the token: `open` (any address, logged as a warning), `off`, or comma-separated networks such as `192.168.1.0/24`. |
| `LOG_LEVEL` | `INFO` | Python logging level. The access log records paths only, never `?token=`. |

### 3. Point your remote at the relay

Give your remote or hub one URL command per button. Use method **GET** and add
a header named `X-Token` set to your `RELAY_TOKEN`:

| Command | URL |
|---|---|
| Power On | `http://<relay>:8080/power/on` |
| Power Off | `http://<relay>:8080/power/off` |
| Film (HDR) | `http://<relay>:8080/preset/hdr?wait=20` |
| Film (SDR) | `http://<relay>:8080/preset/sdr?wait=20` |
| Game Mode | `http://<relay>:8080/preset/game?wait=20` |
| HDR/SDR switching on | `http://<relay>:8080/active/on` |
| HDR/SDR switching off | `http://<relay>:8080/active/off` |

The web page's **Links** button lists these URLs for every saved preset, with
copy buttons.

Send the preset command after the projector's power-on. `?wait=20` makes the
relay retry for up to 20 seconds while the projector is still warming up, but a
delay of a few seconds after power-on helps too. Remotes that limit how many
commands a network device can hold are the reason presets exist: many settings
behind one button.

## Using the web page

Open `http://<relay>:8080/ui`.

**Preset buttons.** The presets appear as a row of buttons under the projector
name. A dot marks unsaved changes. **+ Add preset** creates an empty preset, and
**Copy to new** duplicates the current one.

**Editing a preset.** Each row is one setting, with its value in a dropdown or
number field. Drag the six-dot handle to reorder rows; with the handle focused,
↑ and ↓ also work. × removes a row. A setting itself cannot be swapped for a
different one; remove the row and add the new setting instead.

**Add settings…** lists every picture and signal setting this projector
supports, filled in with its current values. Tick the ones the preset should
set: a ticked row is added at the value shown, so you can record a setting as
it is now (for example a calibrated Red gain) without changing it. Changing a
value ticks its row, and unticking keeps what you typed. The box on a group
heading ticks or clears the whole group, such as all of Calibration; with a
filter typed it acts only on the rows the filter shows. A setting the projector
greys out right now starts blank and can be ticked once you enter a value.
Ticked rows stay where they are and are highlighted, so the list never jumps
while you work through it. New rows are placed to suit the ordering rules below.
Because picture settings are stored per picture mode, the dialog warns when the
last preset run was a different one, or when the projector is not in the
picture mode this preset selects: the values shown may then belong to another
preset. Rows already in the preset whose value differs from the projector's are
shown in amber.

**Ordering warnings.** A **!** appears next to a row whose position is known to
cause trouble:

- a picture setting above **Picture mode** (most settings are stored per
  picture mode, so it would change the previous mode);
- a picture setting above **Input** (settings are stored per input);
- Motionflow or Reality Creation below **Input lag reduction on** (the projector
  refuses them once it is on);
- the same setting twice (the earlier one is overridden). Input lag reduction
  **off** followed later by **on** is not flagged: see the presets file below.

**Apply now** sends the preset to the projector. **Validate** applies it the same
way and also reads each setting back right after setting it. Either way the
result shows how each step went (set, unchanged or re-sent) and a summary such
as "3 set, 5 unchanged, 1 re-sent". Any setting that still did not stick is
listed with the value expected and the value the projector reports, together
with a note that the step order may need changing.

### How a preset runs

The remote, the web page and active management all run presets the same way:

1. **Only changes are sent.** Right before each step the relay reads that
   setting, and skips the step if the projector already has the value. Each read
   happens just before its own step, not all at the start, because earlier steps
   change what later ones find: a new picture mode brings its own stored
   settings, and the `game` preset turns Input lag reduction off and later on
   again. A setting that cannot be read (greyed out, or any error) is always
   sent.
2. **Every run is checked.** After the last step the relay reads every setting
   in the preset back and compares it with the value the preset sets last for
   it (so `game` expects Input lag reduction on).
3. **One retry.** Settings that differ are sent once more, in preset order, and
   everything is read again. Whatever still differs is logged as a warning and
   reported. That usually means the order of steps matters on this projector:
   a later step resets an earlier one, or a setting stays greyed out until
   another one is set. Reordering the preset's steps fixes it.

`?force=1` on `/preset/<name>` sends every step without reading first. The check
and the retry still run.

**Save** writes the preset to `PRESETS_FILE` and keeps the previous version as
`presets.json.bak`. **Delete** asks for confirmation, because remote buttons that
use the preset stop working.

The page reloads itself when the relay is updated, unless there are unsaved
edits, in which case it shows an **Updated — reload** button instead.

### Active management

The **Active management** tab, next to **Presets**, holds two features the relay
runs on its own in the background, so the page can be closed: **HDR detection**
and **Frame-rate rules**. Each is a collapsible section with its own switch, and
both are off by default.

#### HDR detection

- **The switch** turns it on or off. It is off by default. The remote URLs
  `/active/on` and `/active/off` do the same.
- **HDR detected** shows Yes, No, No signal or Projector off. The **?** explains
  what is checked.
- **When HDR is detected** and **When HDR is not detected** pick a preset each,
  shown with the picture mode it selects, such as `hdr (Cinema Film 1)`. The
  defaults are the built-in `hdr` and `sdr` presets.
- **Per-input presets**, collapsed below the two dropdowns, are optional. They
  give an input its own pair, for example a different HDR preset for a
  streaming box than for a disc player. Each input the projector offers has the
  same two dropdowns. Their first option, **Default (…)**, uses the pair above
  for that case, so one input can override HDR only. The current input is
  marked. A default install has no overrides, and every input uses the default
  pair.
- **Save** stores the switch, both presets and any per-input presets.

How it decides:

- The projector reports the same `signal` for SDR and HDR, and `hdr ?` returns
  the setting, not what it detected. What does change is that the projector
  greys out **Gamma Correction** while it processes HDR. With a picture on
  screen, a greyed-out Gamma Correction means HDR, and a value means SDR.
  **Color Space** (BT.2020 for HDR) is read as a cross-check. If it disagrees,
  the page shows a warning and the relay logs it, but the decision still
  follows Gamma Correction, because Color Space is a per-mode setting you can
  change.
- The relay asks for power every 15 seconds, and while the projector is on it
  reads the picture every 4 seconds. A change counts after two identical
  readings in a row, so a switch happens about 8 to 12 seconds after the
  picture changes.
- It acts only when the picture *changes* to HDR or SDR: on power-on, after a
  source or signal change, after an input change, when you turn it on, and after
  a preset run from the remote or the page. It reads the current input with each
  check and uses the pair in effect for that input. It then runs the chosen
  preset, exactly as `/preset/<name>` would. No signal, or an answer that fits neither case, never causes a switch,
  so ending a title or changing sources does not make it flip.
- It only takes over from the picture mode of one of the two presets in effect
  for the current input. Any other mode, such as Game from the `game` preset or
  a mode picked by hand, is left alone. If the projector is already in the target preset's picture mode, it
  does nothing.
- It waits while a preset is running and reads the picture afresh afterwards.
  After running a preset itself it pauses for 20 seconds, and that run does not
  count as a change.
- It does nothing, and the page warns, when a chosen preset no longer exists,
  sets no picture mode, or both presets select the same one. These warnings are
  given for each input's own pair too, naming the input, and that input is then
  left alone while the others carry on. The page also warns about presets set
  for an input this projector does not have.

Settings saved before active management chose presets (`hdr_mode` and
`sdr_mode`) are still read: each mode becomes the preset that selects it, if
exactly one does, otherwise `hdr` or `sdr`. The relay logs this and rewrites
the file in the new format the next time the settings are saved.

#### Frame-rate rules

Film-rate pictures (23.976 or 24 frames a second) and video-rate pictures (25,
30, 50, 60 or 120, progressive or interlaced) each get their own **Motionflow**
setting, chosen from the projector's options. The defaults are **True Cinema**
for film and **Smooth Low** for video.

- The rate comes from the projector's `signal` reply, such as
  `3840x2160/24p`. A reply without a readable rate means no action.
- It acts only when the rate *changes class*, after two identical readings in
  a row, and then pauses for 20 seconds like HDR detection does. It sets
  Motionflow and nothing else.
- It acts only in a picture mode of the HDR detection presets in effect for the
  current input, even while HDR detection itself is off. Game or a mode picked
  by hand is left alone.
- It skips when Motionflow is greyed out in the current picture mode, or
  already has the chosen value.
- Presets can set Motionflow too, so the rule is checked again after any preset
  run, HDR switch or input change. After HDR detection runs a preset, the rule
  is applied straight after it and has the last word on Motionflow.

The rule can only tell film from video if the source sends film at its own
rate. Many players and streaming boxes output everything at 60 Hz by default,
and then every signal looks like video. Set the source to follow the content's
frame rate, for example **Match content frame rate** on an NVIDIA Shield, or
**24p Output** set to **Auto** on a Panasonic UB820.

### Signing in to the web page

With `RELAY_TOKEN` set, a browser either signs in once with the token or is
signed in automatically when its address matches `UI_AUTO_LOGIN`. Either way it
then holds a login cookie:

- it is derived from the token, not the token itself;
- page scripts cannot read it (`HttpOnly`), and other sites cannot make the
  browser send it (`SameSite=Strict`);
- it is only accepted together with a header the page adds, so a link or form on
  another site cannot use it;
- it lasts a year, and changing `RELAY_TOKEN` cancels every cookie.

The page itself never receives the token. Remote-control requests are
unaffected: anything without a login cookie still needs `X-Token`.

`UI_AUTO_LOGIN` defaults to `open`, which signs in *any* browser that can reach
the port, and the relay logs a warning about it at startup. Set it to your LAN's
network, or to `off`.

## HTTP API

Every control route accepts GET or POST and needs the token.

| Route | Does |
|---|---|
| `/power/on`, `/power/off` | Power. Power-on sends Wake-on-LAN first when `PROJECTOR_MAC` is set. |
| `/preset/<name>[?wait=N&force=1]` | Apply a preset, skipping settings that already hold their value unless `force=1` ([how a preset runs](#how-a-preset-runs)). Each step's `action` is `set`, `unchanged`, `re-sent` or `refused`, and `summary` counts them. `warnings` lists settings that did not stick after the retry, with `expected` and `actual` values, and `note` explains the likely cause. Returns 200 if every setting ends up as the preset says, 502 otherwise. |
| `/preset/<name>/verify[?wait=N&force=1]` | The same run, plus a read right after each step is set (`now`). Each step's `final` is the check after the retry, or `overridden` for a step a later one replaces. Always 200. |
| `/input/<terminal>`, `/picmode/<mode>`, `/blank/<on\|off>`, `/key/<code>` | Single actions. |
| `/set/<command>/<value>[?suffix=&wait=]` | Set any ADCP setting, typed by pyadcp's command table. |
| `/get/<command>[?suffix=]` | Read any ADCP setting. |
| `/values?names=a,b:suffix` | Read several picture settings at once (null when greyed out). |
| `/presets` | List presets. `PUT` / `DELETE /presets/<name>` save or remove one; a GET can never change them. Presets run one at a time; a second request waits for the first. |
| `/active` | Active management: settings including `inputs`, detected state (`off`, `no_signal`, `sdr`, `hdr`), current picture mode and `input`, each chosen preset's picture mode, the pair in effect for the current input (`effective`), the raw readings, warnings, and the last automatic switch and the last time it left the mode alone. For frame-rate rules: `rate`, `rate_class` (`film`, `video` or null), `motionflow`, `rate_last_action` and `rate_last_skipped`. |
| `PUT /active` | Save `{"enabled": true, "hdr_preset": "hdr", "sdr_preset": "sdr", "inputs": {"hdmi2": {"hdr_preset": "uhd", "sdr_preset": null}}}`. `inputs` is optional; `null` means the default for that case. `framerate` (`{"enabled": false, "film": "true_cinema", "video": "smooth_low"}` when left out) is also optional. Every named preset must exist, and once the projector's options have been read, every input and Motionflow value too. |
| `/active/<on\|off>` | Turn HDR detection on or off, keeping the chosen presets. Frame-rate rules are switched on the web page or with `PUT /active`. |
| `/caps` | What this projector supports. The first call makes about 200 round trips. |
| `/status` | Power state, input, `hdr` (true, false, or null for off / no signal) from active management's last reading, which is updated even while it is off, and `last_preset` (name, time, and whether a request or active management ran it); never changes anything. |
| `/healthz` | Relay liveness, no token needed; does not contact the projector. |

`?wait=N` (up to 120 seconds) retries settings the projector refuses while it
starts up or has no signal.

### Presets file

```json
{
  "hdr": [
    {"command": "picture_mode", "value": "cinema_film1"},
    {"command": "input_lag_red", "value": "off"},
    {"command": "hdr", "value": "auto"}
  ],
  "sdr": [
    {"command": "picture_mode", "value": "cinema_film2"},
    {"command": "input_lag_red", "value": "off"},
    {"command": "hdr", "value": "auto"}
  ],
  "game": [
    {"command": "picture_mode", "value": "game"},
    {"command": "input_lag_red", "value": "off"},
    {"command": "motionflow", "value": "off"},
    {"command": "real_cre", "value": "off"},
    {"command": "nr", "value": "off"},
    {"command": "mnr", "value": "off"},
    {"command": "hdr", "value": "auto"},
    {"command": "input_lag_red", "value": "on"}
  ]
}
```

These are the built-in presets and the example `presets.json`. A setting with
variants carries a suffix, for example
`{"command": "col_corr_hue", "value": "5", "suffix": "r"}`.

Each preset is an ordered list of steps, applied top to bottom. A step has a
`command` and a `value`, using pyadcp's command names, plus a `suffix` for
commands that have variants (per-colour or per-input settings). `/caps` lists
the options and suffixes your model accepts.

Put **Picture mode** first, since most later settings are stored in it. A preset
that turns Input lag reduction on should also turn it off right after Picture
mode: otherwise pressing the button a second time finds it already on, and the
projector refuses the Motionflow and Reality Creation steps.

The relay checks the file at startup and refuses to start on a typo, including
an unknown key in a step. Presets saved through the web page or API may only use
picture and signal settings. Network, lock and setup commands are excluded so a
preset cannot cut the relay off from the projector.

## Known gaps

**Scope**

- **One projector per relay.** For a second projector, run a second instance on
  another host or port, with its own token and presets file.
- **Tested on one model.** Only the VPL-VW295ES has been tried. Other models may
  name options differently or support fewer settings. The editor reads options
  from the projector, but the allowed-settings list and the ordering rules are
  written for Sony's home-theater menus.
- **The ordering rules are observations, not specifications.** "Stored per
  picture mode" and "Input lag reduction disables Motionflow and Reality
  Creation" come from how the VW295ES behaves. Use **Validate** to confirm a
  preset on your unit.
- **No factory defaults.** ADCP cannot report them, so Add settings… starts from
  the projector's current values. In standby, picture settings cannot be read at
  all, and those rows start blank.

**Security**

- **Plain HTTP.** The token and login cookie cross the network unencrypted. Keep
  the relay on a trusted LAN, or put it behind a TLS reverse proxy. Behind a
  proxy, `UI_AUTO_LOGIN` sees the proxy's address, not the browser's.
- **`UI_AUTO_LOGIN=open` is the default.** It is convenient, but anyone who can
  reach the port can use the web page.
- **`?token=` in URLs** can end up in other systems' logs. Prefer the `X-Token`
  header.

**Presets and editing**

- **Renaming or deleting a preset breaks remote buttons** that use its URL.
  There is no rename; use Copy to new and then delete the old one.
- **Last save wins.** Two browsers editing the same preset overwrite each other.
  Only one previous version is kept (`.bak`), and there is no undo.
- **The check after a run can report false failures** if a projector applies a
  setting a moment after acknowledging it. The one retry absorbs most of these;
  run the preset again before trusting a single warning.
- **Skipping unchanged steps trusts the projector's reading.** If a reading is
  stale or wrong, a step can be skipped that should have been sent. Use
  `?force=1` to send everything.
- **Validate and Apply change the projector immediately.** There is no
  dry run against the real unit.
- **The copy button falls back to the browser's legacy copy command** on plain
  HTTP. Some browsers may refuse it; the URL is left selected so you can press
  ⌘C or Ctrl+C.

**Remotes**

- **Most remotes show no error feedback.** A failed HTTP command is silent on
  the remote. Check the relay's journal (`journalctl -u adcp-relay`).
- **The remote must reach the relay.** On a separate IoT network, allow it to
  connect to the relay's port.

**Project**

- **Tests run against a fake projector**, a copy of the one in pyadcp's test
  suite extended with the VW295ES's HDR behaviour. The web page has no automated
  tests, and only one real VPL-VW295ES has been checked.

**Active management**

- **HDR detection is an observation on one VPL-VW295ES.** It relies on Gamma
  Correction being greyed out during HDR. Other models, or firmware, may differ.
- **No-signal answers are unconfirmed.** What the projector reports with no
  input signal was not observed. Anything that is not a clear SDR or HDR answer
  counts as no signal, so the expected failure is no switch, not a wrong one.
- **It reads the projector every 4 seconds while it is on**, even when active
  management is off, so the page and `/status` can show the detected state.
- **Projector off and unreachable look the same.** With network management off,
  the projector cannot be reached in standby. The relay then checks less often,
  backing off to every 2 minutes, and starts again at once on `/power/on`.
- **The last automatic switch is not saved.** It is forgotten when the relay
  restarts.
- **Wake-on-LAN** uses a broadcast, so the relay host must be on the same layer-2
  network as the projector for it to work.

## Files

| File | Purpose |
|---|---|
| `relay.py` | The relay: HTTP routes, presets, active management, web-page sign-in. |
| `ui.html` | The web page, served at `/ui`. |
| `presets.json` | Example presets (`hdr`, `sdr`, `game`), the same as the built-in ones. |
| `pyproject.toml`, `uv.lock` | Dependencies and the exact versions tested. |
| `tests/` | Tests against a fake projector (`fake_projector.py`, `hdrfake.py`). |
| `.github/workflows/ci.yml` | Runs the tests on Python 3.12–3.14 for pushes to `main` and every pull request. |
| `.github/dependabot.yml` | Weekly grouped update PRs for the Python dependencies and the pinned GitHub Actions. |
| `.github/workflows/dependabot-automerge.yml` | Squash-merges Dependabot's minor and patch updates once CI passes; major updates wait for review. |

## Development

```sh
uv sync          # creates .venv with the locked dependencies
uv run pytest    # the tests need no projector
```

`main` is protected: changes go through a pull request, which needs CI to pass
and is squash-merged. Auto-merge is enabled, so a pull request can be set to
merge itself once CI passes.

## Not affiliated

Not affiliated with or endorsed by Sony. Product names are
trademarks of their owners.
