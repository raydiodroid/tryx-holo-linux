#!/usr/bin/env python3
"""
holo-ctl — Zero-dependency Linux CLI controller & media switcher for TRYX HOLO 360 (USB 391a:1051).

Talks directly to the TRYX HOLO 360 USB Printer-Class bulk interface (EP 0x01 OUT / EP 0x81 IN)
using libusb-1.0 via Python ctypes and a minimal self-contained protobuf wire codec.

Hardware-verified quirks handled cleanly:
  1. Pure raw Annex-B H.264 playback (Main@4.1, 640x480, 60fps, yuv420p, bf=0, weightp=0, ref=3,
     AUD+SPS+PPS, NO 69-byte MXHD wrapper header — avoids Frame-0 freezing on HOLO 360 firmware).
  2. Silent UserConfiguration (200) ACK tolerance + readback verification via 104/504.
  3. Lossless read-modify-write of UserConfiguration preserving LightConfig (field 6) and
     all sibling/unknown firmware fields.
  4. Optional automatic pause/resume of tryx-panorama.service (DXVSI/Tryx-Linux-GUI keepalive daemon).
"""

from __future__ import annotations

import argparse
import ctypes
import os
import random
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from typing import Protocol, Sequence

from . import PID_TRYX_HOLO_360, VID_TRYX, __version__

EP_OUT = 0x01
EP_IN = 0x81
CHUNK_SIZE = 0x40000  # 256 KiB per TransferChunk
TRYX_MAGIC = b"TRYX"
DEFAULT_SERVICE_NAME = "tryx-panorama.service"

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}

FACTORY_PRESET_NAMES: dict[str, str] = {
    "default_01.mp4.h264_640x480": "Sally",
    "default_02.mp4.h264_640x480": "Otterly Disappointed",
    "default_03.mp4.h264_640x480": "BFFs",
    "default_04.mp4.h264_640x480": "Lazybara",
    "default_05.mp4.h264_640x480": "Scarlet Panda",
    "default_06.mp4.h264_640x480": "B00/CHI",
    "default_07.mp4.h264_640x480": "BOOCHI Graffiti",
    "default_08.mp4.h264_640x480": "Stomp It!",
    "default_09.mp4.h264_640x480": "Metamorphosis",
    "default_10.mp4.h264_640x480": "Evolution",
    "default_11.mp4.h264_640x480": "D.C.I.Bubbles",
    "default_12.mp4.h264_640x480": "Sleepless",
    "default_13.mp4.h264_640x480": "Rover",
    "default_14.mp4.h264_640x480": "Drowsy",
    "default_15.mp4.h264_640x480": "PinkEmpress",
    "default_16.mp4.h264_640x480": "Dancing King Boochi",
    "default_17.mp4.h264_640x480": "Eyes 1",
    "default_18.mp4.h264_640x480": "Eyes 2",
    "default_19.mp4.h264_640x480": "Eyes 3",
    "default_20.mp4.h264_640x480": "Eyes 4",
    "default_21.mp4.h264_640x480": "Eyes 5",
}


# ---------------------------------------------------------------------------
# Minimal, self-contained protobuf wire codec (zero external dependencies)
# ---------------------------------------------------------------------------


def encode_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def decode_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift > 64:
            raise ValueError("Malformed protobuf varint")
    raise ValueError("Truncated protobuf varint")


def pb_varint(field_num: int, val: int, omit_zero: bool = True) -> bytes:
    if omit_zero and val == 0:
        return b""
    return encode_varint((field_num << 3) | 0) + encode_varint(val)


def pb_bytes(field_num: int, data: bytes, omit_empty: bool = False) -> bytes:
    if omit_empty and len(data) == 0:
        return b""
    return encode_varint((field_num << 3) | 2) + encode_varint(len(data)) + data


def pb_parse_raw_fields(buf: bytes) -> list[tuple[int, int, bytes, int | bytes]]:
    """Parse protobuf bytes into (field_num, wire_type, raw_tlv_bytes, value) tuples."""
    pos = 0
    fields: list[tuple[int, int, bytes, int | bytes]] = []
    n = len(buf)
    while pos < n:
        start = pos
        tag, pos = decode_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        val: int | bytes
        if wire_type == 0:
            val, pos = decode_varint(buf, pos)
        elif wire_type == 1:
            val = buf[pos : pos + 8]
            pos += 8
        elif wire_type == 2:
            length, pos = decode_varint(buf, pos)
            val = buf[pos : pos + length]
            pos += length
        elif wire_type == 5:
            val = buf[pos : pos + 4]
            pos += 4
        else:
            raise ValueError(f"Unsupported protobuf wire_type {wire_type} for field {field_num}")
        fields.append((field_num, wire_type, buf[start:pos], val))
    return fields


