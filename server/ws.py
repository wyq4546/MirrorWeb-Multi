"""零依赖的 WebSocket 服务端实现（RFC 6455）。

只实现浏览器需要的子集：文本帧、二进制帧、分片续帧、Ping/Pong、关闭握手。
不支持扩展协商（permessage-deflate）与子协议协商。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import struct

GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONTINUATION = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA

DEFAULT_MAX_PAYLOAD = 16 * 1024 * 1024


class WebSocketError(Exception):
    """WebSocket 协议或传输错误。"""


class WebSocketClosed(WebSocketError):
    """对端已关闭连接。"""

    def __init__(self, code: int = 1006, reason: str = "") -> None:
        self.code = code
        self.reason = reason
        super().__init__(f"websocket closed ({code}) {reason}".strip())


def accept_key(client_key: str) -> str:
    digest = hashlib.sha1(client_key.strip().encode("ascii") + GUID).digest()
    return base64.b64encode(digest).decode("ascii")


def _header_value(head: str, name: str) -> str:
    lowered = name.lower()
    for line in head.split("\r\n")[1:]:
        if not line:
            continue
        key, _, value = line.partition(":")
        if key.strip().lower() == lowered:
            return value.strip()
    return ""


class WebSocket:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                 *, max_payload: int = DEFAULT_MAX_PAYLOAD) -> None:
        self._reader = reader
        self._writer = writer
        self._max_payload = max_payload
        self._write_lock = asyncio.Lock()
        self._closed = False
        self._close_code = 1006
        self._close_reason = ""

    @property
    def closed(self) -> bool:
        return self._closed

    async def send_text(self, text: str) -> None:
        await self._send(OP_TEXT, text.encode("utf-8"))

    async def send_bytes(self, data: bytes) -> None:
        await self._send(OP_BINARY, data)

    async def ping(self, payload: bytes = b"") -> None:
        await self._send(OP_PING, payload[:125])

    async def _send(self, opcode: int, payload: bytes) -> None:
        if self._closed:
            raise WebSocketClosed(self._close_code, self._close_reason)
        header = bytearray()
        header.append(0x80 | opcode)
        size = len(payload)
        if size < 126:
            header.append(size)
        elif size < 65536:
            header.append(126)
            header += struct.pack("!H", size)
        else:
            header.append(127)
            header += struct.pack("!Q", size)
        async with self._write_lock:
            try:
                self._writer.write(bytes(header) + payload)
                await self._writer.drain()
            except (ConnectionError, RuntimeError) as exc:
                self._closed = True
                raise WebSocketClosed(1006, str(exc)) from exc

    async def receive(self) -> tuple[int, bytes]:
        """读取一条完整消息，返回 (opcode, payload)。对端关闭时抛 WebSocketClosed。"""
        fragments: list[bytes] = []
        message_opcode: int | None = None
        total = 0
        while True:
            fin, opcode, payload = await self._read_frame()
            if opcode in (OP_PING, OP_PONG, OP_CLOSE):
                if opcode == OP_PING:
                    await self._send(OP_PONG, payload[:125])
                elif opcode == OP_CLOSE:
                    await self._handle_close(payload)
                    raise WebSocketClosed(self._close_code, self._close_reason)
                continue
            if opcode == OP_CONTINUATION:
                if message_opcode is None:
                    raise WebSocketError("收到没有起始帧的续帧")
            else:
                if message_opcode is not None:
                    raise WebSocketError("上一条消息尚未结束")
                message_opcode = opcode
            total += len(payload)
            if total > self._max_payload:
                await self.close(1009, "message too big")
                raise WebSocketError("消息超过大小上限")
            fragments.append(payload)
            if fin:
                return message_opcode or OP_BINARY, b"".join(fragments)

    async def _read_frame(self) -> tuple[bool, int, bytes]:
        try:
            head = await self._reader.readexactly(2)
        except (asyncio.IncompleteReadError, ConnectionError) as exc:
            self._closed = True
            self._close_code = 1006
            raise WebSocketClosed(1006, str(exc)) from exc
        first, second = head[0], head[1]
        if first & 0x70:
            raise WebSocketError("不支持的 WebSocket 扩展")
        fin = bool(first & 0x80)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        try:
            if length == 126:
                length = struct.unpack("!H", await self._reader.readexactly(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", await self._reader.readexactly(8))[0]
            if length > self._max_payload:
                raise WebSocketError("帧超过大小上限")
            mask = await self._reader.readexactly(4) if masked else b""
            payload = await self._reader.readexactly(length) if length else b""
        except (asyncio.IncompleteReadError, ConnectionError) as exc:
            self._closed = True
            self._close_code = 1006
            raise WebSocketClosed(1006, str(exc)) from exc
        if masked:
            payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        return fin, opcode, payload

    async def _handle_close(self, payload: bytes) -> None:
        code = 1005
        reason = ""
        if len(payload) >= 2:
            code = struct.unpack("!H", payload[:2])[0]
            reason = payload[2:].decode("utf-8", "replace")
        self._close_code = code
        self._close_reason = reason
        try:
            await self._send_raw_close(code if code != 1005 else 1000)
        except (WebSocketError, ConnectionError):
            pass
        self._closed = True

    async def _send_raw_close(self, code: int) -> None:
        payload = struct.pack("!H", code)
        header = bytes([0x80 | OP_CLOSE, len(payload)]) + payload
        async with self._write_lock:
            self._writer.write(header)
            await self._writer.drain()

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if self._closed:
            return
        try:
            payload = struct.pack("!H", code) + reason.encode("utf-8")[:120]
            header = bytearray([0x80 | OP_CLOSE, len(payload)]) + payload
            async with self._write_lock:
                self._writer.write(bytes(header))
                await self._writer.drain()
        except (ConnectionError, RuntimeError):
            pass
        finally:
            self._closed = True
            self._close_code = code
            self._close_reason = reason
        try:
            self._writer.close()
        except (ConnectionError, RuntimeError):
            pass


async def upgrade(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                  head: str, *, max_payload: int = DEFAULT_MAX_PAYLOAD) -> WebSocket:
    """完成握手并返回 WebSocket；请求不是升级请求时抛 WebSocketError。"""
    request_line = head.split("\r\n", 1)[0]
    parts = request_line.split(" ")
    if len(parts) < 3 or parts[0].upper() != "GET":
        raise WebSocketError("升级请求必须是 GET")
    if "websocket" not in _header_value(head, "Upgrade").lower():
        raise WebSocketError("缺少 Upgrade: websocket")
    if "upgrade" not in _header_value(head, "Connection").lower():
        raise WebSocketError("缺少 Connection: Upgrade")
    key = _header_value(head, "Sec-WebSocket-Key")
    if not key:
        raise WebSocketError("缺少 Sec-WebSocket-Key")
    if _header_value(head, "Sec-WebSocket-Version") not in ("13", ""):
        raise WebSocketError("只支持 WebSocket 13")
    response = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept_key(key)}\r\n"
        "\r\n"
    )
    writer.write(response.encode("ascii"))
    await writer.drain()
    return WebSocket(reader, writer, max_payload=max_payload)
