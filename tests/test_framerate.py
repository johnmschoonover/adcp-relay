import asyncio

import pytest
from aiohttp.test_utils import TestClient, TestServer

import relay
from hdrfake import HdrFake

H = {"X-Token": "t0ken"}
ON = {"enabled": True, "film": "true_cinema", "video": "smooth_low"}
FILM, VIDEO = "3840x2160/24p", "3840x2160/60p"


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(relay, "COOLDOWN", 0.3)
    monkeypatch.setattr(relay, "SWITCH_WAIT", 0.5)


@pytest.fixture
async def fake():
    f = HdrFake(password=None)
    await f.start()
    f.power_status = "on"
    f.state.update(picture_mode="cinema_film1", motionflow="smooth_high")
    yield f
    await f.stop()


@pytest.fixture
async def make(fake):
    clients = []

    async def build(framerate=ON, enabled=False, presets=None, caps=None, **extra):
        config = {**relay.ACTIVE_DEFAULT, "enabled": enabled, **extra}
        if framerate is not None:
            config["framerate"] = framerate
        app = relay.build_app("127.0.0.1", "", token="t0ken", port=fake.port, presets=presets, active=config)
        app.on_startup.remove(relay._start_active)
        app[relay.CAPS].update(caps or {})
        client = TestClient(TestServer(app))
        await client.start_server()
        clients.append(client)
        active = app[relay.ACTIVE]
        active.power = "on"
        return client, active

    yield build
    for c in clients:
        await c.close()


def mf_sets(fake):
    return [l.split('"')[1] for l in fake.received if l.startswith("motionflow ") and " ?" not in l]


async def detect(active, n):
    for _ in range(n):
        await active._detect()


def test_parse():
    assert relay._frame_rate("3840x2160/24p") == ("24p", "film")
    assert relay._frame_rate("3840x2160/23.98p") == ("23.98p", "film")
    assert relay._frame_rate("1920x1080/23.976P") == ("23.976p", "film")
    assert relay._frame_rate("3840x2160/60p") == ("60p", "video")
    assert relay._frame_rate("1920x1080/60i") == ("60i", "video")
    assert relay._frame_rate("1920x1080/50i") == ("50i", "video")
    assert relay._frame_rate("3840x2160/120p") == ("120p", "video")
    assert relay._frame_rate("Invalid") == (None, None)
    assert relay._frame_rate("err_inactive") == (None, None)


async def test_film_then_video(fake, make):
    fake.signal = FILM
    client, active = await make()  # HDR detection off: the rule works on its own
    await detect(active, 2)
    assert mf_sets(fake) == ["true_cinema"] and active.rate_last_action["to"] == "true_cinema"
    await asyncio.sleep(relay.COOLDOWN)
    fake.signal = VIDEO
    await detect(active, 2)
    assert mf_sets(fake) == ["true_cinema", "smooth_low"]
    body = await (await client.get("/active", headers=H)).json()
    assert body["rate"] == "60p" and body["rate_class"] == "video" and body["motionflow"] == "smooth_low"
    assert body["rate_last_action"]["class"] == "video" and body["rate_last_action"]["from"] == "true_cinema"
    assert body["framerate"] == ON
    await detect(active, 5)
    assert len(mf_sets(fake)) == 2


async def test_settle_and_cooldown(fake, make):
    fake.signal = FILM
    _, active = await make()
    await detect(active, 1)
    assert mf_sets(fake) == []
    await detect(active, 1)
    assert mf_sets(fake) == ["true_cinema"]
    fake.signal = VIDEO
    await detect(active, 4)  # inside the cooldown
    assert mf_sets(fake) == ["true_cinema"]
    await asyncio.sleep(relay.COOLDOWN)
    fake.signal = FILM
    await detect(active, 1)
    fake.signal = VIDEO
    await detect(active, 1)
    fake.signal = FILM
    await detect(active, 3)
    assert mf_sets(fake) == ["true_cinema"]  # never two identical video readings in a row


async def test_disabled_does_nothing(fake, make):
    fake.signal = FILM
    _, active = await make(framerate=None)
    await detect(active, 3)
    assert mf_sets(fake) == [] and active.rate_class == "film"


async def test_guard_leaves_game_alone(fake, make):
    fake.signal = FILM
    fake.state["picture_mode"] = "game"
    _, active = await make()
    await detect(active, 3)
    assert mf_sets(fake) == [] and "left alone" in active.rate_last_skipped["reason"]


