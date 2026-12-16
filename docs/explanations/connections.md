# Connections

A `Connection` is a link to a device. A controller takes its connections as constructor
arguments. FastCS opens them before constructing the controller, and closes them when
the application stops.

## Built-in connections

| Connection | Link | Install |
|---|---|---|
| `IPConnection` | TCP | included |
| `SerialConnection` | Serial port | included; on Windows `pip install "fastcs[serial]"` |
| `HTTPConnection` | HTTP | `pip install "fastcs[http]"` |

`IPConnection` and `SerialConnection` exchange text messages that end with a
terminator, `\r\n` by default:

```python
connection = IPConnection("10.0.0.5", 4000, terminator="\r\n", timeout=5.0)

await connection.write("R=5")  # sends "R=5\r\n"
reply = await connection.query("R?")  # sends "R?\r\n", returns the reply without "\r\n"
```

For binary protocols, `write_bytes` and `query_bytes` send raw bytes without a
terminator. A call that takes longer than `timeout`, or a query's own `timeout=`,
raises `TimeoutError` and by default fails only that call, as a busy device may just be
silent. A reply that arrives after that goes to `unexpected`, or is taken as the reply
to the next query if one is already waiting, and part of a reply is dropped when the
next call is sent. A device whose replies must stay in step, such as a binary protocol, can set
`disconnect_after_timeouts` to 1, so a timeout reconnects instead. If the link fails, such as the device
closing the socket or a serial adapter being unplugged, the connection is marked down,
whether or not a call is waiting, and the call raises an `OSError`, such as
`ConnectionError`.

Both read everything the device sends in the background, so they can also take
messages the device sends unprompted, and replies of several lines:

```python
async def on_manual(line: str) -> None:
    await mode.update("manual")

# Lines starting "*manual" go to on_manual instead of being read as a reply
connection.add_handler("*manual", on_manual)

# Sends "tapeleft", returns ["*tape:12,40", "*ready:00,00,00"]
lines = await connection.query_until("tapeleft", until="*ready")

# A move that takes up to 2 minutes
await connection.query_until("xpeel:41", until="*ready", timeout=150)
```

A handler runs in its own task, so it can query, but not while the connection is down,
such as on the ping reply during a reconnect: that query raises `DisconnectedError`,
which is logged as a warning.

A line that no handler or query takes is logged by `unexpected`, which a subclass can
override.

`HTTPConnection` talks to a device with a JSON API. `get`, `put`, `post` and `delete`
take a path relative to its `url`, send JSON, and return the parsed reply. An error
status raises `httpx.HTTPStatusError`. For replies that aren't JSON, `request` returns
the raw response:

```python
connection = HTTPConnection("http://10.0.0.5:8000/api", timeout=5.0)

await connection.put("/rate", json=5)
rate = await connection.get("/rate")
```

It raises `TimeoutError` when the device doesn't answer in time, and leaves the link
open, as one slow request doesn't mean the server has gone. It raises `ConnectionError`
when the server can't be reached, and closes the link so later calls raise
`DisconnectedError`.

## When the link goes down

A connection marks the IO methods whose failure means the link has gone with
`@disconnect_on`:

```python
from fastcs.connections import Connection, disconnect_on


class EigerConnection(Connection):
    disconnect_after_timeouts = 3
    ...

    @disconnect_on(ConnectionError, TimeoutError)
    async def get(self, key: str) -> Any:
        return await self.client.get(f"/detector/{key}")
```

If the method raises a `DisconnectedError` or one of the listed exceptions, the
connection is marked down and the exception carries on to the caller. Bare
`@disconnect_on` only lists `DisconnectedError`, so list `ConnectionError` too if it
means the link has gone.

If `TimeoutError` is listed, directly or through a base class like `OSError`, timeouts
are counted: the connection is marked down after `disconnect_after_timeouts` in a row,
1 by default, and any call that works starts the count again. If it is `None`,
timeouts never mark the connection down.

While it's down, decorated methods raise `DisconnectedError` without touching the
device, except when called from the connection's own `connect()` or `introspect()` while
FastCS reconnects it. Other exceptions, like an error reply from the device, leave the
link alone. The built-in connections already decorate their IO methods.

When a connection is marked down, FastCS:

1. Sets `connected` to `False` on every controller holding it, and pauses their scans.
2. Waits for the connections it `depends_on` to be up, then calls `close()`, `connect()`
   and `introspect()`. The first try is straight away, and later ones are
   `reconnect_period` seconds apart.
3. Once that works and the introspection's structure is unchanged, marks the connection
   up, sets `connected` back to `True`, re-runs the controllers' `ONCE` scans and
   resumes the others.
4. After `reconnect_attempts` failed tries, stops with a `ReconnectFailedError`.

If the new introspection has different fields or keys from the one the controllers were
built from, FastCS stops with an `IntrospectionMismatchError`. By default changed values
are fine.

Both are a `FastCSError`: FastCS shuts down, so that it can be restarted and build its
controllers again.

### Detecting a changed device

After each reconnect, FastCS calls the connection's `introspection_changed()` with the
new introspection. By default it compares only the shape: dataclass and model fields,
dict keys and list lengths. Values are left out, so readings or counters in the
introspection don't stop FastCS on every reconnect.

The shape isn't always enough. A device that reports a parameter's type as a string, or
its enum choices as a list, can change those without changing the shape, leaving
controllers with the wrong attributes. Override `introspection_changed()` to compare
more, using `self.introspection` for the original:

```python
class OdinConnection(HTTPConnection[OdinIntrospection]):
    def introspection_changed(self, introspection: OdinIntrospection) -> bool:
        # Parameter types matter as well as names
        return introspection.parameters != self.introspection.parameters
```

