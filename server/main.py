"""MirrorWeb 服务端主程序。

HTTP 静态服务 + WebSocket 指令通道 + 帧/音频泵，全部跑在单个 asyncio 事件循环里；
阻塞式的核心调用（ctypes）放在独立工作线程，通过线程安全的 sink 回到事件循环。

二进制下行帧（server → browser）：

    0x01 视频 JPEG   [u8 type][u16 w][u16 h][u64 timestamp_100ns][jpeg...]
    0x02 音频 PCM    [u8 type][u32 rate][u16 channels][u16 bits][u64 seq][pcm...]
    0x03 截图 JPEG   [u8 type][u16 w][u16 h][jpeg...]

其余状态、事件与错误使用文本 JSON。
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import logging
import mimetypes
import os
import shutil
import struct
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from PIL import Image

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server import config as config_module
from server import diagnostics
from server.bridge import BridgeError, BridgeManager
from server.core import Core, CoreError, Frame
from server.ws import OP_TEXT, WebSocket, WebSocketClosed, WebSocketError, upgrade

LOG = logging.getLogger("mirrorweb")

FRAME_VIDEO = 0x01
FRAME_AUDIO = 0x02
FRAME_SCREENSHOT = 0x03
# Opt-in device channel: the timestamp is the host capture start in Unix ms.
FRAME_INTERACTIVE = 0x04
FRAME_AVC_KEY = 0x05
FRAME_AVC_DELTA = 0x06

MAX_HTTP_HEAD = 64 * 1024


# --------------------------------------------------------------------------- #
# 线程安全 sink
# --------------------------------------------------------------------------- #

class LatestSink:
    """只保留最新一项（视频帧用，天然丢旧帧）。"""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._lock = threading.Lock()
        self._item: Any = None
        self._event = asyncio.Event()

    def put(self, item: Any) -> None:
        with self._lock:
            self._item = item
        self._loop.call_soon_threadsafe(self._event.set)

    async def take(self) -> Any:
        while True:
            await self._event.wait()
            self._event.clear()
            with self._lock:
                item, self._item = self._item, None
            if item is not None:
                return item


class QueueSink:
    """有界队列（音频用，满了丢最旧）。"""

    def __init__(self, loop: asyncio.AbstractEventLoop, maxlen: int = 96) -> None:
        self._loop = loop
        self._lock = threading.Lock()
        self._items: deque = deque(maxlen=maxlen)
        self._event = asyncio.Event()

    def put(self, item: Any) -> None:
        with self._lock:
            self._items.append(item)
        self._loop.call_soon_threadsafe(self._event.set)

    async def drain(self) -> list:
        while True:
            await self._event.wait()
            self._event.clear()
            with self._lock:
                if not self._items:
                    continue
                items = list(self._items)
                self._items.clear()
            return items


# --------------------------------------------------------------------------- #
# 会话
# --------------------------------------------------------------------------- #

@dataclass
class Session:
    handle: int
    udid: str
    wireless: bool
    max_long_edge: int
    max_fps: int
    jpeg_quality: int
    browser_audio: bool
    interactive: bool = False
    avc: bool = False
    refresh: threading.Event = field(default_factory=threading.Event)
    presented: asyncio.Event = field(default_factory=asyncio.Event)
    pending_stamp: int | None = None
    stop: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    started_at: float = field(default_factory=time.time)
    frames_sent: int = 0
    bytes_sent: int = 0
    last_copy: float = 0.0
    last_change: float = 0.0
    encoded: int = 0
    painted: int = 0
    ack_timeouts: int = 0
    rejected_copies: int = 0
    encode_ms: float = 0.0
    backup: Any = None
    backup_frame: tuple | None = None
    backup_count: int = 0
    phone_audio: bool = False
    native_time: float = field(default_factory=time.monotonic)


def encode_jpeg(frame: Frame, quality: int) -> bytes:
    if not frame.bgra:
        raise ValueError(f"不支持的像素格式 {frame.pixel_format}")
    image = Image.frombytes("RGB", (frame.width, frame.height), frame.data,
                           "raw", "BGRX", frame.stride or frame.width * 4, 1)
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=quality, optimize=False)
    return buffer.getvalue()


# --------------------------------------------------------------------------- #
# 服务
# --------------------------------------------------------------------------- #

class MirrorService:
    def __init__(self, cfg: config_module.AppConfig, loop: asyncio.AbstractEventLoop,
                 owner=None, device_id: str = "") -> None:
        self.owner = owner
        self.device_id = device_id
        self.channels = {}
        self.cfg = cfg
        self.loop = loop
        self.core = owner.core if owner else Core(cfg.runtime.root, cfg.runtime.core_dll.name)
        self.bridge = BridgeManager(
            cfg.runtime.bridge_exe, cfg.runtime.ddi_dir, cfg.control.rate_hz,
            on_event=self._on_bridge_event, on_log=lambda text: LOG.info("%s", text))
        self.clients: dict[int, WebSocket] = {}
        self._client_seq = 0
        self.session: Session | None = None
        self.video_sink = LatestSink(loop)
        self.audio_sink = QueueSink(loop)
        self._pump_tasks: list[asyncio.Task] = []
        self._ticker: asyncio.Task | None = None
        self.receiver_running = False

    # ------------------------------------------------------------------ #
    # 广播
    # ------------------------------------------------------------------ #
    async def broadcast_text(self, message: dict) -> None:
        if not self.clients:
            return
        payload = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        for client in list(self.clients.values()):
            try:
                await client.send_text(payload)
            except (WebSocketError, ConnectionError):
                self._drop(client)

    async def send_text(self, ws: WebSocket, message: dict) -> None:
        try:
            await ws.send_text(json.dumps(message, ensure_ascii=False, separators=(",", ":")))
        except (WebSocketError, ConnectionError):
            self._drop(ws)

    async def broadcast_bytes(self, payload: bytes) -> None:
        for client in list(self.clients.values()):
            try:
                await client.send_bytes(payload)
            except (WebSocketError, ConnectionError):
                self._drop(client)

    def _drop(self, ws: WebSocket) -> None:
        for key, value in list(self.clients.items()):
            if value is ws:
                self.clients.pop(key, None)

    # ------------------------------------------------------------------ #
    # 桥接器事件（来自读取线程）
    # ------------------------------------------------------------------ #
    def _on_bridge_event(self, event: dict) -> None:
        diagnostics.record("bridge", self.device_id, phase=event.get("event"), code=event.get("code"))
        self.loop.call_soon_threadsafe(
            lambda: asyncio.ensure_future(self.broadcast_text({"type": "bridge", "event": event})))

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    def start(self) -> None:
        self._ensure_host_companions()
        self.core.initialize()
        LOG.info("核心已初始化，API v%s", self.core.api_version())

    def _ensure_host_companions(self) -> None:
        """确保核心能在「进程主模块目录」找到它的两个伴生组件。

        iPhoneMirror.Core.dll 用 ``GetModuleFileNameW(nullptr)`` 定位伴生文件，取的是
        宿主进程主模块路径而不是 DLL 自己的路径。我们的宿主是 python.exe，因此
        ``iPhoneMirror.UsbConfigurationSwitch.exe`` 与 ``tools/iUsbBridge.exe`` 必须补到
        解释器目录，否则投屏会在 ``USB configuration helper is missing`` /
        ``Native AirPlay system orientation is unavailable`` 处失败。
        """
        host = Path(sys.executable).resolve().parent
        runtime = self.cfg.runtime.root
        missing: list[str] = []

        for name in ("iPhoneMirror.UsbConfigurationSwitch.exe", "libusb0.dll"):
            source = runtime / name
            target = host / name
            if not source.is_file():
                continue
            if target.is_file() and target.stat().st_size == source.stat().st_size:
                continue
            try:
                shutil.copy2(source, target)
                LOG.info("已复制伴生文件 %s → %s", name, host)
            except OSError as exc:
                missing.append(f"{name}（复制失败: {exc}）")

        tools_source = runtime / "tools"
        tools_link = host / "tools"
        if tools_source.is_dir() and not tools_link.exists():
            try:
                os.symlink(tools_source, tools_link, target_is_directory=True)
                LOG.info("已建立 tools 联接 → %s", tools_source)
            except OSError:
                # 目录联接（junction）不需要管理员权限，符号链接需要；优先退回到 mklink /J。
                try:
                    subprocess.run(
                        ["cmd", "/c", "mklink", "/J", str(tools_link), str(tools_source)],
                        capture_output=True, text=True, check=True)
                    LOG.info("已建立 tools 联接 → %s", tools_source)
                except (OSError, subprocess.CalledProcessError) as exc:
                    missing.append(f"tools/（联接失败: {exc}）")

        if tools_source.is_dir() and tools_link.exists():
            try:
                if tools_link.resolve() != tools_source.resolve():
                    missing.append("tools/（存在但未指向运行时）")
            except OSError as exc:
                missing.append(f"tools/（无法校验: {exc}）")

        if missing:
            LOG.warning(
                "宿主目录缺少核心伴生组件，投屏可能失败：%s。请运行 python scripts/prepare_host.py",
                "；".join(missing))

    async def serve_device(self, ws, uid):
        # A socket owns its channel. Never attach a second controller implicitly.
        if uid in self.channels or (self.session and self.session.udid == uid) or (
                self.bridge.running and self.bridge.snapshot()["info"].get("udid") in (uid, "", None)):
            await self.send_text(ws, {"type":"busy", "message":"设备已在其他页面打开"})
            return
        channel = MirrorService(self.cfg, self.loop, self, uid)
        diagnostics.record("channel_open", uid)
        self.channels[uid] = channel
        channel.start_ticker()
        try:
            await channel.serve_ws(ws)
        finally:
            diagnostics.record("channel_close", uid)
            channel.close_channel()
            self.channels.pop(uid, None)

    def close_channel(self):
        if self._ticker:
            self._ticker.cancel()
        self.stop_session()
        if self.bridge.running:
            self.bridge.stop()

    async def shutdown(self) -> None:
        for channel in list(self.channels.values()):
            channel.close_channel()
        self.stop_session()
        try:
            self.bridge.stop()
        except Exception:  # noqa: BLE001 - 退出阶段尽力而为
            LOG.debug("停止桥接器时出错", exc_info=True)
        try:
            self.core.stop_receiver()
        except Exception:  # noqa: BLE001
            LOG.debug("停止接收端时出错", exc_info=True)
        for task in self._pump_tasks:
            task.cancel()
        if self._ticker is not None:
            self._ticker.cancel()
        try:
            self.core.shutdown()
        except Exception:  # noqa: BLE001
            LOG.debug("核心关闭时出错", exc_info=True)

    # ------------------------------------------------------------------ #
    # 设备
    # ------------------------------------------------------------------ #
    def list_devices(self, refresh_metadata: bool = False) -> list[dict]:
        devices = self.core.devices(refresh_metadata=refresh_metadata)
        try:
            wireless = self.core.wireless_devices()
        except CoreError:
            wireless = []
        known = {item["udid"] for item in devices}
        for item in wireless:
            if item["udid"] not in known:
                item = dict(item)
                item["connectionType"] = item.get("connectionType") or "AirPlay"
                devices.append(item)
        return devices

    # ------------------------------------------------------------------ #
    # 会话
    # ------------------------------------------------------------------ #
    def start_session(self, *, udid: str, wireless: bool = False,
                      max_long_edge: int | None = None, max_fps: int | None = None,
                      jpeg_quality: int | None = None, browser_audio: bool | None = None,
                      local_audio: bool | None = None, interactive: bool = False,
                      avc: bool = False, phone_audio: bool = True) -> Session:
        if self.session is not None:
            raise RuntimeError("已有投屏会话在进行")
        if udid in self.channels or (self.device_id and self.device_id != udid):
            raise RuntimeError("设备已占用或通道不匹配")
        self.video_sink = LatestSink(self.loop)
        self.audio_sink = QueueSink(self.loop)
        video = self.cfg.video
        audio = self.cfg.audio
        compatibility = video.usb_compatibility and not wireless
        options = Core.make_options(
            usb_compatibility=compatibility,
            fps=60 if interactive and not wireless else 0,
            play_audio=audio.local_windows_playback if local_audio is None else local_audio)
        handle = self.core.create_session(udid, options, wireless=wireless)
        session = Session(
            handle=handle,
            udid=udid,
            wireless=wireless,
            max_long_edge=max_long_edge or video.max_long_edge,
            max_fps=max_fps or video.max_fps,
            jpeg_quality=jpeg_quality or video.jpeg_quality,
            browser_audio=audio.browser if browser_audio is None else browser_audio,
            interactive=interactive,
            avc=interactive and avc,
        )
        self.session = session
        if interactive and not wireless and phone_audio:
            try:
                self._route_audio(session, True)
            except CoreError:
                self.stop_session()
                raise
        diagnostics.record("capture_start", udid, avc=session.avc, fps=session.max_fps,
                           usbCompatibility=compatibility,
                           edge=session.max_long_edge, wireless=wireless)
        session.thread = threading.Thread(target=self._worker, args=(session,),
                                          name="mirror-worker", daemon=True)
        session.thread.start()
        self._pump_tasks = [
            asyncio.ensure_future(self._video_pump()),
            asyncio.ensure_future(self._audio_pump()),
        ]
        if interactive and not wireless and (Path(sys.executable).parent / 'snapshot_deps').is_dir():
            self._pump_tasks.append(asyncio.create_task(self._backup(session)))
        LOG.info("会话已创建 udid=%s wireless=%s handle=%s", udid, wireless, handle)
        return session

    def stop_session(self) -> None:
        session = self.session
        if session is None:
            return
        self.session = None
        session.stop.set()
        if session.backup and session.backup.returncode is None:
            try:
                session.backup.kill()
            except ProcessLookupError:
                pass
        diagnostics.record("capture_stopping", session.udid)
        # 核心恢复 USB 配置前，必须先释放反控桥占用的 USBMux 接口。
        if (self.device_id or not session.wireless) and self.bridge.running:
            LOG.info("停止投屏前先释放反控桥")
            self.bridge.stop()
        if session.thread is not None:
            session.thread.join(timeout=3)
        try:
            self.core.stop_session(session.handle)
        except CoreError as exc:
            LOG.warning("停止会话返回: %s", exc)
        try:
            self.core.destroy_session(session.handle)
        except CoreError as exc:
            LOG.warning("销毁会话返回: %s", exc)
        for task in self._pump_tasks:
            task.cancel()
        self._pump_tasks = []
        LOG.info("会话已停止 udid=%s", session.udid)
        diagnostics.record("capture_stopped", session.udid, frames=session.frames_sent)

    async def _backup(self, session):
        # PyTCP uses a process-global tunnel. Isolate each device and bound all reads.
        await asyncio.sleep(3)
        delay = 2
        while self.session is session:
            proc = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, str(Path(__file__).with_name('still.py')), session.udid,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW)
                session.backup = proc
                if await asyncio.wait_for(proc.stdout.readexactly(2), 10) != b'OK':
                    raise ValueError('display handshake')
                diagnostics.record('backup_ready', session.udid)
                pending = {}
                seq = shown = 0
                while self.session is session:
                    native = session.native_time
                    if time.monotonic() - native >= .16:
                        while len(pending) < 2:
                            seq += 1
                            pending[seq] = (native, time.time_ns() // 1_000_000)
                            proc.stdin.write(struct.pack('<I', seq))
                    if not pending:
                        await asyncio.sleep(.025)
                        continue
                    header = await asyncio.wait_for(proc.stdout.readexactly(16), 4)
                    index, w, h, n, usb_ms = struct.unpack('<IHHII', header)
                    native, stamp = pending.pop(index)
                    if not 0 < n <= 16_000_000:
                        raise ValueError('display frame size')
                    jpeg = await asyncio.wait_for(proc.stdout.readexactly(n), 2)
                    delay = 2
                    if index <= shown or self.session is not session or session.native_time != native:
                        continue
                    shown = index
                    now = time.monotonic()
                    if session.backup_frame is None:
                        diagnostics.record('backup_active', session.udid, gapMs=round((now-native)*1000))
                    session.backup_frame = (w, h, jpeg)
                    session.backup_count += 1
                    session.last_change = now
                    self.video_sink.put((w, h, stamp, jpeg))
                    if usb_ms > 700 or session.backup_count % 10 == 1:
                        diagnostics.record('backup_frame', session.udid, usbMs=usb_ms,
                                           totalMs=time.time_ns()//1_000_000-stamp, frame=session.backup_count)
            except Exception as exc:
                diagnostics.record('backup_unavailable', session.udid, error=type(exc).__name__, retry=delay)
            finally:
                if proc:
                    if proc.returncode is None:
                        try:
                            proc.kill()
                        except ProcessLookupError:
                            pass
                    await proc.wait()
                session.backup = None
            await asyncio.sleep(delay)
            delay = min(60, delay*2)

    def _worker(self, session: Session) -> None:
        core = self.core

        last_timestamp = 0
        last_pixels = None
        next_probe = 0.0
        next_emit = 0.0
        audio_sequence = 0

        while not session.stop.is_set():
            interval = 1.0 / max(1, session.max_fps)
            edge = session.max_long_edge
            produced = False
            try:
                timestamp = core.latest_timestamp(session.handle)
                now = time.monotonic()
                changed = timestamp and timestamp != last_timestamp
                # A source can reuse its timestamp across a camera transition.
                probe = session.interactive and now >= next_probe
                refresh = session.refresh.is_set()
                if now >= next_emit and (changed or probe or refresh):
                    started_ms = time.time_ns() // 1_000_000
                    next_probe = now + 0.25
                    frame = core.copy_frame(session.handle, edge, edge)
                    if frame is not None:
                        session.last_copy = now
                    if frame is None or not frame.bgra:
                        session.rejected_copies += 1
                    if frame is not None and frame.bgra and (changed or refresh or frame.data != last_pixels):
                        if session.backup_frame is not None and frame.data == last_pixels:
                            session.refresh.clear()
                            last_timestamp = timestamp
                            continue
                        session.native_time = now
                        if session.backup_frame is not None:
                            diagnostics.record('native_resumed', session.udid, backupFrames=session.backup_count)
                            session.backup_frame = None
                        session.last_change = now
                        session.refresh.clear()
                        payload = frame if session.avc else encode_jpeg(frame, session.jpeg_quality)
                        if not session.avc:
                            session.encode_ms = round((time.monotonic()-now)*1000, 2)
                            session.encoded += 1
                        if session.interactive:
                            last_pixels = frame.data
                            if not changed:
                                next_probe = now + interval
                        last_timestamp = timestamp
                        next_emit = max(now - 0.001, next_emit) + interval
                        stamp = started_ms if session.interactive else frame.timestamp_100ns
                        self.video_sink.put((frame.width, frame.height, stamp, payload))
                        produced = True
                if session.browser_audio and not session.phone_audio:
                    for _ in range(8):
                        packet = core.copy_audio(session.handle, audio_sequence)
                        if packet is None:
                            break
                        audio_sequence = packet.sequence
                        self.audio_sink.put(packet)
                        produced = True
            except CoreError as exc:
                diagnostics.record("capture_error", session.udid, code=getattr(exc,"code",None))
                LOG.debug("取帧失败: %s", exc)
                time.sleep(0.05)
                continue
            except Exception:  # noqa: BLE001 - 编码异常不能杀线程
                diagnostics.record("worker_error", session.udid, error=sys.exc_info()[0].__name__)
                LOG.exception("帧处理异常")
                time.sleep(0.05)
                continue
            if not produced:
                session.stop.wait(0.001 if session.interactive else 0.004)

    async def _video_pump(self) -> None:
        session = self.session
        encoder = None
        while session is not None and session is self.session:
            width, height, timestamp, payload = await self.video_sink.take()
            if session.avc and isinstance(payload, bytes):
                if session.backup_frame is None:
                    continue
                encoder = None
            kind = FRAME_INTERACTIVE if session.interactive else FRAME_VIDEO
            # Drop superseded raw frames before encoding, never H.264 reference frames.
            if isinstance(payload, Frame):
                frame = payload
                encoding_started = time.monotonic()
                if session.avc:
                    try:
                        from server.lowlatency import H264Encoder
                        settings = (width, height, session.max_fps, session.jpeg_quality)
                        if encoder is None or encoder.settings != settings:
                            encoder = H264Encoder(*settings)
                        payload, key = await asyncio.to_thread(encoder.encode, frame)
                        kind = FRAME_AVC_KEY if key else FRAME_AVC_DELTA
                    except Exception:
                        diagnostics.record("encoder_fallback", session.udid, error=sys.exc_info()[0].__name__)
                        LOG.warning("H.264 编码不可用，回退到 JPEG", exc_info=True)
                        session.avc = False
                if not session.avc:
                    kind = FRAME_INTERACTIVE
                    payload = await asyncio.to_thread(encode_jpeg, frame, session.jpeg_quality)
                    encoder = None
                session.encoded += 1
                session.encode_ms = round((time.monotonic()-encoding_started)*1000, 2)
            if session.interactive:
                session.pending_stamp = timestamp
                session.presented.clear()
            header = struct.pack("<BHHQ", kind, min(width, 0xFFFF),
                                 min(height, 0xFFFF), timestamp & 0xFFFFFFFFFFFFFFFF)
            await self.broadcast_bytes(header + payload)
            session.frames_sent += 1
            session.bytes_sent += len(payload)
            if session.interactive:
                # While the browser is busy LatestSink replaces obsolete frames.
                try:
                    await asyncio.wait_for(session.presented.wait(), timeout=0.25)
                except asyncio.TimeoutError:
                    session.ack_timeouts += 1
                    encoder = None

    async def _audio_pump(self) -> None:
        while True:
            packets = await self.audio_sink.drain()
            for packet in packets:
                header = struct.pack("<BIHHQ", FRAME_AUDIO, packet.sample_rate,
                                     packet.channels, packet.bits_per_sample,
                                     packet.sequence & 0xFFFFFFFFFFFFFFFF)
                await self.broadcast_bytes(header + packet.data)

    # ------------------------------------------------------------------ #
    # 状态
    # ------------------------------------------------------------------ #
    def snapshot(self) -> dict:
        session = self.session
        status = None
        if session is not None:
            try:
                status = self.core.session_status(session.handle)
            except CoreError as exc:
                status = {"state": "error", "message": str(exc)}
        try:
            receiver = self.core.receiver_status()
        except CoreError:
            receiver = {"running": False, "ready": False}
        # 核心的停止是异步的：im_wireless_receiver_stop 返回后宿主进程可能仍在退出。
        # 用本地标志兜底，避免前端看到「已停止」指令却仍显示运行中。
        if not self.receiver_running:
            receiver = {"running": False, "ready": False}
        return {
            "apiVersion": self.core.api_version(),
            "session": None if session is None else {
                "udid": session.udid,
                "wireless": session.wireless,
                "usbCompatibility": self.cfg.video.usb_compatibility and not session.wireless,
                "maxLongEdge": session.max_long_edge,
                "maxFps": session.max_fps,
                "jpegQuality": session.jpeg_quality,
                "browserAudio": session.browser_audio,
                "phoneAudio": session.phone_audio,
                "uptimeSeconds": round(time.time() - session.started_at, 1),
                "framesSent": session.frames_sent,
                "backupFrames": session.backup_count,
                "backupActive": session.backup_frame is not None,
                "encoded": session.encoded,
                "encodeMs": session.encode_ms,
                "codec": "h264" if session.avc else "jpeg",
                "presented": session.painted,
                "ackTimeouts": session.ack_timeouts,
                "rejectedCopies": session.rejected_copies,
                "lastCopyAge": round(time.monotonic()-session.last_copy, 2) if session.last_copy else None,
                "lastChangeAge": round(time.monotonic()-session.last_change, 2) if session.last_change else None,
                "bytesSent": session.bytes_sent,
                "status": status,
            },
            "receiver": receiver,
            "bridge": self.bridge.snapshot(),
            "clients": len(self.clients),
        }

    async def _tick(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            try:
                state = self.snapshot()
                diagnostics.sample(state)
                await self.broadcast_text({"type": "state", "state": state})
            except Exception:  # noqa: BLE001
                LOG.debug("状态广播失败", exc_info=True)

    # ------------------------------------------------------------------ #
    # 指令
    # ------------------------------------------------------------------ #
    async def handle_command(self, ws: WebSocket, message: dict) -> None:
        command = message.get("cmd")
        if command == "presented" and self.device_id:
            session = self.session
            if session and session.interactive and message.get("stamp") == session.pending_stamp:
                if message.get("drawn", True) and not session.presented.is_set():
                    session.painted += 1
                session.presented.set()
            return
        device = self.device_id or (self.session.udid if self.session else message.get("udid"))
        started = time.monotonic()
        fields = diagnostics.command_info(message)
        diagnostics.record("command", device, cmd=command, **fields)
        result = await self._execute_command(ws, message)
        diagnostics.record("command_result", device, cmd=command, seq=fields.get("seq"),
                           outcome=result or "ok", durationMs=round((time.monotonic()-started)*1000, 2))

    async def _execute_command(self, ws: WebSocket, message: dict):
        command = message.get("cmd")
        if self.device_id:
            if command not in ("start","stop","set_video","screenshot","bridge_start",
                               "bridge_stop","touch","keys","button","paste","ping"):
                await self.send_text(ws, {"type":"error","message":"设备通道不支持此指令"})
                return "unsupported"
            message["udid"] = self.device_id
        if command == "bridge_start":
            uid = message.get("udid")
            if (self.device_id and not self.session) or (self.channels and (
                    not uid or uid in self.channels)):
                await self.send_text(ws, {"type":"error","message":"请先投屏并确认设备未被占用"})
                return "busy"
        handler: Callable[[WebSocket, dict], Any] | None = getattr(
            self, f"_cmd_{command}", None) if isinstance(command, str) else None
        if handler is None:
            await self.send_text(ws, {"type": "error", "cmd": command,
                                      "message": f"未知指令: {command}"})
            return "unknown"
        try:
            result = handler(ws, message)
            if asyncio.iscoroutine(result):
                result = await result
            if isinstance(result, dict):
                await self.send_text(ws, result)
        except (CoreError, BridgeError, RuntimeError, ValueError, OSError) as exc:
            LOG.warning("指令 %s 失败: %s", command, exc)
            await self.send_text(ws, {"type": "error", "cmd": command, "message": str(exc)})
            return type(exc).__name__

    # -- 设备 ---------------------------------------------------------- #
    def _cmd_devices(self, ws: WebSocket, message: dict) -> dict:
        # 默认就要取 Lockdown 元数据：udid 是创建会话的必需参数，
        # 只做 usbmux 存在性探测会拿到空 udid，导致开始投屏必然失败。
        refresh = bool(message.get("refreshMetadata", True))
        try:
            devices = self.list_devices(refresh_metadata=refresh)
            return {"type": "devices", "devices": devices}
        except CoreError as exc:
            return {"type": "devices", "devices": [], "message": str(exc)}

    def _cmd_environment(self, ws: WebSocket, message: dict) -> dict:
        return {"type": "environment", "environment": self.core.environment()}

    # -- 投屏 ---------------------------------------------------------- #
    def _cmd_start(self, ws: WebSocket, message: dict) -> dict:
        udid = str(message.get("udid") or "")
        if not udid:
            # 前端可能拿到未带元数据的旧列表，这里兜底重新向 Lockdown 取一次 udid。
            try:
                for item in self.list_devices(refresh_metadata=True):
                    if item.get("usbConnected") and item.get("udid"):
                        udid = item["udid"]
                        break
            except CoreError:
                pass
        if not udid:
            raise ValueError("缺少 udid：未找到已配对的设备，请确认 iPhone 已解锁并信任这台电脑")
        session = self.start_session(
            udid=udid,
            wireless=bool(message.get("wireless")),
            max_long_edge=int(message["maxLongEdge"]) if message.get("maxLongEdge") else None,
            max_fps=int(message["maxFps"]) if message.get("maxFps") else None,
            jpeg_quality=int(message["jpegQuality"]) if message.get("jpegQuality") else None,
            browser_audio=message.get("audio"),
            local_audio=message.get("localAudio"),
            interactive=bool(self.device_id and message.get("interactive") is True),
            avc=message.get("codec") == "h264",
            phone_audio=message.get("phoneAudio", True) is True,
        )
        return {"type": "session", "state": self.snapshot(), "udid": session.udid}

    def _cmd_stop(self, ws: WebSocket, message: dict) -> dict:
        self.stop_session()
        return {"type": "state", "state": self.snapshot()}

    def _route_audio(self, session, phone):
        self.core.route_audio(session.handle, phone)
        session.phone_audio = phone
        diagnostics.record("audio_route", session.udid, phone=phone)

    def _cmd_set_video(self, ws: WebSocket, message: dict) -> dict:
        session = self.session
        if session is None:
            raise RuntimeError("没有进行中的投屏会话")
        if session.interactive and not session.wireless and isinstance(message.get("phoneAudio"), bool):
            self._route_audio(session, message["phoneAudio"])
        if session.interactive and message.get("codec") == "jpeg":
            session.avc = False
            session.presented.set()
            session.refresh.set()
        if message.get("maxLongEdge"):
            session.max_long_edge = max(240, min(4096, int(message["maxLongEdge"])))
        if message.get("maxFps"):
            session.max_fps = max(1, min(60, int(message["maxFps"])))
        if message.get("jpegQuality"):
            session.jpeg_quality = max(40, min(95, int(message["jpegQuality"])))
        if message.get("audio") is not None:
            session.browser_audio = bool(message["audio"])
        return {"type": "state", "state": self.snapshot()}

    def _cmd_screenshot(self, ws: WebSocket, message: dict) -> dict:
        session = self.session
        if session is None:
            raise RuntimeError("没有进行中的投屏会话")
        if session.backup_frame is not None:
            w, h, jpeg = session.backup_frame
            asyncio.ensure_future(ws.send_bytes(struct.pack("<BHH", FRAME_SCREENSHOT, w, h) + jpeg))
            return {"type":"screenshot", "width":w, "height":h, "bytes":len(jpeg)}
        frame = self.core.copy_frame(session.handle, 0, 0)
        if frame is None:
            raise RuntimeError("当前没有可用画面")
        jpeg = encode_jpeg(frame, 92)
        header = struct.pack("<BHH", FRAME_SCREENSHOT, min(frame.width, 0xFFFF),
                             min(frame.height, 0xFFFF))
        asyncio.ensure_future(ws.send_bytes(header + jpeg))
        return {"type": "screenshot", "width": frame.width, "height": frame.height,
                "bytes": len(jpeg)}

    # -- AirPlay ------------------------------------------------------- #
    def _cmd_airplay_start(self, ws: WebSocket, message: dict) -> dict:
        airplay = self.cfg.airplay
        host = self.cfg.runtime.wireless_host
        if not host.is_file():
            raise RuntimeError(f"找不到无线宿主: {host}")
        self.core.start_receiver(
            str(message.get("name") or airplay.name), host,
            int(message.get("width") or airplay.width),
            int(message.get("height") or airplay.height),
            int(message.get("fps") or airplay.fps),
            int(message.get("raopPort") or airplay.raop_port))
        self.receiver_running = True
        return {"type": "state", "state": self.snapshot()}

    def _cmd_airplay_stop(self, ws: WebSocket, message: dict) -> dict:
        self.core.stop_receiver()
        self.receiver_running = False
        # 等待宿主进程真正退出，避免紧接着再次启动时端口仍被占用。
        deadline = time.time() + 3.0
        while time.time() < deadline:
            try:
                if not self.core.receiver_status().get("running"):
                    break
            except CoreError:
                break
            time.sleep(0.1)
        return {"type": "state", "state": self.snapshot()}

    # -- 反控 ---------------------------------------------------------- #
    def _cmd_bridge_start(self, ws: WebSocket, message: dict) -> dict:
        mode = str(message.get("mode") or self.cfg.control.mode)
        self.bridge.start(str(message.get("udid") or "") or None, mode)
        return {"type": "bridge", "event": {"event": "status", "code": "starting",
                                            "message": "正在启动反控桥"}}

    def _cmd_bridge_stop(self, ws: WebSocket, message: dict) -> dict:
        self.bridge.stop()
        return {"type": "state", "state": self.snapshot()}

    def _cmd_touch(self, ws: WebSocket, message: dict) -> None:
        self.bridge.send_touch(message.get("points"))

    def _cmd_keys(self, ws: WebSocket, message: dict) -> None:
        self.bridge.send_keyboard(message.get("usages"))

    def _cmd_button(self, ws: WebSocket, message: dict) -> None:
        state = str(message.get("state") or "down")
        if message.get("name"):
            if state == "press":
                self.bridge.press_named_button(str(message["name"]))
            else:
                self.bridge.send_named_button(str(message["name"]), state)
            return
        self.bridge.send_button(int(message["usagePage"]), int(message["usageCode"]), state)

    def _cmd_paste(self, ws: WebSocket, message: dict) -> None:
        self.bridge.send_paste_text(str(message.get("text") or ""))

    def _cmd_read_clipboard(self, ws: WebSocket, message: dict) -> None:
        self.bridge.send_read_clipboard()

    def _cmd_driver_open(self, ws: WebSocket, message: dict) -> dict:
        exe = self.cfg.runtime.driver_manager
        if not exe.is_file():
            raise RuntimeError(f"找不到驱动管理器: {exe}")
        subprocess.Popen([str(exe)], cwd=str(exe.parent))
        return {"type": "log", "message": "已启动驱动管理器"}

    def _cmd_ping(self, ws: WebSocket, message: dict) -> dict:
        return {"type": "pong", "clientTime": message.get("clientTime")}

    # ------------------------------------------------------------------ #
    # WebSocket 连接
    # ------------------------------------------------------------------ #
    async def serve_ws(self, ws: WebSocket) -> None:
        self._client_seq += 1
        key = self._client_seq
        self.clients[key] = ws
        try:
            await ws.send_text(json.dumps({
                "type": "hello",
                "state": self.snapshot(),
                "config": {
                    "video": asdict(self.cfg.video),
                    "audio": asdict(self.cfg.audio),
                    "airplay": asdict(self.cfg.airplay),
                    "control": asdict(self.cfg.control),
                },
                "runtime": self.cfg.runtime.describe(),
            }, ensure_ascii=False, separators=(",", ":")))
            while True:
                opcode, payload = await ws.receive()
                if opcode != OP_TEXT:
                    continue
                try:
                    message = json.loads(payload.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    await self.send_text(ws, {"type": "error", "message": "指令不是合法 JSON"})
                    continue
                if isinstance(message, dict):
                    await self.handle_command(ws, message)
        except WebSocketClosed:
            pass
        except WebSocketError as exc:
            LOG.debug("WebSocket 错误: %s", exc)
        finally:
            self.clients.pop(key, None)

    def start_ticker(self) -> None:
        if self._ticker is None or self._ticker.done():
            self._ticker = asyncio.ensure_future(self._tick())


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #

def _http_response(status: str, body: bytes, content_type: str) -> bytes:
    head = (f"HTTP/1.1 {status}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Cache-Control: no-store\r\n"
            "Connection: close\r\n"
            "\r\n")
    return head.encode("ascii") + body


def _safe_path(root: Path, url_path: str) -> Path | None:
    from urllib.parse import unquote
    relative = unquote(url_path.split("?", 1)[0]).lstrip("/")
    if not relative:
        relative = "index.html"
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError:
        return None
    return candidate


async def handle_connection(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                            service: MirrorService) -> None:
    try:
        try:
            head_bytes = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            return
        head = head_bytes.decode("latin-1")
        request_line = head.split("\r\n", 1)[0]
        parts = request_line.split(" ")
        if len(parts) < 2:
            return
        method, target = parts[0].upper(), parts[1]
        if target.startswith("/ws"):
            headers = {k.strip().lower(): v.strip() for k,v in
                       (line.split(":",1) for line in head.split("\r\n")[1:] if ":" in line)}
            if "origin" in headers and headers["origin"] != "http://" + headers.get("host",""):
                writer.write(_http_response("403 Forbidden", b"", "text/plain"))
                await writer.drain()
                return
            try:
                websocket = await upgrade(reader, writer, head)
            except WebSocketError as exc:
                writer.write(_http_response("400 Bad Request", str(exc).encode("utf-8"),
                                            "text/plain; charset=utf-8"))
                await writer.drain()
                return
            from urllib.parse import urlsplit, parse_qs
            url = urlsplit(target)
            if url.path == "/ws/device":
                uid = parse_qs(url.query).get("id", [""])[0]
                if uid and len(uid) <= 160 and not any(ord(c) < 32 for c in uid):
                    await service.serve_device(websocket, uid)
            elif url.path == "/ws/wall":
                # Discovery only. Do not subscribe to the single-view video stream.
                try:
                    while True:
                        op, data = await websocket.receive()
                        if op == OP_TEXT:
                            message = json.loads(data)
                            if message.get("cmd") == "devices":
                                await service.handle_command(websocket, {"cmd":"devices"})
                            elif message.get("cmd") == "trace":
                                diagnostics.browser(message)
                except (WebSocketError, ValueError, AttributeError):
                    pass
            elif url.path == "/ws":
                await service.serve_ws(websocket)
            return
        if method not in {"GET", "HEAD"}:
            writer.write(_http_response("405 Method Not Allowed", b"", "text/plain"))
            await writer.drain()
            return
        if target.split("?", 1)[0] == "/api/state":
            state = service.snapshot()
            state["streams"] = []
            for channel in service.channels.values():
                if channel.session:
                    stream = channel.snapshot()["session"]
                    status = stream["status"] or {}
                    state["streams"].append({
                        **{key: stream[key] for key in ("framesSent", "lastCopyAge", "lastChangeAge")},
                        **{key: status.get(key) for key in ("state", "videoFrames", "audioPackets", "failureKind", "errorCode")},
                        "controlReady": channel.bridge.ready,
                    })
            body = json.dumps(state, ensure_ascii=False).encode("utf-8")
            writer.write(_http_response("200 OK", body, "application/json; charset=utf-8"))
            await writer.drain()
            return
        path = _safe_path(config_module.WEB_ROOT, target)
        if path is None or not path.is_file():
            writer.write(_http_response("404 Not Found", b"not found", "text/plain"))
            await writer.drain()
            return
        content_type, _ = mimetypes.guess_type(str(path))
        body = path.read_bytes()
        writer.write(_http_response("200 OK", body if method == "GET" else b"",
                                    content_type or "application/octet-stream"))
        await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        try:
            writer.close()
        except (ConnectionError, RuntimeError):
            pass


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #

async def main_async(cfg: config_module.AppConfig) -> int:
    loop = asyncio.get_running_loop()
    service = MirrorService(cfg, loop)
    service.start()
    service.start_ticker()

    server = await asyncio.start_server(
        lambda reader, writer: handle_connection(reader, writer, service),
        cfg.server.host, cfg.server.port, limit=MAX_HTTP_HEAD)
    url = f"http://{cfg.server.host}:{cfg.server.port}/"
    LOG.info("MirrorWeb 已启动: %s", url)
    print(f"\n  MirrorWeb → {url}\n  Ctrl+C 退出\n", flush=True)
    if cfg.server.open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    stop = asyncio.Event()
    try:
        for sig in ("SIGINT", "SIGTERM"):
            try:
                loop.add_signal_handler(getattr(__import__("signal"), sig), stop.set)
            except (NotImplementedError, AttributeError):
                pass
        await stop.wait()
    except asyncio.CancelledError:
        pass
    finally:
        LOG.info("正在关闭…")
        server.close()
        await service.shutdown()
        try:
            await server.wait_closed()
        except (ConnectionError, RuntimeError):
            pass
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="MirrorWeb：浏览器里的 iPhone 投屏")
    parser.add_argument("--config", type=Path, default=None, help="配置文件路径")
    parser.add_argument("--port", type=int, default=None, help="覆盖监听端口")
    parser.add_argument("--host", type=str, default=None, help="覆盖监听地址")
    parser.add_argument("--no-browser", action="store_true", help="启动时不打开浏览器")
    parser.add_argument("--log-level", default="INFO",
                        choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = parser.parse_args()
    diagnostics.configure(config_module.PROJECT_ROOT / "log")
    os.environ["IPHONE_MIRROR_LOG_FILE"] = str(config_module.PROJECT_ROOT / "log" / "capture.log")

    logging.basicConfig(level=getattr(logging, args.log_level),
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
                        datefmt="%H:%M:%S")
    try:
        cfg = config_module.load(args.config)
    except config_module.ConfigError as exc:
        print(f"配置错误: {exc}", file=sys.stderr)
        return 2
    if args.port:
        cfg.server.port = args.port
    if args.host:
        cfg.server.host = args.host
    if args.no_browser:
        cfg.server.open_browser = False

    try:
        return asyncio.run(main_async(cfg))
    except KeyboardInterrupt:
        return 0
    except CoreError as exc:
        print(f"核心错误: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
