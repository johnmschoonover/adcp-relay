import asyncio

import pytest
from aiohttp.test_utils import TestClient, TestServer

import relay
from hdrfake import HdrFake

H = {"X-Token": "t0ken"}
PRESETS = {
    **relay.DEFAULT_PRESETS,
    "uhd": [{"command": "picture_mode", "value": "reference"}],
    "uhd_sdr": [{"command": "picture_mode", "value": "tv"}],
}
UHD = {"hdmi2": {"hdr_preset": "uhd", "sdr_preset": "uhd_sdr"}}


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(relay, "COOLDOWN", 0.3)
    monkeypatch.setattr(relay, "SWITCH_WAIT", 0.5)


@pytest.fixture
async def fake():
    f = HdrFake(password=None)
    await f.start()
    f.power_status = "on"
    yield f
    await f.stop()


@pytest.fixture
async def make(fake):
    clients = []

    async def build(inputs=None, caps=False, enabled=True):
        config = {**relay.ACTIVE_DEFAULT, "enabled": enabled, **({"inputs": inputs} if inputs is not None else {})}
        app = relay.build_app("127.0.0.1", "", token="t0ken", port=fake.port, presets=PRESETS, active=config)
        app.on_startup.remove(relay._start_active)
        if caps:
            app[relay.CAPS]["input"] = {"options": ["hdmi1", "hdmi2"]}
        client = TestClient(TestServer(app))
        await client.start_server()
        clients.append(client)
        active = app[relay.ACTIVE]
        active.power = "on"
        return client, active

    yield build
    for c in clients:
        await c.close()


def modes_set(fake):
    return [l.split('"')[1] for l in fake.received if l.startswith("picture_mode ") and " ?" not in l]


async def detect(active, n):
    for _ in range(n):
        await active._detect()


async def test_override_switches_with_the_inputs_pair(fake, make):
    fake.state.update(input="hdmi2", picture_mode="reference")
    client, active = await make(UHD)
    await detect(active, 3)
    assert modes_set(fake) == ["tv"] and active.last_action["preset"] == "uhd_sdr"
    assert active.last_action["input"] == "hdmi2" and active.last_action["reason"] == "SDR picture on hdmi2"
    body = await (await client.get("/active", headers=H)).json()
    assert body["input"] == "hdmi2" and body["inputs"] == UHD
    assert body["effective"] == {"input": "hdmi2", "hdr_preset": "uhd", "sdr_preset": "uhd_sdr",
                                 "preset_modes": {"hdr": "reference", "sdr": "tv"}}


async def test_unlisted_input_uses_default_pair(fake, make):
    fake.state.update(input="hdmi1", picture_mode="cinema_film1")
    client, active = await make(UHD)
    await detect(active, 3)
    assert modes_set(fake) == ["cinema_film2"] and active.last_action["preset"] == "sdr"
    body = await (await client.get("/active", headers=H)).json()
    assert body["effective"]["sdr_preset"] == "sdr" and body["effective"]["input"] == "hdmi1"


async def test_null_field_falls_back_per_case(fake, make):
    fake.state.update(input="hdmi2", picture_mode="reference")
    _, active = await make({"hdmi2": {"hdr_preset": "uhd", "sdr_preset": None}})
    await detect(active, 3)
    assert modes_set(fake) == ["cinema_film2"] and active.last_action["preset"] == "sdr"
    await asyncio.sleep(relay.COOLDOWN)
    fake.hdr = True
    await detect(active, 3)
    assert modes_set(fake) == ["cinema_film2", "reference"] and active.last_action["preset"] == "uhd"


async def test_guard_uses_the_effective_pair(fake, make):
    fake.state.update(input="hdmi2", picture_mode="cinema_film1")  # the default HDR mode, not hdmi2's
    _, active = await make(UHD)
    await detect(active, 3)
    assert modes_set(fake) == [] and "left alone" in active.last_skipped["reason"]


async def test_input_change_judges_afresh(fake, make):
    fake.state.update(input="hdmi1", picture_mode="cinema_film2")
    _, active = await make(UHD)
    await detect(active, 3)
    assert active.state == "sdr" and modes_set(fake) == [] and "already" in active.last_skipped["reason"]
    fake.state.update(input="hdmi2", picture_mode="reference")  # same SDR picture, other input
    await detect(active, 1)
    assert modes_set(fake) == []  # one reading is not settled
    await detect(active, 1)
    assert modes_set(fake) == ["tv"] and active.last_action["input"] == "hdmi2"
    await detect(active, 5)
    assert modes_set(fake) == ["tv"]


async def test_old_config_without_inputs(fake, make):
    client, active = await make(None)
    assert active.config["inputs"] == {}
    body = await (await client.get("/active", headers=H)).json()
    assert body["inputs"] == {} and body["warnings"] == []


async def test_per_input_warnings(fake, make):
    inputs = {"hdmi2": {"hdr_preset": "gone", "sdr_preset": None}, "hdmi9": {"hdr_preset": None, "sdr_preset": "uhd_sdr"}}
    client, active = await make(inputs, caps=True)
    body = await (await client.get("/active", headers=H)).json()
    assert body["warnings"] == [
        "The HDR preset gone for hdmi2 no longer exists.",
        "Presets are set for input hdmi9, which this projector does not have.",
    ]
    fake.state.update(input="hdmi2", picture_mode="cinema_film1")
    await detect(active, 3)
    assert modes_set(fake) == [] and active.last_skipped["reason"] == "The HDR preset gone for hdmi2 no longer exists."
    fake.state.update(input="hdmi1")
    await detect(active, 3)
    assert modes_set(fake) == ["cinema_film2"]  # hdmi2's problem does not block hdmi1


async def test_same_mode_warning_names_input(fake, make):
    client, _ = await make({"hdmi2": {"hdr_preset": "sdr", "sdr_preset": None}})
    body = await (await client.get("/active", headers=H)).json()
    assert body["warnings"] == ["Both presets for hdmi2 select cinema_film2, so there is nothing to switch."]


async def test_put_validation(fake, make):
    client, active = await make(None, caps=True)
    base = {"enabled": True, "hdr_preset": "hdr", "sdr_preset": "sdr"}
    for inputs in ([], {"hdmi2": "uhd"}, {"hdmi2": {"hdr_preset": "uhd"}}, {"HDMI 2": {"hdr_preset": "uhd", "sdr_preset": None}},
                   {"hdmi2": {"hdr_preset": 5, "sdr_preset": None}}, {"hdmi2": {"hdr_preset": "nope", "sdr_preset": None}},
                   {"hdmi7": {"hdr_preset": "uhd", "sdr_preset": None}}):
        r = await client.put("/active", headers=H, json={**base, "inputs": inputs})
        assert r.status == 400, inputs
    r = await client.put("/active", headers=H, json={**base, "inputs": {**UHD, "hdmi1": {"hdr_preset": None, "sdr_preset": None}}})
    body = await r.json()
    assert r.status == 200 and body["inputs"] == UHD  # an input with nothing set is dropped
    r = await client.put("/active", headers=H, json=base)
    assert r.status == 200 and (await r.json())["inputs"] == {}
    r = await client.get("/active/off", headers=H)
    assert r.status == 200 and active.config["inputs"] == {}
