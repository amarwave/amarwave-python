"""Offline tests: the connection is replaced by a fake, nothing reaches a server."""
import asyncio
import base64
import hmac
import re
import time
import json

import pytest

from amarwave import AmarWave


class FakeSocket:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))


async def connected_client() -> tuple[AmarWave, FakeSocket]:
    aw = AmarWave(app_key="test-key", app_secret="test-secret")
    ws = FakeSocket()
    aw._ws = ws
    await aw._handle_message(
        {"event": "amarwave:connection_established", "data": {"socket_id": "123.456"}}
    )
    return aw, ws


async def test_connects() -> None:
    aw, _ = await connected_client()
    assert aw.state == "connected"
    assert aw.socket_id == "123.456"


async def test_public_channel_has_no_auth() -> None:
    aw, ws = await connected_client()
    await aw.subscribe("chat")
    assert ws.sent == [{"event": "amarwave:subscribe", "data": {"channel": "chat"}}]


async def test_private_channel_is_signed() -> None:
    aw, ws = await connected_client()
    await aw.subscribe("private-chat")
    assert ws.sent[0]["data"]["auth"] == (
        "test-key:3bc65d5cd0a0506fdf791b8ac17654fcca6e5d98675585bcd4744a165f51146b"
    )


async def test_events_reach_channel_and_global_listeners() -> None:
    aw, _ = await connected_client()
    ch = await aw.subscribe("chat")
    got: list = []
    ch.bind("message", got.append)
    ch.bind_global(lambda event, data: got.append((event, data)))

    await aw._handle_message({"event": "message", "channel": "chat", "data": {"text": "hi"}})
    assert got == [{"text": "hi"}, ("message", {"text": "hi"})]

    ch.unbind("message")
    ch.unbind_global()
    await aw._handle_message({"event": "message", "channel": "chat", "data": {}})
    assert len(got) == 2

async def test_connecting_subscribes_once() -> None:
    aw = AmarWave(app_key="test-key", app_secret="test-secret")
    ws = FakeSocket()

    async def fake_session() -> None:
        aw._ws = ws
        await aw._handle_message(
            {"event": "amarwave:connection_established", "data": {"socket_id": "1.2"}}
        )

        await asyncio.sleep(60)

    aw._session = fake_session  # type: ignore[method-assign]
    await aw.subscribe("presence-room")
    assert len(ws.sent) == 1
    await aw.disconnect()


async def test_members() -> None:
    aw, _ = await connected_client()
    ch = await aw.subscribe("presence-room")
    log: list = []
    ch.bind("subscribed", lambda _: log.append(ch.member_count))
    ch.bind("member_added", lambda m: log.append((m["user_id"], ch.member_count)))
    ch.bind("member_removed", lambda m: log.append((m["user_id"], ch.member_count)))

    async def server(event: str, data: dict) -> None:
        await aw._handle_message(
            {"event": f"amarwave_internal:{event}", "channel": ch.name, "data": data}
        )

    assert ch.me is not None
    me = ch.me["user_id"]
    await server("subscription_succeeded", {"presence": {"count": 1, "ids": [me], "hash": {me: {}}}})
    await server("member_added", {"user_id": "ali", "user_info": {"name": "Ali"}})
    assert ch.members["ali"] == {"name": "Ali"}
    await server("member_removed", {"user_id": "ali"})
    assert log == [1, ("ali", 2), ("ali", 1)]


async def test_client_events() -> None:
    aw, ws = await connected_client()
    ch = await aw.subscribe("private-room")
    assert await ch.send_client_event("typing") is False
    ch.subscribed = True
    assert await ch.send_client_event("typing", {"on": True}) is True
    assert ws.sent[-1] == {"event": "client-typing", "channel": "private-room", "data": {"on": True}}
    public = await aw.subscribe("chat")
    with pytest.raises(ValueError):
        await public.send_client_event("typing")


async def test_asks_for_missed_events_after_a_reconnect() -> None:
    aw, ws = await connected_client()
    await aw.subscribe("chat")

    async def last_id_after(msg: dict) -> str:
        await aw._handle_message({"channel": "chat", "data": {}, **msg})
        await aw._handle_message(
            {"event": "amarwave:connection_established", "data": {"socket_id": "1.2"}}
        )
        return ws.sent[-1]["data"]["last_event_id"]

    assert await last_id_after({"event": "amarwave_internal:subscription_succeeded", "id": "5-0"}) == "5-0"
    assert await last_id_after({"event": "message", "id": "7-0"}) == "7-0"
    assert await last_id_after({"event": "amarwave_internal:subscription_succeeded", "id": "9-0"}) == "7-0"