async def test_greyed_out_and_already_set(fake, make):
    fake.signal = FILM
    fake.reply_overrides["motionflow ?"] = "err_inactive"
    _, active = await make()
    await detect(active, 3)
    assert mf_sets(fake) == [] and "greyed out" in active.rate_last_skipped["reason"]
    fake.reply_overrides.clear()
    fake.state["motionflow"] = "smooth_low"
    fake.signal = VIDEO
    await detect(active, 3)
    assert mf_sets(fake) == [] and active.rate_last_skipped["reason"] == "Motionflow is already smooth_low"


async def test_rejudged_after_preset_run(fake, make):
    fake.signal = FILM
    presets = {**relay.DEFAULT_PRESETS, "smooth": [{"command": "picture_mode", "value": "cinema_film1"},
                                                    {"command": "motionflow", "value": "smooth_high"}]}
    client, active = await make(presets=presets)
    await detect(active, 2)
    await asyncio.sleep(relay.COOLDOWN)
    assert mf_sets(fake) == ["true_cinema"]
    assert (await client.get("/preset/smooth", headers=H)).status == 200
    assert mf_sets(fake) == ["true_cinema", "smooth_high"]
    await detect(active, 1)
    assert len(mf_sets(fake)) == 2
    await detect(active, 1)
    assert mf_sets(fake) == ["true_cinema", "smooth_high", "true_cinema"]


async def test_rule_wins_after_hdr_switch(fake, make):
    presets = {**relay.DEFAULT_PRESETS, "sdr": [{"command": "picture_mode", "value": "cinema_film2"},
                                                 {"command": "motionflow", "value": "smooth_high"}]}
    fake.signal = FILM
    fake.state["motionflow"] = "true_cinema"
    _, active = await make(presets=presets, enabled=True)
    await detect(active, 2)  # SDR and film settle together: the sdr preset runs, then the rule
    assert fake.state["picture_mode"] == "cinema_film2" and mf_sets(fake) == ["smooth_high", "true_cinema"]
    assert fake.state["motionflow"] == "true_cinema"
    # once the frame rate has settled, a later HDR switch applies the rule straight after the preset
    await asyncio.sleep(relay.COOLDOWN)
    active.app[relay.PRESETS]["hdr"] = [{"command": "picture_mode", "value": "cinema_film1"}, {"command": "motionflow", "value": "off"}]
    fake.hdr = True
    await detect(active, 2)
    assert fake.state["picture_mode"] == "cinema_film1"
    assert mf_sets(fake)[-2:] == ["off", "true_cinema"] and fake.state["motionflow"] == "true_cinema"
    i_preset = fake.received.index('motionflow "off"')
    assert fake.received.index('motionflow "true_cinema"', i_preset) > i_preset


async def test_input_change_rejudges(fake, make):
    fake.signal = FILM
    _, active = await make()
    await detect(active, 2)
    await asyncio.sleep(relay.COOLDOWN)
    assert mf_sets(fake) == ["true_cinema"]
    fake.state.update(input="hdmi2", motionflow="smooth_high")
    await detect(active, 1)
    assert len(mf_sets(fake)) == 1
    await detect(active, 1)
    assert mf_sets(fake) == ["true_cinema", "true_cinema"]


async def test_old_config_and_put_validation(fake, make):
    client, active = await make(framerate=None, caps={"motionflow": {"options": ["off", "smooth_high", "smooth_low", "true_cinema"]}})
    assert active.framerate == relay.FRAMERATE_DEFAULT
    body = await (await client.get("/active", headers=H)).json()
    assert body["framerate"] == {"enabled": False, "film": "true_cinema", "video": "smooth_low"}
    base = {k: body[k] for k in ("enabled", "hdr_preset", "sdr_preset", "inputs")}
    for bad in ([], {"enabled": True}, {"enabled": "yes", "film": "off", "video": "off"},
                {"enabled": True, "film": "Off Now", "video": "off"}, {"enabled": True, "film": "warp", "video": "off"},
                {"enabled": True, "film": "off", "video": "off", "extra": 1}):
        assert (await client.put("/active", headers=H, json={**base, "framerate": bad})).status == 400, bad
    r = await client.put("/active", headers=H, json={**base, "framerate": {"enabled": True, "film": "off", "video": "smooth_high"}})
    assert r.status == 200 and (await r.json())["framerate"]["film"] == "off"
    r = await client.put("/active", headers=H, json=base)  # left out: back to the defaults
    assert (await r.json())["framerate"] == relay.FRAMERATE_DEFAULT
