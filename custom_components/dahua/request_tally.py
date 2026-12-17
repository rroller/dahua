"""How many requests each device has been sent, and what they asked for.

**Why this exists.** #603: two cameras stopped accepting logins, their owner
counted the Login and Logout lines in the cameras' own logs, and the count was
six and a half times what it had been ten weeks earlier. The camera's log has
no URLs and nothing here recorded what had been asked, so the only way to find
out which reads those were was to ask him for his version, his settings and his
capabilities and then work it out by hand. This is the missing half: the
diagnostics file now says what each device was asked, by name, over the last
ten minutes and the last hour.

**What is counted** is a request this integration sent, at the point it is
sent: after the read cache, which is the whole point, since a read answered
from the cache costs the device nothing. One count per request, however many
round trips the digest exchange took to make it, so a device that logs a login
per connection may show more lines than this shows requests. The two should
move together, and it is the names that are the answer.

**What is kept** is a name and a number. Never a value: a write is recorded as
the table it wrote to, and a URL's query is read only for `action` and `name`.
A request's name therefore carries nothing a device was told and nothing it
answered.

**And never a name somebody typed** (rroller on #1248). The `dahua.get_config`
service reads whatever table its caller names, and that name went into the
file verbatim. Passing a check for letters and digits does not make a string
a table. So a request made on a person's say-so is made inside
`custom_request()`, and is recorded as `(custom)` in place of its table: one
label, however many names were tried.

Held per device for the last hour in whole-minute buckets, and for at most
`MAX_NAMES_PER_DEVICE` distinct names, so it is small and bounded whatever is
asked and however often. Not persisted: it describes this run.

**The clock is the monotonic one.** These are elapsed windows, and the wall
clock can be corrected under them: two minutes backwards made
`tracked_for_minutes` negative and dropped the newest request from the ten
minute window.
"""

import contextvars
import time
from collections import Counter
from contextlib import contextmanager

WINDOW_MINUTES = 60
SHORT_WINDOW_MINUTES = 10

# What stands in for a table a person named.
CUSTOM = "(custom)"

# More distinct names than this on one device and the rest are counted
# together. Nothing the integration asks comes near it; it is there so that no
# path, present or future, can grow the file without limit.
MAX_NAMES_PER_DEVICE = 200
TOO_MANY = "other (more than %d names)" % MAX_NAMES_PER_DEVICE

_CUSTOM_REQUEST = contextvars.ContextVar("dahua_custom_request", default=False)


@contextmanager
def custom_request():
    """Requests made in here ask for something a person named.

    A context variable, because the request is not sent by the caller: `get`
    hands it to a shared task. A task copies the context it was created in,
    so the mark made here is the one the request is counted under.
    """
    token = _CUSTOM_REQUEST.set(True)
    try:
        yield
    finally:
        _CUSTOM_REQUEST.reset(token)


# device -> {"since": first minute seen, "total": int, "minutes": {minute: Counter}}
_TALLY: dict = {}


def _table(text: str) -> str:
    """`Lighting[0][1].Mode` -> `Lighting`."""
    for stop in ("[", "."):
        text = text.split(stop, 1)[0]
    return text


def request_name(url: str) -> str:
    """What a CGI URL asks for, without anything it carries.

    `/cgi-bin/configManager.cgi?action=getConfig&name=Lighting[0][1]`
        -> `configManager getConfig Lighting`
    `/cgi-bin/configManager.cgi?action=setConfig&ChannelTitle[0].Name=Porch`
        -> `configManager setConfig ChannelTitle`
    `/cgi-bin/coaxialControlIO.cgi?action=getStatus&channel=1`
        -> `coaxialControlIO getStatus`
    `/cgi-bin/snapshot.cgi?channel=1` -> `snapshot`

    Anything that does not look like one is `other`, so a name can never be a
    raw URL.
    """
    try:
        path, _, query = str(url).partition("?")
        endpoint = path.rstrip("/").rsplit("/", 1)[-1]
        if endpoint.endswith(".cgi"):
            endpoint = endpoint[: -len(".cgi")]
        if not endpoint or not endpoint.replace("_", "").isalnum():
            return "other"
        action = None
        tables = []
        written = None
        for pair in query.split("&") if query else ():
            key, _, value = pair.partition("=")
            if key == "action" and action is None:
                action = value
            elif key == "name":
                tables.append(_table(value))
            elif written is None and key not in ("channel", "httptype", "heartbeat"):
                written = _table(key)
        if action is None:
            return endpoint
        if not action.isalnum():
            return "%s other" % endpoint
        parts = [endpoint, action]
        if _CUSTOM_REQUEST.get():
            if tables or written:
                parts.append(CUSTOM)
        elif action.startswith("get"):
            parts.extend(table for table in tables if table.isalnum())
        elif action == "setConfig" and written and written.isalnum():
            parts.append(written)
        return " ".join(parts)
    except Exception:  # pylint: disable=broad-except
        # Counting must never be the reason a request was not made.
        return "other"


