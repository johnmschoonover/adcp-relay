"""HTTP relay: plain HTTP requests -> Sony projector over ADCP (pyadcp).

Every control endpoint accepts GET or POST so any remote or script can use either.

    /power/on  /power/off
    /input/<terminal>        e.g. /input/hdmi1
    /picmode/<mode>          e.g. /picmode/reference
    /key/<code>              e.g. /key/menu
    /blank/<on|off>
    /set/<command>/<value>   any ADCP setting, e.g. /set/hdr/auto  [?suffix=..][&wait=60]
    /get/<command>           read any ADCP setting
    /values?names=a,b:sfx    current values of preset-able settings, null where greyed out
    /preset/<name>           apply a named group of settings, e.g. /preset/game  [&wait=20][&force=1]
    /preset/<name>/verify    apply, reading every setting back after it is set and again at the end
    /presets                 list the configured presets
    PUT/DELETE /presets/<name>  save (JSON {"steps": [...]}) or remove a preset in PRESETS_FILE
    /active                  active management: HDR/SDR detection and the presets it runs
    PUT /active              save {"enabled": bool, "hdr_preset": ..., "sdr_preset": ...}
    /active/<on|off>         turn active management on or off
    /ui                      browser page for status and preset editing (no token to load it)
    /ui/login /ui/logout /ui/session   browser sign-in: the token once, then an HttpOnly cookie
    /caps                    what this unit supports (options and ranges)
    /status                  JSON, never changes projector state
    /healthz                 relay liveness only (does not touch the projector)

Config (environment):
    PROJECTOR_HOST       required
    PROJECTOR_PASSWORD   ADCP admin password (default "Projector")
    PRESETS_FILE         JSON file of named presets (see DEFAULT_PRESETS); needed to save edits
    ACTIVE_FILE          active-management settings (default: active.json next to PRESETS_FILE)
    PROJECTOR_MAC        optional; enables Wake-on-LAN when the unit is unreachable
    RELAY_TOKEN          optional; if set, requests need ?token=... or X-Token header
    UI_AUTO_LOGIN        browsers signed in to /ui without the token: "open" (default, every
                         address; logged as a warning), "off", or networks like 192.168.1.0/24,10.0.0.5
    RELAY_PORT           default 8080
    RELAY_BIND           default 0.0.0.0
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import socket
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

from aiohttp import web
from pyadcp import (
    AdcpConnectionError,
    AdcpError,
    AdcpTimeoutError,
    AuthenticationError,
    CommandError,
    CommandFormError,
    CommandInactiveError,
    CommandKind,
    PowerStatus,
    Projector,
    UnknownCommandError,
    get_command,
)

log = logging.getLogger("adcp-relay")

PROJECTOR: web.AppKey[Projector] = web.AppKey("projector", Projector)
MAC: web.AppKey[str | None] = web.AppKey("mac", str)
TOKEN: web.AppKey[str | None] = web.AppKey("token", str)
type Networks = tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]
AUTO_LOGIN: web.AppKey[Networks] = web.AppKey("auto_login", tuple)
OPEN_NETWORKS: Networks = (ipaddress.ip_network("0.0.0.0/0"), ipaddress.ip_network("::/0"))
# A step is {"command": ..., "value": ...} plus "suffix" for commands that take one.
type Step = dict[str, str]
type Presets = dict[str, list[Step]]
PRESETS: web.AppKey[Presets] = web.AppKey("presets", dict)
PRESETS_PATH: web.AppKey[str | None] = web.AppKey("presets_path", str)
PRESETS_LOCK: web.AppKey[asyncio.Lock] = web.AppKey("presets_lock", asyncio.Lock)
CAPS: web.AppKey[dict[str, dict[str, object]]] = web.AppKey("caps", dict)
LAST_PRESET: web.AppKey[dict[str, object]] = web.AppKey("last_preset", dict)
LAST_PRESET_PATH: web.AppKey[str | None] = web.AppKey("last_preset_path", str)

UI_FILE = Path(__file__).with_name("ui.html")
SESSION_COOKIE = "relay_session"
UI_HEADER = "X-Relay-UI"
OPEN_PATHS = frozenset({"/healthz", "/ui", "/ui/login", "/ui/logout", "/ui/session", "/ui/version"})
BOOT_ID = os.urandom(4).hex()

# What a preset saved through the API may set: picture and signal settings only.
# Network, lock, IR-receiver and similar setup commands are left out so a preset
# cannot cut the relay off from the projector.
PRESET_COMMANDS = frozenset({
    "input", "blank", "picture_mode", "contrast", "brightness", "color", "hue", "sharpness",
    "color_temp", "coltemp_gain_r", "coltemp_gain_g", "coltemp_gain_b", "coltemp_bias_r",
    "coltemp_bias_g", "coltemp_bias_b", "color_space", "col_space_x", "col_space_y",
    "gamma_correction", "film_mode", "real_cre", "real_cre_db", "real_cre_reso",
    "real_cre_noise", "motionflow", "nr", "mnr", "smooth_grd", "contrast_enh",
    "col_correction", "col_corr_hue", "col_corr_color", "col_corr_brt", "clear_white",
    "xvcolor", "input_lag_red", "lamp_control", "hdr", "aspect", "pic_pos_sel", "2d3d_sel",
    "3d_format", "3d_depth", "sim3d_effect", "hdmi_signal_format", "dynamic_range",
})

# Each preset is an ordered list of steps, applied in order. Order matters: input lag
# reduction greys out Motionflow and Reality Creation on Sony units, so game turns it off
# before setting those and back on last. Override with PRESETS_FILE (same JSON shape).
# Option names are this unit's; confirm them against /caps. Active management switches
# between hdr and sdr by default.
DEFAULT_PRESETS: Presets = {
    "hdr": [
        {"command": "picture_mode", "value": "cinema_film1"},
        {"command": "input_lag_red", "value": "off"},
        {"command": "hdr", "value": "auto"},
    ],
    "sdr": [
        {"command": "picture_mode", "value": "cinema_film2"},
        {"command": "input_lag_red", "value": "off"},
        {"command": "hdr", "value": "auto"},
    ],
    "game": [
        {"command": "picture_mode", "value": "game"},
        {"command": "input_lag_red", "value": "off"},
        {"command": "motionflow", "value": "off"},
        {"command": "real_cre", "value": "off"},
        {"command": "nr", "value": "off"},
        {"command": "mnr", "value": "off"},
        {"command": "hdr", "value": "auto"},
        {"command": "input_lag_red", "value": "on"},
    ],
}
STEP_KEYS = frozenset({"command", "value", "suffix"})

type ActiveConfig = dict[str, object]
ACTIVE_DEFAULT: ActiveConfig = {"enabled": False, "hdr_preset": "hdr", "sdr_preset": "sdr"}
FRAMERATE_DEFAULT: dict[str, object] = {"enabled": False, "film": "true_cinema", "video": "smooth_low"}
POWER_EVERY = 15.0
DETECT_EVERY = 4.0
MAX_BACKOFF = 120.0
SETTLE_READINGS = 2
COOLDOWN = 20.0
SWITCH_WAIT = 10.0
_SIGNAL = re.compile(r"^\d+x\d+")
_RATE = re.compile(r"/(\d+(?:\.\d+)?)([pi])", re.IGNORECASE)
ORDER_NOTE = (
    "The order of steps may matter on this projector model: a later step can reset an earlier one, or a "
    "setting can stay greyed out until another one is set. The preset's step order may need changing."
)

# Only simple identifiers may reach the projector; never forward raw text.
_IDENT = re.compile(r"^[a-z0-9_]{1,32}$")
_INT = re.compile(r"^-?\d{1,6}$")
_MAC = re.compile(r"^([0-9a-f]{2}[:-]?){5}[0-9a-f]{2}$", re.I)


def wake_on_lan(mac: str, broadcast: str = "255.255.255.255", port: int = 9) -> None:
    """Send one WoL magic packet (stdlib only; a single UDP datagram)."""
    raw = bytes.fromhex(re.sub(r"[:-]", "", mac))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(b"\xff" * 6 + raw * 16, (broadcast, port))


def _json(status: int, **body: object) -> web.Response:
    return web.json_response(body, status=status)


@web.middleware
async def guard(
    request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
) -> web.StreamResponse:
    """Token check, then map library errors to HTTP statuses."""
    response = await _guarded(request, handler)
    # Own access log: path only, so ?token= never reaches the journal.
    log.info("%s %s %s %s", request.remote, request.method, request.path, response.status)
    return response


async def _guarded(
    request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
) -> web.StreamResponse:
    if request.path not in OPEN_PATHS and not _authorized(request):
        return _json(401, ok=False, error="bad token")
    try:
        return await handler(request)
    except web.HTTPException as exc:
        return exc
    except CommandInactiveError as err:  # e.g. picture setting with no signal / in standby
        return _json(409, ok=False, error="inactive", detail=str(err))
    except (UnknownCommandError, CommandFormError, CommandError) as err:
        return _json(400, ok=False, error="rejected", detail=str(err))
    except AuthenticationError as err:
        log.error("ADCP authentication failed: %s", err)
        return _json(502, ok=False, error="projector auth failed")
    except (AdcpConnectionError, AdcpTimeoutError, OSError) as err:
        return _json(503, ok=False, error="projector unreachable", detail=str(err))
    except AdcpError as err:
        return _json(502, ok=False, error="adcp error", detail=str(err))


def _session_value(token: str) -> str:
    """Cookie value derived from the token: never the token itself, and rotating
    RELAY_TOKEN signs every browser out."""
    return hmac.new(token.encode(), b"adcp-relay-ui-session-v1", hashlib.sha256).hexdigest()


def _has_session(request: web.Request) -> bool:
    token = request.app[TOKEN]
    cookie = request.cookies.get(SESSION_COOKIE, "")
    return bool(token and cookie) and hmac.compare_digest(cookie, _session_value(token))


def _authorized(request: web.Request) -> bool:
    expected = request.app[TOKEN]
    if not expected:
        return True
    given = request.query.get("token") or request.headers.get("X-Token", "")
    if given:
        return hmac.compare_digest(given, expected)
    # The cookie only counts with the page's own header: a cross-site form or link
    # cannot add one, and SameSite=Strict keeps the cookie off cross-site requests anyway.
    return request.headers.get(UI_HEADER) == "1" and _has_session(request)


def parse_auto_login(value: str | None) -> Networks:
    value = (value or "open").strip().lower()
    if value == "open":
        return OPEN_NETWORKS
    if value == "off":
        return ()
    return tuple(ipaddress.ip_network(part.strip(), strict=False) for part in value.split(",") if part.strip())


def _auto_login_allowed(request: web.Request) -> bool:
    # request.remote is the TCP peer; forwarded-for headers are deliberately ignored.
    try:
        addr = ipaddress.ip_address(request.remote or "")
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return any(addr in net for net in request.app[AUTO_LOGIN])


def _set_session(response: web.Response, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE, _session_value(token), max_age=365 * 24 * 3600,
        httponly=True, samesite="Strict", path="/",
    )


async def ui_session(request: web.Request) -> web.Response:
    token = request.app[TOKEN]
    if not token:
        return _json(200, ok=True, token_required=False, signed_in=True, auto=False)
    if _has_session(request):
        return _json(200, ok=True, token_required=True, signed_in=True, auto=_auto_login_allowed(request))
    if _auto_login_allowed(request):
        log.info("ui auto sign-in for %s", request.remote)
        response = _json(200, ok=True, token_required=True, signed_in=True, auto=True)
        _set_session(response, token)
        return response
    return _json(200, ok=True, token_required=True, signed_in=False, auto=False)


async def ui_login(request: web.Request) -> web.Response:
    token = request.app[TOKEN]
    try:
        body = await request.json()
    except ValueError:
        body = None
    given = body.get("token") if isinstance(body, dict) else None
    if not token or not isinstance(given, str) or not hmac.compare_digest(given, token):
        return _json(401, ok=False, error="bad token")
    response = _json(200, ok=True, signed_in=True)
    _set_session(response, token)
    return response


async def ui_logout(_: web.Request) -> web.Response:
    response = _json(200, ok=True, signed_in=False)
    response.del_cookie(SESSION_COOKIE, path="/")
    return response


def _ident(value: str) -> str:
    value = value.lower()
    if not _IDENT.match(value):
        raise web.HTTPBadRequest(text="invalid value")
    return value


async def power_on(request: web.Request) -> web.Response:
    projector = request.app[PROJECTOR]
    mac = request.app[MAC]
    if mac:
        # A VW295ES with "Network management" off leaves the network in standby, and
        # only a magic packet (with "Remote start" On) brings it back. Sending it first
        # is harmless when the unit is reachable, and avoids waiting out a connect
        # timeout before falling back to it.
        await asyncio.to_thread(wake_on_lan, mac)
    try:
        await asyncio.wait_for(projector.power_on(), timeout=6 if mac else None)
    except (AdcpConnectionError, AdcpTimeoutError, OSError, TimeoutError):
        if not mac:
            raise
        return _json(202, ok=True, action="wake-on-lan sent; projector booting")
    finally:
        request.app[ACTIVE].wake.set()
    return _json(200, ok=True, action="power on")


async def power_off(request: web.Request) -> web.Response:
    await request.app[PROJECTOR].power_off()
    request.app[ACTIVE].wake.set()
    return _json(200, ok=True, action="power off")


async def set_input(request: web.Request) -> web.Response:
    terminal = _ident(request.match_info["terminal"])
    await request.app[PROJECTOR].set_input(terminal)
    return _json(200, ok=True, input=terminal)


async def set_picmode(request: web.Request) -> web.Response:
    mode = _ident(request.match_info["mode"])
    await request.app[PROJECTOR].set_picture_mode(mode)
    return _json(200, ok=True, picture_mode=mode)


async def send_key(request: web.Request) -> web.Response:
    code = _ident(request.match_info["code"])
    await request.app[PROJECTOR].send_key(code)
    return _json(200, ok=True, key=code)


async def set_blank(request: web.Request) -> web.Response:
    state = request.match_info["state"].lower()
    if state not in ("on", "off"):
        raise web.HTTPBadRequest(text="use on or off")
    await request.app[PROJECTOR].set_blank(state == "on")
    return _json(200, ok=True, blank=state)


def _wait_deadline(request: web.Request) -> float:
    try:
        wait = float(request.query.get("wait", "0"))
    except ValueError:
        wait = math.nan
    if not math.isfinite(wait):
        raise web.HTTPBadRequest(text="wait must be a number of seconds")
    return asyncio.get_running_loop().time() + min(max(wait, 0.0), 120.0)


async def _until(deadline: float, call: Callable[[], Awaitable[object]]) -> object:
    """Run ``call``, retrying every 2 s while it answers err_inactive, until ``deadline``."""
    while True:
        try:
            return await call()
        except CommandInactiveError:
            if asyncio.get_running_loop().time() >= deadline:
                raise
            await asyncio.sleep(2)


async def _apply_setting(
    projector: Projector, deadline: float, name: str, raw: str, suffix: str | None
) -> object:
    """Set one ADCP setting, typed by the command table. Returns the value sent."""
    name = _ident(name)
    raw = str(raw).lower()
    if suffix is not None:
        suffix = _ident(suffix)
    kind = get_command(name).kind
    if kind is CommandKind.NUMBER:
        if not _INT.match(raw):
            raise web.HTTPBadRequest(text=f"{name} takes an integer")
        number = int(raw)
        await _until(deadline, lambda: projector.set_number(name, number, suffix))
        return number
    if kind is CommandKind.SELECT:
        value = _ident(raw)
        await _until(deadline, lambda: projector.set_select(name, value, suffix))
        return value
    raise web.HTTPBadRequest(text=f"{name} is {kind.value}, not settable here")


async def _retry_inactive(request: web.Request, call: Callable[[], Awaitable[object]]) -> object:
    """Run ``call``; with ?wait=N retry for up to N seconds while it answers err_inactive.

    Picture settings are inactive in standby and while there is no input signal,
    so a remote macro that powers on and then sets a mode needs to wait for the unit.
    """
    try:
        wait = float(request.query.get("wait", "0"))
    except ValueError:
        wait = math.nan
    if not math.isfinite(wait):
        raise web.HTTPBadRequest(text="wait must be a number of seconds")
    wait = min(max(wait, 0.0), 120.0)
    deadline = asyncio.get_running_loop().time() + wait
    while True:
        try:
            return await call()
        except CommandInactiveError:
            if asyncio.get_running_loop().time() >= deadline:
                raise
            await asyncio.sleep(2)


async def generic_set(request: web.Request) -> web.Response:
    """/set/<command>/<value>[?suffix=hdmi1][&wait=20] for any ADCP setting.

    Examples: /set/picture_mode/reference  /set/hdr/auto  /set/contrast/55
    The projector validates the name and value; nothing is forwarded as raw text.
    """
    suffix = request.query.get("suffix")
    value = await _apply_setting(
        request.app[PROJECTOR],
        _wait_deadline(request),
        request.match_info["command"],
        request.match_info["value"],
        suffix,
    )
    return _json(200, ok=True, command=request.match_info["command"], value=value, suffix=suffix)


async def _read_back(projector: Projector, command: str, suffix: str | None) -> dict[str, object]:
    """Current value of a setting, or why it could not be read."""
    try:
        return {"value": await projector.send(get_command(command).query(suffix))}
    except CommandInactiveError:
        return {"value": None, "error": "inactive (greyed out on the projector)"}
    except (AdcpConnectionError, AdcpTimeoutError, AuthenticationError, OSError):
        raise
    except AdcpError as err:
        return {"value": None, "error": str(err)}


def _same(reported: object, sent: object) -> bool:
    return str(reported).strip().lower() == str(sent).strip().lower()


async def _run_preset(request: web.Request, verify: bool) -> web.Response:
    name = _ident(request.match_info["name"])
    steps = request.app[PRESETS].get(name)
    if steps is None:
        raise web.HTTPNotFound(text=f"no preset {name!r}")
    force = request.query.get("force", "").lower() in ("1", "true", "yes")
    active = request.app[ACTIVE]
    # One preset at a time, and active management stays out of the way meanwhile.
    async with active.preset_lock:
        active.preset_runs += 1
        try:
            run = await _run_steps(
                request.app[PROJECTOR], name, steps, _wait_deadline(request), verify=verify, force=force
            )
        finally:
            active.rearm()
    await _record_preset(request.app, name, "request")
    if verify:
        return _json(200, preset=name, verified=True, **run)
    return _json(200 if run["ok"] else 502, preset=name, **run)


async def _record_preset(app: web.Application, name: str, source: str) -> None:
    """Remember the last preset run, so the page can tell which preset the projector is showing."""
    last = app[LAST_PRESET]
    last.clear()
    last.update(name=name, time=_now(), source=source)
    if path := app[LAST_PRESET_PATH]:
        try:
            await asyncio.to_thread(_write_json, path, last)
        except OSError as err:
            log.warning("saving the last preset to %s failed: %s", path, err)


async def _run_steps(
    projector: Projector, name: str, steps: list[Step], deadline: float, *, verify: bool = False, force: bool = False
) -> dict[str, object]:
    """Apply each step in order, all sharing one ?wait= window, then check the result.

    Unless ``force``, a step whose setting already holds its value is skipped. The read
    comes right before the step, because earlier steps (picture mode above all) change
    what later ones find. A step that fails is reported and the rest still run, so one
    setting the unit greys out does not leave the others unapplied.

    Afterwards every setting is read back against the value its last step sets. Any that
    differ are sent once more, in preset order, and everything is read again; what still
    differs is returned in ``warnings``. With ``verify`` each setting is also read right
    after it is set ("now"), and each step gets the final reading ("final").
    """
    results: list[dict[str, object]] = []
    for step in steps:
        command, value, suffix = step["command"], step["value"], step.get("suffix")
        entry: dict[str, object] = {"command": command, "value": value, "suffix": suffix}
        try:
            current = None if force else await _read_back(projector, command, suffix)
            if current is not None and "error" not in current and _same(current["value"], value):
                entry.update(ok=True, action="unchanged", skipped="unchanged")
                if verify:
                    entry["now"] = {**current, "confirmed": True}
            else:
                entry["value"] = await _apply_setting(projector, deadline, command, value, suffix)
                entry.update(ok=True, action="set")
                if verify:
                    now = await _read_back(projector, command, suffix)
                    entry["now"] = {**now, "confirmed": "error" not in now and _same(now["value"], entry["value"])}
        except (AdcpConnectionError, AdcpTimeoutError, AuthenticationError, OSError):
            raise  # projector gone: the remaining steps would fail the same way
        except (AdcpError, UnknownCommandError, CommandFormError, web.HTTPBadRequest) as err:
            detail = err.text if isinstance(err, web.HTTPException) else str(err)
            log.warning("preset %s: %s %s failed: %s", name, command, value, detail)
            entry.update(ok=False, action="refused", error=detail)
        results.append(entry)

    last = {(r["command"], r["suffix"]): i for i, r in enumerate(results)}
    order = sorted(last.values())
    final: dict[int, dict[str, object]] = {}

    async def check(indices: list[int]) -> list[int]:
        for i in indices:
            r = results[i]
            read = await _read_back(projector, str(r["command"]), r["suffix"])  # type: ignore[arg-type]
            final[i] = {**read, "confirmed": "error" not in read and _same(read["value"], r["value"])}
        return [i for i in indices if not final[i]["confirmed"]]

    wrong = await check(order)
    if wrong:
        for i in wrong:
            r = results[i]
            try:
                await _apply_setting(projector, deadline, str(r["command"]), str(r["value"]), r["suffix"])  # type: ignore[arg-type]
            except (AdcpConnectionError, AdcpTimeoutError, AuthenticationError, OSError):
                raise
            except (AdcpError, UnknownCommandError, CommandFormError, web.HTTPBadRequest) as err:
                r["error"] = err.text if isinstance(err, web.HTTPException) else str(err)
            r["action"] = "re-sent"
        wrong = await check(order)
        for i in order:
            if results[i]["action"] == "re-sent":
                results[i]["ok"] = i not in wrong
    warnings = []
    for i in wrong:
        r, read = results[i], final[i]
        actual = read.get("error") or read["value"]
        log.warning("preset %s: %s%s did not stick: expected %s, projector reports %s", name, r["command"],
                    f" --{r['suffix']}" if r["suffix"] else "", r["value"], actual)
        warnings.append({"command": r["command"], "suffix": r["suffix"], "expected": r["value"], "actual": actual})

    actions = [r["action"] for r in results]
    summary = ", ".join(f"{actions.count(a)} {a}" for a in ("set", "unchanged", "re-sent", "refused") if a in actions)
    run: dict[str, object] = {"summary": summary, "steps": results, "warnings": warnings}
    if warnings:
        run["note"] = ORDER_NOTE
    if verify:
        for i, r in enumerate(results):
            r["final"] = final[i] if last[(r["command"], r["suffix"])] == i else {"overridden": True}
        run["ok"] = all(
            r["ok"] and ("now" not in r or r["now"]["confirmed"])  # type: ignore[index]
            and (r["final"].get("overridden") or r["final"]["confirmed"])  # type: ignore[attr-defined,index]
            for r in results
        )
    else:
        run["ok"] = all(r["ok"] for r in results) and not warnings
    return run


async def apply_preset(request: web.Request) -> web.Response:
    """/preset/<name>[?wait=20][&force=1]: 200 if every setting ends up as the preset says."""
    return await _run_preset(request, verify=False)


async def verify_preset(request: web.Request) -> web.Response:
    """/preset/<name>/verify[?wait=20]: apply and read every setting back; always 200."""
    return await _run_preset(request, verify=True)


async def list_presets(request: web.Request) -> web.Response:
    return web.json_response({
        "ok": True,
        "presets": request.app[PRESETS],
        "editable": request.app[PRESETS_PATH] is not None,
        "last_preset": request.app[LAST_PRESET] or None,
    })


def _check_step(step: Step, caps: dict[str, dict[str, object]]) -> None:
    """Reject a step the API may not save; checked against /caps once it has been read."""
    name, value, suffix = step["command"], step["value"].lower(), step.get("suffix")
    if name not in PRESET_COMMANDS:
        raise web.HTTPBadRequest(text=f"{name} is not a picture or signal setting")
    command = get_command(name)
    if (suffix is None) != (not command.suffixes) or (suffix and suffix not in command.suffixes):
        raise web.HTTPBadRequest(text=f"{name}: suffix must be one of {list(command.suffixes)}")
    cap = caps.get(name)
    if cap is not None and suffix is not None:
        cap = {**cap, **(cap["by_suffix"].get(suffix) or {})}  # type: ignore[union-attr]
    if command.kind is CommandKind.SELECT:
        options = cap and cap.get("options")
        if not _IDENT.match(value) or (options and value not in options):
            raise web.HTTPBadRequest(text=f"{name}: {value!r} is not an option")
    elif command.kind is CommandKind.NUMBER:
        bounds = cap and cap.get("range")
        if not _INT.match(value) or (
            bounds and not bounds["min"] <= int(value) <= bounds["max"]  # type: ignore[index]
        ):
            raise web.HTTPBadRequest(text=f"{name}: {value!r} is out of range")
    else:
        raise web.HTTPBadRequest(text=f"{name} is {command.kind.value}, not settable")


def _write_json(path: str, data: object) -> None:
    """Replace the file atomically, keeping the previous version as <path>.bak."""
    target = Path(path)
    tmp = target.with_name(target.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    if target.exists():
        target.with_name(target.name + ".bak").write_bytes(target.read_bytes())
    os.replace(tmp, target)


async def _store_presets(app: web.Application, presets: Presets) -> None:
    path = app[PRESETS_PATH]
    if path is None:
        raise web.HTTPConflict(text="PRESETS_FILE is not set; edits would not survive a restart")
    try:
        await asyncio.to_thread(_write_json, path, presets)
    except OSError as err:
        log.error("saving presets to %s failed: %s", path, err)
        raise web.HTTPInternalServerError(text=f"could not save presets: {err.strerror}") from None
    app[PRESETS] = presets


async def save_preset(request: web.Request) -> web.Response:
    """PUT /presets/<name> with {"steps": [[command, value(, suffix)], ...]}."""
    name = _ident(request.match_info["name"])
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text="body must be JSON") from None
    steps = body.get("steps") if isinstance(body, dict) else None
    try:
        checked = _check_presets({name: steps})[name]
    except ValueError as err:
        raise web.HTTPBadRequest(text=str(err)) from None
    for step in checked:
        _check_step(step, request.app[CAPS])
    async with request.app[PRESETS_LOCK]:
        await _store_presets(request.app, {**request.app[PRESETS], name: checked})
    return _json(200, ok=True, preset=name, steps=checked)


async def delete_preset(request: web.Request) -> web.Response:
    name = _ident(request.match_info["name"])
    async with request.app[PRESETS_LOCK]:
        presets = dict(request.app[PRESETS])
        if presets.pop(name, None) is None:
            raise web.HTTPNotFound(text=f"no preset {name!r}")
        await _store_presets(request.app, presets)
    return _json(200, ok=True, deleted=name)


# -- active management ------------------------------------------------------------------
#
# A VW295ES reports the same `signal` for SDR and HDR, `hdr ?` is the setting rather than
# what was detected, and `hdr_auto` / `hdmi_signal_format` answer err_cmd. What does
# differ: the firmware greys out Gamma Correction (err_inactive) while it processes HDR.
# Color Space follows too (bt2020), but it is a per-mode user setting, so it is only a
# cross-check.


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


async def _query(projector: Projector, command: str) -> str:
    """Current value, or the projector's err_* reply."""
    try:
        return str(await projector.send(get_command(command).query()))
    except CommandError as err:
        return err.reply


