# amarwave

Official Python client for [AmarWave](https://amarwave.com) real-time messaging — async, typed, zero boilerplate.

[![PyPI version](https://img.shields.io/pypi/v/amarwave)](https://pypi.org/project/amarwave/)
[![Python](https://img.shields.io/pypi/pyversions/amarwave)](https://pypi.org/project/amarwave/)
[![License](https://img.shields.io/pypi/l/amarwave)](LICENSE)

---

## Installation

```bash
pip install amarwave
```

---

## Quick Start

```python
import asyncio
from amarwave import AmarWave

async def main():
    aw = AmarWave(
        app_key    = "YOUR_APP_KEY",
        app_secret = "YOUR_APP_SECRET",
    )

    ch = await aw.subscribe("public-chat")
    ch.bind("message", lambda data: print(data["user"], data["text"]))

    await ch.publish("message", {"user": "Ali", "text": "Hello!"})
    await aw.listen()  # keep alive forever

asyncio.run(main())
```

---

## Configuration

| Parameter             | Type  | Default          | Description                                    |
|-----------------------|-------|------------------|------------------------------------------------|
| `app_key`             | str   | —                | Your app key **(required)**                    |
| `app_secret`          | str   | `""`             | App secret for HMAC channel auth               |
| `cluster`             | str   | `"default"`      | `"default"` \| `"eu"` \| `"us"` \| `"ap1"` \| `"ap2"` |
| `auth_endpoint`       | str   | `"/broadcasting/auth"` | Server auth URL for private/presence channels |
| `auth_headers`        | dict  | `{}`             | Headers sent to the auth endpoint              |
| `reconnect_delay`     | float | `1.0`            | Base reconnect delay in seconds                |
| `max_reconnect_delay` | float | `30.0`           | Max reconnect delay in seconds                 |
| `max_retries`         | int   | `0`              | Max reconnect attempts (0 = never give up)     |
| `activity_timeout`    | float | `25.0`           | Seconds between keepalive pings                |
| `pong_timeout`        | float | `15.0`           | Seconds to wait for pong before reconnecting   |
| `connect_timeout`     | float | `20.0`           | Seconds to wait for a new connection           |

### Clusters

All clusters connect to `amarwave.com`. The `cluster` parameter is reserved for future regional routing.

| Cluster   | WebSocket                  | API                        |
|-----------|----------------------------|----------------------------|
| `default` | `wss://amarwave.com`       | `https://amarwave.com`     |
| `eu`      | `wss://amarwave.com`       | `https://amarwave.com`     |
| `us`      | `wss://amarwave.com`       | `https://amarwave.com`     |
| `ap1`     | `wss://amarwave.com`       | `https://amarwave.com`     |
| `ap2`     | `wss://amarwave.com`       | `https://amarwave.com`     |

```python
aw = AmarWave(app_key="KEY", app_secret="SECRET", cluster="eu")
```

---

## Channel API

```python
ch = await aw.subscribe("public-chat")

ch.bind("message", handler)           # listen for event
ch.bind_global(lambda e, d: ...)      # listen for all events on this channel
ch.unbind("message", handler)         # remove listener
await ch.publish("message", data)     # publish via HTTP API → bool
await aw.publish("ch", "ev", data)    # top-level publish shortcut

ch.name        # "public-chat"
ch.subscribed  # True when server confirmed subscription
```

---

## Connection Events

```python
aw.bind("connecting",   lambda _: print("Connecting…"))
aw.bind("connected",    lambda _: print(f"Connected: {aw.socket_id}"))
aw.bind("disconnected", lambda _: print("Disconnected"))
aw.bind("error",        lambda e: print(f"Error: {e}"))
```

---

## Bad network

After a lost connection the package connects again by itself and never gives up. The wait grows from 1 to 30 seconds and is partly random. Then it subscribes again, signs the user in again and gets the events it missed. A dead connection is noticed after about 40 seconds. `listen()` keeps running all the time.

When your program knows that the network is back, for example after a laptop was asleep, it need not wait for the next try:

```python
await aw.check_connection()  # True when the connection works; if not, it connects again now
```

`subscribe()` waits until the connection is open. To wait not longer than 10 seconds:

```python
try:
    await asyncio.wait_for(aw.subscribe("public-chat"), 10)
except asyncio.TimeoutError:
    print("Offline. The channel is subscribed as soon as the connection is open.")

ch = aw.channel("public-chat")
```

With `max_retries` above 0 the package stops after so many tries. Then `listen()` returns, and a waiting `subscribe()` raises `ConnectionError`.

A channel or `aw.user` gets `error` when your auth endpoint cannot be reached; the package asks again. Only a refusal, such as 403, is final.

An error in your own event function goes to the log `amarwave`, and the connection stays.

---

## Private & Presence Channels

```python
# Client-side HMAC auth (app_secret required)
aw = AmarWave(app_key="KEY", app_secret="SECRET")
ch = await aw.subscribe("private-orders")    # auto-signed
ch = await aw.subscribe("presence-room-1")  # auto-signed

# Server-side auth (omit app_secret, provide auth_endpoint)
aw = AmarWave(
    app_key       = "KEY",
    auth_endpoint = "https://yourapp.com/api/broadcasting/auth",
    auth_headers  = {"Authorization": f"Bearer {token}"},
)
ch = await aw.subscribe("private-orders")
```

---

## Who is online, client events and missed events

```python
room = await aw.subscribe("presence-room")

room.bind("subscribed", lambda _: print(room.member_count, room.members, room.me))
room.bind("member_added", lambda m: print("Joined", m["user_id"], m["user_info"]))
room.bind("member_removed", lambda m: print("Left", m["user_id"]))

# In an async function, after you joined
await room.send_client_event("typing", {"on": True})
room.bind("client-typing", lambda data: print(data["on"]))
```

`send_client_event` sends to the other members without your server. It works on `private-` and `presence-` channels and gives `False` when you are not subscribed yet.

After a lost connection the package joins your channels again and gets the events it missed. AmarWave keeps about the last 500 events of a channel, for up to 24 hours.

## Send to one user

```python
# Your server: aw has the app_secret
@app.post("/broadcasting/user-auth")
async def user_auth(body: dict, user=Depends(current_user)):
    return aw.authenticate_user(body["socket_id"], {"id": str(user.id), "name": user.name})

await aw.send_to_user("42", "new-order", {"total": 90})
await aw.disconnect_user("42")
```

Take the user from your own login, never from the request: whoever gets a signature for user 42 also gets the messages of user 42.

`disconnect_user` closes every connection of the user on all devices, and the package does not reconnect by itself. The user can sign in again, unless your server refuses it.

A Python client can sign in too. It asks `user_auth_endpoint`, with `auth_headers`:

```python
aw.user.bind("new-order", lambda order: print(order))
await aw.signin()
```

## Audio and video calls

```python
# The page asks this address before a call
@app.post("/call/auth")
async def call_auth(body: dict, user=Depends(current_user)):
    if not all(may_call(user, user_id) for user_id in body.get("to", [])):  # your own rule
        raise HTTPException(403)
    return aw.authorize_call(body, user.id)
```

Check everybody in `to`: without this, any user of yours can ring any other. Take the user from your own login, never from the request. The page uses `amarwave-js/calls` from [`amarwave-js`](https://www.npmjs.com/package/amarwave-js). Turn on calls in the dashboard first. [See the guide](https://amarwave.com/docs/calls-guide).

## Cache channels

Put `cache-` in front of a channel name, or `private-cache-` and `presence-cache-`. AmarWave keeps the last event for 30 minutes, and a new subscriber gets it at once. If there is none, you get `cache_miss`.

```python
price = await aw.subscribe("cache-price")
price.bind("update", lambda data: print(data))
price.bind("cache_miss", lambda _: print("No price yet"))
```

## Django Integration

```python
import asyncio
from amarwave import AmarWave

# One-shot publish from a sync Django view
def notify_user(user_id: int, message: str) -> bool:
    async def _publish() -> bool:
        aw = AmarWave(app_key="KEY", app_secret="SECRET")
        return await aw.publish(f"private-user-{user_id}", "notification", {"message": message})
    return asyncio.run(_publish())
```

---

## FastAPI Integration

```python
from contextlib import asynccontextmanager
from fastapi import FastAPI
from amarwave import AmarWave

aw = AmarWave(app_key="KEY", app_secret="SECRET")

@asynccontextmanager
async def lifespan(app: FastAPI):
    ch = await aw.subscribe("public-updates")
    ch.bind("message", lambda d: print(d))
    yield
    await aw.disconnect()

app = FastAPI(lifespan=lifespan)

@app.post("/notify")
async def notify(message: str):
    await aw.publish("public-updates", "message", {"text": message})
    return {"ok": True}
```

---

## Requirements

- Python 3.10+
- `websockets >= 12.0`
- `httpx >= 0.27.0`

---

## License

MIT © AmarWave
