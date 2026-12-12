# wm-reader
Water meter reader based on camera reads and OCR

See [Architecture](ARCHITECTURE.md) for the design and implementation plan.

## Camera aiming

On Raspberry Pi OS Bookworm or later, install the camera library and start the
viewer:

```sh
sudo apt install --no-install-recommends python3-picamera2 python3-gpiozero
cp -n config.json.example config.json
python3 aim.py
```

Open `http://<pi-ip-address>:8000/` from a computer on the same network.
Stop the viewer with Ctrl+C. The server has no authentication and listens on
all interfaces by default; restrict access to a trusted network.

Edit your local `config.json` to change the address, port, preview size,
frame rate or camera lock file. The optional `crop` is
`[left, top, width, height]`, expressed as fractions of the image dimensions
from 0 to 1; for example, `[0.1, 0.3, 0.8, 0.25]`. It is drawn over the
preview and does not change the camera image. Set it to `null` to hide the
overlay. Use `python3 aim.py --config /path/to/config.json` to select another
configuration.

Set `backlight` in `config.json` to `"gpio19"`, `"gpio20"`, `"both"`, or
`"off"`. Omitting the setting
defaults to `"off"` and doesn't require GPIO Zero. The selected green lights
stay on while the viewer runs, even with no browser connected, and turn off
when the viewer stops normally, including on Ctrl+C.

This setting only controls the external lights, not built-in camera LEDs.

If scheduled, pause the reader timer and wait
for an active read to finish before starting the viewer. Both tools must use
the same lock file and crop configuration. The lock is an advisory `flock`;
do not delete the lock file while either tool is running.

Run the hardware-independent tests with `python3 -m unittest discover -s tests`.
Testing the camera and preview performance still requires the Raspberry Pi.

## One-shot reader

The reader needs the camera and GPIO packages above plus `python3-pil`,
`python3-numpy`, `tesseract-ocr` and `tesseract-ocr-eng`. Run it on the Pi:

```sh
python3 reader.py --config config.json --save latest
```

Set `crop` for your meter using the preview. Calibrate the rotation, register
strip and wheel positions in `reader.py` for your camera and meter layout.
Recalibrate if the camera moves. Each run waits four seconds under GPIO 19,
GPIO 20 and both, in that order. `--save` overwrites three diagnostic crops;
omit it to keep pictures in memory only.

Tesseract reads the unobstructed wheels. The partly hidden first wheel must
match two same-labelled wheels in the image. The reader checks vertical
offsets on the last wheel and requires at least two agreeing high-confidence
offsets with no high-confidence conflict. The JSON `best`
is the highest-confidence sample among matching eight-digit readings from
at least two lighting modes. Confidence is a Tesseract score, not a probability.
`?` indicates an unresolved digit. The reader stores accepted eight-digit
strings and UTC timestamps in `last-reading.json` beside the script (override
with `--state`). `status: fresh` means the reading was confirmed this run.
If consensus fails or the number decreases, `status: retained` returns the
previous `reading` with its original timestamp and `best: null`. Without a
previous reading this gives `status: unavailable`, `reading: null` and exit 2.
No missing digits are filled in. Meter replacement or rollover requires
manually archiving the state file while the service is stopped.

From the development machine, run `bash scripts/testdeploy.sh SSH_TARGET --capture`.
Replace `SSH_TARGET` with your SSH destination. The script runs tests and
a transient systemd user service on the remote device. It stages code
under `~/wm-reader-dev/trial/`, uses `~/wm-reader-dev/config.json` for
capture and saves crops under `trial/latest/`. Omit `--capture` for tests only.

### Scheduled system service

Install the project in `/opt/wm-reader`. Run the following as the account
that owns `config.json`, can write the reading state in that directory and
has camera and GPIO access. The `sed` command sets the service account in
the installed copy. Run the test with MQTT disabled before scheduling.

```sh
cd /opt/wm-reader
python3 reader.py --no-mqtt --state /tmp/wm-reader-test.json
sed "s/^User=.*/User=$(id -un)/" systemd/wm-reader.service | sudo tee /etc/systemd/system/wm-reader.service >/dev/null
sudo install -m 644 systemd/wm-reader.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now wm-reader.timer
systemctl list-timers wm-reader.timer
```

Enable the timer, not the one-shot service. The first run is one minute
after boot (immediately if already past that point), then 15 minutes after
each run finishes. Change `OnUnitInactiveSec` to adjust the interval.
Use `sudo systemctl start wm-reader.service` for a single run and
`journalctl -u wm-reader.service -n 30` to see results.

### MQTT collector

Install `python3-paho-mqtt` on the Pi. In the private `config.json`, set
`mqtt.host`, `mqtt.port`, `mqtt.topic`, `mqtt.username` and `mqtt.password`,
then set `mqtt.enabled` to `true`.
See [config.json.example](config.json.example). Restrict the file to its
owner (`chmod 600 config.json`). Port 1883 uses plaintext MQTT.

The reader publishes accepted readings to the configured MQTT topic
as retained QoS 1 integer litres (`00001234` becomes
`1234`). A failed publish exits 1 and leaves the latest accepted value
pending for retry. An uncertain read never publishes a new measurement.
`scripts/testdeploy.sh --capture` uses separate test state and `--no-mqtt`.

## Green backlight test

On the Pi, run:

```sh
sudo apt install python3-gpiozero
python3 scripts/test_backlight.py
```

The script tests the two modules one at a time: **BCM GPIO 19** (physical pin 35)
for 10 seconds, then **BCM GPIO 20** (physical pin 38) for 10 seconds.
It assumes both control inputs are active-high. Press Ctrl+C to turn off the
active module and stop the test.