def _classify(reading: dict[str, str]) -> str:
    # In standby or without a picture, picture settings are greyed out too, so only a
    # readable picture_mode and a real resolution make a greyed-out gamma mean HDR.
    if not _SIGNAL.match(reading["signal"]) or reading["picture_mode"].startswith("err_"):
        return "no_signal"
    gamma = reading["gamma_correction"]
    if gamma == "err_inactive":
        return "hdr"
    return "no_signal" if gamma.startswith("err_") else "sdr"


def _preset_mode(steps: list[Step] | None) -> str | None:
    """The picture mode a preset leaves the projector in, if it selects one."""
    modes = [s["value"] for s in steps or () if s["command"] == "picture_mode"]
    return modes[-1].lower() if modes else None


def _check_active(config: object) -> ActiveConfig:
    """Settings as {enabled, hdr_preset, sdr_preset, inputs, framerate}; the last two may be left out.

    inputs maps an input to its own {hdr_preset, sdr_preset}, where null means the default
    for that case. An input whose two fields are both null is dropped. framerate is
    {enabled, film, video}, the Motionflow value for each class of frame rate.
    """
    if (
        not isinstance(config, dict)
        or not ACTIVE_DEFAULT.keys() <= config.keys() <= {*ACTIVE_DEFAULT, "inputs", "framerate"}
    ):
        raise ValueError(
            'active settings: want {"enabled": ..., "hdr_preset": ..., "sdr_preset": ..., "inputs": {...},'
            ' "framerate": {...}}'
        )
    if not isinstance(config["enabled"], bool):
        raise ValueError("active settings: enabled must be true or false")
    for key in ("hdr_preset", "sdr_preset"):
        if not isinstance(config[key], str) or not _IDENT.match(config[key]):
            raise ValueError(f"active settings: {key} must be a preset name")
    inputs = config.get("inputs", {})
    if not isinstance(inputs, dict):
        raise ValueError("active settings: inputs must be an object of input -> presets")
    checked: dict[str, dict[str, str | None]] = {}
    for terminal, pair in inputs.items():
        if (
            not _IDENT.match(str(terminal))
            or not isinstance(pair, dict)
            or pair.keys() != {"hdr_preset", "sdr_preset"}
            or not all(v is None or (isinstance(v, str) and _IDENT.match(v)) for v in pair.values())
        ):
            raise ValueError(
                f'active settings: inputs.{terminal}: want {{"hdr_preset": ..., "sdr_preset": ...}},'
                " each a preset name or null"
            )
        if any(pair.values()):
            checked[str(terminal)] = dict(pair)
    framerate = config.get("framerate", FRAMERATE_DEFAULT)
    if (
        not isinstance(framerate, dict)
        or framerate.keys() != FRAMERATE_DEFAULT.keys()
        or not isinstance(framerate["enabled"], bool)
        or not all(isinstance(framerate[k], str) and _IDENT.match(framerate[k]) for k in ("film", "video"))
    ):
        raise ValueError('active settings: framerate: want {"enabled": true|false, "film": ..., "video": ...}')
    return {"enabled": config["enabled"], "hdr_preset": config["hdr_preset"], "sdr_preset": config["sdr_preset"],
            "inputs": checked, "framerate": dict(framerate)}


