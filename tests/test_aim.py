import http.client
import json
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, patch

import aim


EXAMPLE = Path(__file__).resolve().parent.parent / "config.json.example"


class ConfigTests(unittest.TestCase):
    def test_page_without_crop(self):
        config = aim.load_config(EXAMPLE)
        self.assertEqual(config.host, "0.0.0.0")
        self.assertIn(b"No reading area configured", aim.page(replace(config, crop=None)))

    def test_backlight_configuration(self):
        data = json.loads(EXAMPLE.read_text())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            for mode in ("gpio19", "gpio20", "both", "off"):
                with self.subTest(mode=mode):
                    path.write_text(json.dumps({**data, "backlight": mode}))
                    self.assertEqual(aim.load_config(path).backlight, mode)
            for mode in ("ir", None, [19, 20]):
                with self.subTest(mode=mode):
                    path.write_text(json.dumps({**data, "backlight": mode}))
                    with self.assertRaisesRegex(ValueError, "backlight must be one of"):
                        aim.load_config(path)
            del data["backlight"]
            path.write_text(json.dumps(data))
            self.assertEqual(aim.load_config(path).backlight, "off")

    def test_crop_and_invalid_configuration(self):
        data = json.loads(EXAMPLE.read_text())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            data["crop"] = [0.1, 0.3, 0.8, 0.25]
            path.write_text(json.dumps(data))
            config = aim.load_config(path)
            self.assertIn(b"left:10.0%;top:30.0%;width:80.0%;height:25.0%", aim.page(config))
            for crop in ([0.9, 0, 0.2, 1], [0, 0, 0, 1], [0, 0, True, 1], [0, 0, 10**400, 1]):
                with self.subTest(crop=crop):
                    data["crop"] = crop
                    path.write_text(json.dumps(data))
                    with self.assertRaises(ValueError):
                        aim.load_config(path)

    def test_lock_excludes_other_owner_and_releases(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "camera.lock")
            with aim.camera_lock(path):
                with self.assertRaisesRegex(RuntimeError, "camera is in use"):
                    with aim.camera_lock(path):
                        pass
            with aim.camera_lock(path):
                pass


def mock_gpio():
    module = ModuleType("gpiozero")
    lights = {pin: MagicMock() for pin in (19, 20)}
    for light in lights.values():
        light.__enter__.return_value = light
    module.DigitalOutputDevice = MagicMock(side_effect=lambda pin, **kwargs: lights[pin])
    return module, lights


class BacklightTests(unittest.TestCase):
    def test_enabled_modes_and_interrupt_cleanup(self):
        for mode, selected in (("gpio19", (19,)), ("gpio20", (20,)), ("both", (19, 20))):
            with self.subTest(mode=mode):
                module, lights = mock_gpio()
                with patch.dict("sys.modules", {"gpiozero": module}):
                    with self.assertRaises(KeyboardInterrupt):
                        with aim.green_backlight(mode):
                            for pin, light in lights.items():
                                self.assertEqual(light.on.call_count, int(pin in selected))
                            raise KeyboardInterrupt
                for light in lights.values():
                    light.off.assert_called_once()
                    light.__exit__.assert_called_once()

    def test_off_does_not_require_gpio(self):
        with patch.dict("sys.modules", {"gpiozero": None}):
            with aim.green_backlight("off"):
                pass


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.frames = aim.Frames()
        config = aim.load_config(EXAMPLE)
        self.server = aim.PreviewServer(("127.0.0.1", 0), self.frames, config)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.connection = http.client.HTTPConnection(*self.server.server_address, timeout=3)

    def tearDown(self):
        self.connection.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def test_page_and_unknown_path(self):
        self.connection.request("GET", "/")
        response = self.connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertIn(b'src="/stream.mjpg"', response.read())
        self.connection.request("GET", "/missing")
        response = self.connection.getresponse()
        self.assertEqual(response.status, 404)
        response.read()

    def test_mjpeg_frames(self):
        self.frames.write(b"first-jpeg")
        self.connection.request("GET", "/stream.mjpg")
        response = self.connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "multipart/x-mixed-replace; boundary=FRAME")
        self.assertEqual(response.fp.readline(), b"--FRAME\r\n")
        self.assertEqual(response.fp.readline(), b"Content-Type: image/jpeg\r\n")
        self.assertEqual(response.fp.readline(), b"Content-Length: 10\r\n")
        self.assertEqual(response.fp.readline(), b"\r\n")
        self.assertEqual(response.fp.read(12), b"first-jpeg\r\n")
        self.frames.write(b"next")
        self.assertEqual(response.fp.readline(), b"--FRAME\r\n")
        self.assertEqual(response.fp.readline(), b"Content-Type: image/jpeg\r\n")
        self.assertEqual(response.fp.readline(), b"Content-Length: 4\r\n")
        self.assertEqual(response.fp.readline(), b"\r\n")
        self.assertEqual(response.fp.read(6), b"next\r\n")
        response.close()


