# TRYX HOLO 360 (`391a:1051`) — Live Hardware Protocol Notes

This document summarizes hardware-verified findings observed on a live **TRYX HOLO 360** (`USB 391a:1051`, Linux firmware `5.10.4`, app `v1.0.1.20260611`) running on Ubuntu 24.04.

## 1. USB Transport & Framing

- **USB Device**: VID `0x391A`, PID `0x1051`, USB Printer Class (`bInterfaceClass=7, SubClass=1, Protocol=2`).
- **Endpoints**: `EP 0x01` Bulk OUT (512 B max packet), `EP 0x81` Bulk IN (512 B max packet).
- **Frame Format**:
  ```
  "TRYX" (4 bytes) | payload_len (uint32 little-endian) | protobuf(Request / Response)
  ```
- **Request/Response Body Field Numbers** (wire-v1 schema):
  - `10` → `10`: `Ping` / `Pong` keepalive
  - `103` → `503`: `MediaCatalogQuery` / `MediaCatalog` (user media in `/mnt/sd/app/media/`, factory presets in `/mnt/sd/app/fixed/`)
  - `104` → `504`: `UserConfigurationQuery` / `UserConfiguration`
  - `200` → (`600` silent): `UserConfiguration` write
  - `201` → (`600` silent): `OverlayLayout` (empty message clears overlay text cleanly)
  - `400` → `800`: `TransferBegin` (`file_name`, `file_size`) / `TransferStatus`
  - `401` → `801`: `TransferChunk` (`file_data`, 256 KiB per chunk) / `TransferStatus`
  - `402` → `802`: `TransferEnd` (`file_type="media"`, `checksum=0`) / `TransferStatus`
  - `403` → (`600` silent): `FileRemoval` (`file_name`, `file_type="media"`)
  - `406` → `805`: `MediaReadChunkRequest` / `MediaReadChunkResponse` (payload XOR-obfuscated per byte with `(absolute_offset + index) & 0xFF`)

`TransferBegin`, `TransferChunk`, and `TransferEnd` use `WireHeader.version = 0` and share one constant `track_id` across the transfer; control/query commands use `WireHeader.version = 1`.

## 2. Two Hardware Quirks on TRYX HOLO 360

### Quirk 1: Pure Raw Annex-B H.264 Required (NO 69-byte `MXHD` Header)

Reading chunk 0 of factory preset `/mnt/sd/app/fixed/default_01.mp4.h264_640x480` via `MediaReadChunk (406)` proves that HOLO 360 factory videos have **no `MXHD` header** and begin at byte 0 with raw Annex-B H.264 (`AUD + SPS + PPS`):

```
00000001 0910
00000001 674d4029d900a03da1000003000100000300780f183248
00000001 68eb8f20
```

- Profile/Level: **Main @ 4.1**, `640×480`, `yuv420p`, **60 fps CFR**, `bf=0`, `ref=3`, `weightp=0`, `repeat-headers=1`, `aud=1`, `chroma-qp-offset=2` (produces a **byte-for-byte 41-byte identical AUD+SPS+PPS header** to factory presets).
- Prepending a 69-byte `MXHD` header (as `Tryx-Linux-GUI v2.6.1` does for its untested HOLO profile) causes the CV181x decoder to freeze on Frame 0.

### Quirk 2: Silent `UserConfiguration (200)` ACK & `LightConfig` Preservation

- HOLO 360 stores and applies `UserConfiguration (200)` **without returning `Acknowledgement (600)`** within the normal timeout window (matching the same firmware behavior reported on STAGE 360). Clients must tolerate a short silent ACK timeout and confirm persistence via a subsequent `104/504` readback.
- `UserConfiguration` carries HOLO's onboard decoration LED state in **field 6 (`light_config`)**. Always perform a lossless raw-TLV read-modify-write so `light_config`, `poweron_config`, `standby_config`, `filter_config`, and any unknown firmware fields are preserved byte-for-byte.

## 3. Pepper's Ghost 45° Beam-Splitter Content Tips

The TRYX HOLO 360 reflects an off-axis `640×480` panel onto a 45° semi-transparent beam-splitter glass:
- Use **pure `#000000` black** for transparent areas.
- Avoid hard straight cut-offs touching the bottom/side edges of the `640×480` frame — either keep the subject fully enclosed with pure-black margins on all four sides (similar to the factory presets) or apply a smooth pure-black gradient fade near the bottom edge.