def _frame_rate(signal: str) -> tuple[str | None, str | None]:
    """The rate in a `signal` reply such as 3840x2160/24p, and its class: film (23.976 or 24) or video."""
    match = _RATE.search(signal)
    if not match:
        return None, None
    rate = float(match.group(1))
    return match.group(1) + match.group(2).lower(), "film" if 23 <= rate < 24.5 else "video"


def _migrate_active(config: object, presets: Presets) -> object:
    """Read settings saved when active management chose picture modes rather than presets."""
    if not isinstance(config, dict) or config.keys() != {"enabled", "hdr_mode", "sdr_mode"}:
        return config
    migrated: ActiveConfig = {"enabled": config["enabled"]}
    for state in ("hdr", "sdr"):
        matches = [name for name, steps in presets.items() if _preset_mode(steps) == config[f"{state}_mode"]]
        migrated[f"{state}_preset"] = matches[0] if len(matches) == 1 else ACTIVE_DEFAULT[f"{state}_preset"]
    log.info("active settings %s are in the old format; using %s until the next save", config, migrated)
    return migrated


class Active:
    """Background watcher that runs a preset when the picture changes between HDR and SDR."""

    def __init__(self, app: web.Application, config: ActiveConfig, path: str | None) -> None:
        self.app = app
        self.config = config
        self.path = path
        self.preset_lock = asyncio.Lock()
        self.preset_runs = 0
        self.save_lock = asyncio.Lock()
        self.wake = asyncio.Event()
        self.power: str | None = None
        self.reachable: bool | None = None
        self.reading: dict[str, str] | None = None
        self.state: str | None = None
        self.armed = False
        self.last_action: dict[str, object] | None = None
        self.last_skipped: dict[str, object] | None = None
        self._candidate: str | None = None
        self._seen = 0
        self._cooldown_until = 0.0
        self._mismatch = False
        self._input: str | None = None
        self.rate: str | None = None
        self.rate_class: str | None = None
        self.rate_armed = False
        self.rate_last_action: dict[str, object] | None = None
        self.rate_last_skipped: dict[str, object] | None = None
        self._rate_candidate: str | None = None
        self._rate_seen = 0
        self._rate_cooldown_until = 0.0
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self.run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    def rearm(self) -> None:
        """Judge the next settled reading afresh, e.g. after a preset changed the picture mode."""
        self.armed = self.rate_armed = True
        self._candidate, self._seen = None, 0
        self._rate_candidate, self._rate_seen = None, 0

    @property
    def framerate(self) -> dict[str, object]:
        return self.config["framerate"]  # type: ignore[return-value]

    @property
    def inputs(self) -> dict[str, dict[str, str | None]]:
        return self.config["inputs"]  # type: ignore[return-value]

    def input_options(self) -> list[str] | None:
        cap = self.app[CAPS].get("input")
        return (cap and cap.get("options")) or None  # type: ignore[return-value]

    def pair(self, terminal: str | None) -> dict[str, str]:
        """The presets in effect on an input: its own where set, the default pair otherwise."""
        own = self.inputs.get(terminal or "", {})
        return {state: str(own.get(f"{state}_preset") or self.config[f"{state}_preset"]) for state in ("hdr", "sdr")}

    def pair_modes(self, pair: dict[str, str]) -> dict[str, str | None]:
        return {state: _preset_mode(self.app[PRESETS].get(name)) for state, name in pair.items()}

    def pair_problems(self, terminal: str | None, states: tuple[str, ...] = ("hdr", "sdr")) -> list[str]:
        pair = self.pair(terminal)
        modes = self.pair_modes(pair)
        where = f" for {terminal}" if terminal in self.inputs else ""
        problems = []
        for state in states:
            if pair[state] not in self.app[PRESETS]:
                problems.append(f"The {state.upper()} preset {pair[state]}{where} no longer exists.")
            elif modes[state] is None:
                problems.append(f"The {state.upper()} preset {pair[state]}{where} does not set a picture mode.")
        if modes["hdr"] and modes["hdr"] == modes["sdr"]:
            problems.append(f"Both presets{where} select {modes['hdr']}, so there is nothing to switch.")
        return problems

    def problems(self) -> list[str]:
        problems = self.pair_problems(None)
        options = self.input_options()
        for terminal, own in self.inputs.items():
            # The default pair's own problems are reported once, above.
            problems += self.pair_problems(terminal, tuple(s for s in ("hdr", "sdr") if own[f"{s}_preset"]))
            if options and terminal not in options:
                problems.append(f"Presets are set for input {terminal}, which this projector does not have.")
        return problems

    def current_input(self) -> str | None:
        terminal = self.reading and self.reading["input"]
        return None if not terminal or terminal.startswith("err_") else terminal

    def snapshot(self) -> dict[str, object]:
        warnings = self.problems()
        if self._mismatch and self.reading:
            warnings.append(
                f"Color Space reads {self.reading['color_space']}, which does not match an "
                f"{'HDR' if self.state == 'hdr' else 'SDR'} picture; going by Gamma Correction."
            )
        mode = self.reading and self.reading["picture_mode"]
        terminal = self.current_input()
        pair = self.pair(terminal)
        return {
            "ok": True,
            **self.config,
            "preset_modes": self.pair_modes(self.pair(None)),
            "input": terminal,
            "effective": {
                "input": terminal, "hdr_preset": pair["hdr"], "sdr_preset": pair["sdr"],
                "preset_modes": self.pair_modes(pair),
            },
            "saved": self.path is not None,
            "state": self.state,
            "power": self.power,
            "reachable": self.reachable,
            "picture_mode": None if not mode or mode.startswith("err_") else mode,
            "checks": self.reading,
            "warnings": warnings,
            "last_action": self.last_action,
            "last_skipped": self.last_skipped,
            "rate": self.rate,
            "rate_class": self.rate_class,
            "motionflow": self.reading and self.reading["motionflow"],
            "rate_last_action": self.rate_last_action,
            "rate_last_skipped": self.rate_last_skipped,
        }

    async def update(self, config: ActiveConfig) -> None:
        async with self.save_lock:
            if self.path is not None:
                try:
                    await asyncio.to_thread(_write_json, self.path, config)
                except OSError as err:
                    log.error("saving active settings to %s failed: %s", self.path, err)
                    raise web.HTTPInternalServerError(text=f"could not save: {err.strerror}") from None
            if config["enabled"] != self.config["enabled"]:
                log.info("active management %s", "on" if config["enabled"] else "off")
            if config["framerate"] != self.config["framerate"]:
                log.info("frame-rate rules %s", config["framerate"])
            self.config = config
        if config["enabled"] or self.framerate["enabled"]:
            self.rearm()
            self.wake.set()

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        next_power, backoff = 0.0, POWER_EVERY
        while True:
            try:
                if loop.time() >= next_power:
                    await self._poll_power()
                    next_power, backoff = loop.time() + POWER_EVERY, POWER_EVERY
                if self.power == "on":
                    await self._detect()
            except (AdcpConnectionError, AdcpTimeoutError, OSError) as err:
                self._unreachable(err)
                next_power, backoff = loop.time() + backoff, min(backoff * 2, MAX_BACKOFF)
            except AdcpError as err:
                log.debug("active: check failed: %s", err)
            delay = DETECT_EVERY if self.power == "on" else next_power - loop.time()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(max(delay, 0.0)):
                    await self.wake.wait()
            if self.wake.is_set():
                self.wake.clear()
                next_power = 0.0

    async def _poll_power(self) -> None:
        power = str(await self.app[PROJECTOR].power_status())
        if self.reachable is False:
            log.info("active: projector reachable again")
        self.reachable = True
        if power != self.power:
            log.info("active: projector power %s", power)
            self.power = power
        if power != "on":
            self._settle_off()

    def _unreachable(self, err: Exception) -> None:
        if self.reachable is not False:
            if isinstance(err, AuthenticationError):
                log.error("active: ADCP authentication failed: %s", err)
            else:
                log.info("active: projector unreachable (%s); checking less often", err)
        self.reachable = False
        self.power = None
        self._settle_off()

    def _settle_off(self) -> None:
        self.reading = None
        self.rate = self.rate_class = None
        self._rate_candidate, self._rate_seen = None, 0
        self._mismatch = False
        self._candidate, self._seen = "off", SETTLE_READINGS
        if self.state != "off":
            self._change("off")

    def _change(self, state: str) -> None:
        log.info("active: picture %s (was %s)", state, self.state or "unknown")
        self.state = state
        self.armed = state in ("hdr", "sdr")

    async def _detect(self) -> None:
        if self.preset_lock.locked():
            return
        runs = self.preset_runs
        projector = self.app[PROJECTOR]
        reading = {
            name: await _query(projector, name)
            for name in ("signal", "input", "picture_mode", "gamma_correction", "color_space", "motionflow")
        }
        if self.preset_lock.locked() or runs != self.preset_runs:
            return  # a preset ran meanwhile; this reading may straddle its changes
        state = _classify(reading)
        self.reading = reading
        terminal = self.current_input()
        if terminal and terminal != self._input:
            if self._input:
                log.info("active: input %s (was %s)", terminal, self._input)
                self.rearm()
            self._input = terminal
        mismatch = (state == "hdr" and reading["color_space"] != "bt2020") or (
            state == "sdr" and reading["color_space"] == "bt2020"
        )
        if mismatch and not self._mismatch:
            log.warning("active: color_space %s disagrees with gamma_correction %s; going by gamma",
                        reading["color_space"], reading["gamma_correction"])
        self._mismatch = mismatch
        await self._judge_hdr(state, reading, terminal)
        await self._judge_rate(reading, terminal)

    async def _judge_hdr(self, state: str, reading: dict[str, str], terminal: str | None) -> None:
        if asyncio.get_running_loop().time() < self._cooldown_until:
            return
        if state != self._candidate:
            self._candidate, self._seen = state, 0
        self._seen += 1
        if self._seen < SETTLE_READINGS:
            return
        if state != self.state:
            self._change(state)
        if self.armed and state in ("hdr", "sdr"):
            self.armed = False
            if self.config["enabled"]:
                await self._switch(state, reading["picture_mode"], terminal)

    async def _judge_rate(self, reading: dict[str, str], terminal: str | None) -> None:
        self.rate, rate_class = _frame_rate(reading["signal"])
        if asyncio.get_running_loop().time() < self._rate_cooldown_until:
            return
        if rate_class != self._rate_candidate:
            self._rate_candidate, self._rate_seen = rate_class, 0
        self._rate_seen += 1
        if self._rate_seen < SETTLE_READINGS:
            return
        if rate_class != self.rate_class:
            log.info("active: frame rate %s (%s, was %s)", self.rate, rate_class, self.rate_class)
            self.rate_class = rate_class
            self.rate_armed = True
        if self.rate_armed and rate_class:
            self.rate_armed = False
            if self.framerate["enabled"]:
                await self._set_motionflow(rate_class, reading["picture_mode"], reading["motionflow"], terminal)

    async def _set_motionflow(self, rate_class: str, mode: str, motionflow: str, terminal: str | None) -> None:
        """Apply the frame-rate rule: Motionflow only, and only in a picture mode active management manages."""
        target = str(self.framerate[rate_class])
        if mode not in self.pair_modes(self.pair(terminal)).values():
            skip = f"{mode} is not one of the HDR detection presets' picture modes; left alone"
        elif motionflow == "err_inactive":
            skip = "Motionflow is greyed out in this picture mode"
        elif motionflow.startswith("err_"):
            skip = f"Motionflow could not be read ({motionflow})"
        elif motionflow == target:
            skip = f"Motionflow is already {target}"
        else:
            skip = None
        if skip:
            log.info("active: %s frame rate, picture mode %s: %s", rate_class, mode, skip)
            self.rate_last_skipped = {"time": _now(), "class": rate_class, "rate": self.rate, "reason": skip}
            return
        loop = asyncio.get_running_loop()
        async with self.preset_lock:
            try:
                await _apply_setting(self.app[PROJECTOR], loop.time() + SWITCH_WAIT, "motionflow", target, None)
                error = None
            except CommandError as err:
                error = str(err)
            finally:
                self._rate_cooldown_until = loop.time() + COOLDOWN
        self.rate_last_action = {"time": _now(), "class": rate_class, "rate": self.rate, "from": motionflow,
                                 "to": target, "ok": error is None, "error": error}
        log.info("active: %s frame rate %s: motionflow %s -> %s%s", rate_class, self.rate, motionflow, target,
                 f" failed: {error}" if error else "")
        if self.reading and not error:
            self.reading["motionflow"] = target

    async def _switch(self, state: str, mode: str, terminal: str | None) -> None:
        pair = self.pair(terminal)
        name = pair[state]
        modes = self.pair_modes(pair)
        reason = f"{state.upper()} picture" + (f" on {terminal}" if terminal in self.inputs else "")
        if problems := self.pair_problems(terminal):
            skip = problems[0]
        elif mode not in modes.values():
            skip = f"{mode} is not one of the two presets' picture modes; left alone"
        elif mode == modes[state]:
            skip = f"already in {mode}, the {name} preset's picture mode"
        else:
            skip = None
        if skip:
            log.info("active: %s, picture mode %s: %s", reason, mode, skip)
            self.last_skipped = {"time": _now(), "state": state, "mode": mode, "reason": skip}
            return
        loop = asyncio.get_running_loop()
        # Not rearm(): the cooldown, not a fresh check, follows the watcher's own preset run.
        async with self.preset_lock:
            self.preset_runs += 1
            try:
                run = await _run_steps(self.app[PROJECTOR], name, self.app[PRESETS][name], loop.time() + SWITCH_WAIT)
            finally:
                self._cooldown_until = loop.time() + COOLDOWN
        await _record_preset(self.app, name, "active management")
        failed = [str(r["command"]) for r in run["steps"] if not r["ok"]]  # type: ignore[attr-defined]
        self.last_action = {"time": _now(), "state": state, "input": terminal, "preset": name, "from": mode,
                            "to": modes[state],
                            "reason": reason, "ok": run["ok"], "failed": failed, "summary": run["summary"],
                            "warnings": run["warnings"]}
        log.info("active: %s: ran preset %s (picture mode %s -> %s): %s", reason, name, mode, modes[state],
                 run["summary"])
        if self.reading:
            self.reading["picture_mode"] = str(modes[state])
            # The preset may have set Motionflow; the frame-rate rule has the last word.
            self.reading["motionflow"] = await _query(self.app[PROJECTOR], "motionflow")
            if self.framerate["enabled"] and self.rate_class:
                self.rate_armed = False
                await self._set_motionflow(self.rate_class, str(modes[state]), self.reading["motionflow"], terminal)