class CameraTests(unittest.TestCase):
    def test_camera_is_closed_if_recording_fails_to_start(self):
        camera = MagicMock()
        camera.start_recording.side_effect = RuntimeError("encoder failed")
        camera_module = ModuleType("picamera2")
        camera_module.Picamera2 = lambda: camera
        encoder_module = ModuleType("picamera2.encoders")
        encoder_module.MJPEGEncoder = lambda: "encoder"
        output_module = ModuleType("picamera2.outputs")
        output_module.FileOutput = lambda frames: frames
        modules = {
            "picamera2": camera_module,
            "picamera2.encoders": encoder_module,
            "picamera2.outputs": output_module,
        }
        modules["gpiozero"], lights = mock_gpio()
        with tempfile.TemporaryDirectory() as directory:
            config = replace(
                aim.load_config(EXAMPLE),
                lock_file=str(Path(directory) / "camera.lock"),
                backlight="both",
            )
            with patch.dict("sys.modules", modules), patch.object(aim, "PreviewServer"):
                with self.assertRaisesRegex(RuntimeError, "encoder failed"):
                    aim.run(config)
            camera.close.assert_called_once()
            camera.stop_recording.assert_not_called()
            for light in lights.values():
                light.on.assert_called_once()
                light.off.assert_called_once()
                light.__exit__.assert_called_once()
            with aim.camera_lock(config.lock_file):
                pass

    def test_camera_is_stopped_and_closed_when_server_exits(self):
        events = []

        class FakeCamera:
            def create_video_configuration(self, **kwargs):
                events.append(("configuration", kwargs))
                return "video"

            def configure(self, configuration):
                events.append(("configure", configuration))

            def start_recording(self, encoder, output):
                events.append(("start", encoder, output))

            def stop_recording(self):
                events.append(("stop",))

            def close(self):
                events.append(("close",))

        class FakeServer:
            def __init__(self, address, _frames, _config):
                events.append(("listen", address))

            def __enter__(self):
                return self

            def __exit__(self, *args):
                events.append(("server closed",))

            def serve_forever(self):
                raise KeyboardInterrupt

        camera_module = ModuleType("picamera2")
        camera_module.Picamera2 = FakeCamera
        encoder_module = ModuleType("picamera2.encoders")
        encoder_module.MJPEGEncoder = lambda: "encoder"
        output_module = ModuleType("picamera2.outputs")
        output_module.FileOutput = lambda frames: frames
        modules = {
            "picamera2": camera_module,
            "picamera2.encoders": encoder_module,
            "picamera2.outputs": output_module,
        }
        with tempfile.TemporaryDirectory() as directory:
            config = aim.load_config(EXAMPLE)
            config = aim.Config(
                config.host, config.port, config.width, config.height, config.fps,
                config.crop, str(Path(directory) / "camera.lock")
            )
            with patch.dict("sys.modules", modules), patch.object(aim, "PreviewServer", FakeServer):
                with self.assertRaises(KeyboardInterrupt):
                    aim.run(config)
            with aim.camera_lock(config.lock_file):
                pass
        self.assertIn(("configuration", {
            "main": {"size": (640, 480)}, "controls": {"FrameRate": 10}
        }), events)
        self.assertEqual(events[-3:], [("stop",), ("close",), ("server closed",)])


if __name__ == "__main__":
    unittest.main()
