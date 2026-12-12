#!/usr/bin/env python3
"""Read the meter once under three green backlight settings."""

import argparse
import csv
import io
import json
import logging
import os
import signal
import subprocess
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
from PIL import Image

from aim import camera_lock, green_backlight, handle_sigterm, load_config


def capture(camera, crop):
    images = {}
    left, top, width, height = crop
    for mode in ("gpio19", "gpio20", "both"):
        with green_backlight(mode):
            time.sleep(4)
            image = camera.capture_image()
        w, h = image.size
        images[mode] = image.crop((
            round(left * w), round(top * h),
            round((left + width) * w), round((top + height) * h),
        ))
    return images


def samples(config):
    from picamera2 import Picamera2

    if config.crop is None:
        raise ValueError("Set the digit crop in config.json first")
    with camera_lock(config.lock_file), Picamera2() as camera:
        camera.configure(camera.create_still_configuration(queue=False))
        camera.start()
        return capture(camera, config.crop)


# Wheel centres relative to the deskewed register strip.
CENTRES = ((61, 72), (165, 77), (266, 77), (371, 81),
           (470, 82), (559, 76), (644, 76))


def threshold(patch):
    low, high = np.percentile(patch, (35, 88))
    return patch > low + 0.46 * (high - low)


def wheels(image):
    aligned = image.resize((1037, 388)).rotate(-9, Image.Resampling.BICUBIC)
    strip = np.asarray(aligned.crop((105, 137, 905, 297)))
    cells = []
    for i, (x, y) in enumerate(CENTRES):
        # Green resolves the shaded end; blue suppresses green glare elsewhere.
        channel = 1 if i < 2 else 2
        patch = strip[y-34:y+34, x-30:x+30, channel]
        cells.append(threshold(patch))
    # The last drum moves continuously. Try small vertical offsets, staying
    # within the reading band so we don't follow a digit onto the next row.
    last = []
    for y in (76, 86, 66, 94, 58):
        patch = strip[y-34:y+34, 704:750, 2]
        last.append(threshold(patch))
    return cells, last


def ocr(cells):
    line = Image.new("L", (49 * len(cells) + 10, 78), 255)
    for i, cell in enumerate(cells):
        digit = Image.fromarray(np.uint8(255 * ~cell)).resize((45, 51))
        line.paste(digit, (5 + 49 * i, 12))
    buffer = io.BytesIO()
    line.save(buffer, "PNG")
    result = subprocess.run(
        ["tesseract", "stdin", "stdout", "--psm", "13", "-l", "eng",
         "-c", "tessedit_char_whitelist=0123456789", "tsv"],
        input=buffer.getvalue(), stdout=subprocess.PIPE, check=True, timeout=15,
    )
    rows = csv.DictReader(io.StringIO(result.stdout.decode()), delimiter="\t")
    words = [row for row in rows if row["level"] == "5"]
    text = "".join(row["text"] for row in words)
    if len(text) != len(cells) or not text.isdigit():
        return None, 0
    return text, round(min(float(row["conf"]) for row in words), 2)


def leading_digit(cells, labels):
    # The lid obscures the top left. Match only visible pixels against
    # two independently positioned, identically labelled wheels in this frame.
    y, x = np.indices(cells[0].shape)
    visible = (y > 38 - 0.52 * x) & (y < 65) & (x > 3) & (x < 56)
    matches = []
    for cell, label in zip(cells[1:], labels):
        union = ((cells[0] | cell) & visible).sum()
        difference = ((cells[0] ^ cell) & visible).sum()
        if union and difference / union < 0.43:
            matches.append(label)
    if len(matches) >= 2 and len(set(matches)) == 1:
        return matches[0]
    return "?"


def split_wheel(cell):
    # A gap between glyphs across the reading band means the wheel is rolling.
    blank = cell[8:61].sum(axis=1) < 4
    return bool(np.any(np.convolve(blank, np.ones(6), "valid") == 6))


