"""
AmarWave — Main async client.
"""
from __future__ import annotations

import asyncio
import json
import logging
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
        max_retries:         int   = 5,
        activity_timeout:    float = 120.0,
        pong_timeout:        float = 30.0,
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
        self._connected:       asyncio.Event       = asyncio.Event()
        self._recv_task:       asyncio.Task[None] | None = None
        self._last_msg_time:   float               = 0.0     # monotonic time of last received frame
        self._pong_received:   asyncio.Event       = asyncio.Event()

    # ─── URLs ─────────────────────────────────────────────────────────────────

    def _ws_url(self) -> str:
        params = urlencode({"app_key": self.app_key, "members": 1})
        return f"{self._ws_base}/ws?{params}"

    def _api_url(self) -> str:
        return f"{self._api_base}/api/v1/trigger"

    # ─── Connect ──────────────────────────────────────────────────────────────

    async def connect(self) -> None:
        """Open the WebSocket connection (called automatically by subscribe)."""
        self._stop = False
        self._conn_failed = False
        self._connected.clear()
        await self._open()

    async def _open(self) -> None:
        """Internal — open socket and start receive loop."""
        self._set_state("connecting")
        try:
            self._ws = await websockets.connect(self._ws_url())
            logger.info("[AmarWave] WebSocket opened → %s", self._ws_url())
            self._recv_task = asyncio.create_task(self._recv_loop())
        except Exception as e:
            logger.warning("[AmarWave] Connect failed: %s", e)
            self._emit("error", e)
            await self._schedule_reconnect()

    async def _recv_loop(self) -> None:
        """Receive messages until the socket closes."""
        try:
            async for raw in self._ws:
                await self._handle_raw(raw)
        except ConnectionClosed as e:
            logger.warning("[AmarWave] Connection closed: %s", e)
        except Exception as e:
            logger.warning("[AmarWave] Receive error: %s", e)
        finally:
            await self._on_close()

    async def _handle_raw(self, raw: str) -> None:
        self._last_msg_time = asyncio.get_event_loop().time()   # reset inactivity clock
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return

        # data field may be a JSON string itself
        if isinstance(msg.get("data"), str):
            try:
                msg["data"] = json.loads(msg["data"])
            except json.JSONDecodeError:
                pass

        await self._handle_message(msg)

    async def _handle_message(self, msg: dict[str, Any]) -> None:
        event   = msg.get("event", "")
        channel = msg.get("channel", "")
        data    = msg.get("data")

        if event == "amarwave:connection_established":
            self.socket_id = data.get("socket_id") if isinstance(data, dict) else None
            self._retries  = 0
            self._set_state("connected")
            self._connected.set()
            logger.info("[AmarWave] Connected — socket_id=%s", self.socket_id)
            # Re-subscribe all channels (handles reconnect)
            for ch in list(self._channels.values()):
                ch.subscribed = False
                await self._do_subscribe(ch)
            if self._signin:
                self._signin_task = asyncio.create_task(self._do_signin())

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

        elif event == "amarwave:pong":
            self._pong_received.set()   # unblock any listen() waiting for pong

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

    async def _on_close(self) -> None:
        self.socket_id = None
        self.user._left()
        self._connected.clear()
        for ch in self._channels.values():
            ch.subscribed = False
        self._set_state("disconnected")
        if not self._stop:
            await self._schedule_reconnect()

    async def _schedule_reconnect(self) -> None:
        if self.max_retries > 0 and self._retries >= self.max_retries:
            logger.warning("[AmarWave] Max retries reached — giving up.")
            self._conn_failed = True
            self._connected.set()   # unblock any subscribe() awaiting connection
            return
        delay = min(self.reconnect_delay * (2 ** self._retries), self.max_reconnect_delay)
        self._retries += 1
        logger.info("[AmarWave] Reconnecting in %.1fs (attempt %d)…", delay, self._retries)
        await asyncio.sleep(delay)
        if not self._stop:
            await self._open()

    # ─── Disconnect ───────────────────────────────────────────────────────────

    async def disconnect(self) -> None:
        """Close the connection. No auto-reconnect after this."""
        self._stop = True
        if self._recv_task:
            self._recv_task.cancel()
        if self._ws:
            await self._ws.close()
        self._set_state("disconnected")

    # ─── Subscribe ────────────────────────────────────────────────────────────

    async def subscribe(self, channel_name: str) -> Channel:
        """
        Subscribe to a channel. Auto-connects if needed.
        Returns a Channel — safe to bind events and publish immediately.

        Example::

            ch = await aw.subscribe("public-chat")
            ch.bind("message", lambda data: print(data))
        """
        if channel_name in self._channels:
            return self._channels[channel_name]

        ch = Channel(channel_name, self)
        self._channels[channel_name] = ch

        if self.state != "connected":
            if self.state == "initialized":
                asyncio.create_task(self._open())
            await self._connected.wait()
            if self._conn_failed:
                raise ConnectionError("AmarWave connection failed — max retries reached")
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
        if self.state == "connected":
            if self.user.id is None:
                await self._do_signin()
        elif self.state == "initialized" or self._stop:
            await self.connect()

    async def _do_signin(self) -> None:
        socket_id = self.socket_id
        try:
            signed = await self._ask_server(self.user_auth_endpoint, {"socket_id": socket_id})
            message = {"auth": signed["auth"], "user_data": signed["user_data"]}
        except Exception as e:
            if socket_id == self.socket_id:
                self.user._emit("error", str(e))
            return
        if socket_id == self.socket_id:   # not connected again meanwhile
            await self._raw_send({"event": "amarwave:signin", "data": message})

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

    # ─── Subscribe helpers ────────────────────────────────────────────────────

    async def _do_subscribe(self, ch: Channel) -> None:
        name    = ch.name
        payload: dict[str, Any] = {"event": "amarwave:subscribe", "data": {"channel": name}}

        try:
            if name.startswith("presence-"):
                if self.app_secret:
                    cd  = json.dumps({"user_id": generate_uid(), "user_info": {}})
                    sig = hmac_sha256(self.app_secret, f"{self.socket_id}:{name}:{cd}")
                    payload["data"]["auth"]         = f"{self.app_key}:{sig}"
                    payload["data"]["channel_data"] = cd
                else:
                    await self._server_auth(ch, payload)

            elif name.startswith("private-"):
                if self.app_secret:
                    sig = hmac_sha256(self.app_secret, f"{self.socket_id}:{name}")
                    payload["data"]["auth"] = f"{self.app_key}:{sig}"
                else:
                    await self._server_auth(ch, payload)

        except Exception as e:
            ch._emit("error", str(e))
            return

        # After a reconnect the server first sends what this channel missed.
        if ch._last_event_id:
            payload["data"]["last_event_id"] = ch._last_event_id
        ch._set_me(payload["data"].get("channel_data"))
        await self._raw_send(payload)

    async def _server_auth(self, ch: Channel, payload: dict[str, Any]) -> None:
        """Fetch auth token from server auth_endpoint."""
        payload["data"].update(await self._ask_server(
            self.auth_endpoint, {"socket_id": self.socket_id, "channel_name": ch.name}))

    async def _ask_server(self, url: str, body: dict[str, Any]) -> dict[str, Any]:
        """Ask your own server for a signature."""
        headers = {"Content-Type": "application/json", **self.auth_headers}
        async with httpx.AsyncClient() as client:
            res = await client.post(url, json=body, headers=headers, timeout=10.0)
        if res.status_code >= 400:
            raise Exception(f"Auth failed: {res.status_code}")
        signed: dict[str, Any] = res.json()
        return signed

    # ─── Keepalive ────────────────────────────────────────────────────────────

    async def listen(self) -> None:
        """
        Block forever, keeping the connection alive with inactivity-based pings.
        Sends a ping after ``activity_timeout`` seconds of silence and expects a
        pong within ``pong_timeout`` seconds; reconnects if none arrives.

        Call this at the end of your main() to prevent the program from exiting::

            await aw.listen()
        """
        loop = asyncio.get_event_loop()
        self._last_msg_time = loop.time()   # initialise so first tick is correct

        while not self._stop:
            if self.state != "connected" or self._ws is None:
                await asyncio.sleep(0.5)
                continue

            elapsed   = loop.time() - self._last_msg_time
            remaining = self.activity_timeout - elapsed

            if remaining > 0:
                # Sleep in short chunks so we react to _stop quickly
                await asyncio.sleep(min(remaining, 1.0))
                continue

            # Inactivity timeout — send ping and wait for pong
            self._pong_received.clear()
            await self._raw_send({"event": "amarwave:ping", "data": {}})
            try:
                await asyncio.wait_for(
                    asyncio.shield(self._pong_received.wait()),
                    timeout=self.pong_timeout,
                )
                # Pong received — update the clock so we don't immediately ping again
                self._last_msg_time = loop.time()
            except asyncio.TimeoutError:
                logger.warning("[AmarWave] Pong timeout — closing connection")
                if self._ws:
                    await self._ws.close()
                # _on_close() / _schedule_reconnect() will handle the rest
                return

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
