"""Private per-device USB display fallback. No image files or network pairing."""
import asyncio
import os
import sys
import io
import struct
import time
from PIL import Image
from pathlib import Path

deps = Path(sys.executable).parent / 'snapshot_deps'
sys.path[:0] = [str(deps / d) for d in ('.','win32','win32/lib','pywin32_system32')]
_dll = os.add_dll_directory(str(deps / 'pywin32_system32'))
import psutil
from pymobiledevice3.usbmux import list_devices


async def run(uid):
    root = psutil.Process().parent()
    bridge = Path(sys.executable).parent / 'tools' / 'iUsbBridge.exe'
    processes = [p for p in root.children() if p.name().lower() == 'iusbbridge.exe'
                 and Path(p.exe()) == bridge and uid in p.cmdline()]
    connections = [c for p in processes for c in p.net_connections(kind='tcp')]
    for conn in connections:
        if conn.status != 'LISTEN' or conn.laddr.ip != '127.0.0.1':
            continue
        addr = f'127.0.0.1:{conn.laddr.port}'
        try:
            devices = await asyncio.wait_for(list_devices(usbmux_address=addr), 1)
        except Exception:
            continue
        if any(d.serial.replace('-', '').lower() == uid.replace('-', '').lower() for d in devices):
            os.environ['USBMUXD_SOCKET_ADDRESS'] = addr
            break
    else:
        raise RuntimeError('No matching bridge')
    from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
    from pymobiledevice3.dtx_service_provider import DtxServiceProvider

    class Hub(DtxServiceProvider):
        SERVICE_NAME = RSD_SERVICE_NAME = 'com.apple.instruments.dtservicehub'

    async with UserspaceRsdTunnel(serial=uid, autopair=False, remotepairing_fallback=False) as rsd:
        async with Hub(rsd) as hub:
            channel = await hub.dtx.open_channel('com.apple.instruments.server.services.screenshot')
            output = sys.stdout.buffer
            output.write(b'OK')
            output.flush()
            def encode(data):
                with Image.open(io.BytesIO(data), formats=['PNG']) as image:
                    buf = io.BytesIO()
                    image.convert('RGB').save(buf, 'JPEG', quality=90)
                    return image.size, buf.getvalue()

            async def fetch(seq):
                start = time.monotonic()
                data = bytes(await asyncio.wait_for(channel.invoke('takeScreenshot'), 3))
                elapsed = round((time.monotonic()-start)*1000)
                size, jpeg = await asyncio.to_thread(encode, data)
                output.write(struct.pack('<IHHII', seq, *size, len(jpeg), elapsed))
                output.write(jpeg)
                output.flush()

            # The parent grants at most two outstanding requests.
            async with asyncio.TaskGroup() as group:
                while request := await asyncio.to_thread(sys.stdin.buffer.read, 4):
                    group.create_task(fetch(struct.unpack('<I', request)[0]))


if __name__ == '__main__':
    asyncio.run(run(sys.argv[1]))