def pb_fields_dict(buf: bytes) -> dict[int, list[tuple[int, int | bytes]]]:
    out: dict[int, list[tuple[int, int | bytes]]] = {}
    for fnum, wtype, _raw, val in pb_parse_raw_fields(buf):
        out.setdefault(fnum, []).append((wtype, val))
    return out


def encode_request(body_field: int, body_bytes: bytes, track_id: int, version: int = 1) -> bytes:
    header = pb_varint(1, version, omit_zero=True) + pb_varint(2, track_id, omit_zero=True)
    payload = pb_bytes(1, header) + pb_bytes(body_field, body_bytes, omit_empty=False)
    return TRYX_MAGIC + struct.pack("<I", len(payload)) + payload


def parse_response(payload: bytes) -> tuple[dict[str, int], dict[str, object] | None, dict[int, bytes]]:
    fields = pb_fields_dict(payload)
    header_info: dict[str, int] = {}
    if 1 in fields and isinstance(fields[1][0][1], bytes):
        hf = pb_fields_dict(fields[1][0][1])
        header_info = {
            "version": int(hf[1][0][1]) if 1 in hf else 0,
            "track_id": int(hf[2][0][1]) if 2 in hf else 0,
        }
    err_info: dict[str, object] | None = None
    if 2 in fields and isinstance(fields[2][0][1], bytes):
        ef = pb_fields_dict(fields[2][0][1])
        why_raw = ef[2][0][1] if 2 in ef else b""
        err_info = {
            "code": int(ef[1][0][1]) if 1 in ef else 0,
            "why": why_raw.decode("utf-8", "replace") if isinstance(why_raw, bytes) else "",
        }
    bodies: dict[int, bytes] = {
        k: v[0][1] for k, v in fields.items() if k not in (1, 2) and isinstance(v[0][1], bytes)
    }
    return header_info, err_info, bodies


def decode_media_read_xor(data: bytes, offset: int = 0) -> bytes:
    """Un-XOR TRYX MediaReadChunk (406/805) payload bytes: b ^ ((offset + i) & 0xFF)."""
    return bytes(b ^ ((offset + i) & 0xFF) for i, b in enumerate(data))


# ---------------------------------------------------------------------------
# systemd --user service handoff (safe pause & guaranteed resume)
# ---------------------------------------------------------------------------


