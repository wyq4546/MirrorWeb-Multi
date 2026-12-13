# MirrorWeb 多设备版

在 Windows x64 上双击 Start-Wall.bat，打开 http://127.0.0.1:8766/ 。run.bat 使用同一入口。移动项目时保留完整的 runtime 文件夹，里面包含 Python 3.13、Pillow、PyAV、iPhoneMirror 采集核心、USB 工具、反控桥和 AirPlay 组件。USB 驱动和配对仍由所在电脑管理。

1. 用 USB 接入手机、解锁、信任电脑。刷新后勾选手机，点击开始投屏。不能识别时进入右上角单机页面检查环境。
2. 等每台手机出现画面后点击开启反控。反控需要对应设备支持、开发者模式及开发者镜像。按手机提示操作。
3. 默认单控，点击画面选中设备。同步控制开启时，从勾选且就绪的手机上点击或拖动。工具栏显示实际响应数量。手机应保持相同方向和界面，坐标按画面比例换算，指令到达时间可能不同。
4. 键盘操作需先点击画面。发送文字、主屏和音量按钮同样遵循同步开关。截图只针对单台设备。结束后点击停止投屏，关闭页面也会释放对应通道。

USB 设备墙默认使用「手机出声 · 流畅优先」。每台手机独立播放声音，音量由手机控制。可在工具栏切到「电脑出声」，此时浏览器仅播放当前设备的声音。如果打开拍摄页或相册时掉帧，切回手机出声。设备墙重新加载后默认恢复手机出声。支持 WebCodecs 的浏览器优先通过 WebSocket 接收低延迟 H.264，编解码失败时回退到 JPEG。画面旁显示实际编码、分辨率和帧率。本机耗时从电脑取帧算到浏览器提交绘制。单机与 AirPlay 设置见 /single.html。每台设备只允许一个设备墙通道。

USB 主流停帧时，设备墙可通过已配对的本机 USB 开发者连接临时获取画面。备用帧率较低，主流恢复后自动切回。移动项目时保留 runtime\snapshot_deps（pymobiledevice3 11.75.0 和 psutil 7.2.2 及其依赖）。log\mirrorweb.log 记录 audio_route、backup_active、backup_frame 和 native_resumed 等事件，log\capture.log 记录底层采集。备用画面仅在内存处理。

测试命令为 runtime\python.exe -m unittest test_wall test_backup 和 node test_wall.cjs。下方为原单机版的开发说明，当前多设备版的启动方式和目录以上文为准。

# MirrorWeb

