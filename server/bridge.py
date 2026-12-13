"""iUsbBridge.exe 反控桥接器管理。

桥接器通过 stdin 接收“4 字节小端长度 + UTF-8 JSON”，通过 stdout 输出 JSON Lines
状态事件（不使用长度前缀）。协议常量与 ``tools/usb_touch_bridge.py`` 保持一致。
"""

from __future__ import annotations

import json
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

MESSAGE_SCHEMA = "iphoneMirror.touch.v2"
MAX_FRAME_SIZE = 4 * 1024 * 1024
MAX_SLOTS = 5
MAX_KEYBOARD_USAGES = 30
VALID_ACTIONS = frozenset({"down", "move", "up"})
BUTTON_STATES = frozenset({"down", "up", "canceled", "double_press"})

# CoreDevice Indigo 硬件按键（HID Consumer 页 0x0C）。
CONSUMER_PAGE = 0x0C
KEYBOARD_PAGE = 0x07
BUTTON_HOME = (CONSUMER_PAGE, 0x40)
BUTTON_LOCK = (CONSUMER_PAGE, 0x30)
BUTTON_VOLUME_UP = (CONSUMER_PAGE, 0xE9)
BUTTON_VOLUME_DOWN = (CONSUMER_PAGE, 0xEA)
BUTTON_MUTE = (CONSUMER_PAGE, 0xE2)
BUTTON_SIRI = (CONSUMER_PAGE, 0xCF)
BUTTON_GLOBE = (CONSUMER_PAGE, 0x029D)

NAMED_BUTTONS = {
    "home": BUTTON_HOME,
    "lock": BUTTON_LOCK,
    "volumeUp": BUTTON_VOLUME_UP,
    "volumeDown": BUTTON_VOLUME_DOWN,
    "mute": BUTTON_MUTE,
    "siri": BUTTON_SIRI,
    "globe": BUTTON_GLOBE,
}


class BridgeError(RuntimeError):
    """桥接器未启动、已退出或消息不合法。"""


def _is_non_negative_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def validate_touch_points(points: object) -> list[dict]:
    if not isinstance(points, list) or not 1 <= len(points) <= MAX_SLOTS:
        raise BridgeError("触点数量必须在 1..5 之间")
    normalized: list[dict] = []
    seen: set[int] = set()
    for point in points:
        if not isinstance(point, dict):
            raise BridgeError("触点必须是对象")
        pointer_id = point.get("pointerId")
        action = point.get("action")
        x = point.get("normalizedX")
        y = point.get("normalizedY")
        if not _is_non_negative_int(pointer_id):
            raise BridgeError("pointerId 必须是非负整数")
        if pointer_id in seen:
            raise BridgeError("同一帧内 pointerId 不能重复")
        seen.add(pointer_id)
        if action not in VALID_ACTIONS:
            raise BridgeError("action 必须是 down / move / up")
        for name, value in (("normalizedX", x), ("normalizedY", y)):
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise BridgeError(f"{name} 必须是数字")
            if not 0.0 <= float(value) <= 1.0:
                raise BridgeError(f"{name} 必须在 0..1 之间")
        normalized.append({
            "pointerId": pointer_id,
            "action": action,
            "normalizedX": float(x),
            "normalizedY": float(y),
        })
    return normalized


def validate_usages(usages: object) -> list[int]:
    if not isinstance(usages, list):
        raise BridgeError("usages 必须是数组")
    normalized: list[int] = []
    for usage in usages:
        if not _is_non_negative_int(usage) or usage > 239:
            raise BridgeError("usage 必须是 0..239 的整数")
        if usage not in normalized:
            normalized.append(usage)
    if len(normalized) > MAX_KEYBOARD_USAGES:
        raise BridgeError(f"键盘帧最多 {MAX_KEYBOARD_USAGES} 个 usage")
    return normalized