def _service_is_active(service_name: str = DEFAULT_SERVICE_NAME) -> bool:
    if not shutil.which("systemctl"):
        return False
    r = subprocess.run(
        ["systemctl", "--user", "is-active", "--quiet", service_name],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return r.returncode == 0


@contextmanager
def paused_tryx_daemon(manage_service: bool = True, service_name: str = DEFAULT_SERVICE_NAME):
    was_active = False
    if manage_service and _service_is_active(service_name):
        was_active = True
        subprocess.run(["systemctl", "--user", "stop", service_name], check=False)
        time.sleep(0.5)
    try:
        yield was_active
    finally:
        if was_active:
            subprocess.run(["systemctl", "--user", "start", service_name], check=False)


# ---------------------------------------------------------------------------
# Pluggable USB Bulk Transport (libusb-1.0 ctypes + testable mock interface)
# ---------------------------------------------------------------------------


class BulkTransport(Protocol):
    def open(self) -> None: ...
    def close(self) -> None: ...
    def write_all(self, data: bytes, timeout_ms: int = 15000) -> None: ...
    def read_chunk(self, max_bytes: int, timeout_ms: int) -> bytes: ...


class LibUsbBulkTransport:
    """libusb-1.0.so.0 USB Bulk transport for TRYX HOLO 360 (391a:1051)."""

    def __init__(self, vid: int = VID_TRYX, pid: int = PID_TRYX_HOLO_360) -> None:
        self.vid = vid
        self.pid = pid
        self.lib = ctypes.CDLL("libusb-1.0.so.0")
        self.lib.libusb_init.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
        self.lib.libusb_init.restype = ctypes.c_int
        self.lib.libusb_exit.argtypes = [ctypes.c_void_p]
        self.lib.libusb_open_device_with_vid_pid.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint16,
            ctypes.c_uint16,
        ]
        self.lib.libusb_open_device_with_vid_pid.restype = ctypes.c_void_p
        self.lib.libusb_close.argtypes = [ctypes.c_void_p]
        self.lib.libusb_set_auto_detach_kernel_driver.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.lib.libusb_set_auto_detach_kernel_driver.restype = ctypes.c_int
        self.lib.libusb_claim_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.lib.libusb_claim_interface.restype = ctypes.c_int
        self.lib.libusb_release_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.lib.libusb_release_interface.restype = ctypes.c_int
        self.lib.libusb_bulk_transfer.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ubyte,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_uint,
        ]
        self.lib.libusb_bulk_transfer.restype = ctypes.c_int

        self.ctx: ctypes.c_void_p | None = ctypes.c_void_p()
        rc = self.lib.libusb_init(ctypes.byref(self.ctx))
        if rc != 0:
            raise RuntimeError(f"libusb_init failed: rc={rc}")
        self.handle: ctypes.c_void_p | None = None

    def open(self) -> None:
        last_err = f"Cannot open USB {self.vid:04x}:{self.pid:04x}"
        for _ in range(5):
            h = self.lib.libusb_open_device_with_vid_pid(self.ctx, self.vid, self.pid)
            if not h:
                last_err = (
                    f"Cannot open USB {self.vid:04x}:{self.pid:04x} "
                    "(check USB connection and udev permissions)."
                )
                time.sleep(0.3)
                continue
            self.handle = h
            self.lib.libusb_set_auto_detach_kernel_driver(self.handle, 1)
            rc = self.lib.libusb_claim_interface(self.handle, 0)
            if rc == 0:
                return
            self.lib.libusb_close(self.handle)
            self.handle = None
            last_err = f"libusb_claim_interface(0) failed: rc={rc} (another daemon may hold the interface)"
            time.sleep(0.3)
        self.close()
        raise RuntimeError(last_err)

    def close(self) -> None:
        if self.handle:
            try:
                self.lib.libusb_release_interface(self.handle, 0)
            except Exception:
                pass
            self.lib.libusb_close(self.handle)
            self.handle = None
        if self.ctx:
            self.lib.libusb_exit(self.ctx)
            self.ctx = None

    def write_all(self, data: bytes, timeout_ms: int = 15000) -> None:
        offset = 0
        total = len(data)
        while offset < total:
            chunk = data[offset : offset + 65536]
            buf = ctypes.create_string_buffer(chunk, len(chunk))
            transferred = ctypes.c_int(0)
            rc = self.lib.libusb_bulk_transfer(
                self.handle, EP_OUT, buf, len(chunk), ctypes.byref(transferred), timeout_ms
            )
            if rc != 0:
                raise RuntimeError(f"USB bulk OUT failed: rc={rc}, sent={offset}/{total}")
            if transferred.value <= 0:
                raise RuntimeError(f"USB bulk OUT transferred 0 bytes at {offset}/{total}")
            offset += transferred.value

    def read_chunk(self, max_bytes: int, timeout_ms: int) -> bytes:
        in_buf = ctypes.create_string_buffer(max_bytes)
        transferred = ctypes.c_int(0)
        rc = self.lib.libusb_bulk_transfer(
            self.handle, EP_IN, in_buf, max_bytes, ctypes.byref(transferred), timeout_ms
        )
        if rc == 0 and transferred.value > 0:
            return in_buf.raw[: transferred.value]
        if rc == -7:  # LIBUSB_ERROR_TIMEOUT
            return b""
        raise RuntimeError(f"USB bulk IN failed: rc={rc}")


# ---------------------------------------------------------------------------
# TRYX HOLO 360 Protocol Client
# ---------------------------------------------------------------------------


