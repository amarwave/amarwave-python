"""Lost, slow and dead connections, against servers on this computer."""
import asyncio
import json
import subprocess
import sys
import textwrap
import time
from collections.abc import AsyncIterator
from typing import Any

import pytest
import websockets

from amarwave import AmarWave


class Server:
    """A small AmarWave server, behind a proxy that can go silent like a dead network."""

    def __init__(self) -> None:
        self.port = 0
        self.connections = 0
        self.silent = False
        self.greet = True
        self.got: list[dict[str, Any]] = []
        self.sockets: list[Any] = []
        self._pipes: list[asyncio.Task[None]] = []

    async def start(self) -> None:
        self._real = await websockets.serve(self._client, "127.0.0.1", 0, close_timeout=0.1)
        self._behind = next(iter(self._real.sockets)).getsockname()[1]
        self._front = await asyncio.start_server(self._proxy, "127.0.0.1", self.port)
        self.port = self._front.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self._front.close()
        for pipe in self._pipes:
            pipe.cancel()
        self._real.close()
        await self._real.wait_closed()

    async def send(self, event: str, channel: str = "", data: Any = None) -> None:
        await self.sockets[-1].send(json.dumps({"event": event, "channel": channel, "data": data}))

    def subscribed(self) -> list[str]:
        return [m["data"]["channel"] for m in self.got if m["event"] == "amarwave:subscribe"]

    async def _client(self, ws: Any) -> None:
        self.connections += 1
        self.sockets.append(ws)
        if self.greet:
            await self.send("amarwave:connection_established", data={"socket_id": f"1.{self.connections}"})
        async for raw in ws:
            msg = json.loads(raw)
            self.got.append(msg)
            if msg["event"] == "amarwave:subscribe":
                await self.send("amarwave_internal:subscription_succeeded", msg["data"]["channel"], {})

    async def _proxy(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        up_reader, up_writer = await asyncio.open_connection("127.0.0.1", self._behind)

        async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
            try:
                while data := await src.read(65536):
                    if not self.silent:
                        dst.write(data)
            except OSError:
                pass
            finally:
                dst.close()

        self._pipes += [asyncio.create_task(pipe(reader, up_writer)), asyncio.create_task(pipe(up_reader, writer))]


@pytest.fixture
async def server() -> AsyncIterator[Server]:
    s = Server()
    await s.start()
    yield s
    await s.stop()


def client(port: int, **options: Any) -> AmarWave:
    quick = {"reconnect_delay": 0.01, "max_reconnect_delay": 0.05, "connect_timeout": 1}
    aw = AmarWave(app_key="YOUR_APP_KEY", **{**quick, **options})
    aw._ws_base = f"ws://127.0.0.1:{port}"
    return aw


async def until(check: Any, seconds: float = 8) -> None:
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, "took too long"
        await asyncio.sleep(0.01)


async def test_comes_back_after_a_long_outage(server: Server) -> None:
    aw = client(server.port)
    states: list[str] = []
    aw.bind("connecting", lambda _: states.append("connecting"))
    ch = await aw.subscribe("news")
    await until(lambda: ch.subscribed)
    listening = asyncio.create_task(aw.listen())

    await server.stop()
    await until(lambda: aw.state != "connected")
    assert not ch.subscribed and aw.socket_id is None
    await until(lambda: len(states) > 7, 40)   # 5 tries were once the limit
    await server.start()

    await until(lambda: ch.subscribed)
    assert server.subscribed() == ["news", "news"]
    assert not listening.done()
    await aw.disconnect()
    await asyncio.wait_for(listening, 1)


async def test_many_failed_tries_do_not_crash() -> None:
    aw = client(1, reconnect_delay=0)
    tries = 0

    async def offline() -> None:
        nonlocal tries
        tries += 1

    aw._session = offline  # type: ignore[method-assign]
    connecting = asyncio.create_task(aw.connect())
    await until(lambda: tries > 3000, 30)
    assert not connecting.done()
    await aw.disconnect()
    await asyncio.wait_for(connecting, 1)


async def test_notices_a_dead_connection(server: Server) -> None:
    aw = client(server.port, activity_timeout=0.2, pong_timeout=0.2)
    ch = await aw.subscribe("news")
    await until(lambda: ch.subscribed)
    listening = asyncio.create_task(aw.listen())
    server.silent = True
    await until(lambda: aw.state != "connected")
    await asyncio.sleep(0.3)   # the next try begins and gets no answer either
    server.silent = False
    await until(lambda: ch.subscribed)
    assert server.connections >= 2 and not listening.done()
    await aw.disconnect()


async def test_connecting_does_not_wait_forever(server: Server) -> None:
    server.greet = False   # the socket opens, but nothing comes
    aw = client(server.port, connect_timeout=0.2)
    errors: list[Exception] = []
    aw.bind("error", errors.append)
    connecting = asyncio.create_task(aw.connect())
    await until(lambda: errors)
    assert isinstance(errors[0], TimeoutError)
    server.greet = True
    await asyncio.wait_for(connecting, 5)
    assert aw.state == "connected"
    await aw.disconnect()


async def test_check_connection(server: Server) -> None:
    aw = client(server.port, pong_timeout=0.3, reconnect_delay=60, max_reconnect_delay=60)
    assert await aw.check_connection() is False   # not started
    ch = await aw.subscribe("news")
    assert await aw.check_connection() is True
    assert server.connections == 1

    server.silent = True   # dead, but nobody said so
    assert await aw.check_connection() is False
    server.silent = False
    await until(lambda: ch.subscribed and server.connections == 2)

    await server.stop()
    await until(lambda: aw.state == "disconnected")
    await server.start()
    assert await aw.check_connection() is False   # does not wait the 60 seconds
    await until(lambda: ch.subscribed)
    await aw.disconnect()


async def test_max_retries_is_still_a_limit(server: Server) -> None:
    port = server.port
    await server.stop()
    aw = client(port, max_retries=2, connect_timeout=1)
    tries: list[None] = []
    aw.bind("connecting", tries.append)
    with pytest.raises(ConnectionError, match="max retries"):
        await asyncio.wait_for(aw.subscribe("news"), 20)
    assert len(tries) == 3
    await asyncio.wait_for(aw.listen(), 1)
    await server.start()
    ch = await aw.subscribe("news")   # can start again
    await until(lambda: ch.subscribed)
    await aw.disconnect()


async def test_disconnect_ends_everything(server: Server) -> None:
    aw = client(server.port)
    waiting = asyncio.create_task(aw.subscribe("news"))
    await asyncio.sleep(0)
    await aw.disconnect()   # before the first step of connecting
    with pytest.raises(ConnectionError):
        await asyncio.wait_for(waiting, 1)
    await asyncio.wait_for(aw.listen(), 1)
    await aw.subscribe("news")
    await aw.disconnect()
    count = server.connections
    await asyncio.sleep(0.2)
    assert server.connections == count and aw.state == "disconnected"


async def test_a_user_disconnected_by_the_server_stays_away(server: Server) -> None:
    aw = client(server.port)
    await aw.subscribe("news")
    await server.sockets[-1].close(4009)
    await asyncio.wait_for(aw.listen(), 2)
    await asyncio.sleep(0.1)
    assert server.connections == 1


async def test_errors_in_customer_code_keep_the_connection(server: Server) -> None:
    aw = client(server.port)
    ch = await aw.subscribe("news")
    got: list[Any] = []
    ch.bind("order", lambda data: data["missing"])
    ch.bind("order", got.append)
    ch.bind_global(lambda event, data: data["missing"])
    await until(lambda: ch.subscribed)
    await server.sockets[-1].send("[1]")
    await server.send("order", "news", {"n": 1})
    await until(lambda: got)
    assert got == [{"n": 1}] and server.connections == 1 and aw.state == "connected"
    await aw.disconnect()


class Backend:
    """The customer's own server, with the answers it gives one after the other."""

    def __init__(self, *answers: int) -> None:
        self.answers = list(answers)
        self.asked = 0

    async def __aenter__(self) -> "Backend":
        self._server = await asyncio.start_server(self._answer, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}/auth"
        return self

    async def __aexit__(self, *_: Any) -> None:
        self._server.close()

    async def _answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        status = self.answers[min(self.asked, len(self.answers) - 1)]
        self.asked += 1
        body = b'{"auth": "k:sig", "user_data": "{\\"id\\": \\"7\\"}"}'
        writer.write(b"HTTP/1.1 %d X\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s" % (status, len(body), body))
        await writer.drain()
        writer.close()


async def test_channel_login_is_tried_again(server: Server) -> None:
    async with Backend(503, 429, 200) as backend:
        aw = client(server.port, auth_endpoint=backend.url)
        ch = await aw.subscribe("private-orders")
        await until(lambda: ch.subscribed)
        assert backend.asked == 3
        await aw.disconnect()


async def test_a_refused_login_is_final(server: Server) -> None:
    async with Backend(403) as backend:
        aw = client(server.port, auth_endpoint=backend.url)
        errors: list[Any] = []
        ch = await aw.subscribe("private-orders")
        ch.bind("error", errors.append)
        await until(lambda: errors)
        await asyncio.sleep(0.3)
        assert backend.asked == 1 and errors == ["Auth failed: 403"] and not ch.subscribed
        await aw.disconnect()


async def test_signin_is_tried_again(server: Server) -> None:
    async with Backend(500, 200) as backend:
        aw = client(server.port, user_auth_endpoint=backend.url)
        await aw.signin()
        await until(lambda: any(m["event"] == "amarwave:signin" for m in server.got))
        assert backend.asked == 2
        await aw.disconnect()


async def test_unsubscribe_stops_the_login(server: Server) -> None:
    async with Backend(503) as backend:
        aw = client(server.port, auth_endpoint=backend.url)
        await aw.subscribe("private-orders")
        await until(lambda: backend.asked > 1)
        await aw.unsubscribe("private-orders")
        await asyncio.sleep(0.3)
        asked = backend.asked
        await asyncio.sleep(0.2)
        assert backend.asked == asked and server.subscribed() == []
        await aw.disconnect()


def test_the_program_ends_without_disconnect() -> None:
    program = textwrap.dedent("""
        import asyncio
        from amarwave import AmarWave
        async def main():
            aw = AmarWave(app_key="YOUR_APP_KEY", reconnect_delay=0.01)
            aw._ws_base = "ws://127.0.0.1:1"
            asyncio.create_task(aw.subscribe("news"))
            await asyncio.sleep(0.5)
        asyncio.run(main())
    """)
    subprocess.run([sys.executable, "-c", program], check=True, timeout=30)


def test_waiting_times() -> None:
    aw = AmarWave(app_key="YOUR_APP_KEY")
    assert aw.max_retries == 0
    assert all(0.5 <= aw._delay(0) <= 1 for _ in range(100))
    assert all(15 <= aw._delay(5000) <= 30 for _ in range(100))
