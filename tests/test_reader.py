import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

import reader
from aim import MQTT


class ReaderTests(unittest.TestCase):
    def test_mqtt_requires_credentials_and_sends_integer_litres(self):
        with self.assertRaises(ValueError):
            MQTT(True, "broker.invalid", 1883, "litres", "", "")
        with self.assertRaises(ValueError):
            MQTT(True, "", 1883, "litres", "user", "secret")
        mqtt = MQTT(True, "broker.invalid", 1883, "litres", "user", "secret")
        publisher = Mock()
        with patch.dict("sys.modules", {"paho.mqtt.publish": publisher}):
            reader.publish_litres(mqtt, "00012345")
        publisher.single.assert_called_once_with(
            "litres", payload="12345", hostname=mqtt.host, port=1883,
            qos=1, retain=True, auth={"username": "user", "password": "secret"})

    def test_mqtt_retries_only_pending_accepted_value(self):
        mqtt = MQTT(True, "broker.invalid", 1883, "litres", "user", "secret")
        with TemporaryDirectory() as directory, patch.object(reader, "publish_litres") as send:
            path = Path(directory) / "reading.json"
            samples = [dict(digits="00012345", confidence=95)] * 2
            send.side_effect = ConnectionRefusedError()
            with self.assertLogs(level="ERROR"):
                self.assertEqual(reader.update_state(path, samples, "a", mqtt)["mqtt"], "pending")
            send.reset_mock(side_effect=True)
            retry = reader.update_state(path, [], "b", mqtt)
            self.assertEqual(retry["status"], "retained")
            self.assertEqual(retry["mqtt"], "published")
            reader.update_state(path, [], "c", mqtt)
            send.assert_called_once_with(mqtt, "00012345")

    def test_only_complete_nondecreasing_consensus_refreshes_state(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "reading.json"

            def read(digits, when):
                samples = [dict(mode=m, digits=digits, confidence=95)
                           for m in ("gpio19", "both")]
                return reader.update_state(path, samples, when)

            self.assertEqual(read("0001234?", "a")["status"], "unavailable")
            self.assertFalse(path.exists())
            first = read("00012345", "b")
            self.assertEqual(first["status"], "fresh")
            for digits in ("0001235?", "00012344", "00000000"):
                result = read(digits, "c")
                self.assertEqual(result["status"], "retained")
                self.assertEqual(result["reading"], first["reading"])
                self.assertIsNone(result["best"])
            self.assertEqual(read("00012345", "d")["reading"]["captured_at"], "d")
            self.assertEqual(read("00012350", "e")["status"], "fresh")

    def test_settle_before_every_capture_and_cleanup_on_failure(self):
        events = []

        @contextmanager
        def light(mode):
            events.append(mode)
            try:
                yield
            finally:
                events.append("off")

        def frame():
            events.append("capture")
            if events.count("capture") == 3:
                raise OSError("camera failed")
            return Image.new("RGB", (100, 100))

        camera = Mock()
        camera.capture_image.side_effect = frame
        with patch.object(reader, "green_backlight", light), \
             patch("reader.time.sleep", events.append), self.assertRaises(OSError):
            reader.capture(camera, (0.1, 0.3, 0.8, 0.25))
        self.assertEqual(events, [
            "gpio19", 4, "capture", "off", "gpio20", 4, "capture", "off",
            "both", 4, "capture", "off",
        ])

    def test_consensus_beats_confident_outlier(self):
        a = dict(digits="00012345", confidence=85)
        b = dict(digits="00012345", confidence=90)
        c = dict(digits="00012346", confidence=99)
        self.assertIs(reader.choose([a, b, c]), b)
        self.assertIsNone(reader.choose([a, c, dict(b, reason="split")]))
        self.assertIsNone(reader.choose([dict(a, digits="0001234?")] * 3))

    def test_split_overrides_ocr(self):
        cell = np.zeros((68, 60), dtype=bool)
        cell[:, 20:30] = True
        last = cell.copy()
        with patch.object(reader, "wheels", return_value=([cell] * 7, [last, last])), \
             patch.object(reader, "ocr", side_effect=[("222222", 90), ("2222224", 88),
                                                      ("2222224", 87),
                                                      ("222222", 90), ("2222225", 97),
                                                      ("2222227", 45),
                                                      ("222222", 90)]):
            self.assertEqual(reader.recognize("both", None)["digits"], "22222224")
            self.assertEqual(reader.recognize("both", None)["digits"], "2222222?")
            last[26:40] = False
            self.assertEqual(reader.recognize("both", None)["digits"], "2222222?")
