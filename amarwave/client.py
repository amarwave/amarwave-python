"""
AmarWave — Main async client.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import random
import time
from collections.abc import Callable, Coroutine
from typing import Any
from urllib.parse import urlencode

import httpx
import websockets
from websockets.exceptions import ConnectionClosed

from .channel import Channel
from .crypto  import generate_uid, hmac_sha256
from .emitter import EventEmitter
from .types   import CLUSTERS, ConnectionState
from .user    import USER_CHANNEL, User

logger = logging.getLogger("amarwave")

USER_DISCONNECTED = 4009  # close code of the server after disconnect_user()
CLOSE_TIMEOUT     = 3.0   # a dead connection never answers the closing


class _AuthRefused(Exception):
    """Your own server said no. Asking again would not help."""


class AmarWave(EventEmitter):
    """
    AmarWave async real-time client.

    Example::

        import asyncio
        from amarwave import AmarWave

        async def main():
            aw = AmarWave(app_key="KEY", app_secret="SECRET")

            ch = await aw.subscribe("public-chat")
            ch.bind("message", lambda d: print(d["user"], d["text"]))

            await ch.publish("message", {"user": "Ali", "text": "Hello!"})
            await aw.listen()   # keep alive forever

        asyncio.run(main())
    """

    def __init__(
        self,
        *,
        app_key:             str,
        app_secret:          str   = "",
        cluster:             str   = "default",
        auth_endpoint:       str   = "/broadcasting/auth",
        auth_headers:        dict[str, str] | None = None,
        user_auth_endpoint:  str   = "/broadcasting/user-auth",
        reconnect_delay:     float = 1.0,
        max_reconnect_delay: float = 30.0,
        max_retries:         int   = 0,
        activity_timeout:    float = 25.0,
        pong_timeout:        float = 15.0,
        connect_timeout:     float = 20.0,
    ) -> None:
        super().__init__()

        self.app_key    = app_key
        self.app_secret = app_secret
        self.cluster    = cluster

        cluster_cfg    = CLUSTERS.get(cluster.lower(), CLUSTERS["default"])
        self._ws_base  = cluster_cfg["wss"]
        self._api_base = cluster_cfg["api"]

        self.auth_endpoint = auth_endpoint
        self.auth_headers  = auth_headers or {}
        self.user_auth_endpoint = user_auth_endpoint

        self.reconnect_delay     = reconnect_delay
        self.max_reconnect_delay = max_reconnect_delay
        self.max_retries         = max_retries
        self.activity_timeout    = activity_timeout
        self.pong_timeout        = pong_timeout
        self.connect_timeout     = connect_timeout

        # Public state
        self.socket_id: str | None   = None
        self.state: ConnectionState  = "initialized"
        self.user: User              = User()   # the signed-in user, see signin()

        # Internal
        self._ws:              Any                 = None
        self._channels:        dict[str, Channel]  = {}
        self._retries:         int                 = 0
        self._stop:            bool                = False
        self._signin:          bool                = False
        self._signin_task:     asyncio.Task[None] | None = None
        self._conn_failed:     bool                = False   # set when max retries exhausted
        self._connected:       asyncio.Event       = asyncio.Event()   # also set when it ended
        self._ended:           asyncio.Event       = asyncio.Event()
        self._wake:            asyncio.Event       = asyncio.Event()   # try again now
        self._task:            asyncio.Task[None] | None = None
        self._asking:          set[asyncio.Task[None]] = set()   # wait for your own server

    # ─── URLs ─────────────────────────────────────────────────────────────────

    def _ws_url(self) -> str:
        params = urlencode({"app_key": self.app_key, "members": 1})
        return f"{self._ws_base}/ws?{params}"

    def _api_url(self) -> str:
        return f"{self._api_base}/api/v1/trigger"

    # ─── Connect ──────────────────────────────────────────────────────────────

    async def connect(self) -> None:
        """
        Open the connection (called automatically by subscribe). Returns when it is
        open, or when it ended because of ``max_retries`` or ``disconnect()``.
        """
        await self._start()
        await self._connected.wait()

    async def check_connection(self) -> bool:
        """
        See now whether the connection still works, and connect again if not, without
        waiting for the next try. Gives ``True`` when it works.
        """
        ws = self._ws
        if ws and self.state == "connected":
            try:
                await asyncio.wait_for(await ws.ping(), self.pong_timeout or None)
                return True
            except (ConnectionClosed, asyncio.TimeoutError):
                ws.transport.abort()
        self._wake.set()
        return False

    async def _start(self) -> None:
        if self._task and not self._task.done():
            if not self._stop:
                return
            await asyncio.wait({self._task})   # still closing
        self._stop = False
        self._conn_failed = False
        self._retries = 0
        for event in (self._connected, self._ended, self._wake):
            event.clear()
        self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        """One connection after the other, until disconnect() or max_retries."""
        try:
            while True:
                self._set_state("connecting")
                await self._session()
                self._left()
                if not self._stop and 0 < self.max_retries <= self._retries:
                    logger.warning("[AmarWave] Max retries reached — giving up.")
                    self._conn_failed = True
                self._set_state("disconnected")
                if self._stop or self._conn_failed:
                    return

                delay = self._delay(self._retries)
                self._retries += 1
                logger.info("[AmarWave] Reconnecting in %.1fs (attempt %d)…", delay, self._retries)
                try:
                    await asyncio.wait_for(self._wake.wait(), delay)
                    self._wake.clear()
                    self._retries = 0
                except asyncio.TimeoutError:
                    pass
        finally:
            self._connected.set()   # unblock any subscribe() awaiting connection
            self._ended.set()

    async def _session(self) -> None:
        """One connection, from opening to its end."""
        try:
            async with websockets.connect(
                self._ws_url(),
                open_timeout=self.connect_timeout or None,
                ping_interval=self.activity_timeout or None,
                ping_timeout=self.pong_timeout or None,
                close_timeout=CLOSE_TIMEOUT,
            ) as ws:
                self._ws = ws
                logger.info("[AmarWave] WebSocket opened → %s", self._ws_url())
                try:
                    await self._handle_raw(await asyncio.wait_for(ws.recv(), self.connect_timeout or None))
                    async for raw in ws:
                        await self._handle_raw(raw)
                finally:
                    if ws.close_code == USER_DISCONNECTED:
                        self._stop = True
        except ConnectionClosed as e:
            logger.warning("[AmarWave] Connection closed: %s", e)
        except Exception as e:
            if isinstance(e, asyncio.TimeoutError):
                e = TimeoutError("Connecting took too long")
            logger.warning("[AmarWave] Connect failed: %s", e)
            self._emit("error", e)

    def _left(self) -> None:
        """Forget everything that belongs to the last connection."""
        self._ws = None
        self.socket_id = None
        self.user._left()
        self._connected.clear()
        for task in self._asking:
            task.cancel()
        for ch in self._channels.values():
            ch.subscribed = False

    def _delay(self, tries: int) -> float:
        """Doubles with each try. Partly random, so that not everybody comes back at the same moment."""
        delay = min(self.reconnect_delay * 2 ** min(tries, 20), self.max_reconnect_delay)
        return delay * random.uniform(0.5, 1)

    async def _handle_raw(self, raw: str | bytes) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return

        # data field may be a JSON string itself
        if isinstance(msg.get("data"), str):
            try:
                msg["data"] = json.loads(msg["data"])
            except json.JSONDecodeError:
                pass

        try:
            await self._handle_message(msg)
        except Exception:   # one bad message must not end the connection
            logger.exception("[AmarWave] Could not handle a message")

    async def _handle_message(self, msg: dict[str, Any]) -> None:
        event   = msg.get("event", "")
        channel = msg.get("channel", "")
        data    = msg.get("data")

        if event == "amarwave:connection_established":
            self.socket_id = data.get("socket_id") if isinstance(data, dict) else None
            self._retries  = 0
            self._wake.clear()
            self._set_state("connected")
            self._connected.set()
            logger.info("[AmarWave] Connected — socket_id=%s", self.socket_id)
            # Re-subscribe all channels (handles reconnect)
            for ch in list(self._channels.values()):
                ch.subscribed = False
                await self._do_subscribe(ch)
            if self._signin:
                self._begin_signin()

        elif event == "amarwave:signin_success" and isinstance(data, dict):
            user = json.loads(data["user_data"])
            await self._do_subscribe(self.user._signed_in(user, self))

        elif event == "amarwave:cache_miss":
            sub_ch = self._channel_of(channel)
            if sub_ch:
                sub_ch._emit("cache_miss")

        elif event == "amarwave:error":
            msg_text = data.get("message", str(data)) if isinstance(data, dict) else str(data)
            logger.error("[AmarWave] Server error: %s", msg_text)
            if msg_text.startswith("user sign-in"):
                self.user._emit("error", msg_text)
            self._emit("error", Exception(msg_text))

        elif event == "amarwave_internal:subscription_succeeded":
            sub_ch = self._channel_of(channel)
            if sub_ch:
                sub_ch.subscribed = True
                sub_ch._last_event_id = sub_ch._last_event_id or msg.get("id")
                sub_ch._set_members(data)
                sub_ch._emit("subscribed", data)
                await sub_ch._flush_queue()
                logger.info("[AmarWave] Subscribed → %s", channel)

        elif event == "amarwave_internal:subscription_error":
            sub_ch = self._channels.get(channel)
            if sub_ch:
                sub_ch._emit("error", data)
                logger.warning("[AmarWave] Subscription error on %s: %s", channel, data)

        elif event in ("amarwave_internal:member_added", "amarwave_internal:member_removed"):
            sub_ch = self._channels.get(channel)
            if sub_ch and isinstance(data, dict):
                sub_ch._member_event(event.endswith("added"), data)

        else:
            # Dispatch to channel listeners
            target = self._channel_of(channel)
            if target:
                target._last_event_id = msg.get("id") or target._last_event_id
                target._emit(event, data)
            if event == "amarwave:disconnected" and isinstance(data, dict) and data.get("code") == USER_DISCONNECTED:
                self._stop = True   # the server closed the connections of this user: do not come back
            # Also bubble to instance listeners
            self._emit(event, {"channel": channel, "data": data})

    def _channel_of(self, name: str) -> Channel | None:
        """The channel of a message, also the one with the events for the user."""
        own = self.user._channel
        return self._channels.get(name) or (own if own and own.name == name else None)

    # ─── Disconnect ───────────────────────────────────────────────────────────

    async def disconnect(self) -> None:
        """Close the connection. No auto-reconnect after this."""
        self._stop = True
        if self._task and not self._task.done():
            self._task.cancel()   # this closes the socket too
            await asyncio.wait({self._task})
        self._left()
        if self.state != "disconnected":
            self._set_state("disconnected")
        self._connected.set()   # a task cancelled before its first step does not do this
        self._ended.set()

    # ─── Subscribe ────────────────────────────────────────────────────────────

    async def subscribe(self, channel_name: str) -> Channel:
        """
        Subscribe to a channel. Auto-connects if needed.
        Returns a Channel — safe to bind events and publish immediately.

        Waits until the connection is open. Use ``asyncio.wait_for`` to wait not
        longer than you want; the channel is then subscribed later, when it is open.

        Example::

            ch = await aw.subscribe("public-chat")
            ch.bind("message", lambda data: print(data))
        """
        if channel_name in self._channels:
            return self._channels[channel_name]

        ch = Channel(channel_name, self)
        self._channels[channel_name] = ch

        if self.state != "connected":
            await self.connect()
            if self._conn_failed or self._stop:
                self._channels.pop(channel_name, None)
                raise ConnectionError(
                    "AmarWave was disconnected" if self._stop
                    else "AmarWave connection failed — max retries reached")
            return ch   # connecting has subscribed every channel, this one too

        await self._do_subscribe(ch)
        return ch

    async def unsubscribe(self, channel_name: str) -> None:
        """Unsubscribe from a channel."""
        if channel_name not in self._channels:
            return
        await self._raw_send({"event": "amarwave:unsubscribe", "data": {"channel": channel_name}})
        del self._channels[channel_name]

    def channel(self, channel_name: str) -> Channel | None:
        """Get an existing subscribed channel by name."""
        return self._channels.get(channel_name)

    # ─── Publish ──────────────────────────────────────────────────────────────

    async def publish(self, channel_name: str, event: str, data: Any = None) -> bool:
        """
        Top-level publish shortcut — no need to hold a channel reference.

        Example::

            await aw.publish("public-chat", "message", {"user": "Ali", "text": "Hi"})
        """
        return await self._http_publish(channel_name, event, data)

    async def _http_publish(self, channel: str, event: str, data: Any) -> bool:
        return await self._http_post(
            "/api/v1/trigger", {"channel": channel, "name": event, "data": data}, "Publish")

    async def _http_post(self, path: str, body: dict[str, Any], what: str) -> bool:
        body = {"app_key": self.app_key, "app_secret": self.app_secret, **body}
        try:
            async with httpx.AsyncClient() as client:
                res = await client.post(self._api_base + path, json=body, timeout=10.0)
            if res.status_code >= 400:
                logger.warning("[AmarWave] %s failed %d: %s", what, res.status_code, res.text)
                return False
            return True
        except Exception as e:
            logger.warning("[AmarWave] %s error: %s", what, e)
            return False

    # ─── Users ────────────────────────────────────────────────────────────────

    async def signin(self) -> None:
        """
        Say which user is on this connection. Your server at ``user_auth_endpoint``
        confirms it. After a reconnect it is done again. Auto-connects if needed.

        Example::

            aw.user.bind("new-order", lambda order: print(order))
            await aw.signin()
        """
        self._signin = True
        if self.state == "initialized" or self._stop or self._ended.is_set():
            await self.connect()
        elif self.state == "connected" and self.user.id is None:
            self._begin_signin()

    def _begin_signin(self) -> None:
        if self._signin_task is None or self._signin_task.done():
            self._signin_task = self._spawn(self._do_signin())

    async def _do_signin(self) -> None:
        signed = await self._ask(self.user_auth_endpoint, {}, lambda: self._signin,
                                 lambda message: self.user._emit("error", message))
        if signed:
            await self._raw_send({"event": "amarwave:signin", "data": {
                "auth": signed.get("auth"), "user_data": signed.get("user_data")}})

    async def send_to_user(self, user_id: str, event: str, data: Any = None) -> bool:
        """Send an event to every device on which a user is signed in. Needs the App Secret."""
        return await self._http_publish(USER_CHANNEL + user_id, event, data)

    async def disconnect_user(self, user_id: str) -> bool:
        """
        Close every connection on which a user is signed in. Needs the App Secret.
        The user can connect again, unless your server refuses the next sign-in.
        """
        return await self._http_post("/api/v1/users/disconnect", {"user_id": user_id}, "Disconnect")

    def authenticate_user(self, socket_id: str, user: dict[str, Any]) -> dict[str, str]:
        """
        The answer of your ``user_auth_endpoint``. Needs the App Secret. Take the
        user from your own login, never from the request. ``user`` needs an ``id``.
        """
        # The browser sends the socket ID. With a ":" it could change what is signed.
        if not socket_id or ":" in socket_id:
            raise ValueError("Invalid socket ID")
        if not self.app_secret:
            raise ValueError("authenticate_user() needs app_secret")
        user_id = "" if user.get("id") is None else str(user["id"])
        if not user_id or len(user_id.encode()) > 164:
            raise ValueError("The user needs an id of 1 to 164 characters")
        user_data = json.dumps({**user, "id": user_id})
        signature = hmac_sha256(self.app_secret, f"{socket_id}::user::{user_data}")
        return {"auth": f"{self.app_key}:{signature}", "user_data": user_data}

    def authorize_call(self, request: dict[str, Any], user_id: str | int) -> dict[str, str]:
        """
        Allow a user to call others with ``amarwave-js/calls``. Needs the App Secret.
        ``request`` is what the browser sent: ``to``, ``video`` and ``call_id``. Take
        the user from your own login, never from the request, and check first
        whether this user may call everybody in ``to``.
        """
        if not self.app_secret:
            raise ValueError("authorize_call() needs app_secret")
        to = request.get("to")
        if not isinstance(to, list) or not 1 <= len(to) <= 49:
            raise ValueError("to must have 1 to 49 user IDs")
        for value in (user_id, *to):
            if not isinstance(value, (str, int)) or not 1 <= len(str(value).encode()) <= 164:
                raise ValueError("A user ID must have 1 to 164 characters")
        order = json.dumps({
            "user_id": str(user_id), "to": [str(value) for value in to], "video": request.get("video") is True,
            "call_id": str(request.get("call_id") or ""), "time": int(time.time()),
        })
        # As base64url it never contains a ":", so it can never pass as the signature of a channel.
        call = base64.urlsafe_b64encode(order.encode()).decode().rstrip("=")
        return {"auth": f"{self.app_key}:{hmac_sha256(self.app_secret, 'call|' + call)}", "call": call}

    # ─── Subscribe helpers ────────────────────────────────────────────────────

    async def _do_subscribe(self, ch: Channel) -> None:
        name = ch.name
        data: dict[str, Any] = {}

        if name.startswith(("private-", "presence-")):
            if not self.app_secret:
                # May take long on a bad network, and must not hold up the other messages.
                self._spawn(self._server_auth(ch))
                return
            signed = f"{self.socket_id}:{name}"
            if name.startswith("presence-"):
                data["channel_data"] = json.dumps({"user_id": generate_uid(), "user_info": {}})
                signed += f":{data['channel_data']}"
            data["auth"] = f"{self.app_key}:{hmac_sha256(self.app_secret, signed)}"

        await self._send_subscribe(ch, data)

    async def _send_subscribe(self, ch: Channel, data: dict[str, Any]) -> None:
        data = {"channel": ch.name, **data}
        # After a reconnect the server first sends what this channel missed.
        if ch._last_event_id:
            data["last_event_id"] = ch._last_event_id
        ch._set_me(data.get("channel_data"))
        await self._raw_send({"event": "amarwave:subscribe", "data": data})

    async def _server_auth(self, ch: Channel) -> None:
        """Fetch auth token from server auth_endpoint."""
        signed = await self._ask(self.auth_endpoint, {"channel_name": ch.name},
                                 lambda: self._channels.get(ch.name) is ch,
                                 lambda message: ch._emit("error", message))
        if signed:
            await self._send_subscribe(ch, signed)

    def _spawn(self, work: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        """Run something that belongs to this connection. It is cancelled when the connection ends."""
        task = asyncio.create_task(work)
        self._asking.add(task)
        task.add_done_callback(self._asking.discard)
        return task

    async def _ask(
        self, url: str, body: dict[str, Any], wanted: Callable[[], bool], failed: Callable[[str], None],
    ) -> dict[str, Any] | None:
        """
        Ask your own server for a signature, on a bad network again and again, as long
        as it is ``wanted``. A refusal is final. ``failed`` hears about the first
        problem and about a refusal.
        """
        tries = 0
        while wanted():
            try:
                signed = await self._ask_server(url, {"socket_id": self.socket_id, **body})
                return signed if wanted() else None
            except (_AuthRefused, httpx.InvalidURL, httpx.UnsupportedProtocol) as e:
                failed(str(e))
                return None
            except Exception as e:
                message = str(e) or type(e).__name__
                if tries == 0:
                    failed(message)
                logger.warning("[AmarWave] %s, trying again", message)
            await asyncio.sleep(self._delay(tries))
            tries += 1
        return None

    async def _ask_server(self, url: str, body: dict[str, Any]) -> dict[str, Any]:
        """Ask your own server for a signature, once."""
        headers = {"Content-Type": "application/json", **self.auth_headers}
        async with httpx.AsyncClient() as client:
            res = await client.post(url, json=body, headers=headers, timeout=self.connect_timeout or None)
        if not res.is_success:
            message = f"Auth failed: {res.status_code}"
            if res.status_code >= 500 or res.status_code in (408, 429):
                raise Exception(message)
            raise _AuthRefused(message)
        signed = res.json()
        if not isinstance(signed, dict):
            raise Exception("Auth response was invalid")
        return signed

    # ─── Keepalive ────────────────────────────────────────────────────────────

    async def listen(self) -> None:
        """
        Keep the program running. Returns after ``disconnect()``, when your server
        disconnected the user, or when ``max_retries`` is used up. A lost connection
        does not end it.

        Call this at the end of your main() to prevent the program from exiting::

            await aw.listen()
        """
        await self._ended.wait()

    # ─── Utilities ────────────────────────────────────────────────────────────

    async def _raw_send(self, payload: dict[str, Any]) -> bool:
        if self._ws:
            try:
                await self._ws.send(json.dumps(payload))
                return True
            except Exception as e:
                logger.warning("[AmarWave] Send error: %s", e)
        return False

    def _set_state(self, state: ConnectionState) -> None:
        self.state = state
        self._emit(state)