class HoloUsbClient:
    """High-level TRYX HOLO 360 wire protocol client."""

    def __init__(
        self,
        vid: int = VID_TRYX,
        pid: int = PID_TRYX_HOLO_360,
        transport: BulkTransport | None = None,
    ) -> None:
        self.transport: BulkTransport = transport if transport is not None else LibUsbBulkTransport(vid, pid)
        self.rx_buf = bytearray()
        self._track_id = random.randint(100000, 9000000)

    def next_track(self) -> int:
        self._track_id += 1
        return self._track_id

    def open(self) -> None:
        self.transport.open()

    def close(self) -> None:
        self.transport.close()

    def __enter__(self) -> "HoloUsbClient":
        self.open()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def read_frame(self, deadline: float) -> bytes | None:
        while True:
            idx = self.rx_buf.find(TRYX_MAGIC)
            if idx > 0:
                del self.rx_buf[:idx]
            elif idx == -1 and len(self.rx_buf) > 3:
                del self.rx_buf[:-3]

            if len(self.rx_buf) >= 8 and self.rx_buf[:4] == TRYX_MAGIC:
                plen = struct.unpack("<I", self.rx_buf[4:8])[0]
                if len(self.rx_buf) >= 8 + plen:
                    payload = bytes(self.rx_buf[8 : 8 + plen])
                    del self.rx_buf[: 8 + plen]
                    return payload

            rem_ms = int((deadline - time.monotonic()) * 1000)
            if rem_ms <= 0:
                return None
            chunk = self.transport.read_chunk(65536, min(rem_ms, 500))
            if chunk:
                self.rx_buf.extend(chunk)

    def transact(
        self,
        body_field: int,
        body_bytes: bytes,
        expected_resp_field: int,
        version: int = 1,
        track_id: int | None = None,
        timeout_s: float = 5.0,
        allow_timeout: bool = False,
    ) -> bytes | None:
        tid = track_id if track_id is not None else self.next_track()
        frame = encode_request(body_field, body_bytes, tid, version=version)
        self.transport.write_all(frame, timeout_ms=max(5000, int(timeout_s * 1000)))
        deadline = time.monotonic() + timeout_s
        while True:
            payload = self.read_frame(deadline)
            if payload is None:
                if allow_timeout:
                    return None
                raise TimeoutError(
                    f"Timeout waiting for response field {expected_resp_field} "
                    f"(req field={body_field}, track_id={tid})"
                )
            _hdr, err, bodies = parse_response(payload)
            if err and err["code"] != 0:
                raise RuntimeError(f"Device returned ProtocolError: {err} (req={body_field})")
            if expected_resp_field in bodies:
                return bodies[expected_resp_field]
            if not bodies and expected_resp_field == 600:
                return b""

    def ping(self) -> bytes | None:
        return self.transact(10, pb_bytes(1, b"ping"), 10, version=1, timeout_s=3.0)

    def query_catalog(self) -> dict[str, list[dict[str, object]]]:
        raw = self.transact(103, b"", 503, version=1, timeout_s=5.0)
        assert raw is not None
        f = pb_fields_dict(raw)

        def parse_list(fnum: int) -> list[dict[str, object]]:
            items: list[dict[str, object]] = []
            for _wt, entry_bytes in f.get(fnum, []):
                if not isinstance(entry_bytes, bytes):
                    continue
                ef = pb_fields_dict(entry_bytes)
                fpath_raw = ef[1][0][1] if 1 in ef else b""
                fext_raw = ef[2][0][1] if 2 in ef else b""
                fpath = fpath_raw.decode("utf-8", "replace") if isinstance(fpath_raw, bytes) else ""
                fext = fext_raw.decode("utf-8", "replace") if isinstance(fext_raw, bytes) else ""
                items.append({
                    "file_path": fpath,
                    "name": os.path.basename(fpath),
                    "file_ext": fext,
                    "file_size": int(ef[3][0][1]) if 3 in ef else 0,
                    "read_only": bool(ef[4][0][1]) if 4 in ef else False,
                })
            return items

        return {"media": parse_list(1), "presets": parse_list(2)}

    def query_user_config(self) -> bytes:
        raw = self.transact(104, b"", 504, version=1, timeout_s=5.0)
        assert raw is not None
        return raw

    def parse_user_config_summary(self, uc_bytes: bytes | None = None) -> dict[str, object]:
        if uc_bytes is None:
            uc_bytes = self.query_user_config()
        f = pb_fields_dict(uc_bytes)
        out: dict[str, object] = {
            "single_file": "",
            "media_mode": 0,
            "loop_mode": 0,
            "backlight": False,
            "brightness": 0,
            "has_light_config": 6 in f,
        }
        if 3 in f and isinstance(f[3][0][1], bytes):
            wf = pb_fields_dict(f[3][0][1])
            out["media_mode"] = int(wf[1][0][1]) if 1 in wf else 0
            out["loop_mode"] = int(wf[2][0][1]) if 2 in wf else 0
            sf = wf[3][0][1] if 3 in wf else b""
            out["single_file"] = sf.decode("utf-8", "replace") if isinstance(sf, bytes) else ""
        if 5 in f and isinstance(f[5][0][1], bytes):
            df = pb_fields_dict(f[5][0][1])
            out["backlight"] = bool(df[1][0][1]) if 1 in df else False
            out["brightness"] = int(df[2][0][1]) if 2 in df else 0
        return out

    def read_media_chunk(self, remote_path: str, offset: int = 0) -> bytes:
        req = (
            pb_bytes(1, remote_path.encode("utf-8"))
            + pb_varint(2, 1, omit_zero=False)
            + pb_varint(3, offset, omit_zero=True)
        )
        raw = self.transact(406, req, 805, version=1, timeout_s=5.0)
        assert raw is not None
        f = pb_fields_dict(raw)
        status = int(f[1][0][1]) if 1 in f else 0
        if status != 0:
            raise RuntimeError(f"MediaReadChunk({remote_path}) failed: status={status}")
        enc = f[6][0][1] if 6 in f and isinstance(f[6][0][1], bytes) else b""
        return decode_media_read_xor(enc, offset=offset)

    def upload_raw_h264(self, raw_data: bytes, remote_name: str, chunk_size: int = CHUNK_SIZE) -> None:
        if not raw_data.startswith(b"\x00\x00\x00\x01") and not raw_data.startswith(b"\x00\x00\x01"):
            raise ValueError(
                "Refusing to upload: payload does not start with a raw Annex-B H.264 start code "
                "(MXHD-wrapped blobs freeze on Frame 0 on TRYX HOLO 360)."
            )
        tx_tid = self.next_track()
        total = len(raw_data)
        print(f"[upload] {remote_name} ({total / 1024:.1f} KiB)...")
        begin_body = pb_bytes(1, remote_name.encode("utf-8")) + pb_varint(2, total, omit_zero=False)
        resp = self.transact(400, begin_body, 800, version=0, track_id=tx_tid, timeout_s=15.0)
        assert resp is not None
        rf = pb_fields_dict(resp)
        st = int(rf[1][0][1]) if 1 in rf else 0
        if st != 0:
            raise RuntimeError(f"TransferBegin rejected with status={st}")

        sent = 0
        chunk_idx = 0
        while sent < total:
            chunk = raw_data[sent : sent + chunk_size]
            resp = self.transact(401, pb_bytes(1, chunk), 801, version=0, track_id=tx_tid, timeout_s=30.0)
            assert resp is not None
            rf = pb_fields_dict(resp)
            st = int(rf[1][0][1]) if 1 in rf else 0
            if st != 0:
                raise RuntimeError(f"TransferChunk[{chunk_idx}] rejected with status={st}")
            sent += len(chunk)
            chunk_idx += 1

        resp = self.transact(402, pb_bytes(1, b"media"), 802, version=0, track_id=tx_tid, timeout_s=15.0)
        assert resp is not None
        rf = pb_fields_dict(resp)
        st = int(rf[1][0][1]) if 1 in rf else 0
        if st != 0:
            raise RuntimeError(f"TransferEnd rejected with status={st}")
        print(f"[upload] Done ({chunk_idx} chunks, {total} bytes accepted).")

    def delete_media(self, remote_name: str) -> None:
        body = pb_bytes(1, remote_name.encode("utf-8")) + pb_bytes(2, b"media")
        self.transact(403, body, 600, version=1, timeout_s=1.0, allow_timeout=True)

    def update_user_config(
        self,
        single_file: str | None = None,
        backlight: bool | None = None,
        brightness: int | None = None,
    ) -> dict[str, object]:
        """Lossless read-modify-write of UserConfiguration preserving LightConfig & unknown fields."""
        current_uc = self.query_user_config()
        new_uc = patch_user_configuration(
            current_uc,
            single_file=single_file,
            backlight=backlight,
            brightness=brightness,
        )
        # HOLO 360 stores UserConfiguration (200) silently without a 600 ACK
        self.transact(200, new_uc, 600, version=1, timeout_s=1.0, allow_timeout=True)
        # Send clean empty OverlayLayout (201) to activate cleanly without text clutter
        self.transact(201, b"", 600, version=1, timeout_s=0.8, allow_timeout=True)

        summary = self.parse_user_config_summary()
        if single_file is not None and summary["single_file"] != single_file:
            raise RuntimeError(
                f"Readback mismatch: expected {single_file!r}, got {summary['single_file']!r}"
            )
        return summary


