"""MirrorWeb 配置加载与路径解析。

配置文件为仓库根目录的 config.json。所有相对路径都相对 ``runtime.root`` 解析，
这样发布目录可以整体搬到别处而不必改配置。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_ROOT / "config.json"
WEB_ROOT = PROJECT_ROOT / "web"


class ConfigError(RuntimeError):
    """配置文件缺失、无法解析或关键路径不存在。"""


@dataclass(slots=True)
class RuntimePaths:
    root: Path
    core_dll: Path
    wireless_host: Path
    bridge_exe: Path
    bridge_manifest: Path
    ddi_dir: Path
    driver_manager: Path

    def describe(self) -> dict[str, str]:
        return {
            "root": str(self.root),
            "coreDll": str(self.core_dll),
            "wirelessHost": str(self.wireless_host),
            "bridgeExe": str(self.bridge_exe),
            "ddiDir": str(self.ddi_dir),
        }


@dataclass(slots=True)
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    open_browser: bool = True


@dataclass(slots=True)
class VideoConfig:
    max_long_edge: int = 1280
    max_fps: int = 30
    jpeg_quality: int = 78
    usb_compatibility: bool = False


@dataclass(slots=True)
class AudioConfig:
    browser: bool = True
    local_windows_playback: bool = False


@dataclass(slots=True)
class AirPlayConfig:
    name: str = "MirrorWeb"
    raop_port: int = 5001
    width: int = 1920
    height: int = 1080
    fps: int = 60


@dataclass(slots=True)
class ControlConfig:
    rate_hz: int = 120
    mode: str = "usb"


@dataclass(slots=True)
class AppConfig:
    runtime: RuntimePaths
    server: ServerConfig = field(default_factory=ServerConfig)
    video: VideoConfig = field(default_factory=VideoConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    airplay: AirPlayConfig = field(default_factory=AirPlayConfig)
    control: ControlConfig = field(default_factory=ControlConfig)
    raw: dict[str, Any] = field(default_factory=dict)


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return default


def _as_int(value: Any, default: int, *, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, number))


def _resolve(root: Path, value: Any, fallback: str) -> Path:
    text = str(value) if value else fallback
    candidate = Path(text)
    return candidate if candidate.is_absolute() else (root / candidate)


def load(path: Path | None = None) -> AppConfig:
    config_path = path or CONFIG_PATH
    if not config_path.is_file():
        raise ConfigError(f"找不到配置文件: {config_path}")
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"配置文件不是合法 JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("配置文件顶层必须是对象")

    runtime_raw = raw.get("runtime") or {}
    if not isinstance(runtime_raw, dict):
        raise ConfigError("runtime 必须是对象")
    root_text = runtime_raw.get("root")
    if not root_text:
        raise ConfigError("runtime.root 未配置（指向 iPhoneMirror 发布目录）")
    root = Path(str(root_text)).expanduser()
    if not root.is_absolute():
        root = (config_path.parent / root).resolve()
    if not root.is_dir():
        raise ConfigError(f"runtime.root 不存在: {root}")

    runtime = RuntimePaths(
        root=root,
        core_dll=_resolve(root, runtime_raw.get("coreDll"), "iPhoneMirror.Core.dll"),
        wireless_host=_resolve(root, runtime_raw.get("wirelessHost"),
                               "Wireless/iPhoneMirror.WirelessHost.exe"),
        bridge_exe=_resolve(root, runtime_raw.get("bridgeExe"), "tools/iUsbBridge.exe"),
        bridge_manifest=_resolve(root, runtime_raw.get("bridgeManifest"),
                                 "tools/iUsbBridge.runtime.json"),
        ddi_dir=_resolve(root, runtime_raw.get("ddiDir"), "tools/ddi"),
        driver_manager=_resolve(root, runtime_raw.get("driverManager"),
                                "iPhoneMirror.Driver.exe"),
    )

    server_raw = raw.get("server") or {}
    video_raw = raw.get("video") or {}
    audio_raw = raw.get("audio") or {}
    airplay_raw = raw.get("airplay") or {}
    control_raw = raw.get("control") or {}

    server = ServerConfig(
        host=str(server_raw.get("host") or "127.0.0.1"),
        port=_as_int(server_raw.get("port"), 8765, minimum=1, maximum=65535),
        open_browser=_as_bool(server_raw.get("openBrowser"), True),
    )
    video = VideoConfig(
        usb_compatibility=_as_bool(video_raw.get("usbCompatibility"), False),
        max_long_edge=_as_int(video_raw.get("maxLongEdge"), 1280, minimum=240, maximum=4096),
        max_fps=_as_int(video_raw.get("maxFps"), 30, minimum=1, maximum=60),
        jpeg_quality=_as_int(video_raw.get("jpegQuality"), 78, minimum=40, maximum=95),
    )
    audio = AudioConfig(
        browser=_as_bool(audio_raw.get("browser"), True),
        local_windows_playback=_as_bool(audio_raw.get("localWindowsPlayback"), False),
    )
    airplay = AirPlayConfig(
        name=str(airplay_raw.get("name") or "MirrorWeb"),
        raop_port=_as_int(airplay_raw.get("raopPort"), 5001, minimum=1024, maximum=65535),
        width=_as_int(airplay_raw.get("width"), 1920, minimum=320, maximum=3840),
        height=_as_int(airplay_raw.get("height"), 1080, minimum=320, maximum=2160),
        fps=_as_int(airplay_raw.get("fps"), 60, minimum=15, maximum=120),
    )
    control = ControlConfig(
        rate_hz=_as_int(control_raw.get("rateHz"), 120, minimum=30, maximum=240),
        mode=str(control_raw.get("mode") or "usb").lower(),
    )
    if control.mode not in {"usb", "wireless"}:
        control.mode = "usb"

    return AppConfig(runtime=runtime, server=server, video=video, audio=audio,
                     airplay=airplay, control=control, raw=raw)
