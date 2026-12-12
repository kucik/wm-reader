#!/usr/bin/env python3
"""On-demand camera preview for positioning the water meter camera."""

import argparse
import fcntl
import html
import io
import json
import logging
import signal
import threading
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


BACKLIGHT_PINS = {"off": (), "gpio19": (19,), "gpio20": (20,), "both": (19, 20)}


@dataclass(frozen=True)
class MQTT:
    enabled: bool
    host: str
    port: int
    topic: str
    username: str
    password: str = field(repr=False)

    def __post_init__(self):
        if type(self.enabled) is not bool or type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("Invalid MQTT enabled flag or port")
        for value in (self.host, self.topic, self.username, self.password):
            if not isinstance(value, str) or "\0" in value:
                raise ValueError("Invalid MQTT string setting")
        if (self.enabled and not self.host.strip()) or not self.topic.strip() or any(c in self.topic for c in "+#"):
            raise ValueError("Invalid MQTT host or publish topic")
        if self.enabled and not (self.username.strip() and self.password):
            raise ValueError("MQTT requires username and password when enabled")


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    width: int
    height: int
    fps: int
    crop: tuple[float, float, float, float] | None
    lock_file: str
    backlight: str = "off"
    mqtt: MQTT | None = None


def parse_crop(crop):
    if crop is None:
        return None
    if (
        not isinstance(crop, list)
        or len(crop) != 4
        or any(type(value) not in (int, float) or not 0 <= value <= 1 for value in crop)
    ):
        raise ValueError("crop must be null or [left, top, width, height] in fractions")
    left, top, width, height = crop
    if left < 0 or top < 0 or width <= 0 or height <= 0 or left + width > 1 or top + height > 1:
        raise ValueError("crop must fit within the image and have positive dimensions")
    return left, top, width, height


def load_config(path: Path) -> Config:
    with path.open(encoding="utf-8") as file:
        data = json.load(file)
    if not isinstance(data, dict):
        raise ValueError("configuration must be a JSON object")
    expected = {"host", "port", "width", "height", "fps", "crop", "lock_file"}
    if set(data) - {"backlight", "mqtt"} != expected:
        raise ValueError(
            f"configuration must contain: {', '.join(sorted(expected))}; "
            "backlight and mqtt are optional"
        )

    for key in ("host", "lock_file"):
        if not isinstance(data[key], str) or not data[key].strip():
            raise ValueError(f"{key} must be a non-empty string")
    for key in ("port", "width", "height", "fps"):
        if type(data[key]) is not int or data[key] < 1:
            raise ValueError(f"{key} must be a positive integer")
    if data["port"] > 65535:
        raise ValueError("port must be at most 65535")
    backlight = data.get("backlight", "off")
    if not isinstance(backlight, str) or backlight not in BACKLIGHT_PINS:
        raise ValueError(f"backlight must be one of: {', '.join(BACKLIGHT_PINS)}")

    try:
        mqtt = MQTT(**data["mqtt"]) if "mqtt" in data else None
    except TypeError as exc:
        raise ValueError("Invalid MQTT configuration fields") from exc
    return Config(
        host=data["host"],
        port=data["port"],
        width=data["width"],
        height=data["height"],
        fps=data["fps"],
        crop=parse_crop(data["crop"]),
        lock_file=data["lock_file"],
        backlight=backlight,
        mqtt=mqtt,
    )


