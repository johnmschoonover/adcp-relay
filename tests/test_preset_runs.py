import pytest
from aiohttp.test_utils import TestClient, TestServer

import relay
from hdrfake import HdrFake

H = {"X-Token": "t0ken"}


@pytest.fixture
async def fake():
    f = HdrFake(password=None)
    await f.start()
    f.power_status = "on"
    yield f
    await f.stop()


@pytest.fixture
async def client_for(fake):
    clients = []

    async def make(presets):
        app = relay.build_app("127.0.0.1", "", token="t0ken", port=fake.port, presets=presets)
        app.on_startup.remove(relay._start_active)
        client = TestClient(TestServer(app))
        await client.start_server()
        clients.append(client)
        return client

    yield make
    for c in clients:
        await c.close()


def step(command, value, suffix=None):
    return {"command": command, "value": value, **({"suffix": suffix} if suffix else {})}


def sets(fake, command):
    return [l for l in fake.received if l.startswith(command + " ") and " ?" not in l]


async def test_unchanged_skipped_changed_set(fake, client_for):
    fake.state["contrast"] = 50
    fake.state["brightness"] = 10
    client = await client_for({"p": [step("contrast", "50"), step("brightness", "20")]})
    body = await (await client.get("/preset/p", headers=H)).json()
    assert body["ok"] and body["summary"] == "1 set, 1 unchanged" and body["warnings"] == []
    assert [(s["command"], s["action"], s.get("skipped")) for s in body["steps"]] == [
        ("contrast", "unchanged", "unchanged"), ("brightness", "set", None)]
    assert sets(fake, "contrast") == [] and sets(fake, "brightness") == ["brightness 20"]


async def test_reads_after_picture_mode_change(fake, client_for):
    fake.per_mode = {"contrast"}
    fake.state["picture_mode"] = "cinema_film2"
    fake.state["contrast"] = 70  # cinema_film2's contrast; cinema_film1 holds 0
    client = await client_for({"p": [step("picture_mode", "cinema_film1"), step("contrast", "70")]})
    body = await (await client.get("/preset/p", headers=H)).json()
    assert body["ok"] and body["summary"] == "2 set"
    assert sets(fake, "contrast") == ["contrast 70"]  # 70 in the old mode did not count
    i_mode = fake.received.index('picture_mode "cinema_film1"')
    assert fake.received.index("contrast ?") > i_mode


async def test_game_off_on_ordering_twice(fake, client_for):
    lag_blocks = {"motionflow", "real_cre"}

    orig = fake._reply

    def reply(line):  # the projector refuses Motionflow and Reality Creation while lag reduction is on
        if line.split(" ")[0] in lag_blocks and " ?" not in line and fake.state["input_lag_red"] == "on":
            return "err_inactive"
        return orig(line)

    fake._reply = reply
    fake.state.update(motionflow="smooth_high", real_cre="on", input_lag_red="on")
    client = await client_for({"game": relay.DEFAULT_PRESETS["game"]})
    for press in range(2):
        body = await (await client.get("/preset/game", headers=H)).json()
        assert body["ok"] and body["warnings"] == [], body
        assert fake.state["input_lag_red"] == "on" and fake.state["motionflow"] == "off"
        assert fake.state["real_cre"] == "off" and fake.state["picture_mode"] == "game"
    # second press: off then on again, everything else already right
    assert body["summary"] == "2 set, 6 unchanged"


async def test_revert_resent_once_then_sticks(fake, client_for):
    reverted = []

    def revert(name, line):  # setting hdr knocks contrast back to 0, the first time only
        if name == "hdr" and not reverted:
            reverted.append(1)
            fake.state["contrast"] = 0

    fake.after_set.append(revert)
    fake.state["hdr"] = "off"
    client = await client_for({"p": [step("contrast", "40"), step("hdr", "auto")]})
    body = await (await client.get("/preset/p", headers=H)).json()
    assert body["ok"] and body["summary"] == "1 set, 1 re-sent" and body["warnings"] == []
    assert sets(fake, "contrast") == ["contrast 40", "contrast 40"]
    assert [s["action"] for s in body["steps"]] == ["re-sent", "set"]


async def test_revert_that_never_sticks_warns(fake, client_for, caplog):
    fake.ignore_sets = {"contrast"}
    fake.state["contrast"] = 5
    client = await client_for({"p": [step("contrast", "40"), step("brightness", "30")]})
    r = await client.get("/preset/p", headers=H)
    body = await r.json()
    assert r.status == 502 and not body["ok"]
    assert sets(fake, "contrast") == ["contrast 40", "contrast 40"]  # exactly one re-send
    assert body["warnings"] == [{"command": "contrast", "suffix": None, "expected": 40, "actual": 5}]
    assert "order of steps may matter" in body["note"]
    assert any("did not stick" in r.message and r.levelname == "WARNING" for r in caplog.records)
    v = await (await client.get("/preset/p/verify", headers=H)).json()
    assert v["verified"] and not v["ok"] and v["warnings"][0]["command"] == "contrast"
    assert v["steps"][0]["final"]["confirmed"] is False and v["steps"][1]["final"]["confirmed"] is True


async def test_force_sends_everything(fake, client_for):
    fake.state["contrast"] = 50
    client = await client_for({"p": [step("contrast", "50"), step("brightness", "0")]})
    body = await (await client.get("/preset/p?force=1", headers=H)).json()
    assert body["ok"] and body["summary"] == "2 set"
    assert sets(fake, "contrast") == ["contrast 50"] and sets(fake, "brightness") == ["brightness 0"]
    assert "contrast ?" in fake.received  # validation still reads back


async def test_inactive_read_is_always_sent(fake, client_for):
    fake.state["contrast"] = 50
    fake.reply_overrides["contrast ?"] = "err_inactive"
    client = await client_for({"p": [step("contrast", "50")]})
    body = await (await client.get("/preset/p", headers=H)).json()
    assert sets(fake, "contrast")[0] == "contrast 50"
    assert body["steps"][0]["action"] in ("set", "re-sent")
    assert body["warnings"] and body["warnings"][0]["actual"].startswith("inactive")


async def test_verify_unchanged_steps_confirmed(fake, client_for):
    fake.state["contrast"] = 50
    client = await client_for({"p": [step("contrast", "50"), step("brightness", "20")]})
    body = await (await client.get("/preset/p/verify", headers=H)).json()
    assert body["ok"] and body["verified"] and body["summary"] == "1 set, 1 unchanged"
    assert all(s["now"]["confirmed"] and s["final"]["confirmed"] for s in body["steps"])
