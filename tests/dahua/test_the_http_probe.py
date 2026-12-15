"""`_async_probe_http` against a real socket.

It decides whether a device that failed one poll is worth a second, so what it
must get right is the wedged one: a Dahua that has stopped serving still accepts
a connection on every port, and sends nothing.
"""

import asyncio

import pytest

from custom_components.dahua.host import _async_probe_http


async def _serve(reply, requests):
    async def handle(reader, writer):
        requests.append(await reader.readuntil(b"\r\n\r\n"))
        if reply is None:
            await reader.read()
        else:
            writer.write(reply)
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


@pytest.mark.parametrize(
    "reply,expected",
    [
        (b"HTTP/1.1 200 OK\r\n\r\n", True),
        (b"HTTP/1.1 401 Unauthorized\r\n\r\n", True),
        (b"HTTP/1.1 404 Not Found\r\n\r\n", True),
        (b"HTTP/1.1 200 OK\r\n\r\nHTTP/1.1 200 OK\r\n\r\n", True),
        (b"\x20\x00\x00\x00DHIP\x00\x00", False),
        (b"", False),
        (None, False),
    ],
    ids=["ok", "401", "404", "doubled", "not http", "closed", "wedged"],
)
async def test_only_a_web_server_counts(socket_enabled, reply, expected):
    requests = []
    server, port = await _serve(reply, requests)
    async with server:
        assert (
            await _async_probe_http("127.0.0.1", port, False, timeout=0.3) is expected
        )

    assert requests == [
        b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
    ], "no credentials"


async def test_a_closed_port_is_not_a_web_server(socket_enabled):
    server, port = await _serve(b"", [])
    server.close()
    await server.wait_closed()

    assert not await _async_probe_http("127.0.0.1", port, False, timeout=0.3)


async def test_https_is_spoken_where_it_is_asked_for(socket_enabled):
    """A plain web server does not complete a handshake."""
    server, port = await _serve(b"HTTP/1.1 200 OK\r\n\r\n", [])
    async with server:
        assert not await _async_probe_http("127.0.0.1", port, True, timeout=0.3)