Return `True` to stop with an `IntrospectionMismatchError`.

### Connections the device talks on

A connection that listens for what the device sends, rather than only asking, runs
its listening loop with `start_task`. FastCS cancels it before `close()`, including
before each reconnect. When the loop finds the link has gone, it calls `link_lost()`,
which marks the connection down:

```python
class EventConnection(Connection):
    async def connect(self) -> None:
        self._stream = await open_stream(self.url)
        self.start_task(self._listen())

    async def _listen(self) -> None:
        try:
            async for event in self._stream:
                ...
        except ConnectionError as e:
            self.link_lost(e)
```

For a library that reports a lost link with a callback, often from a thread of its own,
pass it `link_lost`, which is safe to call from any thread:

```python
client.on_disconnect = connection.link_lost
```

### Checking the device answers

Opening a link doesn't always mean the device is there. A serial port opens whether or
not a device is plugged in and on, and a device behind a terminal server such as a Moxa
can be off while the TCP link to the server opens fine. FastCS would then mark the
connection up, the next call would fail, and it would cycle down and up again without
using up `reconnect_attempts`.

For these devices, set `ping_query` on `IPConnection` or `SerialConnection` to a query
the device always answers. `connect()` sends it once the link is open, and fails if
nothing comes back within `timeout`, so a reconnect only works once the device itself
answers. Any line back counts, even one a handler takes.
Set it on a subclass for every instance, or in a connection's block in `fastcs.yaml`
for just that one:

```python
class MyDeviceConnection(SerialConnection):
    ping_query = "*IDN?"
```

```yaml
connections:
  connection:
    ip: 10.0.0.5
    port: 4001
    ping_query: "*IDN?"
```

### Reconnect settings

Each connection's block in `fastcs.yaml` can set how it reconnects:

```yaml
connections:
  connection:
    ip: 10.0.0.5
    port: 4000
    reconnect_attempts: 5
    reconnect_period: 2.0
```

`reconnect_attempts: 0` or `null` means stop as soon as the connection goes down. That
is the default for a connection class that doesn't set its own, which it does with:

```python
class EigerConnection(Connection):
    reconnect_attempts = 20
    reconnect_period = 3.0
```

A class that sets `reconnect_attempts` must set `reconnect_period` too, or defining it
raises a `TypeError`. In Python, set them on one connection with `set_reconnect`, which
returns the connection. `disconnect_after_timeouts` is optional, and keeps the class's
value if it's left out, while `None` means timeouts never mark it down:

```python
connection = IPConnection("10.0.0.5", 4000).set_reconnect(
    attempts=5, period=2.0, disconnect_after_timeouts=3
)
```

| Connection | `reconnect_attempts` | `reconnect_period` |
|---|---|---|
| `Connection` | `None` | `None` |
| `IPConnection` | 30 | 2.0 |
| `HTTPConnection` | 60 | 5.0 |
| `SerialConnection` | 10 | 1.0 |

`disconnect_after_timeouts`, also settable in `fastcs.yaml`, is how many timeouts in a
row mean the link has gone, or `null` for never. It is 1 unless a class sets it, and a
number must be at least 1. It only applies to methods whose `@disconnect_on` lists
`TimeoutError`. `HTTPConnection` sets it to 3, as a slow request doesn't mean the server
has gone. `IPConnection` and `SerialConnection` set it to `None`, so a timeout only
fails that query, but a device that is never slow can set it to mark the connection
down after a few timeouts in a row.

### Which controllers a connection belongs to

FastCS finds the controllers to mark down by the connection each one is given, so:

- The controller that uses a connection is given it, as
  `super().__init__(connection=connection)`, and passes it to any sub controllers that
  need it, which are given it too.
- Each controller holds at most one connection.
- Every connection a controller holds was opened by FastCS, from the top-level
  controller's arguments or discovered for them.

FastCS raises a `ValueError` at startup if any of these is broken.

## Discovered connections

Some devices report where other links are, like Odin reporting the port of its meta
writer. `introspect()` can return a `ConnectionSpec` for each of these alongside the
description, and the connection's class declares each one by name:

```python
from fastcs.connections import Connection, ConnectionSpec, Introspection


class OdinConnection(Connection[OdinIntrospection]):
    meta: MetaWriterConnection

    async def introspect(self) -> Introspection[OdinIntrospection]:
        info = OdinIntrospection(await self.get("/api/tree"))
        meta = ConnectionSpec("meta", MetaWriterConnection, port=info.meta_port)
        return Introspection(info, subconnections=[meta])
```

FastCS opens each one and sets it as the attribute of that name on the connection that
discovered it, here `odin.meta`, which a controller passes on to the sub controller
that uses it:

```python
class OdinController(Controller[OdinConnection]):
    def __init__(self, connection: OdinConnection) -> None:
        super().__init__(connection=connection)
        self.META = MetaWriterController(connection=connection.meta)
```

- It's opened after the connections that are given. It can discover connections of
  its own, set on it the same way, e.g. `odin.meta.x`.
- FastCS raises a `ValueError` if `introspect()` returns one its class doesn't declare,
  or leaves out one it declares, unless that is hinted `X | None`, which is set to
  `None`.
- It's independent of the connection that discovered it, so it only goes down when its
  own IO fails. Set `depends_on` on its class if it needs its parent to be up first.
- It's opened after the connections that are given, so none of those can depend on
  it. If a given connection's `depends_on` matches the type of a subconnection that is
  declared, FastCS raises a `ValueError` before opening anything.
- It uses its class's reconnect settings.
- If a reconnect discovers a different spec, such as a new port, FastCS stops with an
  `IntrospectionMismatchError`.
