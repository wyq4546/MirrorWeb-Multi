import asyncio
import struct
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from server import main as m


class Display(unittest.IsolatedAsyncioTestCase):
    async def test_usb_audio_route(self):
        from types import SimpleNamespace
        core = MagicMock()
        core.create_session.return_value = 7
        service = m.MirrorService(m.config_module.load(None), asyncio.get_running_loop(), owner=SimpleNamespace(core=core))
        with patch.object(service, '_worker'), patch.object(service, 'snapshot', return_value={}):
            session = service.start_session(udid='test', interactive=True)
            try:
                core.route_audio.assert_called_once_with(7, True)
                self.assertTrue(session.phone_audio)
                service._cmd_set_video(None, {'phoneAudio':False})
                core.route_audio.assert_called_with(7, False)
                self.assertFalse(session.phone_audio)
            finally:
                service.stop_session()

    async def test_out_of_order_and_native_resume(self):
        session = m.Session(1, 'test', False, 1440, 60, 90, False)
        session.native_time -= 1
        service = MagicMock(session=session)
        proc = MagicMock(returncode=None)
        proc.wait = AsyncMock()
        packets = iter([b'OK', struct.pack('<IHHII', 2, 2, 4, 1, 80), b'2',
                        struct.pack('<IHHII', 1, 2, 4, 1, 90), b'1',
                        struct.pack('<IHHII', 3, 2, 4, 1, 95), b'3'])

        async def read(n):
            data = next(packets, None)
            if data is None:
                raise asyncio.CancelledError
            if data == b'3':
                session.native_time = m.time.monotonic()
            return data

        proc.stdout.readexactly = read
        with patch.object(asyncio, 'create_subprocess_exec', return_value=proc), patch.object(asyncio, 'sleep', new=AsyncMock()):
            with self.assertRaises(asyncio.CancelledError):
                await m.MirrorService._backup(service, session)
        service.video_sink.put.assert_called_once()
        self.assertEqual(service.video_sink.put.call_args.args[0][-1], b'2')
        self.assertEqual(proc.stdin.write.call_count, 4)
        proc.kill.assert_called_once()