def recognize(mode, image):
    cells, last = wheels(image)
    middle, confidence = ocr(cells[1:7])
    prefix = leading_digit(cells, middle) + middle if middle else "?" * 7
    result = dict(mode=mode, digits=prefix + "?", confidence=confidence)
    candidates = [cell for cell in last if not split_wheel(cell)]
    if len(candidates) < 2:
        result["reason"] = "last wheel between digits"
    elif "?" in prefix or confidence < 70:
        result["reason"] = "uncertain prefix"
    else:
        readings = [ocr(cells[1:] + [cell]) for cell in candidates]
        good = [(text, score) for text, score in readings
                if text and text.startswith(middle) and score >= 70]
        # A clipped glyph can get a high score at one offset even in two lights.
        if len(good) >= 2 and len({text for text, score in good}) == 1:
            full, score = max(good, key=lambda pair: pair[1])
            result.update(digits=prefix + full[-1], confidence=min(score, confidence))
        else:
            result["reason"] = "uncertain final digit"
    return result


def choose(results):
    valid = [r for r in results if "reason" not in r and
             len(r["digits"]) == 8 and r["digits"].isdigit()]
    votes = Counter(r["digits"] for r in valid)
    return max((r for r in valid if votes[r["digits"]] >= 2),
               key=lambda r: r["confidence"], default=None)


def publish_litres(mqtt, digits):
    from paho.mqtt.publish import single

    single(mqtt.topic, payload=str(int(digits)), qos=1, retain=True,
           hostname=mqtt.host, port=mqtt.port,
           auth={"username": mqtt.username, "password": mqtt.password})


def save_state(path, reading, pending):
    with NamedTemporaryFile("w", dir=path.parent, delete=False) as tmp:
        json.dump({**reading, "pending": pending}, tmp)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)


def update_state(path, results, captured_at, mqtt=None):
    # Serialize the comparison and replacement even if another run finished
    # OCR while this one was still processing its images.
    with camera_lock(str(path) + ".lock"):
        previous = None
        pending = False
        if path.exists():
            previous = json.loads(path.read_text())
            pending = previous.pop("pending", False)
            digits = previous["digits"]
            if not (isinstance(digits, str) and len(digits) == 8
                    and digits.isascii() and digits.isdigit() and previous["captured_at"]):
                raise ValueError("Invalid saved meter reading")
        best = choose(results)
        reason = None
        if not best:
            reason = "no eight-digit consensus"
        elif previous and best["digits"] < previous["digits"]:
            reason = "reading decreased"
        if reason:
            outcome = dict(status="retained" if previous else "unavailable",
                           reading=previous, best=None, reason=reason)
        else:
            reading = dict(digits=best["digits"], captured_at=captured_at)
            pending = bool(mqtt and mqtt.enabled)
            save_state(path, reading, pending)
            outcome = dict(status="fresh", reading=reading, best=best)

        if pending and mqtt and mqtt.enabled:
            try:
                publish_litres(mqtt, outcome["reading"]["digits"])
            except Exception as exc:
                logging.error("MQTT delivery failed; retry pending: %s", exc)
                outcome["mqtt"] = "pending"
            else:
                save_state(path, outcome["reading"], False)
                outcome["mqtt"] = "published"
        return outcome


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("config.json"))
    parser.add_argument("--save", type=Path, help="directory for diagnostic crops")
    parser.add_argument("--no-mqtt", action="store_true", help="skip MQTT for test runs")
    parser.add_argument("--state", type=Path, default=Path(__file__).with_name("last-reading.json"))
    args = parser.parse_args()
    config = load_config(args.config)
    images = samples(config)
    captured_at = datetime.now(timezone.utc).isoformat()
    if args.save:
        args.save.mkdir(parents=True, exist_ok=True)
        for mode, image in images.items():
            image.save(args.save / f"{mode}.png")
    results = [recognize(mode, image) for mode, image in images.items()]
    outcome = update_state(args.state, results, captured_at, None if args.no_mqtt else config.mqtt)
    print(json.dumps({"samples": results, **outcome}))
    if outcome.get("mqtt") == "pending":
        return 1
    return 0 if outcome["reading"] else 2


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, handle_sigterm)
    raise SystemExit(main())
