import asyncio

import pytest

from comrade.rfc2217 import Rfc2217Reader, Rfc2217Writer, open_rfc2217
from comrade.server import parse_endpoint


def test_reader_takes_telnet_out():
    r = Rfc2217Reader(None)
    # data, a doubled 0xFF, an option reply, and a SET-BAUDRATE answer split across two reads
    assert r.feed(b"ab\xff\xffc\xff\xfd\x2cd\xff\xfa\x2c\x65\x00\x01") == b"ab\xffcd"
    assert r.feed(b"\xc2\x00\xff\xf0ef") == b"ef"


def test_endpoint():
    assert parse_endpoint("rfc2217:127.0.0.1:47802") == {"transport": "rfc2217", "host": "127.0.0.1", "port": 47802}
    assert parse_endpoint("rfc2217://h:1")["transport"] == "rfc2217"
    assert parse_endpoint("tcp:h:1")["transport"] == "tcp"


@pytest.mark.asyncio
async def test_writer_escapes_and_sets_the_speed():
    got = bytearray()
    done = asyncio.Event()

    async def server(reader, writer):
        while True:
            b = await reader.read(4096)
            if not b:
                break
            got.extend(b)
            if got.endswith(b"\xff\xf0"):
                done.set()
        writer.close()
    srv = await asyncio.start_server(server, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    r, w = await open_rfc2217("127.0.0.1", port)
    w.write(b"x\xffy")
    await w.drain()
    await w.set_baud(115200)
    await asyncio.wait_for(done.wait(), 5)
    assert bytes(got) == b"\xff\xfb\x2c" + b"x\xff\xffy" + b"\xff\xfa\x2c\x01\x00\x01\xc2\x00\xff\xf0"
    w.close()
    srv.close()