ACTIVE: web.AppKey[Active] = web.AppKey("active", Active)


async def get_active(request: web.Request) -> web.Response:
    return web.json_response(request.app[ACTIVE].snapshot())


async def save_active(request: web.Request) -> web.Response:
    """PUT /active with {"enabled": bool, "hdr_preset": ..., "sdr_preset": ..., "inputs": {...}}."""
    active = request.app[ACTIVE]
    try:
        config = _check_active(await request.json())
    except ValueError as err:  # also a body that is not JSON
        raise web.HTTPBadRequest(text=str(err)) from None
    inputs: dict[str, dict[str, str | None]] = config["inputs"]  # type: ignore[assignment]
    options = active.input_options()
    names = [config["hdr_preset"], config["sdr_preset"], *(n for pair in inputs.values() for n in pair.values() if n)]
    for name in names:
        if name not in request.app[PRESETS]:
            raise web.HTTPBadRequest(text=f"no preset {name!r}")
    for terminal in inputs:
        if options and terminal not in options:
            raise web.HTTPBadRequest(text=f"this projector has no input {terminal!r}")
    framerate: dict[str, str] = config["framerate"]  # type: ignore[assignment]
    cap = request.app[CAPS].get("motionflow") or {}
    for key in ("film", "video"):
        if cap.get("options") and framerate[key] not in cap["options"]:  # type: ignore[operator]
            raise web.HTTPBadRequest(text=f"{framerate[key]!r} is not a Motionflow option on this projector")
    await active.update(config)
    return web.json_response(active.snapshot())


