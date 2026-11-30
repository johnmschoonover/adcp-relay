import asyncio
import json
import logging
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

import relay
from hdrfake import HdrFake

TOKEN = "t0ken"
H = {"X-Token": TOKEN}


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(relay, "POWER_EVERY", 0.2)
    monkeypatch.setattr(relay, "DETECT_EVERY", 0.05)
    monkeypatch.setattr(relay, "MAX_BACKOFF", 0.4)
    monkeypatch.setattr(relay, "COOLDOWN", 0.3)
    monkeypatch.setattr(relay, "SWITCH_WAIT", 0.5)


@pytest.fixture
async def fake():
    f = HdrFake(password=None)
    await f.start()
    f.power_status = "on"
    yield f
    await f.stop()


def sets(fake, command="picture_mode"):
    return [l for l in fake.received if l.startswith(command + " ") and " ?" not in l]


async def make(fake, *, run_loop=False, enabled=True, active_path=None, active=..., presets=None, **cfg):
    config = {**relay.ACTIVE_DEFAULT, "enabled": enabled, **cfg} if active is ... else active
    app = relay.build_app("127.0.0.1", "", token=TOKEN, port=fake.port, presets=presets,
                          active=config, active_path=active_path)
    if not run_loop:
        app.on_startup.remove(relay._start_active)
    client = TestClient(TestServer(app))
    await client.start_server()
    active = app[relay.ACTIVE]
    if not run_loop:
        active.power = "on"
    return client, active


async def detect(active, n=1):
    for _ in range(n):
        await active._detect()


