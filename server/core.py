"""iPhoneMirror.Core.dll 的 ctypes 绑定（C ABI v18）。

只封装 MirrorWeb 用得到的入口：设备枚举、环境探测、AirPlay 接收端、
多设备会话、帧拷贝、音频拉取与少量运行时偏好。所有结构体字段顺序与
``src/Core/include/iPhoneMirror/CoreApi.h`` 一一对应，调用方需要先写
``struct_size`` 再传入。

所有导出函数都在进程内串行执行（``self._lock``）：核心内部对会话表和
USB 通道没有跨线程保证，而 MirrorWeb 的取帧线程与指令线程会并发进入。
"""

from __future__ import annotations

import ctypes as C
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

API_VERSION = 18

# Result 枚举
OK = 0
INVALID_ARGUMENT = -1
NOT_INITIALIZED = -2
BUFFER_TOO_SMALL = -3
TRANSPORT_UNAVAILABLE = -4
PROTOCOL_ERROR = -5
DEVICE_NOT_FOUND = -6
CAPTURE_BACKEND_UNAVAILABLE = -7
SESSION_ALREADY_EXISTS = -8
DRIVER_SAFETY_BLOCKED = -9
USB_CONFIGURATION_NOT_READY = -10
SESSION_TEARDOWN_FAILED = -11
USB_CONFIGURATION_RESTORE_WARNING = -12
INTERNAL_ERROR = -100

RESULT_NAMES = {
    OK: "OK",
    INVALID_ARGUMENT: "InvalidArgument",
    NOT_INITIALIZED: "NotInitialized",
    BUFFER_TOO_SMALL: "BufferTooSmall",
    TRANSPORT_UNAVAILABLE: "TransportUnavailable",
    PROTOCOL_ERROR: "ProtocolError",
    DEVICE_NOT_FOUND: "DeviceNotFound",
    CAPTURE_BACKEND_UNAVAILABLE: "CaptureBackendUnavailable",
    SESSION_ALREADY_EXISTS: "SessionAlreadyExists",
    DRIVER_SAFETY_BLOCKED: "DriverSafetyBlocked",
    USB_CONFIGURATION_NOT_READY: "UsbConfigurationNotReady",
    SESSION_TEARDOWN_FAILED: "SessionTeardownFailed",
    USB_CONFIGURATION_RESTORE_WARNING: "UsbConfigurationRestoreWarning",
    INTERNAL_ERROR: "InternalError",
}

CONNECTION_STATES = {
    0: "disconnected",
    1: "usb_present_no_mux",
    2: "connected",
    3: "paired",
    4: "ready",
    5: "error",
}

CAPTURE_STATES = {
    0: "idle",
    1: "activating_usb",
    2: "waiting_for_device",
    3: "handshaking",
    4: "streaming",
    5: "stopping",
    6: "stopped",
    7: "error",
}

CAPTURE_FAILURE_KINDS = {
    0: "none", 1: "usb_connection", 2: "session_creation", 3: "driver",
    4: "video_stream", 5: "invalid_video_dimensions", 6: "no_video_frames",
    7: "system_closed", 8: "device_disconnected", 9: "timeout",
    10: "existing_session", 11: "child_process_exited", 100: "unknown",
}

CAPTURE_FAILURE_STAGES = {
    0: "none", 1: "usb_preflight", 2: "usb_activation", 3: "device_reenumeration",
    4: "interface_open", 5: "quicktime_handshake", 6: "video_stream",
    7: "decoder", 8: "session_teardown", 9: "device_discovery",
}


class CoreError(RuntimeError):
    """核心返回非 OK 结果。"""

    def __init__(self, code: int, message: str, *, call: str = "") -> None:
        self.code = code
        self.call = call
        name = RESULT_NAMES.get(code, f"code={code}")
        prefix = f"{call}: " if call else ""
        super().__init__(f"{prefix}{name} ({code}) {message}".strip())


# --------------------------------------------------------------------------- #
# 结构体
# --------------------------------------------------------------------------- #

