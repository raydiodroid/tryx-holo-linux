# tryx-holo-linux (`holo-ctl`)

**English** | [简体中文](README.zh-CN.md)

Zero-dependency Linux CLI uploader, instant media switcher, and brightness controller for the **TRYX HOLO 360** holographic AIO cooler (`USB 391a:1051`).

![tryx-holo-linux showcase](docs/assets/demo-showcase.png)

- **Zero Python runtime dependencies**: uses Python's standard library + system `libusb-1.0.so.0` via `ctypes` (and optional `ffmpeg` when auto-transcoding `.mp4`/`.gif`/images).
- **Fixes animated playback on HOLO 360**: encodes and uploads **pure raw Annex-B H.264** (`640×480 @ 60 fps`, byte-for-byte matching factory preset `AUD+SPS+PPS` with **no `MXHD` wrapper header**), preventing the Frame-0 freeze observed when uploading with `MXHD`-wrapped streams.
- **Handles silent `UserConfiguration (200)` ACKs & preserves `LightConfig`**: performs lossless protobuf read-modify-write so HOLO's decoration LEDs and power-on/standby defaults are never clobbered.
- **Plays nicely with `tryx-panorama.service`**: if you run [`DXVSI/Tryx-Linux-GUI`](https://github.com/DXVSI/Tryx-Linux-GUI) as your background keepalive daemon (`tryx-panorama.service`), `holo-ctl` automatically pauses it for the duration of the USB command and restarts it cleanly afterwards.

Protocol details and live-hardware verification notes live in [`docs/PROTOCOL.md`](docs/PROTOCOL.md).

## Requirements

- Linux with `libusb-1.0` (`libusb-1.0-0` on Debian/Ubuntu)
- Python 3.10+
- `ffmpeg` (optional — only needed when uploading `.mp4`, `.gif`, `.png`, `.jpg`, etc.; raw Annex-B `.h264` files upload directly without `ffmpeg`)

## Installation

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

### udev Rule (Non-Root USB Access)

```bash
sudo cp udev/71-tryx-holo.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=usb
```

Make sure your user is in the `plugdev` group (or logged into a local seat with `uaccess`).

## Quick Start (`holo-ctl`)

```bash
# 1. Inspect current active media, backlight/brightness, and stored counts
holo-ctl status

# 2. List all uploaded user media ([u1]..[uN]) and all 21 factory presets ([p01]..[p21])
holo-ctl list

# 3. Upload any video, GIF, still image, or pre-encoded raw Annex-B .h264 and activate it
holo-ctl upload ./my_loop.mp4 --name my_loop
holo-ctl upload ./clip.gif --name my_gif --mode fill      # fill=crop to 4:3, fit=pure black letterbox (default)
holo-ctl upload ./avatar.png --name my_still             # auto-encodes a 1s 60fps raw H.264 loop

# 4. Instantly switch between uploaded clips and factory presets (fuzzy short names or indices)
holo-ctl use my_loop
holo-ctl use u1
holo-ctl use p06           # B00/CHI
holo-ctl use sally         # default_01

# 5. Cycle through uploaded user media (handy for desktop hotkeys)
holo-ctl next
holo-ctl prev

# 6. Adjust display backlight brightness (0..100, on, or off)
holo-ctl brightness 100
holo-ctl brightness off

# 7. Delete an uploaded user file (refuses to delete presets or the currently active file)
holo-ctl delete my_loop
```

Pass `--no-service` if you do not have `tryx-panorama.service` installed or want to manage the daemon yourself.

## Running Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## License

MIT — see [`LICENSE`](LICENSE).
