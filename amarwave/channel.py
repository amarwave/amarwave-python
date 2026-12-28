"""
AmarWave — Channel class.
"""
from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

from .emitter import EventEmitter

if TYPE_CHECKING:
    from .client import AmarWave


class Channel(EventEmitter):
    """
    Represents a subscription to a named AmarWave channel.

    Obtained via ``aw.subscribe("channel-name")`` — never constructed directly.

    Example::

        ch = aw.subscribe("public-chat")
        ch.bind("message", lambda data: print(data["text"]))
        await ch.publish("message", {"user": "Ali", "text": "Hello!"})
    """

    def __init__(self, name: str, client: "AmarWave") -> None:
        super().__init__()
        self.name:       str       = name
        self._aw:        AmarWave  = client
        self.subscribed: bool      = False
        self._queue:     list[dict[str, Any]] = []

        #: Who is on a ``presence-`` channel: ``user_info`` by ``user_id``.
        #: Filled when ``subscribed`` fires and kept up to date.
        self.members: dict[str, Any] = {}
        #: You on a ``presence-`` channel: ``{"user_id": ..., "user_info": ...}``.
        self.me: dict[str, Any] | None = None
        self._last_event_id: str | None = None

    @property
    def member_count(self) -> int:
        """How many people are on this ``presence-`` channel."""
        return len(self.members)

    # ── Publish ───────────────────────────────────────────────────────────────

    async def publish(self, event: str, data: Any = None) -> bool:
        """
        Publish an event to this channel via HTTP API.

        - Safe to call before subscribed — queued and flushed automatically.
        - Returns ``True`` on success, ``False`` on failure.

        Example::

            await ch.publish("message", {"user": "Ali", "text": "Hello!"})
        """
        if not self.subscribed:
            # Queue until subscription is confirmed
            future: asyncio.Future[bool] = asyncio.get_event_loop().create_future()
            self._queue.append({"event": event, "data": data, "future": future})
            return await future

        return await self._aw._http_publish(self.name, event, data)

    # ── Client events ─────────────────────────────────────────────────────────

    async def send_client_event(self, event: str, data: Any = None) -> bool:
        """
        Send an event straight to the others on this ``private-`` or
        ``presence-`` channel, for example "is typing". Needs no App Secret.
        You do not get your own event, and it is not sent again after a
        reconnect.

        The name gets ``client-`` in front if it is not there yet, so the
        others bind ``client-typing`` here. Returns ``False`` when not
        subscribed.

        Example::

            await ch.send_client_event("typing", {"name": "Ali"})
        """
        if not self.name.startswith(("private-", "presence-")):
            raise ValueError("Client events work only on private- and presence- channels")
        if not self.subscribed:
            return False
        return await self._aw._raw_send({
            "event":   event if event.startswith("client-") else f"client-{event}",
            "channel": self.name,
            "data":    {} if data is None else data,
        })

    # ── Members ───────────────────────────────────────────────────────────────

    def _set_me(self, channel_data: str | None) -> None:
        """Called internally with the signed channel_data."""
        try:
            me = json.loads(channel_data) if channel_data else None
        except ValueError:
            return
        if isinstance(me, dict) and "user_id" in me:
            self.me = {"user_id": str(me["user_id"]), "user_info": me.get("user_info")}

    def _set_members(self, data: Any) -> None:
        """Called internally when subscription_succeeded arrives."""
        presence = data.get("presence") if isinstance(data, dict) else None
        if isinstance(presence, dict):
            self.members = dict(presence.get("hash") or {})

    def _member_event(self, added: bool, member: dict[str, Any]) -> None:
        """Called internally when somebody joins or leaves."""
        if added:
            self.members[member["user_id"]] = member.get("user_info")
        else:
            self.members.pop(member["user_id"], None)
        self._emit("member_added" if added else "member_removed", member)

    async def _flush_queue(self) -> None:
        """Called internally when subscription_succeeded arrives."""
        items, self._queue = self._queue[:], []
        for item in items:
            result = await self._aw._http_publish(self.name, item["event"], item["data"])
            future: asyncio.Future[bool] = item["future"]
            if not future.done():
                future.set_result(result)