class DeviceInfo(C.Structure):
    _fields_ = [
        ("struct_size", C.c_uint32),
        ("api_version", C.c_uint32),
        ("device_id", C.c_uint32),
        ("mux_port", C.c_uint32),
        ("state", C.c_int32),
        ("usb_connected", C.c_int32),
        ("pair_record_present", C.c_int32),
        ("lockdown_accessible", C.c_int32),
        ("udid", C.c_wchar * 128),
        ("name", C.c_wchar * 128),
        ("product_type", C.c_wchar * 64),
        ("os_version", C.c_wchar * 32),
        ("connection_type", C.c_wchar * 32),
        ("status", C.c_wchar * 192),
    ]


class EnvironmentInfo(C.Structure):
    _fields_ = [
        ("struct_size", C.c_uint32),
        ("api_version", C.c_uint32),
        ("apple_mobile_device_service_installed", C.c_int32),
        ("apple_mobile_device_service_running", C.c_int32),
        ("standard_usbmux_available", C.c_int32),
        ("capture_usbmux_available", C.c_int32),
        ("physical_apple_usb_devices", C.c_uint32),
        ("diagnostic", C.c_wchar * 512),
        ("libusb_runtime_available", C.c_int32),
        ("usbdk_backend_available", C.c_int32),
        ("libusb_apple_devices", C.c_uint32),
        ("libusb_version", C.c_wchar * 32),
        ("usbdk_backend_known", C.c_int32),
        ("libusb_apple_devices_known", C.c_int32),
    ]


class CaptureOptions(C.Structure):
    _fields_ = [
        ("struct_size", C.c_uint32),
        ("api_version", C.c_uint32),
        ("requested_width", C.c_uint32),
        ("requested_height", C.c_uint32),
        ("target_fps", C.c_uint32),
        ("play_audio", C.c_int32),
        ("audio_volume", C.c_float),
        ("reserved", C.c_uint32 * 5),
    ]


class CaptureStatus(C.Structure):
    _fields_ = [
        ("struct_size", C.c_uint32),
        ("api_version", C.c_uint32),
        ("state", C.c_int32),
        ("width", C.c_uint32),
        ("height", C.c_uint32),
        ("fps", C.c_double),
        ("latency_ms", C.c_double),
        ("video_frames", C.c_uint64),
        ("audio_packets", C.c_uint64),
        ("audio_sample_rate", C.c_uint32),
        ("audio_channels", C.c_uint32),
        ("failure_kind", C.c_int32),
        ("failure_stage", C.c_int32),
        ("error_code", C.c_int32),
        ("message", C.c_wchar * 192),
    ]


class VideoFrameInfo(C.Structure):
    _fields_ = [
        ("struct_size", C.c_uint32),
        ("api_version", C.c_uint32),
        ("width", C.c_uint32),
        ("height", C.c_uint32),
        ("stride", C.c_uint32),
        ("pixel_format", C.c_uint32),
        ("timestamp_100ns", C.c_int64),
    ]


class AudioPacketInfo(C.Structure):
    _fields_ = [
        ("struct_size", C.c_uint32),
        ("api_version", C.c_uint32),
        ("sequence", C.c_uint64),
        ("sample_rate", C.c_uint32),
        ("channels", C.c_uint16),
        ("bits_per_sample", C.c_uint16),
    ]


PIXEL_FORMAT_BGRA8 = 1
PIXEL_FORMAT_NV12 = 2


@dataclass(slots=True)
class Frame:
    width: int
    height: int
    stride: int
    pixel_format: int
    timestamp_100ns: int
    data: bytes

    @property
    def bgra(self) -> bool:
        return self.pixel_format == PIXEL_FORMAT_BGRA8


@dataclass(slots=True)
class AudioPacket:
    sequence: int
    sample_rate: int
    channels: int
    bits_per_sample: int
    data: bytes


def _text(buffer) -> str:
    """读取 ctypes 的 wchar 缓冲区。

    ctypes 对结构体中的 ``c_wchar * N`` 字段，实例属性访问会自动转换成 ``str``，
    因此这里必须同时兼容「已是 str」和「仍是数组」两种入参。
    """
    if isinstance(buffer, str):
        return buffer
    if isinstance(buffer, bytes):
        return buffer.decode("utf-8", "replace")
    try:
        return str(buffer.value)
    except (ValueError, AttributeError):
        return ""