@contextmanager
def camera_lock(path: str):
    with open(path, "a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"camera is in use (lock: {path})") from exc
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


@contextmanager
def green_backlight(mode: str):
    selected = BACKLIGHT_PINS[mode]
    if not selected:
        yield
        return

    try:
        from gpiozero import DigitalOutputDevice
    except ImportError as exc:
        raise RuntimeError(
            "GPIO Zero is unavailable; install the Raspberry Pi OS python3-gpiozero package"
        ) from exc

    with ExitStack() as stack:
        lights = {}
        for pin in BACKLIGHT_PINS["both"]:
            light = stack.enter_context(DigitalOutputDevice(pin, initial_value=False))
            stack.callback(light.off)
            lights[pin] = light
        for pin in selected:
            lights[pin].on()
        yield


class Frames(io.BufferedIOBase):
    def __init__(self):
        super().__init__()
        self.condition = threading.Condition()
        self.frame = None
        self.sequence = 0

    def write(self, buffer):
        with self.condition:
            self.frame = bytes(buffer)
            self.sequence += 1
            self.condition.notify_all()
        return len(buffer)

    def next_frame(self, sequence):
        with self.condition:
            if not self.condition.wait_for(lambda: self.sequence > sequence, timeout=15):
                raise TimeoutError("no camera frame received for 15 seconds")
            return self.sequence, self.frame


def page(config: Config) -> bytes:
    if config.crop is None:
        overlay = ""
        crop_message = "No reading area configured."
    else:
        left, top, width, height = (value * 100 for value in config.crop)
        overlay = (
            f'<div class="crop" style="left:{left}%;top:{top}%;'
            f'width:{width}%;height:{height}%"></div>'
        )
        crop_message = "The outlined area is the configured reading area."
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Water meter camera</title>
<style>
body {{ font-family: sans-serif; margin: 1.5rem; }}
.preview {{ position: relative; display: inline-block; max-width: 100%; }}
.preview img {{ display: block; max-width: 100%; height: auto; }}
.crop {{ position: absolute; box-sizing: border-box; border: 2px solid #ff3030;
          pointer-events: none; }}
</style></head>
<body><h1>Water meter camera</h1>
<p>{html.escape(crop_message)}</p>
<div class="preview"><img src="/stream.mjpg" alt="Camera stream">{overlay}</div>
</body></html>""".encode("utf-8")


class PreviewServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, frames, config):
        self.frames = frames
        self.page = page(config)
        super().__init__(address, PreviewHandler)


class PreviewHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(self.server.page)))
            self.end_headers()
            self.wfile.write(self.server.page)
        elif self.path == "/stream.mjpg":
            self.stream()
        else:
            self.send_error(404)

    def stream(self):
        self.send_response(200)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=FRAME")
        self.end_headers()
        sequence = 0
        try:
            while True:
                sequence, frame = self.server.frames.next_frame(sequence)
                self.wfile.write(
                    b"--FRAME\r\nContent-Type: image/jpeg\r\nContent-Length: "
                    + str(len(frame)).encode("ascii")
                    + b"\r\n\r\n"
                    + frame
                    + b"\r\n"
                )
        except (BrokenPipeError, ConnectionResetError):
            logging.info("Preview client disconnected: %s", self.client_address[0])
        except TimeoutError as exc:
            logging.error("Preview stopped: %s", exc)


def run(config: Config):
    try:
        from picamera2 import Picamera2
        from picamera2.encoders import MJPEGEncoder
        from picamera2.outputs import FileOutput
    except ImportError as exc:
        raise RuntimeError(
            "Picamera2 is unavailable; install the Raspberry Pi OS python3-picamera2 package"
        ) from exc

    frames = Frames()
    with camera_lock(config.lock_file):
        with (
            PreviewServer((config.host, config.port), frames, config) as server,
            green_backlight(config.backlight),
        ):
            camera = Picamera2()
            recording = False
            try:
                camera.configure(
                    camera.create_video_configuration(
                        main={"size": (config.width, config.height)},
                        controls={"FrameRate": config.fps},
                    )
                )
                camera.start_recording(MJPEGEncoder(), FileOutput(frames))
                recording = True
                logging.info("Viewer listening on %s:%s", config.host, config.port)
                server.serve_forever()
            finally:
                try:
                    if recording:
                        camera.stop_recording()
                finally:
                    camera.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(__file__).with_name("config.json"),
        help="path to JSON configuration (default: config.json next to aim.py)",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        run(load_config(args.config))
    except KeyboardInterrupt:
        logging.info("Viewer stopped")
    except (OSError, ValueError, RuntimeError) as exc:
        logging.error("%s", exc)
        return 1
    return 0


def handle_sigterm(_signum, _frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, handle_sigterm)
    raise SystemExit(main())