async def set_active(request: web.Request) -> web.Response:
    """/active/on, /active/off: for a remote button."""
    state = request.match_info["state"].lower()
    if state not in ("on", "off"):
        raise web.HTTPBadRequest(text="use on or off")
    active = request.app[ACTIVE]
    await active.update({**active.config, "enabled": state == "on"})
    return _json(200, ok=True, active=state, saved=active.path is not None, warnings=active.problems())


async def _start_active(app: web.Application) -> None:
    app[ACTIVE].start()


async def _stop_active(app: web.Application) -> None:
    await app[ACTIVE].stop()


async def ui_version(_: web.Request) -> web.Response:
    """Changes when ui.html is edited or the relay restarts, so open pages can reload."""
    digest = hashlib.sha256(await asyncio.to_thread(UI_FILE.read_bytes)).hexdigest()[:12]
    return _json(200, ok=True, version=f"{BOOT_ID}-{digest}")


async def ui(_: web.Request) -> web.Response:
    return web.FileResponse(UI_FILE, headers={"Cache-Control": "no-cache"})


async def generic_get(request: web.Request) -> web.Response:
    """/get/<command>[?suffix=...] returns the current value."""
    projector = request.app[PROJECTOR]
    name = _ident(request.match_info["command"])
    suffix = request.query.get("suffix")
    if suffix is not None:
        suffix = _ident(suffix)
    line = get_command(name).query(suffix)
    value = await _retry_inactive(request, lambda: projector.send(line))
    return _json(200, ok=True, command=name, value=value)


