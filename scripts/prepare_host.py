"""让宿主进程的「主模块目录」具备 iPhoneMirror.Core.dll 需要的伴生文件。

为什么需要这个脚本
------------------
iPhoneMirror.Core.dll 内部用 ``GetModuleFileNameW(nullptr, ...)`` 定位两个伴生组件，
而该 API 返回的是**当前进程的主模块**路径，不是 DLL 自己的路径：

1. ``<主模块目录>/iPhoneMirror.UsbConfigurationSwitch.exe``
   用于把 iPhone 切到 QuickTime USB 配置。缺失时报
   ``USB configuration helper is missing``（错误码 -2102）。

2. ``<主模块目录>/tools/iUsbBridge.exe``
   用于 ``--observe-orientation`` 监控屏幕方向。缺失时
   ``UsbOrientationMonitor::start()`` 直接返回 false，报
   ``Native AirPlay system orientation is unavailable``（错误码 -2111）。

iPhoneMirror 主程序的宿主是 ``iPhoneMirror.exe``，两个组件天然就在同目录；
MirrorWeb 的宿主是 ``python.exe``，因此必须把这两样东西补到
``sys.executable`` 所在目录。

做法
----
- ``iPhoneMirror.UsbConfigurationSwitch.exe`` 与 ``libusb0.dll``（helper 的唯一非系统依赖）
  直接复制，约 0.6 MB。
- ``tools/`` 目录约 200 MB，改用**目录联接**（junction）指向运行时，零拷贝、可逆。

用法
----

    python scripts/prepare_host.py            # 执行准备
    python scripts/prepare_host.py --check    # 只检查不改动
    python scripts/prepare_host.py --remove   # 撤销（删除联接与复制的文件）
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# 需要复制到主模块目录的文件
HOST_FILES = [
    "iPhoneMirror.UsbConfigurationSwitch.exe",
    "libusb0.dll",
]
# 需要以联接形式出现在主模块目录的目录
HOST_LINKS = ["tools"]


def load_runtime_root() -> Path:
    config_path = PROJECT_ROOT / "config.json"
    if not config_path.is_file():
        raise SystemExit("找不到 config.json")
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    root = Path(raw["runtime"]["root"]).expanduser()
    if not root.is_absolute():
        root = (config_path.parent / root).resolve()
    if not root.is_dir():
        raise SystemExit(f"运行时目录不存在: {root}")
    return root


def host_dir() -> Path:
    """核心看到的主模块目录 = 当前 python 解释器所在目录。"""
    return Path(sys.executable).resolve().parent


def is_junction(path: Path) -> bool:
    if not path.exists():
        return False
    try:
        attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
    except AttributeError:
        return False
    return bool(attrs & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT


def points_to(link: Path, target: Path) -> bool:
    """判断目录联接是否指向 ``target``。

    直接比较两侧 ``resolve()`` 的结果：``os.readlink`` 对 junction 返回的是
    ``\\\\?\\D:\\...`` 形式的 NT 路径，再交给 ``Path`` 解析容易出错。
    """
    try:
        return link.resolve() == target.resolve()
    except OSError:
        return False


def status(runtime: Path, host: Path) -> list[tuple[str, bool, str]]:
    rows: list[tuple[str, bool, str]] = []
    for name in HOST_FILES:
        src = runtime / name
        dst = host / name
        if not src.is_file():
            rows.append((name, False, "运行时里缺失"))
        elif dst.is_file() and dst.stat().st_size == src.stat().st_size:
            rows.append((name, True, "已就位"))
        else:
            rows.append((name, False, "待复制"))
    for name in HOST_LINKS:
        src = runtime / name
        dst = host / name
        if not src.is_dir():
            rows.append((name + "/", False, "运行时里缺失"))
        elif dst.is_dir() and points_to(dst, src):
            rows.append((name + "/", True, f"联接 → {src}"))
        elif dst.exists():
            rows.append((name + "/", False, "已存在但不是指向运行时的联接"))
        else:
            rows.append((name + "/", False, "待建联接"))
    return rows


def prepare(runtime: Path, host: Path) -> int:
    changed = 0
    for name in HOST_FILES:
        src = runtime / name
        dst = host / name
        if not src.is_file():
            print(f"  跳过（运行时缺失）: {name}")
            continue
        if dst.is_file() and dst.stat().st_size == src.stat().st_size:
            continue
        shutil.copy2(src, dst)
        print(f"  复制 {name} → {host}")
        changed += 1

    for name in HOST_LINKS:
        src = runtime / name
        dst = host / name
        if not src.is_dir():
            print(f"  跳过（运行时缺失）: {name}/")
            continue
        if dst.exists():
            if points_to(dst, src):
                continue
            print(f"  {dst} 已存在且不是指向运行时的联接，未覆盖。")
            continue
        # 目录联接（junction）不需要管理员权限，也不占额外空间。
        subprocess_run_junction(dst, src)
        print(f"  联接 {name}/ → {src}")
        changed += 1
    return changed


def subprocess_run_junction(link: Path, target: Path) -> None:
    import subprocess

    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise SystemExit(
            f"创建目录联接失败:\n{result.stdout}\n{result.stderr}\n"
            "可改用 --copy-tools 把 tools/ 直接复制过去。"
        )


def remove(host: Path) -> int:
    removed = 0
    for name in HOST_LINKS:
        dst = host / name
        if dst.exists() and is_junction(dst):
            # 只删联接本身，不动目标目录内容。
            os.rmdir(dst)
            print(f"  已删除联接 {name}/")
            removed += 1
    for name in HOST_FILES:
        dst = host / name
        if dst.is_file():
            dst.unlink()
            print(f"  已删除 {name}")
            removed += 1
    return removed


def main() -> int:
    parser = argparse.ArgumentParser(description="准备宿主目录以满足 iPhoneMirror.Core.dll 的伴生文件要求")
    parser.add_argument("--check", action="store_true", help="只检查不改动")
    parser.add_argument("--remove", action="store_true", help="撤销已做的改动")
    args = parser.parse_args()

    runtime = load_runtime_root()
    host = host_dir()
    print(f"运行时目录: {runtime}")
    print(f"主模块目录: {host}\n")

    if args.remove:
        n = remove(host)
        print(f"\n已撤销 {n} 项。")
        return 0

    rows = status(runtime, host)
    print("当前状态:")
    for name, ok, note in rows:
        print(f"  [{'OK' if ok else '--'}] {name:42} {note}")

    if args.check:
        pending = [r for r in rows if not r[1]]
        print(f"\n{'全部就绪' if not pending else f'还有 {len(pending)} 项待处理'}")
        return 0 if not pending else 1

    if all(r[1] for r in rows):
        print("\n全部就绪，无需改动。")
        return 0
    print()
    changed = prepare(runtime, host)
    print(f"\n完成，改动 {changed} 项。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
