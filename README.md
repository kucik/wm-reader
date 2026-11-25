# wm-reader
Water meter reader based on camera reads and OCR

See [Architecture](ARCHITECTURE.md) for the design and implementation plan.

## Camera aiming

On Raspberry Pi OS Bookworm or later, install the camera library and start the
viewer:

```sh
sudo apt install python3-picamera2 --no-install-recommends
python3 aim.py
```

Open `http://<pi-ip-address>:8000/` from a computer on the same network.
Stop the viewer with Ctrl+C. The server has no authentication and listens on
all interfaces by default; restrict access to a trusted network.

Edit [config.json](config.json) to change the address, port, preview size,
frame rate or camera lock file. The optional `crop` is
`[left, top, width, height]`, expressed as fractions of the image dimensions
from 0 to 1; for example, `[0.1, 0.3, 0.8, 0.25]`. It is drawn over the
preview and does not change the camera image. Set it to `null` to hide the
overlay. Use `python3 aim.py --config /path/to/config.json` to select another
configuration.

The reader is not implemented yet. Once installed, pause its timer and wait
for an active read to finish before starting the viewer. Both tools must use
the same lock file and crop configuration. The lock is an advisory `flock`;
do not delete the lock file while either tool is running.

Run the hardware-independent tests with `python3 -m unittest discover -s tests`.
Testing the camera and preview performance still requires the Raspberry Pi.