async def read_values(request: web.Request) -> web.Response:
    """/values?names=picture_mode,col_corr_hue:r,...: current values in one round trip for the UI.

    Only picture and signal settings; a greyed-out one (standby, no signal) reads as null.
    """
    projector = request.app[PROJECTOR]
    values: dict[str, object] = {}
    errors: dict[str, str] = {}
    for key in filter(None, request.query.get("names", "").split(",")[:200]):
        command, _, suffix = key.partition(":")
        command = _ident(command)
        if command not in PRESET_COMMANDS:
            raise web.HTTPBadRequest(text=f"{command} is not a picture or signal setting")
        result = await _read_back(projector, command, _ident(suffix) if suffix else None)
        values[key] = result["value"]
        if "error" in result:
            errors[key] = str(result["error"])
    return _json(200, ok=True, values=values, errors=errors)


async def capabilities(request: web.Request) -> web.Response:
    """/caps: what this unit supports (options and ranges); ~200 round trips on first call."""
    caps = (await request.app[PROJECTOR].capabilities()).to_dict()
    request.app[CAPS] = caps["commands"]
    preset_commands = sorted(n for n in caps["commands"] if n in PRESET_COMMANDS)
    return web.json_response({"ok": True, **caps, "preset_commands": preset_commands})


async def status(request: web.Request) -> web.Response:
    projector = request.app[PROJECTOR]
    power: PowerStatus = await projector.power_status()
    body: dict[str, object] = {"ok": True, "power": str(power)}
    # From active management's last settled reading: true, false, or null for off / no signal.
    body["hdr"] = {"hdr": True, "sdr": False}.get(request.app[ACTIVE].state or "")
    body["last_preset"] = request.app[LAST_PRESET] or None
    if power is PowerStatus.ON:
        try:
            body["input"] = await projector.get_input()
        except CommandInactiveError:
            body["input"] = None
    return web.json_response(body)


