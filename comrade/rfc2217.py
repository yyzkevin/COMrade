"""
rfc2217.py - a serial line over TCP whose speed can be changed: the client side of RFC 2217 (Telnet COM Port
Control), as ser2net and other serial servers speak it. Only what COMrade needs: data both ways (0xFF doubled, as
Telnet wants) and SET-BAUDRATE. Everything else the server sends (option talk, its answers) is read and dropped.
"""

from __future__ import annotations

import asyncio

IAC, SB, SE = 255, 250, 240
WILL, WONT, DO, DONT = 251, 252, 253, 254
COM_PORT_OPTION = 44
SET_BAUDRATE = 1


class Rfc2217Reader:
    def __init__(self, raw: asyncio.StreamReader):
        self.raw = raw
        self.state = 0
        self.sb = bytearray()

    async def read(self, n: int = -1) -> bytes:
        while True:
            data = await self.raw.read(n if n and n > 0 else 65536)
            if not data:
                return b""
            out = self.feed(data)
            if out:
                return out

    def feed(self, data: bytes) -> bytes:
        """The data bytes in `data`, with Telnet's commands taken out."""
        out = bytearray()
        for c in data:
            st = self.state
            if st == 0:
                if c == IAC:
                    self.state = 1
                else:
                    out.append(c)
            elif st == 1:                       # after IAC
                if c == IAC:
                    out.append(IAC)
                    self.state = 0
                elif c == SB:
                    self.sb.clear()
                    self.state = 3
                elif c in (WILL, WONT, DO, DONT):
                    self.state = 2
                else:
                    self.state = 0
            elif st == 2:                       # the option of a WILL/WONT/DO/DONT
                self.state = 0
            elif st == 3:                       # inside SB ... IAC SE
                if c == IAC:
                    self.state = 4
                else:
                    self.sb.append(c)
            else:                               # IAC inside SB
                if c == SE:
                    self.state = 0
                else:
                    self.sb.append(c)
                    self.state = 3
        return bytes(out)


class Rfc2217Writer:
    def __init__(self, raw: asyncio.StreamWriter):
        self.raw = raw

    def write(self, data: bytes):
        self.raw.write(bytes(data).replace(b"\xff", b"\xff\xff"))

    async def drain(self):
        await self.raw.drain()

    def close(self):
        self.raw.close()

    async def wait_closed(self):
        await self.raw.wait_closed()

    def is_closing(self) -> bool:
        return self.raw.is_closing()

    def get_extra_info(self, *a, **kw):
        return self.raw.get_extra_info(*a, **kw)

    async def set_baud(self, baud: int):
        """Ask the server to run the serial port at `baud`."""
        value = int(baud).to_bytes(4, "big").replace(b"\xff", b"\xff\xff")
        self.raw.write(bytes([IAC, SB, COM_PORT_OPTION, SET_BAUDRATE]) + value + bytes([IAC, SE]))
        await self.raw.drain()


async def open_rfc2217(host: str, port: int):
    reader, writer = await asyncio.open_connection(host, port)
    writer.write(bytes([IAC, WILL, COM_PORT_OPTION]))
    await writer.drain()
    return Rfc2217Reader(reader), Rfc2217Writer(writer)