async def test_signs_in_and_gets_user_events() -> None:
    aw, ws = await connected_client()
    got: list = []
    aw.user.bind_global(lambda event, data: got.append((event, data)))

    async def ask(url: str, body: dict) -> dict:
        assert url == "/broadcasting/user-auth"
        return aw.authenticate_user(body["socket_id"], {"id": 7})

    aw._ask_server = ask  # type: ignore[method-assign]
    await aw.signin()
    await asyncio.sleep(0.01)
    assert ws.sent == [{"event": "amarwave:signin", "data": {
        "auth": "test-key:1abe499751e2662e1149802e3e56e74b2418f089ac6ec6748e9421925482fd19", "user_data": '{"id": "7"}'}}]

    channel = "#server-to-user-7"
    ok = {"event": "amarwave:signin_success", "data": {"user_data": '{"id": "7"}'}}
    await aw._handle_message(ok)
    assert ws.sent[-1] == {"event": "amarwave:subscribe", "data": {"channel": channel}}
    await aw._handle_message(
        {"event": "amarwave_internal:subscription_succeeded", "channel": channel, "id": "5-0", "data": {}})
    await aw._handle_message({"event": "order", "channel": channel, "id": "6-0", "data": {"n": 1}})
    assert got == [("signed_in", {"id": "7"}), ("order", {"n": 1})]
    assert aw.user.id == "7"

    await aw._handle_message(ok)  # after a reconnect it asks for missed events
    assert ws.sent[-1]["data"]["last_event_id"] == "6-0"
    await aw._handle_message({"event": "amarwave:error", "data": {"message": "user sign-in failed"}})
    assert got[-1] == ("error", "user sign-in failed")

    await aw._handle_message({"event": "amarwave:disconnected", "data": {"code": 4009}})
    aw._left()
    assert aw._stop and aw.user.id is None and aw._retries == 0


async def test_cache_miss() -> None:
    aw, _ = await connected_client()
    got: list = []
    (await aw.subscribe("cache-x")).bind("cache_miss", got.append)
    await aw._handle_message({"event": "amarwave:cache_miss", "channel": "cache-x", "data": {}})
    assert got == [None]


def test_refuses_to_sign_unsafe_users() -> None:
    aw = AmarWave(app_key="k", app_secret="s")
    for socket_id, user in (("1.2:presence-x", {"id": "7"}), ("1.2", {}), ("1.2", {"id": "x" * 165})):
        with pytest.raises(ValueError):
            aw.authenticate_user(socket_id, user)


def test_allows_a_call() -> None:
    aw = AmarWave(app_key="k", app_secret="s")
    signed = aw.authorize_call({"to": [8, "সারা"], "video": True, "call_id": "c1", "user_id": "admin"}, 7)
    call = signed["call"]
    assert signed["auth"] == "k:" + hmac.new(b"s", f"call|{call}".encode(), "sha256").hexdigest()
    assert re.fullmatch(r"[A-Za-z0-9_-]+", call)
    order = json.loads(base64.urlsafe_b64decode(call + "=" * (-len(call) % 4)))
    assert abs(time.time() - order.pop("time")) <= 2
    assert order == {"user_id": "7", "to": ["8", "সারা"], "video": True, "call_id": "c1"}

    for request, user in (({}, 7), ({"to": []}, 7), ({"to": "x"}, 7), ({"to": [["x"]]}, 7), ({"to": [""]}, 7),
                          ({"to": ["x"] * 50}, 7), ({"to": ["8"]}, ""), ({"to": ["x" * 165]}, 7)):
        with pytest.raises(ValueError):
            aw.authorize_call(request, user)


@pytest.mark.parametrize("cluster", ["default", "eu", "local", "unknown"])
def test_always_connects_with_tls(cluster: str) -> None:
    aw = AmarWave(app_key="test-key", cluster=cluster)
    assert aw._ws_url().startswith("wss://amarwave.com/ws?")
    assert aw._api_url() == "https://amarwave.com/api/v1/trigger"
