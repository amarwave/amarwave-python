"""Offline tests: the connection is replaced by a fake, nothing reaches a server."""
import json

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
