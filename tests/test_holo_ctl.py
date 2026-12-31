import struct
import unittest

from tryx_holo_ctl.cli import (
    FACTORY_PRESET_NAMES,
    TRYX_MAGIC,
    HoloUsbClient,
    decode_media_read_xor,
    encode_request,
    parse_response,
    patch_user_configuration,
    pb_bytes,
    pb_fields_dict,
    pb_varint,
    resolve_target,
    sanitize_remote_name,
    short_label,
)


def _wrap_response(body_field: int, body_bytes: bytes, track_id: int = 1, version: int = 1) -> bytes:
    header = pb_varint(1, version, omit_zero=True) + pb_varint(2, track_id, omit_zero=True)
    payload = pb_bytes(1, header) + pb_bytes(body_field, body_bytes, omit_empty=False)
    return TRYX_MAGIC + struct.pack("<I", len(payload)) + payload


class MockBulkTransport:
    """In-memory USB bulk transport emulating TRYX HOLO 360 wire framing."""

    def __init__(self, reply_handler) -> None:
        self.reply_handler = reply_handler
        self.opened = False
        self.closed = False
        self.sent_frames: list[bytes] = []
        self._rx_queue: list[bytes] = []

    def open(self) -> None:
        self.opened = True

    def close(self) -> None:
        self.closed = True

    def write_all(self, data: bytes, timeout_ms: int = 15000) -> None:
        self.sent_frames.append(data)
        assert data[:4] == TRYX_MAGIC
        plen = struct.unpack("<I", data[4:8])[0]
        assert plen == len(data) - 8
        hdr, _err, bodies = parse_response(data[8:])
        reply = self.reply_handler(hdr, bodies)
        if reply is not None:
            self._rx_queue.append(reply)

    def read_chunk(self, max_bytes: int, timeout_ms: int) -> bytes:
        if self._rx_queue:
            return self._rx_queue.pop(0)
        return b""


class TestProtobufAndHelpers(unittest.TestCase):
    def test_encode_request_and_parse_response_roundtrip(self) -> None:
        body = pb_bytes(1, b"demo_loop.mp4.h264_640x480") + pb_varint(2, 123456, omit_zero=False)
        frame = encode_request(400, body, track_id=998877, version=0)
        self.assertEqual(frame[:4], TRYX_MAGIC)
        plen = struct.unpack("<I", frame[4:8])[0]
        self.assertEqual(plen, len(frame) - 8)
        hdr, err, bodies = parse_response(frame[8:])
        self.assertEqual(hdr, {"version": 0, "track_id": 998877})
        self.assertIsNone(err)
        bf = pb_fields_dict(bodies[400])
        self.assertEqual(bf[1][0][1], b"demo_loop.mp4.h264_640x480")
        self.assertEqual(bf[2][0][1], 123456)

    def test_patch_user_configuration_preserves_light_config_and_unknown_fields(self) -> None:
        light_cfg = pb_varint(1, 1, False) + pb_varint(2, 100, False) + pb_varint(3, 1, False)
        unknown_field_99 = pb_bytes(99, b"\xde\xad\xbe\xef")
        orig_uc = (
            pb_bytes(1, pb_bytes(1, b"default_poweron.mp4.h264_640x480"))
            + pb_bytes(3, pb_bytes(3, b"old.mp4.h264_640x480"))
            + pb_bytes(5, pb_varint(1, 1, False) + pb_varint(2, 80, False) + pb_varint(4, 90, False))
            + pb_bytes(6, light_cfg)
            + unknown_field_99
        )

        updated = patch_user_configuration(
            orig_uc,
            single_file="my_loop.mp4.h264_640x480",
            brightness=100,
        )
        nf = pb_fields_dict(updated)
        self.assertEqual(set(nf.keys()), {1, 3, 5, 6, 99})
        self.assertEqual(pb_fields_dict(nf[3][0][1])[3][0][1], b"my_loop.mp4.h264_640x480")
        # LightConfig and unknown field 99 preserved byte-for-byte
        self.assertEqual(nf[6][0][1], light_cfg)
        self.assertEqual(nf[99][0][1], b"\xde\xad\xbe\xef")
        # DisplayConfig updated brightness while preserving ui_rotation (field 4)
        df = pb_fields_dict(nf[5][0][1])
        self.assertEqual(df[1][0][1], 1)
        self.assertEqual(df[2][0][1], 100)
        self.assertEqual(df[4][0][1], 90)

    def test_media_read_xor_multi_chunk_offset(self) -> None:
        raw = bytes(range(64))
        offset = 1000
        obfuscated = bytes(b ^ ((offset + i) & 0xFF) for i, b in enumerate(raw))
        self.assertEqual(decode_media_read_xor(obfuscated, offset=offset), raw)

    def test_sanitize_and_fuzzy_resolver(self) -> None:
        self.assertEqual(sanitize_remote_name("demo.mp4"), "demo.mp4.h264_640x480")
        self.assertEqual(sanitize_remote_name("clip.mp4.h264_640x480"), "clip.mp4.h264_640x480")
        self.assertEqual(short_label("clip.mp4.h264_640x480"), "clip")

        cat = {
            "media": [
                {"file_path": "/mnt/sd/app/media/alpha.mp4.h264_640x480", "name": "alpha.mp4.h264_640x480", "file_size": 1000, "read_only": False},
                {"file_path": "/mnt/sd/app/media/beta_loop.mp4.h264_640x480", "name": "beta_loop.mp4.h264_640x480", "file_size": 2000, "read_only": False},
            ],
            "presets": [
                {"file_path": "/mnt/sd/app/fixed/default_01.mp4.h264_640x480", "name": "default_01.mp4.h264_640x480", "file_size": 8000, "read_only": True},
                {"file_path": "/mnt/sd/app/fixed/default_06.mp4.h264_640x480", "name": "default_06.mp4.h264_640x480", "file_size": 8500, "read_only": True},
            ],
        }
        self.assertEqual(resolve_target("u2", cat)["name"], "beta_loop.mp4.h264_640x480")
        self.assertEqual(resolve_target("beta", cat)["name"], "beta_loop.mp4.h264_640x480")
        self.assertEqual(resolve_target("p1", cat)["name"], "default_01.mp4.h264_640x480")
        self.assertEqual(resolve_target("sally", cat)["name"], "default_01.mp4.h264_640x480")
        self.assertEqual(resolve_target("b00/chi", cat)["name"], "default_06.mp4.h264_640x480")
        self.assertEqual(len(FACTORY_PRESET_NAMES), 21)