class BridgeManager:
    """单实例反控桥接进程管理。"""

    def __init__(self, exe: Path, ddi_dir: Path, rate_hz: int,
                 on_event: Callable[[dict], None],
                 on_log: Callable[[str], None] | None = None) -> None:
        self._exe = Path(exe)
        self._ddi_dir = Path(ddi_dir)
        self._rate_hz = rate_hz
        self._on_event = on_event
        self._on_log = on_log or (lambda message: None)
        self._lock = threading.RLock()
        self._process: subprocess.Popen | None = None
        self._seq = 0
        self._ready = False
        self._info: dict = {}
        self._readers: list[threading.Thread] = []

    # ------------------------------------------------------------------ #
    @property
    def running(self) -> bool:
        with self._lock:
            return self._process is not None and self._process.poll() is None

    @property
    def ready(self) -> bool:
        with self._lock:
            return self._ready

    @property
    def info(self) -> dict:
        with self._lock:
            return dict(self._info)

    def snapshot(self) -> dict:
        with self._lock:
            process = self._process
            return {
                "running": process is not None and process.poll() is None,
                "ready": self._ready,
                "info": dict(self._info),
                "pid": process.pid if process is not None and process.poll() is None else None,
            }

    # ------------------------------------------------------------------ #
    def start(self, udid: str | None = None, mode: str = "usb") -> None:
        if mode not in {"usb", "wireless"}:
            raise BridgeError("mode 必须是 usb 或 wireless")
        if not self._exe.is_file():
            raise BridgeError(f"找不到桥接器: {self._exe}")
        with self._lock:
            if self._process is not None and self._process.poll() is None:
                raise BridgeError("桥接器已在运行")
            command = [str(self._exe), f"--{mode}"]
            if udid:
                command += ["--udid", udid]
            command += ["--rate-hz", str(self._rate_hz)]
            if self._ddi_dir.is_dir():
                command += ["--ddi-dir", str(self._ddi_dir)]
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                creationflags=creationflags,
            )
            self._process = process
            self._ready = False
            self._info = {"mode": mode, "udid": udid or "", "state": "starting"}
            self._readers = [
                threading.Thread(target=self._read_stdout, args=(process,),
                                 name="bridge-stdout", daemon=True),
                threading.Thread(target=self._read_stderr, args=(process,),
                                 name="bridge-stderr", daemon=True),
            ]
            for thread in self._readers:
                thread.start()

    def stop(self) -> None:
        with self._lock:
            process = self._process
            self._process = None
            self._ready = False
            self._info = {}
        if process is None:
            return
        try:
            if process.stdin and not process.stdin.closed:
                process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
        self._on_event({"event": "status", "code": "bridge_stopped",
                        "message": "反控桥已停止"})

    # ------------------------------------------------------------------ #
    def _read_stdout(self, process: subprocess.Popen) -> None:
        stream = process.stdout
        if stream is None:
            return
        try:
            for raw in iter(stream.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    self._on_log(f"bridge stdout: {line}")
                    continue
                if not isinstance(event, dict):
                    continue
                self._handle_event(event)
        except (OSError, ValueError):
            pass
        finally:
            with self._lock:
                if self._process is process:
                    self._ready = False
            self._on_event({"event": "status", "code": "bridge_exited",
                            "message": "反控桥进程已退出"})

    def _read_stderr(self, process: subprocess.Popen) -> None:
        stream = process.stderr
        if stream is None:
            return
        try:
            for raw in iter(stream.readline, b""):
                line = raw.decode("utf-8", "replace").rstrip()
                if line:
                    self._on_log(f"bridge stderr: {line}")
        except (OSError, ValueError):
            pass

    def _handle_event(self, event: dict) -> None:
        kind = event.get("event")
        with self._lock:
            if kind == "ready" and event.get("protocol") == 2 and event.get("gateOpen") is True:
                self._ready = True
                self._info = {
                    "mode": self._info.get("mode", ""),
                    "udid": event.get("udid", self._info.get("udid", "")),
                    "transport": event.get("transport", ""),
                    "authMode": event.get("authMode", ""),
                    "rateHz": event.get("rateHz", 0),
                    "capabilities": event.get("capabilities", []),
                    "state": "ready",
                }
            elif kind in {"error", "status"}:
                if self._ready and event.get("code") in {
                    "media_stream_lost", "hid_refresh_failed", "session_closed"}:
                    self._ready = False
                self._info["state"] = event.get("code", kind)
                self._info["message"] = event.get("message", "")
        self._on_event(event)

    # ------------------------------------------------------------------ #
    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _write(self, message: dict) -> None:
        with self._lock:
            process = self._process
            if process is None or process.poll() is not None:
                raise BridgeError("桥接器未运行")
            if not self._ready:
                raise BridgeError("桥接器尚未就绪（等待 ready 事件）")
            stream = process.stdin
            if stream is None:
                raise BridgeError("桥接器 stdin 不可用")
            payload = json.dumps(message, separators=(",", ":")).encode("utf-8")
            if not payload or len(payload) > MAX_FRAME_SIZE:
                raise BridgeError("消息长度超出桥接器上限")
            try:
                stream.write(struct.pack("<I", len(payload)))
                stream.write(payload)
                stream.flush()
            except OSError as exc:
                raise BridgeError(f"写入桥接器失败: {exc}") from exc

    # ------------------------------------------------------------------ #
    def send_touch(self, points: list[dict]) -> None:
        self._write({
            "schema": MESSAGE_SCHEMA,
            "kind": "touch_batch",
            "seq": self._next_seq(),
            "timestampNs": time.time_ns(),
            "points": validate_touch_points(points),
        })

    def send_keyboard(self, usages: list[int]) -> None:
        self._write({
            "schema": MESSAGE_SCHEMA,
            "kind": "keyboard_batch",
            "seq": self._next_seq(),
            "timestampNs": time.time_ns(),
            "usages": validate_usages(usages),
        })

    def send_button(self, usage_page: int, usage_code: int, state: str = "down") -> None:
        if not _is_non_negative_int(usage_page) or not _is_non_negative_int(usage_code):
            raise BridgeError("usagePage / usageCode 必须是非负整数")
        if usage_page > 0xFFFF or usage_code > 0xFFFF:
            raise BridgeError("usagePage / usageCode 超出 16 位范围")
        if state not in BUTTON_STATES:
            raise BridgeError("state 必须是 down / up / canceled / double_press")
        if state == "double_press" and (usage_page, usage_code) != BUTTON_HOME:
            raise BridgeError("double_press 仅支持 Home 键")
        self._write({
            "schema": MESSAGE_SCHEMA,
            "kind": "button_event",
            "seq": self._next_seq(),
            "usagePage": usage_page,
            "usageCode": usage_code,
            "state": state,
        })

    def send_named_button(self, name: str, state: str = "down") -> None:
        if name not in NAMED_BUTTONS:
            raise BridgeError(f"未知按键: {name}")
        page, code = NAMED_BUTTONS[name]
        self.send_button(page, code, state)

    def press_named_button(self, name: str) -> None:
        """按下并立即释放一个具名硬件按键。"""
        self.send_named_button(name, "down")
        self.send_named_button(name, "up")

    def send_paste_text(self, text: str) -> None:
        if not isinstance(text, str) or not text:
            raise BridgeError("text 必须是非空字符串")
        self._write({
            "schema": MESSAGE_SCHEMA,
            "kind": "paste_text",
            "seq": self._next_seq(),
            "text": text,
        })

    def send_read_clipboard(self) -> None:
        self._write({
            "schema": MESSAGE_SCHEMA,
            "kind": "read_clipboard",
            "seq": self._next_seq(),
        })
