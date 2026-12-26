"""A local HTTPS proxy that can cut or freeze every connection through it.

It only forwards encrypted bytes. With an upstream proxy (the cloud session) it
goes through that one, else straight to the host."""

from __future__ import annotations

import asyncio
import base64
import contextlib
from urllib.parse import unquote, urlsplit


class FaultProxy:
    def __init__(self, upstream: str | None) -> None:
        self._up = urlsplit(upstream) if upstream else None
        self._flow = asyncio.Event()
        self._flow.set()
        self._open: set[asyncio.StreamWriter] = set()
        self.port = 0

    async def start(self) -> None:
        server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        self.port = server.sockets[0].getsockname()[1]
        self._server = server

    def cut(self) -> int:
        n = len(self._open)
        for w in list(self._open):
            w.transport.abort()
        return n

    def freeze(self) -> None:
        self._flow.clear()

    def thaw(self) -> None:
        self._flow.set()

    async def _dial(
        self, target: str
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if self._up is None:
            host, port = target.rsplit(":", 1)
            return await asyncio.open_connection(host, int(port))
        r, w = await asyncio.open_connection(self._up.hostname, self._up.port)
        head = f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
        if self._up.username:
            user = unquote(self._up.username)
            pair = f"{user}:{unquote(self._up.password or '')}"
            head += f"Proxy-Authorization: Basic {base64.b64encode(pair.encode()).decode()}\r\n"
        w.write((head + "\r\n").encode())
        answer = await r.readuntil(b"\r\n\r\n")
        if b" 200" not in answer.split(b"\r\n", 1)[0]:
            w.close()
            raise ConnectionError("upstream proxy refused")
        return r, w

    async def _client(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        self._open.add(w)
        far = None
        try:
            head = await r.readuntil(b"\r\n\r\n")
            method, target, _ = head.split(b"\r\n", 1)[0].decode().split(" ", 2)
            if method != "CONNECT":
                w.write(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
                return
            await self._flow.wait()
            far_r, far = await self._dial(target)
            self._open.add(far)
            w.write(b"HTTP/1.1 200 OK\r\n\r\n")
            await asyncio.gather(self._pump(r, far), self._pump(far_r, w))
        except (OSError, asyncio.IncompleteReadError, ConnectionError, ValueError):
            pass
        finally:
            for x in (w, far):
                if x is not None:
                    self._open.discard(x)
                    with contextlib.suppress(Exception):
                        x.close()

    async def _pump(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        while data := await r.read(65536):
            await self._flow.wait()
            w.write(data)
            await w.drain()
        w.close()
