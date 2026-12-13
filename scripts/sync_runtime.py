"""把 iPhoneMirror 发布目录里 MirrorWeb 需要的最小运行时复制到 ./runtime。

用法：

    python scripts/sync_runtime.py                      # 从 config.json 的 runtime.root 复制
    python scripts/sync_runtime.py --source D:/some/dir  # 指定来源
    python scripts/sync_runtime.py --link               # 建立目录联接而不是复制

复制完成后把 config.json 的 runtime.root 改成 "./runtime"。
不复制 ffmpeg、虚拟摄像头与主程序 EXE —— MirrorWeb 用不到。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TARGET = PROJECT_ROOT / "runtime"

FILES = [
    "iPhoneMirror.Core.dll",
    "iPhoneMirror.UsbConfigurationSwitch.exe",
    "LICENSE",
    "THIRD_PARTY_NOTICES.md",
    "libusb-1.0.dll",
    "libusb0.dll",
    "msvcp140.dll",
    "vcruntime140.dll",
    "vcruntime140_1.dll",
    "iPhoneMirror.Driver.exe",
]
DIRECTORIES = [
    "licenses",
    "Wireless",
    "tools/iUsbBridge.exe",
    "tools/iUsbBridge.runtime.json",
    "tools/_internal",
    "tools/ddi",
    "tools/CoreDevice",
]


def human(size: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def copy_file(source: Path, target: Path) -> int:
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    return target.stat().st_size


def copy_tree(source: Path, target: Path) -> int:
    total = 0
    for item in source.rglob("*"):
        relative = item.relative_to(source)
        destination = target / relative
        if item.is_dir():
            destination.mkdir(parents=True, exist_ok=True)
        elif item.is_file():
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, destination)
            total += destination.stat().st_size
    return total


def main() -> int:
    parser = argparse.ArgumentParser(description="同步 MirrorWeb 最小运行时")
    parser.add_argument("--source", type=Path, default=None, help="iPhoneMirror 发布目录")
    parser.add_argument("--link", action="store_true", help="用目录联接代替复制（需管理员或开发者模式）")
    args = parser.parse_args()

    source = args.source
    if source is None:
        config_path = PROJECT_ROOT / "config.json"
        if not config_path.is_file():
            print("找不到 config.json，请用 --source 指定来源目录", file=sys.stderr)
            return 2
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        source = Path(raw["runtime"]["root"])
        if not source.is_absolute():
            source = PROJECT_ROOT / source
    source = source.expanduser()
    if source.resolve() == TARGET.resolve():
        print("当前已使用项目内置运行库，需要更新时请用 --source 指定来源。")
        return 0
    if not source.is_dir():
        print(f"来源目录不存在: {source}", file=sys.stderr)
        return 2

    TARGET.mkdir(parents=True, exist_ok=True)
    total = 0
    for name in FILES:
        item = source / name
        if not item.is_file():
            print(f"  跳过（缺失）: {name}")
            continue
        total += copy_file(item, TARGET / name)
        print(f"  文件 {name}")

    for name in DIRECTORIES:
        item = source / name
        if not item.exists():
            print(f"  跳过（缺失）: {name}")
            continue
        destination = TARGET / name
        if args.link and item.is_dir():
            if destination.exists():
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.symlink(item, destination, target_is_directory=True)
                print(f"  联接 {name}")
                continue
            except OSError as exc:
                print(f"  联接失败，改为复制 {name}: {exc}")
        if item.is_dir():
            total += copy_tree(item, destination)
        else:
            total += copy_file(item, destination)
        print(f"  目录 {name}")

    print(f"\n完成，共 {human(total)} → {TARGET}")
    print('把 config.json 里的 runtime.root 改成 "./runtime" 即可离线使用。')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