async def until(cond, timeout=3.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not cond():
        assert loop.time() < end, "timed out"
        await asyncio.sleep(0.02)


def test_defaults():
    assert list(relay.DEFAULT_PRESETS) == ["hdr", "sdr", "game"]
    assert relay.ACTIVE_DEFAULT == {"enabled": False, "hdr_preset": "hdr", "sdr_preset": "sdr"}
    here = json.loads((Path(__file__).parents[1] / "presets.json").read_text())
    assert here == relay.DEFAULT_PRESETS


async def test_sdr_to_hdr_and_back_run_preset_once_each(fake):
    fake.state["picture_mode"] = "cinema_film1"
    fake.state["hdr"] = "off"
    client, active = await make(fake)
    try:
        await detect(active, 4)
        assert active.state == "sdr"
        assert sets(fake) == ['picture_mode "cinema_film2"']
        assert sets(fake, "input_lag_red") == ['input_lag_red "off"'] and sets(fake, "hdr") == ['hdr "auto"']
        la = active.last_action
        assert la["preset"] == "sdr" and la["from"] == "cinema_film1" and la["to"] == "cinema_film2" and la["ok"]
        await asyncio.sleep(relay.COOLDOWN)
        fake.hdr = True
        await detect(active, 4)
        assert active.state == "hdr" and active.last_action["preset"] == "hdr"
        assert sets(fake) == ['picture_mode "cinema_film2"', 'picture_mode "cinema_film1"']
        await asyncio.sleep(relay.COOLDOWN)
        fake.hdr = False
        await detect(active, 5)
        assert len(sets(fake)) == 3 and sets(fake)[-1] == 'picture_mode "cinema_film2"'
    finally:
        await client.close()


async def test_own_preset_run_does_not_rearm(fake):
    fake.state["picture_mode"] = "cinema_film1"
    client, active = await make(fake)
    try:
        await detect(active, 2)
        assert len(sets(fake)) == 1 and not active.armed
        await asyncio.sleep(relay.COOLDOWN)
        await detect(active, 10)
        assert len(sets(fake)) == 1 and active.last_skipped is None
    finally:
        await client.close()


async def test_debounce_needs_two_identical_readings(fake):
    fake.state["picture_mode"] = "cinema_film2"
    client, active = await make(fake)
    try:
        await detect(active, 2)
        assert active.state == "sdr" and sets(fake) == []
        for _ in range(3):
            fake.hdr = True
            await detect(active)
            fake.hdr = False
            await detect(active)
        assert active.state == "sdr" and sets(fake) == []
        fake.hdr = True
        await detect(active)
        assert sets(fake) == []
        await detect(active)
        assert sets(fake) == ['picture_mode "cinema_film1"']
    finally:
        await client.close()


async def test_already_in_target_mode_skips(fake):
    fake.state["picture_mode"] = "cinema_film2"
    client, active = await make(fake)
    try:
        await detect(active, 3)
        assert active.state == "sdr" and fake.sets("input_lag_red") == [] and sets(fake) == []
        assert "already in cinema_film2" in active.last_skipped["reason"]
    finally:
        await client.close()


async def test_guard_leaves_game_alone(fake):
    fake.state["picture_mode"] = "game"
    client, active = await make(fake)
    try:
        await detect(active, 3)
        fake.hdr = True
        await detect(active, 3)
        assert active.state == "hdr" and sets(fake) == [] and sets(fake, "input_lag_red") == []
        assert "left alone" in active.last_skipped["reason"]
    finally:
        await client.close()


async def test_disabled_takes_no_action_and_enabling_acts_on_current_state(fake):
    fake.state["picture_mode"] = "cinema_film1"
    client, active = await make(fake, enabled=False)
    try:
        await detect(active, 3)
        fake.hdr = True
        await detect(active, 3)
        fake.hdr = False
        await detect(active, 3)
        assert active.state == "sdr" and sets(fake) == []
        r = await client.get("/active/on", headers=H)
        assert r.status == 200 and (await r.json())["active"] == "on"
        await detect(active, 2)
        assert sets(fake) == ['picture_mode "cinema_film2"']
        r = await client.post("/active/off", headers=H)
        assert (await r.json())["active"] == "off" and not active.config["enabled"]
    finally:
        await client.close()


async def test_skips_while_preset_runs(fake):
    fake.state["picture_mode"] = "cinema_film1"
    client, active = await make(fake)
    try:
        async with active.preset_lock:
            before = len(fake.received)
            await detect(active, 3)
            assert len(fake.received) == before and active.state is None
        fake.reply_delay["gamma_correction ?"] = 0.3
        task = asyncio.create_task(detect(active))
        await asyncio.sleep(0.1)
        r = await client.post("/preset/game", headers=H)
        assert r.status == 200
        await task
        assert active.reading is None and active.state is None
    finally:
        await client.close()


async def test_remote_preset_run_rearms(fake):
    fake.state["picture_mode"] = "cinema_film2"
    client, active = await make(fake)
    try:
        await detect(active, 3)
        assert active.state == "sdr" and sets(fake) == []
        r = await client.get("/preset/hdr", headers=H)  # the user's HDR preset while SDR plays
        assert r.status == 200 and sets(fake) == ['picture_mode "cinema_film1"']
        await detect(active)
        assert len(sets(fake)) == 1
        await detect(active)
        assert sets(fake)[-1] == 'picture_mode "cinema_film2"' and active.last_action["preset"] == "sdr"
    finally:
        await client.close()


async def test_cooldown_ignores_readings(fake):
    fake.state["picture_mode"] = "cinema_film1"
    client, active = await make(fake)
    try:
        await detect(active, 2)
        assert len(sets(fake)) == 1
        fake.hdr = True
        await detect(active, 4)
        assert len(sets(fake)) == 1 and active.state == "sdr"
        await asyncio.sleep(relay.COOLDOWN)
        await detect(active, 2)
        assert sets(fake)[-1] == 'picture_mode "cinema_film1"'
    finally:
        await client.close()


async def test_no_signal_is_never_acted_on(fake):
    fake.state["picture_mode"] = "cinema_film2"
    client, active = await make(fake)
    try:
        fake.hdr = True
        fake.signal = "Invalid"
        await detect(active, 3)
        assert active.state == "no_signal"
        fake.signal = "3840x2160/60p"
        fake.reply_overrides["gamma_correction ?"] = "err_internal1"
        await detect(active, 3)
        assert active.state == "no_signal"
        fake.reply_overrides["picture_mode ?"] = "err_inactive"
        fake.reply_overrides.pop("gamma_correction ?")
        await detect(active, 3)
        assert active.state == "no_signal" and sets(fake) == []
    finally:
        await client.close()


async def test_color_space_mismatch_warns_but_does_not_decide(fake, caplog):
    fake.state["picture_mode"] = "cinema_film2"
    fake.hdr_color_space = "bt709"
    client, active = await make(fake)
    try:
        with caplog.at_level(logging.WARNING, "adcp-relay"):
            fake.hdr = True
            await detect(active, 5)
        assert active.state == "hdr" and sets(fake) == ['picture_mode "cinema_film1"']
        assert sum("disagrees" in r.message for r in caplog.records) == 1
        body = await (await client.get("/active", headers=H)).json()
        assert any("Color Space reads bt709" in w for w in body["warnings"])
        assert body["checks"]["gamma_correction"] == "err_inactive"
    finally:
        await client.close()


@pytest.mark.parametrize("change, expect", [
    ("delete", "The SDR preset sdr no longer exists."),
    ("no_mode", "The SDR preset sdr does not set a picture mode."),
    ("same_mode", "Both presets select cinema_film1, so there is nothing to switch."),
])
async def test_warnings_block_action(fake, change, expect):
    fake.state["picture_mode"] = "cinema_film1"
    client, active = await make(fake)
    try:
        steps = {"no_mode": [{"command": "hdr", "value": "auto"}],
                 "same_mode": [{"command": "picture_mode", "value": "cinema_film1"}]}
        if change == "delete":
            r = await client.delete("/presets/sdr", headers=H)
            assert r.status == 409  # no PRESETS_FILE here; drop it in memory instead
            active.app[relay.PRESETS].pop("sdr")
        else:
            active.app[relay.PRESETS]["sdr"] = steps[change]
        await detect(active, 3)
        assert active.state == "sdr" and sets(fake) == [] and sets(fake, "hdr") == []
        body = await (await client.get("/active", headers=H)).json()
        assert body["warnings"] == [expect]
        assert active.last_skipped["reason"] == expect
    finally:
        await client.close()


async def test_put_validation_and_token(fake):
    client, active = await make(fake)
    try:
        assert (await client.get("/active")).status == 401
        assert (await client.put("/active", json=relay.ACTIVE_DEFAULT)).status == 401
        assert (await client.get("/active/on")).status == 401
        for bad in ({"enabled": "yes", "hdr_preset": "hdr", "sdr_preset": "sdr"}, {"enabled": True}, [1],
                    {"enabled": True, "hdr_preset": "A B", "sdr_preset": "sdr"},
                    {"enabled": True, "hdr_mode": "cinema_film1", "sdr_mode": "cinema_film2"},
                    {"enabled": True, "hdr_preset": "nope", "sdr_preset": "sdr"}):
            assert (await client.put("/active", headers=H, json=bad)).status == 400, bad
        assert (await client.put("/active", headers=H, data="not json")).status == 400
        assert (await client.get("/active/maybe", headers=H)).status == 400
        r = await client.put("/active", headers=H, json={"enabled": True, "hdr_preset": "game", "sdr_preset": "sdr"})
        body = await r.json()
        assert r.status == 200 and body["saved"] is False and body["hdr_preset"] == "game"
        assert body["preset_modes"] == {"hdr": "game", "sdr": "cinema_film2"}
    finally:
        await client.close()


async def test_config_persists_across_restart(fake, tmp_path):
    path = str(tmp_path / "active.json")
    client, _ = await make(fake, active=relay._load_json(path), active_path=path)
    try:
        body = await (await client.get("/active", headers=H)).json()
        assert body["enabled"] is False and body["hdr_preset"] == "hdr" and body["saved"] is True
        r = await client.put("/active", headers=H, json={"enabled": True, "hdr_preset": "game", "sdr_preset": "sdr"})
        assert r.status == 200
    finally:
        await client.close()
    assert json.load(open(path)) == {"enabled": True, "hdr_preset": "game", "sdr_preset": "sdr", "inputs": {}, "framerate": relay.FRAMERATE_DEFAULT}
    client, active = await make(fake, active=relay._load_json(path), active_path=path)
    try:
        assert active.config == {"enabled": True, "hdr_preset": "game", "sdr_preset": "sdr", "inputs": {}, "framerate": relay.FRAMERATE_DEFAULT}
        await client.get("/active/off", headers=H)
    finally:
        await client.close()
    assert json.load(open(path))["enabled"] is False
    (tmp_path / "bad.json").write_text('{"enabled": true}')
    with pytest.raises(ValueError):
        relay.build_app("127.0.0.1", "", active=relay._load_json(str(tmp_path / "bad.json")))


OLD = {"enabled": True, "hdr_mode": "cinema_film1", "sdr_mode": "cinema_film2"}


async def test_migrates_old_format_without_rewriting(fake, tmp_path, caplog):
    path = tmp_path / "active.json"
    path.write_text(json.dumps(OLD))
    live = {"hdr": relay.DEFAULT_PRESETS["hdr"], "sdr": relay.DEFAULT_PRESETS["sdr"],
            "game": relay.DEFAULT_PRESETS["game"]}
    with caplog.at_level(logging.INFO, "adcp-relay"):
        client, active = await make(fake, presets=live, active=relay._load_json(str(path)), active_path=str(path))
    try:
        assert active.config == {"enabled": True, "hdr_preset": "hdr", "sdr_preset": "sdr", "inputs": {}, "framerate": relay.FRAMERATE_DEFAULT}
        assert any("old format" in r.message for r in caplog.records)
        assert json.loads(path.read_text()) == OLD
        await client.get("/active/on", headers=H)
        assert json.loads(path.read_text()) == {"enabled": True, "hdr_preset": "hdr", "sdr_preset": "sdr", "inputs": {}, "framerate": relay.FRAMERATE_DEFAULT}
    finally:
        await client.close()


def test_migration_picks_unique_match_or_default():
    def preset(mode):
        return [{"command": "picture_mode", "value": mode}]
    presets = {"film_a": preset("cinema_film1"), "film_b": preset("cinema_film2"), "film_c": preset("cinema_film2")}
    migrated = relay._migrate_active({**OLD, "enabled": False}, presets)
    assert migrated == {"enabled": False, "hdr_preset": "film_a", "sdr_preset": "sdr"}  # two cinema_film2 presets
    assert relay._migrate_active({**OLD}, {})["hdr_preset"] == "hdr"


async def test_background_loop_power_off_idles_and_power_on_acts(fake):
    fake.state["picture_mode"] = "cinema_film1"
    fake.power_status = "standby"
    client, active = await make(fake, run_loop=True)
    try:
        await asyncio.sleep(0.6)
        assert active.state == "off"
        assert set(fake.received) == {"power_status ?"} and len(fake.received) <= 5
        fake.power_status = "on"
        assert (await (await client.get("/status", headers=H)).json())["hdr"] is None
        await until(lambda: sets(fake) == ['picture_mode "cinema_film2"'])
        assert (await (await client.get("/status", headers=H)).json())["hdr"] is False
        await asyncio.sleep(relay.COOLDOWN)
        fake.hdr = True
        await until(lambda: len(sets(fake)) == 2)
        assert (await (await client.get("/status", headers=H)).json())["hdr"] is True
        await asyncio.sleep(0.8)
        assert len(sets(fake)) == 2
    finally:
        await client.close()
    assert active._task.done()


async def test_unreachable_backs_off_and_logs_once(caplog):
    f = HdrFake(password=None)
    await f.start()
    port = f.port
    await f.stop()
    app = relay.build_app("127.0.0.1", "", port=port, active={**relay.ACTIVE_DEFAULT, "enabled": True})
    client = TestClient(TestServer(app))
    with caplog.at_level(logging.INFO, "adcp-relay"):
        await client.start_server()
        await asyncio.sleep(1.5)
        await client.close()
    msgs = [r.message for r in caplog.records if r.name == "adcp-relay" and "active" in r.message]
    assert sum("unreachable" in m for m in msgs) == 1, msgs
    assert app[relay.ACTIVE].state == "off" and app[relay.ACTIVE].reachable is False