def patch_user_configuration(
    current_uc: bytes,
    *,
    single_file: str | None = None,
    backlight: bool | None = None,
    brightness: int | None = None,
) -> bytes:
    """Pure read-modify-write helper for UserConfiguration protobuf preserving all sibling fields."""
    raw_fields = pb_parse_raw_fields(current_uc)
    out_parts: list[bytes] = []
    saw_display = False

    for fnum, _wt, raw_entry, val in raw_fields:
        if fnum == 3 and single_file is not None:
            continue
        if fnum == 5 and (backlight is not None or brightness is not None) and isinstance(val, bytes):
            saw_display = True
            df = pb_parse_raw_fields(val)
            df_map = pb_fields_dict(val)
            cur_bl = bool(df_map[1][0][1]) if 1 in df_map else True
            cur_br = int(df_map[2][0][1]) if 2 in df_map else 80
            new_bl = cur_bl if backlight is None else backlight
            new_br = cur_br if brightness is None else brightness
            disp_parts: list[bytes] = []
            if new_bl:
                disp_parts.append(pb_varint(1, 1, omit_zero=False))
            if new_br > 0:
                disp_parts.append(pb_varint(2, new_br, omit_zero=False))
            for dfnum, _dwt, draw, _dval in df:
                if dfnum not in (1, 2):
                    disp_parts.append(draw)
            out_parts.append(pb_bytes(5, b"".join(disp_parts)))
        else:
            out_parts.append(raw_entry)

    if single_file is not None:
        out_parts.append(pb_bytes(3, pb_bytes(3, single_file.encode("utf-8"))))

    if (backlight is not None or brightness is not None) and not saw_display:
        disp_parts = []
        if backlight is not False:
            disp_parts.append(pb_varint(1, 1, omit_zero=False))
        br_val = 80 if brightness is None else brightness
        if br_val > 0:
            disp_parts.append(pb_varint(2, br_val, omit_zero=False))
        out_parts.append(pb_bytes(5, b"".join(disp_parts)))

    return b"".join(out_parts)