async def healthz(_: web.Request) -> web.Response:
    return web.json_response({"ok": True})


async def _close(app: web.Application) -> None:
    await app[PROJECTOR].close()


def _check_presets(presets: object) -> Presets:
    """Fail at startup, not at press time, on a malformed preset file."""
    if not isinstance(presets, dict):
        raise ValueError("presets must be a JSON object of name -> steps")
    checked: Presets = {}
    for name, steps in presets.items():
        if not _IDENT.match(str(name)) or not isinstance(steps, list) or not steps:
            raise ValueError(f"preset {name!r}: needs a simple name and a non-empty step list")
        checked[str(name)] = []
        for step in steps:
            if (
                not isinstance(step, dict)
                or not {"command", "value"} <= step.keys() <= STEP_KEYS
                or not all(isinstance(v, (str, int)) and not isinstance(v, bool) for v in step.values())
            ):
                raise ValueError(
                    f"preset {name!r}: step {step!r}: want {{\"command\": ..., \"value\": ...}}"
                    f" with an optional \"suffix\" and nothing else"
                )
            get_command(str(step["command"]))  # UnknownCommandError for a typo
            checked[str(name)].append({k: str(step[k]) for k in ("command", "value", "suffix") if k in step})
    return checked


def build_app(
    host: str,
    password: str,
    mac: str | None = None,
    token: str | None = None,
    port: int = 53595,
    presets: Presets | None = None,
    presets_path: str | None = None,
    auto_login: Networks = (),
    active: ActiveConfig | None = None,
    active_path: str | None = None,
    last_preset: dict[str, object] | None = None,
    last_preset_path: str | None = None,
) -> web.Application:
    if mac and not _MAC.match(mac):
        raise ValueError(f"invalid PROJECTOR_MAC: {mac!r}")
    app = web.Application(middlewares=[guard])
    # One long-lived Projector: pyadcp serialises commands and reconnects itself.
    app[PROJECTOR] = Projector(host, port, password)
    app[MAC] = mac
    app[TOKEN] = token
    app[AUTO_LOGIN] = auto_login
    if token and auto_login == OPEN_NETWORKS:
        log.warning("UI_AUTO_LOGIN is open: any browser that reaches /ui is signed in without the "
                    "token. Set UI_AUTO_LOGIN to your networks (e.g. 192.168.1.0/24) or off.")
    elif token and auto_login:
        log.info("UI auto sign-in for %s", ", ".join(map(str, auto_login)))
    app[PRESETS] = _check_presets(presets if presets is not None else DEFAULT_PRESETS)
    app[PRESETS_PATH] = presets_path
    app[PRESETS_LOCK] = asyncio.Lock()
    app[CAPS] = {}
    app[LAST_PRESET] = dict(last_preset or {})
    app[LAST_PRESET_PATH] = last_preset_path
    config = _migrate_active(active if active is not None else ACTIVE_DEFAULT, app[PRESETS])
    app[ACTIVE] = Active(app, _check_active(config), active_path)
    routes: list[tuple[str, Callable[[web.Request], Awaitable[web.Response]]]] = [
        ("/power/on", power_on),
        ("/power/off", power_off),
        ("/input/{terminal}", set_input),
        ("/picmode/{mode}", set_picmode),
        ("/key/{code}", send_key),
        ("/blank/{state}", set_blank),
        ("/set/{command}/{value}", generic_set),
        ("/get/{command}", generic_get),
        ("/values", read_values),
        ("/preset/{name}", apply_preset),
        ("/preset/{name}/verify", verify_preset),
        ("/presets", list_presets),
        ("/active", get_active),
        ("/active/{state}", set_active),
        ("/caps", capabilities),
        ("/status", status),
        ("/healthz", healthz),
    ]
    for path, handler in routes:
        app.router.add_route("GET", path, handler)
        app.router.add_route("POST", path, handler)
    # Edits are PUT/DELETE only, so a stray GET (or a remote button) never changes them.
    app.router.add_route("PUT", "/presets/{name}", save_preset)
    app.router.add_route("DELETE", "/presets/{name}", delete_preset)
    app.router.add_route("PUT", "/active", save_active)
    app.router.add_route("GET", "/ui", ui)
    app.router.add_route("GET", "/ui/session", ui_session)
    app.router.add_route("GET", "/ui/version", ui_version)
    app.router.add_route("POST", "/ui/login", ui_login)
    app.router.add_route("POST", "/ui/logout", ui_logout)
    app.on_startup.append(_start_active)
    app.on_cleanup.append(_stop_active)
    app.on_cleanup.append(_close)
    return app


