# Architecture

## Goal

Read a mechanical water meter with a Pimoroni OV5647 5 MP camera connected to
a Raspberry Pi 3B and publish reliable readings to an MQTT broker. Provide a
separate web viewer to help aim and focus the camera.

## Overview

```text
Camera aiming:  camera -> preview web server -> browser on local network

Meter reading:  camera -> crop and preprocess -> OCR -> validate -> MQTT
                                                    |
                                              persistent state
```

The two tools share camera and crop configuration but run independently. Use
Python and the libcamera-based Picamera2 API on Raspberry Pi OS. Install
Picamera2 from the OS packages so its camera libraries are compatible.

## Camera aiming tool

- Start the viewer on demand, not as a permanently exposed service.
- Bind the web server to `0.0.0.0` by default, with a configurable address and
  port. Open it using the Pi's network address from another computer.
- Stream a low-resolution MJPEG preview and show the configured reading area
  as an overlay. Keep the stream lightweight enough for the Pi 3B.
- Use a shared camera lock to prevent the viewer and reader from accessing the
  camera simultaneously. Pause the reader timer and wait for any active read
  to finish before starting the viewer; resume the timer afterwards.
- Express the crop as normalized `[left, top, width, height]` fractions of the
  image. The reader must use the same camera field of view and image orientation
  when applying it to a full-resolution capture.

The viewer is intended for a trusted, closed network. Binding to all interfaces
exposes it to any network that can reach the Pi, so restrict network access with
the host firewall or network configuration. Authentication is not part of the
initial viewer.

## Reader

Run a short-lived reader service periodically using a systemd timer:

1. Acquire the camera lock and capture a full-resolution image.
2. Crop the configured digit area, correct rotation, and preprocess the image
   as needed for OCR.
3. Recognize the configured digits. Evaluate Tesseract with digit-only settings
   first; select an alternative only if real images show it is inadequate.
4. Validate the candidate against the meter format and the last accepted
   reading. Check digit count, units and plausible change; handle rollover
   explicitly. Mechanical wheels between digits require particular care.
5. Persist accepted state and publish the reading to MQTT. On uncertain or
   invalid results, log the failure and do not publish a new valid reading.

Store readings as integer smallest units or exact decimal values, not binary
floating-point numbers. OCR confidence can help reject weak candidates but is
not sufficient by itself to establish correctness. The meter's digit layout,
unit and rollover rules must be configured from the actual meter.

## MQTT and persistence

- Publish a documented JSON payload containing the meter ID, value, unit and
  capture timestamp. Use QoS 1 and retain the last valid reading; consumers
  must use its timestamp to detect stale data.
- Publish availability separately from the reading. A failed read must not
  replace the last valid reading with a success-shaped value.
- Persist the last accepted reading and latest pending publication locally.
  If the broker is unavailable, retry the pending publication on a later run.
  This preserves the latest state, not a complete offline history.
- Treat QoS 1 delivery as at-least-once: consumers must tolerate duplicate
  messages. Persist state atomically to survive interruption or reboot.

## Configuration and operation

Configure the camera, crop, digit layout, units, read interval, validation
limits, rollover behavior, MQTT connection and viewer address in local
configuration. Keep MQTT credentials outside version control.

Systemd runs the reader service via a timer; the viewer is started manually.
Log camera, OCR, validation and MQTT failures explicitly. An unavailable camera
or broker must not be reported as a successful reading.

## Implementation and verification

1. Verify camera operation, focus, lighting and preview performance on the Pi.
2. Implement the aiming viewer, crop configuration and sample capture.
3. Collect labeled images from the real meter, including digit transitions and
   varying lighting. Evaluate OCR accuracy and runtime on the Pi before
   choosing the final recognition approach.
4. Implement validation, persistent state, MQTT publishing and systemd units.
5. Test false and failed readings, camera contention, reboot recovery and
   broker outages on the actual device.

## Open inputs

- Meter-face images, digit layout, units and rollover behavior.
- Desired reading interval and acceptable measurement accuracy.
- MQTT broker details and consumer payload requirements.

## References

- [Picamera2](https://github.com/raspberrypi/picamera2)
- [Tesseract image quality guidance](https://github.com/tesseract-ocr/tessdoc/blob/main/ImproveQuality.md)