def rpc2_request_name(method, params=None) -> str:
    """`configManager.getConfig` with `{"name": "Encode"}` becomes
    `rpc2 configManager.getConfig Encode`; any other method is its own name."""
    name = "rpc2 %s" % (method if isinstance(method, str) else "other")
    # Only for the config manager, where `name` is a table. Elsewhere it can
    # be something a person typed, and no such thing is kept here.
    if (
        name.startswith("rpc2 configManager.")
        and isinstance(params, dict)
        and isinstance(params.get("name"), str)
    ):
        table = _table(params["name"])
        if _CUSTOM_REQUEST.get():
            name += " " + CUSTOM
        elif table.isalnum():
            name += " " + table
    return name


def _now() -> float:
    return time.monotonic()


def note(device, name: str, now=None) -> None:
    """Count one request to `device`. Nothing at all for a device with no key."""
    if device is None:
        return
    minute = int((_now() if now is None else now) // 60)
    tally = _TALLY.get(device)
    if tally is None:
        tally = _TALLY[device] = {
            "since": minute,
            "total": 0,
            "minutes": {},
            "names": set(),
            "refused": 0,
            "refused_minutes": {},
        }
    if name not in tally["names"]:
        if len(tally["names"]) >= MAX_NAMES_PER_DEVICE:
            name = TOO_MANY
        else:
            tally["names"].add(name)
    tally["total"] += 1
    bucket = tally["minutes"].get(minute)
    if bucket is None:
        bucket = tally["minutes"][minute] = Counter()
        for old in [m for m in tally["minutes"] if m <= minute - WINDOW_MINUTES]:
            del tally["minutes"][old]
    bucket[name] += 1


def note_refused(device, now=None) -> None:
    """Count one request `device` answered with a 401 to our credentials (#1182).

    A camera running out of sessions refused some reads while the regular
    update went on succeeding, and nothing counted them: `auth_refusals` is
    the budget that decides when to ask for new credentials, and any success
    on the host clears it. This is only a count and decides nothing.

    It counts the 401 a caller is left with. The challenge that opens an
    ordinary digest exchange is answered and never gets here.
    """
    tally = _TALLY.get(device)
    if tally is None:
        # Every request is noted before it is sent, so there is no refusal
        # to count on a device that has not been asked anything.
        return
    minute = int((_now() if now is None else now) // 60)
    tally["refused"] += 1
    minutes = tally["refused_minutes"]
    minutes[minute] = minutes.get(minute, 0) + 1
    for old in [m for m in minutes if m <= minute - WINDOW_MINUTES]:
        del minutes[old]


def _refused_in(tally: dict, minute: int, minutes: int) -> int:
    return sum(
        count
        for when, count in tally["refused_minutes"].items()
        if minute - minutes < when <= minute
    )


def _window(tally: dict, minute: int, minutes: int) -> dict:
    counted = Counter()
    for when, bucket in tally["minutes"].items():
        if minute - minutes < when <= minute:
            counted.update(bucket)
    # How much of the window there has actually been something to count in.
    covered = max(1, min(minutes, minute - tally["since"] + 1))
    total = sum(counted.values())
    return {
        "minutes_covered": covered,
        "total": total,
        "per_minute": round(total / covered, 2),
        "by_request": dict(
            sorted(counted.items(), key=lambda item: (-item[1], item[0]))
        ),
    }


def summary(device, now=None) -> dict:
    """What `device` has been asked, for the diagnostics file.

    Minutes are whole clock minutes and the current one is included, so the
    newest minute of each window is partial.
    """
    tally = _TALLY.get(device)
    if tally is None:
        return {"tracked": False}
    minute = int((_now() if now is None else now) // 60)
    return {
        "tracked": True,
        "tracked_for_minutes": minute - tally["since"] + 1,
        "total_since_start": tally["total"],
        "last_%d_minutes"
        % SHORT_WINDOW_MINUTES: _window(tally, minute, SHORT_WINDOW_MINUTES),
        "last_%d_minutes" % WINDOW_MINUTES: _window(tally, minute, WINDOW_MINUTES),
        # How many of those came back as a refused login (#1182).
        "refused_logins": {
            "total_since_start": tally["refused"],
            "last_%d_minutes"
            % SHORT_WINDOW_MINUTES: _refused_in(tally, minute, SHORT_WINDOW_MINUTES),
            "last_%d_minutes"
            % WINDOW_MINUTES: _refused_in(tally, minute, WINDOW_MINUTES),
        },
    }


def clear() -> None:
    _TALLY.clear()
