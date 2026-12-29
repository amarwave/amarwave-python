"""
AmarWave — the signed-in user.
"""
from __future__ import annotations

from typing import Any

from .channel import Channel
from .emitter import EventEmitter

USER_CHANNEL = "#server-to-user-"  # start of the channel with the events for one user


class User(EventEmitter):
    """
    The signed-in user, as ``aw.user``. Bind the events here that your server
    sends with ``send_to_user()``.

    - ``signed_in``: the server confirmed the user, events can arrive now.
    - ``error``: the sign-in failed.
    """

    def __init__(self) -> None:
        super().__init__()
        self.id: str | None = None                  # None before the sign-in and when disconnected
        self.data: dict[str, Any] | None = None     # everything your server signed
        self._channel: Channel | None = None        # kept over a reconnect, for missed events

    def _signed_in(self, data: dict[str, Any], client: Any) -> Channel:
        self.id, self.data = str(data["id"]), data
        name = USER_CHANNEL + self.id
        if self._channel is None or self._channel.name != name:
            self._channel = Channel(name, client)
            self._channel.bind_global(self._forward)
        return self._channel

    def _forward(self, event: str, data: Any) -> None:
        if event == "subscribed":
            self._emit("signed_in", self.data)
        elif not event.startswith("amarwave"):
            self._emit(event, data)

    def _left(self) -> None:
        self.id = self.data = None
        if self._channel:
            self._channel.subscribed = False