class TestHoloUsbClientProtocol(unittest.TestCase):
    def test_upload_rejects_mxhd_or_non_annexb_payload(self) -> None:
        transport = MockBulkTransport(lambda _h, _b: None)
        with HoloUsbClient(transport=transport) as client:
            # 69-byte MXHD-like header must be rejected before touching USB
            with self.assertRaises(ValueError):
                client.upload_raw_h264(b"\x41\x00\x00\x00MXHD_TEST", "bad.mp4.h264_640x480")
        self.assertEqual(transport.sent_frames, [])

    def test_upload_chunked_transfer_and_silent_user_config_apply(self) -> None:
        stored_uc = [
            pb_bytes(3, pb_bytes(3, b"default_01.mp4.h264_640x480"))
            + pb_bytes(5, pb_varint(1, 1, False) + pb_varint(2, 80, False))
            + pb_bytes(6, pb_varint(1, 1, False) + pb_varint(2, 100, False))
        ]
        received_chunks: list[bytes] = []
        tx_track_ids: list[int] = []
        tx_versions: list[int] = []

        def handler(hdr: dict[str, int], bodies: dict[int, bytes]) -> bytes | None:
            if 400 in bodies:
                tx_track_ids.append(hdr["track_id"])
                tx_versions.append(hdr["version"])
                return _wrap_response(800, b"", track_id=hdr["track_id"], version=0)
            if 401 in bodies:
                tx_track_ids.append(hdr["track_id"])
                tx_versions.append(hdr["version"])
                received_chunks.append(pb_fields_dict(bodies[401])[1][0][1])
                return _wrap_response(801, b"", track_id=hdr["track_id"], version=0)
            if 402 in bodies:
                tx_track_ids.append(hdr["track_id"])
                tx_versions.append(hdr["version"])
                return _wrap_response(802, b"", track_id=hdr["track_id"], version=0)
            if 104 in bodies:
                return _wrap_response(504, stored_uc[0], track_id=hdr["track_id"], version=1)
            if 200 in bodies:
                # Emulate HOLO 360 silent UserConfiguration (200): store but send NO 600 ACK!
                stored_uc[0] = bodies[200]
                return None
            if 201 in bodies:
                return None
            return None

        transport = MockBulkTransport(handler)
        raw_h264 = b"\x00\x00\x00\x01\x09\x10" + b"\xaa" * 2500
        with HoloUsbClient(transport=transport) as client:
            client.upload_raw_h264(raw_h264, "my_loop.mp4.h264_640x480", chunk_size=1024)
            summary = client.update_user_config(single_file="my_loop.mp4.h264_640x480", brightness=100)

        # Reassembled payload matches byte-for-byte across 3 chunks
        self.assertEqual(len(received_chunks), 3)
        self.assertEqual(b"".join(received_chunks), raw_h264)
        # All FileTransmit packets used version=0 and identical track_id
        self.assertEqual(set(tx_versions), {0})
        self.assertEqual(len(set(tx_track_ids)), 1)
        # Readback confirmed switch + brightness=100 + LightConfig preserved
        self.assertEqual(summary["single_file"], "my_loop.mp4.h264_640x480")
        self.assertEqual(summary["brightness"], 100)
        self.assertTrue(summary["has_light_config"])


if __name__ == "__main__":
    unittest.main()