浏览器里的 iPhone / iPad 投屏。核心复用 [iPhoneMirror](https://github.com/RayrenSX/iPhoneMirror)
的 C++ 采集内核（`iPhoneMirror.Core.dll`，C ABI v18）和 Python 反控桥（`iUsbBridge.exe`），
界面换成一张网页 —— 没有 WPF 主程序、没有驱动管理器 UI、没有录制/推流/虚拟摄像头。

## 它做什么

- USB（QuickTime 协议）与 AirPlay 投屏，画面在浏览器 canvas 里显示
- 系统声音在浏览器里播放（AudioWorklet 环形缓冲）
- 鼠标 / 触控屏 / 键盘反向控制（经 iUsbBridge，走 CoreDevice HID）
- 原始分辨率截图
- 只监听 `127.0.0.1`，没有账号、没有云端

## 它不做什么

录制、推流、虚拟摄像头、OCR、IPA 签名、设备管理、文件映射、自动更新、多设备并行。

## 目录

```
MirrorWeb/
├── config.json            运行时路径与默认画质
├── run.bat                Windows 启动脚本
├── requirements.txt       仅 Pillow
├── server/
│   ├── config.py          配置解析
│   ├── core.py            iPhoneMirror.Core.dll 的 ctypes 绑定
│   ├── bridge.py          iUsbBridge.exe 进程与协议
│   ├── ws.py              零依赖 WebSocket 服务端
│   └── main.py            HTTP + WebSocket + 帧泵
├── web/                   浏览器前端（原生 JS，无构建步骤）
├── scripts/
│   ├── prepare_host.py    把核心要求的伴生文件补到解释器目录（必需，见下）
│   └── sync_runtime.py    把最小运行时复制到 ./runtime
```

## 启动

```powershell
./run.bat
# 或者
python -m server.main --port 8765 --no-browser
```

浏览器打开 <http://127.0.0.1:8765/>。

### 伴生文件（重要）

`iPhoneMirror.Core.dll` 内部用 `GetModuleFileNameW(nullptr, ...)` 定位伴生组件，取的是
**宿主进程主模块**路径，不是 DLL 自己的路径。iPhoneMirror 主程序的宿主是
`iPhoneMirror.exe`，两者天然同目录；MirrorWeb 的宿主是 `python.exe`，所以必须补齐：

| 主模块目录下的路径 | 缺失时的报错 |
|---|---|
| `iPhoneMirror.UsbConfigurationSwitch.exe`（含 `libusb0.dll`） | `USB configuration helper is missing`（-2102） |
| `tools/iUsbBridge.exe` | `Native AirPlay system orientation is unavailable`（-2111） |

服务启动时会自动检查并补齐（`tools/` 约 200 MB，用目录联接，零拷贝）。也可以手动执行：

```powershell
python scripts/prepare_host.py          # 执行
python scripts/prepare_host.py --check  # 只检查
python scripts/prepare_host.py --remove # 撤销
```

换 Python 版本或换了安装位置后需要重新跑一次。

## 准备运行时

MirrorWeb 需要 iPhoneMirror 发布目录里的这些文件：

| 路径 | 用途 |
|---|---|
| `iPhoneMirror.Core.dll` | 采集内核（必需） |
| `libusb-1.0.dll` / `libusb0.dll` / `msvcp140.dll` / `vcruntime140*.dll` | 内核依赖 |
| `iPhoneMirror.UsbConfigurationSwitch.exe` | USB 配置切换（必需，会被复制到解释器目录） |
| `Wireless/` | AirPlay / DLNA 宿主 |
| `tools/iUsbBridge.exe` + `iUsbBridge.runtime.json` + `_internal/` | 反控桥（必需，三者必须同时存在） |
| `tools/ddi/` | 开发者镜像 |
| `tools/CoreDevice/` | 实验性 CoreDevice 媒体解码器 |
| `iPhoneMirror.Driver.exe` | 驱动管理器（仅在需要装 libusb0 过滤驱动时用） |

默认直接引用 `D:/code/iPhoneMirror-v1.8.5-pre7-win-x64`。想要一份独立目录：

```powershell
python scripts/sync_runtime.py
# 然后把 config.json 的 runtime.root 改成 "./runtime"
```

## 系统前置

Windows 需要 Apple 的 USB 驱动。检查方式：`environment` 指令里的 `serviceRunning` 为 `true`。

缺失时用 winget 装：

```powershell
winget install --id Apple.AppleMobileDeviceSupport
```

若已装但报「later version already installed」而驱动实际残缺，先卸载旧版再装：

```powershell
msiexec /x {35B5DA0A-868F-41A1-8BDF-26ABB8525F3D} /qn
winget install --id Apple.AppleMobileDeviceSupport
```

设备管理器里 Apple 设备若显示「已禁用」（问题代码 22），启用即可：

```powershell
Get-PnpDevice -PresentOnly | Where-Object InstanceId -match VID_05AC | Enable-PnpDevice
```

## 启动

```powershell
./run.bat
# 或者
python -m server.main --port 8765 --no-browser
```

浏览器打开 <http://127.0.0.1:8765/>。

## 使用顺序

1. **USB 投屏**：数据线连接 iPhone → 解锁 → 信任此电脑 → 网页左侧“刷新” → 选中设备 → “开始投屏”。
   如果提示 libusb0 不可用，点“打开驱动管理器”安装过滤驱动（**不要用 Zadig 替换 Apple 父设备驱动**）。
2. **AirPlay 投屏**：启动接收端 → 手机控制中心 → 屏幕镜像 → 选 `MirrorWeb` → 刷新设备列表 → 选中 → 开始投屏。
3. **反向控制**：先投屏，再点“启动反控”。
   - 需要 iOS / iPadOS 17.4+、开发者模式、开发者镜像
   - 桥接器就绪后，在画面上点击/拖动即触控，键盘直接转发，底部按钮发硬件键
   - `Ctrl+V` 把电脑剪贴板文本粘贴到手机
   - 停止投屏时会自动先释放反控桥（反控占用了 USBMux 接口，必须先释放内核才能恢复 USB 配置）

## 画质与带宽

`config.json` 的 `video` 段：

| 键 | 默认 | 说明 |
|---|---|---|
| `maxLongEdge` | 1280 | 交给内核缩放后的长边像素上限 |
| `maxFps` | 30 | 取帧节流上限 |
| `jpegQuality` | 78 | JPEG 质量（40–95） |

网页里可以随时改，改动立即生效，不用重启会话。局域网访问时把 `maxLongEdge` 降到 960、`maxFps` 降到 24。

## 传输协议

WebSocket `/ws`，服务端 → 浏览器：

```
0x01 视频 JPEG   [u8 type][u16 w][u16 h][u64 timestamp_100ns][jpeg...]
0x02 音频 PCM    [u8 type][u32 rate][u16 channels][u16 bits][u64 seq][pcm s16le...]
0x03 截图 JPEG   [u8 type][u16 w][u16 h][jpeg...]
```

其余为文本 JSON（`hello` / `devices` / `state` / `bridge` / `error` …）。
浏览器 → 服务端只有文本 JSON 指令：`devices` `start` `stop` `set_video` `screenshot`
`airplay_start` `airplay_stop` `bridge_start` `bridge_stop` `touch` `keys` `button`
`paste` `read_clipboard` `environment` `driver_open`。

## 常见问题

| 现象 | 处理 |
|---|---|
| 设备列表为空 | Apple Mobile Device Service 未运行，或未信任此电脑；先看“环境”卡片 |
| 设备显示 `usb_present_no_mux` | Windows 认得 USB 但 Apple 通信不通：驱动未装/残缺、设备被禁用（问题码 22）、或设备还停在 QuickTime 配置 |
| `USB configuration helper is missing` | 解释器目录缺 `iPhoneMirror.UsbConfigurationSwitch.exe`，跑 `python scripts/prepare_host.py` |
| `Native AirPlay system orientation is unavailable` | 解释器目录缺 `tools/iUsbBridge.exe`，同上 |
| 停止投屏后设备一直 `usb_present_no_mux` | 禁用再启用 Apple 设备强制重新枚举；仍不行就插拔数据线 |
| 提示 libusb0 不可用 | 用驱动管理器安装过滤驱动，主程序只做只读检测 |
| 有画面没声音 | 勾选“浏览器播放声音”；浏览器要求先有一次点击才能出声 |
| 反控一直准备中 | 需要开发者模式 + 开发者镜像；看“日志”卡片里的桥接器事件码 |
| 反控启动后投屏断开 | 先启动投屏再启动反控；反控会接管 USBMux 接口 |
| 画面卡顿 | 降低长边上限或帧率；浏览器最多并发解码 2 帧，超出直接丢帧 |

## 许可

MirrorWeb 自有代码可自由使用；`runtime/` 与 iPhoneMirror 发布目录内的组件遵循其各自许可
（iPhoneMirror 为 GPL-3.0-only）。

