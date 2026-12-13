"""Run from the project directory with python -m unittest test_wall."""
import asyncio
import json
import sys
import unittest
from unittest.mock import patch, MagicMock
try:
    import PIL
except ImportError:
    sys.modules["PIL"] = MagicMock()
from server import main as m

class Socket:
    def __init__(self):
        self.inbox = asyncio.Queue()
        self.messages = []
        self.video = []
    async def send_text(self, data):
        self.messages.append(json.loads(data))
    async def send_bytes(self, data):
        self.video.append(data)
    async def receive(self):
        data = await self.inbox.get()
        if data is None:
            raise m.WebSocketClosed(1000,"")
        return m.OP_TEXT, json.dumps(data).encode()

class Wall(unittest.IsolatedAsyncioTestCase):
    async def test_isolation(self):
        core = MagicMock()
        core.api_version.return_value = 18
        core.session_status.return_value = {}
        core.latest_timestamp.return_value = 0
        core.create_session.side_effect = [101,102]
        with patch.object(m,'Core',return_value=core):
            root=m.MirrorService(m.config_module.load(None),asyncio.get_running_loop())
            a,b=Socket(),Socket()
            tasks=[asyncio.create_task(root.serve_device(ws,uid)) for ws,uid in [(a,'A'),(b,'B')]]
            for ws in (a,b):
                ws.inbox.put_nowait(dict(cmd='start',udid='other',audio=False))
            await asyncio.sleep(.05)
            self.assertEqual([c.args[0] for c in core.create_session.call_args_list],['A','B'])
            dup=Socket()
            await root.serve_device(dup,'A')
            self.assertEqual(dup.messages[0]['type'],'busy')
            one,two=root.channels.values()
            self.assertIsNot(one.bridge,two.bridge)
            one.video_sink.put((1,1,1,b'first'))
            two.video_sink.put((2,2,2,b'second'))
            await asyncio.sleep(.04)
            self.assertEqual([ws.video[0][13:] for ws in (a,b)],[b'first',b'second'])
            a.inbox.put_nowait(None)
            await tasks[0]
            core.destroy_session.assert_called_once_with(101)
            self.assertEqual(two.session.handle,102)
            self.assertFalse(two.session.stop.is_set())
            b.inbox.put_nowait(None)
            await tasks[1]
            self.assertFalse(root.channels)
            core.destroy_session.assert_called_with(102)
            core.shutdown.assert_not_called()
