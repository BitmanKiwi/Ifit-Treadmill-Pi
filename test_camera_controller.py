import asyncio
import tempfile
import unittest
from pathlib import Path
from camera_controller import CameraController, validate_settings

class Fake:
    def __init__(self):
        self.connected = self.owns_recording = False
        self.starts = self.stops = 0
    async def connect(self, report):
        self.connected = True
    async def start(self):
        self.starts += 1
        self.owns_recording = True
    async def stop(self):
        self.stops += 1
        self.owns_recording = False
        return "/DCIM/clip.mp4"
    async def disconnect(self):
        self.connected = False

async def until(predicate, timeout=4):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(.03)

class CameraTests(unittest.IsolatedAsyncioTestCase):
    async def test_session_pause_and_disconnect(self):
        with tempfile.TemporaryDirectory() as directory:
            state = [True,False,False]
            links = []
            def factory():
                link = Fake()
                links.append(link)
                return link
            path = Path(directory)/"settings.json"
            camera = CameraController(path, lambda:tuple(state), factory)
            camera.start_worker()
            try:
                await camera.configure({"enabled":True,"clip_duration_s":2,"interval_s":7})
                await until(lambda:camera.state=="ready")
                self.assertEqual(links[0].starts,0)
                state[:] = [True,True,True]
                await until(lambda:camera.state=="recording")
                state[2] = False
                await until(lambda:links[0].stops==1)
                self.assertTrue(links[0].connected)
                self.assertEqual(camera.last_file,"/DCIM/clip.mp4")
                state[:] = [True,False,False]
                await until(lambda:camera.state=="idle")
                self.assertFalse(links[0].connected)
                self.assertTrue(camera.settings["enabled"])
                reopened = CameraController(path, lambda:tuple(state), factory)
                reopened.load()
                self.assertEqual(reopened.settings,camera.settings)
            finally:
                await camera.close()

    async def test_disable_stops_current_recording(self):
        with tempfile.TemporaryDirectory() as directory:
            link = Fake()
            camera = CameraController(Path(directory)/"settings.json", lambda:(True,True,True),lambda:link)
            camera.start_worker()
            try:
                await camera.configure({"enabled":True,"clip_duration_s":3,"interval_s":8})
                await until(lambda:camera.state=="recording")
                await camera.configure({"enabled":False,"clip_duration_s":3,"interval_s":8})
                await until(lambda:camera.state=="disabled")
                self.assertEqual(link.stops,1)
                self.assertFalse(link.connected)
            finally:
                await camera.close()

    async def test_manual_clip_while_disabled_and_disconnected(self):
        with tempfile.TemporaryDirectory() as directory:
            link = Fake()
            camera = CameraController(Path(directory)/"settings.json",
                                      lambda:(False,False,False), lambda:link)
            camera.start_worker()
            try:
                await camera.configure({"enabled":False,"clip_duration_s":1,"interval_s":6})
                camera.request_manual_clip()
                await until(lambda:camera.state=="recording")
                self.assertEqual(camera.status()["clip_kind"],"manual")
                with self.assertRaises(RuntimeError):
                    camera.request_manual_clip()
                await until(lambda:camera.state=="disabled")
                self.assertEqual((link.starts,link.stops),(1,1))
                self.assertFalse(link.connected)
                self.assertEqual(camera.last_file,"/DCIM/clip.mp4")
                self.assertFalse(camera.status()["manual_pending"])
            finally:
                await camera.close()

    async def test_manual_cancel_during_recording(self):
        with tempfile.TemporaryDirectory() as directory:
            link = Fake()
            camera = CameraController(Path(directory)/"settings.json",
                                      lambda:(False,False,False), lambda:link)
            camera.start_worker()
            try:
                camera.request_manual_clip()
                await until(lambda:camera.state=="recording")
                camera.cancel_manual_clip()
                await until(lambda:camera.state=="disabled")
                self.assertEqual(link.stops,1)
                self.assertFalse(link.connected)
            finally:
                await camera.close()

    async def test_manual_cancel_during_discovery(self):
        class SlowLink(Fake):
            async def connect(self, report):
                await asyncio.sleep(30)
                self.connected = True
        with tempfile.TemporaryDirectory() as directory:
            link = SlowLink()
            camera = CameraController(Path(directory)/"settings.json",
                                      lambda:(False,False,False), lambda:link)
            camera.start_worker()
            try:
                camera.request_manual_clip()
                await until(lambda:camera.state=="connecting")
                camera.cancel_manual_clip()
                await until(lambda:camera.state=="disabled")
                self.assertEqual(link.starts,0)
                self.assertFalse(link.connected)
            finally:
                await camera.close()

    async def test_manual_stop_does_not_cancel_automatic(self):
        with tempfile.TemporaryDirectory() as directory:
            link = Fake()
            camera = CameraController(Path(directory)/"settings.json",
                                      lambda:(True,True,True), lambda:link)
            camera.start_worker()
            try:
                await camera.configure({"enabled":True,"clip_duration_s":2,"interval_s":7})
                await until(lambda:camera.state=="recording")
                self.assertEqual(camera.status()["clip_kind"],"automatic")
                camera.cancel_manual_clip()
                await asyncio.sleep(.4)
                self.assertEqual(link.stops,0)
                await until(lambda:link.stops==1)
            finally:
                await camera.close()

    def test_validation(self):
        for value in [True,0,121,2.5]:
            with self.assertRaises(ValueError):
                validate_settings({"enabled":True,"clip_duration_s":value,"interval_s":300})
        with self.assertRaises(ValueError):
            validate_settings({"enabled":True,"clip_duration_s":10,"interval_s":10})

if __name__=="__main__":
    unittest.main()