class Core:
    """对 iPhoneMirror.Core.dll 的线程安全薄封装。"""

    def __init__(self, runtime_root: Path, dll_name: str = "iPhoneMirror.Core.dll") -> None:
        self.root = Path(runtime_root)
        dll_path = self.root / dll_name
        if not dll_path.is_file():
            raise CoreError(NOT_INITIALIZED, f"找不到核心 DLL: {dll_path}", call="load")
        # 核心依赖同目录的 libusb-1.0 / libusb0 / VC 运行库。
        os.add_dll_directory(str(self.root))
        os.environ["PATH"] = str(self.root) + os.pathsep + os.environ.get("PATH", "")
        self._lock = threading.RLock()
        self._dll = C.CDLL(str(dll_path))
        self._bind()
        self._frame_capacity = 4 * 1024 * 1024
        self._frame_buffer = (C.c_ubyte * self._frame_capacity)()
        self._audio_capacity = 1024 * 1024
        self._audio_buffer = (C.c_ubyte * self._audio_capacity)()
        self._initialized = False

    # ------------------------------------------------------------------ #
    # 绑定
    # ------------------------------------------------------------------ #
    def _bind(self) -> None:
        d = self._dll
        c_i32, c_u32, c_u64, c_i64 = C.c_int32, C.c_uint32, C.c_uint64, C.c_int64
        wstr = C.c_wchar_p

        d.im_initialize.argtypes = []
        d.im_initialize.restype = c_i32
        d.im_shutdown.argtypes = []
        d.im_shutdown.restype = None
        d.im_api_version.argtypes = []
        d.im_api_version.restype = c_u32
        d.im_last_error.argtypes = []
        d.im_last_error.restype = wstr
        d.im_log_message.argtypes = [wstr]
        d.im_log_message.restype = c_i32

        d.im_refresh_devices.argtypes = [C.POINTER(DeviceInfo), C.POINTER(c_u32)]
        d.im_refresh_devices.restype = c_i32
        d.im_refresh_devices_ex.argtypes = [C.POINTER(DeviceInfo), C.POINTER(c_u32), c_i32]
        d.im_refresh_devices_ex.restype = c_i32
        d.im_refresh_wireless_devices.argtypes = [C.POINTER(DeviceInfo), C.POINTER(c_u32)]
        d.im_refresh_wireless_devices.restype = c_i32
        d.im_get_environment.argtypes = [C.POINTER(EnvironmentInfo)]
        d.im_get_environment.restype = c_i32
        d.im_is_libusb0_device_available.argtypes = [wstr, C.POINTER(c_i32)]
        d.im_is_libusb0_device_available.restype = c_i32

        d.im_wireless_receiver_start_with_port.argtypes = [wstr, wstr, c_u32, c_u32, c_u32, c_u32]
        d.im_wireless_receiver_start_with_port.restype = c_i32
        d.im_wireless_receiver_stop.argtypes = []
        d.im_wireless_receiver_stop.restype = None
        d.im_wireless_receiver_get_status.argtypes = [C.POINTER(c_i32), C.POINTER(c_i32)]
        d.im_wireless_receiver_get_status.restype = c_i32

        d.im_session_create.argtypes = [wstr, C.POINTER(CaptureOptions), C.POINTER(c_u64)]
        d.im_session_create.restype = c_i32
        d.im_wireless_session_create.argtypes = [wstr, C.POINTER(CaptureOptions), C.POINTER(c_u64)]
        d.im_wireless_session_create.restype = c_i32
        d.im_session_stop.argtypes = [c_u64]
        d.im_session_stop.restype = c_i32
        d.im_session_destroy.argtypes = [c_u64]
        d.im_session_destroy.restype = None
        d.im_session_get_status.argtypes = [c_u64, C.POINTER(CaptureStatus)]
        d.im_session_get_status.restype = c_i32
        d.im_session_get_latest_video_timestamp.argtypes = [c_u64, C.POINTER(c_i64)]
        d.im_session_get_latest_video_timestamp.restype = c_i32
        d.im_session_copy_latest_video_frame.argtypes = [
            c_u64, C.POINTER(VideoFrameInfo), C.POINTER(C.c_uint8),
            C.POINTER(c_u32), c_u32, c_u32]
        d.im_session_copy_latest_video_frame.restype = c_i32
        d.im_session_copy_next_audio_packet.argtypes = [
            c_u64, c_u64, C.POINTER(AudioPacketInfo), C.POINTER(C.c_uint8),
            C.POINTER(c_u32)]
        d.im_session_copy_next_audio_packet.restype = c_i32
        d.im_session_set_video_preferences.argtypes = [c_u64, c_u32, c_u32, c_u32]
        d.im_session_set_video_preferences.restype = c_i32
        d.im_session_set_audio_enabled.argtypes = [c_u64, c_i32]
        d.im_session_set_audio_enabled.restype = c_i32
        d.im_session_set_audio_playback_preferences.argtypes = [c_u64, c_u32, c_i32, c_i32]
        d.im_session_set_audio_playback_preferences.restype = c_i32
        d.im_session_set_audio_volume.argtypes = [c_u64, C.c_float]
        d.im_session_set_audio_volume.restype = c_i32

    # ------------------------------------------------------------------ #
    # 基础
    # ------------------------------------------------------------------ #
    def last_error(self) -> str:
        with self._lock:
            return self._dll.im_last_error() or ""

    def api_version(self) -> int:
        with self._lock:
            return int(self._dll.im_api_version())

    def initialize(self) -> None:
        with self._lock:
            code = self._dll.im_initialize()
            if code != OK:
                raise CoreError(code, self.last_error(), call="im_initialize")
            self._initialized = True

    def shutdown(self) -> None:
        with self._lock:
            try:
                self._dll.im_shutdown()
            finally:
                self._initialized = False

    def log(self, message: str) -> None:
        text = (message or "").strip()
        if not text:
            return
        with self._lock:
            self._dll.im_log_message(text[:4096])

    # ------------------------------------------------------------------ #
    # 设备
    # ------------------------------------------------------------------ #
    def _fill_devices(self, call: str, entry: str, extra: Iterable = ()) -> list[dict]:
        args = list(extra)
        for _ in range(3):
            count = C.c_uint32(0)
            code = getattr(self._dll, entry)(None, C.byref(count), *args)
            if code == USB_CONFIGURATION_NOT_READY:
                raise CoreError(code, self.last_error(), call=call)
            if code != OK:
                raise CoreError(code, self.last_error(), call=call)
            if count.value == 0:
                return []
            array = (DeviceInfo * count.value)()
            for item in array:
                item.struct_size = C.sizeof(DeviceInfo)
                item.api_version = API_VERSION
                item.udid = ""
                item.name = ""
                item.product_type = ""
                item.os_version = ""
                item.connection_type = ""
                item.status = ""
            capacity = C.c_uint32(count.value)
            code = getattr(self._dll, entry)(array, C.byref(capacity), *args)
            if code == BUFFER_TOO_SMALL:
                continue
            if code != OK:
                raise CoreError(code, self.last_error(), call=call)
            written = min(capacity.value, count.value)
            return [self._device_dict(array[i]) for i in range(written)]
        raise CoreError(BUFFER_TOO_SMALL, "设备列表在读取期间持续变化", call=call)

    @staticmethod
    def _device_dict(item: DeviceInfo) -> dict:
        return {
            "deviceId": int(item.device_id),
            "muxPort": int(item.mux_port),
            "state": CONNECTION_STATES.get(int(item.state), "unknown"),
            "usbConnected": bool(item.usb_connected),
            "pairRecordPresent": bool(item.pair_record_present),
            "lockdownAccessible": bool(item.lockdown_accessible),
            "udid": _text(item.udid),
            "name": _text(item.name),
            "productType": _text(item.product_type),
            "osVersion": _text(item.os_version),
            "connectionType": _text(item.connection_type),
            "status": _text(item.status),
        }

    def devices(self, *, refresh_metadata: bool = False) -> list[dict]:
        with self._lock:
            if refresh_metadata:
                return self._fill_devices("im_refresh_devices_ex", "im_refresh_devices_ex", (1,))
            return self._fill_devices("im_refresh_devices", "im_refresh_devices")

    def wireless_devices(self) -> list[dict]:
        with self._lock:
            return self._fill_devices("im_refresh_wireless_devices",
                                      "im_refresh_wireless_devices")

    def environment(self) -> dict:
        with self._lock:
            info = EnvironmentInfo()
            info.struct_size = C.sizeof(EnvironmentInfo)
            info.api_version = API_VERSION
            code = self._dll.im_get_environment(C.byref(info))
            if code != OK:
                raise CoreError(code, self.last_error(), call="im_get_environment")
            return {
                "serviceInstalled": bool(info.apple_mobile_device_service_installed),
                "serviceRunning": bool(info.apple_mobile_device_service_running),
                "standardMuxAvailable": bool(info.standard_usbmux_available),
                "captureMuxAvailable": bool(info.capture_usbmux_available),
                "physicalAppleUsbDevices": int(info.physical_apple_usb_devices),
                "diagnostic": _text(info.diagnostic),
                "libusbRuntimeAvailable": bool(info.libusb_runtime_available),
                "usbdkBackendAvailable": bool(info.usbdk_backend_available),
                "libusbAppleDevices": int(info.libusb_apple_devices),
                "libusbVersion": _text(info.libusb_version),
                "usbdkBackendKnown": bool(info.usbdk_backend_known),
                "libusbAppleDevicesKnown": bool(info.libusb_apple_devices_known),
            }

    def libusb0_available(self, udid: str) -> bool:
        with self._lock:
            available = C.c_int32(0)
            code = self._dll.im_is_libusb0_device_available(udid, C.byref(available))
            if code != OK:
                raise CoreError(code, self.last_error(), call="im_is_libusb0_device_available")
            return bool(available.value)

    # ------------------------------------------------------------------ #
    # AirPlay 接收端
    # ------------------------------------------------------------------ #
    def start_receiver(self, name: str, host_path: Path, width: int, height: int,
                       fps: int, raop_port: int) -> None:
        with self._lock:
            code = self._dll.im_wireless_receiver_start_with_port(
                name, str(host_path), width, height, fps, raop_port)
            if code != OK:
                raise CoreError(code, self.last_error(),
                                call="im_wireless_receiver_start_with_port")

    def stop_receiver(self) -> None:
        with self._lock:
            self._dll.im_wireless_receiver_stop()

    def receiver_status(self) -> dict:
        with self._lock:
            running, ready = C.c_int32(0), C.c_int32(0)
            code = self._dll.im_wireless_receiver_get_status(C.byref(running), C.byref(ready))
            if code != OK:
                raise CoreError(code, self.last_error(), call="im_wireless_receiver_get_status")
            return {"running": bool(running.value), "ready": bool(ready.value)}

    # ------------------------------------------------------------------ #
    # 会话
    # ------------------------------------------------------------------ #
    @staticmethod
    def make_options(*, width: int = 0, height: int = 0, fps: int = 0,
                     play_audio: bool = False, volume: float = 1.0,
                     usb_compatibility: bool = False) -> CaptureOptions:
        options = CaptureOptions()
        options.struct_size = C.sizeof(CaptureOptions)
        options.api_version = API_VERSION
        options.requested_width = width
        options.requested_height = height
        options.target_fps = fps
        options.play_audio = 1 if play_audio else 0
        options.audio_volume = max(0.0, min(1.0, volume))
        for index in range(5):
            options.reserved[index] = 0
        # Core API v18: 0 = QuickTime/Valeria, 1 = native AirPlay over USB.
        options.reserved[2] = 0 if usb_compatibility else 1
        return options

    def create_session(self, udid: str, options: CaptureOptions, *,
                       wireless: bool = False) -> int:
        with self._lock:
            handle = C.c_uint64(0)
            entry = self._dll.im_wireless_session_create if wireless else self._dll.im_session_create
            code = entry(udid, C.byref(options), C.byref(handle))
            if code != OK:
                raise CoreError(code, self.last_error(),
                                call="im_wireless_session_create" if wireless
                                else "im_session_create")
            return int(handle.value)

    def stop_session(self, handle: int) -> int:
        with self._lock:
            return int(self._dll.im_session_stop(handle))

    def destroy_session(self, handle: int) -> None:
        with self._lock:
            self._dll.im_session_destroy(handle)

    def session_status(self, handle: int) -> dict:
        with self._lock:
            status = CaptureStatus()
            status.struct_size = C.sizeof(CaptureStatus)
            status.api_version = API_VERSION
            code = self._dll.im_session_get_status(handle, C.byref(status))
            if code != OK:
                raise CoreError(code, self.last_error(), call="im_session_get_status")
            return {
                "state": CAPTURE_STATES.get(int(status.state), "unknown"),
                "stateCode": int(status.state),
                "width": int(status.width),
                "height": int(status.height),
                "fps": float(status.fps),
                "latencyMs": float(status.latency_ms),
                "videoFrames": int(status.video_frames),
                "audioPackets": int(status.audio_packets),
                "audioSampleRate": int(status.audio_sample_rate),
                "audioChannels": int(status.audio_channels),
                "failureKind": CAPTURE_FAILURE_KINDS.get(int(status.failure_kind), "unknown"),
                "failureStage": CAPTURE_FAILURE_STAGES.get(int(status.failure_stage), "unknown"),
                "errorCode": int(status.error_code),
                "message": _text(status.message),
            }

    def latest_timestamp(self, handle: int) -> int:
        with self._lock:
            value = C.c_int64(0)
            code = self._dll.im_session_get_latest_video_timestamp(handle, C.byref(value))
            if code != OK:
                return 0
            return int(value.value)

    # ------------------------------------------------------------------ #
    # 帧与音频
    # ------------------------------------------------------------------ #
    def _ensure_frame_capacity(self, required: int) -> None:
        if required <= self._frame_capacity:
            return
        capacity = max(required, self._frame_capacity * 2)
        self._frame_buffer = (C.c_ubyte * capacity)()
        self._frame_capacity = capacity

    def copy_frame(self, handle: int, max_width: int = 0, max_height: int = 0) -> Frame | None:
        """拷贝最新解码帧（BGRA8）。max_* 为 0 表示原始分辨率。"""
        with self._lock:
            info = VideoFrameInfo()
            info.struct_size = C.sizeof(VideoFrameInfo)
            info.api_version = API_VERSION
            for _ in range(2):
                capacity = C.c_uint32(self._frame_capacity)
                pointer = C.cast(self._frame_buffer, C.POINTER(C.c_uint8))
                code = self._dll.im_session_copy_latest_video_frame(
                    handle, C.byref(info), pointer, C.byref(capacity), max_width, max_height)
                if code == BUFFER_TOO_SMALL:
                    self._ensure_frame_capacity(int(capacity.value))
                    continue
                if code != OK:
                    return None
                size = int(capacity.value)
                if size <= 0:
                    return None
                data = C.string_at(C.addressof(self._frame_buffer), size)
                return Frame(width=int(info.width), height=int(info.height),
                             stride=int(info.stride), pixel_format=int(info.pixel_format),
                             timestamp_100ns=int(info.timestamp_100ns), data=data)
            return None

    def copy_audio(self, handle: int, after_sequence: int) -> AudioPacket | None:
        """取 after_sequence 之后最旧的一包 PCM；没有新包时返回 None。"""
        with self._lock:
            info = AudioPacketInfo()
            info.struct_size = C.sizeof(AudioPacketInfo)
            info.api_version = API_VERSION
            capacity = C.c_uint32(self._audio_capacity)
            pointer = C.cast(self._audio_buffer, C.POINTER(C.c_uint8))
            code = self._dll.im_session_copy_next_audio_packet(
                handle, after_sequence, C.byref(info), pointer, C.byref(capacity))
            if code != OK:
                return None
            size = int(capacity.value)
            if size <= 0:
                return None
            data = C.string_at(C.addressof(self._audio_buffer), size)
            return AudioPacket(sequence=int(info.sequence), sample_rate=int(info.sample_rate),
                               channels=int(info.channels),
                               bits_per_sample=int(info.bits_per_sample), data=data)

    def set_video_preferences(self, handle: int, max_width: int, max_height: int,
                              max_fps: int) -> None:
        with self._lock:
            code = self._dll.im_session_set_video_preferences(
                handle, max_width, max_height, max_fps)
            if code != OK:
                raise CoreError(code, self.last_error(), call="im_session_set_video_preferences")

    def route_audio(self, handle: int, phone: bool) -> None:
        with self._lock:
            code = self._dll.im_session_set_audio_playback_preferences(handle, 0, 0, int(phone))
            if code != OK:
                raise CoreError(code, self.last_error(), call="im_session_set_audio_playback_preferences")

    def set_audio_enabled(self, handle: int, enabled: bool) -> None:
        with self._lock:
            code = self._dll.im_session_set_audio_enabled(handle, 1 if enabled else 0)
            if code != OK:
                raise CoreError(code, self.last_error(), call="im_session_set_audio_enabled")

    def set_audio_volume(self, handle: int, volume: float) -> None:
        with self._lock:
            code = self._dll.im_session_set_audio_volume(handle, max(0.0, min(1.0, volume)))
            if code != OK:
                raise CoreError(code, self.last_error(), call="im_session_set_audio_volume")