def _load_presets(path: str | None) -> Presets | None:
    if not path:
        return None
    with open(path, encoding="utf-8") as fh:
        loaded: Presets = json.load(fh)
    return loaded


def _load_json(path: str | None) -> dict[str, object] | None:
    if not path or not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        loaded: dict[str, object] = json.load(fh)
    return loaded


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    presets_file = os.environ.get("PRESETS_FILE") or None
    active_file = os.environ.get("ACTIVE_FILE") or (
        str(Path(presets_file).with_name("active.json")) if presets_file else None
    )
    last_file = str(Path(presets_file).with_name("last_preset.json")) if presets_file else None
    app = build_app(
        os.environ["PROJECTOR_HOST"],
        os.environ.get("PROJECTOR_PASSWORD", "Projector"),
        os.environ.get("PROJECTOR_MAC") or None,
        os.environ.get("RELAY_TOKEN") or None,
        presets=_load_presets(presets_file),
        presets_path=presets_file,
        auto_login=parse_auto_login(os.environ.get("UI_AUTO_LOGIN")),
        active=_load_json(active_file),
        active_path=active_file,
        last_preset=_load_json(last_file),
        last_preset_path=last_file,
    )
    web.run_app(
        app,
        host=os.environ.get("RELAY_BIND", "0.0.0.0"),
        port=int(os.environ.get("RELAY_PORT", "8080")),
        access_log=None,
        print=None,
    )


if __name__ == "__main__":
    main()