# ---------------------------------------------------------------------------
# Helpers: transcoding, fuzzy media resolution, display formatting
# ---------------------------------------------------------------------------


def short_label(name: str) -> str:
    for suffix in (".mp4.h264_640x480", ".h264_640x480"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def sanitize_remote_name(name: str) -> str:
    base = os.path.basename(name).strip()
    if not base.endswith(".h264_640x480"):
        stem = os.path.splitext(base)[0]
        base = f"{stem}.mp4.h264_640x480"
    return base


def transcode_to_holo_raw_h264(input_path: str, mode: str = "fit", fps: int = 60) -> bytes:
    """Transcode video/GIF/image to factory-matching TRYX HOLO 360 raw Annex-B H.264."""
    with open(input_path, "rb") as f:
        head = f.read(16)
    if head.startswith(b"\x00\x00\x00\x01") or head.startswith(b"\x00\x00\x01"):
        with open(input_path, "rb") as f:
            return f.read()

    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg not found in PATH; install ffmpeg or pass a raw Annex-B .h264 file.")

    ext = os.path.splitext(input_path)[1].lower()
    is_image = ext in IMAGE_EXTS

    if mode == "fill":
        vf = "scale=640:480:force_original_aspect_ratio=increase,crop=640:480,setsar=1"
    else:
        vf = "scale=640:480:force_original_aspect_ratio=decrease,pad=640:480:(ow-iw)/2:(oh-ih)/2:black,setsar=1"

    with tempfile.NamedTemporaryFile(suffix=".h264", delete=False) as tmp:
        tmp_path = tmp.name
    try:
        cmd = ["ffmpeg", "-y", "-loglevel", "error"]
        if is_image:
            cmd += ["-loop", "1", "-t", "1", "-i", input_path]
        else:
            cmd += ["-i", input_path]
        cmd += [
            "-vf", vf,
            "-an", "-c:v", "libx264", "-preset", "fast", "-b:v", "2000k",
            "-pix_fmt", "yuv420p", "-r", str(fps), "-fps_mode", "cfr",
            "-profile:v", "main", "-level:v", "4.1", "-g", str(fps), "-bf", "0",
            "-x264-params",
            "repeat-headers=1:annexb=1:aud=1:open-gop=0:scenecut=0:b-pyramid=0:weightp=0:ref=3:chroma-qp-offset=2",
            "-f", "h264", tmp_path,
        ]
        subprocess.run(cmd, check=True)
        with open(tmp_path, "rb") as f:
            return f.read()
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


def resolve_target(query: str, catalog: dict[str, list[dict[str, object]]], user_only: bool = False) -> dict[str, object]:
    q = query.strip()
    ql = q.lower()
    users = catalog["media"]
    presets = sorted(catalog["presets"], key=lambda x: str(x["name"]))

    if ql.startswith("u") and ql[1:].isdigit():
        idx = int(ql[1:]) - 1
        if 0 <= idx < len(users):
            return users[idx]
        raise ValueError(f"User media index {q!r} out of range (1..{len(users)}).")
    if not user_only and ql.startswith("p") and ql[1:].isdigit():
        idx = int(ql[1:]) - 1
        if 0 <= idx < len(presets):
            return presets[idx]
        raise ValueError(f"Preset index {q!r} out of range (1..{len(presets)}).")

    pool = users if user_only else (users + presets)

    for item in pool:
        iname = str(item["name"])
        if iname.lower() == ql or short_label(iname).lower() == ql:
            return item
        pname = FACTORY_PRESET_NAMES.get(iname, "").lower()
        if pname and pname == ql:
            return item

    matches = []
    for item in pool:
        iname = str(item["name"])
        pname = FACTORY_PRESET_NAMES.get(iname, "").lower()
        if ql in iname.lower() or (pname and ql in pname):
            matches.append(item)

    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        names = ", ".join(short_label(str(m["name"])) for m in matches[:8])
        raise ValueError(f"Ambiguous name {query!r}; matches: {names}")
    raise ValueError(f"No media matching {query!r}. Run 'holo-ctl list' to see available items.")


def print_catalog(catalog: dict[str, list[dict[str, object]]], active_file: str) -> None:
    users = catalog["media"]
    presets = sorted(catalog["presets"], key=lambda x: str(x["name"]))

    print(f"=== User Media ({len(users)}) ===")
    if not users:
        print("  (none)")
    for i, m in enumerate(users, 1):
        name = str(m["name"])
        mark = "  <-- ACTIVE" if name == active_file else ""
        mb = int(m["file_size"]) / (1024 * 1024)
        print(f"  [u{i}] {short_label(name):<26} {mb:5.2f} MB  ({name}){mark}")

    print(f"\n=== Factory Presets ({len(presets)}) ===")
    for i, p in enumerate(presets, 1):
        name = str(p["name"])
        mark = "  <-- ACTIVE" if name == active_file else ""
        label = FACTORY_PRESET_NAMES.get(name, short_label(name))
        mb = int(p["file_size"]) / (1024 * 1024)
        print(f"  [p{i:02d}] {label:<22} {mb:5.2f} MB  ({short_label(name)}){mark}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="holo-ctl",
        description="TRYX HOLO 360 (391a:1051) raw Annex-B H.264 uploader & media switcher",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--no-service",
        action="store_true",
        help="Do not automatically stop/start tryx-panorama.service",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Show active media, brightness & light config status")
    sub.add_parser("list", help="List all uploaded user videos and factory presets")

    p_use = sub.add_parser("use", help="Instantly switch display to an uploaded video or preset")
    p_use.add_argument("target", help="Short name, full filename, u1..uN, or p1..p21")

    sub.add_parser("next", help="Switch to the next uploaded user media file")
    sub.add_parser("prev", help="Switch to the previous uploaded user media file")

    p_up = sub.add_parser("upload", help="Upload video/GIF/image/raw .h264 and activate")
    p_up.add_argument("input", help="Local .mp4/.gif/.png/.jpg or raw Annex-B .h264")
    p_up.add_argument("--name", default=None, help="Short or full remote name (auto-adds .mp4.h264_640x480)")
    p_up.add_argument("--mode", choices=["fit", "fill"], default="fit", help="fit=black letterbox (default), fill=crop")
    p_up.add_argument("--fps", type=int, default=60, help="Target FPS (default: 60)")
    p_up.add_argument("--no-activate", action="store_true", help="Upload without switching playback")
    p_up.add_argument("--verify-head", action="store_true", help="Read back first 41 bytes from device flash")

    p_del = sub.add_parser("delete", help="Delete an uploaded user media file from device flash")
    p_del.add_argument("target", help="Short name, full filename, or u1..uN")

    p_br = sub.add_parser("brightness", help="Set display brightness (0-100) or on/off")
    p_br.add_argument("value", help="0-100, 'on', or 'off'")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    upload_raw: bytes | None = None
    upload_remote: str | None = None
    if args.cmd == "upload":
        if not os.path.isfile(args.input):
            print(f"Error: file not found: {args.input}", file=sys.stderr)
            return 1
        upload_remote = sanitize_remote_name(args.name or os.path.basename(args.input))
        print(f"[prepare] Preparing {args.input} -> {upload_remote} (mode={args.mode}, fps={args.fps})...")
        upload_raw = transcode_to_holo_raw_h264(args.input, mode=args.mode, fps=args.fps)

    try:
        with paused_tryx_daemon(manage_service=not args.no_service):
            with HoloUsbClient() as client:
                client.ping()

                if args.cmd == "status":
                    s = client.parse_user_config_summary()
                    cat = client.query_catalog()
                    sf = str(s["single_file"])
                    print(f"Active media : {short_label(sf)} ({sf})")
                    print(f"Backlight    : {'ON' if s['backlight'] else 'OFF'} (brightness={s['brightness']}%)")
                    print(f"LightConfig  : {'preserved' if s['has_light_config'] else 'absent'}")
                    print(f"Stored media : {len(cat['media'])} user files, {len(cat['presets'])} factory presets")

                elif args.cmd == "list":
                    s = client.parse_user_config_summary()
                    cat = client.query_catalog()
                    print_catalog(cat, str(s["single_file"]))

                elif args.cmd == "use":
                    cat = client.query_catalog()
                    item = resolve_target(args.target, cat, user_only=False)
                    s = client.update_user_config(single_file=str(item["name"]))
                    sf = str(s["single_file"])
                    print(f"[active] Switched to {short_label(sf)} ({sf})")

                elif args.cmd in ("next", "prev"):
                    cat = client.query_catalog()
                    users = cat["media"]
                    if not users:
                        print("Error: no user media files uploaded on device.", file=sys.stderr)
                        return 1
                    s = client.parse_user_config_summary()
                    names = [str(u["name"]) for u in users]
                    cur = str(s["single_file"])
                    if cur in names:
                        idx = names.index(cur)
                        nxt = names[(idx + (1 if args.cmd == "next" else -1)) % len(names)]
                    else:
                        nxt = names[0]
                    s2 = client.update_user_config(single_file=nxt)
                    sf = str(s2["single_file"])
                    print(f"[active] Switched to {short_label(sf)} ({sf})")

                elif args.cmd == "upload":
                    assert upload_raw is not None and upload_remote is not None
                    client.upload_raw_h264(upload_raw, upload_remote)
                    if not args.no_activate:
                        s = client.update_user_config(single_file=upload_remote)
                        sf = str(s["single_file"])
                        print(f"[active] Now playing: {short_label(sf)} ({sf})")
                    if args.verify_head:
                        head = client.read_media_chunk(f"/mnt/sd/app/media/{upload_remote}", 0)
                        print(f"[verify] On-device first 41 bytes: {head[:41].hex()}")

                elif args.cmd == "delete":
                    cat = client.query_catalog()
                    item = resolve_target(args.target, cat, user_only=True)
                    s = client.parse_user_config_summary()
                    iname = str(item["name"])
                    if iname == str(s["single_file"]):
                        print(
                            f"Refusing to delete active media {short_label(iname)!r}. "
                            "Switch first with 'holo-ctl use <other>'.",
                            file=sys.stderr,
                        )
                        return 1
                    client.delete_media(iname)
                    print(f"[delete] Removed {short_label(iname)} ({iname})")

                elif args.cmd == "brightness":
                    v = args.value.strip().lower()
                    if v == "off":
                        s = client.update_user_config(backlight=False)
                    elif v == "on":
                        s = client.update_user_config(backlight=True)
                    else:
                        num = int(v)
                        if not (0 <= num <= 100):
                            print("Error: brightness must be 0..100, 'on', or 'off'.", file=sys.stderr)
                            return 1
                        s = client.update_user_config(backlight=(num > 0), brightness=num)
                    print(f"[display] Backlight={'ON' if s['backlight'] else 'OFF'}, brightness={s['brightness']}%")
        return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
